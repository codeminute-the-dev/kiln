"""User preferences, stored as JSON in ~/.config/kiln/settings.json."""

import json
import os

DEFAULTS = {
    "speed": "max",         # "max", "min" or a number like 4
    "eject": True,
    "verify": True,
    "test_first": True,     # test run with the laser off before write-once burns
    "gap_seconds": 2,
    "level_volume": False,  # audio CDs: even out the loudness of the tracks
}


def path():
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, "kiln", "settings.json")


class Settings:
    def __init__(self, file=None):
        self.file = file or path()
        self.values = dict(DEFAULTS)
        try:
            with open(self.file, encoding="utf-8") as f:
                stored = json.load(f)
            if isinstance(stored, dict):
                self.values.update({k: v for k, v in stored.items() if k in DEFAULTS})
        except (OSError, ValueError):
            pass

    def __getitem__(self, key):
        return self.values[key]

    def __setitem__(self, key, value):
        self.values[key] = value
        self.save()

    def save(self):
        os.makedirs(os.path.dirname(self.file), exist_ok=True)
        tmp = self.file + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.values, f, indent=2)
        os.replace(tmp, self.file)


def pick_speed(preference, speeds):
    """Index into ["Max speed", *speeds] for a stored speed preference."""
    if not speeds or preference in (None, "max"):
        return 0
    if preference == "min":
        return len(speeds)
    try:
        wanted = float(preference)
    except (TypeError, ValueError):
        return 0
    # fastest speed that doesn't exceed the preference, else the slowest
    for i, s in enumerate(speeds, 1):
        if s <= wanted:
            return i
    return len(speeds)
