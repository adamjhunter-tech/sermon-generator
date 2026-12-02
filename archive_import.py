#!/usr/bin/env python3
"""
archive_import.py

One-off import of older Olympia Bible Presbyterian sermons from archive.org.

The manifest builder reads the public advancedsearch scrape API and each
item's metadata API. It does not trust the metadata date field: sermon dates
come from the title or the original audio filename. Decisions are written to
a JSON manifest (and a CSV for review). A later dispatch reads that manifest
and does not re-decide.

Decisions:
  import                         new sermon; not already in the library
  date-fill                      undated library lesson, clear title match
  skip-existing                  same date and the same normalized title
  skip-same-title-other-year     same title as a library lesson from another year
  skip-uncertain                 might already exist; not imported
  skip-duplicate                 another archive item is the same recording
  skip-non-sermon                obvious non-sermon (test encode, special music)

A same-title sermon from a different year is skipped, not imported. When it
is unclear whether an item is already in the library, it is skipped and flagged.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import date, datetime, timezone
from pathlib import Path

from generate_sermons import (
    GROQ_RATE_LIMIT_ATTEMPTS,
    _is_rate_limit_error,
    _retry_wait_seconds,
    analyze_with_groq,
    build_lesson,
    apply_topic_and_book_aliases,
    canonical_series,
    canonical_speaker,
    slugify,
    transcribe_groq,
    write_lesson_page,
)
from format_transcript import format_lesson_record, rebuild_data_js


UPLOADER = "webmaster@olympiabp.net"
SCRAPE_URL = "https://archive.org/services/search/v1/scrape"
USER_AGENT = "sermon-library-archive-import/1.0"

IMPORT = "import"
DATE_FILL = "date-fill"
SKIP_EXISTING = "skip-existing"
SKIP_OTHER_YEAR = "skip-same-title-other-year"
SKIP_UNCERTAIN = "skip-uncertain"
SKIP_DUPLICATE = "skip-duplicate"
SKIP_NON_SERMON = "skip-non-sermon"

# Paid whisper-large-v3 accepts 100 MB. Stay under that after the same
# 64 kbps mono compression generate_sermons.transcribe_groq uses.
COMPRESS_OVER_BYTES = 20 * 1024 * 1024
GROQ_UPLOAD_LIMIT_BYTES = 90 * 1024 * 1024
CHUNK_SECONDS = 600

_TODAY = date(2026, 12, 2)

_BOOKS = (
    "song of solomon", "song of songs",
    "1 thessalonians", "2 thessalonians", "1 timothy", "2 timothy",
    "1 corinthians", "2 corinthians", "1 chronicles", "2 chronicles",
    "1 samuel", "2 samuel", "1 kings", "2 kings", "1 peter", "2 peter",
    "1 john", "2 john", "3 john",
    "genesis", "exodus", "leviticus", "numbers", "deuteronomy",
    "joshua", "judges", "ruth", "ezra", "nehemiah", "esther", "job",
    "psalms", "psalm", "proverbs", "ecclesiastes", "isaiah", "jeremiah",
    "lamentations", "ezekiel", "daniel", "hosea", "joel", "amos",
    "obadiah", "jonah", "micah", "nahum", "habakkuk", "zephaniah",
    "haggai", "zechariah", "malachi", "matthew", "mark", "luke", "john",
    "acts", "romans", "galatians", "ephesians", "philippians",
    "colossians", "titus", "philemon", "hebrews", "james", "jude",
    "revelation",
)
_BOOK_RE = re.compile(
    r"\b(?:"
    + "|".join(re.escape(book) for book in sorted(_BOOKS, key=len, reverse=True))
    + r")\b(?:\s+\d[\d\s]*)?",
    re.I,
)
_SPEAKER_RE = re.compile(
    r"\b(?:guest\s+speaker\s+)?"
    r"(?:pastor|reverend|rev|elder|mr|mrs|ms|dr|doctor)\.?\s+"
    r"[a-z]+(?:\s+[a-z]+){0,2}\b",
    re.I,
)
_STOP = {
    "a", "an", "the", "of", "and", "or", "in", "on", "to", "for", "by",
    "with", "from", "at", "as", "is", "it", "its", "that", "this", "into",
}


def _today() -> date:
    override = os.environ.get("ARCHIVE_TODAY")
    if override:
        return date.fromisoformat(override)
    return _TODAY


def fetch_json(url: str, timeout: int = 60) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def scrape_archive_items(scrape_file: str = "") -> list[dict]:
    """Every audio item uploaded by webmaster@olympiabp.net."""
    if scrape_file:
        payload = json.loads(Path(scrape_file).read_text())
        items = payload.get("items") or []
        print(f"Loaded {len(items)} archive item(s) from {scrape_file}")
        return items

    items: list[dict] = []
    cursor = ""
    query = f"uploader:{UPLOADER} AND mediatype:audio"
    while True:
        params = {
            "q": query,
            "fields": "identifier,title,date,publicdate,mediatype",
            "count": "10000",
        }
        if cursor:
            params["cursor"] = cursor
        url = SCRAPE_URL + "?" + urllib.parse.urlencode(params)
        payload = fetch_json(url, timeout=120)
        page = payload.get("items") or []
        items.extend(page)
        print(f"Scrape page: {len(page)} item(s); total so far {len(items)}")
        cursor = payload.get("cursor") or ""
        if not cursor or not page:
            break
    print(f"Archive scrape total: {len(items)}")
    return items


def fetch_item_metadata(identifier: str, cache_dir: str = "") -> dict:
    if cache_dir:
        cached = Path(cache_dir) / f"{identifier}.json"
        if cached.is_file() and cached.stat().st_size > 20:
            return json.loads(cached.read_text())
    url = "https://archive.org/metadata/" + urllib.parse.quote(identifier)
    last_error: Exception | None = None
    for attempt in range(1, 4):
        try:
            payload = fetch_json(url, timeout=40)
            if cache_dir:
                dest = Path(cache_dir) / f"{identifier}.json"
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(json.dumps(payload))
            return payload
        except Exception as exc:
            last_error = exc
            time.sleep(min(2 ** attempt, 8))
    raise RuntimeError(f"metadata fetch failed for {identifier}: {last_error}")


def _audio_name(entry: dict) -> str:
    return str(entry.get("name") or "")


def choose_audio_file(files: list[dict]) -> dict | None:
    """The original sermon audio. Prefer the original VBR MP3."""
    audio_ext = (".mp3", ".m4a", ".wav", ".mp4", ".wma", ".aac", ".mpga")

    def is_audio(entry: dict) -> bool:
        return _audio_name(entry).lower().endswith(audio_ext)

    originals = [entry for entry in files if entry.get("source") == "original" and is_audio(entry)]
    original_mp3 = [entry for entry in originals if _audio_name(entry).lower().endswith(".mp3")]
    if original_mp3:
        return max(original_mp3, key=lambda entry: int(entry.get("size") or 0))
    if originals:
        return originals[0]
    derivatives = [
        entry for entry in files
        if _audio_name(entry).lower().endswith(".mp3") and "64kb" not in _audio_name(entry).lower()
    ]
    if derivatives:
        return derivatives[0]
    mp3s = [entry for entry in files if _audio_name(entry).lower().endswith(".mp3")]
    return mp3s[0] if mp3s else None


def download_url(identifier: str, filename: str) -> str:
    quoted = urllib.parse.quote(filename, safe="/")
    return f"https://archive.org/download/{identifier}/{quoted}"


def details_url(identifier: str) -> str:
    return f"https://archive.org/details/{identifier}"


def _year_from_two_digits(yy: int, today: date) -> int | None:
    if 0 <= yy <= (today.year % 100):
        return 2000 + yy
    if yy >= 70:
        return 1900 + yy
    return None


def _make_date(month: int, day: int, year: int, today: date) -> date | None:
    if year < 100:
        expanded = _year_from_two_digits(year, today)
        if expanded is None:
            return None
        year = expanded
    if year < 1970 or year > today.year:
        return None
    try:
        found = date(year, month, day)
    except ValueError:
        return None
    if found > today:
        return None
    return found


def _preceded_by_book(text: str, start: int) -> bool:
    window = text[max(0, start - 40):start].lower()
    window = re.sub(r"[^a-z0-9]+", " ", window)
    for book in sorted(_BOOKS, key=len, reverse=True):
        if window.rstrip().endswith(book):
            return True
    return False


def parse_date_in_text(text: str, today: date | None = None) -> date | None:
    """Pull a sermon date out of a filename, title, or identifier.

    A passage such as "Luke 9-23-27" is not a date. The metadata date field
    is not read here; callers pass title text and the original filename only.
    """
    if not text:
        return None
    today = today or _today()
    cleaned = text.strip()
    cleaned = re.sub(r"\.(mp3|m4a|wav|mp4|wma|aac)$", "", cleaned, flags=re.I)

    leading = re.match(
        r"(?i)^(?:aac[\s-]*)?(?:low[\s-]*)?"
        r"(\d{1,2})\s*[-–—/ ]\s*(\d{1,2})\s*[-–—/ ]\s*(\d{2,4})(?!\d)",
        cleaned,
    )
    if leading:
        found = _make_date(*(int(part) for part in leading.groups()), today)
        if found:
            return found

    compact = re.match(r"^(\d{2})(\d{2})(\d{2})(?=__|[^0-9])", cleaned)
    if compact:
        found = _make_date(*(int(part) for part in compact.groups()), today)
        if found:
            return found

    glued = re.match(r"^(\d{2})-(\d{2})(\d{2})(?=[A-Za-z])", cleaned)
    if glued:
        found = _make_date(*(int(part) for part in glued.groups()), today)
        if found:
            return found

    colon_dates = list(re.finditer(r"(?<!\d)(\d{1,2}):(\d{1,2}):(\d{2})(?!\d)", cleaned))
    if colon_dates:
        month, day, year = (int(part) for part in colon_dates[-1].groups())
        found = _make_date(month, day, year, today)
        if found:
            return found

    trailing = list(re.finditer(
        r"(?<!\d)(\d{1,2})\s*[-–—]\s*(\d{1,2})\s*[-–—]\s*(\d{2,4})\s*$",
        cleaned,
    ))
    if trailing:
        match = trailing[-1]
        if not _preceded_by_book(cleaned, match.start()):
            found = _make_date(*(int(part) for part in match.groups()), today)
            if found:
                return found

    ymd = re.search(r"\b((?:19|20)\d{2})(\d{2})(\d{2})\b", cleaned)
    if ymd:
        found = _make_date(int(ymd.group(2)), int(ymd.group(3)), int(ymd.group(1)), today)
        if found:
            return found
    return None


def parse_session(text: str) -> str | None:
    """AM or PM when the text says so once. Mixed markers are left unset."""
    if not text:
        return None
    found: set[str] = set()
    for match in re.finditer(r"(?i)(?:^|[\s_\-–—(])(am|pm)(?:$|[\s_\-–—).,])", text):
        found.add(match.group(1).upper())
    for match in re.finditer(r"(?i)\b\d{1,2}[.:]\d{2}\s*(am|pm)\b", text):
        found.add(match.group(1).upper())
    if len(found) == 1:
        return next(iter(found))
    return None


def parse_sermon_date(*texts: str) -> tuple[str | None, str | None, str]:
    """Return ISO date, session, and which text supplied the date."""
    labels = ("filename", "title", "identifier")
    found_date = None
    source = ""
    for label, text in zip(labels, texts):
        parsed = parse_date_in_text(text or "")
        if parsed:
            found_date = parsed.isoformat()
            source = label
            break
    session = None
    for text in texts:
        session = parse_session(text or "")
        if session:
            break
    return found_date, session, source


def _subject_text(subject) -> str:
    if subject is None:
        return ""
    if isinstance(subject, list):
        return " ".join(str(part) for part in subject)
    return str(subject)


def non_sermon_reason(title: str, filename: str, subject) -> str | None:
    blob = f"{title} {filename}"
    subject_text = _subject_text(subject).strip()
    if subject_text.upper() == "TEST":
        return "metadata subject is TEST"
    if re.search(r"(?i)\baac[\s-]*low\b", blob):
        return "AAC LOW test encode, not a sermon"
    if re.search(r"(?i)\bspecial music\b", blob):
        return "special music, not a sermon"
    return None


def _insert_camel_spaces(text: str) -> str:
    text = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", text)
    text = re.sub(r"(?<=[A-Z])(?=[A-Z][a-z])", " ", text)
    # Colossians1.15 and 1Corinthians3 become separate book and chapter tokens.
    text = re.sub(r"(?<=[A-Za-z])(?=\d)", " ", text)
    text = re.sub(r"(?<=\d)(?=[A-Za-z])", " ", text)
    return text


def _strip_leading_date_text(text: str) -> str:
    patterns = (
        r"(?i)^(?:aac[\s-]*)?(?:low[\s-]*)?\d{1,2}\s*[-–—/ ]\s*\d{1,2}\s*[-–—/ ]\s*\d{2,4}\b[\s\-–—]*",
        r"^\d{6}(?:__)+",
        r"^\d{2}-\d{4}(?=[A-Za-z])[\s\-]*",
        r"^\d{6}(?=[A-Za-z])[\s\-]*",
    )
    for pattern in patterns:
        updated = re.sub(pattern, "", text, count=1)
        if updated != text:
            return updated
    return text


def _is_speaker_part(part: str) -> bool:
    return bool(re.match(
        r"(?i)^(?:guest\s+speaker\s+)?(?:pastor|reverend|rev|elder|mr|mrs|ms|dr|doctor)\b",
        part.strip(),
    ))


def _is_scripture_part(part: str) -> bool:
    text = part.strip()
    if not text:
        return False
    match = re.match(
        r"(?i)^(?:"
        + "|".join(re.escape(book) for book in sorted(_BOOKS, key=len, reverse=True))
        + r")\b(.*)$",
        text,
    )
    if not match:
        return False
    rest = match.group(1)
    return bool(re.fullmatch(r"[\s\d:._,\-–—;/]*", rest))


def _is_session_part(part: str) -> bool:
    return bool(re.fullmatch(r"(?i)(am|pm)", part.strip()))


def _is_date_part(part: str) -> bool:
    return parse_date_in_text(part.strip()) is not None and len(part.strip()) <= 16


def display_title_from_filename(filename: str) -> str:
    if not filename:
        return ""
    base = filename.rsplit("/", 1)[-1]
    base = re.sub(r"\.(mp3|m4a|wav|mp4|wma|aac)$", "", base, flags=re.I)
    base = base.replace("–", "-").replace("—", "-")
    base = re.sub(r"__+", " - ", base)
    base = base.replace("_", " ")
    base = _insert_camel_spaces(base)
    base = _strip_leading_date_text(base)
    base = re.sub(r"\s*-\s*leveled\s*$", "", base, flags=re.I)
    base = re.sub(
        r"\s*-?\s*\d{1,2}:\d{1,2}:\d{2}\s*,?\s*\d{1,2}[.:]\d{2}\s*[AP]M\s*$",
        "",
        base,
        flags=re.I,
    )
    # Older uploads glue the date, speaker, title, and passage with single
    # hyphens: 12-28-08-Rev.TitoLyro-ChristFirst-Colossians1.15-23.mp3.
    # Newer files separate those with " - ".
    if " - " in base:
        raw_parts = base.split(" - ")
    else:
        raw_parts = base.split("-")
    parts = []
    for part in raw_parts:
        part = re.sub(r"(?i)^(?:am|pm)\b[\s\-–—]*", "", part.strip(" -"))
        part = re.sub(r"(?i)[\s\-–—]*\b(?:am|pm)$", "", part).strip(" -")
        if part:
            parts.append(part)
    kept = []
    scripture = []
    for part in parts:
        if _is_session_part(part) or _is_date_part(part) or re.fullmatch(r"\d+", part):
            continue
        if _is_speaker_part(part):
            continue
        if _is_scripture_part(part):
            scripture.append(part)
            continue
        kept.append(part)
    if kept:
        title = " - ".join(kept)
    elif scripture:
        title = scripture[0]
    else:
        title = base
    title = re.sub(r"\s+", " ", title).strip(" -")
    return title


def normalize_title(text: str) -> str:
    """Title used for matching: no speaker, passage, date, or AM/PM."""
    if not text:
        return ""
    expanded = text.replace("–", " ").replace("—", " ").replace("_", " ")
    expanded = _insert_camel_spaces(expanded)
    expanded = expanded.replace("'", "").replace("’", "").replace("`", "")
    expanded = expanded.lower()
    expanded = re.sub(r"[^a-z0-9]+", " ", expanded)
    expanded = _SPEAKER_RE.sub(" ", expanded)
    expanded = re.sub(r"\bguest speaker\b", " ", expanded)
    expanded = re.sub(r"\b(am|pm)\b", " ", expanded)
    expanded = re.sub(r"\b\d{1,2}\s+\d{1,2}\s+\d{2,4}\b", " ", expanded)
    expanded = re.sub(r"\b(?:19|20)\d{2}\b", " ", expanded)
    expanded = re.sub(r"\bpt\b", "part", expanded)
    expanded = re.sub(r"\bpart\s+iii\b", "part 3", expanded)
    expanded = re.sub(r"\bpart\s+ii\b", "part 2", expanded)
    expanded = re.sub(r"\bpart\s+iv\b", "part 4", expanded)
    expanded = re.sub(r"\bpart\s+i\b", "part 1", expanded)
    expanded = _BOOK_RE.sub(" ", expanded)
    expanded = re.sub(r"\bpart\s+(\d+)\b", r"parttoken\1", expanded)
    expanded = re.sub(r"\b(lecture|lesson)\s+(\d+)\b", r"\1token\2", expanded)
    expanded = re.sub(r"\b\d+\b", " ", expanded)
    expanded = re.sub(r"\bparttoken(\d+)\b", r"part \1", expanded)
    expanded = re.sub(r"\b(lecture|lesson)token(\d+)\b", r"\1 \2", expanded)
    expanded = re.sub(r"\s+", " ", expanded).strip()
    expanded = re.sub(r"^(undated|unknown|the|a|an)\s+", "", expanded)
    expanded = re.sub(r"^(undated|unknown|the|a|an)\s+", "", expanded)
    return expanded.strip()


def content_tokens(norm: str) -> list[str]:
    tokens = []
    for token in (norm or "").split():
        if token in _STOP:
            continue
        if token == "part" or token.isdigit() or len(token) >= 3:
            tokens.append(token)
    return tokens


def is_strong_title(norm: str) -> bool:
    words = [token for token in content_tokens(norm) if token != "part" and not token.isdigit()]
    if len(words) >= 2:
        return True
    return len(words) == 1 and len(words[0]) >= 8


def _part_numbers(tokens: list[str]) -> list[str]:
    numbers = []
    for index, token in enumerate(tokens):
        if token == "part" and index + 1 < len(tokens) and tokens[index + 1].isdigit():
            numbers.append(tokens[index + 1])
    return numbers


def _title_words(tokens: list[str]) -> set[str]:
    return {token for token in tokens if token != "part" and not token.isdigit()}


def titles_are_similar(left: str, right: str) -> bool:
    """Near-duplicate titles. Different part numbers are not the same sermon."""
    left_tokens = content_tokens(left)
    right_tokens = content_tokens(right)
    left_parts = _part_numbers(left_tokens)
    right_parts = _part_numbers(right_tokens)
    if left_parts and right_parts and left_parts != right_parts:
        return False
    left_words = _title_words(left_tokens)
    right_words = _title_words(right_tokens)
    if not left_words or not right_words:
        return False
    # "It's War" vs "It's War (Part 1)" is uncertain. Part 1 vs Part 2 is not.
    if left_words == right_words and (not left_parts or not right_parts or left_parts == right_parts):
        return True
    if len(left_words) < 2 or len(right_words) < 2:
        return False
    union = left_words | right_words
    overlap = len(left_words & right_words) / len(union)
    if overlap >= 0.75 and min(len(left_words), len(right_words)) >= 3:
        return True
    shorter, longer = sorted((left_words, right_words), key=len)
    # "Christ First" inside "A 2009 Resolution Christ First" is uncertain.
    # A two-word title inside a much longer one is not.
    if shorter <= longer and len(shorter) >= 2 and len(shorter) / len(longer) >= 0.66:
        return True
    return False


def same_day_title_overlap(left: str, right: str) -> bool:
    """Same calendar day and a shared title, but not an exact match."""
    left_tokens = {
        token for token in content_tokens(left)
        if token != "part" and not token.isdigit()
    }
    right_tokens = {
        token for token in content_tokens(right)
        if token != "part" and not token.isdigit()
    }
    if len(left_tokens) < 2 or len(right_tokens) < 2:
        return False
    shared = left_tokens & right_tokens
    if len(shared) < 2:
        return False
    overlap = len(shared) / len(left_tokens | right_tokens)
    return overlap >= 0.45


def real_date(value) -> str | None:
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return value
    return None


def library_norms(lesson: dict) -> list[str]:
    found = []
    for raw in (lesson.get("title"), lesson.get("id")):
        norm = normalize_title(str(raw or ""))
        if norm and norm not in found:
            found.append(norm)
    return found


def _norm_pieces(text: str) -> list[str]:
    """The whole title and its speaker/passage-sized pieces."""
    if not text:
        return []
    pieces = [text]
    chunks = text.split(" - ") if " - " in text else text.split("-")
    for chunk in chunks:
        chunk = chunk.strip(" -")
        if chunk and chunk not in pieces:
            pieces.append(chunk)
        for smaller in re.split(r"\s+-\s+| - | -", chunk):
            smaller = smaller.strip(" -")
            if smaller and smaller not in pieces:
                pieces.append(smaller)
    return pieces


def archive_norms(filename: str, title: str, identifier: str) -> list[str]:
    display = display_title_from_filename(filename)
    found = []
    sources = [display, title, identifier.replace("-", " ")]
    for source in (display, title):
        sources.extend(_norm_pieces(source))
    for raw in sources:
        norm = normalize_title(str(raw or ""))
        if norm and norm not in found:
            found.append(norm)
    return found


def preferred_norm(display: str, item_title: str, norms: list[str]) -> str:
    """Review title: the cleaned filename, then the archive title, then any strong piece."""
    for raw in (display, item_title):
        norm = normalize_title(raw)
        if is_strong_title(norm):
            return norm
    return _best_norm(norms)


def _label_numbers(tokens: list[str], label: str) -> list[str]:
    numbers = []
    for index, token in enumerate(tokens):
        if token == label and index + 1 < len(tokens) and tokens[index + 1].isdigit():
            numbers.append(tokens[index + 1])
    return numbers


def norms_for_exact_match(norms: list[str], preferred: str) -> list[str]:
    """Ignore a shorter piece that drops a part, lesson, or lecture number.

    "Effectual Calling" is a piece of "Foundations Lesson 8 ... Effectual
    Calling", and "Christian Hope" is a piece of "Christian Hope Lecture 1".
    Those pieces must not count as the same sermon. A piece that keeps the
    same numbers, such as the sermon title after a series prefix, still matches.
    """
    preferred_tokens = content_tokens(preferred)
    required = {
        "part": _part_numbers(preferred_tokens),
        "lesson": _label_numbers(preferred_tokens, "lesson"),
        "lecture": _label_numbers(preferred_tokens, "lecture"),
    }
    usable = []
    for norm in norms:
        tokens = content_tokens(norm)
        if any(numbers and (
            _part_numbers(tokens) if label == "part" else _label_numbers(tokens, label)
        ) != numbers for label, numbers in required.items()):
            continue
        usable.append(norm)
    return usable or ([preferred] if preferred else [])


def _best_norm(norms: list[str]) -> str:
    strong = [norm for norm in norms if is_strong_title(norm)]
    pool = strong or norms
    if not pool:
        return ""
    return max(pool, key=len)


class LibraryIndex:
    def __init__(self, lessons: list[dict]):
        self.lessons = lessons
        self.by_norm: dict[str, list[dict]] = defaultdict(list)
        self.by_date: dict[str, list[dict]] = defaultdict(list)
        self.date_counts: dict[str, int] = defaultdict(int)
        for lesson in lessons:
            norms = library_norms(lesson)
            lesson["_norms"] = norms
            for norm in norms:
                if is_strong_title(norm):
                    self.by_norm[norm].append(lesson)
            sermon_date = real_date(lesson.get("date"))
            if sermon_date:
                self.by_date[sermon_date].append(lesson)
                self.date_counts[sermon_date] += 1

    def exact_matches(self, norms: list[str]) -> list[dict]:
        seen = set()
        matches = []
        for norm in norms:
            if not is_strong_title(norm):
                continue
            for lesson in self.by_norm.get(norm, []):
                lesson_id = lesson.get("id")
                if lesson_id in seen:
                    continue
                seen.add(lesson_id)
                matches.append(lesson)
        return matches

    def similar_matches(self, norms: list[str], exclude_ids: set[str]) -> list[tuple[dict, str]]:
        found = []
        seen = set(exclude_ids)
        for lesson in self.lessons:
            lesson_id = lesson.get("id")
            if lesson_id in seen:
                continue
            for norm in norms:
                for other in lesson.get("_norms") or []:
                    if titles_are_similar(norm, other):
                        found.append((lesson, norm))
                        seen.add(lesson_id)
                        break
                else:
                    continue
                break
        return found


def _lesson_label(lesson: dict) -> str:
    sermon_date = real_date(lesson.get("date")) or "undated"
    return f"{lesson.get('id')} ({sermon_date})"


def _placeholder_note(index: LibraryIndex, lesson: dict) -> str:
    sermon_date = real_date(lesson.get("date"))
    if sermon_date and index.date_counts.get(sermon_date, 0) >= 10:
        return (
            f" Library date {sermon_date} is shared by "
            f"{index.date_counts[sermon_date]} lessons, so it may be a placeholder."
        )
    return ""


def decide_item(item: dict, metadata: dict | None, index: LibraryIndex) -> dict:
    metadata = metadata or {}
    meta = metadata.get("metadata") or {}
    identifier = item.get("identifier") or meta.get("identifier") or ""
    item_title = (meta.get("title") or item.get("title") or "").strip()
    files = metadata.get("files") or []
    audio = choose_audio_file(files)
    filename = _audio_name(audio) if audio else ""
    parsed_date, session, date_source = parse_sermon_date(filename, item_title, identifier)
    display = display_title_from_filename(filename) or item_title or identifier
    norms = archive_norms(filename, item_title, identifier)
    norm = preferred_norm(display, item_title, norms)
    mp3_url = download_url(identifier, filename) if filename else ""
    archive_url = details_url(identifier) if identifier else ""
    metadata_date = meta.get("date") or item.get("date") or ""
    if isinstance(metadata_date, str) and "T" in metadata_date:
        metadata_date = metadata_date.split("T", 1)[0]

    row = {
        "identifier": identifier,
        "title": display,
        "mp3_url": mp3_url,
        "archive_url": archive_url,
        "parsed_date": parsed_date,
        "session": session,
        "date_source": date_source,
        "original_filename": filename,
        "normalized_title": norm,
        "metadata_date": metadata_date or None,
        "publicdate": item.get("publicdate") or meta.get("publicdate") or "",
        "file_size": int(audio.get("size") or 0) if audio else 0,
        "audio_source": (audio.get("source") if audio else "") or "",
        "decision": SKIP_UNCERTAIN,
        "library_id": "",
        "reason": "",
    }

    if not metadata:
        row["reason"] = "item metadata could not be fetched; not imported"
        return row
    if not filename:
        row["reason"] = "no audio file on the archive item; not imported"
        return row

    blocked = non_sermon_reason(item_title, filename, meta.get("subject"))
    if blocked:
        row["decision"] = SKIP_NON_SERMON
        row["reason"] = blocked
        return row

    exact = index.exact_matches(norms_for_exact_match(norms, norm))
    if exact:
        return _decide_exact(row, exact, index)

    if not is_strong_title(norm):
        row["decision"] = SKIP_UNCERTAIN
        row["reason"] = (
            "could not derive a title strong enough to tell whether this is already "
            "in the library; not imported"
        )
        return row

    similar = index.similar_matches(norms, set())
    if similar:
        listed = ", ".join(_lesson_label(lesson) for lesson, _norm in similar[:4])
        row["decision"] = SKIP_UNCERTAIN
        row["library_id"] = similar[0][0].get("id") or ""
        row["reason"] = f"title is similar to {listed}; not imported"
        return row

    if parsed_date:
        day_hits = []
        for lesson in index.by_date.get(parsed_date, []):
            for other in lesson.get("_norms") or []:
                if same_day_title_overlap(norm, other):
                    day_hits.append(lesson)
                    break
        if day_hits:
            listed = ", ".join(_lesson_label(lesson) for lesson in day_hits[:4])
            row["decision"] = SKIP_UNCERTAIN
            row["library_id"] = day_hits[0].get("id") or ""
            row["reason"] = (
                f"same date {parsed_date} and the title overlaps {listed}; not imported"
            )
            return row
        row["decision"] = IMPORT
        row["reason"] = "no library lesson matches this date and normalized title"
        return row

    row["decision"] = SKIP_UNCERTAIN
    row["reason"] = "no usable date in the title or original filename; not imported"
    return row


def _decide_exact(row: dict, matches: list[dict], index: LibraryIndex) -> dict:
    parsed = row["parsed_date"]
    dated = [lesson for lesson in matches if real_date(lesson.get("date"))]
    undated = [lesson for lesson in matches if not real_date(lesson.get("date"))]
    same_day = [lesson for lesson in dated if real_date(lesson.get("date")) == parsed] if parsed else []

    if parsed and len(same_day) == 1:
        lesson = same_day[0]
        row["decision"] = SKIP_EXISTING
        row["library_id"] = lesson.get("id") or ""
        row["reason"] = (
            f"same date {parsed} and normalized title matches {lesson.get('id')}"
            + _placeholder_note(index, lesson)
        )
        return row
    if parsed and len(same_day) > 1:
        listed = ", ".join(lesson.get("id") or "" for lesson in same_day)
        row["decision"] = SKIP_UNCERTAIN
        row["library_id"] = same_day[0].get("id") or ""
        row["reason"] = f"same date {parsed} matches more than one lesson ({listed}); not imported"
        return row

    if parsed and dated and not same_day:
        if undated:
            listed = ", ".join(_lesson_label(lesson) for lesson in dated[:4])
            undated_ids = ", ".join(lesson.get("id") or "" for lesson in undated[:4])
            row["decision"] = SKIP_UNCERTAIN
            row["library_id"] = dated[0].get("id") or ""
            row["reason"] = (
                f"title matches {listed} and also undated {undated_ids}; not imported"
                + _placeholder_note(index, dated[0])
            )
            return row
        lesson = dated[0]
        listed = ", ".join(_lesson_label(lesson_row) for lesson_row in dated[:4])
        row["decision"] = SKIP_OTHER_YEAR
        row["library_id"] = lesson.get("id") or ""
        row["reason"] = (
            f"same normalized title as {listed}; archive date is {parsed}"
            + _placeholder_note(index, lesson)
        )
        return row

    if parsed and len(undated) == 1 and not dated:
        lesson = undated[0]
        session_note = f" and session {row['session']}" if row.get("session") else ""
        row["decision"] = DATE_FILL
        row["library_id"] = lesson.get("id") or ""
        row["reason"] = (
            f"normalized title matches undated {lesson.get('id')}; "
            f"fill {parsed}{session_note}"
        )
        return row
    if parsed and len(undated) > 1 and not dated:
        listed = ", ".join(lesson.get("id") or "" for lesson in undated[:4])
        row["decision"] = SKIP_UNCERTAIN
        row["library_id"] = undated[0].get("id") or ""
        row["reason"] = f"title matches more than one undated lesson ({listed}); not imported"
        return row

    if not parsed and matches:
        listed = ", ".join(_lesson_label(lesson) for lesson in matches[:4])
        row["decision"] = SKIP_UNCERTAIN
        row["library_id"] = matches[0].get("id") or ""
        row["reason"] = (
            f"title matches {listed}, but the archive item has no usable date; not imported"
        )
        return row

    row["decision"] = SKIP_UNCERTAIN
    row["reason"] = "title matched a library lesson but the pair could not be classified; not imported"
    return row


def _keep_rank(row: dict) -> tuple:
    """Prefer the copy that already explains a library match, then a clean original."""
    decision = row["decision"]
    if decision in {DATE_FILL, SKIP_EXISTING}:
        family = 0
    elif decision == IMPORT:
        family = 1
    else:
        family = 2
    leveled = 1 if "leveled" in (row.get("original_filename") or "").lower() else 0
    original = 0 if row.get("audio_source") == "original" else 1
    size = -int(row.get("file_size") or 0)
    return (family, leveled, original, size, row.get("identifier") or "")


def dedupe_rows(rows: list[dict]) -> list[dict]:
    """One archive row per sermon date and normalized title. The rest are duplicates."""
    groups: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for row in rows:
        norm = row.get("normalized_title") or ""
        if is_strong_title(norm) and row["decision"] != SKIP_NON_SERMON:
            # Part 1 and part 2 on the same day are different sermons.
            parts = tuple(_part_numbers(content_tokens(norm)))
            groups[(row.get("parsed_date") or "", norm, parts)].append(row)
    for group in groups.values():
        if len(group) < 2:
            continue
        group.sort(key=_keep_rank)
        keeper = group[0]
        for extra in group[1:]:
            if extra["decision"] in {SKIP_NON_SERMON, SKIP_DUPLICATE}:
                continue
            previous = extra["decision"]
            extra["decision"] = SKIP_DUPLICATE
            extra["reason"] = (
                f"duplicate of {keeper['identifier']} ({keeper['decision']}); "
                f"this copy had been {previous}"
            )
    return rows


def decision_label(row: dict) -> str:
    if row["decision"] == DATE_FILL and row.get("library_id"):
        return f"{DATE_FILL} {row['library_id']}"
    return row["decision"]


def summarize(rows: list[dict]) -> dict[str, int]:
    counts: dict[str, int] = defaultdict(int)
    for row in rows:
        counts[row["decision"]] += 1
    counts["total"] = len(rows)
    return dict(counts)


def build_manifest(library: list[dict], items: list[dict], metadatas: dict[str, dict]) -> dict:
    index = LibraryIndex(library)
    rows = []
    for item in items:
        identifier = item.get("identifier") or ""
        metadata = metadatas.get(identifier)
        try:
            rows.append(decide_item(item, metadata, index))
        except Exception as exc:
            rows.append({
                "identifier": identifier,
                "title": item.get("title") or "",
                "mp3_url": "",
                "archive_url": details_url(identifier) if identifier else "",
                "parsed_date": None,
                "session": None,
                "date_source": "",
                "original_filename": "",
                "normalized_title": "",
                "metadata_date": None,
                "publicdate": item.get("publicdate") or "",
                "file_size": 0,
                "audio_source": "",
                "decision": SKIP_UNCERTAIN,
                "library_id": "",
                "reason": f"could not classify this item ({exc}); not imported",
            })
    dedupe_rows(rows)
    rows.sort(key=lambda row: (row.get("parsed_date") or "9999-99-99", row.get("identifier") or ""))
    return {
        "generated": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
        "source": f"uploader:{UPLOADER} AND mediatype:audio",
        "library_lessons": len(library),
        "counts": summarize(rows),
        "items": rows,
    }


def save_manifest(manifest: dict, json_path: Path) -> Path:
    json_path.parent.mkdir(parents=True, exist_ok=True)
    json_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n")
    csv_path = json_path.with_suffix(".csv")
    fields = [
        "identifier", "mp3_url", "parsed_date", "title", "decision",
        "library_id", "reason", "session", "original_filename",
        "normalized_title", "archive_url", "metadata_date",
    ]
    with csv_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        for row in manifest["items"]:
            writer.writerow({
                "identifier": row.get("identifier") or "",
                "mp3_url": row.get("mp3_url") or "",
                "parsed_date": row.get("parsed_date") or "",
                "title": row.get("title") or "",
                "decision": decision_label(row),
                "library_id": row.get("library_id") or "",
                "reason": row.get("reason") or "",
                "session": row.get("session") or "",
                "original_filename": row.get("original_filename") or "",
                "normalized_title": row.get("normalized_title") or "",
                "archive_url": row.get("archive_url") or "",
                "metadata_date": row.get("metadata_date") or "",
            })
    return csv_path


def load_manifest(path: Path) -> dict:
    manifest = json.loads(path.read_text())
    if not isinstance(manifest, dict) or not isinstance(manifest.get("items"), list):
        raise RuntimeError(f"{path} is not an archive import manifest")
    return manifest


def publish_counts(title: str, counts: dict[str, int], details: list[str] | None = None) -> None:
    lines = [f"## {title}", ""]
    for key in (
        "imported", "date-filled", "skipped", "failed", "remaining",
        IMPORT, DATE_FILL, SKIP_EXISTING, SKIP_OTHER_YEAR, SKIP_UNCERTAIN,
        SKIP_DUPLICATE, SKIP_NON_SERMON, "total",
    ):
        if key in counts:
            lines.append(f"- {key}: {counts[key]}")
    if details:
        lines.extend(["", *details])
    text = "\n".join(lines).rstrip() + "\n"
    print(text, end="")
    summary = os.environ.get("GITHUB_STEP_SUMMARY", "")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(text)


def load_library(data_dir: Path) -> list[dict]:
    lessons = []
    if not data_dir.exists():
        return lessons
    for path in sorted(data_dir.glob("*.json")):
        try:
            lesson = json.loads(path.read_text())
        except Exception as exc:
            print(f"WARNING: skipping {path.name}: {exc}", file=sys.stderr)
            continue
        if isinstance(lesson, dict):
            lessons.append(lesson)
    return lessons


def _row_sort_key(row: dict) -> tuple:
    return (row.get("parsed_date") or "9999-99-99", row.get("identifier") or "")


def _lesson_has_identifier(lesson: dict, identifier: str) -> bool:
    url = lesson.get("archive_url") or ""
    if not isinstance(url, str) or not identifier:
        return False
    return url.rstrip("/").endswith("/" + identifier) or f"/details/{identifier}" in url


def _already_imported(data_dir: Path, identifier: str) -> str | None:
    for path in data_dir.glob("*.json"):
        try:
            lesson = json.loads(path.read_text())
        except Exception:
            continue
        if isinstance(lesson, dict) and _lesson_has_identifier(lesson, identifier):
            return lesson.get("id") or path.stem
    return None


def select_rows(manifest: dict, decision: str) -> list[dict]:
    rows = [row for row in manifest["items"] if row.get("decision") == decision]
    rows.sort(key=_row_sort_key)
    return rows


def groq_pause_seconds() -> float:
    raw = os.environ.get("ARCHIVE_GROQ_PAUSE_SECONDS", "5")
    try:
        return max(0.0, float(raw))
    except ValueError:
        return 5.0


def call_with_groq_retry(action, what: str):
    """Retry HTTP 429 the way the metadata call in generate_sermons.py does."""
    for attempt in range(1, GROQ_RATE_LIMIT_ATTEMPTS + 1):
        try:
            return action()
        except Exception as exc:
            if not _is_rate_limit_error(exc) or attempt >= GROQ_RATE_LIMIT_ATTEMPTS:
                raise
            wait = _retry_wait_seconds(exc)
            print(
                f"  rate limited during {what} (attempt {attempt}/{GROQ_RATE_LIMIT_ATTEMPTS}); "
                f"waiting {wait:.1f}s",
                file=sys.stderr,
                flush=True,
            )
            time.sleep(wait)
    raise RuntimeError(f"Groq {what} failed")


def download_audio(url: str, dest: Path) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=300) as resp, dest.open("wb") as handle:
        while True:
            chunk = resp.read(256 * 1024)
            if not chunk:
                break
            handle.write(chunk)
    if dest.stat().st_size < 1000:
        raise RuntimeError(f"download was only {dest.stat().st_size} bytes")


def _compress_audio(source: Path, dest: Path) -> None:
    """Same ffmpeg settings as generate_sermons.transcribe_groq."""
    subprocess.run(
        [
            "ffmpeg", "-y", "-i", str(source),
            "-ac", "1", "-ar", "16000", "-b:a", "64k",
            str(dest),
        ],
        check=True, capture_output=True,
    )


def _split_audio(source: Path, dest_dir: Path) -> list[Path]:
    pattern = str(dest_dir / "chunk-%03d.mp3")
    subprocess.run(
        [
            "ffmpeg", "-y", "-i", str(source),
            "-f", "segment", "-segment_time", str(CHUNK_SECONDS),
            "-ac", "1", "-ar", "16000", "-b:a", "64k",
            pattern,
        ],
        check=True, capture_output=True,
    )
    chunks = sorted(dest_dir.glob("chunk-*.mp3"))
    if not chunks:
        raise RuntimeError("ffmpeg produced no audio chunks")
    return chunks


def transcribe_archive_audio(audio_path: Path) -> str:
    """Transcribe with whisper-large-v3.

    Files that already fit under the paid upload limit go through
    generate_sermons.transcribe_groq, which compresses anything over 20 MB
    to 64 kbps mono. A file that is still over the limit after that
    compression is split into 10-minute chunks and each chunk is transcribed.
    """
    if audio_path.stat().st_size <= GROQ_UPLOAD_LIMIT_BYTES:
        print(f"  transcribing {audio_path.stat().st_size} bytes...")
        return call_with_groq_retry(lambda: transcribe_groq(audio_path), "transcription")

    compressed = audio_path.with_suffix(".compressed.mp3")
    print("  compressing audio...")
    _compress_audio(audio_path, compressed)
    if compressed.stat().st_size <= GROQ_UPLOAD_LIMIT_BYTES:
        print(f"  transcribing {compressed.stat().st_size} bytes...")
        return call_with_groq_retry(lambda: transcribe_groq(compressed), "transcription")

    print(f"  chunking {compressed.stat().st_size} bytes...")
    with tempfile.TemporaryDirectory() as tmp:
        chunks = _split_audio(compressed, Path(tmp))
        parts = []
        for index, chunk in enumerate(chunks, start=1):
            print(f"  transcribing chunk {index}/{len(chunks)}...")
            parts.append(call_with_groq_retry(lambda path=chunk: transcribe_groq(path), "transcription"))
            time.sleep(groq_pause_seconds())
        return "\n".join(part.strip() for part in parts if part and part.strip())


def _unique_lesson_id(date_text: str, title: str, data_dir: Path, identifier: str) -> tuple[str | None, str]:
    clean = re.sub(r"\s*\([^)]*\)\s*$", "", title).strip() or title.strip()
    slug = slugify(clean) or slugify(identifier) or "sermon"
    lesson_id = f"{date_text}-{slug}"
    path = data_dir / f"{lesson_id}.json"
    if not path.exists():
        return lesson_id, ""
    try:
        existing = json.loads(path.read_text())
    except Exception as exc:
        return None, f"id {lesson_id} exists but could not be read ({exc})"
    if isinstance(existing, dict) and _lesson_has_identifier(existing, identifier):
        return None, f"already imported as {lesson_id}"
    return None, f"id {lesson_id} already belongs to another lesson; not overwritten"


def import_one(row: dict, data_dir: Path) -> tuple[str, str]:
    """Import one manifest row. Returns (status, detail). Status is imported, skipped, or failed."""
    identifier = row.get("identifier") or ""
    parsed = real_date(row.get("parsed_date"))
    if not parsed:
        return "skipped", "manifest row has no sermon date"
    if not row.get("mp3_url"):
        return "failed", "manifest row has no mp3 url"
    already = _already_imported(data_dir, identifier)
    if already:
        return "skipped", f"already imported as {already}"

    try:
        with tempfile.TemporaryDirectory() as tmp:
            audio_path = Path(tmp) / "audio.mp3"
            print(f"  downloading {row['mp3_url']}")
            download_audio(row["mp3_url"], audio_path)
            transcript = transcribe_archive_audio(audio_path)
        if not isinstance(transcript, str) or not transcript.strip():
            return "failed", "transcription was empty"
        time.sleep(groq_pause_seconds())
        description = (
            f"Original filename: {row.get('original_filename') or ''}\n"
            f"Archive title: {row.get('title') or ''}\n"
            f"Parsed sermon date: {parsed}\n"
            f"Session: {row.get('session') or ''}"
        )
        print("  analyzing metadata...")
        analysis = call_with_groq_retry(
            lambda: analyze_with_groq(transcript, description, parsed),
            "metadata",
        )
        time.sleep(groq_pause_seconds())
        ep = {
            "title": row.get("title") or identifier,
            "pubDate": parsed,
            "description": description,
            "audio_url": row.get("mp3_url") or "",
            "link": "",
        }
        lesson = build_lesson(ep, analysis if isinstance(analysis, dict) else {}, transcript)
        lesson.pop("soundcloud_url", None)
        lesson["date"] = parsed
        if row.get("session") in {"AM", "PM"}:
            lesson["session"] = row["session"]
        elif lesson.get("session") not in {"AM", "PM", "SS"}:
            lesson["session"] = None
        lesson["archive_url"] = row.get("archive_url") or details_url(identifier)
        title = lesson.get("title") or row.get("title") or identifier
        lesson_id, collision = _unique_lesson_id(parsed, title, data_dir, identifier)
        if lesson_id is None:
            return "skipped", collision
        lesson["id"] = lesson_id
        lesson = format_lesson_record(lesson)
        # Formatting keeps the caller's id. Re-apply the archive fields in case
        # a future formatter copies only a subset of keys.
        lesson["id"] = lesson_id
        lesson["date"] = parsed
        lesson.pop("soundcloud_url", None)
        lesson["archive_url"] = row.get("archive_url") or details_url(identifier)
        # build_lesson already folds aliases. Apply the maps again at the write
        # so the archive lesson cannot keep an old series, speaker, topic, or book name.
        if "series" in lesson:
            lesson["series"] = canonical_series(lesson.get("series"))
        if "speaker" in lesson:
            lesson["speaker"] = canonical_speaker(lesson.get("speaker"))
        apply_topic_and_book_aliases(lesson)
        out = data_dir / f"{lesson_id}.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(lesson, indent=2, ensure_ascii=False) + "\n")
        print(f"  wrote {out}")
        write_lesson_page(lesson, data_dir, overwrite=False)
        return "imported", lesson_id
    except Exception as exc:
        return "failed", str(exc)


def run_import(manifest: dict, data_dir: Path, limit: int, dry_run: bool) -> int:
    pending = select_rows(manifest, IMPORT)
    remaining_before = []
    for row in pending:
        if _already_imported(data_dir, row.get("identifier") or ""):
            continue
        remaining_before.append(row)
    print(
        f"{len(pending)} import row(s) in the manifest; "
        f"{len(remaining_before)} not yet in the library. Oldest first."
    )
    if not remaining_before:
        publish_counts("Archive import", {
            "imported": 0, "date-filled": 0, "skipped": 0, "failed": 0, "remaining": 0,
        })
        return 0
    preview = remaining_before if limit < 0 else remaining_before[: max(limit, 0)]
    for row in preview:
        print(f"PENDING\t{row.get('parsed_date')}\t{row.get('identifier')}\t{row.get('title')}")
    if dry_run:
        print("Dry run: no downloads and no files written.")
        publish_counts("Archive import", {
            "imported": 0,
            "date-filled": 0,
            "skipped": 0,
            "failed": 0,
            "remaining": len(remaining_before),
        })
        return 0
    if not os.environ.get("GROQ_API_KEY"):
        print("ERROR: GROQ_API_KEY is not set. The archive import needs it for transcription.", file=sys.stderr)
        return 1

    imported: list[str] = []
    skipped: list[tuple[str, str]] = []
    failed: list[tuple[str, str]] = []
    for row in remaining_before:
        if len(imported) >= limit:
            break
        label = row.get("identifier") or "item"
        print(f"Importing {label}")
        status, detail = import_one(row, data_dir)
        if status == "imported":
            imported.append(detail)
        elif status == "skipped":
            skipped.append((label, detail))
            print(f"SKIP\t{label}\t{detail}", file=sys.stderr)
        else:
            failed.append((label, detail))
            print(f"FAIL\t{label}\t{detail}", file=sys.stderr)

    if imported:
        rebuild_data_js(data_dir)
    still = 0
    for row in remaining_before:
        if not _already_imported(data_dir, row.get("identifier") or ""):
            still += 1
    details = []
    if skipped:
        details.extend(["### Skipped", ""])
        details.extend(f"- `{label}`: {reason}" for label, reason in skipped)
    if failed:
        details.extend(["### Failed", ""])
        details.extend(f"- `{label}`: {reason}" for label, reason in failed)
    publish_counts("Archive import", {
        "imported": len(imported),
        "date-filled": 0,
        "skipped": len(skipped),
        "failed": len(failed),
        "remaining": still,
    }, details)
    if not imported and (skipped or failed):
        return 1
    return 0


def _date_fill_done(lesson: dict, row: dict) -> bool:
    parsed = real_date(row.get("parsed_date"))
    if not parsed or real_date(lesson.get("date")) != parsed:
        return False
    return _lesson_has_identifier(lesson, row.get("identifier") or "")


def apply_date_fill(row: dict, data_dir: Path) -> tuple[str, str]:
    library_id = row.get("library_id") or ""
    parsed = real_date(row.get("parsed_date"))
    identifier = row.get("identifier") or ""
    if not library_id or not parsed:
        return "failed", "date-fill row is missing a library id or a sermon date"
    path = data_dir / f"{library_id}.json"
    if not path.exists():
        return "failed", f"{library_id}.json is not in the library"
    try:
        lesson = json.loads(path.read_text())
    except Exception as exc:
        return "failed", f"could not read {library_id}.json ({exc})"
    if not isinstance(lesson, dict):
        return "failed", f"{library_id}.json is not an object"
    if _date_fill_done(lesson, row):
        return "skipped", "date and archive_url are already set"
    current = real_date(lesson.get("date"))
    if current and current != parsed:
        return "skipped", f"library lesson already has date {current}; left unchanged"
    if not current:
        lesson["date"] = parsed
    archive_url = row.get("archive_url") or details_url(identifier)
    if not lesson.get("archive_url"):
        lesson["archive_url"] = archive_url
    session = row.get("session")
    if session in {"AM", "PM"} and not str(lesson.get("session") or "").strip():
        lesson["session"] = session
    path.write_text(json.dumps(lesson, indent=2, ensure_ascii=False) + "\n")
    write_lesson_page(lesson, data_dir, overwrite=True)
    return "date-filled", library_id


def run_date_fill(manifest: dict, data_dir: Path, limit: int, dry_run: bool) -> int:
    rows = select_rows(manifest, DATE_FILL)
    pending = []
    for row in rows:
        library_id = row.get("library_id") or ""
        path = data_dir / f"{library_id}.json"
        if path.exists():
            try:
                lesson = json.loads(path.read_text())
            except Exception:
                lesson = {}
            if isinstance(lesson, dict) and _date_fill_done(lesson, row):
                continue
        pending.append(row)
    print(f"{len(rows)} date-fill row(s); {len(pending)} not yet applied. Oldest first.")
    if not pending:
        publish_counts("Archive date fill", {
            "imported": 0, "date-filled": 0, "skipped": 0, "failed": 0, "remaining": 0,
        })
        return 0
    for row in pending[:limit]:
        print(f"PENDING\t{row.get('parsed_date')}\t{row.get('library_id')}\t{row.get('identifier')}")
    if dry_run:
        print("Dry run: no files written.")
        publish_counts("Archive date fill", {
            "imported": 0,
            "date-filled": 0,
            "skipped": 0,
            "failed": 0,
            "remaining": len(pending),
        })
        return 0

    filled: list[str] = []
    skipped: list[tuple[str, str]] = []
    failed: list[tuple[str, str]] = []
    for row in pending:
        if len(filled) >= limit:
            break
        label = row.get("library_id") or row.get("identifier") or "item"
        status, detail = apply_date_fill(row, data_dir)
        if status == "date-filled":
            filled.append(detail)
            print(f"  date-filled {detail}")
        elif status == "skipped":
            skipped.append((label, detail))
            print(f"SKIP\t{label}\t{detail}", file=sys.stderr)
        else:
            failed.append((label, detail))
            print(f"FAIL\t{label}\t{detail}", file=sys.stderr)
    if filled:
        rebuild_data_js(data_dir)
    still = 0
    for row in pending:
        library_id = row.get("library_id") or ""
        path = data_dir / f"{library_id}.json"
        if not path.exists():
            still += 1
            continue
        try:
            lesson = json.loads(path.read_text())
        except Exception:
            still += 1
            continue
        if not (isinstance(lesson, dict) and _date_fill_done(lesson, row)):
            still += 1
    details = []
    if skipped:
        details.extend(["### Skipped", ""])
        details.extend(f"- `{label}`: {reason}" for label, reason in skipped)
    if failed:
        details.extend(["### Failed", ""])
        details.extend(f"- `{label}`: {reason}" for label, reason in failed)
    publish_counts("Archive date fill", {
        "imported": 0,
        "date-filled": len(filled),
        "skipped": len(skipped),
        "failed": len(failed),
        "remaining": still,
    }, details)
    if not filled and (skipped or failed):
        return 1
    return 0


def run_manifest(data_dir: Path, out_path: Path, scrape_file: str = "", metadata_cache: str = "") -> int:
    library = load_library(data_dir)
    print(f"Library lessons: {len(library)}")
    items = scrape_archive_items(scrape_file)
    metadatas = {}
    failures = 0
    for index, item in enumerate(items, start=1):
        identifier = item.get("identifier") or ""
        if not identifier:
            continue
        try:
            metadatas[identifier] = fetch_item_metadata(identifier, metadata_cache)
        except Exception as exc:
            failures += 1
            print(f"WARNING: {identifier}: {exc}", file=sys.stderr)
        if index % 200 == 0:
            print(f"Metadata {index}/{len(items)}")
    manifest = build_manifest(library, items, metadatas)
    csv_path = save_manifest(manifest, out_path)
    counts = manifest["counts"]
    print(f"Wrote {out_path}")
    print(f"Wrote {csv_path}")
    publish_counts("Archive manifest", counts)
    if failures:
        print(f"WARNING: {failures} metadata fetch(es) failed and were flagged skip-uncertain")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build or apply the archive.org sermon manifest")
    parser.add_argument("--mode", choices=("manifest", "date-fill", "import"), required=True)
    parser.add_argument("--data-dir", default=os.environ.get("DATA_DIR", "data"))
    parser.add_argument("--manifest", default="archive-import/manifest.json")
    parser.add_argument("--limit", type=int, default=50)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--scrape-file", default="", help="Use a saved scrape response instead of the network")
    parser.add_argument("--metadata-cache", default=os.environ.get("ARCHIVE_METADATA_CACHE", ""))
    args = parser.parse_args(argv)
    if args.limit < 0:
        print("ERROR: --limit must be zero or greater", file=sys.stderr)
        return 2
    data_dir = Path(args.data_dir)
    manifest_path = Path(args.manifest)
    if args.mode == "manifest":
        return run_manifest(data_dir, manifest_path, args.scrape_file, args.metadata_cache)
    manifest = load_manifest(manifest_path)
    if args.mode == "date-fill":
        return run_date_fill(manifest, data_dir, args.limit, args.dry_run)
    return run_import(manifest, data_dir, args.limit, args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
