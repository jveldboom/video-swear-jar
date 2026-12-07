import argparse
import sys
from pathlib import Path

from . import __version__, cutlist, subtitles, video as video_cut
from .errors import SwearJarError


def find(args):
    video = Path(args.video)
    if not video.is_file():
        raise SwearJarError(f"'{video}' not found")
    output = Path(args.output) if args.output else video.with_name(f"{video.stem}-cuts.txt")
    # Cut lists are edited by hand, so never replace one by accident.
    if output.exists() and not args.force:
        raise SwearJarError(f"'{output}' already exists. Use --force to replace it or -o to pick another name.")

    cues, source = subtitles.load(video, language=args.language, srt=args.srt)
    items = cutlist.entries(cues, cutlist.swear_pattern())
    print(f"Subtitles: {source} ({len(cues)} lines)")
    if not items:
        print("No swear words found; no cut list written.")
        return
    output.write_text(cutlist.render(items), encoding="utf-8")
    print(f"Wrote {len(items)} entries to {output}")


def cut(args):
    video = Path(args.video)
    if not video.is_file():
        raise SwearJarError(f"'{video}' not found")
    cuts = Path(args.cuts) if args.cuts else video.with_name(f"{video.stem}-cuts.txt")
    if not cuts.is_file():
        raise SwearJarError(f"cut list '{cuts}' not found. Run 'swearjar find' first or pass --cuts.")
    output = Path(args.output) if args.output else video.with_name(f"{video.stem}_cut.mkv")
    if output.exists():
        if output.samefile(video):
            raise SwearJarError("the output can't be the input video")
        if not args.force:
            raise SwearJarError(f"'{output}' already exists. Use --force to replace it or -o to pick another name.")

    entries = cutlist.parse(subtitles.read_file(cuts))
    if not entries:
        raise SwearJarError(f"no entries in '{cuts}'")
    video_cut.cut(video, entries, output, language=args.language, sdr=args.sdr, jobs=args.jobs, quality=args.quality)


FIND_HELP = """\
Write a cut list from a video's subtitles, for you to review and edit.

Subtitles come from the first of: --srt, a text track inside the video, or an
.srt file next to it.
"""

FIND_EXAMPLES = """\
examples:
  swearjar find movie.mkv
  swearjar find movie.mkv --srt subtitles.srt
"""

CUT_HELP = """\
Apply a cut list to a video. The original video is not changed.
"""

CUT_EXAMPLES = """\
cut list format, one entry per line (times are from the original video):
  00:00:10 - 00:00:12          remove this range
  00:01:00 - 00:01:03 [mute]   silence it and keep the picture
  Text after that is a note. Lines starting with # are ignored.

examples:
  swearjar cut movie.mkv
  swearjar cut movie.mkv --jobs 3
  swearjar cut movie.mkv --quality 65 -o smaller.mkv
"""


def build_parser():
    layout = argparse.RawDescriptionHelpFormatter
    parser = argparse.ArgumentParser(
        prog="swearjar", formatter_class=layout,
        description="Remove swear words and other content from a video.",
        epilog="Run 'swearjar <command> --help' for a command's options.",
    )
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(title="commands", metavar="<command>", dest="command", required=True)

    command = commands.add_parser(
        "find", help="write a cut list from a video's subtitles",
        formatter_class=layout, description=FIND_HELP, epilog=FIND_EXAMPLES,
    )
    command.add_argument("video", help="video to search")
    command.add_argument("--srt", help="use this subtitle file")
    command.add_argument("--language", default="en", help="subtitle language (default: %(default)s)")
    command.add_argument("-o", "--output", help="cut list to write (default: <video>-cuts.txt)")
    command.add_argument("--force", action="store_true", help="replace an existing cut list")
    command.set_defaults(run=find)

    command = commands.add_parser(
        "cut", help="apply a cut list to a video",
        formatter_class=layout, description=CUT_HELP, epilog=CUT_EXAMPLES,
    )
    command.add_argument("video", help="video to cut")
    command.add_argument("--cuts", help="cut list to apply (default: <video>-cuts.txt)")
    command.add_argument("-o", "--output", help="video to write (default: <video>_cut.mkv)")
    command.add_argument("--language", default="en", help="audio language to keep (default: %(default)s)")
    command.add_argument("--sdr", action="store_true", help="convert HDR video to standard (SDR) color")
    command.add_argument(
        "--quality", type=int, choices=range(1, 101), metavar="1-100",
        help="use the Mac hardware encoder at this quality; lower makes smaller files "
             "(default: the best quality that keeps the video no bigger than the source's, "
             "with the software encoder for low-bitrate sources up to 1080p)",
    )
    command.add_argument(
        "--jobs", type=int, default=1,
        help="parts of the video to encode at the same time; higher can be faster "
             "and does not change quality (default: %(default)s)",
    )
    command.add_argument("--force", action="store_true", help="replace an existing output video")
    command.set_defaults(run=cut)
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        args.run(args)
    except SwearJarError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    return 0
