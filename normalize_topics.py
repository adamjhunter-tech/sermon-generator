#!/usr/bin/env python3
"""
normalize_topics.py

Rewrite sermon-library topic tags and citation book names.

tags[].tag is mapped through topic_aliases.json. A Bible-book or chapter tag
in that map is removed. Two tags that land on the same name become one tag.
scripture_references[].reference and outline[].scripture change only in the
book-name prefix. "Psalm 23" stays "Psalm 23". Titles, series, summaries, and
transcripts are not rewritten.

Lesson pages are patched only where that topic or scripture text appears: the
visible tag list, and the tags, scripture references, and outline inside the
embedded lesson JSON. js/data.js is rebuilt the same way the other library
jobs rebuild it.

The workflow opens a review pull request on sermon-library, or commits to
main when push_to_main is set. This script does not commit or push. A dry
run is the default of the workflow and writes nothing.

  DATA_DIR=/path/to/sermon-library/data python normalize_topics.py --dry-run
  DATA_DIR=/path/to/sermon-library/data python normalize_topics.py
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
    CANONICAL_BIBLE_BOOKS,
    _tag_html,
    apply_topic_and_book_aliases,
    canonical_book_name,
    ensure_lesson_apple_touch_icon,
    lesson_page_path,
    topic_pattern_kind,
)

# The homepage list still treats Psalm and Song of Songs as their own books.
# The count before this cleanup uses that list. The count after uses the
# canonical 66, with Psalm grouped under Psalms.
_LEGACY_BIBLE_BOOKS = []
for _book in CANONICAL_BIBLE_BOOKS:
    _LEGACY_BIBLE_BOOKS.append(_book)
    if _book == "Psalms":
        _LEGACY_BIBLE_BOOKS.append("Psalm")
    elif _book == "Song of Solomon":
        _LEGACY_BIBLE_BOOKS.append("Song of Songs")

_CATALOG_FIELDS = ("tags", "scripture_references", "outline")
_TAG_LIST = re.compile(
    r'<div class="tag-list" style="margin-top:\.5rem">.*?</div>',
    re.DOTALL,
)
_LESSON_DATA = "window.LESSON_DATA = "


def _dumps_embedded(value) -> str:
    """JSON for a value nested under a 2-space top-level key."""
    return json.dumps(value, indent=2, ensure_ascii=False).replace("\n", "\n  ")


def _json_value_end(text: str, start: int) -> int:
    """Index just past the array or object that begins at start."""
    if text[start] not in "[{":
        raise RuntimeError("expected a JSON array or object")
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char in "[{":
            depth += 1
        elif char in "]}":
            depth -= 1
            if depth == 0:
                return index + 1
    raise RuntimeError("unterminated JSON value")


def _field_span(text: str, key: str) -> tuple[int, int]:
    marker = f'\n  "{key}": '
    found = text.find(marker)
    if found < 0:
        raise RuntimeError(f"{key} field was not found")
    start = found + len(marker)
    return start, _json_value_end(text, start)


def rewrite_lesson_text(text: str, before: dict, after: dict) -> str:
    """Replace tags, scripture references, and outline. Every other byte stays."""
    spans = []
    for key in _CATALOG_FIELDS:
        if before.get(key) == after.get(key):
            continue
        if key not in after:
            continue
        start, end = _field_span(text, key)
        spans.append((start, end, _dumps_embedded(after[key])))
    for start, end, raw in sorted(spans, reverse=True):
        text = text[:start] + raw + text[end:]
    return text


def _only_catalog_fields_changed(before: dict, after: dict) -> str | None:
    if set(before) != set(after):
        return "the set of fields changed"
    for key, value in before.items():
        if key in _CATALOG_FIELDS:
            continue
        if after.get(key) != value:
            return f"{key} changed"
    for key in _CATALOG_FIELDS:
        if key in after and not isinstance(after.get(key), type(before.get(key))):
            if before.get(key) is None and after.get(key) is None:
                continue
            return f"{key} changed type"
    return None


def _legacy_book_order(ref: str) -> int:
    name = re.sub(r"\s+\d.*$", "", ref or "").strip().lower()
    for index, book in enumerate(_LEGACY_BIBLE_BOOKS):
        folded = book.lower()
        if name.startswith(folded) or folded.startswith(name):
            return index
    return 999


def _tag_names(lesson: dict) -> list[str]:
    names = []
    for item in lesson.get("tags") or []:
        if isinstance(item, dict) and isinstance(item.get("tag"), str):
            names.append(item["tag"])
        elif isinstance(item, str):
            names.append(item)
    return names


def _reference_names(lesson: dict) -> list[str]:
    names = []
    for item in lesson.get("scripture_references") or []:
        if isinstance(item, dict) and isinstance(item.get("reference"), str):
            names.append(item["reference"])
        elif isinstance(item, str):
            names.append(item)
    return names


def _is_bible_book_topic(tag: str) -> bool:
    """A tag that is a Bible book or a chapter label, not a topical use of the word.

    "Philippians" and "Psalm 12" are book labels. "Lament", "Psalmody", and
    "John Calvin" are not, even though the old starts-with check treated them
    as Lamentations, Psalms, and John.
    """
    extracted = _extracted_book(tag)
    book = canonical_book_name(extracted)
    if book not in CANONICAL_BIBLE_BOOKS:
        return False
    if extracted.casefold() == book.casefold() or tag.casefold() == book.casefold():
        return True
    rest = tag[len(extracted):]
    return bool(extracted) and bool(re.match(r"[:\s]\d", rest))


def topic_dropdown_labels(lessons: list[dict], *, casefold: bool, legacy_books: bool) -> list[str]:
    """Homepage topic options: tags on 5 or more lessons, Bible books left out.

    legacy_books=True matches today's dropdown, which uses a starts-with check.
    legacy_books=False is the updated dropdown: case folding optional, and only
    a real book or chapter label is removed.
    """
    def excluded(tag: str) -> bool:
        if legacy_books:
            return _legacy_book_order(tag) != 999
        return _is_bible_book_topic(tag)

    if not casefold:
        counts: dict[str, int] = {}
        for lesson in lessons:
            seen = set()
            for tag in _tag_names(lesson):
                if tag in seen or excluded(tag):
                    continue
                seen.add(tag)
                counts[tag] = counts.get(tag, 0) + 1
        labels = [tag for tag, count in counts.items() if count >= 5]
        labels.sort(key=lambda tag: tag.casefold())
        return labels

    grouped: dict[str, dict] = {}
    for lesson in lessons:
        seen = set()
        for tag in _tag_names(lesson):
            key = tag.casefold()
            if key in seen or excluded(tag):
                continue
            seen.add(key)
            entry = grouped.setdefault(key, {"n": 0, "labels": {}})
            entry["n"] += 1
            entry["labels"][tag] = entry["labels"].get(tag, 0) + 1
    labels = []
    for entry in grouped.values():
        if entry["n"] < 5:
            continue
        labels.append(_preferred_label(entry["labels"]))
    labels.sort(key=lambda tag: tag.casefold())
    return labels


def _preferred_label(labels: dict[str, int]) -> str:
    """Most common capitalized spelling, so Sanctification wins over sanctification."""
    titled = [label for label in labels if label[:1].isupper()]
    pool = titled or list(labels)
    pool.sort(key=lambda label: (-labels[label], label.casefold()))
    return pool[0]


def _extracted_book(reference: str) -> str:
    return re.sub(r"[:\s]\d.*$", "", reference).strip()


def book_dropdown_values(lessons: list[dict], *, canonical: bool) -> list[str]:
    """Homepage book options.

    canonical=False is the current dropdown: every extracted string the old
    matcher accepts, so Psalm and 1 Cor each get their own row.
    canonical=True groups those onto the 66 book names. Confessions are out.
    """
    if not canonical:
        found = set()
        for lesson in lessons:
            for reference in _reference_names(lesson):
                book = _extracted_book(reference)
                if book and _legacy_book_order(book) != 999:
                    found.add(book)
        return sorted(found, key=lambda name: (_legacy_book_order(name), name.casefold()))

    order = {name: index for index, name in enumerate(CANONICAL_BIBLE_BOOKS)}
    found = set()
    for lesson in lessons:
        for reference in _reference_names(lesson):
            book = canonical_book_name(_extracted_book(reference))
            if book in order:
                found.add(book)
    return sorted(found, key=lambda name: order[name])


def distinct_topics(lessons: list[dict]) -> set[str]:
    return {tag for lesson in lessons for tag in _tag_names(lesson)}


def patch_lesson_html(html: str) -> str:
    """Rewrite the visible tags and the embedded tags, references, and outline.

    The embedded title, series, summary, and transcript stay byte for byte
    unless a tag or citation change is the only difference inside that JSON.
    """
    marker_at = html.find(_LESSON_DATA)
    if marker_at < 0:
        raise RuntimeError("embedded lesson JSON was not found")
    start = marker_at + len(_LESSON_DATA)
    end = html.find(";\n</script>", start)
    if end < 0:
        raise RuntimeError("embedded lesson JSON did not end at </script>")
    payload = json.loads(html[start:end])
    if not isinstance(payload, dict):
        raise RuntimeError("embedded lesson JSON is not an object")
    before = json.loads(html[start:end])
    apply_topic_and_book_aliases(payload)
    reason = _only_catalog_fields_changed(before, payload)
    if reason:
        raise RuntimeError(reason)
    updated = json.dumps(payload, ensure_ascii=False)
    html = html[:start] + updated + html[end:]
    if payload.get("tags") == before.get("tags"):
        return html
    match = _TAG_LIST.search(html)
    if match is None:
        raise RuntimeError("visible topic list was not found")
    return html[: match.start()] + _tag_html(payload.get("tags")) + html[match.end() :]


def _publish(lines: list[str]) -> None:
    text = "\n".join(lines).rstrip() + "\n"
    print(text, end="")
    summary = os.environ.get("GITHUB_STEP_SUMMARY", "")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(text)
    report = os.environ.get("TOPIC_REPORT", "")
    if report:
        dest = Path(report)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(text)


def _summary(
    before_lessons: list[dict],
    after_lessons: list[dict],
    files_changed: int,
    pages: int | None,
    rebuilt: bool,
) -> list[str]:
    before_topics = distinct_topics(before_lessons)
    after_topics = distinct_topics(after_lessons)
    before_dropdown = topic_dropdown_labels(before_lessons, casefold=False, legacy_books=True)
    after_dropdown = topic_dropdown_labels(after_lessons, casefold=False, legacy_books=False)
    after_folded = topic_dropdown_labels(after_lessons, casefold=True, legacy_books=False)
    before_books = book_dropdown_values(before_lessons, canonical=False)
    after_books = book_dropdown_values(after_lessons, canonical=True)
    lines = [
        "## Normalize topics and Bible books",
        "",
        "Rewrote `tags[].tag` and the book-name prefix of scripture citations.",
        "Titles, series, summaries, and transcripts were left unchanged.",
        "`Psalm 23` stays `Psalm 23`; the book filter groups it under Psalms.",
        "",
        f"Distinct topic strings: {len(before_topics)} -> {len(after_topics)}",
        f"Homepage topic dropdown (5+ lessons): {len(before_dropdown)} -> {len(after_dropdown)}",
        f"Homepage topic dropdown after case folding: {len(after_folded)}",
        f"Homepage book dropdown: {len(before_books)} -> {len(after_books)}",
        "",
        "Book dropdown values after:",
        "",
    ]
    for book in after_books:
        lines.append(f"- {book}")
    lines.extend(["", f"Data files that would change: {files_changed}"])
    if pages is not None:
        lines.append(f"Lesson pages rewritten: {pages}")
    if rebuilt:
        lines.append("Rebuilt `js/data.js`. Transcript text is not in the catalog.")
    elif files_changed:
        lines.append("`js/data.js` would be rebuilt. Transcript text is not in the catalog.")
    lines.extend(["", "Tags matched by the Apostolic rule (except Apostolic Authority):", ""])
    lines.extend(_rule_tag_lines(before_lessons, "apostolic"))
    lines.extend(["", "Tags matched by the Paul rule:", ""])
    lines.extend(_rule_tag_lines(before_lessons, "paul"))
    return lines


def _rule_tag_lines(lessons: list[dict], kind: str) -> list[str]:
    """Original tag spellings the open Apostolic or Paul rule matches, with lesson counts."""
    counts: dict[str, int] = {}
    for lesson in lessons:
        seen = set()
        for tag in _tag_names(lesson):
            if tag in seen or topic_pattern_kind(tag) != kind:
                continue
            seen.add(tag)
            counts[tag] = counts.get(tag, 0) + 1
    if not counts:
        return ["- none"]
    return [f"- {tag}: {counts[tag]}" for tag in sorted(counts, key=str.casefold)]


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


def _planned_lesson(lesson: dict) -> dict:
    updated = dict(lesson)
    apply_topic_and_book_aliases(updated)
    return updated


def run(data_dir: Path, dry_run: bool) -> int:
    loaded = _load(data_dir)
    before_lessons = [lesson for _path, _text, lesson in loaded]
    planned: list[tuple[Path, str, dict, dict]] = []
    problems: list[str] = []

    for path, text, lesson in loaded:
        updated = _planned_lesson(lesson)
        if all(lesson.get(key) == updated.get(key) for key in _CATALOG_FIELDS):
            continue
        try:
            updated_text = rewrite_lesson_text(text, lesson, updated)
            parsed = json.loads(updated_text)
        except Exception as exc:
            problems.append(f"{path.name}: {exc}")
            continue
        if not isinstance(parsed, dict):
            problems.append(f"{path.name}: rewritten JSON is not an object")
            continue
        reason = _only_catalog_fields_changed(lesson, parsed)
        if reason:
            problems.append(f"{path.name}: {reason}")
            continue
        for key in _CATALOG_FIELDS:
            if parsed.get(key) != updated.get(key):
                problems.append(f"{path.name}: {key} was not updated")
                break
        else:
            planned.append((path, updated_text, lesson, parsed))

    if problems:
        for line in problems:
            print(f"ERROR: {line}", file=sys.stderr)
        _publish(_summary(before_lessons, before_lessons, len(planned), None, False) + ["", f"errors: {len(problems)}"])
        return 1

    updated_by_path = {path: parsed for path, _text, _lesson, parsed in planned}
    after_lessons = []
    for path, _text, lesson in loaded:
        after_lessons.append(updated_by_path.get(path, lesson))

    page_jobs = []
    for path, _text, _lesson, parsed in planned:
        lesson_id = parsed.get("id")
        if not isinstance(lesson_id, str) or not lesson_id:
            continue
        page = lesson_page_path(data_dir, lesson_id)
        if not page.exists():
            continue
        try:
            html = page.read_text(encoding="utf-8")
            patched = patch_lesson_html(html)
        except Exception as exc:
            problems.append(f"{page.name}: {exc}")
            continue
        if patched != html:
            page_jobs.append((page, ensure_lesson_apple_touch_icon(patched)))

    if problems:
        for line in problems:
            print(f"ERROR: {line}", file=sys.stderr)
        _publish(_summary(before_lessons, after_lessons, len(planned), None, False) + ["", f"errors: {len(problems)}"])
        return 1

    if dry_run:
        print(
            f"{len(loaded)} lesson file(s); {len(planned)} data file(s) would change; "
            f"{len(page_jobs)} lesson page(s) would be rewritten."
        )
        _publish(_summary(before_lessons, after_lessons, len(planned), len(page_jobs), False))
        print("Dry run: no files written.")
        return 0

    for path, updated_text, _lesson, _parsed in planned:
        path.write_bytes(updated_text.encode("utf-8"))
        print(f"  updated {path.name}")

    for page, patched in page_jobs:
        page.write_text(patched, encoding="utf-8")
        print(f"  wrote {page}")

    rebuilt = False
    if planned:
        rebuild_data_js(data_dir)
        rebuilt = True

    _publish(_summary(before_lessons, after_lessons, len(planned), len(page_jobs), rebuilt))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Rewrite sermon topics and Bible-book prefixes")
    parser.add_argument("--data-dir", default=os.environ.get("DATA_DIR", "data"), help="Path to sermon-library/data")
    parser.add_argument("--dry-run", action="store_true", help="Print counts and write nothing")
    args = parser.parse_args(argv)
    return run(Path(args.data_dir), args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
