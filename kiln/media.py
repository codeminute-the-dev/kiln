"""Drive and disc inspection.

Everything here asks libburn (through xorriso) for the current state of the
drive. Nothing is cached: Brasero's habit of trusting a stale probe is what
made it treat a closed disc as blank.
"""

import os
import re
import subprocess
from dataclasses import dataclass, field

SECTOR = 2048
CD_AUDIO_SECTOR = 2352
CD_SECTORS_PER_SECOND = 75


@dataclass
class Drive:
    path: str
    vendor: str
    model: str

    @property
    def name(self):
        return f"{self.vendor} {self.model}".strip()


@dataclass
class Media:
    present: bool = False
    kind: str = ""              # "CD-RW", "DVD+R", ...
    product: str = ""
    blank: bool = False
    appendable: bool = False
    closed: bool = False
    sessions: int = 0
    tracks: int = 0
    free_sectors: int = 0
    readable_sectors: int = 0
    busy: bool = False          # another program holds the drive
    write_speeds: list = field(default_factory=list)   # e.g. [10.0, 4.0], fastest first
    raw: str = ""

    @property
    def rewritable(self):
        return self.kind.endswith("RW") or self.kind in ("BD-RE", "DVD-RAM")

    @property
    def is_cd(self):
        return self.kind.startswith("CD")

    @property
    def free_bytes(self):
        return self.free_sectors * SECTOR

    @property
    def writable(self):
        return self.present and (self.blank or self.appendable)

    def describe(self):
        if self.busy and not self.present:
            return "Drive is busy (another program is using it)"
        if not self.present:
            return "No disc"
        if self.blank:
            state = "blank"
        elif self.appendable:
            state = "appendable"
        elif self.closed:
            state = "closed"
        else:
            state = "written"
        free = f", {self.free_bytes / 2**20:.0f} MiB free" if self.free_sectors else ""
        return f"{self.kind}, {state}{free}"


_DEV_RE = re.compile(r"^\s*\d+\s+-dev\s+'([^']+)'\s+\S+\s+:\s+'([^']*)'\s+'([^']*)'")


def parse_devices(text):
    drives = []
    for line in text.splitlines():
        m = _DEV_RE.match(line)
        if m:
            drives.append(Drive(m.group(1), m.group(2).strip(), m.group(3).strip()))
    return drives


def parse_media(text):
    media = Media(raw=text)
    media.busy = "busy device" in text or "Device or resource busy" in text
    speeds = []
    for line in text.splitlines():
        key, sep, value = line.partition(":")
        if not sep:
            continue
        key = key.strip()
        value = value.strip()

        if key == "Media current":
            if value and "not recognizable" not in value and "is not present" not in value:
                media.present = True
                media.kind = value.split()[0]
        elif key == "Media product":
            media.product = value
        elif key == "Media status":
            media.blank = "is blank" in value
            media.appendable = "is appendable" in value
            media.closed = "is closed" in value
        elif key == "Media summary":
            m = re.match(r"(\d+)\s+session", value)
            if m:
                media.sessions = int(m.group(1))
            m = re.search(r"(\d+)\s+tracks?\b", value)
            if m:
                media.tracks = int(m.group(1))
        elif key == "Media space":
            m = re.match(r"(\d+)s", value)
            if m:
                media.free_sectors = int(m.group(1))
        elif key == "Media blocks":
            m = re.search(r"(\d+)\s+readable", value)
            if m:
                media.readable_sectors = int(m.group(1))
            m = re.search(r"(\d+)\s+writable", value)
            if m and not media.free_sectors:
                media.free_sectors = int(m.group(1))
        elif key.startswith("Write speed"):
            m = re.search(r"([\d.]+)x", value)
            if m:
                speeds.append(float(m.group(1)))

    if not media.present:
        media.blank = media.appendable = media.closed = False
        media.free_sectors = media.readable_sectors = media.tracks = 0
    media.write_speeds = sorted(set(speeds), reverse=True)
    return media


def _xorriso(*args, timeout=60):
    result = subprocess.run(["xorriso", *args], capture_output=True, text=True,
                            errors="replace", timeout=timeout)
    out = result.stdout + result.stderr
    from .process import log_once
    status = []
    for line in out.splitlines():
        if (line.startswith(("Media current", "Media status", "Media summary"))
                or "FAILURE" in line or "SORRY" in line) and line not in status:
            status.append(line)
    # Idle polling repeats the same probe every few seconds; only log changes
    log_once(("probe",) + args,
             f"probe xorriso {' '.join(args)} -> exit {result.returncode}\n  " + "\n  ".join(status))
    return out


# CDROM_DRIVE_STATUS from <linux/cdrom.h> and its answers
_CDROM_DRIVE_STATUS = 0x5326
_CDSL_CURRENT = 0x7fffffff
TRAY_STATES = {1: "empty", 2: "open", 3: "not ready", 4: "disc"}


def tray_status(drive_path):
    """"open", "empty", "not ready" or "disc", or None if unknown.

    Asks the kernel instead of libburn: grabbing the drive with xorriso
    closes an open tray, which made idle polling pull the tray shut while
    someone was trying to change the disc. O_NONBLOCK keeps the open itself
    from closing it too.
    """
    import fcntl
    try:
        fd = os.open(drive_path, os.O_RDONLY | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        return TRAY_STATES.get(fcntl.ioctl(fd, _CDROM_DRIVE_STATUS, _CDSL_CURRENT))
    except OSError:
        return None
    finally:
        os.close(fd)


def sysfs_drives(root="/sys/block"):
    """Optical drives known to the kernel, whether or not libburn can open
    them. xorriso -devices skips a drive whose disc is mounted."""
    drives = []
    try:
        names = sorted(n for n in os.listdir(root) if n.startswith("sr"))
    except OSError:
        return drives
    for name in names:
        def attr(a):
            try:
                with open(os.path.join(root, name, "device", a), encoding="utf-8") as f:
                    return f.read().strip()
            except OSError:
                return ""
        drives.append(Drive(f"/dev/{name}", attr("vendor"), attr("model")))
    return drives


def list_drives():
    drives = parse_devices(_xorriso("-devices"))
    seen = {os.path.realpath(d.path) for d in drives}
    drives += [d for d in sysfs_drives() if os.path.realpath(d.path) not in seen]
    return drives


def probe(drive_path):
    return parse_media(_xorriso("-outdev", drive_path, "-toc",
                                "-list_speeds", "-tell_media_space"))


def mounts_of(drive_path, mounts_text=None):
    """Mount points of the drive's device node, from /proc/mounts."""
    if mounts_text is None:
        try:
            with open("/proc/mounts", encoding="utf-8") as f:
                mounts_text = f.read()
        except OSError:
            return []
    try:
        real = os.path.realpath(drive_path)
    except OSError:
        real = drive_path
    points = []
    for line in mounts_text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] in (drive_path, real):
            # /proc/mounts escapes spaces as \040
            points.append(parts[1].replace("\\040", " "))
    return points
