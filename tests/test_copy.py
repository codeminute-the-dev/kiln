"""Tests for Copy Disc: cdparanoia and CD-TEXT parsing, the target disc
checks, and the copy job reading an audio CD and a data disc."""

import os
import struct
import tempfile
import unittest
from unittest import mock

from kiln import burn, jobs, media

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


PARANOIA_Q = """\
cdparanoia III release 10.2 (September 11, 2008)

Table of contents (audio tracks only):
track        length               begin        copy pre ch
===========================================================
  1.    16503 [03:40.03]        0 [00:00.00]    no   no  2
  2.    18000 [04:00.00]    16503 [03:40.03]    no   no  2
  3.     1500 [00:20.00]    34503 [07:40.03]    no   no  2
TOTAL   36003 [08:00.03]    (audio only)
"""

V07T = """\
Input Sheet Version = 0.7T
Text Code           = 8859
Language Code       = English
Album Title         = Night Drive
Artist Name         = The Kilns
Track 01 Title      = Intro
Track 01 Artist     = The Kilns
Track 02 Title      = Long Road
Track 02 Artist     = Guest
Input Sheet Version = 0.7T
Text Code           = 8859
Language Code       = German
Album Title         = Nachtfahrt
"""


class ParanoiaTests(unittest.TestCase):
    def test_toc(self):
        self.assertEqual(burn.parse_paranoia_toc(PARANOIA_Q),
                         [(1, 0, 16503), (2, 16503, 18000), (3, 34503, 1500)])
        self.assertEqual(burn.parse_paranoia_toc("Unable to open disc."), [])

    def test_progress(self):
        self.assertEqual(burn.paranoia_position("##: -2 [wrote] @ 1175"), 1)
        self.assertEqual(burn.paranoia_position(f"##: -2 [wrote] @ {1176 * 500 - 1}"), 500)
        self.assertIsNone(burn.paranoia_position("##: 0 [read] @ 5000"))
        self.assertIsNone(burn.paranoia_position("Ripping from sector 0"))

    def test_commands(self):
        self.assertEqual(burn.rip_command("/dev/sr0", 3, "/w/t.wav"),
                         ["cdparanoia", "-e", "-w", "-d", "/dev/sr0", "3", "/w/t.wav"])
        self.assertIn("cdtext_to_v07t=/w/s", burn.cdtext_read_command("/dev/sr0", "/w/s"))


class CdtextTests(unittest.TestCase):
    def test_first_block_only(self):
        album, artist, tracks = burn.parse_v07t(V07T)
        self.assertEqual((album, artist), ("Night Drive", "The Kilns"))
        self.assertEqual(tracks, {1: ("Intro", "The Kilns"), 2: ("Long Road", "Guest")})

    def test_japanese_text_is_skipped(self):
        self.assertEqual(burn.parse_v07t(V07T.replace("8859", "MS-JIS")), ("", "", {}))

    def test_roundtrip_through_kiln_sheet(self):
        from kiln import audio
        tracks = [audio.Track("a", title="Intro"), audio.Track("b", title="Long Road",
                                                               artist="Guest")]
        sheet = audio.make_v07t_sheet("Night Drive", "The Kilns", tracks).decode("latin-1")
        album, artist, names = burn.parse_v07t(sheet)
        self.assertEqual((album, artist), ("Night Drive", "The Kilns"))
        self.assertEqual(names[2], ("Long Road", "Guest"))


def disc(kind, status="is written , is closed", sessions=1, tracks=1, data=0,
         free=0, readable=0):
    m = media.Media(present=True, kind=kind, sessions=sessions, tracks=tracks,
                    data_blocks=data, free_sectors=free, readable_sectors=readable)
    m.blank = "blank" in status
    m.closed = "closed" in status
    return m


BLANK_CDR = disc("CD-R", "is blank", sessions=0, tracks=0, free=359_847)
BLANK_DVD = disc("DVD-R", "is blank", sessions=0, tracks=0, free=2_298_496)


class Runner:
    """Plays cdparanoia and cdrskin: writes the files they would write."""
    cancelled = False

    def __init__(self, cdtext=V07T):
        self.cdtext = cdtext
        self.commands = []

    def run(self, argv, on_line=None, keep_all=False, **_kw):
        self.commands.append(argv)
        if argv[:2] == ["cdparanoia", "-Q"]:
            return PARANOIA_Q
        if argv[0] == "cdparanoia":
            with open(argv[-1], "wb") as f:
                f.write(b"RIFF")
            if on_line:
                on_line("##: -2 [wrote] @ 1175")
            return ""
        if argv[0] == "cdrskin" and argv[-1].startswith("cdtext_to_v07t="):
            if self.cdtext is None:
                raise jobs.CommandFailed(argv, 1, "no CD-TEXT")
            with open(argv[-1].split("=", 1)[1], "w", encoding="latin-1") as f:
                f.write(self.cdtext)
            return ""
        raise AssertionError(f"unexpected command {argv}")


class CopyAudioTests(unittest.TestCase):
    AUDIO_CD = disc("CD-R", sessions=1, tracks=3)

    def read(self, runner):
        job = jobs.CopyJob()
        reports = []
        with mock.patch.object(media, "probe", return_value=self.AUDIO_CD), \
                mock.patch.object(jobs, "release_drive"):
            job.read("/dev/sr0", runner, lambda *a: reports.append(a))
        self.addCleanup(job.cleanup)
        return job, reports

    def test_tracks_and_cdtext(self):
        job, reports = self.read(Runner())
        inner = job.inner
        self.assertIsInstance(inner, jobs.AudioJob)
        self.assertEqual([t.title for t in inner.tracks], ["Intro", "Long Road", ""])
        self.assertEqual(inner.tracks[1].artist, "Guest")
        self.assertEqual(inner.tracks[0].sectors, 16503)
        self.assertEqual((inner.album_title, inner.album_artist), ("Night Drive", "The Kilns"))
        self.assertTrue(inner.cdtext)
        self.assertTrue(all(os.path.exists(w) for w in inner.wavs))
        self.assertTrue(os.path.exists(os.path.join(job.workdir, "cdtext.v07t")))
        self.assertFalse(os.path.exists(os.path.join(job.workdir, "original.v07t")))
        fractions = [f for _p, f, _d in reports if f is not None]
        self.assertEqual(fractions, sorted(fractions))
        self.assertLessEqual(max(fractions), 1.0)
        self.assertIn("with CD-TEXT", job.done_message())

    def test_no_cdtext(self):
        job, _ = self.read(Runner(cdtext=None))
        self.assertFalse(job.inner.cdtext)
        command = burn.audio_command("/dev/sr0", job.inner.wavs, None)
        self.assertFalse(any(a.startswith("input_sheet_v07t") for a in command))
        self.assertNotIn("CD-TEXT", job.done_message())

    def test_target_must_be_a_cd_that_fits(self):
        job, _ = self.read(Runner())
        self.assertIsNone(job.suits(BLANK_CDR))
        self.assertIn("needs a CD", job.suits(BLANK_DVD))
        short = disc("CD-R", "is blank", sessions=0, tracks=0, free=20_000)
        self.assertIn("doesn't fit", job.suits(short))

    def test_cleanup_removes_the_rip(self):
        job, _ = self.read(Runner())
        workdir = job.workdir
        job.cleanup()
        self.assertFalse(os.path.exists(workdir))
        self.assertIsNone(job.inner)

    def test_failed_read_leaves_nothing(self):
        class Failing(Runner):
            def run(self, argv, *a, **kw):
                if argv[0] == "cdparanoia" and argv[1] != "-Q":
                    raise jobs.CommandFailed(argv, 1, "read error")
                return super().run(argv, *a, **kw)

        job = jobs.CopyJob()
        with mock.patch.object(media, "probe", return_value=self.AUDIO_CD), \
                mock.patch.object(jobs, "release_drive"):
            with self.assertRaises(jobs.CommandFailed):
                job.read("/dev/sr0", Failing(), lambda *a: None)
        self.assertIsNone(job.workdir)
        # Try Again reads the original again instead of asking for a blank disc
        with mock.patch.object(media, "probe", return_value=self.AUDIO_CD) as probe, \
                mock.patch.object(jobs, "ensure_usable_disc") as ensure:
            job.before_retry("/dev/sr0", Runner(), lambda *a: None)
        ensure.assert_not_called()
        probe.assert_called_once()


def iso_bytes(blocks):
    data = bytearray(blocks * media.SECTOR)
    pvd = 16 * media.SECTOR
    data[pvd] = 1
    data[pvd + 1:pvd + 6] = b"CD001"
    struct.pack_into("<I", data, pvd + 80, blocks)
    struct.pack_into("<H", data, pvd + 128, media.SECTOR)
    return bytes(data)


class CopyDataTests(unittest.TestCase):
    def test_data_disc_becomes_an_image_job(self):
        source = disc("DVD-R", sessions=1, tracks=1, data=40)
        with tempfile.NamedTemporaryFile(delete=False) as f:
            f.write(iso_bytes(40))
        self.addCleanup(os.unlink, f.name)
        job = jobs.CopyJob()
        self.addCleanup(job.cleanup)
        with mock.patch.object(media, "probe", return_value=source), \
                mock.patch.object(jobs, "release_drive"), \
                mock.patch.object(jobs, "_open_direct",
                                  side_effect=lambda p: (os.open(f.name, os.O_RDONLY), False)):
            job.read("/dev/sr0", Runner(), lambda *a: None)
        self.assertIsInstance(job.inner, jobs.ImageJob)
        with open(job.inner.image, "rb") as copy:
            self.assertEqual(copy.read(), iso_bytes(40))
        self.assertEqual(job.size, 40 * media.SECTOR)
        self.assertIsNone(job.suits(BLANK_CDR))
        tiny = disc("CD-R", "is blank", sessions=0, tracks=0, free=10)
        self.assertIn("bigger disc", job.suits(tiny))

    def test_audio_cd_without_tracks_is_refused(self):
        source = disc("CD-ROM", sessions=1, tracks=1)

        class Empty(Runner):
            def run(self, argv, *a, **kw):
                return "Unable to open disc." if argv[1] == "-Q" else ""

        job = jobs.CopyJob()
        with mock.patch.object(media, "probe", return_value=source), \
                mock.patch.object(jobs, "release_drive"):
            with self.assertRaises(jobs.PreflightError):
                job.read("/dev/sr0", Empty(), lambda *a: None)
        self.assertIsNone(job.workdir)


class TargetTests(unittest.TestCase):
    def wait(self, probes):
        reports = []
        it = iter(probes)
        with mock.patch.object(media, "tray_status", return_value="disc"), \
                mock.patch.object(media, "probe", side_effect=lambda d: next(it)), \
                mock.patch.object(jobs, "_sleep"):
            m = jobs.wait_for_copy_target("/dev/sr0", Runner(), lambda *a: reports.append(a),
                                          ORIGINAL_RW, lambda m: None)
        return m, [r[2] for r in reports]

    def test_original_is_not_taken_for_the_copy(self):
        m, said = self.wait([ORIGINAL_RW, BLANK_CDR])
        self.assertIs(m, BLANK_CDR)
        self.assertTrue(any("disc being copied" in s for s in said))

    def test_other_rewritable_disc_is_fine(self):
        other = disc("CD-RW", sessions=1, tracks=1, data=999, readable=999)
        m, _ = self.wait([other])
        self.assertIs(m, other)

    def test_written_write_once_disc_is_refused(self):
        written = disc("CD-R", sessions=1, tracks=1, data=5)
        m, said = self.wait([written, BLANK_CDR])
        self.assertIs(m, BLANK_CDR)
        self.assertTrue(any("already has data" in s for s in said))


ORIGINAL_RW = disc("CD-RW", sessions=1, tracks=1, data=40, readable=40)


class StaleCopyDirTests(unittest.TestCase):
    def test_copy_dirs_are_cleaned_too(self):
        with tempfile.TemporaryDirectory() as cache:
            dead = os.path.join(cache, "copy-dead")
            os.mkdir(dead)
            with open(os.path.join(dead, "pid"), "w") as f:
                f.write("999999999")
            with mock.patch.object(jobs, "log"):
                self.assertEqual(jobs.clean_stale_workdirs(cache), [dead])


if __name__ == "__main__":
    unittest.main()
