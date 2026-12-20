"""Tests for .kiln projects: saving, opening, moved folders and bad files."""

import json
import os
import shutil
import tempfile
import unittest

from kiln import audio, project


class ProjectTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.music = os.path.join(self.dir, "music")
        os.mkdir(self.music)
        self.files = []
        for name in ("01 Intro.flac", "02 Road.flac"):
            path = os.path.join(self.music, name)
            open(path, "wb").close()
            self.files.append(path)

    def audio(self):
        tracks = [audio.Track(self.files[0], title="Intro", artist="Kiln"),
                  audio.Track(self.files[1], title="Road (edit)", artist="Guest ü")]
        return project.audio_project("Night Drive", "The Kilns", tracks, gap_seconds=1,
                                     level=True)

    def test_audio_roundtrip(self):
        path = project.save(os.path.join(self.music, "Night"), self.audio())
        self.assertTrue(path.endswith(".kiln"))
        data, missing = project.load(path)
        self.assertEqual(missing, [])
        self.assertEqual(data["album_title"], "Night Drive")
        self.assertEqual(data["gap_seconds"], 1)
        self.assertTrue(data["level_volume"])
        self.assertEqual([t["title"] for t in data["tracks"]], ["Intro", "Road (edit)"])
        self.assertEqual(data["tracks"][1]["artist"], "Guest ü")
        self.assertEqual(data["tracks"][0]["path"], self.files[0])

    def test_moved_folder_opens_through_relative_paths(self):
        project.save(os.path.join(self.music, "Night.kiln"), self.audio())
        moved = os.path.join(self.dir, "elsewhere")
        shutil.move(self.music, moved)
        data, missing = project.load(os.path.join(moved, "Night.kiln"))
        self.assertEqual(missing, [])
        self.assertEqual(data["tracks"][0]["path"], os.path.join(moved, "01 Intro.flac"))

    def test_missing_files_are_listed_and_left_out(self):
        path = project.save(os.path.join(self.dir, "p.kiln"), self.audio())
        os.unlink(self.files[1])
        data, missing = project.load(path)
        self.assertEqual(len(data["tracks"]), 1)
        self.assertEqual(missing, [self.files[1]])

    def test_data_roundtrip(self):
        items = [self.music, self.files[0]]
        path = project.save(os.path.join(self.dir, "backup.kiln"),
                            project.data_project("Backup", items, leave_open=True))
        data, missing = project.load(path)
        self.assertEqual((data["kind"], data["label"], data["leave_open"]),
                         ("data", "Backup", True))
        self.assertEqual([e["path"] for e in data["items"]], items)

    def test_bad_files(self):
        def write(name, content):
            path = os.path.join(self.dir, name)
            with open(path, "w") as f:
                f.write(content)
            return path

        for content in ("not json", "[]", json.dumps({"kind": "audio"}),
                        json.dumps({"kiln_project": 99, "kind": "audio", "tracks": []}),
                        json.dumps({"kiln_project": 1, "kind": "video", "tracks": []}),
                        json.dumps({"kiln_project": 1, "kind": "audio", "tracks": "x"})):
            with self.subTest(content=content):
                with self.assertRaises(project.ProjectError):
                    project.load(write("bad.kiln", content))
        with self.assertRaises(project.ProjectError):
            project.load(os.path.join(self.dir, "nope.kiln"))

    def test_odd_values_are_tamed(self):
        path = os.path.join(self.dir, "odd.kiln")
        with open(path, "w") as f:
            json.dump({"kiln_project": 1, "kind": "audio", "gap_seconds": 99,
                       "tracks": [{"path": self.files[0], "title": 5}, "junk"]}, f)
        data, _missing = project.load(path)
        self.assertEqual(data["gap_seconds"], 4)
        self.assertEqual(data["tracks"][0]["title"], "5")
        self.assertEqual(data["album_title"], "")

    def test_suggested_name(self):
        self.assertEqual(project.suggested_name({"album_title": "AC/DC: Live"}),
                         "AC_DC_ Live.kiln")
        self.assertEqual(project.suggested_name({"label": ""}), "Disc.kiln")


if __name__ == "__main__":
    unittest.main()
