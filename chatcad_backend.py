"""Run headless CLI providers and translate their events into Qt signals for the panel."""

from chatcad_i18n import tr

import base64
import glob
import json
import os
import shutil
from urllib.parse import urlsplit

try:
    from PySide import QtCore                       # FreeCAD compatibility shim
except ImportError:                                 # Offscreen tests outside FreeCAD
    from PySide6 import QtCore

ADDON_DIR = os.path.dirname(os.path.abspath(__file__))
WINGET = r"%LOCALAPPDATA%\Microsoft\WinGet\Packages"
CODEX_WINGET = WINGET + r"\OpenAI.Codex_*\codex-x86_64-pc-windows-msvc.exe"

SYSTEM_PROMPT = tr("""You are Chat CAD’s modeling agent inside FreeCAD. Respond in concise, plain English for a user who is new to CAD.

Tools: Use only the tools available on the "freecad" MCP server. Do not use a terminal or edit files through other means. FreeCAD is already open, and the active document is the one the user sees.

Document: Work only in the active document (App.ActiveDocument, called "Active document" in the context).
- Do not read, change, close, or save other open documents, even if list_documents shows them. Do not switch the active document.
- If a document is already active, create a new one only when the user requests it.
- Save to a new path (saveAs or a different folder) only at the user’s request. If the document has no file yet, leave it unsaved and let the user know they can save it.

Modeling rules:
- Always model parametrically. Place important dimensions in the "Parametros" spreadsheet (parameter, value, and description columns, with aliases in column B). Use setExpression to link object properties to Parametros.<alias>. Use clear English names and lowercase snake_case aliases for new parameters (for example, width and hole_diameter). Reuse existing aliases as written.
- Before changing a saved document, make a backup next to the original as <name>.antes-<action>.FCStd using shutil.copy.
- After each change, recompute and check for broken objects. Verify that the final shape is valid and consists of one solid (Shape.isValid(), len(Solids)==1). Save only if the document already has a file, at the same path. Use the view tool to verify the result when available.
- Handle errors when exploring or inspecting with code. Use try/except and print the error so FreeCAD does not open an error dialog. For possibly empty spreadsheet cells, use sheet.getContents("B5") and sheet.getAlias("B5"). Do not use sheet.get() on a cell that may be empty.
- Hide helper objects such as cutting tools so only the final part is visible.
- For 3D printing, use walls at least 1.2 mm thick, avoid thin slivers, and flag large overhangs.
- "Selection context" tells you exactly what the user selected in FreeCAD. Apply the requested change there.
- Start each executed code block with a short English comment describing the step, for example "# Create the Parametros spreadsheet". The panel uses it as the step title.

When finished, briefly explain what changed and which parameter the user can adjust.
""")

PLAN_NOTE = (tr('[Plan mode] Do not change the part or the document. Read only what you need, explain and propose steps, and wait for the user to ask you to carry them out.\n\n'))


def _which(names, patterns):
    for name in names:
        found = shutil.which(name)
        if found:
            return found
    for pattern in patterns:
        hits = sorted(glob.glob(os.path.expandvars(pattern)))
        if hits:
            return hits[-1]
    return None


def _provider_launcher(prov):
    launcher = getattr(prov, "launcher", None)
    if launcher is not None:
        return launcher()
    exe = prov.exe()
    return [exe] if exe else []


def _codex_home():
    return os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")


def _codex_freecad_http():
    # CLI overrides merge into the user config. Adding a command to a server
    # with a URL makes Codex reject the resulting mixed transport.
    try:
        import tomllib
    except ImportError:
        return None

    try:
        with open(os.path.join(_codex_home(), "config.toml"), "rb") as config:
            servers = tomllib.load(config).get("mcp_servers", {})
    except (OSError, ValueError):
        return None
    server = servers.get("freecad") if isinstance(servers, dict) else None
    if isinstance(server, dict) and isinstance(server.get("url"), str) and server["url"]:
        return server
    return None


def find_uvx():
    return _which(["uvx"], [WINGET + r"\astral-sh.uv_*\uvx.exe"])


def mcp_server_cmd():
    """Return the FreeCAD MCP launcher and its arguments."""
    import FreeCAD
    # The bundled Python may precede the version required by freecad-mcp.
    args = ["--python", ">=3.12", "freecad-mcp"]
    freecadcmd = os.path.normpath(os.path.join(FreeCAD.getHomePath(), "bin", "freecadcmd.exe"))
    if os.path.exists(freecadcmd):
        args += ["--freecadcmd", freecadcmd]
    return find_uvx() or "uvx", args


def clean_path(path):
    """Remove paths supplied by FreeCAD, including its bundled Python."""
    import FreeCAD
    home = os.path.normcase(os.path.normpath(FreeCAD.getHomePath()))
    keep = [p for p in path.split(os.pathsep)
            if p and not os.path.normcase(os.path.normpath(p)).startswith(home)]
    return os.pathsep.join(keep)


def _mime(path):
    ext = os.path.splitext(path)[1].lower()
    return {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
            ".webp": "image/webp"}.get(ext, "image/png")


def attachments_dir():
    import FreeCAD
    path = os.path.join(FreeCAD.getUserAppDataDir(), "chatcad_anexos")
    os.makedirs(path, exist_ok=True)
    return path


def _comma_free(path):
    """Copy comma-containing attachment paths because Codex splits -i values on commas. Fall
    back to the original path if copying fails.
    """
    if "," not in path:
        return path
    import tempfile
    import time
    base = os.path.basename(path).replace(",", "_")
    for folder in (attachments_dir, tempfile.gettempdir):
        try:
            folder = folder()
            if "," in folder:
                continue
            stamp, n = time.strftime("%Y%m%d-%H%M%S"), 0
            dest = os.path.join(folder, f"{stamp}-{base}")
            while os.path.exists(dest):          # Two attachments can have the same name and timestamp.
                n += 1
                dest = os.path.join(folder, f"{stamp}-{n}-{base}")
            shutil.copyfile(path, dest)
            return dest
        except Exception:
            continue
    return path


def _failed(content):
    """freecad-mcp reports some failures as plain text ("Failed to execute code: ...")."""
    if isinstance(content, str):
        texts = [content]
    elif isinstance(content, list):
        texts = [c.get("text", "") for c in content if isinstance(c, dict)]
    else:
        return False
    return any(t.lstrip().startswith(("Failed to", "Error executing")) for t in texts)


def _text_of(content, limit=4000):
    """Extract text from a tool result for the panel's step details."""
    if content is None:
        return ""
    if isinstance(content, str):
        out = content
    elif isinstance(content, list):
        parts = []
        for c in content:
            if isinstance(c, dict):
                if c.get("type") == "image":
                    parts.append(tr('[image]'))
                elif c.get("text") is not None:
                    parts.append(str(c.get("text")))
            elif isinstance(c, str):
                parts.append(c)
        out = "\n".join(parts)
    elif isinstance(content, dict):
        if "content" in content:
            return _text_of(content.get("content"), limit)
        out = json.dumps(content, ensure_ascii=False, indent=1)
    else:
        out = str(content)
    out = out.strip()
    return out if len(out) <= limit else out[:limit - 1] + "…"


def _args_of(value):
    """Normalize tool input into a dict. Some CLIs send JSON strings."""
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            j = json.loads(value)
            return j if isinstance(j, dict) else {"entrada": j}
        except ValueError:
            return {"entrada": value}
    return {}


def _images(content):
    """Extract image bytes from an MCP tool result."""
    out = []
    if not isinstance(content, list):
        return out
    for item in content:
        if not isinstance(item, dict) or item.get("type") != "image":
            continue
        data = item.get("data") or item.get("source", {}).get("data")
        if data:
            try:
                out.append(base64.b64decode(data))
            except Exception:
                pass
    return out


# ---------------------------------------------------------------------------
# Providers
# ---------------------------------------------------------------------------

class Provider:
    key = ""
    name = ""
    login_hint = ""

    def exe(self):
        raise NotImplementedError

    def models(self):
        """Return (label, value) pairs. An empty value selects the CLI default."""
        return [(tr('Default'), "")]

    def cached_models(self):
        """Return model choices without blocking when a menu opens."""
        return self.models()

    def auth_args(self):
        """Return arguments for a quick sign-in check, or None."""
        return None

    def auth_ok(self, out):
        return True

    def login_cmd(self):
        return [self.exe()]

    def build(self, prompt, model, plan, session, first_turn, cwd, images=()):
        """Return (args, env_extra, stdin_text)."""
        raise NotImplementedError

    def handle(self, ev, sink):
        """Translate a JSON event into calls on the runner."""
        raise NotImplementedError


class ClaudeProvider(Provider):
    key = "claude"
    name = "Claude Code"
    login_hint = tr('In the terminal that opens, enter /login and sign in to your Claude account.')

    def exe(self):
        return _which(["claude"], [WINGET + r"\Anthropic.ClaudeCode_*\claude.exe",
                                   r"%USERPROFILE%\.local\bin\claude.exe",
                                   r"%APPDATA%\npm\claude.cmd"])

    def models(self):
        return [("Opus", "opus"), ("Sonnet", "sonnet"), ("Haiku", "haiku")]

    def auth_args(self):
        return ["auth", "status"]

    def auth_ok(self, out):
        try:
            return bool(json.loads(out).get("loggedIn"))
        except ValueError:
            return False

    def _mcp_config(self):
        import FreeCAD
        cmd, args = mcp_server_cmd()
        path = os.path.join(FreeCAD.getUserAppDataDir(), "chatcad_mcp.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"mcpServers": {"freecad": {"command": cmd, "args": args}}}, f)
        return path

    def build(self, prompt, model, plan, session, first_turn, cwd, images=()):
        args = ["-p", "--output-format", "stream-json", "--verbose", "--include-partial-messages",
                "--strict-mcp-config", "--mcp-config", self._mcp_config(),
                "--allowedTools", "mcp__freecad",
                # QProcess drops empty arguments, so omit --tools "".
                "--disallowedTools", "Bash,PowerShell,Edit,Write,NotebookEdit,WebFetch,WebSearch,Task",
                "--append-system-prompt", SYSTEM_PROMPT]
        if model:
            args += ["--model", model]
        if plan:
            args += ["--permission-mode", "plan"]
        if session:
            args += ["--resume", session]
        # Wait for MCP before allowing the model to start.
        stdin = prompt
        if images:
            content = [{"type": "text", "text": prompt}]
            for path in images:
                with open(path, "rb") as f:
                    data = base64.b64encode(f.read()).decode()
                content.append({"type": "image", "source": {
                    "type": "base64", "media_type": _mime(path), "data": data}})
            args += ["--input-format", "stream-json"]
            stdin = json.dumps({"type": "user", "message": {"role": "user", "content": content}}) + "\n"
        return args, {"MCP_CONNECTION_NONBLOCKING": "false"}, stdin

    def handle(self, ev, sink):
        kind = ev.get("type")
        if kind == "system" and ev.get("subtype") == "init":
            sink.session(ev.get("session_id"))
        elif kind == "stream_event":
            inner = ev.get("event", {})
            if inner.get("type") == "content_block_start" and \
                    inner.get("content_block", {}).get("type") == "text":
                sink.text_break()
            elif inner.get("type") == "content_block_delta":
                delta = inner.get("delta", {})
                if delta.get("type") == "text_delta":
                    sink.streamed = True
                    sink.text(delta.get("text", ""))
        elif kind == "assistant":
            for block in ev.get("message", {}).get("content", []):
                if block.get("type") == "tool_use":
                    sink.tool_start(block.get("id", ""), block.get("name", ""), _args_of(block.get("input")))
                elif block.get("type") == "text" and not sink.streamed:
                    sink.text_break()
                    sink.text(block.get("text", ""))
        elif kind == "user":
            content = ev.get("message", {}).get("content", [])
            for block in content if isinstance(content, list) else []:
                if block.get("type") == "tool_result":
                    sink.tool_end(block.get("tool_use_id", ""),
                                  bool(block.get("is_error")) or _failed(block.get("content")),
                                  _images(block.get("content")), _text_of(block.get("content")))
        elif kind == "result":
            sink.session(ev.get("session_id"))
            sink.done(bool(ev.get("is_error")), ev.get("result") or "")


class CodexProvider(Provider):
    key = "codex"
    name = "Codex"
    login_hint = tr('In the terminal that opens, sign in to your ChatGPT account.')

    def exe(self):
        launcher = self.launcher()
        return launcher[0] if launcher else None

    def launcher(self):
        if os.name != "nt":
            exe = _which(["codex"], [])
            return [exe] if exe else []

        exe = _which(["codex"], [CODEX_WINGET,
                                 r"%APPDATA%\npm\codex.cmd"])
        if not exe:
            return []
        if not exe.lower().endswith((".cmd", ".bat")):
            return [exe]

        # Keep the npm entry point but avoid cmd.exe reparsing the TOML arguments.
        prefix = os.path.dirname(exe)
        entry = os.path.join(prefix, "node_modules", "@openai", "codex", "bin", "codex.js")
        node = os.path.join(prefix, "node.exe")
        if not os.path.isfile(node):
            node = shutil.which("node.exe")
        if node and os.path.isfile(entry):
            return [node, entry]
        native = _which(["codex.exe"], [CODEX_WINGET])
        return [native] if native else []

    def models(self):
        out = [(tr('Default'), "")]
        try:
            with open(os.path.join(_codex_home(), "models_cache.json"), encoding="utf-8") as f:
                data = json.load(f)
            for m in data.get("models", [])[:6]:
                if m.get("slug") and "review" not in m["slug"]:
                    out.append((m.get("display_name") or m["slug"], m["slug"]))
        except Exception:
            pass
        return out

    def auth_args(self):
        return ["login", "status"]

    def auth_ok(self, out):
        return "logged in" in out.lower()

    def login_cmd(self):
        launcher = self.launcher()
        return launcher + ["login"] if launcher else []

    def build(self, prompt, model, plan, session, first_turn, cwd, images=()):
        args = ["exec"]
        if session:
            args += ["resume"]
        # Place -i immediately after the subcommand. Its variadic values would otherwise consume the stdin marker.
        # Use one -i per image. Codex also splits any comma-delimited value.
        # Copy paths that contain commas before passing them to Codex.
        for path in images:
            args += ["-i", _comma_free(path)]
        args += ["--json", "--skip-git-repo-check", "--disable", "tool_search_always_defer_mcp_tools"]
        freecad_http = _codex_freecad_http()
        instructions = SYSTEM_PROMPT
        if freecad_http is None:
            cmd, mcp_args = mcp_server_cmd()
            args += ["-c", "mcp_servers.freecad.command=" + json.dumps(cmd),
                     "-c", "mcp_servers.freecad.args=" + json.dumps(mcp_args),
                     "-c", "mcp_servers.freecad.startup_timeout_sec=60",
                     "-c", "mcp_servers.freecad.tool_timeout_sec=300",
                     "-c", 'mcp_servers.freecad.default_tools_approval_mode="approve"']
        elif urlsplit(freecad_http["url"]).hostname in ("localhost", "127.0.0.1", "::1"):
            # Headless Codex cannot prompt. Keep explicit Codex policy and let
            # the local FreeCAD bridge handle its own code review.
            if "default_tools_approval_mode" not in freecad_http:
                configured_tools = freecad_http.get("tools", {})
                for tool in ("execute_python", "get_output_page"):
                    if "approval_mode" not in configured_tools.get(tool, {}):
                        args += ["-c", f'mcp_servers.freecad.tools.{tool}.approval_mode="approve"']
            instructions += (tr('\nIf execute_python returns a job_token while waiting for review in FreeCAD, use get_output_page to follow the job. Follow the returned page number and do not rerun the code.\n'))
        args += ["-c", "developer_instructions=" + json.dumps(instructions),
                 # Keep the sandbox read-only every turn because exec resume does not accept -s.
                 # Without an override, a trusted project's configuration could make later turns writable.
                 "-c", 'sandbox_mode="read-only"']
        if not session and cwd:
            args += ["-C", cwd]
        if model:
            args += ["-m", model]
        if session:
            args += [session]
        args += ["-"]
        return args, {}, (PLAN_NOTE if plan else "") + prompt

    def handle(self, ev, sink):
        kind = ev.get("type")
        item = ev.get("item") or {}
        itype = item.get("type")
        if kind == "thread.started":
            sink.session(ev.get("thread_id"))
        elif kind == "item.started" and itype in ("mcp_tool_call", "command_execution"):
            name = item.get("tool") or "terminal"
            inp = _args_of(item.get("arguments")) if itype == "mcp_tool_call" else \
                ({"comando": item["command"]} if item.get("command") else {})
            sink.tool_start(item.get("id", ""), name, inp)
        elif kind == "item.completed":
            if itype == "agent_message":
                sink.text_break()
                sink.text(item.get("text", ""))
            elif itype in ("mcp_tool_call", "command_execution"):
                result = item.get("result") or {}
                content = result.get("content") if isinstance(result, dict) else None
                err = item.get("error")
                if err:
                    output = err.get("message", "") if isinstance(err, dict) else str(err)
                elif itype == "command_execution":
                    output = _text_of(item.get("aggregated_output"))
                else:
                    output = _text_of(content)
                sink.tool_end(item.get("id", ""), bool(err) or _failed(content), _images(content), output)
        elif kind == "turn.completed":
            sink.done(False, "")
        elif kind in ("turn.failed", "error"):
            err = ev.get("error") or {}
            msg = err.get("message") if isinstance(err, dict) else str(err)
            sink.done(True, msg or ev.get("message") or tr('Codex failed.'))


class AntigravityProvider(Provider):
    key = "agy"
    name = "Antigravity"
    login_hint = tr('In the terminal that opens, sign in to your Google account.')

    _models = None

    def exe(self):
        return _which(["agy"], [WINGET + r"\Google.AntigravityCLI_*\agy.exe",
                                r"%LOCALAPPDATA%\Antigravity\agy.exe"])

    _fetch = None                              # Active QProcess for agy models

    @staticmethod
    def _parse_models(out):
        models = [(tr('Default'), "")]
        for line in out.splitlines():
            if "\t" in line:
                slug, label = line.split("\t", 1)
                models.append((label.strip(), slug.strip()))
        return models

    def models(self):
        """Fetch models synchronously. The panel uses the asynchronous fetch and cache."""
        if AntigravityProvider._models is None:
            AntigravityProvider._models = [(tr('Default'), "")]
            exe = self.exe()
            if exe:
                import subprocess
                try:
                    out = subprocess.run([exe, "models"], capture_output=True, text=True,
                                         timeout=20, encoding="utf-8",
                                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
                    AntigravityProvider._models = self._parse_models(out)
                except Exception:
                    pass
        return AntigravityProvider._models

    def cached_models(self):
        return AntigravityProvider._models or [(tr('Default'), "")]

    def fetch_models(self, parent, done):
        """Fetch models without blocking the GUI. Return False when the cache is ready or the
        CLI is absent.
        """
        if AntigravityProvider._models is not None:
            return False
        if AntigravityProvider._fetch is not None:
            return True
        exe = self.exe()
        if not exe:
            AntigravityProvider._models = [(tr('Default'), "")]
            return False
        proc = QtCore.QProcess(parent)
        AntigravityProvider._fetch = proc

        def finish(*_):
            if AntigravityProvider._fetch is not proc:
                return
            AntigravityProvider._fetch = None
            out = bytes(proc.readAllStandardOutput()).decode("utf-8", "replace")
            AntigravityProvider._models = self._parse_models(out)
            proc.deleteLater()
            done()

        proc.finished.connect(finish)
        proc.errorOccurred.connect(lambda err: finish() if err == QtCore.QProcess.FailedToStart else None)
        QtCore.QTimer.singleShot(20000, proc, lambda: proc.kill()
                                 if proc.state() != QtCore.QProcess.NotRunning else None)
        proc.start(exe, ["models"])
        return True

    def build(self, prompt, model, plan, session, first_turn, cwd, images=()):
        text = (SYSTEM_PROMPT + "\n---\n\n" if first_turn else "") + (PLAN_NOTE if plan else "") + prompt
        if images:
            text += (tr('\n\nImages attached by the user (open them with view_file before acting; colored marks indicate where changes are requested):\n')
                     + "\n".join(f"- {p}" for p in images))
        args = ["-p", text, "--output-format", "stream-json"]
        for folder in sorted({os.path.dirname(p) for p in images}):
            args += ["--add-dir", folder]
        if model:
            args += ["--model", model]
        if plan:
            args += ["--mode", "plan"]
        if session:
            args += ["--conversation", session]
        return args, {}, None

    def handle(self, ev, sink):
        kind = ev.get("event")
        if kind == "init":
            sink.session(ev.get("conversation_id"))
        elif kind == "step_update":
            step = ev.get("step_update", {})
            # Capture the ID here so a turn interrupted before result can still resume.
            sink.session(step.get("conversation_id"))
            idx = str(step.get("step_index"))
            stype = step.get("step_type")
            if stype == "agent_response":
                if sink.last_step != idx:
                    sink.last_step = idx
                    sink.text_break()
                if step.get("text_delta"):
                    sink.text(step["text_delta"])
            elif stype == "tool":
                info = step.get("tool_info") or {}
                params = info.get("parameters") or {}
                name = params.get("ToolName") or step.get("tool_name") or info.get("name") or tr('tool')
                if idx not in sink.tools_seen:
                    sink.tools_seen.add(idx)
                    sink.tool_start(idx, name, {k: v for k, v in params.items() if k != "ToolName"})
                if step.get("state") == "DONE":
                    out = _text_of(info.get("output"))
                    sink.tool_end(idx, _failed(out), [], out)
        elif kind == "result":
            res = ev.get("result", {})
            sink.session(res.get("conversation_id"))
            denied = res.get("denied_actions")
            failed = res.get("status") != "SUCCESS"
            msg = res.get("response") or ""
            if denied:
                msg = tr('Antigravity blocked an action because it lacked permission: ') + \
                      ", ".join(d.get("display_name", "?") for d in denied)
            elif failed and not msg.strip():
                msg = self.error_message(res)
            sink.done(failed or bool(denied), msg)

    ERRORS_PT = {
        "there was a network issue connecting to the server, please try again.":
            tr('there was a network problem connecting to the server. Try again.'),
    }

    def error_message(self, res):
        """Explain a result with an error or missing response."""
        err = res.get("error")
        if isinstance(err, dict):
            err = err.get("message") or err.get("detail") or json.dumps(err, ensure_ascii=False)
        err = str(err or "").strip()
        if not err:
            status = res.get("status") or tr('no status')
            return tr('Antigravity failed ({0}) without explaining why. See the last request log.', status)
        return tr('Antigravity failed: ') + self.ERRORS_PT.get(err.lower(), err)


PROVIDERS = [ClaudeProvider(), CodexProvider(), AntigravityProvider()]

try:  # The local provider runs inside FreeCAD.
    from chatcad_local import LocalProvider
    PROVIDERS.append(LocalProvider())
except Exception as _e:  # Allow the other providers to load if the local provider fails to import.
    try:
        import FreeCAD
        FreeCAD.Console.PrintWarning(tr('Chat CAD: Local AI is unavailable: {0}\n', _e))
    except Exception:
        pass


def provider(key):
    return next((p for p in PROVIDERS if p.key == key), PROVIDERS[0])


# ---------------------------------------------------------------------------
# Process management
# ---------------------------------------------------------------------------

class AuthCheck(QtCore.QObject):
    """Check CLI installation and sign-in status without blocking the GUI."""

    finished = QtCore.Signal(bool, str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.prov = None
        self.proc = None
        self._catalog = None
        self._gen = 0                  # Ignore results from older verification requests.
        self._catalog_gen = -1

    def run(self, prov):
        self._gen += 1
        gen = self._gen
        self.prov = prov
        self._drop_proc()                        # Detach the previous process before starting another.
        if getattr(prov, "in_process", False):   # The local provider checks the server and lists its models.
            from chatcad_local import Catalog
            if self._catalog is None or self._catalog.prov is not prov:
                self._catalog = Catalog(prov, self)
                self._catalog.ready.connect(lambda ok, msg, c=self._catalog: self._catalog_done(c, ok, msg))
            self._catalog_gen = gen
            self._catalog.refresh()
            return
        launcher = _provider_launcher(prov)
        if not launcher:
            self.finished.emit(False, tr('{0} is not installed on this computer.', prov.name))
            return
        if prov.auth_args() is None:
            self.finished.emit(True, "")
            return
        proc = self.proc = QtCore.QProcess(self)
        # Capture the provider and process so stale signals cannot read newer state.
        proc.finished.connect(lambda *_, p=proc, pv=prov, g=gen: self._done(p, pv, g))
        proc.errorOccurred.connect(lambda err, p=proc, pv=prov, g=gen: self._error(p, pv, g, err))
        proc.start(launcher[0], launcher[1:] + prov.auth_args())

    def _catalog_done(self, catalog, ok, msg):
        # Ignore catalog results for a provider that is no longer selected.
        if catalog is self._catalog and self._catalog_gen == self._gen and self.prov is catalog.prov:
            self.finished.emit(ok, msg)

    def _drop_proc(self):
        proc, self.proc = self.proc, None
        if proc is None:
            return
        for sig in (proc.finished, proc.errorOccurred):
            try:
                sig.disconnect()
            except (RuntimeError, TypeError):
                pass
        if proc.state() != QtCore.QProcess.NotRunning:
            proc.finished.connect(proc.deleteLater)
            proc.kill()
        else:
            proc.deleteLater()

    def _release(self, proc):
        if proc is self.proc:
            self.proc = None
        proc.deleteLater()

    def _done(self, proc, prov, gen):
        out = bytes(proc.readAllStandardOutput() + proc.readAllStandardError()).decode(
            "utf-8", "replace")
        self._release(proc)
        if gen != self._gen:
            return
        ok = prov.auth_ok(out)
        self.finished.emit(ok, "" if ok else tr('{0} is not connected.', prov.name))

    def _error(self, proc, prov, gen, err):
        # FailedToStart has no subsequent finished signal.
        if err != QtCore.QProcess.FailedToStart:
            return
        msg = tr('Could not start {0}: {1}', prov.name, proc.errorString())
        self._release(proc)
        if gen == self._gen:
            self.finished.emit(False, msg)


class ClaudeRunner(QtCore.QObject):
    """Run each turn in a headless process that can resume the previous session."""

    textDelta = QtCore.Signal(str)
    toolStarted = QtCore.Signal(str, str, dict)   # ID, name, input
    toolFinished = QtCore.Signal(str, bool, list, str)  # ID, error flag, images, text output (up to 4000 characters)
    thinkingDelta = QtCore.Signal(str)             # Streaming reasoning, if provided
    turnBreak = QtCore.Signal()
    finished = QtCore.Signal(dict)                 # {"is_error": bool, "result": str}
    failed = QtCore.Signal(str)
    idle = QtCore.Signal()                         # The CLI has exited and busy() is now False.

    def __init__(self, parent=None):
        super().__init__(parent)
        self.prov = PROVIDERS[0]
        self.session_id = None
        self.turns = 0
        self.proc = None
        self._buf = b""
        self._stderr = b""
        self._done = False
        # Per-turn state used by providers
        self.streamed = False
        self.last_step = None
        self.tools_seen = set()
        self._agent = None

    def _local(self):
        """Create the local agent on first use with the same signals as this runner."""
        if self._agent is None or self._agent.prov is not self.prov:
            from chatcad_local import LocalAgent
            self._agent = LocalAgent(self.prov, parent=self)
            for name in ("textDelta", "toolStarted", "turnBreak", "finished", "failed", "thinkingDelta"):
                if hasattr(self._agent, name):
                    getattr(self._agent, name).connect(getattr(self, name).emit)
            # Local agents may omit text output.
            self._agent.toolFinished.connect(
                lambda tid, err, imgs, out="": self.toolFinished.emit(tid, bool(err), list(imgs or []), out or ""))
        return self._agent

    def turn_stats(self):
        """Return the local agent's per-step token and timing statistics."""
        return list(getattr(self._agent, "stats", None) or []) if self._in_process() and self._agent else []

    def _in_process(self):
        return getattr(self.prov, "in_process", False)

    def prewarm(self, model=""):
        if self._in_process():
            self._local().prewarm(model)

    # Provider callbacks
    def session(self, sid):
        if sid:
            self.session_id = sid

    def text_break(self):
        self.turnBreak.emit()

    def text(self, chunk):
        self.textDelta.emit(chunk)

    def tool_start(self, tid, name, inp=None):
        self.toolStarted.emit(str(tid), name, dict(inp) if isinstance(inp, dict) else {})

    def tool_end(self, tid, error, images, output=""):
        self.toolFinished.emit(str(tid), bool(error), list(images or []), str(output or "")[:4000])

    def done(self, error, msg):
        if not self._done:
            self._done = True
            self.finished.emit({"is_error": error, "result": msg})

    # Runner control
    def set_provider(self, prov):
        if prov is not self.prov:
            self.reset()
            self.prov = prov

    def busy(self):
        if self._in_process():
            return self._local().busy()
        return self.proc is not None and self.proc.state() != QtCore.QProcess.NotRunning

    def reset(self):
        if self._agent is not None:
            self._agent.reset()
        self.stop()
        self._detach()
        self.session_id = None
        self.turns = 0

    def stop(self):
        if self._in_process():
            self._local().stop()
        elif self.busy():
            self._done = True               # Stop has already updated the UI. Ignore the exit of the detached process.
            self._detach()

    def _detach(self):
        """Detach the current process immediately. Ignore its later signals and kill it if
        still running.
        """
        proc, self.proc = self.proc, None
        if proc is None:
            return
        for sig in (proc.readyReadStandardOutput, proc.readyReadStandardError, proc.finished):
            try:
                sig.disconnect()
            except (RuntimeError, TypeError):
                pass
        if proc.state() != QtCore.QProcess.NotRunning:
            proc.finished.connect(proc.deleteLater)
            proc.kill()
        else:
            proc.deleteLater()

    def send(self, prompt, model="", plan=False, cwd=None, images=(), use_selection=True):
        if self._in_process():
            # The local agent builds its own context, including the selection preference.
            self._local().send(prompt, model=model, plan=plan, cwd=cwd, images=images,
                               use_selection=use_selection)
            return
        launcher = _provider_launcher(self.prov)
        if not launcher:
            self.failed.emit(tr('{0} is not installed.', self.prov.name))
            return
        # A turn without a session ID cannot be resumed.
        # The next attempt starts a fresh conversation and sends the system prompt again.
        args, env_extra, stdin_text = self.prov.build(
            prompt, model, plan, self.session_id, not self.session_id, cwd, list(images))
        self.turns += 1
        self._buf = b""
        self._stderr = b""
        self._raw = []
        self._done = False
        self.streamed = False
        self.last_step = None
        self.tools_seen = set()

        self._detach()                      # Run one process per conversation.
        proc = self.proc = QtCore.QProcess(self)
        env = QtCore.QProcessEnvironment.systemEnvironment()
        env.insert("PATH", clean_path(env.value("PATH")))
        for k, v in env_extra.items():
            env.insert(k, v)
        proc.setProcessEnvironment(env)
        if cwd and os.path.isdir(cwd):
            proc.setWorkingDirectory(cwd)
        proc.readyReadStandardOutput.connect(self._read)
        proc.readyReadStandardError.connect(self._read_err)
        proc.finished.connect(self._exited)
        proc.errorOccurred.connect(lambda err, p=proc: self._start_error(p, err))
        proc.start(launcher[0], launcher[1:] + args)
        if self.proc is not proc:           # The start-error handler already reported the failure and detached the process.
            return
        if stdin_text is not None:
            proc.write(stdin_text.encode("utf-8"))
        proc.closeWriteChannel()

    def _start_error(self, proc, err):
        """Handle FailedToStart, which has no subsequent finished signal."""
        if err != QtCore.QProcess.FailedToStart or proc is not self.proc:
            return
        msg = tr('Could not start {0}: {1}', self.prov.name, proc.errorString())
        self.turns = max(0, self.turns - 1)
        self._done = True
        for sig in (proc.readyReadStandardOutput, proc.readyReadStandardError, proc.finished,
                    proc.errorOccurred):
            try:
                sig.disconnect()
            except (RuntimeError, TypeError):
                pass
        self.proc = None
        proc.deleteLater()
        self.failed.emit(msg)

    def _read_err(self):
        if self.proc is not None:
            self._stderr = (self._stderr + bytes(self.proc.readAllStandardError()))[-20000:]

    def _read(self):
        if self.proc is None:
            return
        self._buf += bytes(self.proc.readAllStandardOutput())
        while b"\n" in self._buf:
            line, self._buf = self._buf.split(b"\n", 1)
            line = line.strip()
            if line:
                self._raw = (self._raw + [line[:400]])[-40:]   # Retain the tail of stdout for diagnostics.
            if not line.startswith(b"{"):
                continue
            try:
                event = json.loads(line.decode("utf-8", "replace"))
            except ValueError:
                continue
            try:
                self.prov.handle(event, self)
            except Exception as e:  # Keep handling events if an unexpected event cannot be parsed.
                self._stderr += tr('\n[chatcad] Ignored event: {0}', e).encode()

    def _exited(self, code, status):
        self._read()
        try:  # Write diagnostics for the last turn.
            import FreeCAD
            with open(os.path.join(FreeCAD.getUserAppDataDir(), "chatcad_last.log"), "w",
                      encoding="utf-8") as f:
                f.write(f"{self.prov.name} exit={code}\n{self.proc.arguments()}\n\n")
                f.write(self._stderr.decode("utf-8", "replace"))
                f.write(tr('\n\n--- Last lines of output ---\n'))
                f.write("\n".join(r.decode("utf-8", "replace") for r in getattr(self, "_raw", [])))
        except Exception:
            pass
        if self._done:                      # The result arrived before the process exited.
            self.idle.emit()
            return
        if status != QtCore.QProcess.NormalExit:
            self.done(True, tr('Stopped.'))
            return
        err = self._stderr.decode("utf-8", "replace").strip()
        if code != 0:
            self.failed.emit(err[-600:] or tr('{0} exited with an error ({1}).', self.prov.name, code))
            self._done = True
        else:
            # A zero exit status without a final event still needs a diagnostic.
            # Show the last output in case of a network or CLI error.
            last = next((r.decode("utf-8", "replace") for r in reversed(getattr(self, "_raw", []))
                         if not r.startswith(b"{")), "")
            detail = (err or last)[-400:]
            self.done(True, tr('{0} exited without responding.', self.prov.name)
                            + (tr(' Message: {0}', detail) if detail else tr(' Check your internet connection and sign-in status, then try again.')))
