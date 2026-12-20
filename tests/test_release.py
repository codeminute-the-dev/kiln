"""Tests for verification, new burn modes, playlists, settings and logging."""

import os
import struct
import tempfile
import time
import unittest
from unittest import mock

from kiln import audio, burn, jobs, media, process, settings


# Commands run by the tests log to $XDG_CACHE_HOME/kiln/kiln.log; keep them
# out of the real log.
_isolated = []


def setUpModule():
    cache = tempfile.TemporaryDirectory()
    env = mock.patch.dict(os.environ, {"XDG_CACHE_HOME": cache.name})
    env.start()
    _isolated.extend([env, cache])


def tearDownModule():
    env, cache = _isolated
    env.stop()
    cache.cleanup()
    _isolated.clear()


class FakeRunner:
    cancelled = False


TOC_3 = """\
first: 1 last 3
track:   1 lba:         0 (        0) 00:02:00 adr: 1 control: 0 mode: 0
track:   2 lba:      7650 (    30600) 01:44:00 adr: 1 control: 0 mode: 0
track:   3 lba:     15450 (    61800) 03:28:00 adr: 1 control: 0 mode: 0
track:lout lba:     22500 (    90000) 05:02:00 adr: 1 control: 0 mode: -1
"""


class TocTests(unittest.TestCase):
    def test_lengths(self):
        self.assertEqual(burn.parse_toc(TOC_3), ([0, 7650, 15450], 22500))
        self.assertEqual(burn.toc_track_lengths(TOC_3), [7650, 7800, 7050])
        self.assertEqual(burn.parse_toc_tracks(TOC_3), 3)

    def test_no_leadout_means_unreadable(self):
        self.assertEqual(burn.toc_track_lengths("track:   1 lba: 0 (0)\n"), [])

    def test_99_tracks_survive_parsing(self):
        lines = [f"track: {i:3d} lba: {i * 1000:9d} (0)" for i in range(1, 100)]
        lines.append("track:lout lba:    100000 (0)")
        self.assertEqual(len(burn.toc_track_lengths("\n".join(lines))), 99)

    def test_audio_lengths_match_with_gap(self):
        # 2 s (150 sector) gaps sit at the end of each TOC track but the last
        jobs.check_audio_lengths([7500, 7650, 7050], [7650, 7800, 7050], gap_sectors=150)

    def test_audio_length_mismatch(self):
        with self.assertRaises(jobs.VerifyFailed) as e:
            jobs.check_audio_lengths([7500, 3000], [7500, 7500])
        self.assertIn("Track 2", str(e.exception))

    def test_audio_track_count_mismatch(self):
        with self.assertRaises(jobs.VerifyFailed):
            jobs.check_audio_lengths([1, 2, 3], [1, 2])


class CommandTests(unittest.TestCase):
    def test_data_has_md5_and_large_files(self):
        argv = burn.data_command("/dev/sr0", ["/x"], "X", eject=False)
        self.assertIn("-md5", argv)
        self.assertEqual(argv[argv.index("-md5") + 1], "on")
        self.assertIn("iso_9660_level=3", argv)
        self.assertEqual(argv[argv.index("-outdev") + 1], "/dev/sr0")
        self.assertEqual(argv[argv.index("-close") + 1], "on")

    def test_data_append_keeps_disc_open(self):
        argv = burn.data_command("/dev/sr0", ["/x"], "X", eject=False, append=True)
        self.assertIn("-dev", argv)
        self.assertNotIn("-outdev", argv)
        self.assertNotIn("-blank", argv)
        self.assertEqual(argv[argv.index("-close") + 1], "off")

    def test_data_leave_open(self):
        argv = burn.data_command("/dev/sr0", ["/x"], "X", leave_open=True)
        self.assertEqual(argv[argv.index("-close") + 1], "off")
        self.assertIn("-outdev", argv)

    def test_dummy(self):
        self.assertIn("-dummy", burn.image_command("/dev/sr0", "a.iso", dummy=True))
        self.assertIn("-dummy", burn.audio_command("/dev/sr0", ["a"], None, dummy=True))
        argv = burn.data_command("/dev/sr0", ["/x"], "X", dummy=True)
        self.assertEqual(argv[argv.index("-dummy") + 1], "on")
        self.assertLess(argv.index("-dummy"), argv.index("-commit"))

    def test_audio_gaps(self):
        argv = burn.audio_command("/dev/sr0", ["a", "b", "c"], None, gap_seconds=2)
        tracks = argv[argv.index("-audio") + 1:]
        self.assertEqual(tracks, ["a", "sao_pregap=150", "b",
                                  "sao_pregap=150", "c", "-eject"])
        argv = burn.audio_command("/dev/sr0", ["a", "b"], None, gap_seconds=0, eject=False)
        self.assertEqual(argv[argv.index("-audio") + 1:], ["a", "b"])

    def test_cue(self):
        argv = burn.cue_command("/dev/sr0", "game.cue", speed=8, eject=False)
        self.assertIn("cuefile=game.cue", argv)
        self.assertIn("-sao", argv)

    def test_check_md5(self):
        argv = burn.check_md5_command("/dev/sr0")
        self.assertEqual(argv[argv.index("-indev") + 1], "/dev/sr0")
        self.assertIn("-check_md5_r", argv)
        # checksums are only loaded when -md5 on precedes -indev
        self.assertLess(argv.index("-md5"), argv.index("-indev"))

    def test_md5_result_needs_a_match(self):
        jobs.check_md5_result("...\nFile contents and their MD5 checksums match.\n")
        for out in ("Not a single file with MD5 checksum was found. (There is no MD5 "
                    "checksum array loaded.)", ""):
            with self.assertRaises(jobs.VerifyFailed):
                jobs.check_md5_result(out)


class CueTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.bin = os.path.join(self.dir.name, "game.bin")
        with open(self.bin, "wb") as f:
            f.write(b"\0" * 2352 * 10)

    def write_cue(self, text):
        path = os.path.join(self.dir.name, "game.cue")
        with open(path, "w") as f:
            f.write(text)
        return path

    def test_parse(self):
        cue = self.write_cue('FILE "game.bin" BINARY\n  TRACK 01 MODE1/2352\n'
                             '    INDEX 01 00:00:00\n  TRACK 02 AUDIO\n    INDEX 01 00:00:05\n')
        files, tracks = burn.parse_cue(cue)
        self.assertEqual(files, [self.bin])
        self.assertEqual(tracks, ["MODE1/2352", "AUDIO"])
        self.assertEqual(burn.cue_for(self.bin), cue)
        self.assertEqual(burn.cue_for(cue), cue)

    def test_missing_bin(self):
        cue = self.write_cue('FILE "other.bin" BINARY\n  TRACK 01 AUDIO\n')
        with self.assertRaises(burn.CueError):
            burn.parse_cue(cue)

    def test_bin_without_cue(self):
        self.assertIsNone(burn.cue_for(self.bin))


class MediaTests(unittest.TestCase):
    def test_readable_and_tracks(self):
        m = media.parse_media(
            "Media current: CD-RW\nMedia status : is written , is closed\n"
            "Media blocks : 22650 readable , 0 writable , 359847 overall\n"
            "Media summary: 1 session, 12 tracks, closed CD-RW\n")
        self.assertEqual((m.readable_sectors, m.tracks, m.sessions), (22650, 12, 1))

    def test_sysfs_drives(self):
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, "sr0", "device"))
            os.makedirs(os.path.join(root, "sda", "device"))
            for attr, value in (("vendor", "Optiarc \n"), ("model", "DVD RW AD-5240S\n")):
                with open(os.path.join(root, "sr0", "device", attr), "w") as f:
                    f.write(value)
            drives = media.sysfs_drives(root)
        self.assertEqual([(d.path, d.name) for d in drives],
                         [("/dev/sr0", "Optiarc DVD RW AD-5240S")])

    def test_busy_drive(self):
        m = media.parse_media("libburn : SORRY : Cannot open busy device '/dev/sr0' : "
                              "Device or resource busy\n")
        self.assertTrue(m.busy)
        self.assertFalse(m.present)
        self.assertIn("busy", m.describe())

    def test_mounts(self):
        text = ("/dev/sda1 / ext4 rw 0 0\n"
                "/dev/sr0 /media/u/My\\040Disc iso9660 ro,nosuid 0 0\n")
        self.assertEqual(media.mounts_of("/dev/sr0", text), ["/media/u/My Disc"])
        self.assertEqual(media.mounts_of("/dev/sr1", text), [])


class PreflightTests(unittest.TestCase):
    BLANK = media.Media(present=True, kind="CD-R", blank=True, free_sectors=359847)
    APPENDABLE = media.Media(present=True, kind="CD-R", appendable=True, sessions=1,
                             free_sectors=1000)
    CLOSED = media.Media(present=True, kind="CD-R", closed=True)

    def test_append_needs_appendable(self):
        with self.assertRaises(jobs.PreflightError):
            jobs.check_writable(self.BLANK, 0, append=True)
        jobs.check_writable(self.APPENDABLE, 1000 * 2048, append=True)
        with self.assertRaises(jobs.PreflightError):
            jobs.check_writable(self.APPENDABLE, 1001 * 2048, append=True)

    def test_closed(self):
        with self.assertRaises(jobs.PreflightError):
            jobs.check_writable(self.CLOSED, 0)

    def test_gaps_count_against_capacity(self):
        tracks = [audio.Track("a", duration=40 * 60), audio.Track("b", duration=39 * 60 + 55)]
        jobs.check_audio(self.BLANK, tracks, gap_seconds=0)
        with self.assertRaises(jobs.PreflightError):
            jobs.check_audio(self.BLANK, tracks, gap_seconds=10)

    def test_space(self):
        with self.assertRaises(jobs.PreflightError):
            jobs.check_space("/", 1 << 62)


class ImageVerifyTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.image = os.path.join(self.dir.name, "a.iso")
        self.data = os.urandom(3 * jobs.READ_CHUNK + 4096)
        with open(self.image, "wb") as f:
            f.write(self.data)

    def disc(self, data):
        path = os.path.join(self.dir.name, "disc")
        with open(path, "wb") as f:
            f.write(data)
        return lambda _drive: (os.open(path, os.O_RDONLY), False)

    def test_identical_with_padding(self):
        opener = self.disc(self.data + b"\0" * 300 * 1024)
        jobs.compare_with_disc("x", self.image, len(self.data), FakeRunner(),
                               lambda *a: None, opener=opener)

    def test_mismatch_offset(self):
        bad = bytearray(self.data)
        bad[2 * jobs.READ_CHUNK + 17] ^= 0xFF
        with self.assertRaises(jobs.VerifyFailed) as e:
            jobs.compare_with_disc("x", self.image, len(self.data), FakeRunner(),
                                   lambda *a: None, opener=self.disc(bytes(bad)))
        self.assertIn(f"{2 * jobs.READ_CHUNK + 17:,}", str(e.exception))

    @mock.patch.object(jobs, "SETTLE_TIMEOUT", 0)
    def test_short_disc(self):
        with self.assertRaises(jobs.VerifyFailed) as e:
            jobs.compare_with_disc("x", self.image, len(self.data), FakeRunner(),
                                   lambda *a: None, opener=self.disc(self.data[:1000]))
        self.assertIn("ends", str(e.exception))

    def test_reads_stop_at_the_image_end(self):
        # the disc is larger than the image; reading past it returned garbage
        fd = os.open(self.image, os.O_RDONLY)
        self.addCleanup(os.close, fd)
        buf = bytearray(jobs.READ_CHUNK)
        size = 3 * jobs.READ_CHUNK + 100
        got = jobs._read_at(fd, buf, 3 * jobs.READ_CHUNK, False, limit=size)
        self.assertEqual(len(got), 2048)    # rounded up to a whole sector

    def test_pvd_size(self):
        pvd = bytearray(2048)
        pvd[0] = 1
        pvd[1:6] = b"CD001"
        struct.pack_into("<I", pvd, 80, 1234)
        struct.pack_into("<H", pvd, 128, 2048)
        self.assertEqual(jobs.iso_size_from_pvd(bytes(pvd)), 1234 * 2048)
        self.assertEqual(jobs.iso_size_from_pvd(b"\0" * 2048), 0)


class WorkdirTests(unittest.TestCase):
    def test_stale_dirs_removed(self):
        with tempfile.TemporaryDirectory() as cache:
            dead = os.path.join(cache, "audio-dead")
            mine = os.path.join(cache, "audio-mine")
            old = os.path.join(cache, "audio-old")
            fresh = os.path.join(cache, "audio-fresh")
            other = os.path.join(cache, "keep")
            for d in (dead, mine, old, fresh, other):
                os.mkdir(d)
            with open(os.path.join(dead, "pid"), "w") as f:
                f.write("999999999")
            with open(os.path.join(mine, "pid"), "w") as f:
                f.write(str(os.getpid()))
            os.utime(old, (time.time() - 7200, time.time() - 7200))
            with mock.patch.object(jobs, "log"):
                removed = jobs.clean_stale_workdirs(cache)
            self.assertEqual(sorted(removed), sorted([dead, old]))
            for d in (mine, fresh, other):
                self.assertTrue(os.path.isdir(d))


class AudioTests(unittest.TestCase):
    def test_album_info(self):
        t = [audio.Track("a", artist="X", album="Al"), audio.Track("b", artist="Y", album="Al",
                                                                    album_artist="Z")]
        self.assertEqual(audio.album_info(t), ("Al", "Z"))
        t = [audio.Track("a", artist="X"), audio.Track("b", artist="Y")]
        self.assertEqual(audio.album_info(t), ("", ""))

    def test_artist_falls_back_to_album_artist(self):
        sheet = audio.make_v07t_sheet("A", "Band", [audio.Track("a", "One", "")])
        self.assertIn(b"Track 01 Artist     = Band", sheet)

    def test_cdtext_lossy(self):
        self.assertFalse(audio.cdtext_lossy("Café"))
        self.assertTrue(audio.cdtext_lossy("日本"))

    def test_playlist(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "list.m3u8")
            with open(path, "w", encoding="utf-8") as f:
                f.write("﻿#EXTM3U\n#EXTINF:10,X\nsongs/a.flac\n/abs/b.mp3\n"
                        "http://stream/x\nfile:///abs/c%20d.ogg\n\n")
            self.assertEqual(audio.read_playlist(path),
                             [os.path.join(d, "songs/a.flac"), "/abs/b.mp3", "/abs/c d.ogg"])


class SettingsTests(unittest.TestCase):
    def test_roundtrip_and_defaults(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "kiln", "settings.json")
            s = settings.Settings(path)
            self.assertTrue(s["verify"])
            s["speed"] = 4
            self.assertEqual(settings.Settings(path)["speed"], 4)
            with open(path, "w") as f:
                f.write("not json")
            self.assertEqual(settings.Settings(path)["speed"], "max")

    def test_pick_speed(self):
        speeds = [10.0, 4.0]
        self.assertEqual(settings.pick_speed("max", speeds), 0)
        self.assertEqual(settings.pick_speed("min", speeds), 2)
        self.assertEqual(settings.pick_speed(8, speeds), 2)
        self.assertEqual(settings.pick_speed(16, speeds), 1)
        self.assertEqual(settings.pick_speed(1, speeds), 2)
        self.assertEqual(settings.pick_speed(4, []), 0)


class LogTests(unittest.TestCase):
    def test_rotation_and_dedup(self):
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.dict(os.environ, {"XDG_CACHE_HOME": d}), \
                mock.patch.object(process, "LOG_MAX_BYTES", 200):
            process.log_once("k", "same")
            process.log_once("k", "same")
            with open(process.log_path()) as f:
                self.assertEqual(f.read().count("same"), 1)
            for i in range(20):
                process.log(f"line {i}")
            self.assertTrue(os.path.exists(process.log_path() + ".1"))
            self.assertLess(os.path.getsize(process.log_path()), 400)

    def test_explain(self):
        self.assertIn("busy", process.explain("libburn : SORRY : Device or resource busy"))
        self.assertIn("cdrom", process.explain("Permission denied"))
        self.assertEqual(process.explain("all good"), "")

    def test_keep_all(self):
        out = process.Runner().run(["seq", "100"], keep_all=True)
        self.assertEqual(len(out.splitlines()), 100)
        self.assertEqual(len(process.Runner().run(["seq", "100"]).splitlines()), 40)


if __name__ == "__main__":
    unittest.main()
