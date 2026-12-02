#!/usr/bin/env python3
"""
backfill_transcripts.py

Format existing sermon-library transcripts, newest date first.

The weekly generator formats a sermon before its JSON file is written. This
script does the same for records that do not yet have a `formatted` marker.
It rewrites those JSON files, regenerates their lesson pages, and rebuilds
js/data.js. It does not commit or push. The workflow either opens a review
pull request on sermon-library or, when push_to_main is set, commits to main.

`limit` is how many records to format successfully. A record that fails
validation or errors is logged and not tried again in this run, and the walk
continues until that many successes or the queue is exhausted.

  # Show the next 10 records. No API call and no writes.
  DATA_DIR=/path/to/sermon-library/data python backfill_transcripts.py --dry-run

  # Format up to 10 records. Requires ANTHROPIC_API_KEY.
  DATA_DIR=/path/to/sermon-library/data python backfill_transcripts.py --limit 10
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from format_transcript import (
    AnthropicClient,
    FormatRejected,
    api_key,
    format_lesson_record,
    has_existing_structure,
    is_formatted,
    newest_first_key,
    rebuild_data_js,
    source_transcript,
)
from generate_sermons import _load_records, write_lesson_page


def load_lesson_files(data_dir: Path) -> list[tuple[Path, dict]]:
    loaded = []
    if not data_dir.exists():
        return loaded
    for path in sorted(data_dir.glob("*.json")):
        try:
            lesson = json.loads(path.read_text())
        except Exception as exc:
            print(f"WARNING: skipping {path.name}: {exc}", file=sys.stderr)
            continue
        if isinstance(lesson, dict):
            loaded.append((path, lesson))
    return loaded


def select_pending(loaded: list[tuple[Path, dict]], limit: int) -> list[tuple[Path, dict]]:
    """Unformatted records, newest YYYY-MM-DD first. Other dates last."""
    pending = [(path, lesson) for path, lesson in loaded if not is_formatted(lesson)]
    pending.sort(key=lambda item: newest_first_key(item[1]))
    if limit < 0:
        return []
    return pending[:limit]


def _mode(lesson: dict) -> str:
    if has_existing_structure(source_transcript(lesson)):
        return "keep existing headers"
    return "add paragraphs and outline headers"


def _write_report(path: str, lines: list[str]) -> None:
    if not path:
        return
    dest = Path(path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text("\n".join(lines).rstrip() + "\n")


def _lesson_label(path: Path, lesson: dict) -> str:
    lesson_id = lesson.get("id")
    if isinstance(lesson_id, str) and lesson_id.strip():
        return lesson_id
    return path.stem


def _count_unformatted(data_dir: Path) -> int:
    return sum(1 for _, lesson in load_lesson_files(data_dir) if not is_formatted(lesson))


def _publish_counts(formatted: list[str], skipped: list[tuple[str, str]], failed: list[tuple[str, str]], remaining: int) -> None:
    """Print the batch counts and append them to the Actions job summary."""
    lines = [
        "## Backfill transcript formatting",
        "",
        f"- formatted: {len(formatted)}",
        f"- skipped: {len(skipped)}",
        f"- failed: {len(failed)}",
        f"- remaining unformatted: {remaining}",
    ]
    if skipped:
        lines.extend(["", "### Skipped", ""])
        lines.extend(f"- `{label}`: {reason}" for label, reason in skipped)
    if failed:
        lines.extend(["", "### Failed", ""])
        lines.extend(f"- `{label}`: {reason}" for label, reason in failed)
    text = "\n".join(lines).rstrip() + "\n"
    print(text, end="")
    summary = os.environ.get("GITHUB_STEP_SUMMARY", "")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(text)


def run(data_dir: Path, limit: int, dry_run: bool) -> int:
    loaded = load_lesson_files(data_dir)
    pending = select_pending(loaded, len(loaded))
    print(f"{len(loaded)} lesson file(s); {len(pending)} unformatted")
    preview = pending[:limit]
    if not preview:
        print("No unformatted records to process.")
        _publish_counts([], [], [], 0)
        _write_report(os.environ.get("FORMAT_REPORT", ""), ["No unformatted records to process."])
        return 0

    print(
        f"{'Would process' if dry_run else 'Will format'} up to {limit} record(s), newest first. "
        "A record that fails is skipped for the rest of this run."
    )
    for _, lesson in preview:
        date = lesson.get("date") if isinstance(lesson.get("date"), str) else ""
        print(f"PENDING\t{date or '-'}\t{lesson.get('id')}\t{_mode(lesson)}")

    if dry_run:
        print("Dry run: no API calls and no files written.")
        return 0

    if not api_key():
        print(
            "ERROR: ANTHROPIC_API_KEY is not set. The backfill needs it. "
            "The weekly generator skips formatting when the key is missing; this job does not.",
            file=sys.stderr,
        )
        return 1

    client = AnthropicClient()
    written: list[str] = []
    skipped: list[tuple[str, str]] = []
    failed: list[tuple[str, str]] = []
    attempted: set[str] = set()
    report = [
        "## Summary",
        "",
        "Formatted sermon transcripts with Claude Haiku. The model returned edit positions only. "
        "Python applied them to the original wording and left a record unchanged when the retained "
        "words would not have matched.",
        "",
        "`transcript` is the cleaned markdown. `transcript_raw` is the untouched original. "
        "`formatted` records the model so a later run skips the record.",
        "",
        "## Records",
        "",
    ]
    for path, lesson in pending:
        if len(written) >= limit:
            break
        label = _lesson_label(path, lesson)
        if label in attempted:
            continue
        attempted.add(label)
        mode = _mode(lesson)
        try:
            updated = format_lesson_record(lesson, client=client, reraise=True)
        except FormatRejected as exc:
            reason = str(exc)
            skipped.append((label, reason))
            print(f"SKIP\t{label}\t{reason}", file=sys.stderr)
            continue
        except Exception as exc:
            reason = str(exc)
            failed.append((label, reason))
            print(f"FAIL\t{label}\t{reason}", file=sys.stderr)
            continue
        if updated is lesson or not is_formatted(updated):
            reason = "transcript was left unchanged"
            skipped.append((label, reason))
            print(f"SKIP\t{label}\t{reason}", file=sys.stderr)
            continue
        path.write_text(json.dumps(updated, indent=2, ensure_ascii=False) + "\n")
        written.append(label)
        date = updated.get("date") if isinstance(updated.get("date"), str) else "no date"
        report.append(f"- `{label}` ({date}) — {mode}")
        print(f"  wrote {path}")

    page_records = _load_records(data_dir) if written else []
    for lesson_id in written:
        lesson = next((record for record in page_records if record.get("id") == lesson_id), None)
        if lesson is None:
            reason = "JSON was written but the lesson could not be reloaded"
            failed.append((lesson_id, reason))
            print(f"FAIL\t{lesson_id}\t{reason}", file=sys.stderr)
            continue
        try:
            write_lesson_page(lesson, data_dir, overwrite=True, records=page_records)
        except Exception as exc:
            reason = f"lesson page: {exc}"
            failed.append((lesson_id, reason))
            print(f"FAIL\t{lesson_id}\t{reason}", file=sys.stderr)
    catalog_count = rebuild_data_js(data_dir) if written else None

    remaining = _count_unformatted(data_dir)
    _publish_counts(written, skipped, failed, remaining)
    if catalog_count is not None:
        report.extend(["", f"Rebuilt `js/data.js` with {catalog_count} lessons. Transcript text is not in the catalog.", ""])
    if skipped or failed:
        report.extend(["", "## Left unchanged this run", ""])
        report.extend(f"- `{label}` (skipped): {reason}" for label, reason in skipped)
        report.extend(f"- `{label}` (failed): {reason}" for label, reason in failed)
    report.extend([
        "",
        f"formatted: {len(written)}",
        f"skipped: {len(skipped)}",
        f"failed: {len(failed)}",
        f"remaining unformatted: {remaining}",
        "",
    ])
    _write_report(os.environ.get("FORMAT_REPORT", ""), report)
    if not written and (skipped or failed):
        print(
            f"ERROR: formatted 0 record(s); skipped {len(skipped)}; failed {len(failed)}.",
            file=sys.stderr,
        )
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Format unformatted sermon-library transcripts")
    parser.add_argument("--data-dir", default=os.environ.get("DATA_DIR", "data"), help="Path to sermon-library/data")
    parser.add_argument("--limit", type=int, default=10, help="Max unformatted records to process (default 10)")
    parser.add_argument("--dry-run", action="store_true", help="List the records that would be formatted")
    args = parser.parse_args(argv)
    if args.limit < 0:
        print("ERROR: --limit must be zero or greater", file=sys.stderr)
        return 2
    return run(Path(args.data_dir), args.limit, args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
