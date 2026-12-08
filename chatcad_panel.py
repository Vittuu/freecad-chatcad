"""Chat CAD's dock panel. Widgets, theme, and icons are kept in separate modules. Apply the
stylesheet once to the dock in install().
"""

from chatcad_i18n import LANGUAGES, PREFS, language, preferred_language, tr

import html
import os
import shutil
import sys
import time

import FreeCAD as App
import FreeCADGui as Gui

try:
    from PySide import QtCore, QtGui, QtWidgets          # FreeCAD compatibility shim
except ImportError:                                       # Offscreen tests outside FreeCAD
    from PySide6 import QtCore, QtGui, QtWidgets

import chatcad_icons as I
import chatcad_theme as TH
from chatcad_backend import PROVIDERS, AuthCheck, ClaudeRunner, attachments_dir, provider
from chatcad_sketch import SketchDialog, blank_sheet
from chatcad_theme import T, fmt_secs, set_prop
from chatcad_widgets import (IMG_EXT, PLACEHOLDER, QUICK_ACTIONS, TOOL_META, WORKFLOWS, AnswerView,
                             AttachThumb, Banner, Callout, ContextChip, DockTitleBar, ImageThumb,
                             MenuButton, PillButton, Prompt, SendButton, StepsGroup, TurnFooter,
                             TurnHeader, UserBubble, WorkflowCard, describe_tool, menu_section)

DOCK_NAME = "ChatCAD"
NARROW = 360            # Collapse selector labels below this width in pixels.

# Labels for MCP and local tools come from chatcad_widgets.TOOL_META.
TOOL_LABELS = {k: v[1] for k, v in TOOL_META.items()}

# Hide internal tool discovery steps from the chat.
HIDDEN_TOOLS = {"ToolSearch", "view_file", "list_mcp_resources", "list_mcp_resource_templates"}

__all__ = ["ChatPanel", "install", "IMG_EXT", "TOOL_LABELS", "HIDDEN_TOOLS"]


def _tool_label(name):
    short = name.split("__")[-1]
    return TOOL_LABELS.get(short, short.replace("_", " "))


def _is_local(prov):
    return bool(getattr(prov, "in_process", False))


def _local_host(prov):
    """Return None for a loopback server, its hostname for a remote server, or "?" on invalid
    configuration.
    """
    from chatcad_local import _base, _is_loopback
    try:
        url = _base(prov.settings())
    except Exception:
        return "?"
    return None if _is_loopback(url) else (QtCore.QUrl(url).host() or url)


# ---------------------------------------------------------------------------
# Main panel
# ---------------------------------------------------------------------------

class ChatPanel(QtWidgets.QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        TH.ensure()
        self.setObjectName("ccPanel")
        self.setAttribute(QtCore.Qt.WA_StyledBackground)

        self.runner = ClaudeRunner(self)
        self.runner.textDelta.connect(self._on_text)
        self.runner.turnBreak.connect(self._on_break)
        self.runner.toolStarted.connect(self._on_tool)
        self.runner.toolFinished.connect(self._on_tool_done)
        self.runner.thinkingDelta.connect(self._on_thinking)
        self.runner.finished.connect(self._on_finished)
        self.runner.failed.connect(self._on_failed)
        self.runner.idle.connect(self._on_idle)
        self.auth = AuthCheck(self)
        self.auth.finished.connect(self._on_auth)

        # Conversation state
        self._answer = self._group = self._thumb = self._think = None
        self._answers, self._bubbles = [], []
        self._turns = 0
        self._turn_started = 0.0
        self._stopping = False
        self._use_selection = True
        self._attachments = []
        self._last_request = None
        self._stats_mark = 0
        self._model = ""
        self._labels = {}
        self._online = None              # None while checking
        self._auth_msg = ""
        self._local_catalog = None
        self._exe_cache = {}             # Cache provider executable lookups for the model menu.
        self._busy_state = False
        self._send_when_idle = False     # Queue Enter (True) or a retry request while the CLI exits.
        self.mode = "agent"

        # install() sets this as the dock's title bar widget.
        self.title = DockTitleBar()
        self.title.newChat.connect(self.new_chat)
        self.title.gear_btn.clicked.connect(self._open_settings)
        self.title.more_btn.setMenu(self.build_more_menu())

        root = QtWidgets.QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        self.banner = Banner()
        self.banner.action.clicked.connect(self._open_login)
        self.banner.recheck.clicked.connect(self._recheck)
        root.addWidget(self.banner)

        self.stack = QtWidgets.QStackedWidget()
        self.stack.setObjectName("ccPages")
        self.stack.addWidget(self._build_empty())
        self.stack.addWidget(self._build_chat())
        root.addWidget(self.stack, 1)
        root.addWidget(self._build_composer())

        self.sel_timer = QtCore.QTimer(self)
        self.sel_timer.timeout.connect(self._refresh_selection)
        self.sel_timer.start(400)
        self._apply_provider(App.ParamGet(PREFS).GetString("Provider", "claude"), initial=True)

    # Panel construction

    def build_more_menu(self):
        m = TH.popup_menu(self.title.more_btn)
        m.aboutToShow.connect(lambda: self._fill_more_menu(m))
        return m

    def _fill_more_menu(self, m):
        m.clear()

        def add(ic, text, slot, enabled=True):
            a = m.addAction(I.icon(ic, T["text2"], 14, hover=T["text"]), text)
            a.setEnabled(enabled)
            a.triggered.connect(slot)
            return a

        add("new-chat", tr('New chat'), self.new_chat)
        add("refresh", tr('Check connection'), self._recheck)
        if any(_is_local(p) for p in PROVIDERS):
            add("cpu", tr('Refresh local models'), self._refresh_local_models)
        if _is_local(self.runner.prov):
            add("settings", tr('Local AI settings…'), self._open_settings)
        self._add_language_menu(m)
        m.addSeparator()
        add("folder", tr('Open attachments folder'), self._open_attachments_dir)
        add("file-text", tr('Open last request log'), self._open_log, os.path.exists(self._log_path()))
        dock = self.title.dock
        if dock is not None:
            m.addSeparator()
            add("undock", tr('Dock panel') if dock.isFloating() else tr('Undock panel'),
                lambda: dock.setFloating(not dock.isFloating()))

    def _add_language_menu(self, parent):
        menu = parent.addMenu(tr('Language'))
        group = QtGui.QActionGroup(menu)
        preferred = preferred_language()
        for code, label in LANGUAGES:
            action = menu.addAction(label)
            action.setCheckable(True)
            action.setChecked(code == preferred)
            group.addAction(action)
            action.triggered.connect(lambda _=False, code=code: self._choose_language(code))

    def _choose_language(self, code):
        App.ParamGet(PREFS).SetString("Language", code)
        if code != language():
            self._notice(tr('Restart FreeCAD to apply the Chat CAD language.'))

    def _build_empty(self):
        page = QtWidgets.QWidget()
        page.setObjectName("ccEmpty")
        page.setAttribute(QtCore.Qt.WA_StyledBackground)
        lay = QtWidgets.QVBoxLayout(page)
        lay.setContentsMargins(16, 16, 16, 16)
        lay.setSpacing(0)
        lay.addStretch(1)
        kicker = QtWidgets.QLabel(tr('GET STARTED'))
        kicker.setObjectName("ccKicker")
        f = kicker.font()
        f.setLetterSpacing(QtGui.QFont.AbsoluteSpacing, 0.6)
        kicker.setFont(f)
        lay.addWidget(kicker)
        lay.addSpacing(4)
        for text, obj, gap in ((tr('What would you like to model?'), "ccHeadline", 6),
                               (tr('Choose a starting point or describe the part. You can adjust the parameters later.'), "ccLead", 16)):
            lab = QtWidgets.QLabel(text)
            lab.setObjectName(obj)
            lab.setWordWrap(True)
            lay.addWidget(lab)
            lay.addSpacing(gap)
        self.cards = []
        for i, (ic, t, s, prompt) in enumerate(WORKFLOWS):
            card = WorkflowCard(ic, t, s, last=i == len(WORKFLOWS) - 1)
            card.clicked.connect(lambda p=prompt: self._prefill(p))
            lay.addWidget(card)
            self.cards.append(card)
        lay.addSpacing(14)
        tip = QtWidgets.QHBoxLayout()
        tip.setSpacing(8)
        tip.addWidget(I.icon_label("crosshair", T["text3"], 14), 0, QtCore.Qt.AlignTop)
        t = QtWidgets.QLabel(tr('Tip: Select a face before sending a request to include it with your message.'))
        t.setObjectName("ccTip")
        t.setWordWrap(True)
        tip.addWidget(t, 1)
        lay.addLayout(tip)
        lay.addSpacing(8)
        self.footnote = QtWidgets.QLabel()
        self.footnote.setObjectName("ccFootnote")
        self.footnote.setWordWrap(True)
        lay.addWidget(self.footnote)
        lay.addStretch(2)
        scroll = QtWidgets.QScrollArea()            # Allow the welcome screen to scroll when the panel is short.
        scroll.setObjectName("ccScroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QtWidgets.QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarAlwaysOff)
        scroll.setWidget(page)
        return scroll

    def _build_chat(self):
        self.scroll = QtWidgets.QScrollArea()
        self.scroll.setObjectName("ccScroll")
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QtWidgets.QFrame.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarAlwaysOff)
        holder = QtWidgets.QWidget()
        holder.setObjectName("ccChatHolder")
        holder.setAttribute(QtCore.Qt.WA_StyledBackground)
        self.chat = QtWidgets.QVBoxLayout(holder)
        self.chat.setContentsMargins(16, 12, 16, 16)
        self.chat.setSpacing(0)
        self.chat.addStretch(1)
        self.scroll.setWidget(holder)
        # Follow new output only if the view was already at the bottom.
        bar = self.scroll.verticalScrollBar()
        self._stick = True
        bar.valueChanged.connect(lambda v: setattr(self, "_stick", v >= bar.maximum() - 24))
        bar.rangeChanged.connect(lambda _a, mx: bar.setValue(mx) if self._stick else None)
        return self.scroll

    def _build_composer(self):
        area = QtWidgets.QFrame()
        area.setObjectName("ccComposerArea")
        area.setAttribute(QtCore.Qt.WA_StyledBackground)
        lay = QtWidgets.QVBoxLayout(area)
        lay.setContentsMargins(12, 10, 12, 12)
        lay.setSpacing(8)

        self.quick = MenuButton(tr('Quick actions'))
        self.quick.setObjectName("ccQuick")
        self.quick.setIcon(I.icon("zap", T["text2"], 14))
        self.quick.setIconSize(QtCore.QSize(14, 14))
        self.quick.setCursor(QtCore.Qt.PointingHandCursor)
        self.quick.setFocusPolicy(QtCore.Qt.TabFocus)
        qm = TH.popup_menu(self.quick)
        qm.aboutToShow.connect(lambda: self._build_quick_menu(qm))
        self.quick.setMenu(qm)
        lay.addWidget(self.quick)

        self.composer = QtWidgets.QFrame()
        self.composer.setObjectName("ccComposer")
        self.composer.setAttribute(QtCore.Qt.WA_StyledBackground)
        fl = QtWidgets.QVBoxLayout(self.composer)
        fl.setContentsMargins(10, 8, 8, 8)
        fl.setSpacing(6)
        self.sel_chip = ContextChip()
        self.sel_chip.clicked.connect(self._toggle_selection)
        self.sel_chip.hide()
        fl.addWidget(self.sel_chip, 0, QtCore.Qt.AlignLeft)
        self.attach_box = QtWidgets.QWidget()
        self.attach_row = QtWidgets.QHBoxLayout(self.attach_box)
        self.attach_row.setContentsMargins(0, 0, 0, 0)
        self.attach_row.setSpacing(6)
        self.attach_row.addStretch()
        self.attach_box.hide()
        fl.addWidget(self.attach_box)
        self.vision_warn = QtWidgets.QLabel()
        self.vision_warn.setObjectName("ccWarnLine")
        self.vision_warn.setWordWrap(True)
        self.vision_warn.hide()
        fl.addWidget(self.vision_warn)
        self.input = Prompt()
        self.input.setPlaceholderText(PLACEHOLDER["agent"])
        self.input.submitted.connect(self.send)
        # Escape stops only a visibly active turn.
        self.input.stopRequested.connect(lambda: self._busy_state and self._send_or_stop())
        self.input.textChanged.connect(self._sync_send)
        self.input.focusChanged.connect(lambda on: set_prop(self.composer, "focus", on))
        self.input.dragActive.connect(lambda on: set_prop(self.composer, "drop", on))
        self.input.imagePasted.connect(lambda img: self._attach_qimage(img, tr('clipboard')))
        self.input.filesDropped.connect(self._attach_files)
        fl.addWidget(self.input)

        row = QtWidgets.QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(4)
        self.plus = plus = QtWidgets.QToolButton()
        plus.setObjectName("ccRound")
        plus.setAutoRaise(True)
        plus.setIcon(I.icon("plus", T["text2"], 14, hover=T["text"]))
        plus.setIconSize(QtCore.QSize(14, 14))
        plus.setToolTip(tr('Attach an image or draw a sketch'))
        plus.setAccessibleName(tr('Attach'))
        plus.setCursor(QtCore.Qt.PointingHandCursor)
        plus.setFocusPolicy(QtCore.Qt.TabFocus)
        plus.setPopupMode(QtWidgets.QToolButton.InstantPopup)
        pm = TH.popup_menu(plus)
        for ic, label, slot in (("pencil", tr('Draw on the 3D view'), self._draw_on_view),
                                ("sheet", tr('Sketch on a blank sheet'), self._draw_blank), (None, None, None),
                                ("image", tr('Attach image…'), self._pick_files),
                                ("clipboard", tr('Paste screenshot\tCtrl+V'), self._paste_clipboard)):
            if ic is None:
                pm.addSeparator()
                continue
            pm.addAction(I.icon(ic, T["text2"], 14, hover=T["text"]), label).triggered.connect(slot)
        plus.setMenu(pm)
        self.mode_pill = PillButton()
        self.model_pill = PillButton()
        self.model_pill.menu().aboutToShow.connect(self._build_model_menu)
        self.send_btn = SendButton()
        self.send_btn.clicked.connect(self._send_or_stop)
        row.addWidget(plus)
        row.addWidget(self.mode_pill)
        row.addWidget(self.model_pill, 0)
        row.addStretch(1)
        row.addWidget(self.send_btn)
        fl.addLayout(row)
        lay.addWidget(self.composer)
        self._set_mode("agent")
        return area

    # Composer menus

    def _build_quick_menu(self, m):
        m.clear()
        has_sel = bool(self._selection())
        section = None
        for sec, ic, label, prompt, needs in QUICK_ACTIONS:
            if sec != section:
                section = sec
                menu_section(m, sec if (sec != tr('On selection') or has_sel) else tr('On selection · select a face first'))
            a = m.addAction(I.icon(ic, T["text2"], 14, hover=T["text"]), label)
            a.setEnabled(has_sel or not needs)
            a.triggered.connect(lambda _=False, p=prompt: self._prefill(p))

    def _build_mode_menu(self):
        m = self.mode_pill.menu()
        m.clear()
        g = QtGui.QActionGroup(m)
        for key, ic, label, hint in (("agent", "sparkle", tr('Agent'), tr('edits the model')),
                                     ("plan", "plan", tr('Plan'), tr('discusses changes without editing the model'))):
            a = m.addAction(I.icon(ic, T["text2"], 14, hover=T["text"], on="check", on_color=T["text"]),
                            f"{label}\t{hint}")
            a.setCheckable(True)
            a.setChecked(key == self.mode)
            g.addAction(a)
            a.triggered.connect(lambda _=False, k=key: self._set_mode(k))

    def _set_mode(self, key):
        self.mode = key
        plan = key == "plan"
        self.mode_pill.set_value("plan" if plan else "sparkle", tr('Plan') if plan else tr('Agent'),
                                 tip=tr('Agent edits the model. Plan discusses and proposes changes without editing it.'))
        set_prop(self.composer, "plan", plan)
        self.input.setPlaceholderText(PLACEHOLDER[key])
        self._build_mode_menu()

    def _model_options(self, prov, cached=False):
        """Return (label, value) pairs. Cached lookups never block menus."""
        if cached and hasattr(prov, "cached_models"):
            return prov.cached_models()
        return prov.models()

    def _local_infos(self, prov):
        """Return local model capabilities from the cache."""
        try:
            infos = prov.catalog() if hasattr(prov, "catalog") else []
        except Exception:
            infos = []
        ranked = []
        try:
            import chatcad_llm as L
            ranked = L.rank_models(infos)
        except Exception:
            pass
        names = {i["name"] for i in ranked}
        return ranked + sorted((i for i in infos if i.get("name") not in names), key=lambda i: i.get("name", ""))

    def _build_model_menu(self):
        m = self.model_pill.menu()
        m.clear()
        g = QtGui.QActionGroup(m)
        cur = (self.runner.prov.key, self._model_value())

        def add(prov, value, text, ic, hint="", enabled=True, tip=""):
            a = m.addAction(I.icon(ic, T["text2"], 14, hover=T["text"], on="check", on_color=T["text"]),
                            text + (f"\t{hint}" if hint else ""))
            a.setCheckable(True)
            a.setEnabled(enabled)
            if tip:
                a.setToolTip(tip)
            g.addAction(a)
            a.setChecked((prov.key, value) == cur)
            a.triggered.connect(lambda _=False, p=prov, v=value: self._choose_model(p, v))
            return a

        local = [p for p in PROVIDERS if _is_local(p)]
        if local:
            menu_section(m, tr('On your computer · offline'))
            for p in local:
                infos = self._local_infos(p)
                if not any(md.get("tools") for md in infos):
                    # Keep local AI selectable so the banner can explain what is missing.
                    try:
                        ollama = p.settings()["backend"] == "ollama"
                    except Exception:
                        ollama = True
                    add(p, "", tr('{0} · Connect to {1}', p.name, 'Ollama' if ollama else tr('server')), "cpu",
                        tr('No tool-capable models') if infos else tr('No models found'),
                        tip=tr('Select to see how to start the server or install a model.'))
                for md in infos:
                    tools = bool(md.get("tools"))
                    hint = " · ".join(filter(None, [
                        tr('tools') if tools else tr('no tool support'),
                        tr('vision') if md.get("vision") else "",
                        f'{md["ctx"] // 1000}k' if md.get("ctx") else ""]))
                    # Local models need tool support even in Plan mode.
                    add(p, md["name"], md["name"], "cpu", hint, tools,
                        "" if tools else tr('This model does not support the tools Chat CAD needs.'))
        menu_section(m, tr('Cloud · requires an account'))
        for p in (p for p in PROVIDERS if not _is_local(p)):
            ok = self._exe(p) is not None
            for label, value in self._model_options(p, cached=True):
                add(p, value, f"{p.name} · {label}", "cloud", "" if ok else tr('Not installed'), ok)
        m.addSeparator()
        m.addAction(I.icon("refresh", T["text2"], 14, hover=T["text"]),
                    tr('Refresh model list')).triggered.connect(self._refresh_local_models)

    def _exe(self, prov):
        """Cache executable lookups to avoid repeating PATH and WinGet searches when menus open."""
        if prov.key not in self._exe_cache:
            self._exe_cache[prov.key] = prov.exe()
        return self._exe_cache[prov.key]

    def _choose_model(self, prov, value):
        if prov is not self.runner.prov:
            App.ParamGet(PREFS).SetString("Model_" + prov.key, value or "")
            self._apply_provider(prov.key)
        self._model = value or ""
        App.ParamGet(PREFS).SetString("Model_" + prov.key, self._model)
        self.runner.prewarm(self._model)
        self._update_model_pill()
        self._set_busy(self.runner.busy())
        self._refresh_attachments()

    def _model_value(self):
        return self._model

    def _model_title(self):
        if _is_local(self.runner.prov):
            return self._model or tr('No model')
        return self._labels.get(self._model) or self._model or tr('Default')

    def _update_model_pill(self):
        prov, local = self.runner.prov, _is_local(self.runner.prov)
        label = self._model_title()
        narrow = self.width() < NARROW
        text = label if (narrow or local) else f"{prov.name} · {label}"
        self.model_pill.set_value("cpu" if local else "cloud", text,
                                  T["brand"] if local else None, max_chars=18 if narrow else 26,
                                  tip=tr('{0}{1} · {2}\nClick to switch providers or models', prov.name, tr(' (on your computer)') if local else '', label))

    def _local_info(self):
        prov = self.runner.prov
        if not _is_local(prov) or not self._model:
            return None
        try:
            return prov.info(self._model)
        except Exception:
            return None

    def _sync_send(self):
        busy = self._busy_state
        self.send_btn.set_busy(busy)
        self.send_btn.setEnabled(busy or bool(self.input.toPlainText().strip() or self._attachments))

    def resizeEvent(self, e):
        super().resizeEvent(e)
        narrow = self.width() < NARROW
        self.mode_pill.setToolButtonStyle(QtCore.Qt.ToolButtonIconOnly if narrow
                                          else QtCore.Qt.ToolButtonTextBesideIcon)
        self._update_model_pill()
        self._sync_gear()
        self._set_busy(getattr(self, "_busy_state", False))
        max_w = self._bubble_max()
        for b in self._bubbles:
            b.fit(max_w)

    def _sync_gear(self):
        # Show local AI settings in More options if the panel is too narrow for the button.
        self.title.gear_btn.setVisible(_is_local(self.runner.prov) and self.width() >= NARROW)

    # Panel actions

    def _prefill(self, text):
        self.input.setPlainText(text)
        self.input.setFocus()
        self.input.moveCursor(QtGui.QTextCursor.End)

    def _recheck(self):
        self._exe_cache.clear()                 # Invalidate cached executable paths after the user installs a CLI.
        self._online = None
        self._set_busy(self.runner.busy())
        self.auth.run(self.runner.prov)

    def _refresh_local_models(self):
        self._exe_cache.clear()
        local = next((p for p in PROVIDERS if _is_local(p)), None)
        if local is None:
            return
        if self.runner.prov is local:
            self._recheck()
            return
        from chatcad_local import Catalog                 # Refresh asynchronously without changing the current provider's status.
        if self._local_catalog is None or self._local_catalog.prov is not local:
            self._local_catalog = Catalog(local, self)
            self._local_catalog.ready.connect(self._on_local_catalog)
        self._local_catalog.refresh()

    def _on_local_catalog(self, ok, msg):
        if _is_local(self.runner.prov):         # Let the local provider's connection banner take over after a switch.
            return
        if ok:
            self.banner.show_message("info", tr('Local models refreshed'), html.escape(msg), recheck=False)
            QtCore.QTimer.singleShot(4000, self, lambda: self.banner.kind == "info" and self.banner.hide())
        else:
            self.banner.show_message("warn", tr('Could not refresh local models'),
                                     self._local_problem(msg)[1], recheck=False)

    def _log_path(self):
        try:
            return os.path.join(App.getUserAppDataDir(), "chatcad_last.log")
        except Exception:
            return ""

    def _open_log(self):
        path = self._log_path()
        if path and os.path.exists(path):
            QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(path))

    def _open_attachments_dir(self):
        QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(attachments_dir()))

    # Attachments

    def _attach_qimage(self, img, tag):
        stamp = time.strftime("%Y%m%d-%H%M%S")
        path = os.path.join(attachments_dir(), f"{stamp}-{tag}.png")
        n = 1
        while os.path.exists(path):
            path = os.path.join(attachments_dir(), f"{stamp}-{tag}-{n}.png")
            n += 1
        if img.isNull() or not img.save(path, "PNG"):    # Skip attachments whose files no longer exist.
            self._notice(tr('Could not save the image to the attachments folder.'))
            return
        self._add_attachment(path)

    def _notice(self, msg):
        self.vision_warn.setText(msg)
        self.vision_warn.show()

    def _attach_files(self, paths):
        for p in paths:
            if p and os.path.isfile(p) and p.lower().endswith(IMG_EXT):
                self._add_attachment(os.path.normpath(p))

    def _add_attachment(self, path):
        if path not in self._attachments:
            self._attachments.append(path)
            self._refresh_attachments()

    def _refresh_attachments(self):
        while self.attach_row.count() > 1:
            w = self.attach_row.takeAt(0).widget()
            if w:
                w.hide()
                w.deleteLater()
        for path in self._attachments:
            t = AttachThumb(path)
            t.removed.connect(self._remove_attachment)
            t.opened.connect(self._edit_attachment)
            self.attach_row.insertWidget(self.attach_row.count() - 1, t)
        self.attach_box.setVisible(bool(self._attachments))
        warn = ""
        info = self._local_info()
        if self._attachments and info is not None and not info.get("vision"):
            try:
                bridge = self.runner.prov.vision_model(self._model)
            except Exception:
                bridge = None
            if not bridge:
                warn = (tr('{0} cannot process images and no vision model is installed. Choose a cloud model or describe the image in text.', self._model))
        self.vision_warn.setText(warn)
        self.vision_warn.setVisible(bool(warn))
        self._sync_send()

    def _remove_attachment(self, path):
        if path in self._attachments:
            self._attachments.remove(path)
        self._refresh_attachments()

    def _sketch(self, image, title):
        if image is None or image.isNull():     # The file is missing, unsupported, or could not be captured.
            self._notice(tr('Could not open the image for drawing. The file is missing or its format is unsupported.'))
            return None
        dlg = SketchDialog(image, title, Gui.getMainWindow())
        try:                                    # Release the dialog when it closes instead of keeping it with the main window.
            return dlg.image() if dlg.exec() == QtWidgets.QDialog.Accepted else None
        finally:
            dlg.deleteLater()

    def _edit_attachment(self, path):
        img = self._sketch(QtGui.QImage(path), tr('Draw on image'))
        if img is not None and path in self._attachments:
            i = self._attachments.index(path)
            new = os.path.join(attachments_dir(), time.strftime("%Y%m%d-%H%M%S-rabisco.png"))
            if not img.save(new, "PNG"):
                self._notice(tr('Could not save the image to the attachments folder.'))
                return
            self._attachments[i] = new
            self._refresh_attachments()

    def _draw_on_view(self):
        doc = Gui.ActiveDocument
        view = doc.ActiveView if doc else None
        if view is None or not hasattr(view, "saveImage"):
            self._draw_blank()
            return
        tmp = os.path.join(attachments_dir(), "_vista.png")
        try:
            w, h = view.getSize()
        except Exception:
            w, h = 1200, 900
        scale = min(1.5, 1600.0 / max(w, h, 1))
        view.saveImage(tmp, int(w * scale), int(h * scale), "Current")
        img = self._sketch(QtGui.QImage(tmp), tr('Draw on view'))
        if img is not None:
            self._attach_qimage(img, tr('view'))

    def _draw_blank(self):
        img = self._sketch(blank_sheet(), tr('Blank sheet'))
        if img is not None:
            self._attach_qimage(img, tr('sketch'))

    def _pick_files(self):
        paths, _ = QtWidgets.QFileDialog.getOpenFileNames(
            self, tr('Attach images'), os.path.expanduser("~"),
            tr('Images') + " (*.png *.jpg *.jpeg *.webp *.gif *.bmp)")
        self._attach_files(paths)

    def _paste_clipboard(self):
        md = QtWidgets.QApplication.clipboard().mimeData()
        img = QtGui.QImage(md.imageData()) if md is not None and md.hasImage() else QtGui.QImage()
        if not img.isNull():                    # Explicit screenshot paste prefers the image even if Office also supplied text.
            self._attach_qimage(img, tr('clipboard'))
        elif md is not None and md.hasUrls():
            self.input.insertFromMimeData(md)
        else:
            self._notice(tr('The clipboard has no image. Take a screenshot (Win+Shift+S) and try again.'))

    # Conversation control

    def new_chat(self):
        # Stop any active turn and ignore its remaining output.
        # send() clears the stopping state.
        self._stopping = True
        self._send_when_idle = False
        self.runner.reset()
        while self.chat.count() > 1:
            item = self.chat.takeAt(0)
            if item.widget():
                item.widget().hide()
                item.widget().deleteLater()
        self._answer = self._group = self._thumb = self._think = None
        self._answers, self._bubbles = [], []
        self._turns = 0
        self.stack.setCurrentIndex(0)
        self._set_busy(False)

    def _send_or_stop(self):
        # Use the visible state to decide whether to stop or send.
        # When the answer is ready but the CLI is exiting, queue the request.
        if self._busy_state:
            if self._stopping:                  # Ignore repeated Stop and Escape presses.
                return
            self._stopping = True
            self.runner.stop()
            self._flush()
            if self._group is not None:
                self._think = None
                self._group.close_group(interrupted=True)
                self._group = None
            self._add(TurnFooter(tr('Stopped · {0}', fmt_secs(time.time() - self._turn_started)), ok=False),
                      space=6)
            self._set_busy(False)
        else:
            self.send()

    def _bubble_max(self):
        return max(160, int((self.width() - 32 - 10) * 0.85))     # Account for chat margins and scrolling.

    def send(self):
        text = self.input.toPlainText().strip()
        images = [p for p in self._attachments if os.path.isfile(p)]
        if not text and not images:
            return
        if self.runner.busy():
            if not self._busy_state:            # Queue until the CLI exits after its response.
                self._send_when_idle = True
                self.title.set_status("busy", tr('Sending when the previous request closes…'))
            return
        self._send_when_idle = False
        if not text:
            text = tr('Look at the attached image and make the marked changes.')
        self.input.clear()
        self._attachments = []
        self._refresh_attachments()
        self._dispatch(text, images)

    def _dispatch(self, text, images):
        """Dispatch a prepared request without changing the current draft."""
        self._last_request = (text, list(images))
        self.stack.setCurrentIndex(1)

        tags = [self._selection_label()] if (self._use_selection and self._selection()) else []
        bubble = UserBubble(text, tags, [QtGui.QPixmap(p) for p in images], self._bubble_max())
        self._bubbles.append(bubble)
        self._stick = True
        self._add(bubble, space=16 if self._turns else 0, align=QtCore.Qt.AlignRight)
        self._add(TurnHeader(self._turn_meta(), plan=self.mode == "plan"), space=10)
        self._turns += 1
        self._answer = self._group = self._thumb = self._think = None
        self._answers = []

        context = "" if _is_local(self.runner.prov) else self._context_text()
        self._stopping = False
        prompt = f"{context}\n\n{text}" if context else text
        doc = App.ActiveDocument
        cwd = os.path.dirname(doc.FileName) if doc and doc.FileName else os.path.expanduser("~")
        self._turn_started = time.time()
        self._stats_mark = len(self.runner.turn_stats())
        self.runner.send(prompt, model=self._model, plan=self.mode == "plan", cwd=cwd, images=images,
                         use_selection=self._use_selection)        # The local agent builds its own context.
        self._set_busy(self.runner.busy())

    def _retry(self, request):
        """Retry the failed request without touching new text or attachments."""
        if not request or self._busy_state:
            return
        text, images = request
        images = [p for p in images if os.path.isfile(p)]
        if self.runner.busy():                  # Queue a retry until the CLI exits.
            self._send_when_idle = (text, images)
            self.title.set_status("busy", tr('Sending when the previous request closes…'))
            return
        self._send_when_idle = False
        self._dispatch(text, images)

    def _turn_meta(self):
        return f"{self.runner.prov.name} · {self._model_title()}"

    def _set_busy(self, busy):
        prov, local = self.runner.prov, _is_local(self.runner.prov)
        if busy:
            state, word = "busy", tr('Working…')
        elif self._online is None:
            state, word = "idle", tr('Checking…')
        elif not self._online:
            state, word = "off", tr('offline') if local else tr('disconnected')
        else:
            state, word = "ok", tr('ready')
        tip = self._auth_msg if (self._auth_msg and not busy) else None
        full = f"{prov.name} · {self._model_title()} · {word}"
        short = f"{word} · {self._model_title()}"            # Show the status first on narrow panels so it remains visible.
        self.title.set_status(state, short if self.width() < NARROW else full, tip or full)
        self._busy_state = bool(busy)
        self._sync_send()

    def _on_idle(self):
        """Restore the Send button and dispatch any queued request once the CLI has exited."""
        self._set_busy(self.runner.busy())
        if self._send_when_idle and not self.runner.busy():
            queued, self._send_when_idle = self._send_when_idle, False
            if isinstance(queued, tuple):       # Dispatch the stored retry request.
                self._retry(queued)
            else:
                self.send()

    # FreeCAD selection

    def _selection(self):
        try:
            return Gui.Selection.getSelectionEx("", 0)
        except Exception:
            return []

    def _selection_text(self, sel=None):
        parts = []
        for s in (sel if sel is not None else self._selection()):
            subs = [n.split(".")[-1] for n in s.SubElementNames if n]
            label = s.Object.Label
            parts.append(f"{label} › {', '.join(subs[:3])}" if subs else label)
        txt = " · ".join(parts)
        return txt if len(txt) <= 44 else txt[:43] + "…"

    def _selection_label(self):
        return self._selection_text()

    def _refresh_selection(self):
        sel = self._selection()
        if not sel:
            self.sel_chip.hide()
            self._use_selection = True
            return
        self.sel_chip.set_selection(self._selection_text(sel), self._use_selection)
        self.sel_chip.show()

    def _toggle_selection(self):
        self._use_selection = not self._use_selection
        self._refresh_selection()

    def _context_text(self):
        doc = App.ActiveDocument
        lines = []
        if doc:
            lines.append(tr('Active document: {0}', doc.Name) + (f" ({doc.FileName})" if doc.FileName else tr(' (unsaved)')))
        sel = self._selection() if self._use_selection else []
        if sel:
            lines.append(tr('Selection context (what the user selected in FreeCAD):'))
            for s in sel:
                subs = [n for n in s.SubElementNames if n] or [tr('(whole object)')]
                pts = [f"({p.x:.2f}, {p.y:.2f}, {p.z:.2f})" for p in s.PickedPoints]
                line = tr('- Object {0} ("{1}"), elements: {2}', s.ObjectName, s.Object.Label, ', '.join(subs))
                if pts:
                    line += tr('; selected points: {0}', ', '.join(pts))
                lines.append(line)
        return "\n".join(lines)

    # Chat messages

    def _add(self, w, space=0, align=None):
        if space:
            self.chat.insertSpacing(self.chat.count() - 1, space)
        if align is not None:
            self.chat.insertWidget(self.chat.count() - 1, w, 0, align)
        else:
            self.chat.insertWidget(self.chat.count() - 1, w)
        return w

    def _ensure_group(self):
        if self._group is None:
            self._flush()
            self._answer = None
            self._group = self._add(StepsGroup(), space=6)
            self._thumb = None
        return self._group

    def _close_group(self):
        if self._group is not None:
            self._end_thinking()
            self._group.close_group()
            self._group = None

    def _flush(self):
        if self._answer is not None:
            self._answer.render()

    def _on_thinking(self, chunk):
        if self._stopping:
            return
        if self._think is None:
            self._think = self._ensure_group().add(f"__think{time.time()}", "bulb", tr('Reasoning…'),
                                                   tr('The model’s reasoning before taking action'), kind="thinking")
        self._think.append_detail(chunk)

    def _end_thinking(self):
        if self._think is not None:
            if self._think.state == "run":
                self._think.finish(title=tr('Thought for {0}', fmt_secs(time.time() - self._think.t0)))
            self._think = None

    def _on_break(self):
        self._flush()
        self._answer = None

    def _on_text(self, chunk):
        if self._stopping or not chunk:
            return
        self._close_group()                            # Close the tool group before displaying the next text message.
        if self._answer is None:
            self._answer = self._add(AnswerView(), space=6)
            self._answers.append(self._answer)
        self._answer.add_text(chunk)

    def _on_tool(self, tool_id, name, inp):
        if self._stopping or name.split("__")[-1] in HIDDEN_TOOLS:
            return
        self._end_thinking()
        ic, title, tip, hint, detail = describe_tool(name, inp)
        short = name.split("__")[-1]
        kind = "thinking" if short == "thinking" else "tool"
        row = self._ensure_group().add(tool_id, ic, title, tip, hint, detail, kind)
        if short == "thinking":
            row.setToolTip(tr('The model is thinking before responding'))

    def _on_tool_done(self, tool_id, error, images, output=""):
        if self._stopping:
            return
        if self._group is not None:
            row = self._group.rows.get(tool_id)
            title = None
            if row is not None and row.kind == "thinking" and not error:
                title = tr('Thought for {0}', fmt_secs(time.time() - row.t0))
            self._group.finish_step(tool_id, error, output, title)
        if images:                                     # Update a group's single preview in place.
            if self._thumb is None:
                self._thumb = self._add(ImageThumb(images[-1]), space=6)
            else:
                self._thumb.set_image(images[-1])

    def _turn_stats(self):
        stats = self.runner.turn_stats()[self._stats_mark:]
        tok = sum(int((s[1] or {}).get("output_tokens") or 0) for s in stats)
        secs = sum(float((s[1] or {}).get("output_s") or 0) for s in stats)
        last = stats[-1][1] if stats else {}
        used = int(last.get("prompt_tokens") or 0) + int(last.get("output_tokens") or 0)
        return (tok / secs if tok and secs > 0 else None), used

    def _on_finished(self, result):
        if self._stopping:              # The UI already shows that the turn stopped.
            self._set_busy(self.runner.busy())          # Ignore output until a new request starts.
            return
        self._flush()
        self._close_group()
        self._set_busy(False)
        secs = time.time() - self._turn_started
        if result.get("is_error"):
            msg = (result.get("result") or "").strip() or \
                tr('{0} failed without providing details. See the last request log.', self.runner.prov.name)
            self._error_callout(msg)
            if "login" in msg.lower():
                self.auth.run(self.runner.prov)
            return
        md = "\n\n".join(a.source_md for a in self._answers if a.source_md.strip())
        tok_s, used = self._turn_stats()
        rate = f"{tok_s:.1f}" if tok_s else ""
        if language() == "pt-BR":
            rate = rate.replace(".", ",")
        extra = f" · {rate} tok/s" if rate else ""
        doc = App.ActiveDocument
        has_params = False
        try:
            has_params = bool(doc and doc.getObject("Parametros"))
        except Exception:
            pass
        self._add(TurnFooter(tr('Completed in {0} · {1}{2}', fmt_secs(secs), self._model_title(), extra),
                             on_copy=(lambda: QtWidgets.QApplication.clipboard().setText(md)) if md else None,
                             on_params=self._open_params if has_params else None), space=8)
        if _is_local(self.runner.prov) and used:
            try:
                ctx = int(self.runner.prov.settings().get("num_ctx") or 0)
            except Exception:
                ctx = 0
            if ctx and used >= 0.8 * ctx:
                self._add(Callout("info", tr('This chat is getting long. Start a new one to help the local model stay on track.'),
                                  [(tr('New chat'), self.new_chat)]), space=8)
        try:
            if doc:
                doc.recompute()
                Gui.updateGui()
        except Exception:
            pass

    def _open_params(self):
        try:
            Gui.ActiveDocument.setEdit("Parametros")
        except Exception:
            pass

    def _error_callout(self, msg):
        # Each retry button refers to its own failed request.
        actions = [(tr('Try again'), lambda _=False, r=self._last_request: self._retry(r))]
        if not _is_local(self.runner.prov) and os.path.exists(self._log_path()):
            actions.append((tr('View log'), self._open_log))
        self._add(Callout("error", msg, actions), space=8)

    def _on_failed(self, msg):
        if self._stopping:
            self._set_busy(self.runner.busy())
            return
        self._flush()
        self._close_group()
        self._set_busy(False)
        if self.stack.currentIndex() != 1:
            self.stack.setCurrentIndex(1)
        self._error_callout(msg)
        if _is_local(self.runner.prov):
            self.auth.run(self.runner.prov)

    # Provider connection

    def _on_auth(self, ok, msg):
        prov = self.runner.prov
        local = _is_local(prov)
        if local:                       # Refresh the model picker with the server's list.
            self._fill_models(prov)
        self._online = bool(ok)
        self._auth_msg = msg or ""
        if ok:
            self.banner.hide()
            if local:
                self.runner.prewarm(self._model)
        elif local:
            title, body = self._local_problem(msg)
            self.banner.show_message("warn", title, body, prov.connect_label)
        elif prov.exe() is None:
            self.banner.show_message("error", tr('{0} is not installed', prov.name),
                                     html.escape(msg or "") + tr(' Install the CLI and click Check again.'))
        else:
            self.banner.show_message("warn", tr('{0} is not connected', prov.name),
                                     html.escape(tr('Click Connect. {0} Then click Check again.', prov.login_hint)),
                                     getattr(prov, "login_label", tr('Connect')))
        self._set_busy(self.runner.busy())

    def _local_problem(self, msg):
        """Return a local connection banner's title and HTML. The status tooltip holds the
        technical error.
        """
        local = next((p for p in PROVIDERS if _is_local(p)), None)
        try:
            ollama = local.settings()["backend"] == "ollama"
        except Exception:
            ollama = True
        if tr('did not respond') in (msg or ""):
            if ollama:
                private = local is not None and _local_host(local) is None
                return (tr('Ollama is not responding'),
                        tr('Open Ollama or run <code>ollama serve</code>.')
                        + (tr(' No data leaves your computer.') if private else ""))
            return (tr('The local AI server is not responding'),
                    tr('Start the server (LM Studio, llama.cpp, etc.) and check its address in Settings.'))
        return tr('Local AI is not ready'), html.escape(msg or "")

    def _open_settings(self):
        from chatcad_settings import LocalSettingsDialog
        prov = self.runner.prov if _is_local(self.runner.prov) else next(
            (p for p in PROVIDERS if _is_local(p)), None)
        if prov is None:
            return
        dlg = LocalSettingsDialog(prov, Gui.getMainWindow())
        try:
            accepted = dlg.exec() == QtWidgets.QDialog.Accepted
        finally:
            dlg.deleteLater()
        if accepted:
            self._sync_footnote()        # The server may have changed between local and remote.
        if accepted and prov is self.runner.prov:
            if self._busy_state:
                self._send_or_stop()     # Stop the turn and close its tool group.
            self.new_chat()              # Discard the old conversation after changing the server or model.
            self._recheck()

    def _open_login(self):
        prov = self.runner.prov
        if _is_local(prov):
            if prov.connect_label == tr('Settings'):
                self._open_settings()
                return
            prov.start_server()          # Start Ollama and check its connection again shortly.
            for ms in (3000, 8000, 15000):
                QtCore.QTimer.singleShot(ms, lambda p=prov: self.auth.run(p) if self.runner.prov is p else None)
            self.banner.show_message("info", tr('Starting Ollama…'),
                                     tr('Checking again in a few seconds.')
                                     + (tr(' No data leaves your computer.') if _local_host(prov) is None else ""))
            return
        cmd = prov.login_cmd()
        if not (cmd and cmd[0]):
            return
        import shlex
        title = "Login - " + prov.name
        if sys.platform == "win32":
            QtCore.QProcess.startDetached("cmd.exe", ["/c", "start", title, "cmd", "/k"] + cmd)
            return
        line = " ".join(shlex.quote(c) for c in cmd)
        if sys.platform == "darwin":
            script = f'tell application "Terminal" to do script "{line}"'
            QtCore.QProcess.startDetached("osascript", ["-e", script, "-e", 'tell application "Terminal" to activate'])
            return
        for term, args in (("x-terminal-emulator", ["-e"]), ("gnome-terminal", ["--"]),
                           ("konsole", ["-e"]), ("xterm", ["-e"])):
            if shutil.which(term):
                QtCore.QProcess.startDetached(term, args + ["sh", "-c", f"{line}; exec $SHELL"])
                return
        QtWidgets.QMessageBox.information(
            self, title, tr('Open a terminal and run:\n\n{0}\n\nThen click Check again in the panel.', line))

    def _apply_provider(self, key, initial=False):
        prov = provider(key)
        if not initial and prov is self.runner.prov:
            return
        if not initial:
            self.new_chat()
        self.runner.set_provider(prov)
        App.ParamGet(PREFS).SetString("Provider", prov.key)
        self._sync_gear()
        self._sync_footnote()
        self._fill_models(prov)
        self._online, self._auth_msg = None, ""
        self.banner.hide()
        self._set_busy(False)
        self._refresh_attachments()
        self.auth.run(prov)

    def _sync_footnote(self):
        prov = self.runner.prov
        if not _is_local(prov):
            text = tr('Enter sends · Shift+Enter adds a line break · Ctrl+V pastes a screenshot')
        else:
            host = _local_host(prov)
            text = (tr('Local model: data stays on this computer. Responses may be slower on a laptop.') if host is None
                    else tr('AI at {0}: requests, document data, and images are sent to this server.', host))
        self.footnote.setText(text)

    def _fill_models(self, prov):
        fetch = getattr(prov, "fetch_models", None)     # Listing Antigravity models can take up to 20 seconds.
        if fetch is not None:
            fetch(self, lambda p=prov: self._fill_models(p) if self.runner.prov is p else None)
        opts = self._model_options(prov, cached=True)
        self._labels = {v: label for label, v in opts}        # Use cached labels during resize.
        values = [v for _l, v in opts]
        saved = App.ParamGet(PREFS).GetString("Model_" + prov.key, "")
        if saved in values:
            self._model = saved
        elif self._model in values and prov is self.runner.prov:
            pass
        else:
            self._model = values[0] if values else ""
        self._update_model_pill()


# ---------------------------------------------------------------------------

def autostart(attempt=1):
    """Install the panel on FreeCAD startup and retry if the window is not ready. Log failures
    to chatcad_startup.log.
    """
    import traceback
    log = os.path.join(App.getUserAppDataDir(), "chatcad_startup.log")
    try:
        mw = Gui.getMainWindow()
        if mw is None or not mw.isVisible():
            raise RuntimeError(tr('The FreeCAD main window is not ready yet'))
        install(mw)
        if mw.findChild(QtWidgets.QDockWidget, DOCK_NAME) is None:
            raise RuntimeError(tr('The panel did not appear in the main window'))
    except Exception as e:
        try:
            with open(log, "a", encoding="utf-8") as f:
                f.write(tr('Attempt {0}: {1}\n{2}\n', attempt, e, traceback.format_exc()))
        except OSError:
            pass
        if attempt < 5:
            QtCore.QTimer.singleShot(2000 * attempt, lambda: autostart(attempt + 1))
        else:
            App.Console.PrintError(tr('Chat CAD: Could not open the panel: {0} (see {1} for details)\n', e, log))


def install(mw=None):
    mw = mw or Gui.getMainWindow()
    old = mw.findChild(QtWidgets.QDockWidget, DOCK_NAME)
    if old:
        return old
    TH.tokens()
    dock = QtWidgets.QDockWidget("Chat CAD", mw)            # windowTitle labels the entry in View > Panels.
    dock.setObjectName(DOCK_NAME)
    dock.setFeatures(QtWidgets.QDockWidget.DockWidgetClosable | QtWidgets.QDockWidget.DockWidgetMovable
                     | QtWidgets.QDockWidget.DockWidgetFloatable)
    dock.setStyleSheet(TH.load_qss())                       # One stylesheet covers the panel, title bar, menus, and tooltips.
    dock.setFont(TH.ui_font(13))
    panel = ChatPanel(dock)
    dock.setWidget(panel)
    title = panel.title
    if App.ParamGet(PREFS).GetBool("NativeTitleBar", False):   # Use a native title bar if FreeCAD's overlay conflicts with the custom one.
        title.set_native(True)
        panel.layout().insertWidget(0, title)
    else:
        title.bind(dock)
        dock.setTitleBarWidget(title)

        def keep(*_):
            if dock.titleBarWidget() is not title:
                dock.setTitleBarWidget(title)
        dock.topLevelChanged.connect(keep)
        dock.dockLocationChanged.connect(keep)
        QtCore.QTimer.singleShot(0, keep)
        QtCore.QTimer.singleShot(2000, keep)
    dock.setMinimumWidth(300)
    mw.addDockWidget(QtCore.Qt.LeftDockWidgetArea, dock)
    others = [d for d in mw.findChildren(QtWidgets.QDockWidget)
              if d is not dock and mw.dockWidgetArea(d) == QtCore.Qt.LeftDockWidgetArea and d.isVisible()]
    if others:
        mw.splitDockWidget(dock, others[0], QtCore.Qt.Horizontal)
    mw.resizeDocks([dock], [360], QtCore.Qt.Horizontal)
    toggle = dock.toggleViewAction()
    toggle.setText("Chat CAD")
    toggle.setShortcut(QtGui.QKeySequence("Ctrl+Shift+Space"))
    toggle.triggered.connect(lambda on: on and QtCore.QTimer.singleShot(0, panel.input.setFocus))
    mw.addAction(toggle)
    dock.show()
    return dock
