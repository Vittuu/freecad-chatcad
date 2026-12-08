
import ast
import json
import pathlib
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import chatcad_i18n as i18n


class LocalizationTests(unittest.TestCase):
    def test_english_is_default_and_invalid_preferences_fall_back(self):
        for stored in ("", "invalid"):
            params = SimpleNamespace(GetString=lambda key, default: stored or default)
            freecad = SimpleNamespace(ParamGet=lambda path: params)
            with patch.dict(sys.modules, {"FreeCAD": freecad}):
                self.assertEqual(i18n.preferred_language(), "en")
        with patch.dict(sys.modules, {"FreeCAD": None}):
            self.assertEqual(i18n.preferred_language(), "en")

    def test_dynamic_messages(self):
        key = "Completed in {0} · {1}{2}"
        with patch("chatcad_i18n.language", return_value="en"):
            self.assertEqual(i18n.tr(key, "12 s", "Codex", ""), "Completed in 12 s \u00b7 Codex")
        with patch("chatcad_i18n.language", return_value="pt-BR"):
            self.assertEqual(i18n.tr(key, "12 s", "Codex", ""), "Conclu\u00eddo em 12 s \u00b7 Codex")

    def test_all_source_messages_have_portuguese_translations(self):
        path = pathlib.Path(i18n.__file__).parent
        catalog = json.loads((path / "chatcad_pt_br.json").read_text(encoding="utf-8"))
        messages = set()
        for file in path.glob("*.py"):
            if file.name == "chatcad_i18n.py":
                continue
            tree = ast.parse(file.read_text(encoding="utf-8-sig"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "tr":
                    message = ast.literal_eval(node.args[0])
                    messages.add(message)
                    if len(node.args) > 1 and message in catalog:
                        catalog[message].format(*range(len(node.args) - 1))
        self.assertEqual(messages - catalog.keys(), set())

    def test_missing_translation_falls_back_to_source(self):
        with patch("chatcad_i18n.language", return_value="pt-BR"):
            self.assertEqual(i18n.tr("Unknown label {0}", "Codex"), "Unknown label Codex")


if __name__ == "__main__":
    unittest.main()

