"""Translations for Chat CAD messages. The language is read once per FreeCAD session."""

import json
from functools import lru_cache
from pathlib import Path

PREFS = "User parameter:Plugins/ChatCAD"
LANGUAGES = (("en", "English"), ("pt-BR", "Portugu\u00eas (Brasil)"))


def preferred_language():
    try:
        import FreeCAD as App
    except ImportError:
        return "en"
    code = App.ParamGet(PREFS).GetString("Language", "en")
    return code if code in ("en", "pt-BR") else "en"


@lru_cache(maxsize=1)
def language():
    return preferred_language()


@lru_cache(maxsize=1)
def _portuguese():
    with Path(__file__).with_name("chatcad_pt_br.json").open(encoding="utf-8") as catalog:
        return json.load(catalog)


def tr(message, *values):
    """Translate an English source message and then insert its values."""
    if language() == "pt-BR":
        message = _portuguese().get(message, message)
    return message.format(*values) if values else message

