# Rebuild plan

Replace the Docker container with a small Python tool that drafts a cut list from subtitles, which you edit and then apply.

The problem it solves: finding good subtitles and picking out every swear word by hand. The list is still reviewed by a person, to add other content and to cut at full sentences.

## Commands

| Command | What it does | State |
|---|---|---|
| `swearjar find movie.mkv` | Write `movie-cuts.txt` from the video's subtitles | Embedded, `.srt` next to the video and `--srt` work; online search to do |
| `swearjar cut movie.mkv` | Apply the cut list to make `movie_cut.mkv` | Works on short excerpts; full-length test and speed to do |

## Finding subtitles

1. `--srt` if given.
2. An embedded text subtitle track in the requested language (English by default).
3. An `.srt` next to the video.
4. OpenSubtitles (to do): match on a fingerprint of the file first, then title and episode. Needs a free account; the API key is read from the environment.

Image subtitles are not supported.

## Cut list

One entry per line, edited by hand:

```
00:00:10 - 00:00:12        text from the subtitle
00:01:00 - 00:01:03 [mute] text from the subtitle
```

- Times are `HH:MM:SS`, with or without milliseconds.
- `[mute]` directly after the times silences the range and keeps the picture. Without it the range is removed.
- Anything after that is a note and is ignored.
- `find` never replaces an existing list without `--force`.

## Cutting

Ported from [`remove-cuts.sh`](https://github.com/jveldboom/utils/blob/main/ffmpeg/remove-cuts.sh).

- **Mute-only lists** copy the video and re-encode only the audio. Subtitles and chapters are kept; other lists drop them.
- **Video** is re-encoded with a hardware encoder (VideoToolbox), one kept segment at a time. Without `--quality`, it encodes six 4-second samples at different qualities and uses the highest one (40 to 80) whose samples are no bigger than the same frames of the source. A fixed quality grew some files to nearly twice their size (75) and cut others far below the source's bitrate (65). VideoToolbox's bitrate mode was tried and dropped: on a real sample it was bigger and scored lower on VMAF than quality mode. `--jobs` encodes several at once. Without VideoToolbox it uses x264/x265 at the source's bitrate.
- **Cuts** snap to whole frames, so audio and video stay the same length.
- **Audio** is decoded once, cut and muted by sample, and encoded once. AC-3 and E-AC-3 up to 5.1 stay in their format at their own bitrate; the rest becomes AAC at 128 kbps per channel up to 640 kbps. AC-3 and E-AC-3 are decoded with `-drc_scale 0`, so ffmpeg doesn't compress the volume. ffmpeg's AC-3 and E-AC-3 encoders start 256 samples late, so that many samples are dropped before encoding and added back as silence at the end. Atmos is lost.
- **HDR is kept** by default, but HDR10 brightness metadata is lost by the hardware encoder (a warning is shown). `--sdr` converts to SDR (needs ffmpeg with `zscale`).
- **Smart cut** was prototyped and dropped. See [`spikes/smart-cut/`](../spikes/smart-cut/README.md).

To do: time a full-length file, then pick a default for `--jobs` and consider hardware decoding.

## Setup

Plain Python (3.10+) with no packages, plus ffmpeg. macOS comes first. Word list: `swearjar/swear-words.json`.

## Not doing: transcription

Finding words by transcribing the audio was tested with whisper.cpp `large-v3-turbo`. It found nearly all hand-made cuts but was slow, and timing precision was never verified. Subtitles are faster and missed none of the spoken ones.

## Development

- `v1` holds the Docker version for urgent fixes.
- v2 is built on the `v2` branch. `main` stays untouched until v2 is ready, because every push to `main` publishes a Docker image.
- Before merging `v2`, remove the Node code and Docker release workflow, and tell `v1` users in the README where the old image is.
