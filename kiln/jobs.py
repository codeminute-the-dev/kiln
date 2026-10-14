"""Burn jobs: prepare, write, then read the disc back to prove it worked.

Every job runs in a worker thread and reports through
report(phase, fraction, detail). Nothing is ejected until verification has
read the disc, so a tool that claims success without writing (wodim on some
drives) cannot slip through.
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

# Audio track lengths on the disc may differ from the source by the pre-gap
# of the next track and libburn's rounding to whole sectors.
AUDIO_LENGTH_TOLERANCE = 2 * media.CD_SECTORS_PER_SECOND

READ_CHUNK = 1 << 20
STALE_WORKDIR_AGE = 3600


class VerifyFailed(Exception):
    pass


class PreflightError(Exception):
    pass


@dataclasses.dataclass
class Options:
    """Per-burn settings taken from the drive bar and preferences."""
    speed: float = None         # None: drive maximum
    eject: bool = True
    verify: bool = True
    dummy: bool = False         # simulate: laser off, nothing is written
    gap_seconds: float = 2.0    # audio only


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


def make_workdir():
    """A temporary folder for converted audio, tagged with our pid."""
    path = tempfile.mkdtemp(prefix="audio-", dir=_cache_dir())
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
        if not name.startswith("audio-") or not os.path.isdir(path):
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


def wait_for_written_disc(drive, runner, timeout=SETTLE_TIMEOUT, min_sessions=1):
    """Probe until the drive reports a disc with data, or give up."""
    deadline = time.monotonic() + timeout
    while True:
        m = media.probe(drive)
        if m.present and not m.blank and m.sessions >= min_sessions:
            return m
        if time.monotonic() >= deadline:
            return m
        _sleep(SETTLE_INTERVAL, runner)


def wait_for_blank_disc(drive, runner, timeout=SETTLE_TIMEOUT):
    """After erasing, drives keep reporting the old "closed" status for a
    while (about 25 s on the Optiarc AD-5240S) before they show blank."""
    deadline = time.monotonic() + timeout
    while True:
        m = media.probe(drive)
        if (m.present and m.blank) or time.monotonic() >= deadline:
            return m
        _sleep(SETTLE_INTERVAL, runner)


def wait_for_writable_disc(drive, runner, report):
    """After ejecting for another copy: wait until a writable disc is in."""
    report("Insert a disc", None, "Insert a blank or rewritable disc for the next copy")
    while True:
        # probing with xorriso would close the tray while the disc is swapped
        if media.tray_status(drive) in (None, "disc"):
            m = media.probe(drive)
            if m.present and (m.writable or m.rewritable):
                return m
            if m.present:
                report("Insert a disc", None, f"This {m.kind} can't be written; "
                       "insert a blank or rewritable disc")
        _sleep(SETTLE_INTERVAL, runner)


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

    The burn tools can erase as part of the burn (blank=as_needed), but
    straight after erasing some drives (the Optiarc AD-5240S) keep reporting
    the disc as closed for about 25 s, so xorriso and cdrskin then refuse to
    write to it and exit with an error. Erasing first and waiting avoids that.
    """
    m = media.probe(drive)
    if not (m.present and m.rewritable and not m.blank):
        return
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
    if not wait_for_blank_disc(drive, runner).blank:
        raise VerifyFailed("Erasing the disc before burning didn't leave it blank.")


def tree_size(path):
    if os.path.isfile(path):
        return os.path.getsize(path)
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                pass
    return total


# ---------------------------------------------------------------- preflight


def check_writable(m, needed_bytes, need_cd=False, append=False):
    if not m or not m.present:
        raise PreflightError("Insert a disc first.")
    if need_cd and not m.is_cd:
        raise PreflightError(f"Audio needs a CD; this is a {m.kind}.")
    if append:
        if not m.appendable:
            raise PreflightError("This disc can't take another session. "
                                 "Turn off “Add to existing disc” to start over.")
    elif not m.writable and not m.rewritable:
        raise PreflightError("This disc is closed and can't be written. Insert a blank disc.")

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


def check_space(path, needed_bytes):
    """Converted audio is about 10 MiB a minute; make sure it fits first."""
    free = shutil.disk_usage(path).free
    if needed_bytes > free:
        raise PreflightError(
            f"Not enough free space in {path} to prepare the tracks: "
            f"{needed_bytes / 2**20:.0f} MiB needed, {free / 2**20:.0f} MiB free.")


# ---------------------------------------------------------------- jobs


def _finish(drive, opts, message):
    if opts.eject:
        eject(drive)
    if opts.dummy:
        return "Simulation finished. Nothing was written to the disc."
    if not opts.verify:
        return message.replace(" and verified", "") + " (not verified)"
    return message


class AudioJob:
    """Audio CD burn. Converted tracks are kept so further copies skip it.

    Call cleanup() once no more copies are wanted.
    """

    def __init__(self, tracks, album_title, album_artist):
        # snapshot, so edits made while the dialog is open don't leak in
        self.tracks = [dataclasses.replace(t) for t in tracks]
        self.album_title = album_title
        self.album_artist = album_artist
        self.workdir = None
        self.wavs = []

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
        wavs = []
        for i, track in enumerate(tracks, 1):
            dest = os.path.join(self.workdir, f"track{i:02d}.wav")

            def progress(f, i=i, track=track):
                report("Preparing tracks", ((i - 1) + f) / len(tracks),
                       f"Converting track {i} of {len(tracks)}: {track.title}")

            audio.convert_to_cd_wav(track.path, dest, progress,
                                    is_cancelled=lambda: runner.cancelled)
            wavs.append(dest)

        with open(os.path.join(self.workdir, "cdtext.v07t"), "wb") as f:
            f.write(audio.make_v07t_sheet(self.album_title, self.album_artist, tracks))
        self.wavs = wavs

    def __call__(self, drive, opts, runner, report):
        release_drive(drive)
        self.prepare(runner, report)
        erase_if_needed(drive, opts, runner, report)
        tracks, wavs = self.tracks, self.wavs
        sheet = os.path.join(self.workdir, "cdtext.v07t")

        progress = burn.CdrskinProgress([os.path.getsize(w) for w in wavs])

        def on_line(line):
            if progress.feed(line):
                detail = f"Track {progress.track} of {len(tracks)}" if progress.track else ""
                if progress.speed:
                    detail += f" at {progress.speed:g}x"
                report(progress.phase, progress.fraction, detail)

        report("Starting", 0.0, "Waiting for the drive")
        runner.run(burn.audio_command(drive, wavs, sheet, opts.speed, eject=False,
                                      gap_seconds=opts.gap_seconds, dummy=opts.dummy),
                   on_line)

        if opts.verify and not opts.dummy:
            report("Verifying", None, "Reading the disc back")
            verify_audio(drive, tracks, runner, opts.gap_seconds)
        return _finish(drive, opts, f"Audio CD written and verified: {len(tracks)} tracks.")


def run_data(drive, items, label, opts, runner: Runner, report, append=False,
             leave_open=False):
    release_drive(drive)
    if not append:
        erase_if_needed(drive, opts, runner, report)
    before = media.probe(drive)
    sessions_before = before.sessions if append else 0

    progress = burn.XorrisoProgress()

    def on_line(line):
        if progress.feed(line):
            detail = f"{progress.speed:g}x" if progress.speed else ""
            report(progress.phase, progress.fraction, detail)

    report("Starting", 0.0, "Waiting for the drive")
    runner.run(burn.data_command(drive, items, label, opts.speed, eject=False,
                                 append=append, dummy=opts.dummy, leave_open=leave_open),
               on_line)

    if opts.verify and not opts.dummy:
        report("Verifying", None, "Reading the disc back")
        m = wait_for_written_disc(drive, runner, min_sessions=sessions_before + 1)
        if not m.present or m.blank or m.sessions < 1:
            raise VerifyFailed("The burner reported success, but the disc still looks empty.")
        if m.sessions <= sessions_before:
            raise VerifyFailed(f"The drive took the data but the disc still lists "
                               f"{m.sessions} session(s), so the new files can't be read. "
                               "Some drives and discs don't support adding sessions; "
                               "burn all the files to a fresh disc instead.")
        report("Verifying", None, "Comparing every file with its checksum")
        verify_md5(drive, runner, report)

    what = "Session added to" if append else "Data disc"
    return _finish(drive, opts, f"{what} “{burn.volume_label(label)}” written and verified.")


def run_image(drive, image, opts, runner: Runner, report):
    release_drive(drive)
    erase_if_needed(drive, opts, runner, report)
    cue = burn.cue_for(image)
    if cue:
        return _run_cue(drive, cue, opts, runner, report)

    size = os.path.getsize(image)
    progress = burn.CdrskinProgress([size])

    def on_line(line):
        if progress.feed(line):
            detail = f"{progress.speed:g}x" if progress.speed else ""
            report(progress.phase, progress.fraction, detail)

    report("Starting", 0.0, "Waiting for the drive")
    runner.run(burn.image_command(drive, image, opts.speed, eject=False, dummy=opts.dummy),
               on_line)

    if opts.verify and not opts.dummy:
        report("Verifying", None, "Reading the disc back")
        m = wait_for_written_disc(drive, runner)
        if not m.present or m.blank or m.sessions < 1:
            raise VerifyFailed("The burner reported success, but the disc still looks empty.")
        compare_with_disc(drive, image, size, runner, report)
    return _finish(drive, opts, f"{os.path.basename(image)} written and verified.")


def _run_cue(drive, cue, opts, runner, report):
    files, tracks = burn.parse_cue(cue)
    progress = burn.CdrskinProgress([os.path.getsize(f) for f in files]
                                    if len(files) == len(tracks) else
                                    [sum(os.path.getsize(f) for f in files)])

    def on_line(line):
        if progress.feed(line):
            detail = f"Track {progress.track} of {len(tracks)}" if progress.track else ""
            if progress.speed:
                detail += f" at {progress.speed:g}x"
            report(progress.phase, progress.fraction, detail)

    report("Starting", 0.0, "Waiting for the drive")
    runner.run(burn.cue_command(drive, os.path.basename(cue), opts.speed, eject=False,
                                dummy=opts.dummy),
               on_line, cwd=os.path.dirname(os.path.abspath(cue)))

    if opts.verify and not opts.dummy:
        report("Verifying", None, "Reading the disc back")
        m = wait_for_written_disc(drive, runner)
        if not m.present or m.blank:
            raise VerifyFailed("The burner reported success, but the disc is still blank.")
        found = _read_toc_until(drive, runner, lambda lengths: len(lengths) == len(tracks))
        if len(found) != len(tracks):
            raise VerifyFailed(f"Expected {len(tracks)} tracks on the disc, found {len(found)}.")
    return _finish(drive, opts, f"{os.path.basename(cue)} written and verified: "
                                f"{len(tracks)} tracks.")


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
    runner.run(burn.blank_command(drive, full), on_line)

    report("Verifying", None, "Waiting for the drive to report a blank disc")
    m = wait_for_blank_disc(drive, runner)
    if not m.blank:
        raise VerifyFailed("Erase finished, but the disc doesn't read as blank.")
    return "Disc erased."


# ---------------------------------------------------------------- verification


def _read_toc_until(drive, runner, good):
    """Track lengths from the TOC, retried until good(lengths) or timeout."""
    lengths, deadline = [], time.monotonic() + SETTLE_TIMEOUT
    while True:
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


def verify_audio(drive, tracks, runner, gap_seconds=0):
    m = wait_for_written_disc(drive, runner)
    if not m.present or m.blank:
        raise VerifyFailed("The burner reported success, but the disc is still blank.")
    expected = [t.sectors for t in tracks]
    found = _read_toc_until(drive, runner, lambda lengths: len(lengths) == len(expected))
    check_audio_lengths(expected, found,
                        gap_sectors=int(round(gap_seconds * media.CD_SECTORS_PER_SECOND)))


def verify_md5(drive, runner, report=None):
    def on_line(line):
        if report and "content bytes read" in line:
            report("Verifying", None, "Read back " + line.split(":", 2)[-1].strip())

    try:
        out = runner.run(burn.check_md5_command(drive), on_line, tail_lines=20)
    except CommandFailed as e:
        bad = [line for line in e.tail.splitlines() if "MISMATCH" in line.upper()]
        if bad:
            raise VerifyFailed(f"{len(bad)} file(s) on the disc don't match what was "
                               f"burned:\n" + "\n".join(bad[:5])) from None
        raise VerifyFailed(f"The disc couldn't be read back ({e}).\n{e.tail}") from None
    check_md5_result(out)
    return out


def check_md5_result(out):
    """Only an explicit match counts; "no checksums found" is a failure."""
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
            raise VerifyFailed("The disc can't be opened for reading.")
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


# ---------------------------------------------------------------- disc to image


def iso_size_from_pvd(sector16):
    """Volume size in bytes from an ISO 9660 primary volume descriptor."""
    if len(sector16) < 88 or sector16[1:6] != b"CD001" or sector16[0] != 1:
        return 0
    blocks = struct.unpack_from("<I", sector16, 80)[0]
    block_size = struct.unpack_from("<H", sector16, 128)[0] or media.SECTOR
    return blocks * block_size


def save_disc_image(drive, dest, runner, report):
    """Copy a data disc's first session into an ISO file."""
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
            raise PreflightError("This disc has no ISO 9660 file system. Audio CDs "
                                 "can't be saved as an image; use a CD ripper.")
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
    return f"Saved {os.path.basename(dest)} ({size / 2**20:.0f} MiB).{note}"
