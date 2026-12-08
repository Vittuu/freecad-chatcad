# Toggle the Chat CAD dock with Ctrl+Shift+Space.
# FreeCAD executes this script with separate locals.
# Keep deferred code in an imported module so it can resolve its globals.


def _chatcad_start():
    import glob
    import os
    import sys
    import traceback

    import FreeCAD

    # FreeCAD usually adds the add-on to sys.path.
    # Also find it under any folder name used by the Addon Manager.
    for root in (os.path.join(FreeCAD.getUserAppDataDir(), "Mod"), os.path.join(FreeCAD.getHomePath(), "Mod")):
        for hit in glob.glob(os.path.join(root, "*", "chatcad_panel.py")):
            folder = os.path.dirname(hit)
            if folder not in sys.path:
                sys.path.append(folder)
    try:
        import chatcad_panel
        chatcad_panel.autostart()
    except Exception as e:  # Keep FreeCAD running if installing the panel fails.
        log = os.path.join(FreeCAD.getUserAppDataDir(), "chatcad_startup.log")
        try:
            with open(log, "a", encoding="utf-8") as f:
                f.write(traceback.format_exc() + "\n")
        except OSError:
            pass
        from chatcad_i18n import tr
        FreeCAD.Console.PrintError(tr('Chat CAD: Could not open the panel: {0} (see {1} for details)\n', e, log))

from PySide import QtCore  # noqa: E402

QtCore.QTimer.singleShot(1500, _chatcad_start)
