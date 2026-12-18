#!/usr/bin/env python3
"""Run real-time AutoMATS comparison: compare rrfsv2x and rrfsv2b against HRRR_OPS."""

import calendar
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import re
import sys
import yaml

# Auto-re-exec with local venv python if invoked by system python or another interpreter
ROOT = Path(__file__).resolve().parent.parent
venv_dir = ROOT / ".venv"
venv_python = venv_dir / "bin" / "python"
if venv_python.is_file() and Path(sys.prefix).resolve() != venv_dir.resolve():
    os.execv(str(venv_python), [str(venv_python), str(Path(__file__).resolve())] + sys.argv[1:])

sys.path.insert(0, str(ROOT / "src"))

from automats.cli import main as automats_main
from automats.config import ConfigError, recipe_settings
from automats.runner import RunError, fetch_date_range

LOCAL_ONLY_OPTIONS = ("--plan", "--slides-only", "--slide-only", "--metadata-only")
RT_TAG = re.compile(r"\d{10}-\d{10}")


def compute_default_dates():
    now = datetime.now(timezone.utc)
    end = (now - timedelta(days=1)).replace(minute=0, second=0, microsecond=0)
    month = end.month - 1
    year = end.year
    if month == 0:
        month = 12
        year -= 1
    day = min(end.day, calendar.monthrange(year, month)[1])
    start = end.replace(year=year, month=month, day=day)
    return start, end


def _iso_hour(value):
    if isinstance(value, datetime):
        value = value.replace(tzinfo=value.tzinfo or timezone.utc).astimezone(timezone.utc)
        return value.strftime("%Y-%m-%dT%H:00:00Z")
    return str(value) if value else None


def saved_run_dates(recipe_copy):
    """The explicit (start, end) a previous run's copied recipe used, or (None, None) for MATS's default window."""
    try:
        with open(recipe_copy, "r", encoding="utf-8") as f:
            common = (yaml.safe_load(f) or {}).get("common") or {}
    except (OSError, yaml.YAMLError, AttributeError):
        return None, None
    start, end = _iso_hour(common.get("start")), _iso_hour(common.get("end"))
    return (start, end) if start and end else (None, None)


def output_dir_arg(args):
    """The --output-dir value among forwarded automats options (either form), or None.

    When it is repeated, the last one wins, as in the automats CLI that receives these options.
    """
    found = None
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--output-dir" and index + 1 < len(args):
            found = Path(args[index + 1])
            index += 1  # skip the value
        elif arg.startswith("--output-dir="):
            found = Path(arg.split("=", 1)[1])
        index += 1
    return found


def saved_run_recipe(folder):
    """The real-time recipe a previous run copied into `folder`, preferring the one named by the folder's tag."""
    named = folder / f"{folder.name}.yaml"
    if RT_TAG.fullmatch(folder.name.removeprefix("rt_rrfsv2_")) and named.is_file():
        return named
    copies = sorted(path for path in folder.glob("rt_rrfsv2_*.yaml")
                    if RT_TAG.fullmatch(path.stem.removeprefix("rt_rrfsv2_")))
    return copies[-1] if copies else None


def parse_dates(date_str):
    match = re.match(r"^(\d{10})-(\d{10})$", date_str)
    if not match:
        raise ValueError(f"Invalid date format '{date_str}'; expected YYYYMMDDHH-YYYYMMDDHH")
    start = datetime.strptime(match.group(1), "%Y%m%d%H").replace(tzinfo=timezone.utc)
    end = datetime.strptime(match.group(2), "%Y%m%d%H").replace(tzinfo=timezone.utc)
    if start >= end:
        raise ValueError("Start date must precede end date")
    return start, end


def usage(error_msg=None):
    if error_msg:
        print(f"Error: {error_msg}\n", file=sys.stderr)
    print(
        f"Usage: {Path(__file__).name} [YYYYMMDDHH-YYYYMMDDHH] [additional automats options...]\n"
        "\n"
        "Makes verification plots comparing real-time 'rrfsv2x' and 'rrfsv2b' against HRRR_OPS.\n"
        "If date range is omitted, defaults to MATS dynamic latest 30-day window from the database.\n"
        "Reuses recipes/baseline.yaml by overwriting its experiments section,\n"
        "and saves a temporary recipe under ./tmp/.\n"
        "\n"
        "Common options:\n"
        "  --output-dir DIR   Output directory (default: results/rt_rrfsv2_<tag>)\n"
        "  --plan             List planned figures without running browser\n"
        "  --metadata-only    Refresh metadata on cached figures locally\n"
        "  --slides-only, --slide-only  Build PowerPoint deck from existing PNGs\n"
        "  --update           Regenerate figures even if they already exist in output directory\n"
        "  --limit N          Generate at most N figures\n"
        "  --show-browser     Keep Chrome visible after CAC sign-in instead of minimizing it\n"
        "  -h, --help         Show this help message and exit",
        file=sys.stderr if error_msg else sys.stdout,
    )


def main(argv=None):
    if argv is None:
        argv = sys.argv[1:]

    date_str = None
    forward_args = []
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg in ("-h", "--help"):
            usage()
            return 0
        elif re.match(r"^\d{10}-\d{10}$", arg) and date_str is None:
            date_str = arg
        else:
            forward_args.append(arg)
        i += 1

    baseline_recipe = ROOT / "recipes" / "baseline.yaml"
    if not baseline_recipe.is_file():
        print(f"Error: Baseline recipe not found at {baseline_recipe}", file=sys.stderr)
        return 1
    with open(baseline_recipe, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f)

    start_iso = None
    end_iso = None

    if date_str:
        try:
            start_dt, end_dt = parse_dates(date_str)
            start_iso = start_dt.strftime("%Y-%m-%dT%H:00:00Z")
            end_iso = end_dt.strftime("%Y-%m-%dT%H:00:00Z")
            tag = f"{start_dt.strftime('%Y%m%d%H')}-{end_dt.strftime('%Y%m%d%H')}"
        except ValueError as e:
            usage(str(e))
            return 1
    elif any(arg in LOCAL_ONLY_OPTIONS for arg in forward_args):
        # Local-only modes never contact MATS: reuse the selected folder's tag and its own date settings
        # (explicit or MATS default). Dates are part of each figure's fingerprint, so cached figures only
        # match when they are unchanged. The folder is --output-dir if given, else the newest default one.
        folder = output_dir_arg(forward_args)
        if folder is None:
            existing = sorted((ROOT / "results").glob("rt_rrfsv2_??????????-??????????"))
            folder = existing[-1] if existing else None
        recipe_copy = saved_run_recipe(folder) if folder is not None else None
        if recipe_copy is not None:
            tag = recipe_copy.stem.removeprefix("rt_rrfsv2_")
            start_iso, end_iso = saved_run_dates(recipe_copy)
        elif folder is not None and RT_TAG.fullmatch(folder.name.removeprefix("rt_rrfsv2_")):
            tag = folder.name.removeprefix("rt_rrfsv2_")
        else:
            start_dt, end_dt = compute_default_dates()
            tag = f"{start_dt.strftime('%Y%m%d%H')}-{end_dt.strftime('%Y%m%d%H')}"
    else:
        # Discover the actual date range from the MATS database to name the output tag,
        # using the baseline recipe's MATS site and pacing settings.
        try:
            settings = recipe_settings(data)
            resolved = fetch_date_range(settings, "rrfsv2x", show_browser="--show-browser" in forward_args)
        except (ConfigError, RunError) as error:
            print(f"Error: {error}", file=sys.stderr)
            return 1
        if resolved is not None:
            tag = f"{resolved[0].strftime('%Y%m%d%H')}-{resolved[1].strftime('%Y%m%d%H')}"
        else:
            start_dt, end_dt = compute_default_dates()
            tag = f"{start_dt.strftime('%Y%m%d%H')}-{end_dt.strftime('%Y%m%d%H')}"

    # Overwrite experiments for real-time comparison
    data["experiments"] = [
        {"MATS name": "rrfsv2x", "color": "red"},
        {"MATS name": "rrfsv2b", "color": "blue"},
        {"MATS name": "HRRR_OPS", "color": "orange"},
    ]

    # Real-time runs should always disable pygraf slides
    if "pygraf slides" in data and isinstance(data["pygraf slides"], dict):
        data["pygraf slides"]["enable"] = False
    else:
        data["pygraf slides"] = {"enable": False}

    # Set start and end dates only when explicitly provided by the user;
    # otherwise leave unset so MATS automatically uses its dynamic latest 30-day window from the database.
    common = data.setdefault("common", {})
    if start_iso and end_iso:
        common["start"] = start_iso
        common["end"] = end_iso
    else:
        common.pop("start", None)
        common.pop("end", None)

    # Save temporary recipe under ./tmp
    tmp_dir = ROOT / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    tmp_recipe = tmp_dir / f"rt_rrfsv2_{tag}.yaml"
    with open(tmp_recipe, "w", encoding="utf-8") as f:
        yaml.dump(data, f, sort_keys=False)

    has_output_dir = any(arg == "--output-dir" or arg.startswith("--output-dir=") for arg in forward_args)
    if not has_output_dir:
        forward_args.extend(["--output-dir", str(ROOT / "results" / f"rt_rrfsv2_{tag}")])

    return automats_main([str(tmp_recipe)] + forward_args)


if __name__ == "__main__":
    sys.exit(main())
