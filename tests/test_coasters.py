"""Tests for the changes that keep good discs from being thrown away and bad
burns from ruining discs: settling and reloading, Check Again, test runs, the
speed watch, drive health and stricter preflight."""

import os
import tempfile
import unittest
from unittest import mock

from kiln import burn, jobs, media, process

DVD = media.SPEED_UNIT["DVD"]
CD = media.SPEED_UNIT["CD"]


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

# From kiln.log, 2026-11-23: a failing Optiarc AD-5240S "writes" a DVD-R
# (24x at most) at up to 86x, reports success and leaves the disc empty.
FAKE_DVD_BURN = [
    ("21:36:32", "xorriso : UPDATE : Writing:      16240s    0.7%   fifo 100%  buf 100%   24.0xD"),
    ("21:36:33", "xorriso : UPDATE : Writing:      41568s    1.9%   fifo  99%  buf 100%   37.4xD"),
    ("21:36:35", "xorriso : UPDATE : Writing:      92464s    4.2%   fifo  99%  buf 100%   54.3xD"),
    ("21:36:38", "xorriso : UPDATE : Writing:     205008s    9.3%   fifo 100%  buf 100%   60.1xD"),
    ("21:36:40", "xorriso : UPDATE : Writing:     290672s   13.2%   fifo 100%  buf 100%   81.1xD"),
    ("21:36:42", "xorriso : UPDATE : Writing:     407904s   18.6%   fifo 100%  buf 100%   86.6xD"),
    ("21:36:44", "xorriso : UPDATE : Writing:     525136s   23.9%   fifo 100%  buf 100%   86.6xD"),
]


def seconds(hms):
    h, m, s = map(int, hms.split(":"))
    return h * 3600 + m * 60 + s


class Clock:
    def __init__(self, t=0.0):
        self.t = t

    def __call__(self):
        return self.t


class SpeedWatchTests(unittest.TestCase):
    def feed_lines(self, lines, max_speed):
        clock = Clock()
        watch = burn.SpeedWatch(max_speed, DVD, clock=clock)
        progress = burn.XorrisoProgress()
        tripped_at = None
        for stamp, line in lines:
            clock.t = seconds(stamp)
            if progress.feed(line) and watch.feed(progress.bytes_written) and not tripped_at:
                tripped_at = stamp
        return watch, tripped_at

    def test_fake_burn_is_caught_within_seconds(self):
        watch, at = self.feed_lines(FAKE_DVD_BURN, 24)
        self.assertEqual(at, "21:36:42")
        self.assertGreater(watch.peak, 24 * burn.SpeedWatch.FACTOR)

    def test_honest_burn_at_full_speed_passes(self):
        # 24x on a 24x disc for a minute, including a burst at the start
        clock = Clock()
        watch = burn.SpeedWatch(24, DVD, clock=clock)
        written = 8 * 2**20      # the drive buffer fills at once
        for _ in range(60):
            clock.t += 1
            written += 24 * DVD
            self.assertFalse(watch.feed(written))
        self.assertAlmostEqual(watch.peak, 24, delta=1.5)

    def test_unknown_speeds_disable_the_watch(self):
        watch = burn.SpeedWatch(None, DVD, clock=Clock())
        self.assertFalse(watch.feed(10**12))

    def test_progress_reports_bytes(self):
        p = burn.XorrisoProgress()
        p.feed("xorriso : UPDATE : Writing:      16240s    0.7%   fifo 100%  buf 100%   24.0xD")
        self.assertEqual(p.bytes_written, 16240 * 2048)
        p.feed("xorriso : UPDATE : Blanking  ( 42.0% done in 12 seconds )")
        self.assertEqual(p.bytes_written, 16240 * 2048)    # blanking isn't writing
        c = burn.CdrskinProgress([30 * 2**20, 10 * 2**20])
        c.feed("Track 02:    5 of   10 MB written (fifo 100%) [buf  99%]   9.8x.")
        self.assertEqual(c.bytes_written, 35 * 2**20)


class MediaKindTests(unittest.TestCase):
    def kind(self, current, status="is blank"):
        return media.parse_media(f"Media current: {current}\nMedia status : {status}\n")

    def test_simulation_support(self):
        self.assertTrue(self.kind("CD-R").can_simulate)
        self.assertTrue(self.kind("DVD-R sequential recording").can_simulate)
        self.assertFalse(self.kind("DVD-RW restricted overwrite").can_simulate)
        self.assertFalse(self.kind("DVD+R").can_simulate)
        self.assertFalse(self.kind("BD-R sequential recording").can_simulate)

    def test_write_once_and_units(self):
        self.assertTrue(self.kind("DVD-R sequential recording").write_once)
        self.assertFalse(self.kind("CD-RW").write_once)
        self.assertEqual(self.kind("DVD+R").speed_unit, DVD)
        self.assertEqual(self.kind("CD-R").speed_unit, CD)

    def test_written_disc_without_toc_is_unreadable(self):
        # what the drive reported for minutes after the 2026-11-29 burns
        m = media.parse_media("Media current: CD-RW\n"
                              "Media status : is written , is closed\n"
                              "xorriso : SORRY : Cannot obtain Table Of Content\n")
        self.assertTrue(m.unreadable)
        m = media.parse_media("Media current: CD-RW\nMedia status : is written , is closed\n"
                              "Media summary: 1 session, 300 data blocks,  600k data,     0 free\n")
        self.assertFalse(m.unreadable)


class PreflightTests(unittest.TestCase):
    APPENDABLE_R = media.Media(present=True, kind="CD-R", appendable=True, sessions=1,
                               free_sectors=1000)
    APPENDABLE_RW = media.Media(present=True, kind="CD-RW", appendable=True, sessions=1,
                                free_sectors=1000)

    def test_write_once_with_data_needs_append_or_a_blank_disc(self):
        with self.assertRaises(jobs.PreflightError) as e:
            jobs.check_writable(self.APPENDABLE_R, 0, can_append=True)
        self.assertIn("Add to existing disc", str(e.exception))
        with self.assertRaises(jobs.PreflightError) as e:
            jobs.check_writable(self.APPENDABLE_R, 0, need_cd=True)
        self.assertNotIn("Add to existing disc", str(e.exception))
        jobs.check_writable(self.APPENDABLE_R, 0, append=True)

    def test_rewritable_with_data_is_erased_instead(self):
        jobs.check_writable(self.APPENDABLE_RW, 0)

    @unittest.skipIf(os.geteuid() == 0, "root can read everything")
    def test_unreadable_files(self):
        with tempfile.TemporaryDirectory() as d:
            ok = os.path.join(d, "ok")
            secret = os.path.join(d, "secret")
            locked = os.path.join(d, "locked")
            for p in (ok, secret):
                with open(p, "w") as f:
                    f.write("x")
            os.mkdir(locked)
            os.symlink("/nonexistent", os.path.join(d, "dangling"))
            os.chmod(secret, 0)
            os.chmod(locked, 0)
            try:
                self.assertEqual(jobs.unreadable_files([d]), [locked, secret])
                self.assertEqual(jobs.unreadable_files([ok]), [])
                with self.assertRaises(jobs.PreflightError):
                    jobs.check_readable([d])
            finally:
                os.chmod(locked, 0o700)

    def test_sizes_round_to_sectors(self):
        with tempfile.TemporaryDirectory() as d:
            for name in ("a", "b"):
                with open(os.path.join(d, name), "w") as f:
                    f.write("x")
            self.assertEqual(jobs.tree_size(d), 2 * 2048)


class CommandTests(unittest.TestCase):
    def test_bigger_fifo(self):
        self.assertIn(f"fs={burn.FIFO}", burn.image_command("/dev/sr0", "a.iso"))
        argv = burn.data_command("/dev/sr0", ["/a"], "x")
        self.assertEqual(argv[argv.index("-fs") + 1], burn.FIFO)
        self.assertLess(argv.index("-fs"), argv.index("-commit"))

    def test_empty_disc_md5(self):
        with self.assertRaises(jobs.VerifyFailed) as e:
            jobs.check_md5_result("libisoburn: WARNING : No ISO 9660 image at LBA 0.\n"
                                  "Not a single file with MD5\n")
        self.assertIn("no file system", str(e.exception))


TROUBLE_LOG = """\
1763366700.0 host kernel: ata3: SATA link up 1.5 Gbps (SStatus 113 SControl 300)
1763366701.0 host kernel: ata3: SATA link down (SStatus 0 SControl 300)
1763900000.0 host kernel: ata3: SATA link up 1.5 Gbps (SStatus 113 SControl 310)
1763900033.0 host kernel: sr 2:0:0:0: [sr0] tag#14 FAILED Result: hostbyte=DID_BAD_TARGET driverbyte=DRIVER_OK cmd_age=0s
1763900050.0 host kernel: ata4: SATA link down (SStatus 0 SControl 300)
1763900250.0 host kernel: ata3.00: detaching (SCSI 2:0:0:0)
1763900260.0 host kernel: ata3: limiting SATA link speed to 1.5 Gbps
"""


class DriveHealthTests(unittest.TestCase):
    def test_trouble_lines(self):
        # the link-down during boot (first 2 minutes) and another port's are ignored
        times = media.parse_drive_trouble(TROUBLE_LOG, "ata3", "2:0:0:0", "sr0",
                                          boot_time=1763366690)
        self.assertEqual(times, [1763900033.0, 1763900250.0])
        self.assertEqual(media.parse_drive_trouble(TROUBLE_LOG, "ata9", "9:0:0:0", "sr9"), [])

    def test_ports_from_sysfs(self):
        with tempfile.TemporaryDirectory() as root:
            dev = os.path.join(root, "devices", "pci0", "ata3", "host2", "target2:0:0",
                               "2:0:0:0")
            os.makedirs(dev)
            os.makedirs(os.path.join(root, "block", "sr0"))
            os.symlink(dev, os.path.join(root, "block", "sr0", "device"))
            self.assertEqual(media.drive_ports("/dev/sr0", os.path.join(root, "block")),
                             ("ata3", "2:0:0:0"))


class FakeRunner:
    """Records commands; feeds each one's scripted output to on_line."""

    def __init__(self, outputs=None, fail=None):
        self.commands = []
        self.outputs = outputs or {}
        self.fail = fail or set()
        self.cancelled = False
        self.aborted = None

    def abort(self, error):
        self.aborted = error

    def run(self, argv, on_line=None, cwd=None, **_kw):
        dummy = "-dummy" in argv
        self.commands.append(argv)
        for line in self.outputs.get(dummy, []):
            if on_line:
                on_line(line)
            if self.aborted:
                error, self.aborted = self.aborted, None
                raise error
        if dummy in self.fail:
            raise process.CommandFailed(argv, 1, "xorriso : FAILURE : simulated failure")
        return ""


BLANK_DVDR = media.Media(present=True, kind="DVD-R", profile="DVD-R sequential recording",
                         blank=True, free_sectors=2_000_000, write_speeds=[24.0, 16.0])
BLANK_DVDPR = media.Media(present=True, kind="DVD+R", profile="DVD+R", blank=True,
                          free_sectors=2_000_000, write_speeds=[16.0])


def dvd_command(dummy):
    return ["xorriso", "-outdev", "/dev/sr0"] + (["-dummy", "on"] if dummy else []) + ["-commit"]


class TestRunTests(unittest.TestCase):
    def write(self, m, runner, test_first=True):
        opts = jobs.Options(test_first=test_first)
        with mock.patch.object(jobs, "wait_for_blank_disc", return_value=m):
            return jobs._write("/dev/sr0", opts, runner, lambda *a: None, m, dvd_command,
                               burn.XorrisoProgress, jobs._detail_speed)

    def test_test_run_comes_first(self):
        runner = FakeRunner()
        self.write(BLANK_DVDR, runner)
        self.assertEqual([("-dummy" in c) for c in runner.commands], [True, False])

    def test_no_test_run_where_impossible_or_off(self):
        runner = FakeRunner()
        self.write(BLANK_DVDPR, runner)
        self.write(BLANK_DVDR, runner, test_first=False)
        self.assertEqual([("-dummy" in c) for c in runner.commands], [False, False])

    def test_failed_test_run_leaves_the_disc_alone(self):
        runner = FakeRunner(fail={True})
        with self.assertRaises(jobs.TestRunFailed):
            self.write(BLANK_DVDR, runner)
        self.assertEqual(len(runner.commands), 1)

    def test_disc_written_during_test_run(self):
        runner = FakeRunner()
        written = media.Media(present=True, kind="DVD-R", closed=True, sessions=1)
        opts = jobs.Options(test_first=True)
        with mock.patch.object(jobs, "wait_for_blank_disc", return_value=written):
            with self.assertRaises(jobs.TestRunFailed):
                jobs._write("/dev/sr0", opts, runner, lambda *a: None, BLANK_DVDR,
                            dvd_command, burn.XorrisoProgress, jobs._detail_speed)
        self.assertEqual(len(runner.commands), 1)

    def test_impossible_speed_stops_the_test_run(self):
        clock = Clock()
        lines = []
        for stamp, line in FAKE_DVD_BURN:
            lines.append((seconds(stamp), line))

        class Timed(FakeRunner):
            def run(self, argv, on_line=None, cwd=None, **kw):
                self.commands.append(argv)
                for t, line in lines:
                    clock.t = t
                    on_line(line)
                    if self.aborted:
                        error, self.aborted = self.aborted, None
                        raise error
                return ""

        runner = Timed()
        with mock.patch.object(burn.time, "monotonic", clock):
            with self.assertRaises(jobs.DriveFaking) as e:
                self.write(BLANK_DVDR, runner)
        self.assertEqual(len(runner.commands), 1)
        self.assertIn("24x at most", str(e.exception))


class SettleTests(unittest.TestCase):
    """The 2026-11-29 case: the burn was fine, but the drive couldn't read
    the TOC until the disc was taken out and put back."""

    UNREADABLE = media.Media(present=True, kind="CD-RW", closed=True)
    GOOD = media.Media(present=True, kind="CD-RW", closed=True, sessions=1)

    def run_wait(self, reads_good_after_reload):
        clock = Clock(1000.0)
        state = {"reloaded": False}

        def probe(_drive):
            return self.GOOD if state["reloaded"] and reads_good_after_reload else self.UNREADABLE

        def sleep(secs, _runner):
            clock.t += secs

        def reload(_drive, _runner, _report=None):
            state["reloaded"] = True
            state["at"] = clock.t

        with mock.patch.object(jobs.time, "monotonic", clock), \
                mock.patch.object(jobs, "_sleep", sleep), \
                mock.patch.object(jobs, "reload_disc", side_effect=reload) as r, \
                mock.patch.object(media, "probe", probe), \
                mock.patch.object(media, "tray_status", return_value="disc"), \
                mock.patch.object(media, "mounts_of", return_value=[]):
            m = jobs.wait_for_written_disc("/dev/sr0", FakeRunner())
        return m, r.call_count, state.get("at", 0) - 1000

    def test_reload_once_then_read(self):
        m, reloads, at = self.run_wait(True)
        self.assertEqual(m, self.GOOD)
        self.assertEqual(reloads, 1)
        self.assertGreaterEqual(at, jobs.RELOAD_AFTER)

    def test_unreadable_is_inconclusive_not_a_failure(self):
        m, reloads, _at = self.run_wait(False)
        self.assertEqual(reloads, 1)
        with self.assertRaises(jobs.VerifyInconclusive) as e:
            jobs._require_written(m)
        self.assertIn("Check Again", str(e.exception))

    def test_blank_after_burn_is_a_real_failure(self):
        with self.assertRaises(jobs.VerifyFailed) as e:
            jobs._require_written(media.Media(present=True, kind="CD-R", blank=True))
        self.assertNotIsInstance(e.exception, jobs.VerifyInconclusive)


class CheckAgainTests(unittest.TestCase):
    class Job(jobs.Job):
        def __init__(self):
            super().__init__()
            self.burned = self.verified = 0

        def burn(self, *a):
            self.burned += 1

        def verify(self, *a):
            self.verified += 1
            if self.verified == 1:
                raise jobs.VerifyInconclusive(jobs.UNREADABLE)

    @mock.patch.object(jobs, "release_drive")
    @mock.patch.object(jobs, "eject")
    def test_check_again_verifies_without_burning(self, _eject, _release):
        job = self.Job()
        opts = jobs.Options(eject=False)
        with self.assertRaises(jobs.VerifyInconclusive):
            job("/dev/sr0", opts, FakeRunner(), lambda *a: None)
        message = job.check("/dev/sr0", opts, FakeRunner(), lambda *a: None)
        self.assertEqual((job.burned, job.verified), (1, 2))
        self.assertIn("verified", message)

    @mock.patch.object(jobs, "release_drive")
    def test_faking_drive_explains_the_failure(self, _release):
        job = self.Job()
        watch = burn.SpeedWatch(24, DVD, clock=Clock())
        watch.peak, watch.tripped = 86.6, True
        job.burn = lambda *a: watch
        with self.assertRaises(jobs.VerifyFailed) as e:
            job("/dev/sr0", jobs.Options(eject=False), FakeRunner(), lambda *a: None)
        self.assertNotIsInstance(e.exception, jobs.VerifyInconclusive)
        self.assertIn("87x", str(e.exception))


CHECK_MEDIA = """\
xorriso : UPDATE :    1766 blocks read in 1 seconds = 2.6xD
Media checks :        lba ,       size , quality
Media region :          0 ,       1200 , + good
Media region :       1200 ,         64 , - unreadable
Media region :       1264 ,        502 , + good
Media region :       1766 ,        154 , 0 untested
"""


class CheckDiscTests(unittest.TestCase):
    WRITTEN = media.parse_media(
        "Media current: CD-R\nMedia status : is written , is closed\n"
        "Media blocks : 1766 readable , 0 writable , 359847 overall\n"
        "Media summary: 1 session, 1766 data blocks, 3532k data, 0 free\n")

    def test_parse_regions(self):
        self.assertEqual(burn.parse_check_media(CHECK_MEDIA)[1], (1200, 64, "- unreadable"))
        self.assertEqual(burn.blocks_read(CHECK_MEDIA.splitlines()[0]), 1766)
        self.assertEqual((self.WRITTEN.data_blocks, self.WRITTEN.overall_sectors),
                         (1766, 359847))

    def run_check(self, md5_output, md5_fails=False, media_output=CHECK_MEDIA):
        class Runner(FakeRunner):
            def run(self, argv, on_line=None, cwd=None, **kw):
                self.commands.append(argv)
                if "-check_md5_r" in argv:
                    if md5_fails:
                        raise process.CommandFailed(argv, 32, md5_output)
                    return md5_output
                return media_output

        runner = Runner()
        with mock.patch.object(media, "probe", return_value=self.WRITTEN), \
                mock.patch.object(jobs, "release_drive"), \
                mock.patch.object(media, "mounts_of", return_value=[]):
            try:
                return jobs.check_disc("/dev/sr0", runner, lambda *a: None), runner
            except jobs.VerifyFailed as e:
                return e, runner

    def test_kiln_discs_are_checked_by_md5(self):
        result, runner = self.run_check("File contents and their MD5 checksums match.\n")
        self.assertIn("matches the checksum", result)
        self.assertEqual(len(runner.commands), 1)

    def test_other_discs_get_a_read_test(self):
        result, runner = self.run_check("Not a single file with MD5 checksum was found.\n")
        self.assertIsInstance(result, jobs.VerifyFailed)
        self.assertIn("block 1,200", str(result))
        self.assertIn("-check_media", runner.commands[-1])
        good = CHECK_MEDIA.replace("- unreadable", "+ good")
        result, _ = self.run_check("Not a single file with MD5 checksum was found.\n",
                                   media_output=good)
        self.assertIn("without errors", result)

    def test_mismatch_is_reported_once(self):
        result, runner = self.run_check(
            "MD5 MISMATCH: '/a'\nMismatch detected between file contents and MD5 "
            "checksums.\nxorriso : FAILURE : Event triggered by MD5 comparison mismatch\n",
            md5_fails=True)
        self.assertIn("1 file(s)", str(result))
        self.assertEqual(len(runner.commands), 1)


class EraseSpeedTests(unittest.TestCase):
    def test_too_fast_for_a_full_erase(self):
        cdrw = media.Media(present=True, kind="CD-RW", overall_sectors=359847,
                           write_speeds=[10.0, 4.0])
        # every sector at twice the top speed still takes over 3 minutes
        self.assertGreater(jobs.shortest_full_erase(cdrw), 180)
        self.assertLess(jobs.shortest_full_erase(cdrw), 10 * 60)


class AbortTests(unittest.TestCase):
    def test_abort_raises_the_given_error(self):
        runner = process.Runner()
        error = RuntimeError("stop")

        def on_line(line):
            runner.abort(error)

        with self.assertRaises(RuntimeError):
            runner.run(["sh", "-c", "echo one; exec sleep 5"], on_line)


if __name__ == "__main__":
    unittest.main()
