import dataclasses
import os
import threading
import time

import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk  # noqa: E402

from . import APP_ID, VERSION, audio, burn, jobs, media, project  # noqa: E402
from .process import Cancelled, CommandFailed, Runner, log, log_path  # noqa: E402
from .settings import Settings, pick_speed  # noqa: E402

IMAGE_EXTENSIONS = (".iso", ".img", ".cue", ".bin")


def run_in_thread(work, done):
    """Run work() in a thread and deliver done(result, error) on the main loop."""
    def target():
        try:
            result, error = work(), None
        except Exception as e:      # reported to the user by done()
            result, error = None, e
        GLib.idle_add(done, result, error)
    threading.Thread(target=target, daemon=True).start()


def human_size(n):
    for unit in ("B", "KiB", "MiB", "GiB"):
        if n < 1024 or unit == "GiB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def format_clock(seconds):
    seconds = int(max(seconds, 0))
    if seconds >= 3600:
        return f"{seconds // 3600}:{seconds // 60 % 60:02d}:{seconds % 60:02d}"
    return f"{seconds // 60}:{seconds % 60:02d}"


def icon_button(icon, tooltip, callback, *args):
    button = Gtk.Button(icon_name=icon, tooltip_text=tooltip, valign=Gtk.Align.CENTER)
    button.add_css_class("flat")
    button.connect("clicked", lambda _b: callback(*args))
    return button


def files_from_drop(value):
    if isinstance(value, Gdk.FileList):
        return [f.get_path() for f in value.get_files() if f.get_path()]
    return []


CDTEXT_WARNING = "CD-TEXT can only store Western European (Latin-1) characters; " \
                 "the others will show as “_” on the disc."


# ---------------------------------------------------------------- burn dialog


class BurnDialog(Adw.Dialog):
    """Progress for one job; can run the job again (another copy, retry)."""

    def __init__(self, title, on_closed=None, on_progress=None):
        super().__init__(title=title, content_width=460, can_close=False)
        self._on_cancel = None
        self._on_closed = on_closed
        self._on_progress = on_progress
        self._ruins = None          # kind of write-once disc a cancel would ruin
        self._finished = False
        self._started = 0.0
        self._fraction_start = None
        self._phase = ""

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                      margin_top=24, margin_bottom=24, margin_start=24, margin_end=24)
        self.phase = Gtk.Label(label="Starting", xalign=0)
        self.phase.add_css_class("title-3")
        self.bar = Gtk.ProgressBar(show_text=True)
        self.detail = Gtk.Label(xalign=0, wrap=True)
        self.detail.add_css_class("dim-label")
        self.timing = Gtk.Label(xalign=0)
        self.timing.add_css_class("dim-label")
        self.timing.add_css_class("numeric")
        self.explanation = Gtk.Label(xalign=0, wrap=True, visible=False)

        self.log = Gtk.TextView(editable=False, monospace=True, wrap_mode=Gtk.WrapMode.CHAR)
        scroller = Gtk.ScrolledWindow(child=self.log, min_content_height=160)
        self.log_expander = Gtk.Expander(label="Details", child=scroller, visible=False)

        buttons = Gtk.Box(spacing=12, halign=Gtk.Align.END)
        self.extra_buttons = Gtk.Box(spacing=12)
        self.button = Gtk.Button(label="Cancel")
        self.button.connect("clicked", self._clicked)
        buttons.append(self.extra_buttons)
        buttons.append(self.button)

        for w in (self.phase, self.bar, self.detail, self.timing, self.explanation,
                  self.log_expander, buttons):
            box.append(w)

        header = Adw.HeaderBar(show_end_title_buttons=False, show_start_title_buttons=False)
        view = Adw.ToolbarView(content=box)
        view.add_top_bar(header)
        self.set_child(view)
        self._pulse_id = 0
        self._clock_id = 0
        self.connect("closed", self._closed)

    def start(self, on_cancel, ruins=None):
        """(Re)arm the dialog for a run of the job.

        ruins names the write-once disc in the drive ("CD-R"), so cancelling
        while it is being written asks first.
        """
        self._on_cancel = on_cancel
        self._ruins = ruins
        self._finished = False
        self._started = time.monotonic()
        self._fraction_start = None
        self._phase = ""
        self.set_can_close(False)
        self.phase.set_label("Starting")
        self.bar.set_fraction(0)
        self.bar.set_text("")
        self.detail.set_label("")
        self.timing.set_label("")
        self.explanation.set_visible(False)
        self.log_expander.set_visible(False)
        self._set_extra_buttons([])
        self.button.set_label("Cancel")
        self.button.set_sensitive(True)
        self.button.remove_css_class("suggested-action")
        if not self._clock_id:
            self._clock_id = GLib.timeout_add_seconds(1, self._tick)

    def update(self, phase, fraction, detail):
        if self._finished:
            return
        if phase != self._phase:
            # ETA is per phase: converting and writing run at different rates
            self._phase = phase
            self._fraction_start = None
        self.phase.set_label(phase)
        if fraction is None:
            if not self._pulse_id:
                self._pulse_id = GLib.timeout_add(120, self._pulse)
            self.bar.set_text("")
        else:
            self._stop_pulse()
            self.bar.set_fraction(fraction)
            self.bar.set_text(f"{fraction * 100:.0f}%")
            if self._fraction_start is None:
                self._fraction_start = (time.monotonic(), fraction)
        self.detail.set_label(detail or "")
        if self._on_progress:
            self._on_progress(fraction)

    def _eta(self):
        if self._fraction_start is None or self._pulse_id:
            return None
        t0, f0 = self._fraction_start
        f = self.bar.get_fraction()
        elapsed = time.monotonic() - t0
        if f - f0 < 0.05 or elapsed < 5:
            return None
        return elapsed * (1 - f) / (f - f0)

    def _tick(self):
        if self._finished:
            self._clock_id = 0
            return False
        text = f"Elapsed {format_clock(time.monotonic() - self._started)}"
        eta = self._eta()
        if eta is not None:
            text += f" · about {format_clock(eta)} left"
        self.timing.set_label(text)
        return True

    def _pulse(self):
        self.bar.pulse()
        return True

    def _stop_pulse(self):
        if self._pulse_id:
            GLib.source_remove(self._pulse_id)
            self._pulse_id = 0

    def _set_extra_buttons(self, actions):
        while (child := self.extra_buttons.get_first_child()) is not None:
            self.extra_buttons.remove(child)
        for label, callback in actions:
            button = Gtk.Button(label=label)
            button.connect("clicked", lambda _b, cb=callback: cb())
            self.extra_buttons.append(button)

    def finish(self, ok, message, log_text="", explanation="", again=()):
        """again lists (label, callback) pairs for follow-up buttons."""
        self._finished = True
        self._stop_pulse()
        self.phase.set_label("Done" if ok else "Failed")
        if ok:
            self.bar.set_fraction(1.0)
            self.bar.set_text("100%")
        self.detail.set_label(message)
        self.timing.set_label(f"Took {format_clock(time.monotonic() - self._started)}")
        if explanation:
            self.explanation.set_label(explanation)
            self.explanation.set_visible(True)
        if log_text:
            self.log.get_buffer().set_text(log_text)
            self.log_expander.set_visible(True)
        self._set_extra_buttons([a for a in again if a])
        self.button.set_label("Close")
        self.button.set_sensitive(True)
        self.button.add_css_class("suggested-action")
        self.set_can_close(True)
        if self._on_progress:
            self._on_progress(None)

    def _clicked(self, _button):
        ruins = self._ruins() if callable(self._ruins) else self._ruins
        if self._finished:
            self.close()
        elif ruins and self._phase in jobs.WRITE_PHASES:
            self._confirm_cancel()
        else:
            self._cancel()

    def _cancel(self):
        self.button.set_sensitive(False)
        self.button.set_label("Cancelling…")
        self._on_cancel()

    def _confirm_cancel(self):
        dialog = Adw.AlertDialog(
            heading="Stop burning?",
            body=f"A {self._ruins() if callable(self._ruins) else self._ruins} can't be "
                 "erased, so stopping now leaves it unusable.")
        dialog.add_response("keep", "Keep Burning")
        dialog.add_response("stop", "Stop Burning")
        dialog.set_response_appearance("stop", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("keep")
        dialog.set_close_response("keep")

        def response(_d, r):
            if r == "stop" and not self._finished:
                self._cancel()
        dialog.connect("response", response)
        dialog.present(self)

    def _closed(self, _dialog):
        if self._on_closed:
            self._on_closed()


# ---------------------------------------------------------------- pages


class Page(Gtk.Box):
    """Common layout: content on top, capacity + burn button at the bottom."""

    title = ""
    icon = ""

    def __init__(self, window):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.window = window
        self.project_path = None

        self.stack = Gtk.Stack()
        self.stack.set_vexpand(True)
        self.append(self.stack)

        bar = Gtk.ActionBar()
        self.capacity = Gtk.LevelBar(min_value=0, max_value=1, hexpand=True,
                                     valign=Gtk.Align.CENTER)
        self.capacity.add_offset_value("full", 1.0)
        self.capacity.set_size_request(160, -1)
        self.capacity_label = Gtk.Label()
        self.capacity_label.add_css_class("dim-label")
        self.burn_button = Gtk.Button(label="Burn", tooltip_text="Burn (Ctrl+B)")
        self.burn_button.add_css_class("suggested-action")
        self.burn_button.connect("clicked", lambda _b: self.burn())

        box = Gtk.Box(spacing=12, hexpand=True)
        box.append(self.capacity)
        box.append(self.capacity_label)
        bar.pack_start(box)
        bar.pack_end(self.burn_button)
        self.append(bar)

        drop = Gtk.DropTarget.new(Gdk.FileList, Gdk.DragAction.COPY)
        drop.connect("drop", lambda _t, value, _x, _y: self.add_paths(files_from_drop(value)) or True)
        self.add_controller(drop)

    def set_capacity(self, used, total, text):
        self.capacity.set_value(min(used / total, 1.0) if total else 0)
        self.capacity_label.set_label(text)

    def refresh(self):
        pass

    def add_paths(self, paths):
        pass

    def choose(self, *_args):
        pass

    def burn(self):
        pass

    def project(self):
        """This page as a project dict, or None if there is nothing to save."""
        return None

    def load_project(self, data):
        pass


class TrackRow(Gtk.ListBoxRow):
    def __init__(self, page, track):
        super().__init__(activatable=False)
        self.page = page
        self.track = track
        box = Gtk.Box(spacing=8, margin_top=6, margin_bottom=6, margin_start=6, margin_end=6)

        handle = Gtk.Image(icon_name="list-drag-handle-symbolic", tooltip_text="Drag to reorder")
        handle.set_cursor(Gdk.Cursor.new_from_name("grab"))
        drag = Gtk.DragSource(actions=Gdk.DragAction.MOVE)
        drag.connect("prepare", self._drag_prepare)
        drag.connect("drag-begin", self._drag_begin)
        handle.add_controller(drag)

        drop = Gtk.DropTarget.new(GObject.TYPE_STRING, Gdk.DragAction.MOVE)
        drop.connect("drop", self._drop)
        self.add_controller(drop)

        self.number = Gtk.Label(width_chars=3, xalign=1)
        self.number.add_css_class("numeric")
        self.number.add_css_class("dim-label")

        self.title = Gtk.Entry(text=track.title, hexpand=True, placeholder_text="Title")
        self.artist = Gtk.Entry(text=track.artist, hexpand=True, placeholder_text="Artist")
        self.title.connect("changed", self._changed, "title")
        self.artist.connect("changed", self._changed, "artist")
        for entry in (self.title, self.artist):
            self._mark_lossy(entry)

        length = Gtk.Label(label=audio.format_duration(track.duration), width_chars=6, xalign=1)
        length.add_css_class("numeric")

        box.append(handle)
        box.append(self.number)
        box.append(self.title)
        box.append(self.artist)
        box.append(length)
        box.append(icon_button("go-up-symbolic", "Move up", page.move, self, -1))
        box.append(icon_button("go-down-symbolic", "Move down", page.move, self, 1))
        box.append(icon_button("user-trash-symbolic", "Remove", page.remove, self))
        self.set_child(box)

    def _changed(self, entry, attr):
        setattr(self.track, attr, entry.get_text())
        self._mark_lossy(entry)

    @staticmethod
    def _mark_lossy(entry):
        lossy = audio.cdtext_lossy(entry.get_text())
        entry.set_icon_from_icon_name(Gtk.EntryIconPosition.SECONDARY,
                                      "dialog-warning-symbolic" if lossy else None)
        entry.set_icon_tooltip_text(Gtk.EntryIconPosition.SECONDARY,
                                    CDTEXT_WARNING if lossy else None)

    def _drag_prepare(self, _source, _x, _y):
        return Gdk.ContentProvider.new_for_value(str(id(self)))

    def _drag_begin(self, source, _drag):
        source.set_icon(Gtk.WidgetPaintable.new(self), 0, 0)

    def _drop(self, _target, value, _x, _y):
        self.page.move_to(value, self)
        return True


class AudioPage(Page):
    title = "Audio CD"
    icon = "audio-x-generic-symbolic"

    def __init__(self, window):
        super().__init__(window)
        self.rows = []

        empty = Adw.StatusPage(icon_name="audio-x-generic-symbolic", title="Audio CD",
                               description="Drop music files or a playlist here, "
                                           "or add them below.")
        add = Gtk.Button(label="Add Music…", halign=Gtk.Align.CENTER)
        add.add_css_class("pill")
        add.add_css_class("suggested-action")
        add.connect("clicked", lambda _b: self.choose())
        empty.set_child(add)
        self.stack.add_named(empty, "empty")

        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18,
                          margin_top=18, margin_bottom=18, margin_start=18, margin_end=18)
        album = Adw.PreferencesGroup(title="Disc")
        self.album_title = Adw.EntryRow(title="Album title")
        self.album_artist = Adw.EntryRow(title="Album artist")
        for row in (self.album_title, self.album_artist):
            warning = Gtk.Image(icon_name="dialog-warning-symbolic", tooltip_text=CDTEXT_WARNING,
                                visible=False)
            row.add_suffix(warning)
            row.connect("changed", lambda r, w=warning: w.set_visible(
                audio.cdtext_lossy(r.get_text())))
            album.add(row)
        self.gap = Adw.SpinRow.new_with_range(0, 4, 1)
        self.gap.set_title("Pause between tracks")
        self.gap.set_subtitle("Seconds of silence before each track after the first")
        self.gap.set_value(window.settings["gap_seconds"])
        self.gap.connect("notify::value", lambda *_: self.update())
        album.add(self.gap)
        self.level = Adw.SwitchRow(
            title="Even out volume",
            subtitle="For songs from different albums: each track is made about as loud "
                     "as the others. Quiet tracks are only raised as far as they go "
                     "without distorting.",
            active=window.settings["level_volume"])
        self._loading = False
        # remembered for the next CD, unless a project set it
        self.level.connect("notify::active", lambda r, _p: self._loading or
                           window.settings.__setitem__("level_volume", r.get_active()))
        album.add(self.level)

        tracks = Adw.PreferencesGroup(title="Tracks")
        add_more = Gtk.Button(icon_name="list-add-symbolic", tooltip_text="Add music (Ctrl+O)")
        add_more.add_css_class("flat")
        add_more.connect("clicked", lambda _b: self.choose())
        tracks.set_header_suffix(add_more)
        self.list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.list.add_css_class("boxed-list")
        tracks.add(self.list)

        content.append(album)
        content.append(tracks)
        clamp = Adw.Clamp(child=content, maximum_size=900)
        self.stack.add_named(Gtk.ScrolledWindow(child=clamp), "tracks")
        self.update()

    @property
    def tracks(self):
        return [r.track for r in self.rows]

    @property
    def gap_seconds(self):
        return self.gap.get_value()

    def choose(self, *_args):
        dialog = Gtk.FileDialog(title="Add Music")
        f = Gtk.FileFilter(name="Audio and playlists")
        f.add_mime_type("audio/*")
        for ext in audio.PLAYLIST_EXTENSIONS:
            f.add_suffix(ext[1:])
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(f)
        dialog.set_filters(filters)

        def done(d, result):
            try:
                files = d.open_multiple_finish(result)
            except GLib.Error:
                return
            self.add_paths([files.get_item(i).get_path() for i in range(files.get_n_items())])
        dialog.open_multiple(self.window, None, done)

    def add_paths(self, paths):
        files, missing = [], 0
        for p in paths:
            if os.path.isdir(p):
                files += sorted(os.path.join(p, n) for n in os.listdir(p)
                                if os.path.isfile(os.path.join(p, n)))
            elif p.lower().endswith(audio.PLAYLIST_EXTENSIONS):
                try:
                    listed = audio.read_playlist(p)
                except OSError as e:
                    self.window.toast(f"Couldn't read {os.path.basename(p)}: {e.strerror}")
                    continue
                missing += sum(1 for x in listed if not os.path.isfile(x))
                files += [x for x in listed if os.path.isfile(x)]
            else:
                files.append(p)

        def work():
            found, skipped = [], []
            for path in files:
                try:
                    found.append(audio.probe(path))
                except Exception:
                    skipped.append(os.path.basename(path))
            return found, skipped

        def done(result, error):
            if error:
                self.window.toast(str(error))
                return
            found, skipped = result
            was_empty = not self.rows
            for track in found:
                row = TrackRow(self, track)
                self.rows.append(row)
                self.list.append(row)
            if skipped:
                self.window.toast(f"Skipped {len(skipped)} file(s) without audio")
            if missing:
                self.window.toast(f"{missing} file(s) in the playlist weren't found")
            if found and was_empty:
                title, artist = audio.album_info(found)
                if title and not self.album_title.get_text():
                    self.album_title.set_text(title)
                if artist and not self.album_artist.get_text():
                    self.album_artist.set_text(artist)
            self.update()
        run_in_thread(work, done)

    def clear(self):
        for row in self.rows:
            self.list.remove(row)
        self.rows = []

    def project(self):
        if not self.rows:
            return None
        return project.audio_project(self.album_title.get_text(), self.album_artist.get_text(),
                                     self.tracks, int(self.gap_seconds),
                                     self.level.get_active())

    def load_project(self, data):
        self.clear()
        self.album_title.set_text(data["album_title"])
        self.album_artist.set_text(data["album_artist"])
        self.gap.set_value(data["gap_seconds"])
        self._loading = True
        self.level.set_active(data["level_volume"])
        self._loading = False
        entries = data["tracks"]

        def work():
            found, skipped = [], []
            for entry in entries:
                try:
                    track = audio.probe(entry["path"])
                except Exception:
                    skipped.append(os.path.basename(entry["path"]))
                    continue
                # the titles as they were edited, not as the tags have them
                track.title, track.artist = entry["title"], entry["artist"]
                found.append(track)
            return found, skipped

        def done(result, error):
            if error:
                self.window.toast(str(error))
                return
            found, skipped = result
            for track in found:
                row = TrackRow(self, track)
                self.rows.append(row)
                self.list.append(row)
            if skipped:
                self.window.toast(f"Skipped {len(skipped)} file(s) without audio")
            self.update()
        run_in_thread(work, done)

    def _reposition(self, row, j):
        self.rows.remove(row)
        self.rows.insert(j, row)
        self.list.remove(row)
        self.list.insert(row, j)
        self.update()

    def move(self, row, delta):
        j = self.rows.index(row) + delta
        if 0 <= j < len(self.rows):
            self._reposition(row, j)

    def move_to(self, dragged_id, target):
        row = next((r for r in self.rows if str(id(r)) == dragged_id), None)
        if row is not None and row is not target:
            self._reposition(row, self.rows.index(target))

    def remove(self, row):
        self.rows.remove(row)
        self.list.remove(row)
        self.update()

    def update(self):
        for i, row in enumerate(self.rows, 1):
            row.number.set_label(f"{i}")
        self.stack.set_visible_child_name("tracks" if self.rows else "empty")
        seconds = jobs.audio_seconds(self.tracks, self.gap_seconds)
        m = self.window.media
        total = audio.CD_MAX_SECONDS
        if m and m.present and m.is_cd and m.blank and m.free_sectors:
            total = m.free_sectors / media.CD_SECTORS_PER_SECOND
        self.set_capacity(seconds, total,
                          f"{audio.format_duration(seconds)} of {audio.format_duration(total)}")
        self.burn_button.set_sensitive(bool(self.rows))

    def refresh(self):
        self.update()

    def burn(self):
        tracks = self.tracks
        gap = self.gap_seconds
        try:
            jobs.check_audio(self.window.media, tracks, gap)
        except jobs.PreflightError as e:
            self.window.error("Can't burn yet", str(e))
            return
        job = jobs.AudioJob(tracks, self.album_title.get_text(), self.album_artist.get_text(),
                            gap, level=self.level.get_active())
        self.window.start_job("Burning Audio CD", job, copies=True, cleanup=job.cleanup)


class ItemRow(Adw.ActionRow):
    def __init__(self, page, path, size):
        super().__init__(title=GLib.markup_escape_text(os.path.basename(path) or path),
                         subtitle=GLib.markup_escape_text(os.path.dirname(path)))
        self.path = path
        self.size = size
        icon = "folder-symbolic" if os.path.isdir(path) else "text-x-generic-symbolic"
        self.add_prefix(Gtk.Image(icon_name=icon))
        size_label = Gtk.Label(label=human_size(size))
        size_label.add_css_class("dim-label")
        self.add_suffix(size_label)
        self.add_suffix(icon_button("user-trash-symbolic", "Remove", page.remove, self))


class DataPage(Page):
    title = "Data Disc"
    icon = "folder-symbolic"

    def __init__(self, window):
        super().__init__(window)
        self.rows = []

        empty = Adw.StatusPage(icon_name="folder-symbolic", title="Data Disc",
                               description="Drop files and folders here, or add them below.")
        buttons = Gtk.Box(spacing=12, halign=Gtk.Align.CENTER)
        for label, folders in (("Add Files…", False), ("Add Folder…", True)):
            b = Gtk.Button(label=label)
            b.add_css_class("pill")
            b.connect("clicked", lambda _b, f=folders: self.choose(f))
            buttons.append(b)
        empty.set_child(buttons)
        self.stack.add_named(empty, "empty")

        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18,
                          margin_top=18, margin_bottom=18, margin_start=18, margin_end=18)
        disc = Adw.PreferencesGroup(title="Disc")
        self.label = Adw.EntryRow(title="Disc name")
        self.label.set_text("Data disc")
        disc.add(self.label)
        self.append_row = Adw.SwitchRow(
            title="Add to existing disc",
            subtitle="Keep what is on the disc and add these files as a new session. "
                     "Files with the same name replace the old ones.")
        self.append_row.connect("notify::active", lambda *_: self.update())
        disc.add(self.append_row)
        self.open_row = Adw.SwitchRow(
            title="Leave disc open",
            subtitle="Allow adding more files later as new sessions. Some older "
                     "players only read closed discs.")
        disc.add(self.open_row)

        files = Adw.PreferencesGroup(title="Contents")
        suffix = Gtk.Box(spacing=6)
        suffix.append(icon_button("document-new-symbolic", "Add files (Ctrl+O)", self.choose, False))
        suffix.append(icon_button("folder-new-symbolic", "Add folder", self.choose, True))
        files.set_header_suffix(suffix)
        self.list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.list.add_css_class("boxed-list")
        files.add(self.list)

        content.append(disc)
        content.append(files)
        self.stack.add_named(Gtk.ScrolledWindow(child=Adw.Clamp(child=content, maximum_size=900)),
                             "items")
        self.update()

    @property
    def appending(self):
        return self.append_row.get_sensitive() and self.append_row.get_active()

    def choose(self, folders=False):
        dialog = Gtk.FileDialog(title="Add Folder" if folders else "Add Files")

        def done(d, result):
            try:
                if folders:
                    items = d.select_multiple_folders_finish(result)
                else:
                    items = d.open_multiple_finish(result)
            except GLib.Error:
                return
            self.add_paths([items.get_item(i).get_path() for i in range(items.get_n_items())])

        if folders:
            dialog.select_multiple_folders(self.window, None, done)
        else:
            dialog.open_multiple(self.window, None, done)

    def add_paths(self, paths):
        existing = {r.path for r in self.rows}
        paths = [p for p in paths if p not in existing]

        def done(sizes, error):
            if error:
                self.window.toast(str(error))
                return
            for path, size in zip(paths, sizes):
                row = ItemRow(self, path, size)
                self.rows.append(row)
                self.list.append(row)
            self.update()
        run_in_thread(lambda: [jobs.tree_size(p) for p in paths], done)

    def remove(self, row):
        self.rows.remove(row)
        self.list.remove(row)
        self.update()

    def project(self):
        if not self.rows:
            return None
        return project.data_project(self.label.get_text(), [r.path for r in self.rows],
                                    self.open_row.get_active())

    def load_project(self, data):
        for row in self.rows:
            self.list.remove(row)
        self.rows = []
        self.label.set_text(data["label"] or "Data disc")
        self.append_row.set_active(False)
        self.open_row.set_active(data["leave_open"])
        self.update()
        self.add_paths([e["path"] for e in data["items"]])

    def used_bytes(self):
        # ~2% for ISO 9660 / Joliet / Rock Ridge directory overhead
        return int(sum(r.size for r in self.rows) * 1.02) + 2 * 2**20

    def update(self):
        m = self.window.media
        self.append_row.set_sensitive(bool(m and m.present and m.appendable and not m.blank))
        self.open_row.set_sensitive(not self.appending)
        self.stack.set_visible_child_name("items" if self.rows else "empty")
        used = self.used_bytes() if self.rows else 0
        total = m.free_bytes if m and m.present and m.free_sectors else 0
        text = human_size(used) + (f" of {human_size(total)}" if total else "")
        self.set_capacity(used, total or max(used, 1), text)
        self.burn_button.set_sensitive(bool(self.rows))

    def refresh(self):
        self.update()

    def burn(self):
        items = [r.path for r in self.rows]
        append = self.appending
        leave_open = append or self.open_row.get_active()
        try:
            jobs.check_writable(self.window.media, self.used_bytes(), append=append,
                                can_append=True)
        except jobs.PreflightError as e:
            self.window.error("Can't burn yet", str(e))
            return
        job = jobs.DataJob(items, self.label.get_text(), append=append, leave_open=leave_open)
        self.window.start_job("Adding Session" if append else "Burning Data Disc", job,
                              copies=not append)


class ImagePage(Page):
    title = "Disc Image"
    icon = "media-optical-symbolic"

    def __init__(self, window):
        super().__init__(window)
        self.image = None
        self.size = 0
        self.is_cue = False

        self.status = Adw.StatusPage(icon_name="media-optical-symbolic", title="Disc Image",
                                     description="Burn an .iso or BIN/CUE image to a disc.")
        choose = Gtk.Button(label="Choose Image…", halign=Gtk.Align.CENTER)
        choose.add_css_class("pill")
        choose.add_css_class("suggested-action")
        choose.connect("clicked", lambda _b: self.choose())
        self.status.set_child(choose)
        self.stack.add_named(self.status, "main")
        self.update()

    def choose(self, *_args):
        dialog = Gtk.FileDialog(title="Choose Disc Image")
        f = Gtk.FileFilter(name="Disc images")
        for ext in IMAGE_EXTENSIONS:
            f.add_suffix(ext[1:])
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(f)
        dialog.set_filters(filters)

        def done(d, result):
            try:
                path = d.open_finish(result).get_path()
            except GLib.Error:
                return
            self.add_paths([path])
        dialog.open(self.window, None, done)

    def add_paths(self, paths):
        paths = [p for p in paths if os.path.isfile(p)]
        if not paths:
            return
        path = paths[0]
        cue = burn.cue_for(path)
        if path.lower().endswith(".bin") and not cue:
            self.window.error("No cue sheet", f"{os.path.basename(path)} needs a .cue file "
                              "with the same name next to it.")
            return
        if cue:
            try:
                files, tracks = burn.parse_cue(cue)
            except (OSError, burn.CueError) as e:
                self.window.error("Can't use this cue sheet", str(e))
                return
            self.size = sum(os.path.getsize(f) for f in files)
            kinds = "audio" if all(t == "AUDIO" for t in tracks) else "data"
            summary = f"BIN/CUE, {len(tracks)} {kinds} track{'s' if len(tracks) != 1 else ''}"
            path = cue
        else:
            self.size = os.path.getsize(path)
            summary = "ISO image"
        self.image, self.is_cue = path, bool(cue)
        self.status.set_title(GLib.markup_escape_text(os.path.basename(path)))
        self.status.set_description(GLib.markup_escape_text(
            f"{summary}, {human_size(self.size)}\n{os.path.dirname(path)}"))
        self.status.get_child().set_label("Choose Another…")
        self.update()

    def update(self):
        m = self.window.media
        total = m.free_bytes if m and m.present and m.free_sectors else 0
        text = human_size(self.size) + (f" of {human_size(total)}" if total else "") \
            if self.image else ""
        self.set_capacity(self.size, total or max(self.size, 1), text)
        self.burn_button.set_sensitive(self.image is not None)

    def refresh(self):
        self.update()

    def burn(self):
        image = self.image
        try:
            # raw 2352 byte CD sectors don't fit the 2048 byte capacity figure
            needed = 0 if self.is_cue else self.size
            jobs.check_writable(self.window.media, needed, need_cd=self.is_cue)
        except jobs.PreflightError as e:
            self.window.error("Can't burn yet", str(e))
            return
        self.window.start_job("Burning Image", jobs.ImageJob(image), copies=True)


# ---------------------------------------------------------------- preferences


SPEED_CHOICES = [("max", "Fastest"), ("min", "Slowest"), (4, "4x"), (8, "8x"),
                 (10, "10x"), (16, "16x"), (24, "24x"), (48, "48x")]


class PreferencesDialog(Adw.PreferencesDialog):
    def __init__(self, window):
        super().__init__(title="Preferences")
        settings = window.settings
        page = Adw.PreferencesPage()
        group = Adw.PreferencesGroup(title="Burning")

        speed = Adw.ComboRow(title="Default speed",
                             subtitle="Slower speeds are kinder to older drives and discs",
                             model=Gtk.StringList.new([label for _v, label in SPEED_CHOICES]))
        values = [v for v, _label in SPEED_CHOICES]
        speed.set_selected(values.index(settings["speed"])
                           if settings["speed"] in values else 0)
        speed.connect("notify::selected", lambda r, _p: self._set(
            window, "speed", values[r.get_selected()]))
        group.add(speed)

        eject = Adw.SwitchRow(title="Eject when done", active=settings["eject"])
        eject.connect("notify::active", lambda r, _p: self._set(window, "eject", r.get_active()))
        group.add(eject)

        verify = Adw.SwitchRow(title="Verify after burning",
                               subtitle="Read the disc back to make sure the burn worked",
                               active=settings["verify"])
        verify.connect("notify::active", lambda r, _p: self._verify_changed(window, r))
        group.add(verify)

        test = Adw.SwitchRow(title="Test run before burning write-once discs",
                             subtitle="CD-Rs and DVD-Rs are written once with the laser off "
                                      "first. It takes twice as long, but drive and disc "
                                      "problems show up before the disc is used.",
                             active=settings["test_first"])
        test.connect("notify::active", lambda r, _p: self._set(window, "test_first",
                                                               r.get_active()))
        group.add(test)

        audio_group = Adw.PreferencesGroup(title="Audio CDs")
        gap = Adw.SpinRow.new_with_range(0, 4, 1)
        gap.set_title("Default pause between tracks")
        gap.set_subtitle("Seconds; 0 for gapless albums")
        gap.set_value(settings["gap_seconds"])
        gap.connect("notify::value", lambda r, _p: self._set(window, "gap_seconds",
                                                             int(r.get_value())))
        audio_group.add(gap)

        page.add(group)
        page.add(audio_group)
        self.add(page)

    @staticmethod
    def _set(window, key, value):
        window.settings[key] = value
        window.apply_settings(key)

    def _verify_changed(self, window, row):
        if row.get_active():
            self._set(window, "verify", True)
            return
        dialog = Adw.AlertDialog(
            heading="Turn off verification?",
            body="Kiln will no longer read discs back, so a burn that silently "
                 "wrote nothing will be reported as a success.")
        dialog.add_response("cancel", "Keep Verifying")
        dialog.add_response("off", "Turn Off")
        dialog.set_response_appearance("off", Adw.ResponseAppearance.DESTRUCTIVE)

        def response(_d, r):
            if r == "off":
                self._set(window, "verify", False)
            else:
                row.set_active(True)
        dialog.connect("response", response)
        dialog.present(self)


# ---------------------------------------------------------------- window


class KilnWindow(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="Kiln", default_width=900, default_height=680)
        self.settings = Settings()
        self.drives = []
        self.media = None
        self.busy = False
        self._probing = False
        self._loading_drives = False
        self._tray = None
        self._unmounted_at_start = False
        self._runner = None
        self._close_after_job = False

        self.toasts = Adw.ToastOverlay()
        view = Adw.ToolbarView()
        header = Adw.HeaderBar()
        self.view_stack = Adw.ViewStack()
        header.set_title_widget(Adw.ViewSwitcher(stack=self.view_stack,
                                                 policy=Adw.ViewSwitcherPolicy.WIDE))
        menu = Gio.Menu()
        section = Gio.Menu()
        section.append("Copy Disc", "win.copy-disc")
        section.append("Check Disc", "win.check-disc")
        section.append("Save Disc as Image…", "win.save-image")
        section.append("Open Log Folder", "win.open-log")
        menu.append_section(None, section)
        section = Gio.Menu()
        section.append("Open Project…", "win.open-project")
        section.append("Save Project…", "win.save-project")
        menu.append_section(None, section)
        section = Gio.Menu()
        section.append("Preferences", "win.preferences")
        section.append("Keyboard Shortcuts", "win.shortcuts")
        section.append("About Kiln", "win.about")
        menu.append_section(None, section)
        header.pack_end(Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu,
                                       tooltip_text="Main menu", primary=True))
        view.add_top_bar(header)

        # drive bar
        drive_bar = Gtk.Box(spacing=8, margin_top=8, margin_bottom=8,
                            margin_start=12, margin_end=12)
        drive_bar.append(Gtk.Image(icon_name="drive-optical-symbolic"))
        self.drive_list = Gtk.StringList()
        self.drive_dropdown = Gtk.DropDown(model=self.drive_list)
        self.drive_dropdown.connect("notify::selected", lambda *_: self.probe())
        self.media_label = Gtk.Label(label="Looking for drives…", xalign=0, hexpand=True,
                                     ellipsize=3)
        self.media_label.add_css_class("dim-label")

        self.speed_list = Gtk.StringList.new(["Max speed"])
        self.speed_dropdown = Gtk.DropDown(model=self.speed_list, tooltip_text="Write speed")

        options = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6,
                          margin_top=6, margin_bottom=6, margin_start=6, margin_end=6)
        self.eject_switch = Gtk.CheckButton(label="Eject when done",
                                            active=self.settings["eject"])
        self.verify_switch = Gtk.CheckButton(label="Verify after burning",
                                             active=self.settings["verify"])
        self.test_switch = Gtk.CheckButton(
            label="Test run first on write-once discs",
            tooltip_text="Write the disc with the laser off before burning it for real, so "
                         "a problem shows up before the disc is used",
            active=self.settings["test_first"])
        self.simulate_switch = Gtk.CheckButton(label="Simulate only (laser off, nothing is written)")
        self.simulate_switch.connect("toggled", self._simulate_toggled)
        for w in (self.eject_switch, self.verify_switch, self.test_switch,
                  self.simulate_switch):
            options.append(w)
        self.options_button = Gtk.MenuButton(label="Options", tooltip_text="Burn options",
                                             popover=Gtk.Popover(child=options))

        erase_menu = Gio.Menu()
        erase_menu.append("Quick Erase", "win.erase-quick")
        erase_menu.append("Full Erase", "win.erase-full")
        self.erase_button = Gtk.MenuButton(label="Erase", menu_model=erase_menu,
                                           tooltip_text="Erase a rewritable disc")

        drive_bar.append(self.drive_dropdown)
        drive_bar.append(self.media_label)
        drive_bar.append(self.speed_dropdown)
        drive_bar.append(self.options_button)
        drive_bar.append(self.erase_button)
        drive_bar.append(icon_button("view-refresh-symbolic", "Check disc again (F5)", self.probe))
        drive_bar.append(icon_button("media-eject-symbolic", "Eject (Ctrl+E)", self.eject))
        view.add_top_bar(drive_bar)

        self.pages = [AudioPage(self), DataPage(self), ImagePage(self)]
        for page in self.pages:
            self.view_stack.add_titled_with_icon(page, page.title, page.title, page.icon)
        view.set_content(self.view_stack)
        self.view_stack.set_visible_child(self.pages[0])
        self.erase_button.set_sensitive(False)

        self.toasts.set_child(view)
        self.set_content(self.toasts)

        self._add_actions()
        self.connect("close-request", self._close_request)

        run_in_thread(jobs.clean_stale_workdirs, lambda *_: None)
        self.load_drives()
        GLib.timeout_add_seconds(4, self._poll)

    def _add_actions(self):
        actions = {
            "erase-quick": lambda: self.erase(False),
            "erase-full": lambda: self.erase(True),
            "add": lambda: self.current_page.choose(),
            "burn": lambda: self.current_page.burn_button.get_sensitive()
            and self.current_page.burn(),
            "eject": self.eject,
            "refresh": self.probe,
            "check-disc": self.check_disc,
            "copy-disc": self.copy_disc,
            "open-project": self.choose_project,
            "save-project": self.save_project,
            "save-image": self.save_image,
            "open-log": self.open_log,
            "preferences": lambda: PreferencesDialog(self).present(self),
            "shortcuts": self.show_shortcuts,
            "about": self.show_about,
        }
        for name, callback in actions.items():
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", lambda _a, _p, cb=callback: None if self.busy else cb())
            self.add_action(action)

    def open_paths(self, paths):
        """Files opened from the file manager or command line."""
        projects = [p for p in paths if p.lower().endswith(project.EXTENSION)]
        if projects:
            self.open_project(projects[0])
            return
        def is_audio(p):
            if p.lower().endswith(audio.PLAYLIST_EXTENSIONS):
                return True
            content_type, _uncertain = Gio.content_type_guess(p, None)
            return Gio.content_type_is_a(content_type, "audio/*") or \
                content_type.startswith("audio/")

        if all(p.lower().endswith(IMAGE_EXTENSIONS) for p in paths):
            page = self.pages[2]
        elif all(is_audio(p) for p in paths):
            page = self.pages[0]
        else:
            page = self.pages[1]        # folders and anything else
        self.view_stack.set_visible_child(page)
        page.add_paths(paths)

    @property
    def current_page(self):
        return self.view_stack.get_visible_child()

    # ---- helpers

    def toast(self, text):
        self.toasts.add_toast(Adw.Toast(title=GLib.markup_escape_text(text), timeout=4))

    def error(self, heading, body):
        dialog = Adw.AlertDialog(heading=heading, body=body)
        dialog.add_response("ok", "OK")
        dialog.present(self)

    @property
    def drive(self):
        i = self.drive_dropdown.get_selected()
        return self.drives[i].path if 0 <= i < len(self.drives) else None

    @property
    def speed(self):
        i = self.speed_dropdown.get_selected()
        if i <= 0 or not self.media or i > len(self.media.write_speeds):
            return None
        return self.media.write_speeds[i - 1]

    def options(self):
        return jobs.Options(speed=self.speed,
                            eject=self.eject_switch.get_active(),
                            verify=self.verify_switch.get_active(),
                            dummy=self.simulate_switch.get_active(),
                            test_first=self.test_switch.get_active())

    def _simulate_toggled(self, button):
        self.options_button.set_label("Options (simulate)" if button.get_active() else "Options")

    def apply_settings(self, key):
        if key == "eject":
            self.eject_switch.set_active(self.settings["eject"])
        elif key == "verify":
            self.verify_switch.set_active(self.settings["verify"])
        elif key == "test_first":
            self.test_switch.set_active(self.settings["test_first"])
        elif key == "speed" and self.media:
            self.speed_dropdown.set_selected(pick_speed(self.settings["speed"],
                                                        self.media.write_speeds))
        elif key == "gap_seconds":
            self.pages[0].gap.set_value(self.settings["gap_seconds"])

    # ---- drive state

    def load_drives(self):
        if self._loading_drives:
            return
        self._loading_drives = True

        def done(drives, error):
            self._loading_drives = False
            self.drives = drives or []
            self.drive_list.splice(0, self.drive_list.get_n_items(),
                                   [d.name for d in self.drives])
            self.drive_dropdown.set_visible(bool(self.drives))
            if not self.drives:
                self.media_label.set_label("No burner found" if not error else str(error))
                self.set_media(None)
            else:
                self.probe()
        def work():
            # libburn can't open a drive whose disc the desktop automounted
            # (and spends ~12 s retrying), so release burners first
            for d in media.sysfs_drives():
                if media.mounts_of(d.path):
                    try:
                        jobs.release_drive(d.path)
                        self._unmounted_at_start = True
                    except jobs.PreflightError:
                        pass
            return media.list_drives()
        run_in_thread(work, done)

    def probe(self, quiet=False):
        """Read the disc, unless the tray is open or empty.

        quiet is for idle polling: no "Checking disc" label, and a disc that
        is already known isn't read again (that would spin it up).
        """
        drive = self.drive
        if not drive or self.busy or self._probing:
            return
        self._probing = True
        if not quiet:
            self.media_label.set_label("Checking disc…")
        known = self.media is not None and self.media.present

        def work():
            tray = media.tray_status(drive)
            if quiet and known and tray == "disc":
                return tray, None   # same disc still in
            if tray in ("open", "empty", "not ready"):
                return tray, media.Media()     # xorriso would close the tray
            # The desktop automounts inserted discs, and libburn can't use a
            # drive with a mounted disc, so the probe would see no disc.
            unmounted = media.mounts_of(drive)
            if unmounted:
                try:
                    jobs.release_drive(drive)
                except jobs.PreflightError:
                    pass        # the probe then reports the drive as busy
            m = media.probe(drive)
            m.unmounted = unmounted if not media.mounts_of(drive) else []
            return tray, m

        def done(result, error):
            self._probing = False
            if error:
                self.media_label.set_label(f"Couldn't read the drive: {error}")
                self.set_media(None)
                return
            tray, m = result
            if m is None:
                return
            if quiet and tray == self._tray and not m.present and not m.busy \
                    and self.media is not None and not self.media.present:
                return      # still no disc; leave the label alone
            self._tray = tray
            self.set_media(m)
            if tray == "open":
                self.media_label.set_label("Tray is open")
            elif tray == "not ready":
                self.media_label.set_label("Drive is reading the disc…")
            if getattr(m, "unmounted", None) or self._unmounted_at_start:
                self._unmounted_at_start = False
                self.toast("Unmounted the disc so Kiln can read it")
        run_in_thread(work, done)

    def _poll(self):
        if self.busy:
            return True
        if not self.drives:
            self.load_drives()      # a USB burner may have been plugged in
        elif self.drive and not os.path.exists(self.drive):
            self.load_drives()      # ...or unplugged
        else:
            # Watches the tray through the kernel. xorriso only runs when a
            # disc shows up, so an open tray stays open and a loaded disc
            # isn't spun up every few seconds.
            self.probe(quiet=True)
        return True

    def set_media(self, m):
        self.media = m
        if m is not None:
            text = m.describe()
            if m.product:
                text += f" · {m.product.split(',')[-1].strip()}"
            self.media_label.set_label(text)
        speeds = m.write_speeds if m else []
        self.speed_list.splice(0, self.speed_list.get_n_items(),
                               ["Max speed"] + [f"{s:g}x" for s in speeds])
        self.speed_dropdown.set_selected(pick_speed(self.settings["speed"], speeds))
        can_erase = bool(m and m.present and m.rewritable)
        self.erase_button.set_sensitive(can_erase)
        if can_erase:
            self.erase_button.set_tooltip_text("Erase a rewritable disc")
        elif m and m.present:
            self.erase_button.set_tooltip_text(f"A {m.kind} can't be erased; only rewritable discs can")
        else:
            self.erase_button.set_tooltip_text("Insert a rewritable disc to erase it")
        for page in self.pages:
            page.refresh()

    def eject(self):
        drive = self.drive
        if drive and not self.busy:
            run_in_thread(lambda: jobs.eject(drive), lambda *_: self.set_media(media.Media()))

    def erase(self, full):
        if not self.erase_button.get_sensitive():
            return
        if self.media and self.media.blank:
            heading = "This disc is already blank"
            body = "Erase it anyway?"
        else:
            heading = "Erase this disc?"
            body = "Everything on it will be permanently deleted."
        if full:
            body += " A full erase can take over ten minutes."
        dialog = Adw.AlertDialog(heading=heading, body=body)
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("erase", "Erase")
        dialog.set_response_appearance("erase", Adw.ResponseAppearance.DESTRUCTIVE)

        def response(_d, r):
            if r == "erase":
                self.start_job("Erasing Disc", lambda d, _o, run, rep:
                               jobs.run_blank(d, full, run, rep))
        dialog.connect("response", response)
        dialog.present(self)

    def check_disc(self):
        """Verify the disc in the drive: files against their MD5s when it has
        them, otherwise a read of every block."""
        if not self.drive:
            return
        m = self.media
        if not m or not m.present:
            self.error("No disc", "Insert a disc to check it.")
            return
        if m.blank:
            self.error("Blank disc", "This disc is blank, so there is nothing to check.")
            return
        self.start_job("Checking Disc", lambda d, _o, r, rep: jobs.check_disc(d, r, rep),
                       writes=False)

    def copy_disc(self):
        """Read the disc in the drive, then burn it onto another one."""
        if not self.drive:
            return
        m = self.media
        if not m or not m.present:
            self.error("No disc", "Insert the disc you want to copy.")
            return
        if m.blank:
            self.error("Blank disc", "This disc is blank, so there is nothing to copy.")
            return
        job = jobs.CopyJob()
        self.start_job("Copying Disc", job, copies=True, cleanup=job.cleanup)

    def save_image(self):
        if not self.drive:
            return
        m = self.media
        if not m or not m.present or m.blank:
            self.error("No data disc", "Insert a disc with data on it first.")
            return
        dialog = Gtk.FileDialog(title="Save Disc as Image", initial_name="disc.iso")

        def done(d, result):
            try:
                dest = d.save_finish(result).get_path()
            except GLib.Error:
                return

            def burn_it():
                self._job_dialog.close()
                self.view_stack.set_visible_child(self.pages[2])
                self.pages[2].add_paths([dest])

            self.start_job("Saving Disc Image", lambda drv, _o, r, rep:
                           jobs.save_disc_image(drv, dest, r, rep)[0],
                           follow_up=("Burn This Image…", burn_it), writes=False)
        dialog.save(self, None, done)

    # ---- projects

    def _page_for(self, kind):
        return self.pages[0] if kind == "audio" else self.pages[1]

    def choose_project(self):
        dialog = Gtk.FileDialog(title="Open Project")
        f = Gtk.FileFilter(name="Kiln projects")
        f.add_suffix(project.EXTENSION[1:])
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(f)
        dialog.set_filters(filters)

        def done(d, result):
            try:
                path = d.open_finish(result).get_path()
            except GLib.Error:
                return
            self.open_project(path)
        dialog.open(self, None, done)

    def open_project(self, path):
        try:
            data, missing = project.load(path)
        except project.ProjectError as e:
            self.error("Can't open project", str(e))
            return
        page = self._page_for(data["kind"])
        self.view_stack.set_visible_child(page)
        page.load_project(data)
        page.project_path = path
        if missing:
            shown = "\n".join(missing[:5]) + (f"\n… and {len(missing) - 5} more"
                                              if len(missing) > 5 else "")
            self.error("Some files are missing",
                       f"{len(missing)} file(s) in this project weren't found and were "
                       f"left out:\n{shown}")

    def save_project(self):
        page = self.current_page
        data = page.project()
        if data is None:
            self.toast("Projects hold audio CDs and data discs; add some files first"
                       if page in self.pages[:2] else
                       "Projects hold audio CDs and data discs")
            return
        dialog = Gtk.FileDialog(title="Save Project")
        if page.project_path:
            dialog.set_initial_file(Gio.File.new_for_path(page.project_path))
        else:
            dialog.set_initial_name(project.suggested_name(data))

        def done(d, result):
            try:
                path = d.save_finish(result).get_path()
            except GLib.Error:
                return
            try:
                page.project_path = project.save(path, data)
            except OSError as e:
                self.error("Can't save project", f"{path}: {e.strerror}")
                return
            self.toast(f"Saved {os.path.basename(page.project_path)}")
        dialog.save(self, None, done)

    def open_log(self):
        Gtk.FileLauncher.new(Gio.File.new_for_path(log_path())).open_containing_folder(
            self, None, None)

    def show_about(self):
        about = Adw.AboutDialog(
            application_name="Kiln", application_icon=APP_ID, version=VERSION,
            developer_name="Codeminute", license_type=Gtk.License.GPL_3_0,
            website="https://github.com/codeminute-the-dev/kiln",
            issue_url="https://github.com/codeminute-the-dev/kiln/issues",
            comments="Burns audio CDs, data discs and disc images, and reads every "
                     "disc back to prove the burn worked.",
            copyright="© 2026 Codeminute")
        about.present(self)

    def show_shortcuts(self):
        rows = [("Add files", "Ctrl+O"), ("Open project", "Ctrl+Shift+O"),
                ("Save project", "Ctrl+S"), ("Burn", "Ctrl+B"), ("Eject", "Ctrl+E"),
                ("Check disc again", "F5"), ("Preferences", "Ctrl+,"), ("Quit", "Ctrl+Q")]
        group = Adw.PreferencesGroup()
        for title, keys in rows:
            row = Adw.ActionRow(title=title)
            label = Gtk.Label(label=keys)
            label.add_css_class("dim-label")
            row.add_suffix(label)
            group.add(row)
        page = Adw.PreferencesPage()
        page.add(group)
        dialog = Adw.Dialog(title="Keyboard Shortcuts", content_width=360)
        view = Adw.ToolbarView(content=page)
        view.add_top_bar(Adw.HeaderBar())
        dialog.set_child(view)
        dialog.present(self)

    # ---- closing

    def _close_request(self, _window):
        if not self.busy:
            return False
        dialog = Adw.AlertDialog(
            heading="A burn is running",
            body="Closing Kiln now will cancel it, and a partly written disc may need erasing.")
        dialog.add_response("keep", "Keep Burning")
        dialog.add_response("cancel", "Cancel and Close")
        dialog.set_response_appearance("cancel", Adw.ResponseAppearance.DESTRUCTIVE)

        def response(_d, r):
            if r == "cancel" and self.busy and self._runner:
                self._close_after_job = True
                self._runner.cancel()
        dialog.connect("response", response)
        dialog.present(self)
        return True

    # ---- jobs

    def start_job(self, title, job, copies=False, cleanup=None, follow_up=None, writes=True):
        """Run job(drive, options, runner, report) with a progress dialog.

        copies offers "Burn Another Copy" after success and "Try Again" after
        a failure; follow_up is an extra (label, callback) for success. Jobs
        with a check() method offer "Check Again" when verification fails.
        writes is False for jobs that only read the disc.
        """
        if not self.drive or self.busy:
            return

        def go(overrides):
            dialog = BurnDialog(title, on_closed=cleanup, on_progress=self._show_progress)
            self._job_dialog = dialog
            dialog.present(self)
            self._run_job(dialog, title, job, copies, follow_up,
                          "burn" if writes else "read", overrides)

        if isinstance(job, jobs.Job):
            self._check_drive_health(go)
        else:
            go({})

    def _check_drive_health(self, go):
        """Warn before a write-once burn on a drive that recently dropped
        off the bus: one did that, then faked a whole DVD-R burn."""
        drive, m = self.drive, self.media
        if not (m and m.write_once and m.blank) or self.simulate_switch.get_active():
            go({})
            return
        self.busy = True        # no second job while the log is read

        def done(ago, _error):
            self.busy = False
            if ago is None:
                go({})
                return
            if ago < 3600:
                when = f"{max(int(ago // 60), 1)} min ago"
            elif ago < 2 * 86400:
                when = f"{int(ago // 3600)} h ago"
            else:
                when = f"{int(ago // 86400)} days ago"
            body = (f"The system log shows the burner losing its connection to the computer "
                    f"{when}. A drive in that state can report a burn as successful "
                    f"without writing anything, and a {m.kind} can't be erased and reused.\n\n"
                    "Reseating or replacing the drive's cable (or using another SATA "
                    "port) usually fixes it.")
            if m.can_simulate:
                body += " A test run with the laser off catches some of these failures " \
                        "before the disc is used."
            dialog = Adw.AlertDialog(heading="This burner has had connection trouble",
                                     body=body)
            dialog.add_response("cancel", "Cancel")
            dialog.add_response("burn", "Burn Anyway")
            dialog.set_response_appearance("burn", Adw.ResponseAppearance.DESTRUCTIVE)
            if m.can_simulate:
                dialog.add_response("test", "Test Run, Then Burn")
                dialog.set_response_appearance("test", Adw.ResponseAppearance.SUGGESTED)
                dialog.set_default_response("test")
            dialog.set_close_response("cancel")

            def response(_d, r):
                if r == "test":
                    go({"test_first": True})
                elif r == "burn":
                    go({})
            dialog.connect("response", response)
            dialog.present(self)

        run_in_thread(lambda: media.drive_trouble(drive, within=7 * 86400), done)

    def _show_progress(self, fraction):
        self.set_title("Kiln" if fraction is None else f"{fraction * 100:.0f}% · Kiln")

    def _run_job(self, dialog, title, job, copies, follow_up, mode, overrides=None):
        """mode: "burn", "copy" (eject, wait for a disc, burn), "retry" (burn
        again, on a fresh disc if the last one is spent), "check" (verify
        only) or "read" (a job that doesn't write)."""
        drive = self.drive
        if not drive or self.busy:
            return
        overrides = overrides or {}
        opts = dataclasses.replace(self.options(), **overrides)
        runner = Runner()
        self._runner = runner
        m = self.media
        writing = mode not in ("check", "read")
        ruins = m.kind if m and m.write_once and not opts.dummy and writing else None
        if isinstance(job, jobs.CopyJob):
            # the disc in the drive now is the original, not the one written
            ruins = None if opts.dummy else (lambda: job.ruins)
        dialog.start(runner.cancel, ruins=ruins)
        self.busy = True
        app = self.get_application()
        cookie = app.inhibit(self, Gtk.ApplicationInhibitFlags.SUSPEND |
                             Gtk.ApplicationInhibitFlags.LOGOUT, title)
        log(f"job: {title} ({mode}) {opts}")

        def report(phase, fraction, detail):
            GLib.idle_add(dialog.update, phase, fraction, detail)

        def work():
            if mode == "check":
                return job.check(drive, opts, runner, report)
            if mode == "copy":
                job.before_copy(drive, runner, report)
            elif mode == "retry":
                job.before_retry(drive, runner, report)
            return job(drive, opts, runner, report)

        def rerun(next_mode, extra=None):
            return lambda: self._run_job(dialog, title, job, copies, follow_up, next_mode,
                                         {**overrides, **(extra or {})})

        def done(message, error):
            app.uninhibit(cookie)
            self.busy = False
            self._runner = None
            ok = error is None
            retry = ("Try Again", rerun("retry")) if copies else None
            if ok:
                # a verified burn proves the drive writes, so copies skip the test run
                proven = {"test_first": False} if opts.verify and not opts.dummy else None
                more = follow_up or (("Burn Another Copy", rerun("copy", proven))
                                     if copies else None)
                dialog.finish(True, message, again=[more])
            elif isinstance(error, Cancelled):
                dialog.finish(False, "Cancelled. A partly written disc may need erasing."
                              if writing else "Cancelled.")
            elif isinstance(error, jobs.TestRunFailed):
                skip = ("Burn Without Test Run", rerun("burn", {"test_first": False}))
                dialog.finish(False, str(error), error.tail, explanation=error.explanation,
                              again=[skip if not opts.dummy else None])
            elif isinstance(error, jobs.VerifyFailed):
                check = ("Check Again", rerun("check")) if hasattr(job, "check") else None
                dialog.finish(False, str(error), again=[check, retry])
            elif isinstance(error, CommandFailed):
                dialog.finish(False, f"The burn failed ({error}).", error.tail,
                              explanation=error.explanation, again=[retry])
            else:
                dialog.finish(False, str(error), again=[
                    retry if not isinstance(error, jobs.PreflightError) else None])
            outcome = "done" if ok else f"failed ({type(error).__name__})"
            log(f"job: {title} {outcome}: {message if ok else error}")
            if not isinstance(error, Cancelled):
                self._notify(title, ok, message if ok else str(error))
            if self._close_after_job:
                dialog.close()
                self.close()
                return
            self.probe()

        run_in_thread(work, done)

    def _notify(self, title, ok, text):
        if self.is_active():
            return
        note = Gio.Notification.new(f"{title}: done" if ok else f"{title}: failed")
        note.set_body(text)
        self.get_application().send_notification("job", note)
