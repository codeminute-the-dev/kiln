"""Tests for Even out volume: the levelling maths, and the real GStreamer
measurement and conversion on generated tones."""

import os
import tempfile
import unittest
from unittest import mock

from kiln import audio, jobs

Gst = audio.Gst


def tone(path, volume, seconds=3, freq=440):
    pipeline = Gst.parse_launch(
        f"audiotestsrc wave=sine freq={freq} volume={volume} "
        f"num-buffers={int(seconds * 44100 / 1024)} samplesperbuffer=1024 ! "
        "audio/x-raw,rate=44100,channels=2 ! audioconvert ! wavenc ! "
        f"filesink location={path}")
    audio._run_pipeline(pipeline, path, "make")


def have(*elements):
    return all(Gst.ElementFactory.find(e) for e in elements)


class LevelMathTests(unittest.TestCase):
    def test_one_track_is_left_alone(self):
        self.assertEqual(audio.level_volumes([(-8.0, 1.0)]), [1.0])
        self.assertEqual(audio.level_volumes([]), [])

    def test_tracks_meet_at_the_median(self):
        # loud (-10 dB to reach the reference), medium (-6), quiet (-2)
        factors = audio.level_volumes([(-10.0, 0.2), (-6.0, 0.2), (-2.0, 0.2)])
        self.assertAlmostEqual(factors[0], 10 ** (-4 / 20), places=3)   # turned down 4 dB
        self.assertEqual(factors[1], 1.0)
        self.assertAlmostEqual(factors[2], 10 ** (4 / 20), places=3)    # raised 4 dB

    def test_boost_stops_before_clipping(self):
        factors = audio.level_volumes([(-10.0, 0.5), (0.0, 0.7)])
        # the quiet one wants +5 dB (x1.78) but peaks at 0.7: x1.4 at most
        self.assertAlmostEqual(factors[1], audio.PEAK_LIMIT / 0.7, places=3)
        self.assertLess(factors[1] * 0.7, 1.0)

    def test_track_already_at_full_scale_is_not_raised_or_cut(self):
        factors = audio.level_volumes([(-10.0, 0.5), (0.0, 1.0)])
        self.assertEqual(factors[1], 1.0)

    def test_boost_is_capped(self):
        factors = audio.level_volumes([(-10.0, 0.01), (30.0, 0.01)])
        self.assertAlmostEqual(factors[1], 10 ** (audio.MAX_BOOST_DB / 20), places=3)


@unittest.skipUnless(have("audiotestsrc", "rganalysis", "wavenc", "volume"),
                     "GStreamer replaygain/audiotestsrc plugins missing")
class LevelGstTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)

    def path(self, name):
        return os.path.join(self.dir.name, name)

    def test_measure_convert_measure(self):
        tone(self.path("loud.wav"), 0.5)
        tone(self.path("quiet.wav"), 0.05)
        before = [audio.measure_loudness(self.path(n)) for n in ("loud.wav", "quiet.wav")]
        self.assertAlmostEqual(before[1][0] - before[0][0], 20, delta=1)
        self.assertAlmostEqual(before[0][1], 0.5, delta=0.02)

        factors = audio.level_volumes(before)
        for name, factor in zip(("loud.wav", "quiet.wav"), factors):
            audio.convert_to_cd_wav(self.path(name), self.path("cd-" + name), volume=factor)
        after = [audio.measure_loudness(self.path("cd-" + n)) for n in ("loud.wav", "quiet.wav")]
        self.assertAlmostEqual(after[0][0], after[1][0], delta=0.5)
        self.assertLess(max(p for _g, p in after), 1.0)

    def test_job_levels_while_preparing(self):
        tone(self.path("a.wav"), 0.5)
        tone(self.path("b.wav"), 0.1)
        tracks = [audio.probe(self.path("a.wav")), audio.probe(self.path("b.wav"))]
        job = jobs.AudioJob(tracks, "Mix", "Various", level=True)
        self.addCleanup(job.cleanup)
        phases = set()

        class Runner:
            cancelled = False

        with mock.patch.object(jobs, "log"):
            job.prepare(Runner(), lambda phase, *_a: phases.add(phase))
        self.assertEqual(phases, {"Measuring volume", "Preparing tracks"})
        self.assertEqual(len(job.volumes), 2)
        levels = [audio.measure_loudness(w)[0] for w in job.wavs]
        self.assertAlmostEqual(levels[0], levels[1], delta=0.5)

    def test_off_by_default(self):
        tone(self.path("a.wav"), 0.3, seconds=1)
        job = jobs.AudioJob([audio.probe(self.path("a.wav"))], "", "")
        self.addCleanup(job.cleanup)

        class Runner:
            cancelled = False

        with mock.patch.object(audio, "measure_loudness") as measure:
            job.prepare(Runner(), lambda *a: None)
        measure.assert_not_called()


if __name__ == "__main__":
    unittest.main()
