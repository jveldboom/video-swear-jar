# Rebuild plan

Replace the Docker container with a small Python tool that drafts a cut list from subtitles, which you edit and then apply.

The problem it solves: finding good subtitles and picking out every swear word by hand. The list is still reviewed by a person, to add other content and to cut at full sentences.

## Commands

| Command | What it does | State |
|---|---|---|
| `swearjar find movie.mkv` | Write `movie-cuts.txt` from the video's subtitles | Embedded, `.srt` next to the video and `--srt` work; online search to do |
| `swearjar cut movie.mkv` | Apply the cut list to make `movie_cut.mkv` | Works on full-length files |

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
- **Video** is re-encoded one kept segment at a time. `--jobs` encodes several at once.
  - **Size:** without `--quality`, it encodes six 4-second samples at different settings and uses the best one whose samples are no bigger than the same frames of the source. A fixed quality nearly doubled some files (75) and cut others far below the source's bitrate (65).
  - **Encoder:** VideoToolbox (quality 40 to 80) by default. x264/x265 (CRF 14 to 40) without VideoToolbox, and for sources up to 1080p below 0.06 bits per pixel per frame. On a low-bitrate real file, x264 scored 1 VMAF point higher than VideoToolbox (94.0 against 93.0, with fewer bad frames) while 10% smaller, and took about twice as long. CRF moves in whole steps, so the search can leave part of the size budget unused. Above 1080p, software encoding would take hours. `--quality` forces VideoToolbox.
  - VideoToolbox's bitrate mode was tried and dropped: on a real sample it was bigger and scored lower on VMAF than quality mode.
- **Cuts** snap to whole frames, so audio and video stay the same length.
- **Audio** is decoded once, cut and muted by sample, and encoded once. AC-3 and E-AC-3 up to 5.1 stay in their format at their own bitrate; the rest becomes AAC at 128 kbps per channel up to 640 kbps. AC-3 and E-AC-3 are decoded with `-drc_scale 0`, so ffmpeg doesn't compress the volume. ffmpeg's AC-3 and E-AC-3 encoders start 256 samples late, so that many samples are dropped before encoding and added back as silence at the end. Atmos is lost.
- **HDR is kept** by default, but HDR10 brightness metadata is lost by the hardware encoder (a warning is shown). `--sdr` converts to SDR (needs ffmpeg with `zscale`).
- **Smart cut** was prototyped and dropped. See [`spikes/smart-cut/`](../spikes/smart-cut/README.md).

Measured on three full-length real files, checked against the source:

- Every planned frame present, with the right source frame on both sides of each join. Audio within 0.4 ms of the plan, and mutes in place.
- No video bigger than its source. One file grew 6% overall from its audio: low-bitrate stereo AAC is re-encoded at 256 kbps.
- VMAF from ten 30-second samples per file, VideoToolbox: 99.4 on a high-bitrate source, 96.1 on a mid-bitrate one and 93.0 on a low-bitrate one.
- A full-length high-bitrate file took about 80 minutes on an M3 Pro.

Known issue: the first join has one 21 ms timing step. It was there before the size and audio changes and does not build up.

To do: pick a default for `--jobs` and consider hardware decoding.

## Setup

Plain Python (3.10+) with no packages, plus ffmpeg. macOS comes first. Word list: `swearjar/swear-words.json`.

## Not doing: transcription

Finding words by transcribing the audio was tested with whisper.cpp `large-v3-turbo`. It found nearly all hand-made cuts but was slow, and timing precision was never verified. Subtitles are faster and missed none of the spoken ones.

## Development

- `v1` holds the Docker version for urgent fixes.
- v2 is built on the `v2` branch. `main` stays untouched until v2 is ready, because every push to `main` publishes a Docker image.
- Before merging `v2`, remove the Node code and Docker release workflow, and tell `v1` users in the README where the old image is.
