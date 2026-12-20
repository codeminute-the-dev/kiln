"""Command lines for cdrskin/xorriso and parsers for their progress output."""

import collections
import os
import re
import time

# A bigger fifo than the 4 MiB default rides out slow sources (USB disks,
# network shares) and busy moments without the drive running dry.
FIFO = "16m"

# ---------------------------------------------------------------- commands


def _speed_arg(speed):
    """speed is a CD/DVD "x" factor or None for the drive's maximum."""
    return [f"speed={speed:g}"] if speed else []


def _cdrskin_base(drive, speed, dummy):
    argv = ["cdrskin", "-v", f"dev={drive}", "gracetime=0", "blank=as_needed",
            f"fs={FIFO}", *_speed_arg(speed)]
    if dummy:
        argv.append("-dummy")
    return argv


def audio_command(drive, wavs, sheet_path, speed=None, eject=True, gap_seconds=0,
                  dummy=False):
    """gap_seconds of silence go before every track after the first.

    The first track always gets the standard 2 second pre-gap.
    """
    argv = _cdrskin_base(drive, speed, dummy) + ["-sao"]
    if sheet_path:
        argv.append(f"input_sheet_v07t={sheet_path}")
    argv.append("-audio")
    gap = int(round(gap_seconds * 75))
    for i, wav in enumerate(wavs):
        if gap and i > 0:
            # cdrskin 1.5.6 rejects "sao_pregap=off" despite its docs, and
            # track 1 always gets the standard pre-gap anyway
            argv.append(f"sao_pregap={gap}")
        argv.append(wav)
    if eject:
        argv.append("-eject")
    return argv


def image_command(drive, image, speed=None, eject=True, dummy=False):
    argv = _cdrskin_base(drive, speed, dummy) + ["-data", image]
    if eject:
        argv.append("-eject")
    return argv


def cue_command(drive, cue, speed=None, eject=True, dummy=False):
    """BIN/CUE images; run with the cue's folder as working directory."""
    argv = _cdrskin_base(drive, speed, dummy) + ["-sao", f"cuefile={cue}"]
    if eject:
        argv.append("-eject")
    return argv


def paranoia_query_command(drive):
    """cdparanoia's table of the audio tracks on a CD."""
    return ["cdparanoia", "-Q", "-d", drive]


def rip_command(drive, track, dest):
    """Read one audio track into a WAV file, with progress on stderr."""
    return ["cdparanoia", "-e", "-w", "-d", drive, str(track), dest]


def cdtext_read_command(drive, dest):
    """Write the CD-TEXT of the CD in the drive to dest as a v07t sheet."""
    return ["cdrskin", f"dev={drive}", f"cdtext_to_v07t={dest}"]


def blank_command(drive, full=False):
    return ["xorriso", "-report_about", "UPDATE", "-outdev", drive,
            "-blank", "all" if full else "fast"]


def iso_path_for(name, used):
    """Disc path for a top-level item; renames duplicates like 'a (2)'."""
    base = os.path.basename(os.path.normpath(name)) or "untitled"
    candidate, n = base, 2
    while candidate.lower() in used:
        stem, ext = os.path.splitext(base)
        candidate = f"{stem} ({n}){ext}"
        n += 1
    used.add(candidate.lower())
    return "/" + candidate


def volume_label(text):
    """ISO 9660 volume ids are at most 32 characters."""
    label = "".join(c for c in (text or "") if c.isprintable()).strip()
    return (label or "Data disc")[:32]


def data_command(drive, items, label, speed=None, eject=True, append=False, dummy=False,
                 leave_open=False):
    """ISO 9660 + Rock Ridge + Joliet with MD5 sums for every file.

    ISO level 3 lets single files be larger than 4 GiB. With append the new
    files are added as a new session and the disc is left open for more;
    leave_open does the same for a new disc.
    """
    argv = ["xorriso", "-report_about", "UPDATE", "-return_with", "FAILURE", "32"]
    if append:
        argv += ["-dev", drive]
    else:
        argv += ["-outdev", drive, "-blank", "as_needed"]
    argv += ["-volid", volume_label(label), "-joliet", "on", "-md5", "on",
             "-compliance", "iso_9660_level=3", "-fs", FIFO]
    if speed:
        argv += ["-speed", f"{speed:g}"]
    if dummy:
        argv += ["-dummy", "on"]
    used = set()
    for item in items:
        argv += ["-map", item, iso_path_for(item, used)]
    argv += ["-close", "off" if append or leave_open else "on", "-commit"]
    if eject:
        argv += ["-eject", "all"]
    return argv


def check_md5_command(drive):
    """Reads every file back and compares it with the MD5 stored at burn time."""
    # -md5 on has to come before -indev, or the checksums aren't loaded and
    # xorriso happily reports success after checking nothing
    return ["xorriso", "-abort_on", "NEVER", "-return_with", "FAILURE", "32",
            "-md5", "on", "-indev", drive, "-check_md5_r", "FAILURE", "/", "--"]


MD5_MATCH = "checksums match"
MD5_NONE = "Not a single file with MD5"
NO_ISO = "No ISO 9660 image at LBA"


def check_media_command(drive):
    """Reads every block of the disc's data and reports what couldn't be read."""
    return ["xorriso", "-abort_on", "NEVER", "-indev", drive, "-check_media", "--"]


_REGION = re.compile(r"^Media region\s*:\s*(\d+)\s*,\s*(\d+)\s*,\s*([-+0])\s*(\S+)")


def parse_check_media(text):
    """(lba, blocks, quality) for each region `xorriso -check_media` reports.

    quality is like "+ good", "0 untested" or "- unreadable"; "-" is bad.
    """
    regions = []
    for line in text.splitlines():
        m = _REGION.match(line.strip())
        if m:
            regions.append((int(m.group(1)), int(m.group(2)), f"{m.group(3)} {m.group(4)}"))
    return regions


_BLOCKS_READ = re.compile(r"UPDATE\s*:\s*(\d+)\s+blocks read")


def blocks_read(line):
    m = _BLOCKS_READ.search(line)
    return int(m.group(1)) if m else None


def toc_command(drive):
    return ["cdrskin", f"dev={drive}", "-toc"]


# ---------------------------------------------------------------- progress

_CDRSKIN_TRACK = re.compile(
    r"Track\s+(\d+):\s+(\d+)\s+of\s+(\d+)\s+MB written(?:.*?([\d.]+)x)?")
_XORRISO_PERCENT = re.compile(r"UPDATE\s*:.*?([\d.]+)%")
_XORRISO_SECTORS = re.compile(r"UPDATE\s*:\s*(?:Writing:\s*)?(\d+)s\s+[\d.]+%")
_SPEED = re.compile(r"([\d.]+)x[CDB]?\b")


class CdrskinProgress:
    """Turns per-track 'Track 03: 12 of 61 MB written' lines into 0..1 overall.

    track_sizes are the byte sizes of the tracks, so tracks of different
    lengths are weighted correctly.
    """

    def __init__(self, track_sizes):
        self.sizes = [max(int(s), 1) for s in track_sizes] or [1]
        self.total = sum(self.sizes)
        self.fraction = 0.0
        self.track = 0
        self.speed = None
        self.bytes_written = None
        self.phase = "Writing"

    def feed(self, line):
        """Returns True when the line changed the reported state."""
        m = _CDRSKIN_TRACK.search(line)
        if m:
            track, done, size = int(m.group(1)), int(m.group(2)), int(m.group(3))
            before = sum(self.sizes[:track - 1])
            current = self.sizes[track - 1] if track <= len(self.sizes) else 0
            part = done / size if size else 0
            self.fraction = min((before + current * part) / self.total, 1.0)
            self.bytes_written = before + done * 2**20
            self.track = track
            if m.group(4):
                self.speed = float(m.group(4))
            self.phase = "Writing"
            return True
        if "working pre-track" in line:
            # lead-in, which also carries the CD-TEXT
            self.phase = "Writing lead-in"
            return True
        if "thank you for being patient" in line or "Fixating" in line:
            self.phase = "Finalizing"
            self.fraction = 1.0
            return True
        if "blanking" in line.lower() and "burn_disc_blank" not in line:
            self.phase = "Erasing"
            return True
        return False


class XorrisoProgress:
    def __init__(self):
        self.fraction = 0.0
        self.speed = None
        self.bytes_written = None
        self.phase = "Writing"

    def feed(self, line):
        if "UPDATE" not in line:
            if "Writing to" in line or "Beginning to write" in line:
                self.phase = "Writing"
                return True
            return False
        lowered = line.lower()
        if "blank" in lowered:
            self.phase = "Erasing"
        elif "format" in lowered:
            self.phase = "Formatting"
        elif "closing" in lowered or "fixat" in lowered:
            self.phase = "Finalizing"
        else:
            self.phase = "Writing"
        m = _XORRISO_PERCENT.search(line)
        if m:
            self.fraction = min(float(m.group(1)) / 100.0, 1.0)
        m = _XORRISO_SECTORS.search(line)
        if m and self.phase == "Writing":
            self.bytes_written = int(m.group(1)) * 2048
        s = _SPEED.search(line.split("buf", 1)[-1])
        if s:
            self.speed = float(s.group(1))
        return True


class SpeedWatch:
    """Notices a drive taking data faster than it can possibly write it.

    A failing Optiarc AD-5240S took a 4.3 GB DVD-R at 86x (its limit for
    the disc was 24x), reported success and left the disc empty. A drive's
    buffer holds a few MiB, so it can't hide a rate like that for WINDOW
    seconds: sustained, more than FACTOR times the fastest speed the drive
    offers for the disc means the data isn't going onto it.

    The rate is measured from the bytes written over time, so it doesn't
    depend on which unit a tool prints its speed in.
    """

    FACTOR = 1.5
    WINDOW = 10.0

    def __init__(self, max_speed, unit, clock=None):
        self.unit = unit
        self.max_speed = max_speed
        self.limit = max_speed * unit * self.FACTOR if max_speed else None
        self.clock = clock or time.monotonic
        self.samples = collections.deque()
        self.peak = 0.0          # fastest sustained rate seen, in x
        self.tripped = False

    def feed(self, bytes_written):
        """Record progress; True once the drive has been impossibly fast."""
        if self.limit is None or bytes_written is None:
            return self.tripped
        now = self.clock()
        self.samples.append((now, bytes_written))
        # keep the newest sample that is at least WINDOW old as the base
        while len(self.samples) > 2 and now - self.samples[1][0] >= self.WINDOW:
            self.samples.popleft()
        t0, b0 = self.samples[0]
        if now - t0 >= self.WINDOW:
            rate = (bytes_written - b0) / (now - t0)
            self.peak = max(self.peak, rate / self.unit)
            if rate > self.limit:
                self.tripped = True
        return self.tripped


_TOC_LINE = re.compile(r"\s*track:\s*(\d+|lout)\s+lba:\s*(-?\d+)")


def parse_toc(text):
    """Track start sectors and the lead-out from `cdrskin -toc`.

    Returns (starts, leadout); leadout is None if it wasn't listed.
    """
    starts, leadout = [], None
    for line in text.splitlines():
        m = _TOC_LINE.match(line)
        if not m:
            continue
        if m.group(1) == "lout":
            leadout = int(m.group(2))
        else:
            starts.append(int(m.group(2)))
    return starts, leadout


def toc_track_lengths(text):
    """Sector length of each track, including the pre-gap of the next one."""
    starts, leadout = parse_toc(text)
    if leadout is None:
        return []
    ends = starts[1:] + [leadout]
    return [end - start for start, end in zip(starts, ends)]


def parse_toc_tracks(text):
    """Count tracks in `cdrskin -toc` output (the lead-out is not numbered)."""
    return len(parse_toc(text)[0])


# ---------------------------------------------------------------- cdparanoia

#   1.    16503 [03:40.03]        0 [00:00.00]    no   no  2
_PARANOIA_TRACK = re.compile(r"^\s*(\d+)\.\s+(\d+)\s+\[[^\]]*\]\s+(\d+)\s+\[")
# -e progress: "##: -2 [wrote] @ 19403999" (16 bit words; 1176 to a sector)
_PARANOIA_PROGRESS = re.compile(r"^##:\s*(-?\d+)\s+\[([^\]]*)\]\s+@\s+(\d+)")
PARANOIA_WORDS_PER_SECTOR = 1176


def parse_paranoia_toc(text):
    """(track number, first sector, length in sectors) of every audio track
    in `cdparanoia -Q` output. Data tracks aren't listed."""
    found = []
    for line in text.splitlines():
        m = _PARANOIA_TRACK.match(line)
        if m:
            found.append((int(m.group(1)), int(m.group(3)), int(m.group(2))))
    return found


def paranoia_position(line):
    """Sector cdparanoia has written up to, from a "wrote" progress line."""
    m = _PARANOIA_PROGRESS.match(line)
    if not m or m.group(2) != "wrote":
        return None
    return (int(m.group(3)) + 1) // PARANOIA_WORDS_PER_SECTOR


def parse_v07t(text):
    """(album title, album artist, {track: (title, artist)}) from a CD-TEXT
    input sheet. Only the first block (language) is read, and only when it
    is ISO-8859-1 or ASCII text."""
    album, artist, tracks = "", "", {}
    code = "8859"
    blocks = 0
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if not sep:
            continue
        key, value = " ".join(key.split()), value.strip()
        if key == "Input Sheet Version":
            blocks += 1
            if blocks > 1:
                break
        elif key == "Text Code":
            code = value.upper()
        elif key == "Album Title":
            album = value
        elif key == "Artist Name":
            artist = value
        else:
            m = re.fullmatch(r"Track (\d+) (Title|Artist)", key)
            if m:
                title, who = tracks.get(int(m.group(1)), ("", ""))
                if m.group(2) == "Title":
                    title = value
                else:
                    who = value
                tracks[int(m.group(1))] = (title, who)
    if code not in ("8859", "ASCII"):
        return "", "", {}
    return album, artist, tracks


# ---------------------------------------------------------------- cue sheets

_CUE_FILE = re.compile(r'^\s*FILE\s+(?:"([^"]+)"|(\S+))\s+(\S+)', re.IGNORECASE)
_CUE_TRACK = re.compile(r"^\s*TRACK\s+(\d+)\s+(\S+)", re.IGNORECASE)


class CueError(ValueError):
    pass


def parse_cue(path):
    """Files and tracks of a CDRWIN cue sheet.

    Returns (files, tracks): absolute paths of the referenced files and a list
    of track modes like "AUDIO" or "MODE1/2352".
    """
    base = os.path.dirname(os.path.abspath(path))
    files, tracks = [], []
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            m = _CUE_FILE.match(line)
            if m:
                name = m.group(1) or m.group(2)
                if m.group(3).upper() not in ("BINARY", "MOTOROLA", "WAVE"):
                    raise CueError(f"Unsupported file type {m.group(3)} in the cue sheet.")
                files.append(name if os.path.isabs(name) else os.path.join(base, name))
                continue
            m = _CUE_TRACK.match(line)
            if m:
                tracks.append(m.group(2).upper())
    if not files or not tracks:
        raise CueError("The cue sheet lists no files or tracks.")
    missing = [os.path.basename(p) for p in files if not os.path.isfile(p)]
    if missing:
        raise CueError(f"Missing next to the cue sheet: {', '.join(missing)}")
    return files, tracks


def cue_for(path):
    """The cue sheet belonging to a .bin, or the path itself if it is a .cue."""
    if path.lower().endswith(".cue"):
        return path
    stem = os.path.splitext(path)[0]
    for ext in (".cue", ".CUE"):
        if os.path.isfile(stem + ext):
            return stem + ext
    return None
