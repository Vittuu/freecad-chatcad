"""Local AI settings for Ollama and OpenAI-compatible servers."""

try:
    from PySide import QtCore, QtGui, QtWidgets
except ImportError:                       # Tests outside FreeCAD
    from PySide6 import QtCore, QtGui, QtWidgets

from chatcad_i18n import tr

import chatcad_icons as I
import chatcad_llm as L
import chatcad_theme as TH
from chatcad_local import Catalog, _base, _is_loopback
from chatcad_theme import T, set_prop

BACKENDS = [("Ollama", "ollama"), (tr('OpenAI-compatible (LM Studio, llama.cpp, etc.)'), "openai")]
DEFAULT_URLS = {"ollama": "http://127.0.0.1:11434", "openai": "http://127.0.0.1:1234/v1"}
THINK = [(tr('Off (fastest)'), "off"), (tr('Only in Plan mode'), "auto"), (tr('Always'), "on")]
KEEP = [(tr('30 minutes (faster follow-up responses)'), "30m"), (tr('5 minutes'), "5m"),
        (tr('1 hour'), "1h")]


class Combo(QtWidgets.QComboBox):
    """Draw the combo arrow because the stylesheet hides the native one."""

    def paintEvent(self, e):
        super().paintEvent(e)
        p = QtGui.QPainter(self)
        p.drawPixmap(self.width() - 20, (self.height() - 12) // 2,
                     I.pixmap("chevron-down", T["text3"] if self.isEnabled() else T["text4"], 12))
        p.end()


def privacy_note(base_url):
    """Describe data as local only when the URL uses loopback."""
    url = _base({"base_url": base_url or ""})
    if _is_loopback(url):
        return (tr('Models run on this computer. No data leaves it. On a CPU without a graphics card, allow one to two minutes per step.'))
    host = QtCore.QUrl(url).host() or url
    return (tr('The server at {0} is on another computer. Requests, document data (names and parameters), and images are sent to it.', host))


def _section(text):
    lab = QtWidgets.QLabel(text.upper())
    lab.setObjectName("ccSection")
    return lab


def _hair():
    f = QtWidgets.QFrame()
    f.setObjectName("ccHair")
    return f


def _form():
    form = QtWidgets.QFormLayout()
    form.setLabelAlignment(QtCore.Qt.AlignRight | QtCore.Qt.AlignVCenter)
    form.setFieldGrowthPolicy(QtWidgets.QFormLayout.AllNonFixedFieldsGrow)
    form.setHorizontalSpacing(14)
    form.setVerticalSpacing(8)
    return form


class LocalSettingsDialog(QtWidgets.QDialog):
    """Edit local provider preferences and use the panel's Catalog to test the connection."""

    LABEL_W = 132

    def __init__(self, prov, parent=None):
        super().__init__(parent)
        TH.ensure()
        self.prov = prov
        self.setObjectName("ccSettings")
        self.setAttribute(QtCore.Qt.WA_StyledBackground)
        self.setStyleSheet(TH.load_qss())          # The dialog is parented to the main window and needs its own stylesheet.
        self.setFont(TH.ui_font(13))
        self.setWindowTitle(tr('Chat CAD — Local AI'))
        self.setMinimumWidth(540)
        cfg = prov.settings()

        # Header
        head = QtWidgets.QHBoxLayout()
        head.setSpacing(10)
        tile = QtWidgets.QLabel()
        tile.setObjectName("ccTile")
        tile.setAlignment(QtCore.Qt.AlignCenter)
        tile.setPixmap(I.pixmap("cpu", T["brand"], 16))
        col = QtWidgets.QVBoxLayout()
        col.setSpacing(2)
        title = QtWidgets.QLabel(tr('Local AI'))
        title.setObjectName("ccDlgTitle")
        self.privacy = hint = QtWidgets.QLabel(privacy_note(cfg["base_url"]))
        hint.setObjectName("ccHint")
        hint.setWordWrap(True)
        col.addWidget(title)
        col.addWidget(hint)
        head.addWidget(tile, 0, QtCore.Qt.AlignTop)
        head.addLayout(col, 1)

        # Server
        server = _form()
        self.backend = Combo()
        for label, key in BACKENDS:
            self.backend.addItem(label, key)
        self.backend.setCurrentIndex(max(0, self.backend.findData(cfg["backend"])))
        self.backend.currentIndexChanged.connect(self._backend_changed)
        server.addRow(self._label(tr('Server')), self.backend)

        self.url = QtWidgets.QLineEdit(cfg["base_url"])
        self.url.setPlaceholderText(DEFAULT_URLS["ollama"])
        self.url.textChanged.connect(self._sync_privacy)
        server.addRow(self._label(tr('Address')), self.url)

        self.key = QtWidgets.QLineEdit(cfg["api_key"])
        self.key.setEchoMode(QtWidgets.QLineEdit.Password)
        self.key.setPlaceholderText(tr('Optional (only if the server requires it)'))
        self.key_label = self._label(tr('API key'))
        server.addRow(self.key_label, self.key)

        self.test_btn = QtWidgets.QPushButton(tr('Test connection'))
        self.test_btn.setObjectName("ccBtn")
        self.test_btn.setCursor(QtCore.Qt.PointingHandCursor)
        self.test_btn.setIcon(I.icon("refresh", T["text2"], 14))
        self.test_btn.setIconSize(QtCore.QSize(14, 14))
        self.test_btn.setAutoDefault(False)
        self.test_btn.clicked.connect(self._test)
        self.test_icon = QtWidgets.QLabel()
        self.test_icon.setFixedSize(14, 14)
        self.test_icon.hide()
        self.test_out = QtWidgets.QLabel("")
        self.test_out.setObjectName("ccTestOut")
        self.test_out.setWordWrap(True)
        test_row = QtWidgets.QHBoxLayout()
        test_row.setSpacing(8)
        test_row.addWidget(self.test_btn, 0, QtCore.Qt.AlignTop)
        test_row.addWidget(self.test_icon, 0, QtCore.Qt.AlignVCenter)
        test_row.addWidget(self.test_out, 1)
        server.addRow(self._label(""), test_row)

        # Model
        model = _form()
        self.vision = Combo()
        self.vision.setToolTip(tr('If the main model cannot process images, this model describes attached images as text (for example, gemma3:4b).'))
        model.addRow(self._label(tr('Vision model')), self.vision)

        self.openai_vision = QtWidgets.QCheckBox(tr('The selected model supports images'))
        self.openai_vision.setChecked(bool(cfg["openai_vision"]))
        model.addRow(self._label(""), self.openai_vision)

        self.think = Combo()
        for label, key in THINK:
            self.think.addItem(label, key)
        self.think.setCurrentIndex(max(0, self.think.findData(cfg["think"])))
        self.think.setToolTip(tr('Reasoning makes the model more deliberate, but can take several minutes per step on a laptop CPU.'))
        model.addRow(self._label(tr('Reasoning')), self.think)

        self.ctx = Combo()
        for n in (4096, 8192, 16384, 32768):
            self.ctx.addItem(f"{n // 1024}k tokens", n)
        self.ctx.setCurrentIndex(max(0, self.ctx.findData(int(cfg["num_ctx"]))))
        self.ctx.setToolTip(tr('The model’s conversation context. 8K is a good balance for CPU use. Larger contexts require more RAM.'))
        model.addRow(self._label(tr('Context')), self.ctx)

        self.steps = QtWidgets.QSpinBox()
        self.steps.setButtonSymbols(QtWidgets.QAbstractSpinBox.NoButtons)    # Hide native spinbox arrows to match the theme.
        self.steps.setToolTip(tr('Enter a number from 2 to 30, or use the mouse wheel or arrow keys.'))
        self.steps.setRange(2, 30)
        self.steps.setValue(int(cfg["max_steps"]))
        self.steps.setSuffix(tr(' steps per request'))
        model.addRow(self._label(tr('Limit')), self.steps)

        # Memory and safety
        mem = _form()
        self.keep = Combo()
        for label, key in KEEP:
            self.keep.addItem(label, key)
        idx = self.keep.findData(cfg["keep_alive"])
        if idx < 0:
            self.keep.addItem(str(cfg["keep_alive"]), cfg["keep_alive"])
            idx = self.keep.count() - 1
        self.keep.setCurrentIndex(idx)
        mem.addRow(self._label(tr('Keep loaded')), self.keep)

        self.unload = QtWidgets.QCheckBox(tr('Unload the model after each response'))
        self.unload.setChecked(bool(cfg["unload_after"]))
        self.unload.setToolTip(tr('This frees RAM between responses. The next request takes longer because the model must reload.'))
        mem.addRow(self._label(""), self.unload)

        self.backup = QtWidgets.QCheckBox(tr('Back up the file before each change'))
        self.backup.setChecked(bool(cfg["backup"]))
        self.autosave = QtWidgets.QCheckBox(tr('Save the document after each response'))
        self.autosave.setChecked(bool(cfg["autosave"]))
        mem.addRow(self._label(tr('Safety')), self.backup)
        mem.addRow(self._label(""), self.autosave)

        # Dialog actions
        buttons = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.Save | QtWidgets.QDialogButtonBox.Cancel)
        save = buttons.button(QtWidgets.QDialogButtonBox.Save)
        save.setText(tr('Save'))
        save.setObjectName("ccPrimary")
        save.setCursor(QtCore.Qt.PointingHandCursor)
        cancel = buttons.button(QtWidgets.QDialogButtonBox.Cancel)
        cancel.setText(tr('Cancel'))
        cancel.setObjectName("ccSecondary")
        cancel.setCursor(QtCore.Qt.PointingHandCursor)
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)

        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(20, 18, 20, 16)
        lay.setSpacing(10)
        lay.addLayout(head)
        lay.addSpacing(4)
        for name, form in ((tr('Server'), server), (tr('Model'), model), (tr('Memory and safety'), mem)):
            lay.addWidget(_hair())
            lay.addWidget(_section(name))
            lay.addLayout(form)
        lay.addSpacing(6)
        lay.addWidget(_hair())
        lay.addWidget(buttons)
        self._server_form, self._model_form = server, model

        self._catalog = None
        self._fill_vision(cfg)
        self._backend_changed(initial=True)
        # Focus the window initially. Focus rings appear during keyboard navigation.
        self.setFocusPolicy(QtCore.Qt.StrongFocus)

    def showEvent(self, e):
        super().showEvent(e)
        QtCore.QTimer.singleShot(0, self, lambda: self.setFocus(QtCore.Qt.OtherFocusReason))

    def _label(self, text):
        lab = QtWidgets.QLabel(text)
        lab.setMinimumWidth(self.LABEL_W)
        lab.setAlignment(QtCore.Qt.AlignRight | QtCore.Qt.AlignVCenter)
        return lab

    # ----------------------------------------------------------------------------
    def _fill_vision(self, cfg, catalog=None):
        self.vision.clear()
        self.vision.addItem(tr('Automatic (use an installed vision model)'), "auto")
        self.vision.addItem(tr('None'), "")
        for info in (self.prov.catalog() if catalog is None else catalog):
            if info.get("vision"):
                self.vision.addItem(info["name"], info["name"])
        idx = self.vision.findData(cfg["vision_model"])
        if idx < 0 and cfg["vision_model"]:
            self.vision.addItem(cfg["vision_model"], cfg["vision_model"])
            idx = self.vision.count() - 1
        self.vision.setCurrentIndex(max(0, idx))

    def _sync_privacy(self, *_):
        self.privacy.setText(privacy_note(self.url.text().strip() or DEFAULT_URLS[self.backend.currentData()]))

    def _backend_changed(self, *_, initial=False):
        key = self.backend.currentData()
        ollama = key == "ollama"
        if not initial:
            self.url.setText(DEFAULT_URLS[key])
        self.url.setPlaceholderText(DEFAULT_URLS[key])
        self._server_form.setRowVisible(self.key, not ollama)          # Hide the entire row without leaving a gap.
        self._model_form.setRowVisible(self.openai_vision, not ollama)
        for w in (self.vision, self.keep, self.unload):
            w.setEnabled(ollama)

    def _values(self):
        return {
            "backend": self.backend.currentData(),
            "base_url": self.url.text().strip() or DEFAULT_URLS[self.backend.currentData()],
            "api_key": self.key.text().strip(),
            "vision_model": self.vision.currentData(),
            "openai_vision": self.openai_vision.isChecked(),
            "think": self.think.currentData(),
            "num_ctx": int(self.ctx.currentData()),
            "max_steps": int(self.steps.value()),
            "keep_alive": self.keep.currentData(),
            "unload_after": self.unload.isChecked(),
            "backup": self.backup.isChecked(),
            "autosave": self.autosave.isChecked(),
        }

    def _test(self):
        """Test unsaved settings with a temporary provider."""
        from chatcad_local import LocalProvider, Settings
        tmp = LocalProvider(Settings(dict(self.prov.settings(), **self._values())))
        self._catalog = Catalog(tmp, self)
        self._catalog.ready.connect(self._tested)
        self.test_btn.setEnabled(False)
        self.show_result("", tr('Testing…'))
        self._tmp = tmp
        self._catalog.refresh()

    def show_result(self, state, msg):
        """Show a neutral, successful, or failed test result."""
        set_prop(self.test_out, "state", state)
        self.test_out.setText(msg)
        if state:
            ok = state == "ok"
            self.test_icon.setPixmap(I.pixmap("check-circle" if ok else "x-circle",
                                              T["success"] if ok else T["danger"], 14))
        self.test_icon.setVisible(bool(state))
        QtCore.QTimer.singleShot(0, self._grow)

    def _grow(self):
        lay = self.layout()
        need = lay.totalHeightForWidth(self.width()) if lay.hasHeightForWidth() else lay.totalSizeHint().height()
        if self.isVisible() and self.height() < need:
            self.resize(self.width(), need)

    def _tested(self, ok, msg):
        self.test_btn.setEnabled(True)
        self.test_out.setToolTip("" if ok else msg)              # Put the technical error in the tooltip.
        if ok:
            names = [i["name"] for i in L.rank_models(self._tmp.catalog())][:4]
            msg += (": " + ", ".join(names)) if names else ""
        elif tr('did not respond') in msg:
            msg = (tr('Could not connect to {0}. Check that the server is running and its address is correct.', self._tmp.settings()['base_url']))
        self.show_result("ok" if ok else "error", msg)
        if ok:                                                   # Vision models from the tested server
            vision = self.vision.currentData()
            self._fill_vision(dict(self._tmp.settings(), vision_model=vision), self._tmp.catalog())

    def _save(self):
        values = self._values()
        if self._catalog is not None and getattr(self, "_tmp", None) is not None:
            values["catalog"] = self._tmp.settings()["catalog"]     # Reuse the tested model list.
        self.prov.store.save(**values)
        self.accept()
