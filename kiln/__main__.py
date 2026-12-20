import os
import sys

import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, Gtk  # noqa: E402

from . import APP_ID  # noqa: E402
from .window import KilnWindow  # noqa: E402


class KilnApp(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.HANDLES_OPEN)

    def do_startup(self):
        Adw.Application.do_startup(self)
        # running from a source checkout: use the icons in data/
        icons = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                             "data", "icons")
        if os.path.isdir(icons):
            Gtk.IconTheme.get_for_display(Gdk.Display.get_default()).add_search_path(icons)
        Gtk.Window.set_default_icon_name(APP_ID)
        quit_action = Gio.SimpleAction.new("quit", None)
        quit_action.connect("activate", lambda *_: self._quit())
        self.add_action(quit_action)
        for action, accels in (("app.quit", ["<Control>q"]),
                               ("win.add", ["<Control>o"]),
                               ("win.open-project", ["<Control><Shift>o"]),
                               ("win.save-project", ["<Control>s"]),
                               ("win.burn", ["<Control>b"]),
                               ("win.eject", ["<Control>e"]),
                               ("win.refresh", ["F5"]),
                               ("win.preferences", ["<Control>comma"])):
            self.set_accels_for_action(action, accels)

    def _quit(self):
        # goes through the window's close guard while a burn is running
        for window in self.get_windows():
            window.close()

    def do_activate(self):
        window = self.get_active_window() or KilnWindow(self)
        window.present()

    def do_open(self, files, _n_files, _hint):
        self.activate()
        paths = [f.get_path() for f in files if f.get_path()]
        if paths:
            self.get_active_window().open_paths(paths)


def main():
    return KilnApp().run(sys.argv)


if __name__ == "__main__":
    sys.exit(main())
