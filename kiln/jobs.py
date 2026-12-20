"""Burn jobs: prepare, write, then read the disc back to prove it worked.

Every job runs in a worker thread and reports through
report(phase, fraction, detail). Nothing is ejected until verification has
read the disc, so a tool that claims success without writing (wodim on some
drives) cannot slip through.

A job is called to burn and verify, and its check() method verifies again
without burning, for when the first check couldn't read the disc.
"""

import dataclasses
import mmap
import os
import shutil
import struct
import subprocess
import tempfile
import time

from . import burn, media
from .process import Cancelled, CommandFailed, Runner, log

# After finalizing, drives take a while to reload the disc. Until then they
# report an unknown status and the TOC can't be read.
SETTLE_TIMEOUT = 90
SETTLE_INTERVAL = 3
SETTLE_INTERVAL_MAX = 6

# Some drives never read a freshly burned disc until it is taken out and put
# back (seen on the Optiarc AD-5240S with a small data CD; the disc was fine).
# After this long Kiln reloads the disc itself.
RELOAD_AFTER = 45
# How long to wait for someone to push a tray in that the drive can't close
TRAY_WAIT = 300

# Phases in which stopping ruins a write-once disc
WRITE_PHASES = ("Writing", "Writing lead-in", "Finalizing")
TEST_PHASE = "Test run"

# Audio track lengths on the disc may differ from the source by the pre-gap
# of the next track and libburn's rounding to whole sectors.
AUDIO_LENGTH_TOLERANCE = 2 * media.CD_SECTORS_PER_SECOND

READ_CHUNK = 1 << 20
STALE_WORKDIR_AGE = 3600


class VerifyFailed(Exception):
    """Reading the disc back showed the burn didn't work."""


class VerifyInconclusive(VerifyFailed):
    """The disc couldn't be read back, so the burn is unproven either way."""


UNREADABLE = ("The burn finished, but the drive couldn't read the disc back, so it "
              "isn't verified. That doesn't mean the disc is bad: take it out, put it "
              "back in and press Check Again.")


class PreflightError(Exception):
    pass


class TestRunFailed(Exception):
    """The test run with the laser off failed. The disc wasn't written."""

    def __init__(self, message, tail="", explanation=""):
        super().__init__(message)
        self.tail = tail
        self.explanation = explanation


class EraseFailed(Exception):
    pass


class NoFileSystem(PreflightError):
    """The disc has no ISO 9660 file system to save as an image."""


class DriveFaking(TestRunFailed):
    """The drive took data faster than it can write (SpeedWatch tripped)."""

    def __init__(self, watch, what="test run"):
        super().__init__(
            f"Kiln stopped the {what} because " + faking_text(watch) + " The disc "
            "hasn't been written to.",
            explanation="Failing drives and loose cables do this. Reseat or replace the "
                        "drive's cable (on a desktop PC, try another SATA cable and port), "
                        "then try again.")


def faking_text(watch):
    return (f"the drive took the data at {watch.peak:.0f}x, but it can write this disc "
            f"at {watch.max_speed:g}x at most, so the data isn't really going onto it.")


@dataclasses.dataclass
class Options:
    """Per-burn settings taken from the drive bar and preferences."""
    speed: float = None         # None: drive maximum
    eject: bool = True
    verify: bool = True
    dummy: bool = False         # simulate: laser off, nothing is written
    test_first: bool = False    # write-once discs: simulate, then burn for real


def _cache_dir():
    base = os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
    path = os.path.join(base, "kiln")
    os.makedirs(path, exist_ok=True)
    return path


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


WORKDIR_PREFIXES = ("audio-", "copy-")


def make_workdir(prefix="audio-"):
    """A temporary folder for converted audio or a disc being copied, tagged
    with our pid."""
    path = tempfile.mkdtemp(prefix=prefix, dir=_cache_dir())
    with open(os.path.join(path, "pid"), "w") as f:
        f.write(str(os.getpid()))
    return path


def clean_stale_workdirs(cache=None, now=None):
    """Remove audio work folders left behind by a crashed or killed Kiln.

    A folder is stale when the Kiln that made it is gone, or when it has no
    pid file and is older than an hour. Returns the removed paths.
    """
    cache = cache or _cache_dir()
    now = now or time.time()
    removed = []
    for name in os.listdir(cache):
        path = os.path.join(cache, name)
        if not name.startswith(WORKDIR_PREFIXES) or not os.path.isdir(path):
            continue
        try:
            with open(os.path.join(path, "pid")) as f:
                pid = int(f.read().strip())
            stale = pid != os.getpid() and not _pid_alive(pid)
        except (OSError, ValueError):
            stale = now - os.path.getmtime(path) > STALE_WORKDIR_AGE
        if stale:
            shutil.rmtree(path, ignore_errors=True)
            removed.append(path)
    if removed:
        log(f"removed {len(removed)} stale work folder(s)")
    return removed


def wait_for_written_disc(drive, runner, report=None, timeout=SETTLE_TIMEOUT,
                          min_sessions=1):
    """Probe until the drive reports a disc with data, or give up.

    Right after a burn drives take a while to read the new table of
    contents. If one still can't after RELOAD_AFTER seconds, the disc is
    reloaded once, which is what a person would do. Returns the last probe.
    """
    start = time.monotonic()
    deadline = start + timeout
    interval = SETTLE_INTERVAL
    reloaded = False
    while True:
        # An open tray means someone is at it, and probing would pull it in
        # under their hands. ("empty" isn't trusted: a drive that can't make
        # sense of a disc tells the kernel there is none.)
        if media.tray_status(drive) == "open":
            if report:
                report("Verifying", None, "Close the tray so Kiln can check the disc")
            if time.monotonic() >= deadline + TRAY_WAIT:
                return media.Media()
            _sleep(SETTLE_INTERVAL, runner)
            continue
        _unmount_quietly(drive)
        m = media.probe(drive)
        if m.present and not m.blank and m.sessions >= min_sessions:
            return m
        now = time.monotonic()
        if not reloaded and now - start >= RELOAD_AFTER and (m.unreadable or not m.present):
            reloaded = True
            reload_disc(drive, runner, report)
            deadline = time.monotonic() + timeout
            interval = SETTLE_INTERVAL
            continue
        if now >= deadline:
            return m
        _sleep(interval, runner)
        # each probe takes the drive for a moment; don't keep it from settling
        interval = min(interval + 1, SETTLE_INTERVAL_MAX)


def reload_disc(drive, runner, report=None):
    """Open and close the tray so the drive reads the disc afresh."""
    log(f"reloading the disc in {drive}: the drive can't read it")
    if report:
        report("Verifying", None, "The drive can't read the new disc yet; reloading it")
    media.open_tray(drive)
    _sleep(2, runner)
    if not (media.can_close_tray(drive) and media.close_tray(drive)):
        if report:
            report("Verifying", None, "Push the tray back in so Kiln can check the disc")
    deadline = time.monotonic() + TRAY_WAIT
    while media.tray_status(drive) == "open" and time.monotonic() < deadline:
        _sleep(1, runner)
    if report:
        report("Verifying", None, "Waiting for the drive to read the disc")


def _unmount_quietly(drive):
    """The desktop may automount the disc while Kiln waits for it."""
    if media.mounts_of(drive):
        try:
            release_drive(drive)
        except PreflightError:
            pass


def wait_for_blank_disc(drive, runner, timeout=SETTLE_TIMEOUT):
    """After erasing, drives keep reporting the old "closed" status for a
    while (about 25 s on the Optiarc AD-5240S) before they show blank."""
    deadline = time.monotonic() + timeout
    while True:
        m = media.probe(drive)
        if (m.present and m.blank) or time.monotonic() >= deadline:
            return m
        _sleep(SETTLE_INTERVAL, runner)


def wait_for_writable_disc(drive, runner, report, why="for the next copy"):
    """After ejecting: wait until a blank or rewritable disc is in."""
    report("Insert a disc", None, f"Insert a blank or rewritable disc {why}")
    while True:
        # probing with xorriso would close the tray while the disc is swapped
        if media.tray_status(drive) in (None, "disc"):
            m = media.probe(drive)
            if m.present and (m.blank or m.rewritable):
                return m
            if m.present:
                report("Insert a disc", None, f"This {m.kind} already has data on it; "
                       "insert a blank or rewritable disc")
        _sleep(SETTLE_INTERVAL, runner)


def ensure_usable_disc(drive, runner, report):
    """Before trying again: a write-once disc from a failed burn is spent,
    so ask for another instead of failing on it."""
    if media.tray_status(drive) not in (None, "disc"):
        return wait_for_writable_disc(drive, runner, report, "to try again")
    m = media.probe(drive)
    if m.present and m.write_once and not m.blank:
        eject(drive)
        return wait_for_writable_disc(drive, runner, report, "to try again")
    return m


def _sleep(seconds, runner):
    for _ in range(int(seconds * 4)):
        if runner.cancelled:
            raise Cancelled()
        time.sleep(0.25)


def eject(drive):
    subprocess.run(["xorriso", "-outdev", drive, "-eject", "all"],
                   capture_output=True, timeout=60)


def release_drive(drive):
    """Unmount the disc if the desktop automounted it.

    libburn can't take a drive that has a mounted filesystem, which shows up
    as an unexplained non-zero exit from cdrskin or xorriso.
    """
    points = media.mounts_of(drive)
    if not points:
        return
    log(f"unmounting {drive} from {', '.join(points)}")
    subprocess.run(["udisksctl", "unmount", "--no-user-interaction", "-b", drive],
                   capture_output=True, timeout=60)
    for point in media.mounts_of(drive):
        subprocess.run(["gio", "mount", "-u", point], capture_output=True, timeout=60)
    still = media.mounts_of(drive)
    if still:
        raise PreflightError(f"The disc is mounted at {still[0]} and couldn't be "
                             "unmounted. Close any windows showing it and try again.")


def erase_if_needed(drive, opts, runner, report):
    """Erase a rewritable disc that has data, and wait until it reads blank.

    Returns a fresh probe of the disc.

    The burn tools can erase as part of the burn (blank=as_needed), but
    straight after erasing some drives (the Optiarc AD-5240S) keep reporting
    the disc as closed for about 25 s, so xorriso and cdrskin then refuse to
    write to it and exit with an error. Erasing first and waiting avoids that.
    """
    m = media.probe(drive)
    if not (m.present and m.rewritable and not m.blank):
        return m
    if opts.dummy:
        raise PreflightError("A simulation needs a blank disc; this one has data on it "
                             "and erasing it would not be a simulation. Erase it first.")
    progress = burn.XorrisoProgress()

    def on_line(line):
        if progress.feed(line):
            report("Erasing", progress.fraction, "The disc has data on it")

    report("Erasing", None, "The disc has data on it")
    runner.run(burn.blank_command(drive, False), on_line)
    report("Erasing", None, "Waiting for the drive to report a blank disc")
    m = wait_for_blank_disc(drive, runner)
    if not m.blank:
        raise EraseFailed("Erasing the disc before burning didn't leave it blank.")
    return m


def _on_disc(size):
    """Every file starts on a new 2048 byte sector."""
    return -(-size // media.SECTOR) * media.SECTOR


def tree_size(path):
    """Space a file or folder takes on the disc."""
    if os.path.isfile(path):
        return _on_disc(os.path.getsize(path))
    total = 0
    for root, dirs, files in os.walk(path):
        total += media.SECTOR * len(dirs)
        for name in files:
            try:
                total += _on_disc(os.path.getsize(os.path.join(root, name)))
            except OSError:
                pass
    return total


def unreadable_files(items):
    """Files and folders the burn tool won't be able to read.

    xorriso refuses them before writing, but only after a rewritable disc
    was erased for the burn; checking first keeps the disc as it was.
    """
    bad = []

    def check(path):
        if os.path.islink(path) or not os.path.isfile(path):
            return              # links and special files are stored, not read
        if not os.access(path, os.R_OK):
            bad.append(path)

    for item in items:
        if not os.path.lexists(item):
            bad.append(item)
        elif os.path.isdir(item) and not os.path.islink(item):
            for root, dirs, files in os.walk(item, onerror=lambda e: bad.append(e.filename)):
                for name in dirs:
                    d = os.path.join(root, name)
                    if not os.path.islink(d) and not os.access(d, os.R_OK | os.X_OK):
                        bad.append(d)
                for name in files:
                    check(os.path.join(root, name))
        else:
            check(item)
    return sorted(set(bad))


def check_readable(items):
    bad = unreadable_files(items)
    if bad:
        shown = "\n".join(bad[:5]) + (f"\n… and {len(bad) - 5} more" if len(bad) > 5 else "")
        raise PreflightError(f"Kiln can't read {len(bad)} of the files to burn, so the "
                             f"burn would fail. Fix their permissions or remove them:\n{shown}")


# ---------------------------------------------------------------- preflight


def check_writable(m, needed_bytes, need_cd=False, append=False, can_append=False):
    """can_append: the job could add to the disc instead (data discs)."""
    if not m or not m.present:
        raise PreflightError("Insert a disc first.")
    if need_cd and not m.is_cd:
        raise PreflightError(f"Audio needs a CD; this is a {m.kind}.")
    if append:
        if not m.appendable:
            raise PreflightError("This disc can't take another session. "
                                 "Turn off “Add to existing disc” to start over.")
    elif m.write_once and not m.blank:
        if not m.appendable:
            raise PreflightError(f"This {m.kind} is closed and can't be written. "
                                 "Insert a blank disc.")
        # Burning a new disc onto one that has data writes a second session
        # that hides the first; audio and images there don't play or boot.
        hint = ("Turn on “Add to existing disc” to add the files to it, or insert "
                "a blank disc." if can_append else "Insert a blank disc.")
        raise PreflightError(f"This {m.kind} already has data on it. {hint}")

    # Rewritable discs get erased as needed, so their whole capacity counts
    capacity = m.free_bytes
    if m.rewritable and not m.blank and not append:
        capacity = 0    # unknown until erased; checked again by the burner
    if capacity and needed_bytes > capacity:
        raise PreflightError(
            f"Too much data: {needed_bytes / 2**20:.0f} MiB for "
            f"{capacity / 2**20:.0f} MiB free.")


def audio_seconds(tracks, gap_seconds=0):
    """Playing time on the disc, including the gaps between tracks."""
    return sum(t.duration for t in tracks) + gap_seconds * max(len(tracks) - 1, 0)


def check_audio(m, tracks, gap_seconds=0):
    from . import audio
    if not tracks:
        raise PreflightError("Add some tracks first.")
    if len(tracks) > audio.CD_MAX_TRACKS:
        raise PreflightError(f"An audio CD holds at most {audio.CD_MAX_TRACKS} tracks.")
    seconds = audio_seconds(tracks, gap_seconds)
    if seconds > audio.CD_MAX_SECONDS:
        raise PreflightError(f"Too long: {audio.format_duration(seconds)} of music "
                             f"for an 80 minute CD.")
    sectors = int(seconds * media.CD_SECTORS_PER_SECOND)
    check_writable(m, 0, need_cd=True)
    if m.blank and m.free_sectors and sectors > m.free_sectors:
        minutes = m.free_sectors / media.CD_SECTORS_PER_SECOND / 60
        raise PreflightError(f"Too long for this disc ({minutes:.0f} minutes).")


def check_space(path, needed_bytes, what="to prepare the tracks"):
    """Converted audio is about 10 MiB a minute; make sure it fits first."""
    free = shutil.disk_usage(path).free
    if needed_bytes > free:
        raise PreflightError(
            f"Not enough free space in {path} {what}: "
            f"{needed_bytes / 2**20:.0f} MiB needed, {free / 2**20:.0f} MiB free.")


# ---------------------------------------------------------------- writing


def _write(drive, opts, runner, report, m, command, new_progress, describe, cwd=None):
    """Run the burn tool, after a test run with the laser off when that was
    asked for and can save a write-once disc.

    command(dummy) gives the argv, new_progress() a progress parser and
    describe(progress) the detail line. Returns the real run's SpeedWatch.
    """
    if opts.test_first and not opts.dummy and m.write_once and m.blank:
        if m.can_simulate:
            _run_writer(drive, opts, runner, report, m, command, new_progress, describe,
                        cwd, test=True)
            report(TEST_PHASE, None, "Test passed. Waiting for the drive")
            after = wait_for_blank_disc(drive, runner)
            if not after.blank:
                raise TestRunFailed(
                    "After the test run the drive no longer reports a blank disc "
                    f"({after.describe()}), so Kiln didn't burn it. A drive that writes "
                    "with the laser meant to be off is faulty.")
            m = after
        else:
            log(f"no test run: a {m.kind} can't be written with the laser off")
    return _run_writer(drive, opts, runner, report, m, command, new_progress, describe,
                       cwd, test=opts.dummy)


def _run_writer(drive, opts, runner, report, m, command, new_progress, describe, cwd, test):
    progress = new_progress()
    max_speed = m.write_speeds[0] if m.write_speeds else None
    watch = burn.SpeedWatch(max_speed, m.speed_unit)
    testing = test and not opts.dummy     # Kiln's own test run, not a simulation
    stopped = []

    def on_line(line):
        if not progress.feed(line):
            return
        if watch.feed(progress.bytes_written) and test and not stopped:
            # nothing is written in a test, so stopping costs nothing
            stopped.append(True)
            runner.abort(DriveFaking(watch, "test run" if testing else "simulation"))
        detail = describe(progress)
        if testing:
            report(TEST_PHASE, progress.fraction,
                   "Laser off, nothing is written yet" + (f" · {detail}" if detail else ""))
        else:
            report(progress.phase, progress.fraction, detail)

    if testing:
        report(TEST_PHASE, 0.0, "Checking the drive and disc with the laser off first")
    else:
        report("Starting", 0.0, "Waiting for the drive")
    try:
        runner.run(command(test), on_line, cwd=cwd)
    except CommandFailed as e:
        if testing:
            raise TestRunFailed(f"The test run failed ({e}), so Kiln didn't burn the "
                                "disc. It hasn't been written to.",
                                e.tail, e.explanation) from None
        raise
    if watch.tripped:
        log(f"drive took data at {watch.peak:.1f}x; it offers {max_speed:g}x at most")
    return watch


# ---------------------------------------------------------------- jobs


class Job:
    """Calling a job burns and verifies; check() only verifies.

    Subclasses provide burn(), verify() and done_message().
    """

    def __init__(self):
        self.watch = None

    def __call__(self, drive, opts, runner, report):
        release_drive(drive)
        self.watch = self.burn(drive, opts, runner, report)
        if opts.verify and not opts.dummy:
            self._verify(drive, runner, report)
        return self.finish(drive, opts)

    def check(self, drive, opts, runner, report):
        """Verify again, for when the first check couldn't read the disc."""
        release_drive(drive)
        self._verify(drive, runner, report)
        return self.finish(drive, dataclasses.replace(opts, verify=True, dummy=False))

    def _verify(self, drive, runner, report):
        report("Verifying", None, "Reading the disc back")
        try:
            self.verify(drive, runner, report)
        except VerifyFailed as e:
            if self.watch is not None and self.watch.tripped:
                # the disc isn't merely unreadable: nothing went onto it
                raise VerifyFailed(f"During the burn {faking_text(self.watch)} "
                                   f"The drive is probably failing.\n\n{e}") from None
            raise

    def finish(self, drive, opts):
        if opts.eject:
            eject(drive)
        if opts.dummy:
            return "Simulation finished. Nothing was written to the disc."
        message = self.done_message()
        if not opts.verify:
            message = message.replace(" and verified", "") + " (not verified)"
            if self.watch is not None and self.watch.tripped:
                message += (f"\n\nWarning: {faking_text(self.watch)} "
                            "Check the disc before you rely on it.")
        return message

    def before_retry(self, drive, runner, report):
        """Get the drive ready for Try Again."""
        return ensure_usable_disc(drive, runner, report)

    def before_copy(self, drive, runner, report):
        """Get the drive ready for Burn Another Copy."""
        eject(drive)
        return wait_for_writable_disc(drive, runner, report)

    def burn(self, drive, opts, runner, report):
        raise NotImplementedError

    def verify(self, drive, runner, report):
        raise NotImplementedError

    def done_message(self):
        return "Disc written and verified."


def _detail_with_track(total):
    def describe(progress):
        detail = f"Track {progress.track} of {total}" if progress.track else ""
        if progress.speed:
            detail += f" at {progress.speed:g}x"
        return detail
    return describe


def _detail_speed(progress):
    return f"{progress.speed:g}x" if progress.speed else ""


class AudioJob(Job):
    """Audio CD burn. Converted tracks are kept so further copies skip it.

    Call cleanup() once no more copies are wanted.
    """

    def __init__(self, tracks, album_title, album_artist, gap_seconds=0, level=False):
        super().__init__()
        # snapshot, so edits made while the dialog is open don't leak in
        self.tracks = [dataclasses.replace(t) for t in tracks]
        self.album_title = album_title
        self.album_artist = album_artist
        self.gap_seconds = gap_seconds
        self.level = level      # even out the volume of the tracks
        self.volumes = []
        self.workdir = None
        self.wavs = []
        self.cdtext = True      # False: burn without a CD-TEXT sheet

    def cleanup(self):
        if self.workdir:
            shutil.rmtree(self.workdir, ignore_errors=True)
        self.workdir = None
        self.wavs = []

    def prepare(self, runner, report):
        from . import audio
        if self.wavs:
            return
        self.cleanup()      # a half-finished earlier attempt
        tracks = self.tracks
        cache = _cache_dir()
        needed = sum(t.sectors for t in tracks) * media.CD_AUDIO_SECTOR + 50 * 2**20
        check_space(cache, needed)
        self.workdir = make_workdir()
        volumes = self.measure(runner, report) if self.level else [1.0] * len(tracks)
        wavs = []
        for i, (track, volume) in enumerate(zip(tracks, volumes), 1):
            dest = os.path.join(self.workdir, f"track{i:02d}.wav")

            def progress(f, i=i, track=track):
                report("Preparing tracks", ((i - 1) + f) / len(tracks),
                       f"Converting track {i} of {len(tracks)}: {track.title}")

            audio.convert_to_cd_wav(track.path, dest, progress,
                                    is_cancelled=lambda: runner.cancelled, volume=volume)
            wavs.append(dest)

        with open(os.path.join(self.workdir, "cdtext.v07t"), "wb") as f:
            f.write(audio.make_v07t_sheet(self.album_title, self.album_artist, tracks))
        self.wavs = wavs

    def measure(self, runner, report):
        """Volume factor per track that evens out their loudness."""
        from . import audio
        tracks = self.tracks
        measured = []
        for i, track in enumerate(tracks, 1):
            def progress(f, i=i, track=track):
                report("Measuring volume", ((i - 1) + f) / len(tracks),
                       f"Track {i} of {len(tracks)}: {track.title}")

            measured.append(audio.measure_loudness(track.path, progress,
                                                   is_cancelled=lambda: runner.cancelled))
        self.volumes = audio.level_volumes(measured)
        log("levelling: " + ", ".join(
            f"{t.title or i}: {g:+.1f} dB peak {p:.2f} -> x{v:.2f}"
            for i, (t, (g, p), v) in enumerate(zip(tracks, measured, self.volumes), 1)))
        return self.volumes

    def burn(self, drive, opts, runner, report):
        check_audio(media.probe(drive), self.tracks, self.gap_seconds)
        self.prepare(runner, report)
        # the disc may have been swapped while the tracks were converted
        m = erase_if_needed(drive, opts, runner, report)
        check_audio(m, self.tracks, self.gap_seconds)
        wavs = self.wavs
        sheet = os.path.join(self.workdir, "cdtext.v07t") if self.cdtext else None
        return _write(drive, opts, runner, report, m,
                      lambda dummy: burn.audio_command(
                          drive, wavs, sheet, opts.speed, eject=False,
                          gap_seconds=self.gap_seconds, dummy=dummy),
                      lambda: burn.CdrskinProgress([os.path.getsize(w) for w in wavs]),
                      _detail_with_track(len(wavs)))

    def verify(self, drive, runner, report):
        verify_audio(drive, self.tracks, runner, self.gap_seconds, report)

    def done_message(self):
        return f"Audio CD written and verified: {len(self.tracks)} tracks."


class DataJob(Job):
    def __init__(self, items, label, append=False, leave_open=False):
        super().__init__()
        self.items = list(items)
        self.label = label
        self.append = append
        self.leave_open = leave_open or append
        self.sessions_before = 0

    def burn(self, drive, opts, runner, report):
        report("Checking files", None, "Making sure every file can be read")
        check_readable(self.items)
        m = media.probe(drive)
        check_writable(m, 0, append=self.append, can_append=True)
        if not self.append:
            m = erase_if_needed(drive, opts, runner, report)
        self.sessions_before = m.sessions if self.append else 0
        return _write(drive, opts, runner, report, m,
                      lambda dummy: burn.data_command(
                          drive, self.items, self.label, opts.speed, eject=False,
                          append=self.append, dummy=dummy, leave_open=self.leave_open),
                      burn.XorrisoProgress, _detail_speed)

    def verify(self, drive, runner, report):
        verify_data(drive, runner, report, self.sessions_before)

    def done_message(self):
        what = "Session added to" if self.append else "Data disc"
        return f"{what} “{burn.volume_label(self.label)}” written and verified."


class ImageJob(Job):
    """An .iso/.img image, or BIN/CUE when the image has a cue sheet."""

    def __init__(self, image):
        super().__init__()
        self.image = image
        self.cue = burn.cue_for(image)
        self.tracks = []

    def burn(self, drive, opts, runner, report):
        m = media.probe(drive)
        if self.cue:
            files, self.tracks = burn.parse_cue(self.cue)
            check_writable(m, 0, need_cd=True)
        else:
            files = [self.image]
            check_writable(m, os.path.getsize(self.image))
        for f in files:
            try:
                with open(f, "rb") as src:
                    src.read(media.SECTOR)
            except OSError as e:
                raise PreflightError(f"Can't read {os.path.basename(f)}: {e.strerror}.") \
                    from None
        m = erase_if_needed(drive, opts, runner, report)

        if not self.cue:
            return _write(drive, opts, runner, report, m,
                          lambda dummy: burn.image_command(drive, self.image, opts.speed,
                                                           eject=False, dummy=dummy),
                          lambda: burn.CdrskinProgress([os.path.getsize(self.image)]),
                          _detail_speed)

        sizes = [os.path.getsize(f) for f in files]
        if len(files) != len(self.tracks):
            sizes = [sum(sizes)]
        return _write(drive, opts, runner, report, m,
                      lambda dummy: burn.cue_command(drive, os.path.basename(self.cue),
                                                     opts.speed, eject=False, dummy=dummy),
                      lambda: burn.CdrskinProgress(sizes),
                      _detail_with_track(len(self.tracks)),
                      cwd=os.path.dirname(os.path.abspath(self.cue)))

    def verify(self, drive, runner, report):
        if self.cue:
            if not self.tracks:
                self.tracks = burn.parse_cue(self.cue)[1]
            verify_cue(drive, len(self.tracks), runner, report)
        else:
            verify_image(drive, self.image, runner, report)

    def done_message(self):
        if self.cue:
            return (f"{os.path.basename(self.cue)} written and verified: "
                    f"{len(self.tracks)} tracks.")
        return f"{os.path.basename(self.image)} written and verified."


def run_blank(drive, full, runner: Runner, report):
    release_drive(drive)
    m = media.probe(drive)
    if not m.present:
        raise PreflightError("Insert a disc first.")
    if not m.rewritable:
        raise PreflightError(f"A {m.kind} can't be erased; only rewritable discs can.")

    progress = burn.XorrisoProgress()
    progress.phase = "Erasing"

    def on_line(line):
        if progress.feed(line):
            report("Erasing", progress.fraction, "")

    report("Erasing", None, "Waiting for the drive")
    started = time.monotonic()
    runner.run(burn.blank_command(drive, full), on_line)
    took = time.monotonic() - started

    report("Verifying", None, "Waiting for the drive to report a blank disc")
    after = wait_for_blank_disc(drive, runner)
    if not after.blank:
        raise VerifyFailed("Erase finished, but the disc doesn't read as blank.")
    if full and took < shortest_full_erase(m):
        log(f"full erase took {took:.0f} s; at least {shortest_full_erase(m):.0f} s expected")
        return (f"Disc erased, but the drive finished a full erase in {took:.0f} seconds, "
                "too fast to have gone over the whole disc. It most likely did a quick "
                "erase. The disc reads as blank and can be burned; old data may still be "
                "recoverable from it.")
    return "Disc erased."


def shortest_full_erase(m):
    """Seconds a full erase needs at least: every sector, at twice the
    drive's fastest write speed for the disc."""
    sectors = m.overall_sectors or (359_847 if m.is_cd else 2_295_104)
    speed = (m.write_speeds[0] if m.write_speeds else 10.0) * 2
    return sectors * media.SECTOR / (speed * m.speed_unit)


# ---------------------------------------------------------------- verification


def _require_written(m):
    if m.present and m.blank:
        raise VerifyFailed("The burner reported success, but the disc is still blank: "
                           "nothing was written.")
    if not m.present or m.sessions < 1:
        raise VerifyInconclusive(UNREADABLE)


def _read_toc_until(drive, runner, good):
    """Track lengths from the TOC, retried until good(lengths) or timeout."""
    lengths, deadline = [], time.monotonic() + SETTLE_TIMEOUT
    while True:
        _unmount_quietly(drive)
        try:
            lengths = burn.toc_track_lengths(
                Runner().run(burn.toc_command(drive), keep_all=True))
        except CommandFailed:
            lengths = []       # drive not ready yet
        if good(lengths) or time.monotonic() >= deadline:
            return lengths
        _sleep(SETTLE_INTERVAL, runner)


def check_audio_lengths(expected, found, tolerance=AUDIO_LENGTH_TOLERANCE, gap_sectors=0):
    """Raise VerifyFailed unless the disc's tracks match the burned ones.

    expected are source lengths in sectors; found are TOC lengths, which
    include the pre-gap that precedes the next track.
    """
    if len(found) != len(expected):
        raise VerifyFailed(f"Expected {len(expected)} tracks on the disc, found {len(found)}.")
    for i, (want, got) in enumerate(zip(expected, found), 1):
        extra = gap_sectors if i < len(expected) else 0
        if abs(got - want - extra) > tolerance:
            raise VerifyFailed(
                f"Track {i} is {got / media.CD_SECTORS_PER_SECOND:.1f} s on the disc "
                f"but should be {want / media.CD_SECTORS_PER_SECOND:.1f} s.")


def verify_audio(drive, tracks, runner, gap_seconds=0, report=None):
    _require_written(wait_for_written_disc(drive, runner, report))
    expected = [t.sectors for t in tracks]
    found = _read_toc_until(drive, runner, lambda lengths: len(lengths) == len(expected))
    if not found:
        raise VerifyInconclusive(UNREADABLE)
    check_audio_lengths(expected, found,
                        gap_sectors=int(round(gap_seconds * media.CD_SECTORS_PER_SECOND)))


def verify_cue(drive, track_count, runner, report=None):
    _require_written(wait_for_written_disc(drive, runner, report))
    found = _read_toc_until(drive, runner, lambda lengths: len(lengths) == track_count)
    if not found:
        raise VerifyInconclusive(UNREADABLE)
    if len(found) != track_count:
        raise VerifyFailed(f"Expected {track_count} tracks on the disc, found {len(found)}.")


def verify_data(drive, runner, report=None, sessions_before=0):
    m = wait_for_written_disc(drive, runner, report, min_sessions=sessions_before + 1)
    _require_written(m)
    if m.sessions <= sessions_before:
        raise VerifyFailed(f"The drive took the data but the disc still lists "
                           f"{m.sessions} session(s), so the new files can't be read. "
                           "Some drives and discs don't support adding sessions; "
                           "burn all the files to a fresh disc instead.")
    if report:
        report("Verifying", None, "Comparing every file with its checksum")
    verify_md5(drive, runner, report)


def verify_image(drive, image, runner, report):
    _require_written(wait_for_written_disc(drive, runner, report))
    compare_with_disc(drive, image, os.path.getsize(image), runner, report)


def verify_md5(drive, runner, report=None):
    def on_line(line):
        if report and "content bytes read" in line:
            report("Verifying", None, "Read back " + line.split(":", 2)[-1].strip())

    _unmount_quietly(drive)
    try:
        out = runner.run(burn.check_md5_command(drive), on_line, tail_lines=20)
    except CommandFailed as e:
        raise md5_error(e) from None
    check_md5_result(out)
    return out


def md5_error(e):
    """VerifyFailed for a failed `xorriso -check_md5_r` run."""
    # one "MD5 MISMATCH: '/path'" line per file, then a summary
    bad = [line for line in e.tail.splitlines() if line.startswith("MD5 MISMATCH")]
    if bad:
        return VerifyFailed(f"{len(bad)} file(s) on the disc don't match what was "
                            f"burned:\n" + "\n".join(bad[:5]))
    if "mismatch" in e.tail.lower():
        return VerifyFailed("Files on the disc don't match what was burned.\n" + e.tail)
    return VerifyFailed(f"The disc couldn't be read back ({e}).\n{e.tail}")


def check_md5_result(out):
    """Only an explicit match counts; "no checksums found" is a failure."""
    if burn.NO_ISO in out:
        raise VerifyFailed("The disc has no file system on it: the burn didn't write "
                           "anything readable.")
    if burn.MD5_NONE in out:
        raise VerifyFailed("The disc has no checksums to compare with, so it "
                           "couldn't be verified.")
    if burn.MD5_MATCH not in out:
        raise VerifyFailed("Reading the disc back didn't confirm the checksums.\n" + out)


def _open_direct(path):
    """Open a block device bypassing the page cache, so we read the disc
    and not whatever the kernel cached before the burn."""
    try:
        return os.open(path, os.O_RDONLY | os.O_DIRECT), True
    except (OSError, AttributeError):
        fd = os.open(path, os.O_RDONLY)
        try:
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        except (OSError, AttributeError):
            pass
        return fd, False


def compare_with_disc(drive, image, size, runner, report, opener=_open_direct):
    """Byte-compare an image with the first size bytes of the disc."""
    # Right after burning, the kernel may still report the blank disc's size
    # until it notices the media change, so wait for the whole image to show.
    deadline = time.monotonic() + SETTLE_TIMEOUT
    while True:
        try:
            fd, direct = opener(drive)
        except OSError:
            fd = None
        if fd is not None:
            end = os.lseek(fd, 0, os.SEEK_END)
            if end >= size or time.monotonic() >= deadline:
                break
            os.close(fd)
        elif time.monotonic() >= deadline:
            raise VerifyInconclusive(UNREADABLE)
        _sleep(SETTLE_INTERVAL, runner)

    buf = mmap.mmap(-1, READ_CHUNK)     # page aligned, as O_DIRECT requires
    try:
        with open(image, "rb") as src:
            offset = 0
            while offset < size:
                if runner.cancelled:
                    raise Cancelled()
                want = src.read(READ_CHUNK)
                got = _read_at(fd, buf, offset, direct, limit=size)[:len(want)]
                if got != want:
                    if len(got) < len(want):
                        raise VerifyFailed(
                            f"The disc ends at {(offset + len(got)) / 2**20:.0f} MiB; "
                            f"the image is {size / 2**20:.0f} MiB.")
                    first = next(i for i in range(len(want)) if got[i] != want[i])
                    raise VerifyFailed(f"The disc differs from the image at byte "
                                       f"{offset + first:,}.")
                offset += len(want)
                report("Verifying", offset / size,
                       f"Compared {offset / 2**20:.0f} of {size / 2**20:.0f} MiB")
    finally:
        buf.close()
        os.close(fd)


def _read_at(fd, buf, offset, direct, limit=None):
    """Read up to READ_CHUNK bytes at offset, never past limit.

    Reads must not run past the written area: the kernel reports the size of
    the whole disc, and a read that spans into unwritten sectors can come
    back as garbage for the whole request instead of an error (seen on the
    Optiarc AD-5240S). The length is kept a whole number of sectors, as
    O_DIRECT requires.
    """
    length = READ_CHUNK
    if limit is not None:
        remaining = limit - offset
        length = min(READ_CHUNK, -(-remaining // media.SECTOR) * media.SECTOR)
    try:
        if direct:
            n = os.preadv(fd, [memoryview(buf)[:length]], offset)
            return buf[:n]
        return os.pread(fd, length, offset)
    except OSError as e:
        raise VerifyFailed(f"Read error on the disc at {offset / 2**20:.0f} MiB: "
                           f"{e.strerror}.") from None


# ---------------------------------------------------------------- checking a disc


def check_disc(drive, runner, report):
    """Check the disc in the drive, whatever burned it.

    Data discs burned by Kiln carry an MD5 for every file, so every file is
    compared with it. Other data discs are read block by block, which shows
    damage but not whether the right files are on them. Audio CDs can only
    be checked for a readable table of contents.
    """
    release_drive(drive)
    report("Checking", None, "Reading the disc")
    m = media.probe(drive)
    if not (m.present and (m.blank or m.sessions)):
        m = wait_for_written_disc(drive, runner, report)
    if m.present and m.blank:
        return "The disc is blank."
    if not m.present or not m.sessions:
        raise VerifyInconclusive("The drive can't read this disc's table of contents. "
                                 "Take it out, put it back in and try again; if that "
                                 "doesn't help, the disc is unreadable in this drive.")

    if not m.data_blocks:
        lengths = _read_toc_until(drive, runner, bool)
        if not lengths:
            raise VerifyInconclusive("The drive can't read this disc's track list.")
        from .audio import format_duration
        total = sum(lengths) / media.CD_SECTORS_PER_SECOND
        return (f"Audio CD: {len(lengths)} tracks, {format_duration(total)}. Its track list "
                "reads fine; Kiln can't check the audio itself.")

    report("Checking", None, "Comparing every file with its checksum")
    _unmount_quietly(drive)
    try:
        out = runner.run(burn.check_md5_command(drive), keep_all=True)
    except CommandFailed as e:
        if burn.MD5_NONE not in e.tail:
            raise md5_error(e) from None
        out = e.tail
    if burn.MD5_NONE in out and burn.NO_ISO not in out:
        return _read_test(drive, m, runner, report)
    check_md5_result(out)
    return "Every file on the disc matches the checksum it was burned with."


def _read_test(drive, m, runner, report):
    total = m.data_blocks or m.readable_sectors or 0

    def on_line(line):
        n = burn.blocks_read(line)
        if n is not None:
            report("Checking", min(n / total, 1.0) if total else None,
                   f"Read {n * media.SECTOR / 2**20:.0f} of "
                   f"{total * media.SECTOR / 2**20:.0f} MiB")

    report("Checking", 0.0 if total else None,
           "The disc has no checksums, so every block is read back instead")
    _unmount_quietly(drive)
    out = runner.run(burn.check_media_command(drive), on_line, keep_all=True)
    regions = burn.parse_check_media(out)
    if not regions:
        raise VerifyInconclusive("The disc couldn't be read back.\n" + out[-2000:])
    bad = [(lba, n, q) for lba, n, q in regions if q.startswith("-") and "slow" not in q]
    slow = sum(n for _lba, n, q in regions if "slow" in q)
    if bad:
        blocks = sum(n for _lba, n, _q in bad)
        raise VerifyFailed(f"{blocks * media.SECTOR / 2**20:.1f} MiB of the disc can't be "
                           f"read, starting at block {bad[0][0]:,}. Files stored there are "
                           "damaged; copy off what still reads.")
    good = sum(n for _lba, n, q in regions if q.startswith("+"))
    note = (f" {slow * media.SECTOR / 2**20:.0f} MiB read only slowly, an early sign "
            "of wear." if slow else "")
    return (f"All {good * media.SECTOR / 2**20:.0f} MiB of data read back without errors. "
            "The disc has no checksums, so this shows it reads, not that it holds the "
            f"right files.{note}")


# ---------------------------------------------------------------- disc to image


def iso_size_from_pvd(sector16):
    """Volume size in bytes from an ISO 9660 primary volume descriptor."""
    if len(sector16) < 88 or sector16[1:6] != b"CD001" or sector16[0] != 1:
        return 0
    blocks = struct.unpack_from("<I", sector16, 80)[0]
    block_size = struct.unpack_from("<H", sector16, 128)[0] or media.SECTOR
    return blocks * block_size


def save_disc_image(drive, dest, runner, report):
    """Copy a data disc's first session into an ISO file.

    Returns (message, size in bytes, sessions on the disc).
    """
    release_drive(drive)
    m = media.probe(drive)
    if not m.present or m.blank:
        raise PreflightError("Insert a disc with data on it first.")

    report("Reading", None, "Looking for a file system")
    fd, direct = _open_direct(drive)
    buf = mmap.mmap(-1, READ_CHUNK)
    tmp = dest + ".part"
    try:
        head = _read_at(fd, buf, 0, direct, limit=32 * media.SECTOR)
        size = iso_size_from_pvd(head[16 * media.SECTOR:17 * media.SECTOR])
        if not size:
            raise NoFileSystem("This disc has no ISO 9660 file system. Audio CDs "
                               "can't be saved as an image; use Copy Disc or a CD ripper.")
        check_space(os.path.dirname(os.path.abspath(dest)), size + 16 * 2**20,
                    "for the disc image")
        if m.sessions > 1:
            log(f"saving first session only of a {m.sessions} session disc")
        with open(tmp, "wb") as out:
            offset = 0
            while offset < size:
                if runner.cancelled:
                    raise Cancelled()
                chunk = _read_at(fd, buf, offset, direct, limit=size)[:size - offset]
                if not chunk:
                    raise VerifyFailed(f"The disc ended early at {offset / 2**20:.0f} MiB.")
                out.write(chunk)
                offset += len(chunk)
                report("Reading", offset / size,
                       f"{offset / 2**20:.0f} of {size / 2**20:.0f} MiB")
        os.replace(tmp, dest)
    finally:
        buf.close()
        os.close(fd)
        if os.path.exists(tmp):
            os.unlink(tmp)
    note = f" Only the first of its {m.sessions} sessions was saved." if m.sessions > 1 else ""
    return f"Saved {os.path.basename(dest)} ({size / 2**20:.0f} MiB).{note}", size, m.sessions


# ---------------------------------------------------------------- copying discs


def same_disc(a, b):
    """True if two probes look like the same written disc."""
    return (a.present and b.present and not a.blank and a.kind == b.kind
            and a.sessions == b.sessions and a.tracks == b.tracks
            and a.data_blocks == b.data_blocks
            and a.readable_sectors == b.readable_sectors)


def wait_for_copy_target(drive, runner, report, source, suits):
    """After ejecting the original: wait for a disc to copy onto.

    suits(m) returns None when the disc can take the copy, or why not. A
    rewritable disc that looks like the original is refused, so the original
    isn't erased by mistake.
    """
    report("Insert a disc", None, "Take out the original and insert a blank or "
           "rewritable disc for the copy")
    while True:
        if media.tray_status(drive) in (None, "disc"):
            m = media.probe(drive)
            if m.present:
                if same_disc(m, source):
                    why = "This is the disc being copied. Insert a blank or rewritable disc"
                elif not (m.blank or m.rewritable):
                    why = (f"This {m.kind} already has data on it; insert a blank or "
                           "rewritable disc")
                else:
                    why = suits(m)
                    if why is None:
                        return m
                report("Insert a disc", None, why)
        _sleep(SETTLE_INTERVAL, runner)


class CopyJob(Job):
    """Copy the disc in the drive with one drive: read it into the cache,
    eject it, burn the copy onto a blank disc and verify it.

    Data discs are copied as an image of their first session and verified
    byte for byte; audio CDs are read track by track with cdparanoia, keep
    their CD-TEXT and are verified per track. Call cleanup() once no more
    copies are wanted.
    """

    def __init__(self):
        super().__init__()
        self.workdir = None
        self.inner = None       # the ImageJob or AudioJob that burns the copy
        self.source = None      # probe of the original
        self.target = None      # probe of the disc being written
        self.size = 0           # bytes (data) or sectors (audio) to burn
        self.notes = []

    @property
    def ruins(self):
        """The write-once disc being written, for the cancel warning."""
        t = self.target
        return t.kind if t is not None and t.write_once else None

    def cleanup(self):
        if self.inner is not None and hasattr(self.inner, "wavs"):
            self.inner.workdir = None
            self.inner.wavs = []
        if self.workdir:
            shutil.rmtree(self.workdir, ignore_errors=True)
        self.workdir = None
        self.inner = None

    def before_retry(self, drive, runner, report):
        if self.inner is None:
            return media.probe(drive)       # reading the original failed: read it again
        return super().before_retry(drive, runner, report)

    def before_copy(self, drive, runner, report):
        eject(drive)
        return wait_for_copy_target(drive, runner, report, self.source, self.suits)

    def burn(self, drive, opts, runner, report):
        if self.inner is None:
            self.read(drive, runner, report)
            eject(drive)
            self.target = wait_for_copy_target(drive, runner, report, self.source,
                                               self.suits)
        else:
            self.target = media.probe(drive)
        return self.inner.burn(drive, opts, runner, report)

    def suits(self, m):
        if isinstance(self.inner, AudioJob):
            if not m.is_cd:
                return f"An audio CD needs a CD; this is a {m.kind}. Insert a blank CD"
            if m.blank and m.free_sectors and self.size > m.free_sectors:
                return "The music doesn't fit on this CD. Insert a longer one"
            return None
        if m.blank and m.free_bytes and self.size > m.free_bytes:
            return (f"The copy needs {self.size / 2**20:.0f} MiB and this {m.kind} holds "
                    f"{m.free_bytes / 2**20:.0f} MiB. Insert a bigger disc")
        return None

    def verify(self, drive, runner, report):
        self.inner.verify(drive, runner, report)

    def read(self, drive, runner, report):
        release_drive(drive)
        m = media.probe(drive)
        if not m.present or m.blank:
            raise PreflightError("Insert the disc you want to copy first.")
        self.cleanup()
        self.source = m
        self.notes = []
        self.workdir = make_workdir("copy-")
        try:
            if m.data_blocks:
                try:
                    self._read_data(drive, runner, report)
                    return
                except NoFileSystem:
                    if not m.is_cd:
                        raise
                    # an Enhanced CD: music first, data in a later session
            self._read_audio(drive, runner, report, m)
        except BaseException:
            self.cleanup()
            raise

    def _read_data(self, drive, runner, report):
        image = os.path.join(self.workdir, "disc.iso")
        _message, self.size, sessions = save_disc_image(drive, image, runner, report)
        if sessions > 1:
            self.notes.append(f"The original has {sessions} sessions; the copy holds the "
                              "first one.")
        self.inner = ImageJob(image)

    def _read_audio(self, drive, runner, report, m):
        from .audio import Track, make_v07t_sheet
        report("Reading", None, "Reading the track list")
        try:
            out = runner.run(burn.paranoia_query_command(drive), keep_all=True)
        except CommandFailed as e:
            out = e.tail
        toc = burn.parse_paranoia_toc(out)
        if not toc:
            raise PreflightError("This disc has neither an ISO 9660 file system nor audio "
                                 "tracks Kiln can read, so it can't be copied.")
        self.size = sum(length for _n, _start, length in toc)
        check_space(self.workdir, self.size * media.CD_AUDIO_SECTOR + 50 * 2**20,
                    "to read the CD")
        album, artist, names = self._read_cdtext(drive, runner)
        if m.data_blocks:
            self.notes.append("The original also has a data session; the copy holds its "
                              "music only.")

        tracks, done = [], 0
        for i, (number, start, length) in enumerate(toc, 1):
            dest = os.path.join(self.workdir, f"track{i:02d}.wav")

            def on_line(line, i=i, start=start, length=length, done=done):
                sector = burn.paranoia_position(line)
                if sector is not None:
                    within = min(max(sector - start, 0), length)
                    report("Reading", (done + within) / self.size,
                           f"Track {i} of {len(toc)}")

            report("Reading", done / self.size, f"Track {i} of {len(toc)}")
            runner.run(burn.rip_command(drive, number, dest), on_line)
            if not os.path.exists(dest):
                raise VerifyFailed(f"cdparanoia didn't save track {number}.")
            done += length
            title, who = names.get(number, ("", ""))
            tracks.append(Track(path=dest, title=title, artist=who,
                                duration=length / media.CD_SECTORS_PER_SECOND))

        job = AudioJob(tracks, album, artist)
        job.workdir = self.workdir
        job.wavs = [t.path for t in tracks]
        job.cdtext = bool(album or artist or names)
        if job.cdtext:
            with open(os.path.join(self.workdir, "cdtext.v07t"), "wb") as f:
                f.write(make_v07t_sheet(album, artist, tracks))
        self.inner = job

    def _read_cdtext(self, drive, runner):
        sheet = os.path.join(self.workdir, "original.v07t")
        try:
            runner.run(burn.cdtext_read_command(drive, sheet))
            with open(sheet, encoding="latin-1") as f:
                return burn.parse_v07t(f.read())
        except (CommandFailed, OSError):
            return "", "", {}      # most CDs have no CD-TEXT
        finally:
            if os.path.exists(sheet):
                os.unlink(sheet)

    def done_message(self):
        if isinstance(self.inner, AudioJob):
            n = len(self.inner.tracks)
            text = f"Audio CD copied and verified: {n} track{'s' if n != 1 else ''}"
            if self.inner.cdtext:
                text += " with CD-TEXT"
            text += "."
        else:
            text = f"Disc copied and verified ({self.size / 2**20:.0f} MiB)."
        return " ".join([text] + self.notes)
