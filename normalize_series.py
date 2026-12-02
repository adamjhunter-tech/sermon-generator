#!/usr/bin/env python3
"""
normalize_series.py

Rewrite sermon-library series names to the canonical names in series_aliases.json.

Only the series field in data/*.json changes. Transcripts and every other field
are left as they are in the file. Lesson pages whose series banner or embedded
series would change are regenerated, and js/data.js is rebuilt the same way
the other library jobs rebuild it.

The workflow opens a review pull request on sermon-library, or commits to
main when push_to_main is set. This script does not commit or push.

  DATA_DIR=/path/to/sermon-library/data python normalize_series.py --dry-run
  DATA_DIR=/path/to/sermon-library/data python normalize_series.py
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

from format_transcript import rebuild_data_js
from generate_sermons import (
    canonical_series,
    lesson_page_path,
    load_series_aliases,
    render_lesson_page,
    write_lesson_page,
)


# The series field sits above the transcript in every library file. The value
# is replaced in the raw text so the transcript bytes are not rewritten.
_SERIES_VALUE = re.compile(r'"series"\s*:\s*(null|"(?:\\.|[^"\\])*")')


def replace_series_value(text: str, old: str, new: str) -> str:
    """Replace the series JSON value and nothing else."""
    transcript_at = text.find('"transcript"')
    end = transcript_at if transcript_at != -1 else len(text)
    match = _SERIES_VALUE.search(text, 0, end)
    if match is None:
        raise RuntimeError("series field was not found before the transcript")
    decoded = json.loads(match.group(1))
    if decoded != old:
        raise RuntimeError(
            f"series field {decoded!r} does not match the parsed value {old!r}"
        )
    new_raw = json.dumps(new, ensure_ascii=False)
    return text[: match.start(1)] + new_raw + text[match.end(1) :]


def _only_series_changed(before: dict, after: dict, new: str) -> str | None:
    if after.get("series") != new:
        return "series value was not updated"
    if set(before) != set(after):
        return "the set of fields changed"
    for key, value in before.items():
        if key == "series":
            continue
        if after.get(key) != value:
            return f"{key} changed"
    return None


def _publish(lines: list[str]) -> None:
    text = "\n".join(lines).rstrip() + "\n"
    print(text, end="")
    summary = os.environ.get("GITHUB_STEP_SUMMARY", "")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(text)
    report = os.environ.get("SERIES_REPORT", "")
    if report:
        dest = Path(report)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(text)


def _summary(aliases, counts: dict[str, int], pages: int | None, rebuilt: bool) -> list[str]:
    total = sum(counts.values())
    lines = [
        "## Normalize series names",
        "",
        "Rewrote the `series` field only. Transcripts and other fields were left unchanged.",
        "",
    ]
    for old, new in aliases.entries:
        lines.append(f"- {old} -> {new}: {counts.get(old, 0)}")
    lines.extend(["", f"total lessons: {total}"])
    if pages is not None:
        lines.append(f"lesson pages rewritten: {pages}")
    if rebuilt:
        lines.append("Rebuilt `js/data.js`. Transcript text is not in the catalog.")
    return lines


def _load(data_dir: Path) -> list[tuple[Path, str, dict]]:
    loaded = []
    if not data_dir.exists():
        return loaded
    for path in sorted(data_dir.glob("*.json")):
        raw = path.read_bytes()
        try:
            text = raw.decode("utf-8")
            lesson = json.loads(text)
        except Exception as exc:
            print(f"WARNING: skipping {path.name}: {exc}", file=sys.stderr)
            continue
        if not isinstance(lesson, dict):
            print(f"WARNING: skipping {path.name}: not an object", file=sys.stderr)
            continue
        loaded.append((path, text, lesson))
    return loaded


def run(data_dir: Path, dry_run: bool) -> int:
    aliases = load_series_aliases()
    loaded = _load(data_dir)
    counts = {old: 0 for old, _new in aliases.entries}
    planned: list[tuple[Path, str, dict, str, str]] = []
    problems: list[str] = []

    for path, text, lesson in loaded:
        old = lesson.get("series")
        new = canonical_series(old, aliases)
        if new == old:
            continue
        map_name = aliases.matched_name(old)
        if map_name is None or map_name not in counts:
            problems.append(f"{path.name}: {old!r} matched no alias entry")
            continue
        try:
            updated_text = replace_series_value(text, old, new)
            updated = json.loads(updated_text)
        except Exception as exc:
            problems.append(f"{path.name}: {exc}")
            continue
        if not isinstance(updated, dict):
            problems.append(f"{path.name}: rewritten JSON is not an object")
            continue
        reason = _only_series_changed(lesson, updated, new)
        if reason:
            problems.append(f"{path.name}: {reason}")
            continue
        counts[map_name] += 1
        planned.append((path, updated_text, updated, old, new))

    if problems:
        for line in problems:
            print(f"ERROR: {line}", file=sys.stderr)
        _publish(_summary(aliases, counts, None, False) + ["", f"errors: {len(problems)}"])
        return 1

    touched = {new for _path, _text, _lesson, _old, new in planned}
    changed_ids = set()
    records = []
    updated_by_path = {path: (text, lesson) for path, text, lesson, _old, _new in planned}
    for path, _text, lesson in loaded:
        if path in updated_by_path:
            _updated_text, lesson = updated_by_path[path]
            lesson_id = lesson.get("id")
            if isinstance(lesson_id, str) and lesson_id:
                changed_ids.add(lesson_id)
        records.append(lesson)

    page_jobs = []
    for lesson in records:
        lesson_id = lesson.get("id")
        if not isinstance(lesson_id, str) or not lesson_id:
            continue
        series = lesson.get("series")
        if lesson_id not in changed_ids and series not in touched:
            continue
        html = render_lesson_page(lesson, records)
        page = lesson_page_path(data_dir, lesson_id)
        if page.exists():
            if page.read_text(encoding="utf-8") == html:
                continue
        elif lesson_id not in changed_ids:
            continue
        page_jobs.append((lesson, html))

    if dry_run:
        print(
            f"{len(loaded)} lesson file(s); {len(planned)} series field(s) would change; "
            f"{len(page_jobs)} lesson page(s) would be rewritten."
        )
        _publish(_summary(aliases, counts, len(page_jobs), False))
        print("Dry run: no files written.")
        return 0

    for path, updated_text, _lesson, old, new in planned:
        path.write_bytes(updated_text.encode("utf-8"))
        print(f"  {old} -> {new}: {path.name}")

    for lesson, _html in page_jobs:
        write_lesson_page(lesson, data_dir, overwrite=True, records=records)

    rebuilt = False
    if planned:
        rebuild_data_js(data_dir)
        rebuilt = True

    _publish(_summary(aliases, counts, len(page_jobs), rebuilt))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Rewrite sermon series names to the canonical aliases")
    parser.add_argument("--data-dir", default=os.environ.get("DATA_DIR", "data"), help="Path to sermon-library/data")
    parser.add_argument("--dry-run", action="store_true", help="Print counts and write nothing")
    args = parser.parse_args(argv)
    return run(Path(args.data_dir), args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
