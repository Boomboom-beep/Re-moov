"""Release gate: run PyMoov on real files and fail on any error.

tests/data/healthy.mp4    a good file (has its moov atom)
tests/data/truncated.mp4  the same recording cut off, so its moov atom is lost (H.264 + raw AAC)

Run:  python -m unittest discover -s tests -v   (needs requirements-cli.txt)
"""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import av

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "tests" / "data"
HEALTHY, TRUNCATED = DATA / "healthy.mp4", DATA / "truncated.mp4"
EXPECTED_VIDEO_FRAMES = 740       # what the truncated file holds
EXPECTED_SECONDS = 24.7


def pymoov(*args):
    return subprocess.run([sys.executable, str(ROOT / "pymoov.py"), "--cli", *map(str, args)],
                          capture_output=True, text=True, timeout=600)


def count_frames(path, kind):
    with av.open(str(path)) as c:
        return sum(1 for _ in c.decode(**{kind: 0}))


class Recovery(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.out = Path(self.tmp.name) / "out.mp4"

    def test_inputs_are_what_we_think(self):
        with av.open(str(HEALTHY)) as c:                      # the healthy file really opens
            self.assertEqual([s.type for s in c.streams], ["video", "audio"])
        with self.assertRaises(av.error.FFmpegError):         # the truncated one really has no moov
            av.open(str(TRUNCATED)).close()

    def test_healthy_file_is_left_alone(self):
        r = pymoov(HEALTHY, "-o", self.out)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("nothing to recover", r.stdout)
        self.assertFalse(self.out.exists())

    def test_truncated_with_reference_recovers(self):
        r = pymoov(TRUNCATED, "--reference", HEALTHY, "-o", self.out)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(self.out.is_file() and self.out.stat().st_size > 1_000_000, "no output file")
        with av.open(str(self.out)) as c:
            self.assertEqual([s.codec_context.name for s in c.streams], ["h264", "aac"])
            self.assertAlmostEqual(c.duration / av.time_base, EXPECTED_SECONDS, delta=0.5)
        self.assertEqual(count_frames(self.out, "video"), EXPECTED_VIDEO_FRAMES)
        self.assertGreater(count_frames(self.out, "audio"), 1000)

    def test_truncated_without_reference_fails_cleanly(self):
        r = pymoov(TRUNCATED, "-o", self.out)                 # no SPS/PPS anywhere: must refuse, not write junk
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("--reference", r.stdout)
        self.assertFalse(self.out.exists())


if __name__ == "__main__":
    unittest.main()
