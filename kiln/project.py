"""Projects: an audio CD's track list or a data disc's contents saved in a
.kiln file (JSON), so the same disc can be burned again later.

Each file is stored with its absolute path and its path relative to the
project, so a project kept next to its music still opens after the folder
was moved or copied to another computer.
"""

import json
import os

EXTENSION = ".kiln"
FORMAT = 1
KINDS = ("audio", "data")


class ProjectError(ValueError):
    pass


def audio_project(album_title, album_artist, tracks, gap_seconds=0, level=False):
    """tracks: audio.Track objects, in burning order."""
    return {
        "kind": "audio",
        "album_title": album_title,
        "album_artist": album_artist,
        "gap_seconds": gap_seconds,
        "level_volume": bool(level),
        "tracks": [{"path": t.path, "title": t.title, "artist": t.artist} for t in tracks],
    }


def data_project(label, items, leave_open=False):
    """items: file and folder paths."""
    return {
        "kind": "data",
        "label": label,
        "leave_open": bool(leave_open),
        "items": [{"path": p} for p in items],
    }


def _entries(project):
    return project["tracks"] if project["kind"] == "audio" else project["items"]


def save(path, project):
    """Write project to path atomically, adding relative paths."""
    if not path.endswith(EXTENSION):
        path += EXTENSION
    base = os.path.dirname(os.path.abspath(path))
    data = {"kiln_project": FORMAT, **project}
    data[("tracks" if project["kind"] == "audio" else "items")] = [
        {**e, "path": os.path.abspath(e["path"]),
         "relative": os.path.relpath(os.path.abspath(e["path"]), base)}
        for e in _entries(project)]
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, path)
    return path


def _resolve(entry, base):
    """The entry's file as it is now, or None when it is gone."""
    path = entry.get("path")
    if isinstance(path, str) and os.path.exists(path):
        return path
    rel = entry.get("relative")
    if isinstance(rel, str):
        candidate = os.path.normpath(os.path.join(base, rel))
        if os.path.exists(candidate):
            return candidate
    return None


def load(path):
    """Read a project. Returns (project, missing): entries whose file was
    found have their "path" pointing at it now; missing lists the paths of
    the others, which are left out."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except OSError as e:
        raise ProjectError(f"Can't open {os.path.basename(path)}: {e.strerror}.") from None
    except ValueError:
        raise ProjectError(f"{os.path.basename(path)} isn't a Kiln project.") from None
    if not isinstance(data, dict) or "kiln_project" not in data:
        raise ProjectError(f"{os.path.basename(path)} isn't a Kiln project.")
    if not isinstance(data["kiln_project"], int) or data["kiln_project"] > FORMAT:
        raise ProjectError(f"{os.path.basename(path)} was saved by a newer Kiln.")
    kind = data.get("kind")
    if kind not in KINDS:
        raise ProjectError(f"{os.path.basename(path)} holds an unknown kind of disc.")

    key = "tracks" if kind == "audio" else "items"
    entries = data.get(key)
    if not isinstance(entries, list):
        raise ProjectError(f"{os.path.basename(path)} is damaged.")
    base = os.path.dirname(os.path.abspath(path))
    found, missing = [], []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        where = _resolve(entry, base)
        if where is None:
            missing.append(str(entry.get("path", "?")))
            continue
        clean = {"path": where}
        if kind == "audio":
            clean["title"] = str(entry.get("title", ""))
            clean["artist"] = str(entry.get("artist", ""))
        found.append(clean)

    project = {"kind": kind, key: found}
    if kind == "audio":
        project["album_title"] = str(data.get("album_title", ""))
        project["album_artist"] = str(data.get("album_artist", ""))
        gap = data.get("gap_seconds", 0)
        project["gap_seconds"] = min(max(int(gap), 0), 4) if isinstance(gap, (int, float)) else 0
        project["level_volume"] = bool(data.get("level_volume", False))
    else:
        project["label"] = str(data.get("label", ""))
        project["leave_open"] = bool(data.get("leave_open", False))
    return project, missing


def suggested_name(project):
    name = project.get("album_title") or project.get("label") or "Disc"
    name = "".join("_" if c in '/\\:*?"<>|' else c for c in name).strip() or "Disc"
    return name + EXTENSION
