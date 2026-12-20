import argparse
import os
import sys
from pathlib import Path

from curation_validation.core.decisions import DEFAULT_MODEL


def parse_args(args: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="curation-validation",
        description="Unified validation utility for ROR curation records",
    )

    parser.add_argument(
        "-c", "--csv",
        type=str,
        default=None,
        help="Path to CSV input file",
    )

    parser.add_argument(
        "-j", "--json-dir",
        type=str,
        default=None,
        help="Path to JSON records directory",
    )

    parser.add_argument(
        "-o", "--output-dir",
        type=Path,
        default=Path("."),
        help="Output directory for reports (default: current directory)",
    )

    parser.add_argument(
        "-d", "--data-dump",
        type=str,
        default=None,
        help="Path to data dump JSON/zip file (default: fetch from GitHub)",
    )

    parser.add_argument(
        "-u", "--geonames-user",
        type=str,
        default=None,
        help="GeoNames API username",
    )

    parser.add_argument(
        "--openai-api-key",
        type=str,
        default=None,
        help="OpenAI API key for Decisions API filtering (default: OPENAI_API_KEY env var)",
    )

    parser.add_argument(
        "--no-decisions",
        action="store_true",
        default=False,
        help="Run standalone without calling the OpenAI Decisions API (even if OPENAI_API_KEY is set)",
    )

    parser.add_argument(
        "--decisions-model",
        type=str,
        default=DEFAULT_MODEL,
        help=f"OpenAI Decisions API model (default: {DEFAULT_MODEL})",
    )

    parser.add_argument(
        "--decision-threshold",
        type=float,
        default=None,
        help="Probability threshold (0.0-1.0) for Decisions API filtering",
    )

    parser.add_argument(
        "--test",
        action="append",
        default=None,
        help="Validator(s) to run (repeatable). Default: all",
    )

    parsed = parser.parse_args(args)

    if parsed.csv is None and parsed.json_dir is None:
        parser.error("At least one of --csv or --json-dir is required")

    if parsed.no_decisions and parsed.openai_api_key:
        parser.error("Cannot combine --openai-api-key with --no-decisions")

    if parsed.decision_threshold is not None and not (0.0 <= parsed.decision_threshold <= 1.0):
        parser.error("--decision-threshold must be between 0.0 and 1.0")

    if parsed.test is None:
        parsed.test = ["all"]

    return parsed


def main() -> int:
    # Show progress as it happens when output is piped (e.g. GitHub Actions logs).
    sys.stdout.reconfigure(line_buffering=True)
    args = parse_args()

    csv_file = Path(args.csv) if args.csv else None
    json_dir = Path(args.json_dir) if args.json_dir else None

    if csv_file and not csv_file.exists():
        print(f"Error: CSV file not found: {csv_file}", file=sys.stderr)
        return 1

    if json_dir and not json_dir.exists():
        print(f"Error: JSON directory not found: {json_dir}", file=sys.stderr)
        return 1

    openai_api_key = (
        None
        if args.no_decisions
        else (args.openai_api_key or os.environ.get("OPENAI_API_KEY") or None)
    )

    from curation_validation.core.exceptions import DecisionsAPIError
    from curation_validation.validators import register_all_validators
    from curation_validation.runner import run_validators

    register_all_validators()

    try:
        return run_validators(
            csv_file=csv_file,
            json_dir=json_dir,
            output_dir=args.output_dir,
            data_dump_path=args.data_dump,
            geonames_user=args.geonames_user,
            tests=args.test,
            openai_api_key=openai_api_key,
            decisions_model=args.decisions_model,
            decision_threshold=args.decision_threshold,
        )
    except DecisionsAPIError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
