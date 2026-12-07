"""Remove or mute ranges of a video with ffmpeg."""

import bisect
import json
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

from .cutlist import merge
from .errors import SwearJarError
from .subtitles import language_codes, run

HDR_TRANSFERS = {"smpte2084", "arib-std-b67"}
TONEMAP = (
    "zscale=transfer=linear:npl=100,format=gbrpf32le,zscale=primaries=bt709,"
    "tonemap=tonemap=hable:desat=0,zscale=transfer=bt709:matrix=bt709:range=tv,format=yuv420p"
)
# VideoToolbox quality, 1-100. Lower makes smaller files and loses more detail.
# Without --quality, the highest quality in this range that keeps the video no
# bigger than the source is picked.
QUALITY_RANGE = (40, 80)
# x264/x265 CRF, used without VideoToolbox and for low-bitrate sources up to
# 1080p, where they keep much more detail at the same size. Lower is better.
CRF_RANGE = (14, 40)
# Bits per pixel per frame below which a source counts as low bitrate.
LOW_BITRATE = 0.06
SOFTWARE_MAX_PIXELS = 1920 * 1088
QUALITY_SAMPLES = 6
QUALITY_SAMPLE_SECONDS = 4
SAMPLE_BYTES = 4  # 32-bit float, so loud audio can't clip before encoding
CHUNK_SAMPLES = 1 << 16
FFMPEG = ["ffmpeg", "-v", "error", "-nostdin", "-y"]


def probe(video):
    output = run(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(video)])
    return json.loads(output)


def frame_times(video, start_time):
    """Return the time of every video frame and the time the video ends."""
    output = run([
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "packet=pts_time,duration_time", "-of", "csv=p=0", str(video),
    ])
    packets = []
    for line in output.decode().splitlines():
        fields = line.split(",")
        if fields[0] in ("", "N/A"):
            continue
        duration = fields[1] if len(fields) > 1 and fields[1] not in ("", "N/A") else 0
        packets.append((float(fields[0]) - start_time, float(duration)))
    if not packets:
        raise SwearJarError("no video frames found")
    packets.sort()
    times = [t for t, _ in packets]
    last = packets[-1][1] or (times[-1] - times[0]) / max(len(times) - 1, 1)
    return times, times[-1] + last


class Segment:
    """A kept stretch of video, aligned to whole frames."""

    def __init__(self, times, video_end, first, stop):
        self.start = times[first]
        self.end = times[stop] if stop < len(times) else video_end
        self.frames = stop - first
        # Seek between two frames so rounding can't pick the wrong one.
        self.seek = (times[first - 1] + times[first]) / 2 if first else 0


def kept_segments(times, video_end, removals):
    segments = []
    position = 0.0
    for start, end in [*removals, (video_end, video_end)]:
        first, stop = bisect.bisect_left(times, position - 0.0005), bisect.bisect_left(times, start - 0.0005)
        if stop > first:
            segments.append(Segment(times, video_end, first, stop))
        position = max(position, end)
    return segments


def stream_bitrate(stream):
    """Return a stream's bitrate in bits per second, or None if the file doesn't say."""
    tags = {key.upper(): value for key, value in stream.get("tags", {}).items()}
    for value in (stream.get("bit_rate"), tags.get("BPS"), tags.get("BPS-ENG")):
        try:
            if value and int(value) > 0:
                return int(value)
        except ValueError:
            pass
    return None


def video_bitrate(info, stream):
    """Return the source video's bitrate, estimated from the file size if it isn't stored."""
    bitrate = stream_bitrate(stream)
    if bitrate:
        return bitrate
    try:
        total = int(info["format"]["bit_rate"])
    except (KeyError, ValueError):
        return None
    others = [s for s in info["streams"] if s is not stream and s["codec_type"] in ("audio", "video")]
    rates = [stream_bitrate(s) for s in others]
    if None in rates:
        return None
    return total - sum(rates) if total > sum(rates) else None


def has_hardware_encoder(stream, sdr, encoders):
    return any(arg.endswith("_videotoolbox") for arg in video_args(stream, sdr, encoders, 1))


def prefers_software(info, stream, frame_rate):
    """True for a low-bitrate source small enough to encode in software in reasonable time."""
    pixels = int(stream.get("width", 0)) * int(stream.get("height", 0))
    bitrate = video_bitrate(info, stream)
    if not pixels or not bitrate or pixels > SOFTWARE_MAX_PIXELS:
        return False
    return bitrate / (pixels * frame_rate) < LOW_BITRATE


def video_args(stream, sdr, encoders, setting, software=False):
    """Return the filter and encoder arguments that match the source video.

    setting is the VideoToolbox quality, or the CRF for the software encoders,
    which are used without VideoToolbox or when software is set.
    """
    transfer = stream.get("color_transfer")
    tonemap = sdr and transfer in HDR_TRANSFERS
    ten_bit = not tonemap and any(depth in stream.get("pix_fmt", "") for depth in ("10", "12"))
    # H.264 hardware encoders are 8-bit only.
    h264 = stream.get("codec_name") == "h264" and not ten_bit
    codec = "h264" if h264 else "hevc"

    if f"{codec}_videotoolbox" in encoders and not software:
        args = ["-c:v", f"{codec}_videotoolbox", "-q:v", str(setting)]
        pix_fmt = "p010le" if ten_bit else "yuv420p"
    else:
        args = ["-c:v", "libx264" if h264 else "libx265", "-crf", str(setting)]
        if not h264:
            args += ["-x265-params", "log-level=error"]
        pix_fmt = "yuv420p10le" if ten_bit else "yuv420p"
    if not h264:
        args += ["-tag:v", "hvc1"]
    args += ["-pix_fmt", pix_fmt]

    if tonemap:
        colors = {"-color_primaries": "bt709", "-color_trc": "bt709", "-colorspace": "bt709"}
        args = ["-vf", TONEMAP, *args]
    else:
        colors = {
            "-color_primaries": stream.get("color_primaries"),
            "-color_trc": transfer,
            "-colorspace": stream.get("color_space"),
            "-color_range": stream.get("color_range"),
        }
    for option, value in colors.items():
        if value and value != "unknown":
            args += [option, value]
    return args


def has_hdr10_metadata(video):
    output = run([
        "ffprobe", "-v", "error", "-select_streams", "v:0", "-read_intervals", "%+#1",
        "-show_frames", "-of", "json", str(video),
    ])
    frames = json.loads(output).get("frames", [])
    kinds = {d.get("side_data_type") for f in frames for d in f.get("side_data_list", [])}
    return bool(kinds & {"Mastering display metadata", "Content light level metadata"})


def audio_streams(streams, language):
    """Return the tracks to keep: the language and untagged ones, else all of them."""
    audio = [s for s in streams if s["codec_type"] == "audio"]
    codes = language_codes(language) | {"und"}
    wanted = [s for s in audio if s.get("tags", {}).get("language", "und").lower() in codes]
    return wanted or audio


def _read_exactly(pipe, size):
    data = bytearray()
    while len(data) < size:
        chunk = pipe.read(size - len(data))
        if not chunk:
            break
        data += chunk
    return data


def cut_samples(source, sink, frame_bytes, rate, segments, mutes):
    """Copy the samples inside the segments from source to sink, silencing mutes.

    Segments of None keep the whole track. Everything is counted in samples from
    the start, so rounding never accumulates over many cuts.
    """
    def samples(ranges):
        return [(round(start * rate), round(end * rate)) for start, end in ranges]

    keeps = None if segments is None else samples(segments)
    silent = samples(mutes)
    position = 0
    index = 0
    written = 0
    while keeps is None or index < len(keeps):
        data = _read_exactly(source, CHUNK_SAMPLES * frame_bytes)
        count = len(data) // frame_bytes
        if not count:
            break
        end = position + count
        for start, stop in silent:
            first, last = max(start, position), min(stop, end)
            if first < last:
                offset = (first - position) * frame_bytes
                data[offset:offset + (last - first) * frame_bytes] = bytes((last - first) * frame_bytes)
        if keeps is None:
            sink.write(data)
        else:
            while index < len(keeps):
                first, last = max(keeps[index][0], position), min(keeps[index][1], end)
                if first < last:
                    sink.write(data[(first - position) * frame_bytes:(last - position) * frame_bytes])
                    written += last - first
                if keeps[index][1] > end:
                    break
                index += 1
        position = end
    # Audio that ends before the video is padded, so later tracks stay aligned.
    if keeps is not None:
        missing = sum(stop - start for start, stop in keeps) - written
        while missing > 0:
            size = min(missing, CHUNK_SAMPLES)
            sink.write(bytes(size * frame_bytes))
            missing -= size


# ffmpeg's AC-3 and E-AC-3 encoders start their output this many samples late.
# The audio-only file is shifted to start at zero, which loses that delay.
DOLBY_ENCODER_DELAY = 256


class _SkipStart:
    """A pipe that drops its first bytes, to make up for an encoder's delay."""

    def __init__(self, pipe, size):
        self.pipe, self.left = pipe, size

    def write(self, data):
        if self.left:
            dropped = min(self.left, len(data))
            data, self.left = data[dropped:], self.left - dropped
        if data:
            self.pipe.write(data)


def audio_args(stream):
    """Return encoder arguments: Dolby audio stays Dolby at its own bitrate, the rest becomes AAC."""
    channels = stream["channels"]
    codec = stream["codec_name"]
    bitrate = stream_bitrate(stream)
    # ffmpeg's AC-3 and E-AC-3 encoders take up to 5.1.
    if codec in ("ac3", "eac3") and channels <= 6:
        default = 640_000 if codec == "ac3" else 768_000
        bitrate = min(bitrate or default, 640_000 if codec == "ac3" else 6_144_000)
        return ["-c:a", codec, "-b:a", str(bitrate)]
    return ["-c:a", "aac", "-b:a", f"{min(128 * channels, 640)}k"]


def process_audio(video, stream, segments, mutes, output):
    """Decode one audio track, cut it by sample and encode it once."""
    channels = stream["channels"]
    rate = int(stream["sample_rate"])
    layout = stream.get("channel_layout")
    layout_args = ["-ch_layout", layout] if layout and layout != "unknown" else ["-ac", str(channels)]
    # Don't let the decoder compress the volume of AC-3 and E-AC-3.
    drc = ["-drc_scale", "0"] if stream["codec_name"] in ("ac3", "eac3") else []
    decode = [
        *FFMPEG, *drc, "-i", str(video), "-map", f"0:{stream['index']}",
        # Fill gaps and a late start with silence, so sample positions are times.
        "-af", "aresample=async=1:first_pts=0",
        "-ac", str(channels), "-ar", str(rate), "-f", "f32le", "-",
    ]
    encode = [
        *FFMPEG, "-f", "f32le", "-ar", str(rate), *layout_args, "-i", "-",
        *audio_args(stream), str(output),
    ]
    with tempfile.TemporaryFile() as errors:
        reader = subprocess.Popen(decode, stdout=subprocess.PIPE, stderr=errors)
        writer = subprocess.Popen(encode, stdin=subprocess.PIPE, stderr=errors)
        frame_bytes = channels * SAMPLE_BYTES
        args = audio_args(stream)
        delay = DOLBY_ENCODER_DELAY if args[1] in ("ac3", "eac3") else 0
        try:
            # Drop the delay from the start and add it back as silence at the end,
            # so every sample decodes at its own time and the length is unchanged.
            cut_samples(reader.stdout, _SkipStart(writer.stdin, delay * frame_bytes), frame_bytes, rate, segments, mutes)
            writer.stdin.write(bytes(delay * frame_bytes))
            writer.stdin.close()
        except BrokenPipeError:
            pass  # reported from the exit code below
        finally:
            # The decoder may still be going if the last kept range ended early.
            stopped_early = reader.poll() is None and bool(reader.stdout.read(1))
            if stopped_early:
                reader.kill()
            reader.stdout.close()
            reader.wait()
            writer.wait()
        if writer.returncode or (reader.returncode and not stopped_early):
            errors.seek(0)
            raise SwearJarError(f"audio processing failed: {errors.read().decode(errors='replace').strip()}")


def packet_bytes(video, start_time, segments):
    """Return the video bytes of the frames inside the segments."""
    intervals = ",".join(f"{max(s.start + start_time - 1, 0):.3f}%{s.end + start_time + 1:.3f}" for s in segments)
    output = run([
        "ffprobe", "-v", "error", "-select_streams", "v:0", "-read_intervals", intervals,
        "-show_entries", "packet=pts_time,size", "-of", "csv=p=0", str(video),
    ])
    seen, total = set(), 0
    for line in output.decode().splitlines():
        fields = line.split(",")
        if len(fields) < 2 or fields[0] in ("", "N/A") or fields[0] in seen:
            continue
        seen.add(fields[0])
        time = float(fields[0]) - start_time
        if any(s.start - 0.0005 <= time < s.end - 0.0005 for s in segments):
            total += int(fields[1])
    return total


def pick_setting(video, start_time, times, video_end, args_for, work, jobs, settings, higher_is_better):
    """Return the best encoder setting whose video is no bigger than the source's.

    Encodes a few short samples spread through the video and compares them with
    the same frames of the source. settings is the (lowest, highest) to try.
    """
    length = max(1, round(QUALITY_SAMPLE_SECONDS * len(times) / max(video_end - times[0], 0.001)))
    count = max(1, min(QUALITY_SAMPLES, len(times) // length))
    firsts = sorted({int(len(times) * (0.05 + 0.9 * (i + 0.5) / count)) for i in range(count)})
    samples = [Segment(times, video_end, first, min(first + length, len(times))) for first in firsts]
    budget = packet_bytes(video, start_time, samples)

    def size(quality):
        parts = [work / f"sample{quality}-{number}.mp4" for number in range(len(samples))]
        with ThreadPoolExecutor(max_workers=max(jobs, 1)) as pool:
            list(pool.map(lambda pair: encode_segment(video, pair[0], args_for(quality), pair[1]), zip(samples, parts)))
        total = sum(
            sum(int(packet) for packet in run([
                "ffprobe", "-v", "error", "-select_streams", "v:0",
                "-show_entries", "packet=size", "-of", "csv=p=0", str(part),
            ]).decode().split())
            for part in parts
        )
        for part in parts:
            part.unlink()
        return total

    # Search from the smallest-file end: the best setting that still fits.
    low, high = settings
    if not higher_is_better:
        low, high = -high, -low
    if size(abs(low)) > budget:
        return abs(low)
    while low < high:
        middle = (low + high + 1) // 2
        if size(abs(middle)) <= budget:
            low = middle
        else:
            high = middle - 1
    return abs(low)


def encode_segment(video, segment, args, output):
    run([
        *FFMPEG, "-ss", f"{segment.seek:.6f}", "-i", str(video), "-map", "0:v:0",
        "-frames:v", str(segment.frames), *args, "-an", "-sn",
        # Keep each frame's own time. The default clock ticks once per frame, which
        # puts unevenly spaced frames on top of each other.
        "-fps_mode", "passthrough", "-enc_time_base", "1/90000", "-video_track_timescale", "90000",
        str(output),
    ])


@contextmanager
def step(name):
    print(f"{name}...", end=" ", flush=True)
    started = time.monotonic()
    yield
    print(f"{time.monotonic() - started:.1f}s", flush=True)


def cut(video, entries, output, language="en", sdr=False, jobs=1, quality=None):
    """Write a copy of the video with the cut list applied."""
    video, output = Path(video), Path(output)
    info = probe(video)
    pictures = [
        s for s in info["streams"]
        if s["codec_type"] == "video" and not s.get("disposition", {}).get("attached_pic")
    ]
    if not pictures:
        raise SwearJarError(f"no video stream in '{video}'")
    picture = pictures[0]
    start_time = float(info["format"].get("start_time", 0))
    duration = float(info["format"]["duration"])
    late = next((e for e in entries if e.start >= duration), None)
    if late:
        raise SwearJarError(f"a cut starts at {late.start:.0f}s but the video is only {duration:.0f}s long")

    removals = merge((e.start, e.end) for e in entries if not e.mute)
    mutes = merge((e.start, e.end) for e in entries if e.mute)
    tracks = audio_streams(info["streams"], language)
    print(f"Removing {len(removals)} and muting {len(mutes)} ranges")
    if not tracks:
        print("Warning: the video has no audio")

    # Work next to the output: it holds a whole video, and the final move is safe.
    with tempfile.TemporaryDirectory(prefix=".swearjar-", dir=output.parent) as temporary:
        work = Path(temporary)
        segments = None
        if removals:
            with step("Reading frame times"):
                times, video_end = frame_times(video, start_time)
            segments = kept_segments(times, video_end, removals)
            if not segments:
                raise SwearJarError("the cut list removes the whole video")
            if any(s.get("side_data_type") == "DOVI configuration record" for s in picture.get("side_data_list", [])):
                print("Warning: Dolby Vision data is not kept")
            if not sdr and has_hdr10_metadata(video):
                print("Warning: HDR is kept, but its brightness metadata (HDR10) is not")

        audio_files = []
        with step(f"Processing {len(tracks)} audio track(s)"):
            spans = None if segments is None else [(s.start, s.end) for s in segments]
            for number, stream in enumerate(tracks):
                # MP4 audio files can't hold AC-3 or E-AC-3.
                suffix = ".m4a" if audio_args(stream)[1] == "aac" else ".mka"
                audio_files.append(work / f"audio{number}{suffix}")
                process_audio(video, stream, spans, mutes, audio_files[-1])

        if segments is None:
            inputs = ["-i", str(video)]
        else:
            encoders = run(["ffmpeg", "-v", "error", "-encoders"]).decode()
            frame_rate = len(times) / max(video_end - times[0], 0.001)
            hardware = has_hardware_encoder(picture, sdr, encoders)
            software = not hardware or (quality is None and prefers_software(info, picture, frame_rate))
            if software and hardware:
                print("Low-bitrate source: using the software encoder, which keeps more detail")
            setting = None if software else quality
            if setting is None:
                with step("Choosing a quality that keeps the source's size"):
                    setting = pick_setting(
                        video, start_time, times, video_end,
                        lambda value: video_args(picture, sdr, encoders, value, software), work, jobs,
                        CRF_RANGE if software else QUALITY_RANGE, higher_is_better=not software,
                    )
            print(f"Encoding at CRF {setting}" if software else f"Encoding at quality {setting}")
            args = video_args(picture, sdr, encoders, setting, software)
            parts = [work / f"{number:05}.mp4" for number in range(len(segments))]
            with step(f"Encoding {len(segments)} video segment(s)"):
                with ThreadPoolExecutor(max_workers=max(jobs, 1)) as pool:
                    list(pool.map(lambda pair: encode_segment(video, pair[0], args, pair[1]), zip(segments, parts)))
            listing = work / "concat.txt"
            listing.write_text("".join(
                f"file '{part.name}'\nduration {segment.end - segment.start:.6f}\n"
                for part, segment in zip(parts, segments)
            ))
            inputs = ["-f", "concat", "-safe", "0", "-i", str(listing)]

        for audio in audio_files:
            inputs += ["-i", str(audio)]
        maps = ["-map", f"0:{picture['index']}" if segments is None else "0:v:0"]
        for number, stream in enumerate(tracks):
            maps += ["-map", f"{number + 1}:a:0"]
            for key in ("language", "title"):
                if stream.get("tags", {}).get(key):
                    maps += [f"-metadata:s:a:{number}", f"{key}={stream['tags'][key]}"]
        mp4 = output.suffix.lower() in (".mp4", ".m4v", ".mov")
        if segments is None:
            # The timeline is unchanged, so subtitles and chapters still line up.
            for stream in info["streams"]:
                if stream["codec_type"] == "subtitle" and (not mp4 or stream.get("codec_name") == "mov_text"):
                    maps += ["-map", f"0:{stream['index']}"]
            if not mp4:
                maps += ["-map", "0:t?"]
        else:
            maps += ["-map_chapters", "-1"]
        tag = ["-tag:v", "hvc1"] if mp4 and picture.get("codec_name") == "hevc" else []

        finished = work / f"output{output.suffix}"
        with step("Writing video"):
            run([*FFMPEG, *inputs, *maps, "-c", "copy", *tag, str(finished)])
        finished.replace(output)

    if segments is not None:
        expected = sum(s.frames for s in segments)
        written = len(frame_times(output, 0)[0])
        if written != expected:
            print(f"Warning: expected {expected} video frames but wrote {written}; check the cuts")
        print(f"Removed {duration - sum(s.end - s.start for s in segments):.1f}s")
    print(f"Wrote {output}")
