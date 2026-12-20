"""Run burn tools and stream their output.

cdrskin and xorriso redraw progress with carriage returns, so output is split
on both \\r and \\n before it reaches the line callback.
"""

import os
import shlex
import signal
import subprocess
import threading
import time

_log_lock = threading.Lock()
_last_logged = {}

LOG_MAX_BYTES = 1 << 20


def log_path():
    base = os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
    os.makedirs(os.path.join(base, "kiln"), exist_ok=True)
    return os.path.join(base, "kiln", "kiln.log")


def _rotate(path):
    try:
        if os.path.getsize(path) >= LOG_MAX_BYTES:
            os.replace(path, path + ".1")
    except OSError:
        pass


def log(text):
    """Append to ~/.cache/kiln/kiln.log so failures can be diagnosed later.

    The log is rotated to kiln.log.1 once it reaches LOG_MAX_BYTES.
    """
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    path = log_path()
    with _log_lock:
        _rotate(path)
        with open(path, "a", encoding="utf-8") as f:
            for line in text.splitlines() or [""]:
                f.write(f"{stamp} {line}\n")


def log_once(key, text):
    """Log text unless it is the same as the last text logged for key.

    Used for the idle drive polling, which would otherwise write the same
    "no disc" probe every few seconds.
    """
    with _log_lock:
        if _last_logged.get(key) == text:
            return
        _last_logged[key] = text
    log(text)


# Known libburn / xorriso / cdrskin messages and what they mean for the user.
_EXPLANATIONS = [
    (("Device or resource busy", "is mounted", "Cannot open busy device"),
     "The drive is busy. Another program may have the disc open or mounted."),
    (("Permission denied", "Operation not permitted", "no permission"),
     "No permission to use the drive. Your user usually needs to be in the "
     "\u201ccdrom\u201d group (log out and back in after adding it)."),
    (("No media", "is not present", "no disc", "Drive is not ready"),
     "The drive reports no disc. Check that a disc is inserted and try again."),
    (("is closed", "not appendable", "Media is not writeable"),
     "The disc is closed and can't be written. Use a blank or rewritable disc."),
    (("underrun", "Buffer underrun"),
     "The drive ran out of data while writing. Try again at a lower speed."),
    (("Not enough space", "exceeds", "Too much data", "larger than"),
     "The data doesn't fit on this disc."),
    (("SCSI error", "Write error", "write error", "MEDIUM ERROR", "Medium error"),
     "The drive reported a write error. The disc may be faulty; try another "
     "disc or a lower speed."),
    (("Access to file is not allowed", "Cannot open file", "Failed to open"),
     "One of the files couldn't be read. Check that you can open it, then try again."),
    (("SG_ERR_DID_BAD_TARGET", "device not responding", "No drives found"),
     "The burner stopped responding, as if it was unplugged. Check its cable; "
     "on desktop PCs try another SATA cable or port."),
]


def explain(tail):
    """A plain sentence for a known failure in tool output, or ""."""
    for needles, sentence in _EXPLANATIONS:
        if any(n in tail for n in needles):
            return sentence
    return ""


class Cancelled(Exception):
    pass


class CommandFailed(Exception):
    def __init__(self, argv, returncode, tail):
        self.argv = argv
        self.returncode = returncode
        self.tail = tail
        self.explanation = explain(tail)
        super().__init__(f"{os.path.basename(argv[0])} exited with status {returncode}")


class Runner:
    """Runs one command at a time; cancel() may be called from another thread."""

    def __init__(self):
        self._proc = None
        self.cancelled = False
        self._abort = None

    def cancel(self):
        self.cancelled = True
        self._interrupt()

    def abort(self, error):
        """Stop the running command and raise error from run() instead of
        its result. Used when the output shows the burn can't be trusted."""
        self._abort = error
        self._interrupt()

    def _interrupt(self):
        proc = self._proc
        if proc and proc.poll() is None:
            # SIGINT lets cdrskin/xorriso release the drive cleanly
            proc.send_signal(signal.SIGINT)

    def run(self, argv, on_line=None, tail_lines=40, keep_all=False, cwd=None):
        """Run argv and return its output.

        Only the last tail_lines lines are kept unless keep_all is set, which
        is needed when the whole output is parsed (a 99 track TOC).
        """
        if self.cancelled:
            raise Cancelled()

        tail = []
        everything = []
        log(f"$ {shlex.join(argv)}" + (f"  (in {cwd})" if cwd else ""))
        self._proc = subprocess.Popen(argv, stdout=subprocess.PIPE,
                                      stderr=subprocess.STDOUT, bufsize=0, cwd=cwd)
        buf = b""
        try:
            while True:
                chunk = self._proc.stdout.read(4096)
                if not chunk:
                    break
                buf += chunk
                *lines, buf = buf.replace(b"\r", b"\n").split(b"\n")
                for raw in lines:
                    line = raw.decode("utf-8", "replace").rstrip()
                    if not line:
                        continue
                    tail = (tail + [line])[-tail_lines:]
                    if keep_all:
                        everything.append(line)
                    if not line.startswith("Track ") or " of " not in line:
                        log("  " + line)    # skip the per-MB progress redraws
                    if on_line:
                        on_line(line)
            if buf.strip():
                line = buf.decode("utf-8", "replace").rstrip()
                tail = (tail + [line])[-tail_lines:]
                if keep_all:
                    everything.append(line)
                if on_line:
                    on_line(line)
            returncode = self._proc.wait()
            log(f"  -> exit {returncode}" + (" (cancelled)" if self.cancelled else ""))
        finally:
            if self._proc.poll() is None:
                self._proc.kill()
                self._proc.wait()
            self._proc.stdout.close()
            self._proc = None

        if self.cancelled:
            raise Cancelled()
        if self._abort is not None:
            error, self._abort = self._abort, None
            raise error
        if returncode != 0:
            raise CommandFailed(argv, returncode, "\n".join(tail))
        return "\n".join(everything if keep_all else tail)
