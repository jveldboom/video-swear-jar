import array
import contextlib
import io
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from swearjar import cli, cutlist, video
from swearjar.errors import SwearJarError


class CutListParseTest(unittest.TestCase):
    def test_reads_times_mute_and_notes(self):
        entries = cutlist.parse(
            "# comment\n\n00:00:01 - 00:00:02\ta note\n"
            "00:01:00.500-00:01:03,250 [MUTE] note\n00:00:05 - 00:00:06 mentions [mute] later\n"
        )
        self.assertEqual(entries, [
            cutlist.Entry(1, 2, False),
            cutlist.Entry(60.5, 63.25, True),
            cutlist.Entry(5, 6, False),
        ])

    def test_rejects_lines_it_cannot_read(self):
        for line in ("  00:00:01 - 00:00:02", "00:00:01 to 00:00:02", "00:01 - 00:02",
                     "00:00:02 - 00:00:01", "00:00:01 - 00:00:02[mut"):
            with self.subTest(line=line), self.assertRaisesRegex(SwearJarError, "line 2 "):
                cutlist.parse(f"# first\n{line}\n")

    def test_merges_nested_and_overlapping_ranges(self):
        self.assertEqual(cutlist.merge([(5, 20), (8, 10), (19, 25), (30, 31)]), [(5, 25), (30, 31)])


class AudioStreamsTest(unittest.TestCase):
    def test_prefers_language_and_falls_back_to_all(self):
        def stream(language):
            return {"codec_type": "audio", "tags": {"language": language}}

        self.assertEqual(video.audio_streams([stream("hin"), stream("eng")], "en"), [stream("eng")])
        self.assertEqual(video.audio_streams([stream("hin"), stream("tha")], "en"), [stream("hin"), stream("tha")])


class VideoArgsTest(unittest.TestCase):
    HDR = {"codec_name": "hevc", "pix_fmt": "yuv420p10le", "color_transfer": "smpte2084"}

    def test_quality_sets_the_hardware_encoder(self):
        def quality(**options):
            args = video.video_args(self.HDR, False, "hevc_videotoolbox", **options)
            return args[args.index("-q:v") + 1]

        self.assertEqual(quality(), "75")
        self.assertEqual(quality(quality=65), "65")

    def test_keeps_hdr_unless_asked_for_sdr(self):
        kept = video.video_args(self.HDR, False, "hevc_videotoolbox")
        self.assertIn("p010le", kept)
        self.assertIn("smpte2084", kept)
        converted = video.video_args(self.HDR, True, "hevc_videotoolbox")
        self.assertIn(video.TONEMAP, converted)
        self.assertNotIn("smpte2084", converted)


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not installed")
class CutCommandTest(unittest.TestCase):
    """A 12s video with a constant tone, so silence and lengths are easy to measure."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.dir = Path(directory.name)
        self.video = self.dir / "movie.mkv"
        subprocess.run([
            "ffmpeg", "-v", "error",
            "-f", "lavfi", "-i", "testsrc2=s=320x240:r=24000/1001:d=12",
            "-f", "lavfi", "-i", "sine=f=440:r=48000:d=12",
            "-c:v", "libx264", "-g", "48", "-c:a", "ac3",
            "-metadata:s:a:0", "language=hin", str(self.video),
        ], check=True)

    def cut(self, lines, *args):
        (self.dir / "movie-cuts.txt").write_text(lines)
        out, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(errors):
            code = cli.main(["cut", str(self.video), *args])
        self.assertEqual(code, 0, errors.getvalue())
        self.assertNotIn("Warning", out.getvalue())
        return self.dir / "movie_cut.mkv"

    def streams(self, path):
        return json.loads(subprocess.run([
            "ffprobe", "-v", "error", "-count_packets", "-show_streams", "-of", "json", str(path),
        ], check=True, capture_output=True).stdout)["streams"]

    def samples(self, path):
        data = subprocess.run([
            "ffmpeg", "-v", "error", "-i", str(path), "-ac", "1", "-f", "f32le", "-",
        ], check=True, capture_output=True).stdout
        return array.array("f", data)

    def loudest(self, samples, start, end):
        return max(abs(x) for x in samples[int(start * 48000):int(end * 48000)])

    def frame_times(self, path):
        return subprocess.run([
            "ffprobe", "-v", "error", "-select_streams", "v", "-show_entries", "packet=pts_time",
            "-of", "csv=p=0", str(path),
        ], check=True, capture_output=True, text=True).stdout.split()

    def video_hashes(self, path):
        return subprocess.run([
            "ffmpeg", "-v", "error", "-i", str(path), "-map", "0:v", "-c", "copy", "-f", "md5", "-",
        ], check=True, capture_output=True).stdout

    def test_removes_and_mutes_with_audio_and_video_in_step(self):
        # Many cuts with a kept stretch under a second and one cut inside another.
        lines = "".join(f"00:00:0{i}.000 - 00:00:0{i}.400\n" for i in range(1, 8))
        lines += "00:00:07.100 - 00:00:07.200\n00:00:09 - 00:00:10 [mute]\n"
        output = self.cut(lines)

        picture, sound = self.streams(output)
        # No two frames may land on the same time.
        times = self.frame_times(output)
        self.assertEqual(len(set(times)), len(times))
        # 2.8s of 12s removed, to within a frame per cut.
        self.assertAlmostEqual(int(picture["nb_read_packets"]) * 1001 / 24000, 9.2, delta=0.3)
        self.assertEqual(sound["tags"]["language"], "hin")
        samples = self.samples(output)
        self.assertAlmostEqual(len(samples) / 48000, int(picture["nb_read_packets"]) * 1001 / 24000, delta=0.05)
        # The mute moves 2.8s earlier along with everything else.
        self.assertLess(self.loudest(samples, 6.35, 7.05), 0.001)
        self.assertGreater(self.loudest(samples, 5.5, 6.0), 0.05)
        self.assertGreater(self.loudest(samples, 7.5, 8.0), 0.05)
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["movie-cuts.txt", "movie.mkv", "movie_cut.mkv"])

    def test_mute_only_copies_the_video(self):
        output = self.cut("00:00:03 - 00:00:05 [mute]\n")
        self.assertEqual(self.video_hashes(output), self.video_hashes(self.video))
        samples = self.samples(output)
        self.assertLess(self.loudest(samples, 3.05, 4.95), 0.001)
        self.assertGreater(self.loudest(samples, 2.0, 2.9), 0.05)
        self.assertGreater(self.loudest(samples, 5.1, 6.0), 0.05)

    def test_keeps_existing_output(self):
        output = self.dir / "movie_cut.mkv"
        output.write_text("keep")
        (self.dir / "movie-cuts.txt").write_text("00:00:01 - 00:00:02\n")
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(["cut", str(self.video)]), 1)
        self.assertEqual(output.read_text(), "keep")


if __name__ == "__main__":
    unittest.main()
