#!/usr/bin/env python3
"""
backfill_transcripts.py

Format existing sermon-library transcripts, newest date first.

The weekly generator formats a sermon before its JSON file is written. This
script does the same for records that do not yet have a `formatted` marker.
It rewrites those JSON files, regenerates their lesson pages, and rebuilds
js/data.js. It does not commit or push. The workflow opens a review pull
request on sermon-library.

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
    api_key,
    has_existing_structure,
    is_formatted,
    newest_first_key,
    rebuild_data_js,
    source_transcript,
    format_lesson_record,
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


def run(data_dir: Path, limit: int, dry_run: bool) -> int:
    loaded = load_lesson_files(data_dir)
    selected = select_pending(loaded, limit)
    print(f"{len(loaded)} lesson file(s); {sum(1 for _, lesson in loaded if not is_formatted(lesson))} unformatted")
    if not selected:
        print("No unformatted records to process.")
        _write_report(os.environ.get("FORMAT_REPORT", ""), ["No unformatted records to process."])
        return 0

    print(f"{'Would process' if dry_run else 'Will process'} {len(selected)} record(s), newest first:")
    for _, lesson in selected:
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
    failed: list[str] = []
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
    for path, lesson in selected:
        label = lesson.get("id") or path.stem
        mode = _mode(lesson)
        updated = format_lesson_record(lesson, client=client)
        if updated is lesson or not is_formatted(updated):
            failed.append(label)
            continue
        path.write_text(json.dumps(updated, indent=2, ensure_ascii=False) + "\n")
        written.append(label)
        date = updated.get("date") if isinstance(updated.get("date"), str) else "no date"
        report.append(f"- `{label}` ({date}) — {mode}")
        print(f"  wrote {path}")

    if not written:
        print(
            f"ERROR: {len(failed)} record(s) failed and nothing was written: {', '.join(failed)}",
            file=sys.stderr,
        )
        return 1

    records = _load_records(data_dir)
    for lesson_id in written:
        lesson = next((record for record in records if record.get("id") == lesson_id), None)
        if lesson is None:
            print(f"ERROR: {lesson_id} was written but could not be reloaded for its lesson page", file=sys.stderr)
            return 1
        write_lesson_page(lesson, data_dir, overwrite=True, records=records)
    count = rebuild_data_js(data_dir)

    if failed:
        report.extend(["", "## Left unchanged", ""])
        report.extend(f"- `{label}`" for label in failed)
        print(
            f"WARNING: {len(failed)} record(s) were left unchanged and will be tried again: {', '.join(failed)}",
            file=sys.stderr,
        )
    report.extend(["", f"Rebuilt `js/data.js` with {count} lessons. Transcript text is not in the catalog.", ""])
    _write_report(os.environ.get("FORMAT_REPORT", ""), report)
    print(f"Done. Formatted {len(written)} record(s).")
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
