"""Run local agent tools on FreeCAD's GUI thread. These tools also work in freecadcmd for tests
without a GUI.
"""

from chatcad_i18n import tr

import contextlib
import io
import itertools
import linecache
import math
import os
import re
import shutil
import sys
import tempfile
import time
import traceback
import unicodedata

import FreeCAD as App

try:
    import FreeCADGui as Gui
    if not App.GuiUp:
        Gui = None
except ImportError:
    Gui = None

import chatcad_llm as L

SHEET = "Parametros"
CODE_TIMEOUT = 120         # Seconds. Applies to Python loops, not long native OCC operations.
MAX_LINES = 3_000_000      # Maximum agent Python lines per step
DIM_PROPS = ("Length", "Width", "Height", "Radius", "Radius1", "Radius2", "Angle", "Size",
             "Thickness", "Value")
PLACEMENT_KEYS = {"x": "Placement.Base.x", "y": "Placement.Base.y", "z": "Placement.Base.z",
                  "angulo": "Placement.Rotation.Angle"}
EXPR_WORDS = {"mm", "cm", "m", "km", "um", "in", "ft", "deg", "rad", "gon", "pi", "e", "abs", "sin",
              "cos", "tan", "asin", "acos", "atan", "atan2", "sqrt", "pow", "min", "max", "round",
              "trunc", "floor", "ceil", "mod", "hypot", "exp", "log", "log10", "cath", "sum", "average"}
NO_HIDE_LINKS = {"AttachmentSupport", "Support", "ExpressionEngine", "Group", "Origin"}
PROTECTED = {"App", "FreeCAD", "Gui", "FreeCADGui", "Part", "Vector", "math", "doc", "param", "liga", "sel",
             "arestas", "arredonda"}
AGENT_PREFIX = "<agente-"  # Synthetic filename prefix for agent code in tracebacks
ANGLE_WORDS = r"(^|_)(ang|angulo|angle|grau|graus|inclinacao|rotacao)\d*(_|$)"
_runs = itertools.count(1)


# ---------------------------------------------------------------------------
# Utilities
# ---------------------------------------------------------------------------

def make_alias(nome):
    s = unicodedata.normalize("NFKD", str(nome)).encode("ascii", "ignore").decode().lower()
    s = re.sub(r"[^a-z0-9_]+", "_", s).strip("_") or "p"
    if s[0].isdigit():
        s = "p_" + s
    return s[:40]


def default_unit(alias):
    if re.match(r"^(n|num|numero|qtd|quant|quantidade)(_|$)", alias):
        return ""
    if re.search(ANGLE_WORDS, alias):         # Match whole words so an alias containing a unit name still works.
        return "deg"
    return "mm"


def _num_text(v):
    """Format at full precision rather than truncating with the default g precision."""
    if isinstance(v, bool):
        v = int(v)
    if isinstance(v, float) and v.is_integer() and abs(v) < 1e15:
        v = int(v)                           # 60.0 -> "60"
    return repr(v)


def cell_text(valor, alias, unidade=None):
    """Return spreadsheet content as an expression, such as "=40 mm"."""
    if isinstance(valor, bool):
        valor = int(valor)
    if isinstance(valor, (int, float)):
        unit = default_unit(alias) if unidade is None else unidade
        return f"={_num_text(valor)} {unit}".rstrip()
    s = str(valor).strip().replace("°", " deg")
    if not s:
        raise ValueError(tr('empty value'))
    if s.startswith("="):
        return s
    if re.fullmatch(r"-?\d+(?:[.,]\d+)?", s):
        return cell_text(float(s.replace(",", ".")), alias, unidade)
    return "=" + re.sub(r"(\d),(\d)", r"\1.\2", s)    # Examples: "45 mm", "30 deg", "width / 2"


def _num(v):
    return float(getattr(v, "Value", v))


def _fmt_q(v):
    """Format with a decimal point so the model can read values consistently."""
    if hasattr(v, "Value") and hasattr(v, "Unit"):
        try:
            units = App.Units
            suffix = {str(units.Length): " mm", str(units.Angle): " deg"}.get(str(v.Unit), "")
            if suffix or str(v.Unit) == str(units.Unit()):
                return f"{v.Value:.6g}{suffix}"
        except Exception:
            pass
        return v.UserString
    if isinstance(v, float):
        return f"{v:.6g}"
    return str(v)


def _err_text(e):
    """FreeCADError sometimes supplies a dict in args[0]."""
    if e.args and isinstance(e.args[0], dict):
        return e.args[0].get("sErrMsg") or str(e.args[0])
    return str(e) or type(e).__name__


_PLACEMENT_HINT = (tr('Set Placement to App.Placement(App.Vector(x, y, z), App.Rotation()). To translate without rotating, use obj.Placement.Base = App.Vector(x, y, z) with numbers, or liga(obj, x="...", y="...", z="...") to follow parameters.'))

ERROR_HINTS = (   # Hints for errors returned by OCC and FreeCAD.
    ("Not enough shape objects linked", tr('Part::MultiFuse needs at least two shapes in Shapes. For a single shape, assign it directly to Tool (peca.Tool = furo).')),
    ("graph must be a DAG", tr('Circular dependency: an object points to itself through Base or Tool.')),
    ("Base shape is null", tr('Base is empty or points to the object itself.')),
    ("Tool shape is null", tr('Tool is empty or points to the object itself.')),
    ("command not done", tr('The Boolean operation failed. The tool must pass through the part. Make it 1 mm taller or longer and check its position.')),
    ("Resulting shape is null", tr('The operation left an empty shape. Check the dimensions and positions.')),
    ("Linked shape object is empty", tr('A linked object is empty. Check Base, Tool, and Shapes.')),
    # Common Python errors from local models.
    ("three floats, tuple or Vector expected", tr('Vector and Placement need numbers. Use App.Vector(0, 37, 0), or use liga(obj, x="width - margin", y="...", z="...") to follow parameters.')),
    ("matrix or placement expected", _PLACEMENT_HINT),          # App.Placement(...) with invalid arguments
    ("must be 'matrix' or 'placement'", _PLACEMENT_HINT),       # obj.Placement = App.Vector(...)
    ("has no attribute 'Radius'", tr('Part::Fillet has no Radius property. Set the radius in Edges: f.Base = obj; f.Edges = [(edge_number, radius, radius), ...]. Get the edge numbers with get_document and objeto="Name".')),
)


def error_hint(msg):
    for key, hint in ERROR_HINTS:
        if key.lower() in (msg or "").lower():
            return tr(' -> Tip: {0}', hint)
    return ""


def object_error(o):
    try:
        states = [str(s) for s in (o.State or [])]
    except Exception:
        states = []
    bad = [s for s in states if s.lower() in ("invalid", "error")]
    try:
        valid = o.isValid()
    except Exception:
        valid = True
    if valid and not bad:
        return ""
    try:
        reason = o.getStatusString()
    except Exception:
        reason = ""
    return reason or ", ".join(states) or tr('error')


class AgentTimeout(BaseException):
    """Signal a line or time limit. Inherit from BaseException so a normal except Exception
    cannot swallow it. The trace also records the timeout because a bare except can swallow
    the exception and disable tracing.
    """


@contextlib.contextmanager
def deadline(seconds, max_lines=3_000_000, prefix=AGENT_PREFIX):
    """Track line count and time only in agent frames, including functions from earlier steps
    and FeaturePython.execute during recompute. This limits Python loops without charging
    individual OCC operations against the line limit. Return {"fired": bool}.
    """
    end = time.monotonic() + seconds
    count = [0]
    state = {"fired": False}

    def local(frame, event, arg):
        if event == "line":
            count[0] += 1
            if count[0] > max_lines or (count[0] % 1000 == 0 and time.monotonic() > end):
                state["fired"] = True
                raise AgentTimeout(tr('The code ran too long ({0} lines). Check for an infinite loop.', count[0]))
        return local

    def tracer(frame, event, arg):
        return local if frame.f_code.co_filename.startswith(prefix) else None

    old = sys.gettrace()
    sys.settrace(tracer)
    try:
        yield state
    finally:
        sys.settrace(old)


def short_traceback(e, filename):
    frames = [f for f in traceback.extract_tb(e.__traceback__) if f.filename == filename]
    where = ""
    if frames:
        f = frames[-1]
        where = tr(' (line {0}: {1})', f.lineno, (f.line or '').strip()[:140])
    name = "TimeoutError" if isinstance(e, AgentTimeout) else type(e).__name__
    return f"{name}: {_err_text(e)}{where}"


def find_alias(sh, nome):
    """Find the existing spreadsheet alias in any column. param() appends _p when FreeCAD
    rejects a reserved unit alias.
    """
    if sh is None:
        return None
    base = make_alias(nome)
    for a in dict.fromkeys((str(nome), base, base + "_p")):
        try:
            if sh.getCellFromAlias(a):
                return a
        except Exception:
            pass
    return None


def _cell_col_row(cell):
    m = re.fullmatch(r"([A-Z]+)(\d+)", cell or "")
    return (m.group(1), int(m.group(2))) if m else (None, None)


def _cell_unit(sh, alias):
    """Return the cell's current unit (mm, deg, empty for unitless, or None for another unit)."""
    try:
        v = getattr(sh, alias)
    except Exception:
        return None
    if isinstance(v, (int, float)):
        return ""
    unit = getattr(v, "Unit", None)
    if unit is None:
        return None
    units = App.Units
    return {str(units.Length): "mm", str(units.Angle): "deg", str(units.Unit()): ""}.get(str(unit))


def _object_names(d):
    try:
        return frozenset(o.Name for o in d.Objects)
    except Exception:
        return None


def _undo_state(d):
    try:
        return d.UndoCount, tuple(d.UndoNames)
    except Exception:
        return None


def _mtime(path):
    try:
        return os.path.getmtime(path) if path else None
    except OSError:
        return None


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------

class FreeCADTools:
    def __init__(self, timeout=CODE_TIMEOUT, max_lines=MAX_LINES):
        self.timeout = timeout
        self.max_lines = max_lines
        self.reset()

    def _fixed_ns(self):
        import Part
        return {"App": App, "FreeCAD": App, "Gui": Gui, "FreeCADGui": Gui, "Part": Part, "Vector": App.Vector,
                "Placement": App.Placement, "Rotation": App.Rotation, "math": math, "param": self.param,
                "liga": self.liga, "arestas": self.arestas, "arredonda": self.arredonda}

    def reset(self):
        """Reset the code namespace for a new chat. Variables persist across steps within a chat."""
        self.ns = {"__name__": "__main__", **self._fixed_ns()}
        self.turn = None

    def _restore_ns(self, snapshot):
        """Restore the namespace after rollback so it does not retain deleted objects or
        rejected parameter values.
        """
        self.ns.clear()
        self.ns.update(snapshot)

    # Turn state
    def begin_turn(self, user_text, backup=True, selection=True):
        words = [w for w in re.findall(r"[a-zA-ZÀ-ú0-9]+", user_text.split(L.CONTEXT_MARK)[-1])
                 if len(w) > 2][:4]
        active = App.ActiveDocument
        self.turn = {"slug": make_alias("-".join(words)).replace("_", "-")[:30] or "mudanca",
                     "backup": backup, "backed_up": False, "steps": [], "changed": False,
                     "doc": active.Name if active else None,     # Pinned turn document
                     "docs": set(),                              # Documents modified during the turn
                     "selection": selection}                     # False when the user excludes the selection.

    def end_turn(self, save=True):
        """Save only existing files changed in this turn. The user may have switched tabs
        during the turn.
        """
        t = self.turn
        if not (t and t["changed"] and save):
            return ""
        docs = App.listDocuments()
        saved, errors = [], []
        for name in sorted(t.get("docs") or ()):
            d = docs.get(name)
            if d is None or not d.FileName:
                continue
            try:
                d.save()
                saved.append(os.path.basename(d.FileName))
            except Exception as e:
                errors.append(f"{os.path.basename(d.FileName)}: {_err_text(e)}")
        if errors:
            return tr('Could not save the document: ') + "; ".join(errors)
        return tr('Document saved ({0}).', ', '.join(saved)) if saved else ""

    def _ensure_doc(self):
        doc = App.ActiveDocument
        if doc is None:
            doc = App.newDocument("Peca")
            if Gui is not None:
                Gui.SendMsgToActiveView("ViewFit")
        return doc

    def _turn_doc(self):
        """Return the document that was active at the start of the turn."""
        t = self.turn
        name = t.get("doc") if t else None
        doc = App.listDocuments().get(name) if name else None
        if doc is None:
            doc = self._ensure_doc()
            if t is not None:
                t["doc"] = doc.Name
        return doc

    def _current_doc(self):
        """Read the turn's document if it is still open, or fall back to the active document."""
        t = self.turn
        name = t.get("doc") if t else None
        return (App.listDocuments().get(name) if name else None) or App.ActiveDocument

    def _backup(self, doc):
        """Back up the current file before the first change. Report a failed backup in the
        result without aborting the step.
        """
        t = self.turn
        if not t or not t["backup"] or t["backed_up"]:
            return ""
        t["backed_up"] = True
        path = doc.FileName
        if not path or not os.path.exists(path):
            return ""
        base, ext = os.path.splitext(path)
        dst = f"{base}.antes-{t['slug']}{ext}"
        n = 2
        while os.path.exists(dst):
            dst = f"{base}.antes-{t['slug']}-{n}{ext}"
            n += 1
        try:
            shutil.copy2(path, dst)
        except OSError as e:
            t["backup_note"] = tr('(Could not create a backup: {0})', e.strerror or e)
            return ""
        return dst

    def _drop_backup(self, dst, path, mtime):
        """Discard a new backup if the step made no changes, unless the file was saved during
        the step.
        """
        if not dst or _mtime(path) != mtime:
            return
        try:
            os.remove(dst)
        except OSError:
            return
        if self.turn:
            self.turn["backed_up"] = False

    def _mark_changed(self, names):
        t = self.turn
        if t is None or not names:
            return ""
        t["changed"] = True
        t.setdefault("docs", set()).update(names)
        return t.pop("backup_note", "")

    # Step transactions
    def _open_step(self, doc, name):
        """Open an application transaction for any document touched by this step. Temporarily
        enable undo where needed for rollback.
        """
        docs = App.listDocuments()
        step = {"doc": doc, "tid": 0, "undo_off": [], "docs": set(docs),
                "undo": {n: _undo_state(d) for n, d in docs.items()},
                "objs": {n: _object_names(d) for n, d in docs.items()}}
        for d in docs.values():
            try:
                if not d.UndoMode:
                    d.UndoMode = 1
                    step["undo_off"].append(d)
            except Exception:
                pass
        try:
            step["tid"] = App.setActiveTransaction(name[:70]) or 0
        except Exception:
            step["tid"] = 0
        if not step["tid"]:
            try:
                doc.openTransaction(name[:70])       # Without an application transaction, track only the turn's document.
            except Exception:
                pass
        return step

    def _close_step(self, step, abort):
        """Commit or roll back the transaction and return the names of affected documents."""
        docs = App.listDocuments()
        pending = {n for n, d in docs.items() if getattr(d, "HasPendingTransaction", False)}
        try:
            if step["tid"]:
                App.closeActiveTransaction(abort, step["tid"])
            elif abort:
                step["doc"].abortTransaction()
            else:
                step["doc"].commitTransaction()
        except Exception:
            pass
        changed = set()
        for n, d in App.listDocuments().items():
            if n not in step["docs"] or _object_names(d) != step["objs"].get(n):
                changed.add(n)
            elif n in pending or _undo_state(d) != step["undo"].get(n):
                # FreeCAD creates an empty undo reference in the active document when a different document changes.
                # That reference does not count as a change to the active document.
                top = (d.UndoNames or [""])[0]
                if not str(top).startswith("-> "):
                    changed.add(n)
        for d in step["undo_off"]:
            try:
                d.UndoMode = 0
            except Exception:
                pass
        if abort:
            for n in set(App.listDocuments()) - step["docs"]:     # Documents created during the step
                try:
                    App.closeDocument(n)
                except Exception:
                    pass
            return set()
        return changed

    def dispatch(self, name, args):
        """Return (ok, text_for_model, png_images)."""
        if name == "run_python":
            return self.run_python(args["code"], args.get("resumo", ""))
        if name == "get_document":
            return True, self.document_text(args.get("objeto", "")), []
        if name == "set_parameter":
            return self.set_parameter(args["nome"], args["valor"], args.get("descricao", ""))
        if name == "view_screenshot":
            png, err = self.screenshot(args.get("vista", "isometrica"))
            return (True, tr('Attached an image of the 3D view.'), [png]) if png else (False, err, [])
        return False, tr('Unknown tool: {0}', name), []

    # --- run_python --------------------------------------------------------------
    def run_python(self, code, resumo=""):
        doc = self._turn_doc()                    # Pin the document even if the user switches tabs mid-turn.
        mtime = _mtime(doc.FileName)
        backup = self._backup(doc)
        ns_before = dict(self.ns)
        self.ns.update(self._fixed_ns())          # Restore helpers the last step may have overwritten.
        self.ns["doc"] = doc
        self.ns["sel"] = self.selection()
        before = {o.Name for o in doc.Objects}
        broken_before = {o.Name for o in doc.Objects if object_error(o)}
        docs_before = set(App.listDocuments())
        fname = f"{AGENT_PREFIX}{next(_runs)}>"
        linecache.cache[fname] = (len(code), None, code.splitlines(True), fname)   # Register source lines for tracebacks.
        out = io.StringIO()
        step = self._open_step(doc, "Chat CAD: " + (resumo or tr('agent step')))
        t0 = time.monotonic()
        error = ""
        try:
            compiled = compile(code, fname, "exec")
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out), \
                    deadline(self.timeout, self.max_lines) as dl:
                exec(compiled, self.ns)
            if dl["fired"]:                       # A bare except suppressed the timeout.
                error = tr('TimeoutError: The code ran too long (possible infinite loop) and an except clause suppressed the time limit.')
        except SyntaxError as e:
            error = tr('SyntaxError on line {0}: {1}: {2}', e.lineno, e.msg, (e.text or '').strip()[:140])
        except (Exception, SystemExit, AgentTimeout) as e:   # Report errors without raising into FreeCAD.
            error = short_traceback(e, fname)
            error += error_hint(error)
        printed = L.truncate(out.getvalue().strip(), 900)
        if not error:
            # Roll back if recomputing introduces a new error.
            # This prevents retries from accumulating broken geometry.
            try:
                with deadline(self.timeout, self.max_lines):   # The agent's FeaturePython.execute may fail here.
                    doc.recompute()
                broken = [o for o in doc.Objects if o.Name not in broken_before and object_error(o)]
            except (Exception, AgentTimeout) as e:
                broken, error = [], tr('Recompute failed: {0}', _err_text(e))
            if broken:
                error = tr('The code ran, but recompute failed: ') + "; ".join(
                    f"{o.Name} ({o.TypeId}): {object_error(o)}{error_hint(object_error(o))}" for o in broken[:3])
        if error:
            self._abort_step(step, doc, before, ns_before, backup, mtime)
            text = tr('ERROR: {0}\n', error)
            if printed:
                text += tr('Output before the error:\n{0}\n', printed)
            text += tr('The step was undone. Correct the code and call run_python again.')
            return False, text, []
        try:
            new = [o for o in doc.Objects if o.Name not in before]
            hidden = self._auto_hide(doc, new)
        except Exception as e:
            self._abort_step(step, doc, before, ns_before, backup, mtime)
            return False, tr('Recompute error: {0}. The document was left unchanged.', _err_text(e)), []
        changed = self._close_step(step, abort=False)
        removed = before - {o.Name for o in doc.Objects}
        if new or removed:
            changed.add(doc.Name)
        backup_note = self._mark_changed(changed)
        if not changed:                           # Read-only steps do not need a backup or autosave.
            self._drop_backup(backup, doc.FileName, mtime)
            backup = ""
        lines = [f"OK ({time.monotonic() - t0:.1f} s)."]
        if printed:
            lines.append(tr('Output:\n') + printed)
        if new or removed:
            parts = [f"+{o.Name} ({o.TypeId})" for o in new[:12]] + [f"-{n}" for n in sorted(removed)[:6]]
            lines.append(tr('Changes: ') + ", ".join(parts))
        if hidden:
            lines.append("Ocultei (auxiliares): " + ", ".join(hidden))
        created_docs = set(App.listDocuments()) - docs_before
        if created_docs:
            lines.append(tr('You created a new document ({0}). Use doc instead of App.newDocument().', ', '.join(created_docs)))
        lines.append(self.verification(doc))
        lines += self.cut_hints(doc, {o.Name for o in new})
        params = self.params_text(doc)
        if params:
            lines.append(params)
        if backup:
            lines.append(tr('(Backup saved: {0})', os.path.basename(backup)))
        if backup_note:
            lines.append(backup_note)
        return True, "\n".join(lines), []

    def _abort_step(self, step, doc, before, ns_before, backup, mtime):
        """Undo the entire step, including transactions, newly created documents, and the code
        namespace.
        """
        self._close_step(step, abort=True)
        try:
            self._remove_new(doc, before)         # Also clean up when opening a transaction failed.
            doc.recompute()
        except Exception:
            pass
        self._restore_ns(ns_before)
        self._drop_backup(backup, doc.FileName, mtime)

    def _remove_new(self, doc, before):
        """Remove objects created by a step in dependency order when undo is unavailable."""
        for o in reversed([o for o in doc.Objects if o.Name not in before]):
            try:
                doc.removeObject(o.Name)
            except Exception:
                pass

    def _auto_hide(self, doc, new):
        """Hide objects consumed as Base, Tool, or Shapes by the new features, matching
        FreeCAD's behavior.
        """
        hidden = []
        for parent in new:
            if parent.TypeId.startswith(("Spreadsheet::", "App::", "Sketcher::")):
                continue
            for prop in parent.PropertiesList:
                if prop in NO_HIDE_LINKS:
                    continue
                try:
                    if not parent.getTypeIdOfProperty(prop).startswith("App::PropertyLink"):
                        continue
                    value = getattr(parent, prop)
                except Exception:
                    continue
                for child in _linked_objects(value):
                    if child is parent or not hasattr(child, "Shape") or not child.Visibility:
                        continue
                    if _in_body(child):
                        continue
                    child.Visibility = False
                    hidden.append(child.Name)
        return sorted(set(hidden))

    # Verification and inspection
    def final_parts(self, doc):
        out = []
        for o in doc.Objects:
            if not getattr(o, "Visibility", False) or o.TypeId.startswith(("Spreadsheet::", "App::", "Sketcher::")):
                continue
            if _in_body(o):
                continue
            shape = getattr(o, "Shape", None)
            if shape is None or shape.isNull():
                continue
            out.append(o)
        return out

    def verification(self, doc):
        errors = [f"{o.Name}: {object_error(o)}" for o in doc.Objects if object_error(o)]
        lines = []
        if errors:
            lines.append(tr('OBJECTS WITH ERRORS: ') + "; ".join(errors[:5]))
        finals = self.final_parts(doc)
        if not finals:
            lines.append(tr('Verification: no visible part.'))
        for o in finals[:4]:
            s = o.Shape
            bb = s.BoundBox
            if not s.isValid():
                state = tr('INVALID SHAPE')
            elif len(s.Solids) == 1:
                state = tr('one valid solid')
            elif not s.Solids:
                state = tr('NO SOLID (faces or edges only)')
            else:
                state = tr('{0} SEPARATE SOLIDS (expected 1)', len(s.Solids))
            lines.append(tr('Verification: {0} "{1}": {2}, {3} × {4} × {5} mm, volume {6} mm³', o.Name, o.Label, state, format(bb.XLength, '.1f'), format(bb.YLength, '.1f'), format(bb.ZLength, '.1f'), format(s.Volume, '.0f')))
        if len(finals) > 1:
            lines.append(tr('Warning: {0} parts are visible ({1}). If the model should be one part, join them with Part::Fuse or cut with Part::Cut.', len(finals), ', '.join((o.Name for o in finals[:6]))))
        return "\n".join(lines)

    def cut_hints(self, doc, names):
        """Flag partial XY cuts by comparing the tool with its intersection with the base.
        Extra height in Z does not count as an out-of-bounds cut.
        """
        out = []
        for o in doc.Objects:
            if o.Name not in names or o.TypeId != "Part::Cut" or object_error(o):
                continue
            base, tool = getattr(o, "Base", None), getattr(o, "Tool", None)
            try:
                if len(tool.Shape.Faces) > 200:          # Skip costly checks on large patterns.
                    continue
                t = tool.Shape.BoundBox
                c = base.Shape.common(tool.Shape).BoundBox
            except Exception:
                continue
            eps = 1e-3
            inside = (c.XMin <= t.XMin + eps and c.XMax >= t.XMax - eps and
                      c.YMin <= t.YMin + eps and c.YMax >= t.YMax - eps)
            if not inside:
                out.append(tr('Warning: {0} extends beyond {1} in X or Y, so it only makes a partial cut. For an internal hole, check x and y (Part::Cylinder uses the base center; Part::Box uses the corner).', tool.Name, base.Name))
        return out[:3]

    def final_warnings(self):
        """Return geometry problems the model must address before its final response."""
        doc = self._current_doc()
        if doc is None or not (self.turn and self.turn.get("changed")):
            return ""
        problems = [f"{o.Name}: {object_error(o)}" for o in doc.Objects if object_error(o)]
        finals = self.final_parts(doc)
        if not finals:
            problems.append(tr('no visible part'))
        elif len(finals) > 1:
            problems.append(tr('{0} separate visible parts ({1}); if the request called for a single part, cut with Part::Cut or join with Part::Fuse', len(finals), ', '.join((o.Name for o in finals[:5]))))
        for o in finals[:4]:
            if not o.Shape.isValid() or len(o.Shape.Solids) != 1:
                problems.append(tr('{0} is not a single valid solid', o.Name))
        return "; ".join(problems)

    def document_text(self, objeto=""):
        doc = self._current_doc()
        if doc is None:
            return tr('No document is open. run_python creates one automatically.')
        if objeto:
            return self.object_detail(doc, objeto)
        lines = [f"Documento: {doc.Name}" + (f" ({doc.FileName})" if doc.FileName else tr(' (unsaved)'))]
        params = self.params_text(doc)
        lines.append(params or tr('No Parametros spreadsheet.'))
        objs = [o for o in doc.Objects if not o.TypeId.startswith(("App::Origin", "App::Line", "App::Plane"))]
        lines.append(f"Objetos ({len(objs)}):")
        for o in objs[:30]:
            lines.append("- " + self.object_line(o))
        if len(objs) > 30:
            lines.append(tr('…and {0} more objects', len(objs) - 30))
        sel = self.selection_text()
        if sel:
            lines.append(sel)
        return L.truncate("\n".join(lines), 2500)

    def context_text(self):
        """Build brief per-request context to save a get_document call."""
        doc = self._current_doc()
        if doc is None:
            return tr('No document is open (run_python creates one).')
        lines = [tr('Active document: {0}', doc.Name) + (tr(" (saved)") if doc.FileName else tr(' (unsaved)'))]
        params = self.params_text(doc)
        if params:
            lines.append(params)
        finals = self.final_parts(doc)
        if finals:
            lines.append(tr('Visible parts: ') + "; ".join(
                f'{o.Name} "{o.Label}" {o.Shape.BoundBox.XLength:.1f} x {o.Shape.BoundBox.YLength:.1f} x '
                f'{o.Shape.BoundBox.ZLength:.1f} mm' for o in finals[:4]))
        if doc.Objects:
            lines.append(tr('Total objects: {0} (details: get_document).', len(doc.Objects)))
        else:
            lines.append(tr('The document is empty.'))
        sel = self.selection_text()
        if sel:
            lines.append(sel)
        return "\n".join(lines)

    def object_line(self, o):
        bits = [f'{o.Name} "{o.Label}" {o.TypeId}', tr('visible') if getattr(o, "Visibility", False) else tr('hidden')]
        exprs = dict(getattr(o, "ExpressionEngine", []) or [])
        dims = []
        for p in DIM_PROPS:
            if p in o.PropertiesList:
                try:
                    v = _fmt_q(getattr(o, p))
                except Exception:
                    continue
                dims.append(f"{p}={v}" + (f" [{exprs[p]}]" if p in exprs else ""))
        if dims:
            bits.append(", ".join(dims))
        others = [f"{k}=[{v}]" for k, v in exprs.items() if k not in DIM_PROPS][:4]
        if others:
            bits.append(", ".join(others))
        shape = getattr(o, "Shape", None)
        if shape is not None and not o.TypeId.startswith("Spreadsheet") and not shape.isNull():
            bb = shape.BoundBox
            bits.append(tr('bounding box {0} × {1} × {2} mm', format(bb.XLength, '.1f'), format(bb.YLength, '.1f'), format(bb.ZLength, '.1f')))
        err = object_error(o)
        if err:
            bits.append(tr('ERROR: ') + err)
        return " · ".join(bits)

    def object_detail(self, doc, name):
        o = doc.getObject(name) or next(iter(doc.getObjectsByLabel(name)), None)
        if o is None:
            return tr("Object '{0}' does not exist. Objects: ", name) + ", ".join(x.Name for x in doc.Objects[:40])
        lines = [self.object_line(o)]
        shape = getattr(o, "Shape", None)
        if shape is None or shape.isNull():
            return lines[0]
        lines.append("Faces:")
        for i, f in enumerate(shape.Faces[:40], 1):
            c = f.CenterOfMass
            kind = type(f.Surface).__name__
            try:
                u, v = f.Surface.parameter(c)
                n = f.normalAt(u, v)
                normal = f", normal ({n.x:.2f}, {n.y:.2f}, {n.z:.2f})"
            except Exception:
                normal = ""
            lines.append(tr('  Face{0}: {1}, area {2}, center ({3}, {4}, {5}){6}', i, kind, format(f.Area, '.1f'), format(c.x, '.1f'), format(c.y, '.1f'), format(c.z, '.1f'), normal))
        lines.append(tr('Edges (use these numbers in Part::Fillet):'))
        for i, e in enumerate(shape.Edges[:60], 1):
            a, b = e.Vertexes[0].Point, e.Vertexes[-1].Point
            kind = type(e.Curve).__name__
            extra = f", raio {e.Curve.Radius:.1f}" if hasattr(e.Curve, "Radius") else ""
            lines.append(tr('  {0}: {1}{2}, {3} mm, from ({4}, {5}, {6}) to ({7}, {8}, {9})', i, kind, extra, format(e.Length, '.1f'), format(a.x, '.1f'), format(a.y, '.1f'), format(a.z, '.1f'), format(b.x, '.1f'), format(b.y, '.1f'), format(b.z, '.1f')))
        return L.truncate("\n".join(lines), 3500)

    def selection(self):
        if Gui is None or (self.turn and not self.turn.get("selection", True)):
            return []                             # Exclude the selection from context, get_document, and sel when the user ignores it.
        try:
            out = []
            for s in Gui.Selection.getSelectionEx("", 0):
                subs = list(s.SubElementNames) or [""]
                pts = list(s.PickedPoints)
                for sub, pt in itertools.zip_longest(subs, pts):
                    out.append({"objeto": s.Object, "elemento": sub or "", "ponto": pt})
            return out
        except Exception:
            return []

    def selection_text(self):
        items = self.selection()
        if not items:
            return ""
        lines = [tr('User selection:')]
        for it in items[:6]:
            o, sub, pt = it["objeto"], it["elemento"], it["ponto"]
            line = f"- {o.Name} \"{o.Label}\" {sub or tr('(whole object)')}"
            try:
                el = o.getSubObject(sub) if sub else None
                if el is not None and el.ShapeType == "Face":
                    c = pt or el.CenterOfMass
                    u, v = el.Surface.parameter(c)
                    n = el.normalAt(u, v)
                    line += (tr(': {0} face, area {1}, normal ({2}, {3}, {4})', type(el.Surface).__name__, format(el.Area, '.1f'), format(n.x, '.2f'), format(n.y, '.2f'), format(n.z, '.2f')))
                elif el is not None and el.ShapeType == "Edge":
                    line += tr(': {0} edge, {1} mm', type(el.Curve).__name__, format(el.Length, '.1f'))
            except Exception:
                pass
            if pt is not None:
                line += tr('; clicked at ({0}, {1}, {2})', format(pt.x, '.1f'), format(pt.y, '.1f'), format(pt.z, '.1f'))
            lines.append(line)
        return "\n".join(lines)

    # Parameters
    def sheet(self, doc, create=False):
        for o in doc.Objects:
            if o.TypeId == "Spreadsheet::Sheet" and SHEET in (o.Name, o.Label):
                return o
        if not create:
            return None
        sh = doc.addObject("Spreadsheet::Sheet", SHEET)
        sh.Label = SHEET
        for cell, text in (("A1", tr('Parameter')), ("B1", tr('Value')), ("C1", tr('Description'))):
            sh.set(cell, text)
        sh.setStyle("A1:C1", "bold")
        return sh

    def params(self, doc):
        """Read populated cells as (alias, display_value, description), without sheet.get().
        The default sheet uses columns A, B, and C. User sheets may have aliases in any
        column; descriptions are read only when the alias is in B.
        """
        sh = self.sheet(doc)
        if sh is None:
            return []
        try:
            cells = sh.getNonEmptyCells()
        except Exception:
            cells = [f"B{row}" for row in range(2, 400)]
        found = []
        for cell in cells:
            col, row = _cell_col_row(cell)
            alias = (sh.getAlias(cell) or "") if col else ""
            if alias:
                found.append((row, len(col), col, alias, cell))
        out = []
        for row, _, col, alias, cell in sorted(found):
            try:
                value = _fmt_q(getattr(sh, alias))
            except Exception:
                value = sh.getContents(cell)
            out.append((alias, value, sh.getContents(f"C{row}") if col == "B" else ""))
        return out

    def params_text(self, doc):
        ps = self.params(doc)
        return (tr('Parameters: ') + "; ".join(f"{a}={v}" for a, v, _ in ps[:40])) if ps else ""

    def param(self, nome, valor, descricao="", unidade=None):
        """Create or update a parameter and return "Parametros.<alias>". Add a numeric variable
        with the alias to the agent namespace.
        """
        doc = self.ns.get("doc") or self._ensure_doc()
        sh = self.sheet(doc, create=True)
        alias = find_alias(sh, nome)              # Find previously resolved aliases, including h_p and user-defined aliases.
        cell = sh.getCellFromAlias(alias) if alias else None
        if not cell:
            alias = make_alias(nome)
            row = 2
            while sh.getContents(f"A{row}") or sh.getContents(f"B{row}"):
                row += 1
            cell = f"B{row}"
            sh.set(f"A{row}", str(nome))
            if descricao:
                sh.set(f"C{row}", str(descricao))
            sh.set(cell, cell_text(valor, alias, unidade))
            try:
                sh.setAlias(cell, alias)
            except Exception:                     # FreeCAD reserves unit names such as h, l, t, m, and min.
                alias = alias + "_p"
                sh.setAlias(cell, alias)
        else:
            if unidade is None:                   # Preserve the cell's existing unit, including unitless values.
                unidade = _cell_unit(sh, alias)
            sh.set(cell, cell_text(valor, alias, unidade))
            col, row = _cell_col_row(cell)
            if descricao and col == "B":          # Apply the default layout only to Chat CAD sheets.
                sh.set(f"C{row}", str(descricao))
        sh.recompute()
        try:
            number = _num(getattr(sh, alias))
            for var in {alias, str(nome)}:          # Expose the original name too when it is a valid Python identifier.
                if var.isidentifier() and var not in PROTECTED:
                    self.ns[var] = number
        except Exception:
            pass
        return f"{sh.Name}.{alias}"

    def qualify(self, expr, doc):
        """Qualify parameter names with Parametros and report any unknown alias."""
        if isinstance(expr, (int, float)):
            return _num_text(expr)
        sh = self.sheet(doc)
        names = {o.Name for o in doc.Objects} | {o.Label for o in doc.Objects}

        def repl(m):
            word = m.group(1)
            if word in EXPR_WORDS and re.search(r"[\d.)]\s*$", m.string[:m.start()]):
                return word                        # Treat words after numbers as units.
            found = find_alias(sh, word)           # Normalize accents and use the alias created by param().
            if found:
                return f"{sh.Name}.{found}"
            if word in names or word in EXPR_WORDS or (sh is not None and word == sh.Name):
                return word
            existing = ", ".join(sorted(a for a, _, _ in self.params(doc))) or tr('none yet')
            raise NameError(tr('\'{0}\' is not a parameter. Available parameters: {1}. Use one of these names without accents, or create it with param("{2}", value).', word, existing, make_alias(word)))

        return re.sub(r"(?<![\w.])([^\W\d]\w*)(?![\w(])", repl, str(expr))

    def liga(self, obj, prop=None, expr=None, **props):
        """Bind dimension and placement properties to parameter expressions."""
        doc = self.ns.get("doc") or App.ActiveDocument
        if isinstance(obj, str):
            obj = doc.getObject(obj) or next(iter(doc.getObjectsByLabel(obj)), None)
        if obj is None:
            raise ValueError(tr('liga(): object not found'))
        if prop is not None:
            props[prop] = expr
        for key, value in props.items():
            path = PLACEMENT_KEYS.get(key, key)
            root = path.split(".")[0]
            if root not in obj.PropertiesList:
                useful = [p for p in obj.PropertiesList if p in DIM_PROPS or p == "Placement"]
                raise AttributeError(tr("{0} ({1}) has no '{2}' property. Use {3}, or x=, y=, z=, angulo=.", obj.Name, obj.TypeId, root, ', '.join(useful)))
            obj.setExpression(path, self.qualify(value, doc))
        return obj

    def _obj(self, obj):
        doc = self.ns.get("doc") or App.ActiveDocument
        if isinstance(obj, str):
            obj = doc.getObject(obj) or next(iter(doc.getObjectsByLabel(obj)), None)
        if obj is None or not hasattr(obj, "Shape"):
            raise ValueError(tr('Object not found. Pass the object or its name.'))
        return obj

    def arestas(self, obj, eixo=None, x=None, y=None, z=None, tol=0.01):
        """Return 1-based straight edge indices for Part::Fillet. Filter by direction and
        position. For x, y or z, the whole edge must lie on the specified coordinate.
        """
        obj = self._obj(obj)
        axis = {"x": App.Vector(1, 0, 0), "y": App.Vector(0, 1, 0), "z": App.Vector(0, 0, 1)}.get(str(eixo).lower()) \
            if eixo else None
        if eixo and axis is None:
            raise ValueError(tr("The axis must be 'x', 'y', or 'z'."))
        out = []
        for i, e in enumerate(obj.Shape.Edges, 1):
            if type(e.Curve).__name__ not in ("Line", "LineSegment"):
                continue
            a, b = e.Vertexes[0].Point, e.Vertexes[-1].Point
            if axis is not None:
                d = b.sub(a)
                if d.Length < 1e-9 or abs(abs(d.normalize().dot(axis)) - 1) > 1e-6:
                    continue
            ok = True
            for comp, val in (("x", x), ("y", y), ("z", z)):
                if val is not None and (abs(getattr(a, comp) - val) > tol or abs(getattr(b, comp) - val) > tol):
                    ok = False
            if ok:
                out.append(i)
        if not out:
            raise ValueError(tr("No straight edge matches eixo={1}, x={2}, y={3}, z={4} on {0}. The part's bounding box is {5}.", obj.Name, eixo, x, y, z, obj.Shape.BoundBox))
        return out

    def arredonda(self, obj, raio, arestas_n, nome="Arredondado"):
        """Create and return a fixed-radius Part::Fillet on the supplied edge indices."""
        obj = self._obj(obj)
        doc = self.ns.get("doc") or App.ActiveDocument
        if isinstance(arestas_n, int):
            arestas_n = [arestas_n]
        n_edges = len(obj.Shape.Edges)
        bad = [n for n in arestas_n if not isinstance(n, int) or not 1 <= n <= n_edges]
        if bad or not arestas_n:
            raise ValueError(tr('Invalid edge numbers {0}. {1} has edges 1 to {2}. Use arestas(obj, eixo=..., x=/y=/z=...) to find the edge numbers.', bad or arestas_n, obj.Name, n_edges))
        if isinstance(raio, str):                 # Resolve a named radius from the spreadsheet.
            sh = self.sheet(doc)
            alias = find_alias(sh, raio) if sh is not None else None
            if alias is None:
                raise ValueError(tr("'{0}' is not a parameter. Enter a number (e.g. 10) or create a parameter with param().", raio))
            raio = getattr(sh, alias)
        f = doc.addObject("Part::Fillet", nome)
        f.Base = obj
        r = float(getattr(raio, "Value", raio))
        f.Edges = [(n, r, r) for n in arestas_n]
        return f

    def set_parameter(self, nome, valor, descricao=""):
        doc = self._turn_doc()
        mtime = _mtime(doc.FileName)
        backup = self._backup(doc)
        known = find_alias(self.sheet(doc), nome) is not None
        broken_before = {o.Name for o in doc.Objects if object_error(o)}
        ns_before = dict(self.ns)
        step = self._open_step(doc, f"Chat CAD: {make_alias(nome)} = {valor}")
        try:
            self.ns["doc"] = doc
            ref = self.param(nome, valor, descricao)
            doc.recompute()
            broken = [o for o in doc.Objects if o.Name not in broken_before and object_error(o)]
            if broken:                        # Reject a parameter update that breaks the model.
                raise ValueError(tr('This value would break the part: ') + "; ".join(
                    f"{o.Name}: {object_error(o)}{error_hint(object_error(o))}" for o in broken[:3]))
        except Exception as e:
            self._close_step(step, abort=True)
            try:
                doc.recompute()
            except Exception:
                pass
            self._restore_ns(ns_before)       # Restore the namespace value changed by param().
            self._drop_backup(backup, doc.FileName, mtime)
            return False, tr('ERROR: {0}. The document was left unchanged.', _err_text(e)), []
        changed = self._close_step(step, abort=False)
        backup_note = self._mark_changed(changed)
        if not changed:
            self._drop_backup(backup, doc.FileName, mtime)
        alias = ref.split(".", 1)[1]          # Use the actual alias, including aliases from user sheets.
        head = f"{tr('Updated') if known else tr('Created')} {ref} = {_fmt_q(getattr(self.sheet(doc), alias))}."
        if not known:
            head += tr(' (This is a new parameter. Use liga to link it to a property.)')
        if backup_note:
            head += " " + backup_note
        return True, head + "\n" + self.verification(doc), []

    # Image capture
    def screenshot(self, vista="isometrica", size=768, keep_camera=True):
        """Capture a framed PNG of the 3D view and restore the user's camera."""
        if Gui is None:
            return None, tr('No graphical interface is available.')
        try:
            view = Gui.activeView()
        except Exception:
            view = None
        if view is None or not hasattr(view, "saveImage"):
            return None, tr('The active tab is not a 3D view.')
        cam = view.getCamera() if keep_camera else None
        anim = False
        fd, path = tempfile.mkstemp(suffix=".png")
        os.close(fd)
        try:
            if hasattr(view, "isAnimationEnabled") and hasattr(view, "setAnimationEnabled"):
                # Disable navigation animation so view and fit changes take effect before capture.
                # A delayed animation could otherwise overwrite the restored camera.
                anim = bool(view.isAnimationEnabled())
                if anim:
                    view.setAnimationEnabled(False)
            getattr(view, {"frente": "viewFront", "topo": "viewTop", "direita": "viewRight"}
                    .get(vista, "viewIsometric"))()
            view.fitAll()
            w, h = view.getSize()
            k = min(1.0, size / max(w, h, 1))
            if os.environ.get("WAYLAND_DISPLAY"):           # Offscreen capture is black on Wayland.
                Gui.updateGui()
                view.saveImage(path, int(w * k), int(h * k), "Current", "Framebuffer")
            else:
                view.saveImage(path, int(w * k), int(h * k), "Current")
            with open(path, "rb") as f:
                return f.read(), ""
        except Exception as e:
            return None, tr('Could not capture the 3D view: {0}', _err_text(e))
        finally:
            if cam:
                try:
                    view.setCamera(cam)
                except Exception:
                    pass
            if anim:
                try:
                    view.setAnimationEnabled(True)
                except Exception:
                    pass
            try:
                os.remove(path)
            except OSError:
                pass


def _linked_objects(value):
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        out = []
        for v in value:
            out += _linked_objects(v)
        return out
    if hasattr(value, "TypeId"):
        return [value]
    return []


def _in_body(o):
    try:
        parent = o.getParentGeoFeatureGroup()
        return parent is not None and parent.TypeId == "PartDesign::Body"
    except Exception:
        return False
