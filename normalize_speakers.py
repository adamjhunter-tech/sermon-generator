#!/usr/bin/env python3
"""
normalize_speakers.py

Rewrite sermon-library speaker names to the canonical names in speaker_aliases.json.

Only the speaker field in data/*.json changes. The lesson page header and the
speaker inside window.LESSON_DATA change with it. js/data.js is rebuilt the
same way the other library jobs rebuild it, which is what the homepage speaker
dropdown reads. Titles, transcripts, and every other field stay as they are.

Matching is the exact speaker string. A name that is not in the map is left
alone, including "Unknown Speaker" and "Rev. Morris McDonald, D.D.".

The workflow opens a review pull request on sermon-library, or commits to
main when push_to_main is set. This script does not commit or push. A dry
run is the default of the workflow and writes nothing.

  DATA_DIR=/path/to/sermon-library/data python normalize_speakers.py --dry-run
  DATA_DIR=/path/to/sermon-library/data python normalize_speakers.py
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
    _html_escape,
    canonical_speaker,
    ensure_lesson_apple_touch_icon,
    lesson_page_path,
    load_speaker_aliases,
)


# The speaker field sits above the transcript. The value is replaced in the
# raw text so the transcript bytes are not rewritten. The colon keeps this
# from matching class="transcript" in a lesson page.
_SPEAKER_VALUE = re.compile(r'"speaker"\s*:\s*("(?:\\.|[^"\\])*")')
_TRANSCRIPT_KEY = '"transcript":'


def replace_speaker_value(text: str, old: str, new: str) -> str:
    """Replace the speaker JSON value and nothing else."""
    transcript_at = text.find(_TRANSCRIPT_KEY)
    end = transcript_at if transcript_at != -1 else len(text)
    match = _SPEAKER_VALUE.search(text, 0, end)
    if match is None:
        raise RuntimeError("speaker field was not found before the transcript")
    decoded = json.loads(match.group(1))
    if decoded != old:
        raise RuntimeError(
            f"speaker field {decoded!r} does not match the parsed value {old!r}"
        )
    new_raw = json.dumps(new, ensure_ascii=False)
    return text[: match.start(1)] + new_raw + text[match.end(1) :]


def patch_speaker_html(html: str, old: str, new: str) -> str:
    """Rewrite the visible header speaker and the embedded LESSON_DATA speaker."""
    old_span = f"<span>&#128100; {_html_escape(old)}</span>"
    new_span = f"<span>&#128100; {_html_escape(new)}</span>"
    found = html.count(old_span)
    if found != 1:
        raise RuntimeError(f"header speaker span found {found} times")
    html = html.replace(old_span, new_span, 1)
    return replace_speaker_value(html, old, new)


def _only_speaker_changed(before: dict, after: dict, new: str) -> str | None:
    if after.get("speaker") != new:
        return "speaker value was not updated"
    if set(before) != set(after):
        return "the set of fields changed"
    for key, value in before.items():
        if key == "speaker":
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
    report = os.environ.get("SPEAKER_REPORT", "")
    if report:
        dest = Path(report)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(text)


def _speaker_name(lesson: dict) -> str:
    speaker = lesson.get("speaker")
    return speaker if isinstance(speaker, str) else ""


def _summary(
    aliases,
    counts: dict[str, int],
    before_counts: dict[str, int],
    after_counts: dict[str, int],
    data_files: list[str],
    page_files: list[str] | None,
    rebuilt: bool,
) -> list[str]:
    lines = [
        "## Normalize speakers",
        "",
        "Rewrote the `speaker` field, the lesson-page header, and the speaker",
        "inside `window.LESSON_DATA`. Titles, transcripts, and other fields were left unchanged.",
        "The homepage dropdown reads `js/data.js`, which is rebuilt from these records.",
        "",
        f"Distinct speakers: {len(before_counts)} -> {len(after_counts)}",
        "",
        "Per variant:",
        "",
    ]
    for old, new in aliases.entries:
        lines.append(f"- {old} -> {new}: {counts.get(old, 0)}")
    lines.extend(["", "Final speakers:", ""])
    ordered = sorted(after_counts.items(), key=lambda item: (-item[1], item[0].casefold()))
    for name, count in ordered:
        label = name if name else "(blank)"
        lines.append(f"- {label}: {count}")
    lines.extend(["", f"Data files that would change: {len(data_files)}"])
    if data_files:
        lines.append("")
        lines.extend(f"- data/{name}" for name in data_files)
    if page_files is not None:
        lines.extend(["", f"Lesson pages that would change: {len(page_files)}"])
        if page_files:
            lines.append("")
            lines.extend(f"- lesson/{name}" for name in page_files)
    if rebuilt:
        lines.append("Rebuilt `js/data.js`. Transcript text is not in the catalog.")
    elif data_files:
        lines.append("`js/data.js` would be rebuilt. Transcript text is not in the catalog.")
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


def _counts(lessons: list[dict]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for lesson in lessons:
        name = _speaker_name(lesson)
        counts[name] = counts.get(name, 0) + 1
    return counts


def run(data_dir: Path, dry_run: bool) -> int:
    aliases = load_speaker_aliases()
    loaded = _load(data_dir)
    counts = {old: 0 for old, _new in aliases.entries}
    before_counts = _counts([lesson for _path, _text, lesson in loaded])
    planned: list[tuple[Path, str, dict, str, str]] = []
    problems: list[str] = []

    for path, text, lesson in loaded:
        old = lesson.get("speaker")
        new = canonical_speaker(old, aliases)
        if new == old:
            continue
        map_name = aliases.matched_name(old)
        if map_name is None or map_name not in counts:
            problems.append(f"{path.name}: {old!r} matched no speaker alias")
            continue
        try:
            updated_text = replace_speaker_value(text, old, new)
            updated = json.loads(updated_text)
        except Exception as exc:
            problems.append(f"{path.name}: {exc}")
            continue
        if not isinstance(updated, dict):
            problems.append(f"{path.name}: rewritten JSON is not an object")
            continue
        reason = _only_speaker_changed(lesson, updated, new)
        if reason:
            problems.append(f"{path.name}: {reason}")
            continue
        counts[map_name] += 1
        planned.append((path, updated_text, updated, old, new))

    if problems:
        for line in problems:
            print(f"ERROR: {line}", file=sys.stderr)
        after = dict(before_counts)
        _publish(_summary(aliases, counts, before_counts, after, [path.name for path, *_rest in planned], None, False) + ["", f"errors: {len(problems)}"])
        return 1

    updated_by_path = {path: lesson for path, _text, lesson, _old, _new in planned}
    after_lessons = []
    for path, _text, lesson in loaded:
        after_lessons.append(updated_by_path.get(path, lesson))
    after_counts = _counts(after_lessons)

    page_jobs = []
    for path, _text, updated, old, new in planned:
        lesson_id = updated.get("id")
        if not isinstance(lesson_id, str) or not lesson_id:
            continue
        page = lesson_page_path(data_dir, lesson_id)
        if not page.exists():
            continue
        try:
            html = page.read_text(encoding="utf-8")
            patched = patch_speaker_html(html, old, new)
        except Exception as exc:
            problems.append(f"{page.name}: {exc}")
            continue
        if patched == html:
            problems.append(f"{page.name}: speaker did not change")
            continue
        patched = ensure_lesson_apple_touch_icon(patched)
        page_jobs.append((page, patched, old, new))

    data_files = [path.name for path, *_rest in planned]
    page_files = [page.name for page, *_rest in page_jobs]

    if problems:
        for line in problems:
            print(f"ERROR: {line}", file=sys.stderr)
        _publish(_summary(aliases, counts, before_counts, after_counts, data_files, None, False) + ["", f"errors: {len(problems)}"])
        return 1

    if dry_run:
        print(
            f"{len(loaded)} lesson file(s); {len(planned)} speaker field(s) would change; "
            f"{len(page_jobs)} lesson page(s) would be rewritten."
        )
        for old, new in aliases.entries:
            print(f"  {old} -> {new}: {counts.get(old, 0)}")
        for name in data_files:
            print(f"  would update data/{name}")
        for name in page_files:
            print(f"  would update lesson/{name}")
        if data_files:
            print("  would rebuild js/data.js")
        _publish(_summary(aliases, counts, before_counts, after_counts, data_files, page_files, False))
        print("Dry run: no files written.")
        return 0

    for path, updated_text, _lesson, old, new in planned:
        path.write_bytes(updated_text.encode("utf-8"))
        print(f"  {old} -> {new}: {path.name}")

    for page, patched, _old, _new in page_jobs:
        page.write_text(patched, encoding="utf-8")
        print(f"  wrote {page}")

    rebuilt = False
    if planned:
        rebuild_data_js(data_dir)
        rebuilt = True

    _publish(_summary(aliases, counts, before_counts, after_counts, data_files, page_files, rebuilt))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Rewrite sermon speaker names to the canonical aliases")
    parser.add_argument("--data-dir", default=os.environ.get("DATA_DIR", "data"), help="Path to sermon-library/data")
    parser.add_argument("--dry-run", action="store_true", help="Print counts and write nothing")
    args = parser.parse_args(argv)
    return run(Path(args.data_dir), args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
