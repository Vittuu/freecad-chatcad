"""Pure Python helpers for the local provider: prompts, tool schemas, stream parsing, and
history. Run tests/test_llm.py with Python 3.9 or newer.
"""

from chatcad_i18n import tr

import ast
import difflib
import json
import re

# ---------------------------------------------------------------------------
# prompt
# ---------------------------------------------------------------------------

SYSTEM_PROMPT_LOCAL = tr("""You are Chat CAD’s modeling agent inside FreeCAD. Respond briefly in plain English for a user who is new to CAD.

Workflow:
1. To create or change a part, call run_python. Do not show code to the user. For multi-part work, build in steps of at most 40 lines, one run_python call per step. Objects and variables persist across calls.
2. Read the result. If it reports ERROR, correct it and try again. The failed step was already undone.
3. To change an existing dimension, use set_parameter.
4. In one to three lines, summarize what changed and which parameter to adjust in the Parametros spreadsheet. Do not mention tool names.

Rules:
- Always model parametrically. Create each dimension with param("nome", valor), then link it with liga(objeto, Propriedade="expression"). In liga, x=, y=, z= set position, and angulo= rotates about Z in degrees.
- Use lowercase English aliases for new parameters. Reuse existing aliases as written. Examples (width, hole_diameter). Dimensions are in mm.
- The environment provides App, Part, Vector, math, doc (the active document), param, liga, and sel (the user’s selection).
- Give every new object a unique name. Do not use the same object for Base and Tool.
- The system recomputes, checks the solid, hides helper objects, and makes backups automatically.
- For 3D printing, use walls at least 1.2 mm thick.

Example: a 60×40×4 mm plate with two 4 mm holes, each 8 mm from the edges.
param("width", 60); param("depth", 40); param("thickness", 4)
param("hole_diameter", 4); param("margin", 8)
placa = doc.addObject("Part::Box", "Placa")
liga(placa, Length="width", Width="depth", Height="thickness")
furo1 = doc.addObject("Part::Cylinder", "Furo1")
liga(furo1, Radius="hole_diameter / 2", Height="thickness", x="margin", y="depth / 2")
furo2 = doc.addObject("Part::Cylinder", "Furo2")
liga(furo2, Radius="hole_diameter / 2", Height="thickness", x="width - margin", y="depth / 2")
furos = doc.addObject("Part::MultiFuse", "Furos")
furos.Shapes = [furo1, furo2]
peca = doc.addObject("Part::Cut", "Peca")
peca.Base = placa
peca.Tool = furos

Reference:
- Part::Box (Length, Width, Height; corner at x, y, z), Part::Cylinder (Radius, Height; base center at x, y, z), Part::Sphere (Radius), Part::Cone (Radius1, Radius2, Height).
- Part::Cut, Part::Fuse, and Part::Common (Base, Tool). For a single hole, use peca.Tool = furo. Part::MultiFuse needs two or more shapes (Shapes = [a, b]).
- Filleting: arredonda(obj, 10, arestas(obj, eixo="y", z=95)) creates a radius-10 fillet on edges parallel to Y at z=95. Use arestas(obj, eixo=..., x=/y=/z=...) to find edge numbers by position. Use the returned object as Base in the next step.
- For a centered hole in a cylinder, place both cylinders at x=0, y=0 (omit x and y).
- To rotate around X or Y, use obj.Placement.Rotation = App.Rotation(Vector(1, 0, 0), 90).
""")

PLAN_NOTE_LOCAL = (tr('[Plan mode] Do not change the part. Use only get_document to inspect it, then explain and propose steps.\n\n'))

CONTEXT_MARK = "\n--- pedido ---\n"   # Separate automatic context from user text.

NUDGE_SHOWED_CODE = (tr('You showed code instead of executing it. Call run_python with that code now. Do not show code to the user.'))
NUDGE_VERIFY = (tr('Before you finish: the part verification found {problemas}. Correct that with run_python while keeping the work that is already correct. If the result is intentional, explain why in one line.'))
NUDGE_VERIFY_AGAIN = (tr('Nothing changed. You have not called run_python since the warning, and the part still has {problemas}. Call run_python now with the correction. Only say that you corrected it after actually doing so. If this is intentional, explain why in one line.'))
NUDGE_DO_IT = (tr('You described an action without executing it. Call run_python to carry it out now. If you already completed all the requested work, give only the final summary.'))

_PROMISE = re.compile(
    r"\b(vou|irei|vamos)\s+(agora\s+|então\s+|primeiro\s+|em seguida\s+)?"
    r"(criar|fazer|adicionar|cortar|arredondar|furar|unir|juntar|posicionar|ajustar|aplicar|remover|abrir|"
    r"montar|gerar|construir|colocar|recortar|subtrair|desenhar|modelar|corrigir|refazer|executar|rodar)\b"
    r"|\b(now i will|now i'll|next,? i will|next,? i'll|let me now)\b"
    r"|\b(i will|i'll|let me)\s+(create|make|add|cut|drill|fillet|join|adjust|remove|build|model|fix|run)\b",
    re.I)
_OFFER = re.compile(r"\b(se quiser|se preferir|posso|quer que|deseja|gostaria|if you want|if you'd like|would you like|i can)\b", re.I)
_DONE = re.compile(r"\b(pronto|conclu[ií]d|finaliz|terminei|feito|done|finished|completed)\b", re.I)


def announces_action(text):
    """Detect a promised action without execution. Ignore optional offers."""
    tail = (text or "").strip()[-260:]
    if not tail or _OFFER.search(tail):
        return False
    last = re.split(r"(?<=[.!?])\s+", tail)[-1] if re.search(r"[.!?]\s+\S", tail) else tail
    m = _PROMISE.search(last) or _PROMISE.search(tail[-120:])
    return bool(m) and not _DONE.search(last)


NUDGE_TOO_LONG = (tr('Your response was cut off at the length limit, so nothing ran. Split the work into steps. Call run_python now with only the next unfinished step, using at most 40 lines. Continue with separate calls. Objects and variables persist between calls.'))
NUDGE_THINK_LESS = (tr('You reached the reasoning limit before responding, so nothing ran. Respond directly or call run_python with the next unfinished step, using at most 40 lines.'))
NUDGE_BAD_CALL = (tr('Your last tool call was invalid ({erro}). Try again with valid JSON arguments, for example {exemplo}.'))

# ---------------------------------------------------------------------------
# Tool schemas
# ---------------------------------------------------------------------------

_RUN_PYTHON = {"type": "function", "function": {
    "name": "run_python",
    "description": (tr('Run Python inside FreeCAD, with the active document in doc. Use this to create or modify the part. Returns printed output, errors, and part verification.')),
    "parameters": {"type": "object", "properties": {
        "code": {"type": "string", "description": tr('Complete Python code. Use param() and liga() for dimensions.')},
        "resumo": {"type": "string", "description": tr('Describe what this step does in at most six words.')}},
        "required": ["code"]}}}

_GET_DOCUMENT = {"type": "function", "function": {
    "name": "get_document",
    "description": (tr('Inspect the document: spreadsheet parameters, objects (type, visibility, dimensions, and errors), and selection. With objeto, list the numbered faces and edges of that object.')),
    "parameters": {"type": "object", "properties": {
        "objeto": {"type": "string", "description": tr('Optional name of the object to inspect in detail.')}},
        "required": []}}}

_SET_PARAMETER = {"type": "function", "function": {
    "name": "set_parameter",
    "description": tr('Change or create a dimension in the Parametros spreadsheet and recompute the part.'),
    "parameters": {"type": "object", "properties": {
        "nome": {"type": "string", "description": tr('Parameter alias, for example width.')},
        "valor": {"type": "string", "description": tr("New value, for example '45 mm', '30 deg', or '6'.")},
        "descricao": {"type": "string", "description": tr('Short description used when creating the parameter.')}},
        "required": ["nome", "valor"]}}}

_VIEW_SCREENSHOT = {"type": "function", "function": {
    "name": "view_screenshot",
    "description": tr('Capture a framed 3D view to visually check the part.'),
    "parameters": {"type": "object", "properties": {
        "vista": {"type": "string", "enum": ["isometrica", "frente", "topo", "direita"],
                  "description": tr('View direction (defaults to isometrica).')}},
        "required": []}}}

MUTATING = {"run_python", "set_parameter"}
REQUIRED = {"run_python": ("code",), "get_document": (), "set_parameter": ("nome", "valor"),
            "view_screenshot": ()}
EXAMPLES = {"run_python": '{"code": "caixa = doc.addObject(\\"Part::Box\\", \\"Caixa\\")"}',
            "get_document": '{}', "set_parameter": '{"nome": "largura", "valor": "45 mm"}',
            "view_screenshot": '{"vista": "isometrica"}'}


def tool_schemas(vision=False):
    """Return fixed tool schemas for the conversation to preserve the Ollama prompt cache."""
    tools = [_RUN_PYTHON, _GET_DOCUMENT, _SET_PARAMETER]
    if vision:
        tools.append(_VIEW_SCREENSHOT)
    return tools


TOOL_ALIASES = {
    "execute_python": "run_python", "execute_code": "run_python", "executar_python": "run_python",
    "python": "run_python", "run_code": "run_python", "exec": "run_python", "code": "run_python",
    "get_document_info": "get_document", "get_objects": "get_document", "ver_documento": "get_document",
    "document": "get_document", "get_selection": "get_document", "list_objects": "get_document",
    "set_param": "set_parameter", "definir_parametro": "set_parameter", "update_parameter": "set_parameter",
    "get_view": "view_screenshot", "screenshot": "view_screenshot",
}

ARG_ALIASES = {
    "run_python": {"code": ("code", "codigo", "código", "python", "script", "source", "command", "cmd"),
                   "resumo": ("resumo", "summary", "descricao", "description")},
    "get_document": {"objeto": ("objeto", "object", "obj", "name", "nome")},
    "set_parameter": {"nome": ("nome", "name", "alias", "parametro", "parâmetro", "parameter"),
                      "valor": ("valor", "value", "novo_valor", "new_value"),
                      "descricao": ("descricao", "descrição", "description")},
    "view_screenshot": {"vista": ("vista", "view", "view_name")},
}


def resolve_tool(name, allowed):
    name = (name or "").strip().split(".")[-1].split("__")[-1]
    if name in allowed:
        return name
    alias = TOOL_ALIASES.get(name.lower())
    if alias in allowed:
        return alias
    close = difflib.get_close_matches(name, sorted(allowed), n=1, cutoff=0.75)
    return close[0] if close else None


def parse_args(raw):
    """Return (arguments, error). Accept Markdown fences, raw line breaks, trailing commas,
    double-encoded JSON, and Python dicts.
    """
    if isinstance(raw, dict):
        return raw, ""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return {}, ""
    if not isinstance(raw, str):
        return None, tr('arguments of type {0}', type(raw).__name__)
    s = raw.strip()
    m = re.match(r"^```(?:json)?\s*(.*?)\s*```$", s, re.S)
    if m:
        s = m.group(1)
    for cand in (s, re.sub(r",\s*([}\]])", r"\1", s)):
        try:
            value = json.loads(cand, strict=False)   # strict=False tolerates raw line breaks in strings.
        except ValueError:
            continue
        if isinstance(value, str):
            try:
                value = json.loads(value, strict=False)
            except ValueError:
                pass
        if isinstance(value, dict):
            return value, ""
    try:
        value = ast.literal_eval(s)
        if isinstance(value, dict):
            return value, ""
    except (ValueError, SyntaxError):
        pass
    return None, tr('invalid JSON')


def _looks_like_python(s):
    return bool(re.search(r"\b(doc|App|Part|FreeCAD)\.|addObject|param\(|liga\(", s or ""))


def _clean_code(code):
    code = str(code)
    m = re.match(r"^\s*```(?:python|py)?\s*\n(.*?)\n?```\s*$", code, re.S)
    if m:
        code = m.group(1)
    if "\n" not in code and "\\n" in code:          # The model escaped the contents twice.
        code = code.replace("\\n", "\n").replace('\\"', '"').replace("\\t", "    ")
    return code


def normalize_call(name, raw_args, allowed):
    """Return (tool, args, error). An error prevents the call from running."""
    tool = resolve_tool(name, allowed)
    if not tool:
        return None, {}, tr("The tool '{0}' does not exist. Use one of: {1}", name, ', '.join(sorted(allowed)))
    args, err = parse_args(raw_args)
    if args is None:
        if tool == "run_python" and isinstance(raw_args, str) and _looks_like_python(raw_args):
            args = {"code": raw_args}
        else:
            return tool, {}, tr('invalid arguments ({0})', err)
    for wrapper in ("arguments", "parameters", "args", "input"):
        if set(args) == {wrapper}:
            inner, _ = parse_args(args[wrapper])
            if inner is not None:
                args = inner
    canon = {}
    aliases = ARG_ALIASES.get(tool, {})
    for key, names in aliases.items():
        for n in names:
            if n in args and args[n] not in (None, ""):
                canon[key] = args[n]
                break
    if tool == "run_python" and "code" not in canon:
        strings = [v for v in args.values() if isinstance(v, str) and _looks_like_python(v)]
        if len(strings) == 1:
            canon["code"] = strings[0]
    if "code" in canon:
        canon["code"] = _clean_code(canon["code"])
    for key in ("valor", "nome", "descricao", "resumo", "objeto", "vista"):
        if key in canon and not isinstance(canon[key], str):
            canon[key] = json.dumps(canon[key]) if isinstance(canon[key], (list, dict)) else str(canon[key])
    missing = [k for k in REQUIRED[tool] if not str(canon.get(k, "")).strip()]
    if missing:
        return tool, canon, tr('Missing field {0}', missing[0])
    return tool, canon, ""


_TEXT_CALL_PATTERNS = (
    re.compile(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", re.S),
    re.compile(r"```(?:json)?\s*(\{\s*\"name\".*?\})\s*```", re.S),
)


_XML_CALL = re.compile(r"(?:<tool_call>\s*)?<function=([\w.\-]+)>(.*?)</function>(?:\s*</tool_call>)?", re.S)
_XML_PARAM = re.compile(r"<parameter=([\w\-]+)>\n?(.*?)\n?</parameter>", re.S)


def _xml_calls(text):
    """Parse textual tool calls from Qwen3-Coder, Qwen3.5, and Llama 3.x."""
    out = []
    for m in _XML_CALL.finditer(text or ""):
        params = _XML_PARAM.findall(m.group(2))
        if params:
            args = {k: v for k, v in params}
        else:                                         # Llama 3.x uses a JSON body.
            obj, _ = parse_args(m.group(2).strip())
            args = obj if isinstance(obj, dict) else {}
            inner = args.get("arguments", args.get("parameters")) if "name" in args else None
            if inner is not None:                     # {"name": ..., "arguments": {...}}
                inner, _ = parse_args(inner)
                args = inner if isinstance(inner, dict) else {}
        out.append((m.group(0), m.group(1), args))
    return out


def extract_text_calls(text, allowed):
    """Extract tool calls the server missed and return the remaining text."""
    calls = []
    cleaned = text or ""
    for whole, name, args in _xml_calls(cleaned):
        if resolve_tool(name, allowed):
            calls.append({"id": "", "name": name, "arguments": args})
            cleaned = cleaned.replace(whole, "")
    if calls:
        return calls, cleaned.strip()
    candidates = []
    for pat in _TEXT_CALL_PATTERNS:
        for m in pat.finditer(cleaned):
            candidates.append((m.group(0), m.group(1)))
    stripped = cleaned.strip()
    if not candidates and stripped.startswith("{") and stripped.endswith("}"):
        candidates.append((stripped, stripped))
    for whole, body in candidates:
        obj, _ = parse_args(body)
        if not isinstance(obj, dict) or not obj.get("name"):
            continue
        if not resolve_tool(obj["name"], allowed):
            continue
        calls.append({"id": "", "name": obj["name"],
                      "arguments": obj.get("arguments", obj.get("parameters", {}))})
        cleaned = cleaned.replace(whole, "")
    return calls, cleaned.strip()


_CODE_WORD = re.compile(r"c[óo]digo|\bcode\b|\bscript|\bmacro|\bpython\b|snippet", re.I)
_SEE_VERB = re.compile(r"\b(mostr|exib|escrev|ensin|explic|imprim)\w*|\bme (d[êáa]|pass[ae]|mand[ae])\b|"
                       r"\bver\b|\bveja\b|\bcomo (seria|fica|ficaria|[ée]|fa[çz]o)\b|"
                       r"\b(show|display|print|write|see|explain)\b", re.I)
_RUN_VERB = re.compile(r"\b(execut|rod[ae]\b|rodar|aplic|run\b|apply\b)\w*", re.I)


def asks_to_see_code(prompt):
    """Detect requests to show code so a displayed code block is not executed."""
    p = (prompt or "").split(CONTEXT_MARK)[-1]
    return bool(_CODE_WORD.search(p) and _SEE_VERB.search(p) and not _RUN_VERB.search(p))


_INTENT = re.compile(r"prop[óo]sit|intencional|separad|como (voc[êe] )?pediu|j[áa] (existia|estava)|"
                     r"mantive|mantenho|deixei|intentional|on purpose|as requested|already existed|kept separate", re.I)
_CLAIM = re.compile(r"corrig|consert|arrum|resolv|ajustei|pronto|feito|\b(fixed|corrected|resolved|done)\b", re.I)


def explains_warning(text):
    """Accept an explanation for a deliberate geometry warning. Reject an empty answer or a
    claim of fixing it without a tool call.
    """
    t = (text or "").strip()
    return bool(t) and (bool(_INTENT.search(t)) or not _CLAIM.search(t))


def warning_items(warn):
    """Split a warning into items, retaining any conditional hint with its item."""
    out = []
    for part in (warn or "").split("; "):
        part = part.strip()
        if not part:
            continue
        if out and part.startswith(("se ", "if ")):
            out[-1] += "; " + part
        else:
            out.append(part)
    return out


def new_warnings(warn, baseline):
    """Return new warnings. A missing visible part always counts."""
    old = set(baseline or ())
    return "; ".join(p for p in warning_items(warn) if p not in old or p in ("nenhuma peça visível", tr('no visible part')))


def showed_code_instead_of_calling(text):
    return bool(code_from_text(text)[0])


def code_from_text(text):
    """Extract an unexecuted FreeCAD Python block and return the remaining text."""
    every = list(re.finditer(r"```(?:python|py)?[ \t]*\n(.*?)```", text or "", re.S))
    blocks = [m for m in every if _looks_like_python(m.group(1))]
    if not blocks:
        return "", text or ""
    code = blocks[-1].group(1).strip()          # The last block is usually the corrected version.
    cleaned = text
    for m in every:
        cleaned = cleaned.replace(m.group(0), "")
    return code, re.sub(r"\n{3,}", "\n\n", cleaned).strip()


class HideTags:
    """Hide textual tool calls while streaming. The runner handles them at the end of the step."""

    PAIRS = (("<tool_call>", "</tool_call>"), ("<function=", "</function>"))

    def __init__(self):
        self.close = None          # Track the closing tag for the current block.
        self.pending = ""

    def feed(self, s):
        s = self.pending + s
        self.pending = ""
        out = []
        while s:
            if self.close is None:
                hits = [(s.find(o), o, c) for o, c in self.PAIRS if s.find(o) >= 0]
                if hits:
                    i, o, c = min(hits)
                    out.append(s[:i])
                    s = s[i + len(o):]
                    self.close = c
                    continue
                keep = max((n for o, _ in self.PAIRS for n in range(1, len(o))
                            if s.endswith(o[:n])), default=0)
                out.append(s[:len(s) - keep])
                self.pending = s[len(s) - keep:]
                break
            i = s.find(self.close)
            if i >= 0:
                s = s[i + len(self.close):]
                self.close = None
                continue
            keep = max((n for n in range(1, len(self.close)) if s.endswith(self.close[:n])), default=0)
            self.pending = s[len(s) - keep:]
            break
        return "".join(out)


class FenceFilter:
    """Hide fenced code blocks while streaming an Agent-mode response."""

    def __init__(self):
        self.inside = False
        self.pending = ""

    def feed(self, s):
        s = self.pending + s
        self.pending = ""
        out = []
        while s:
            i = s.find("```")
            if i < 0:
                keep = 2 if s.endswith("``") else (1 if s.endswith("`") else 0)
                if not self.inside:
                    out.append(s[:len(s) - keep])
                self.pending = s[len(s) - keep:]
                break
            if not self.inside:
                out.append(s[:i])
            self.inside = not self.inside
            s = s[i + 3:]
        return "".join(out)

    def flush(self):
        rest, self.pending = self.pending, ""
        return "" if self.inside else rest


# ---------------------------------------------------------------------------
# streams
# ---------------------------------------------------------------------------

class NdjsonStream:
    """Parse Ollama /api/chat NDJSON into reasoning, text, tool, done, and error events."""

    def __init__(self):
        self.buf = b""

    def feed(self, data):
        self.buf += data
        out = []
        while b"\n" in self.buf:
            line, self.buf = self.buf.split(b"\n", 1)
            out += self._line(line)
        return out

    def flush(self):
        line, self.buf = self.buf, b""
        return self._line(line)

    def _line(self, line):
        line = line.strip()
        if not line:
            return []
        try:
            ev = json.loads(line.decode("utf-8", "replace"))
        except ValueError:
            return [("error", tr('invalid server response: ') + line[:200].decode("utf-8", "replace"))]
        if not isinstance(ev, dict):
            return []
        if ev.get("error"):
            return [("error", str(ev["error"]))]
        out = []
        msg = ev.get("message") or {}
        if msg.get("thinking"):
            out.append(("think", msg["thinking"]))
        if msg.get("content"):
            out.append(("text", msg["content"]))
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function") or {}
            out.append(("tool", {"id": tc.get("id") or "", "name": fn.get("name") or "",
                                 "arguments": fn.get("arguments")}))
        if ev.get("done"):
            out.append(("done", {
                "reason": ev.get("done_reason") or "stop",
                "prompt_tokens": ev.get("prompt_eval_count") or 0,
                "cached_tokens": ev.get("prompt_eval_cached_count") or 0,
                "output_tokens": ev.get("eval_count") or 0,
                "prompt_s": (ev.get("prompt_eval_duration") or 0) / 1e9,
                "output_s": (ev.get("eval_duration") or 0) / 1e9,
                "load_s": (ev.get("load_duration") or 0) / 1e9}))
        return out


class SseStream:
    """Parse streaming OpenAI-compatible /v1/chat/completions responses. Emit assembled tool
    arguments when the stream ends.
    """

    def __init__(self):
        self.buf = b""
        self.calls = {}
        self.reason = None
        self.usage = {}
        self.finished = False

    def feed(self, data):
        self.buf += data
        out = []
        while b"\n" in self.buf:
            line, self.buf = self.buf.split(b"\n", 1)
            out += self._line(line)
        return out

    def flush(self):
        out = self._line(self.buf)
        self.buf = b""
        if not self.finished:
            out += self._finish()
        return out

    def _line(self, line):
        line = line.strip()
        if not line.startswith(b"data:") or self.finished:
            return []
        payload = line[5:].strip()
        if payload == b"[DONE]":
            return self._finish()
        try:
            ev = json.loads(payload.decode("utf-8", "replace"))
        except ValueError:
            return []
        if ev.get("error"):
            err = ev["error"]
            return [("error", err.get("message", str(err)) if isinstance(err, dict) else str(err))]
        if ev.get("usage"):
            self.usage = ev["usage"]
        out = []
        for ch in ev.get("choices") or []:
            d = ch.get("delta") or ch.get("message") or {}
            reasoning = d.get("reasoning_content") or d.get("reasoning")
            if reasoning:
                out.append(("think", reasoning))
            if d.get("content"):
                out.append(("text", d["content"]))
            for tc in d.get("tool_calls") or []:
                idx = tc.get("index", len(self.calls))
                slot = self.calls.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                slot["id"] = slot["id"] or tc.get("id") or ""
                fn = tc.get("function") or {}
                slot["name"] = slot["name"] or fn.get("name") or ""
                args = fn.get("arguments")
                if isinstance(args, str):
                    slot["arguments"] += args
                elif isinstance(args, dict):
                    slot["arguments"] = json.dumps(args, ensure_ascii=False)
            if ch.get("finish_reason"):
                self.reason = ch["finish_reason"]
        return out

    def _finish(self):
        self.finished = True
        out = [("tool", dict(self.calls[i])) for i in sorted(self.calls)]
        out.append(("done", {"reason": {"tool_calls": "stop"}.get(self.reason, self.reason or "stop"),
                             "prompt_tokens": self.usage.get("prompt_tokens", 0),
                             "cached_tokens": 0,
                             "output_tokens": self.usage.get("completion_tokens", 0)}))
        return out


class ThinkSplitter:
    """Separate inline reasoning even if a tag spans two chunks."""

    def __init__(self, inside=False):
        self.inside = inside
        self.pending = ""

    def feed(self, s):
        s = self.pending + s
        self.pending = ""
        out = []
        while s:
            tag = "</think>" if self.inside else "<think>"
            i = s.find(tag)
            if i >= 0:
                if i:
                    out.append(("think" if self.inside else "text", s[:i]))
                s = s[i + len(tag):]
                self.inside = not self.inside
                continue
            keep = 0
            for n in range(min(len(tag) - 1, len(s)), 0, -1):
                if tag.startswith(s[-n:]):
                    keep = n
                    break
            body = s[:len(s) - keep]
            if body:
                out.append(("think" if self.inside else "text", body))
            self.pending = s[len(s) - keep:]
            break
        return out

    def flush(self):
        rest, self.pending = self.pending, ""
        return [("think" if self.inside else "text", rest)] if rest else []


# ---------------------------------------------------------------------------
# History
# ---------------------------------------------------------------------------

def truncate(text, limit=1800):
    """Truncate in the middle to retain the end of a traceback."""
    text = text or ""
    if len(text) <= limit:
        return text
    head = int(limit * 0.6)
    tail = limit - head
    cut = len(text) - head - tail
    return tr('{0}\n…[{1} characters omitted]…\n{2}', text[:head], cut, text[-tail:])


def estimate_tokens(messages):
    total = 0
    for m in messages:
        # Ollama retains the reasoning field for models that consume it.
        total += 6 + (len(m.get("content") or "") + len(m.get("thinking") or "")) // 3
        for c in m.get("tool_calls") or []:
            args = c.get("arguments")
            total += 10 + len(args if isinstance(args, str) else json.dumps(args or {})) // 3
        total += 260 * len(m.get("images") or [])
    return total


def compact(messages, budget):
    """Trim history to the token budget without separating tool calls from results. Drop older
    reasoning, summarize older turns, remove the oldest turns, then shorten old results in
    the current turn.
    """
    if estimate_tokens(messages) <= budget or len(messages) < 3:
        return messages
    last = max((i for i, m in enumerate(messages) if m["role"] == "assistant"), default=-1)
    if any(m.get("thinking") for i, m in enumerate(messages) if i != last):
        messages = [{k: v for k, v in m.items() if k != "thinking"} if (i != last and m.get("thinking")) else m
                    for i, m in enumerate(messages)]
        if estimate_tokens(messages) <= budget:
            return messages
    system, rest = messages[0], messages[1:]
    starts = [i for i, m in enumerate(rest) if m["role"] == "user" and not m.get("_nudge")]
    if not starts:
        return messages
    current = rest[starts[-1]:]
    old_turns = [rest[a:b] for a, b in zip(starts[:-1], starts[1:])]
    slim = []
    for turn in old_turns:
        user = dict(turn[0])
        user.pop("images", None)
        user["content"] = (user.get("content") or "").split(CONTEXT_MARK)[-1]
        finals = [m for m in turn if m["role"] == "assistant" and not m.get("tool_calls")
                  and (m.get("content") or "").strip()]
        pair = [user]
        if finals:
            pair.append({"role": "assistant", "content": finals[-1]["content"]})
        slim.append(pair)
    out = [system] + [m for pair in slim for m in pair] + current
    while slim and estimate_tokens(out) > budget:
        slim.pop(0)
        out = [system] + [m for pair in slim for m in pair] + current
    if estimate_tokens(out) > budget:
        tool_idx = [i for i, m in enumerate(out) if m["role"] == "tool"]
        for i in tool_idx[:-2]:
            out[i] = dict(out[i], content=tr('[Older tool result omitted to fit the model’s context]'))
    return out


# ---------------------------------------------------------------------------
# Server-specific message formats
# ---------------------------------------------------------------------------
# Internal format:
#   {"role": "user", "content": str, "images": [b64...]}
#   {"role": "assistant", "content": str, "thinking": str, "tool_calls": [{"id","name","arguments": dict}]}
#   {"role": "tool", "tool_call_id": str, "name": str, "content": str}

def to_ollama(messages):
    out = []
    for m in messages:
        if m["role"] == "assistant":
            msg = {"role": "assistant", "content": m.get("content") or ""}
            if m.get("thinking"):
                msg["thinking"] = m["thinking"]
            if m.get("tool_calls"):
                msg["tool_calls"] = [{"id": c["id"], "function": {"name": c["name"], "arguments": c["arguments"]}}
                                     for c in m["tool_calls"]]
            out.append(msg)
        elif m["role"] == "tool":
            out.append({"role": "tool", "content": m["content"], "tool_name": m.get("name", ""),
                        "tool_call_id": m.get("tool_call_id", "")})
        else:
            msg = {"role": m["role"], "content": m.get("content") or ""}
            if m.get("images"):
                msg["images"] = list(m["images"])
            out.append(msg)
    return out


def to_openai(messages):
    out = []
    for m in messages:
        if m["role"] == "assistant":
            msg = {"role": "assistant", "content": m.get("content") or ""}
            if m.get("tool_calls"):
                msg["tool_calls"] = [{"id": c["id"], "type": "function", "function": {
                    "name": c["name"], "arguments": json.dumps(c["arguments"], ensure_ascii=False)}}
                    for c in m["tool_calls"]]
            out.append(msg)
        elif m["role"] == "tool":
            out.append({"role": "tool", "tool_call_id": m.get("tool_call_id", ""), "content": m["content"]})
        elif m.get("images"):
            parts = [{"type": "text", "text": m.get("content") or ""}]
            parts += [{"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + b}}
                      for b in m["images"]]
            out.append({"role": m["role"], "content": parts})
        else:
            out.append({"role": m["role"], "content": m.get("content") or ""})
    return out


def ollama_body(model, messages, tools, think, cfg):
    body = {"model": model, "messages": to_ollama(messages), "stream": True,
            "keep_alive": cfg.get("keep_alive", "30m"),
            "options": {"num_ctx": int(cfg.get("num_ctx", 8192)),
                        "num_predict": int(cfg.get("num_predict", 1536)),
                        "temperature": float(cfg.get("temperature", 0.2))}}
    if tools:
        body["tools"] = tools
    if think is not None:
        body["think"] = think
    return body


def openai_body(model, messages, tools, think, cfg):
    msgs = to_openai(messages)
    body = {"model": model, "messages": msgs, "stream": True,
            "temperature": float(cfg.get("temperature", 0.2)),
            "max_tokens": int(cfg.get("num_predict", 1536)),
            "stream_options": {"include_usage": True}}
    if think is False and "qwen3" in model.lower():
        # Set Qwen3's soft switch in the system prompt to preserve the cache across steps.
        # Without a system message, use the last user message. llama.cpp and vLLM also read the keyword argument.
        idx = next((i for i in range(len(msgs) - 1, -1, -1)
                    if msgs[i]["role"] == "user" and isinstance(msgs[i]["content"], str)), None)
        if msgs and msgs[0]["role"] == "system" and isinstance(msgs[0]["content"], str):
            idx = 0
        if idx is not None:
            msgs[idx] = dict(msgs[idx], content=msgs[idx]["content"] + " /no_think")
        body["chat_template_kwargs"] = {"enable_thinking": False}
    if tools:
        body["tools"] = tools
    return body


# ---------------------------------------------------------------------------
# Model capabilities
# ---------------------------------------------------------------------------

def model_info(name, show):
    """Summarize Ollama /api/show model metadata."""
    caps = set(show.get("capabilities") or [])
    think = show.get("thinking")
    values = think.get("values") if isinstance(think, dict) else None
    if values is None:
        values = [False, True] if "thinking" in caps else []
    ctx = next((v for k, v in (show.get("model_info") or {}).items() if k.endswith(".context_length")), 0)
    det = show.get("details") or {}
    return {"name": name, "tools": "tools" in caps, "vision": "vision" in caps,
            "thinking": list(values), "ctx": int(ctx or 0),
            "size": det.get("parameter_size", ""), "family": det.get("family", "")}


def think_param(info, mode, plan):
    """Return Ollama's think setting, or None to omit it. Auto only enables thinking in Plan
    mode.
    """
    values = info.get("thinking") or []
    if not values:
        return None
    levels = [v for v in values if isinstance(v, str)]
    if levels:                                           # Reasoning levels: gpt-oss (low/medium/high) and qwen3.8 (False/low/…/xhigh).
        wants = mode == "on" or (mode == "auto" and plan)
        if not wants and False in values:                # qwen3.8 can disable thinking.
            return False
        if not wants:
            return "low" if "low" in levels else levels[0]
        if mode == "on":
            return "high" if "high" in levels else ("xhigh" if "xhigh" in levels else levels[-1])
        return "medium" if "medium" in levels else levels[len(levels) // 2]
    if all(v is True for v in values):                   # Some models always reason (for example, qwen3:4b 2507).
        return True
    return mode == "on" or (mode == "auto" and plan)


def openai_think(mode, plan):
    """Use the reasoning preference for OpenAI-compatible servers that do not report model
    capabilities.
    """
    return mode == "on" or (mode == "auto" and plan)


PREFERRED = ("qwen3:8b", "qwen2.5:7b", "qwen3:4b-instruct", "qwen2.5:3b", "llama3.1:8b", "qwen3:4b")


def rank_models(infos):
    """Rank models that support tools."""
    def score(i):
        pref = next((n for n, p in enumerate(PREFERRED) if i["name"].startswith(p)), len(PREFERRED))
        only_thinks = bool(i["thinking"]) and all(v is True for v in i["thinking"])
        return (only_thinks, pref, i["name"])
    return sorted((i for i in infos if i["tools"]), key=score)


def model_label(info):
    bits = [info.get("size") or ""]
    if info["thinking"] and all(v is True for v in info["thinking"]):
        bits.append(tr('always reasons, slow'))
    if info["vision"]:
        bits.append(tr('supports images'))
    bits = [b for b in bits if b]
    return info["name"] + (f"  ({', '.join(bits)})" if bits else "")
