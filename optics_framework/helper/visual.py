"""Local visual baseline approval and screenshot comparison commands."""
import argparse
import json
from dataclasses import asdict
from pathlib import Path


def _approve(args: argparse.Namespace) -> None:
    from optics_framework.common.error import OpticsError
    from optics_framework.common.visual_regression import read_visual_image, write_new_png

    try:
        frame = read_visual_image(args.current)
        write_new_png(args.baseline, frame)
    except (OSError, OpticsError) as exc:
        raise ValueError(str(exc)) from exc
    print(f"Approved baseline: {args.baseline}")


def _compare(args: argparse.Namespace) -> None:
    from optics_framework.common.error import OpticsError
    from optics_framework.common.visual_regression import compare_frames, read_visual_image, write_new_png

    try:
        result, diff = compare_frames(
            read_visual_image(args.baseline), read_visual_image(args.current),
            args.min_similarity, args.max_changed_fraction, args.pixel_tolerance, args.ignore_regions,
        )
        if args.diff is not None and diff is not None:
            write_new_png(args.diff, diff)
    except (OSError, OpticsError) as exc:
        raise ValueError(str(exc)) from exc
    print(json.dumps(asdict(result), indent=2))
    if not result.passed:
        raise SystemExit(1)


def register(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser("visual", help="Approve or compare screenshot baselines")
    commands = parser.add_subparsers(dest="visual_command", required=True)
    approve = commands.add_parser("approve", help="Explicitly create a new baseline PNG")
    approve.add_argument("current", type=Path)
    approve.add_argument("baseline", type=Path)
    approve.set_defaults(func=_approve)
    compare = commands.add_parser("compare", help="Compare a screenshot with an approved baseline")
    compare.add_argument("baseline", type=Path)
    compare.add_argument("current", type=Path)
    compare.add_argument("--min-similarity", default="0.98")
    compare.add_argument("--max-changed-fraction", default="0.01")
    compare.add_argument("--pixel-tolerance", default="8")
    compare.add_argument("--ignore-regions", default="", help="x:y:width:height rectangles separated by semicolons")
    compare.add_argument("--diff", type=Path, help="Write a new red-on-black PNG difference mask")
    compare.set_defaults(func=_compare)
