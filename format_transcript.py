#!/usr/bin/env python3
"""
format_transcript.py

Turn a sermon transcript into markdown without letting the model rewrite it.

The model returns JSON edits only: a verbatim anchor where the sermon proper
begins, verbatim anchors where paragraphs begin, and outline indexes for
`##` headers. Python applies those edits to the original string. The retained
words, ignoring whitespace and the inserted header lines, must equal the
original from the cut point on. A mismatch leaves the record unchanged.

Records that already use `##` headers keep those headers and paragraph breaks.
Only a leading liturgy or scripture-reading section is removed.

Environment variables:
  ANTHROPIC_API_KEY  - If unset, the weekly run skips formatting.
  ANTHROPIC_MODEL    - Defaults to claude-haiku-5-5.
  ANTHROPIC_EFFORT   - Defaults to low. Haiku 5.5 rejects temperature.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass


DEFAULT_MODEL = "claude-haiku-5-5"
FORMATTER_VERSION = "1"
ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_VERSION = "2026-10-21"
DEFAULT_EFFORT = "low"

# Opening liturgy and the oral reading sit at the front of the recording.
# A longer cut is the sermon itself, so it is refused.
MAX_PREAMBLE_CUT = 6000
MAX_PREAMBLE_FRACTION = 0.45
PREAMBLE_WINDOW = 9000
DEFAULT_CHUNK_CHARS = 8000
MIN_PARAGRAPH_GAP = 40
API_ATTEMPTS = 5
API_TIMEOUT = 180

# Phrases that mark the opening of a service, not a later mention in the sermon.
_OPENING_CUES = (
    "remain standing",
    "please stand",
    "if you're able",
    "if you are able",
    "reading of god's word",
    "reading of the word",
    "reading of scripture",
    "this is the word of the lord",
    "this is the word of our lord",
    "please be seated",
    "you may be seated",
    "you may sit",
    "let us pray",
    "let's pray",
    "opening prayer",
    "scripture reading",
    "thanks be to god",
)
# A cut has to land as the preamble ends, not thousands of characters later.
_END_CUES = (
    "please be seated",
    "you may be seated",
    "you may sit",
    "this is the word of the lord",
    "this is the word of our lord",
    "thanks be to god",
    "let us pray",
    "let's pray",
    "opening prayer",
    "scripture reading",
    "amen",
)
_READING_HEADER = re.compile(
    r"##\s+(scripture(\s+reading)?|reading\b|opening prayer)\b",
    re.IGNORECASE,
)
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_RETRY_STATUSES = {408, 409, 429, 500, 502, 503, 504, 529}

_warned_missing_key = False


class FormatRejected(Exception):
    """The edits would have changed the preacher's words, or were not safe to apply."""


class _Truncated(Exception):
    """The Messages response stopped because it hit max_tokens."""


@dataclass
class FormatResult:
    transcript: str
    transcript_raw: str
    formatted: str
    cut: int
    header_count: int
    paragraph_count: int
    preserved_structure: bool


def api_key() -> str:
    return os.environ.get("ANTHROPIC_API_KEY", "").strip()


def current_model() -> str:
    return os.environ.get("ANTHROPIC_MODEL", "").strip() or DEFAULT_MODEL


def formatted_marker(model: str | None = None) -> str:
    return f"{model or current_model()}/{FORMATTER_VERSION}"


def is_formatted(lesson: dict) -> bool:
    value = lesson.get("formatted") if isinstance(lesson, dict) else None
    return isinstance(value, str) and bool(value.strip())


def is_iso_date(value) -> bool:
    return isinstance(value, str) and _DATE.fullmatch(value) is not None


def newest_first_key(lesson: dict):
    """Real YYYY-MM-DD dates, newest first. Null, blank, and Unknown dates last."""
    date = lesson.get("date")
    ident = lesson.get("id") or ""
    if is_iso_date(date):
        year, month, day = (int(part) for part in date.split("-"))
        return (0, -year, -month, -day, ident)
    return (1, ident)


def outline_titles(outline) -> list[str]:
    """Header text is the outline title, whether the item is an object or a string."""
    titles = []
    for item in outline or []:
        if isinstance(item, str):
            title = item.strip()
        elif isinstance(item, dict):
            raw = item.get("title")
            title = raw.strip() if isinstance(raw, str) else ""
        else:
            continue
        if title and "\n" not in title and "\r" not in title:
            titles.append(title)
    return titles


def scripture_labels(references) -> list[str]:
    labels = []
    for item in references or []:
        if isinstance(item, str) and item.strip():
            labels.append(item.strip())
        elif isinstance(item, dict):
            reference = item.get("reference")
            if isinstance(reference, str) and reference.strip():
                labels.append(reference.strip())
    return labels


def source_transcript(lesson: dict) -> str:
    """Prefer the stored original so a cleared `formatted` flag redoes the raw text."""
    raw = lesson.get("transcript_raw") if isinstance(lesson, dict) else None
    if isinstance(raw, str) and raw.strip():
        return raw
    text = lesson.get("transcript") if isinstance(lesson, dict) else None
    return text if isinstance(text, str) else ""


def has_existing_structure(text: str) -> bool:
    return re.search(r"(?m)^## ", text) is not None


def clean_anchor(value) -> str:
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        text = text[1:-1].strip()
    return text


def _word_boundary(text: str, pos: int) -> bool:
    if pos < 0 or pos > len(text):
        return False
    if pos == 0:
        return True
    previous = text[pos - 1]
    return not (previous.isalnum() or previous in "'’")


def find_anchor(text: str, anchor: str, start: int, end: int) -> int | None:
    """First verbatim match in [start, end). Whitespace between words may differ."""
    anchor = clean_anchor(anchor)
    if not anchor or start >= end:
        return None
    end = min(end, len(text))
    window_start = max(0, start)
    exact_from = window_start
    while True:
        found = text.find(anchor, exact_from, end)
        if found < 0:
            break
        if _word_boundary(text, found):
            return found
        exact_from = found + 1
    tokens = anchor.split()
    if len(tokens) < 2:
        return None
    pattern = re.compile(r"\s+".join(re.escape(token) for token in tokens))
    match = pattern.search(text, window_start, end)
    while match:
        if _word_boundary(text, match.start()):
            return match.start()
        match = pattern.search(text, match.start() + 1, end)
    return None


def _opening_signal(prefix: str) -> bool:
    head = prefix[:2500].lower()
    if any(cue in head for cue in _OPENING_CUES):
        return True
    return _READING_HEADER.match(prefix.lstrip()) is not None


def _ends_at_preamble(text: str, cut: int) -> bool:
    tail = text[max(0, cut - 800):cut].lower()
    if any(cue in tail for cue in _END_CUES):
        return True
    # The kept text is the next markdown section. "## " is three characters.
    return text.startswith("## ", cut) or text.startswith("\n## ", cut)


def _preserve_cut_keeps_real_headers(prefix: str) -> bool:
    """A structured transcript may lose a leading reading section, not a sermon section."""
    for header in re.findall(r"(?m)^## .+", prefix):
        if _READING_HEADER.match(header) is None:
            return False
    return True


def accept_cut(text: str, cut: int, *, preserve: bool) -> tuple[int, str]:
    """Return the cut to apply, and a reason when a proposed cut was refused."""
    if cut <= 0:
        return 0, ""
    if cut > len(text):
        return 0, "anchor was past the end of the transcript"
    if cut > MAX_PREAMBLE_CUT:
        return 0, f"proposed cut is {cut} characters; preamble cuts stop at {MAX_PREAMBLE_CUT}"
    if cut > len(text) * MAX_PREAMBLE_FRACTION:
        return 0, "proposed cut removes more than 45% of the transcript"
    prefix = text[:cut]
    if not _opening_signal(prefix):
        return 0, "no opening liturgy or scripture-reading cue before the anchor"
    if not _ends_at_preamble(text, cut):
        return 0, "the anchor is not at the end of the opening liturgy or reading"
    if preserve and not _preserve_cut_keeps_real_headers(prefix):
        return 0, "the cut would remove an existing sermon section header"
    return cut, ""


def iter_chunks(text: str, start: int, end: int, size: int):
    """Yield [start, end) slices, breaking on whitespace so a word stays in one slice."""
    size = max(int(size), 500)
    pos = max(0, start)
    end = min(len(text), end)
    while pos < end:
        limit = min(end, pos + size)
        if limit < end:
            space = text.rfind(" ", pos + size // 2, limit)
            newline = text.rfind("\n", pos + size // 2, limit)
            boundary = max(space, newline)
            if boundary > pos:
                limit = boundary + 1
        if limit <= pos:
            limit = min(end, pos + size)
        yield pos, limit
        pos = limit


def _collapse(text: str) -> str:
    return re.sub(r"\s+", "", text)


def _without_inserted_headers(text: str, titles: list[str]) -> str:
    if not titles:
        return text
    exact = {f"## {title}" for title in titles}
    kept = [line for line in text.split("\n") if line.strip() not in exact]
    return "\n".join(kept)


def assert_verbatim(original: str, cut: int, formatted: str, inserted_titles: list[str], *, exact: bool) -> None:
    """Retained words must be the original words from the cut point on."""
    if exact:
        if formatted != original[cut:]:
            raise FormatRejected("preserved transcript was not an exact cut of the original")
        return
    got = _collapse(_without_inserted_headers(formatted, inserted_titles))
    expected = _collapse(original[cut:])
    if got == expected:
        return
    limit = min(len(got), len(expected))
    mismatch = next((i for i in range(limit) if got[i] != expected[i]), limit)
    raise FormatRejected(
        "retained text does not match the original from the cut point "
        f"(collapsed length {len(got)} vs {len(expected)}, first difference at {mismatch})"
    )


def _normalize_markdown(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip() + "\n"


def assemble(original: str, cut: int, break_positions: list[int], header_at: dict[int, str]) -> str:
    """Insert blank lines and `##` headers. Every other character is copied."""
    events: list[tuple[int, str, str | None]] = []
    for pos in break_positions:
        if cut < pos < len(original):
            events.append((pos, "break", None))
    for pos, title in header_at.items():
        if cut <= pos < len(original):
            events.append((pos, "header", title))
    events.sort(key=lambda item: (item[0], 0 if item[1] == "header" else 1))
    chosen: list[tuple[int, str, str | None]] = []
    seen: set[int] = set()
    for pos, kind, title in events:
        if pos in seen:
            continue
        seen.add(pos)
        chosen.append((pos, kind, title))
    parts: list[str] = []
    cursor = cut
    for pos, kind, title in chosen:
        parts.append(original[cursor:pos])
        if kind == "header":
            parts.append(f"\n\n## {title}\n\n")
        else:
            parts.append("\n\n")
        cursor = pos
    parts.append(original[cursor:])
    return _normalize_markdown("".join(parts))


PREAMBLE_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {"sermon_start_anchor": {"type": "string"}},
    "required": ["sermon_start_anchor"],
}
STRUCTURE_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "paragraph_anchors": {"type": "array", "items": {"type": "string"}},
        "sections": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "outline_index": {"type": "integer"},
                    "anchor": {"type": "string"},
                },
                "required": ["outline_index", "anchor"],
            },
        },
    },
    "required": ["paragraph_anchors", "sections"],
}

_PREAMBLE_SYSTEM = """You find where a church sermon or Sunday school lesson proper begins.
You do not rewrite, paraphrase, summarize, or correct any words.
Return JSON only.

Remove a leading preamble only when it is clearly there. The preamble is the opening liturgy ("if you're able, remain standing", "turn to ... for the reading of God's Word", a sit-down cue such as "please be seated"), the oral scripture reading, and the short opening prayer through Amen. The passage is already stored in scripture_references.

Be conservative. If the transcript already starts at the message, or you are not sure where the preamble ends, return an empty sermon_start_anchor. Never choose a point in the middle or at the end. Do not remove announcements, illustrations, or the message.

sermon_start_anchor is the first words of the text to keep, copied verbatim (same spelling, punctuation, and capitalization). Copy 8 to 16 words when you can. An empty string means cut nothing."""

_PRESERVE_EXTRA = """This transcript is already divided into "## " sections and paragraphs. Keep them.
If the only leading material is a scripture-reading or opening-prayer section, set sermon_start_anchor to the next "## " header you are keeping, copied verbatim and including the "## ".
If the liturgy or reading is inside the first real section, return an empty anchor. Do not delete that section header."""

_STRUCTURE_SYSTEM = """You mark paragraph breaks and outline sections in one slice of a sermon transcript.
You do not rewrite, paraphrase, summarize, correct, or delete any words.
Return JSON only.

paragraph_anchors are the first 6 to 12 words of each new paragraph, in order, copied verbatim from the slice. Skip the opening words of the slice. A paragraph is a few sentences of one thought. Every anchor must appear in the slice.

sections mark where an outline section begins inside this slice. outline_index is the number from the list below. anchor is the first 8 to 16 words of that section, copied verbatim from the slice. Include a section only when its beginning is in this slice. Keep indexes increasing. Do not invent a section. The program writes the "## " title from the outline; do not put the title in the anchor unless those exact words already begin the section in the slice."""


def _preamble_user(prefix: str, titles: list[str], scripture: list[str], *, preserve: bool) -> str:
    lines = []
    if titles:
        lines.append("Outline titles already chosen for this lesson:")
        lines.extend(f"{index}. {title}" for index, title in enumerate(titles))
    if scripture:
        lines.append("Scripture already recorded: " + "; ".join(scripture))
    lines.append("Copy sermon_start_anchor from the transcript only.")
    lines.append("----- TRANSCRIPT START -----")
    lines.append(prefix)
    lines.append("----- END TRANSCRIPT START -----")
    return "\n".join(lines)


def _structure_user(slice_text: str, titles: list[str], pending: list[int], scripture: list[str]) -> str:
    lines = ["Outline sections that still need a header:"]
    if pending:
        lines.extend(f"{index}. {titles[index]}" for index in pending)
    else:
        lines.append("(none; return an empty sections array)")
    if scripture:
        lines.append("Scripture already recorded: " + "; ".join(scripture))
    lines.append("Copy every anchor from the slice only.")
    lines.append("----- TRANSCRIPT SLICE -----")
    lines.append(slice_text)
    lines.append("----- END SLICE -----")
    return "\n".join(lines)


def _anchor_words(anchor: str) -> int:
    return len(anchor.split())


def _place_paragraphs(text: str, anchors, start: int, end: int, breaks: list[int]) -> None:
    cursor = start
    for raw in anchors or []:
        anchor = clean_anchor(raw)
        if _anchor_words(anchor) < 4:
            continue
        pos = find_anchor(text, anchor, cursor, end)
        if pos is None or pos <= start:
            continue
        # An overlapping slice can see a break the previous slice already placed.
        if breaks and pos <= breaks[-1]:
            continue
        if breaks and pos - breaks[-1] < MIN_PARAGRAPH_GAP:
            cursor = pos + 1
            continue
        breaks.append(pos)
        cursor = pos + 1


def _place_sections(text: str, sections, titles: list[str], start: int, end: int, placed: list[tuple[int, int]]) -> None:
    last_index = placed[-1][0] if placed else -1
    cursor = start
    if placed:
        cursor = max(cursor, placed[-1][1] + 1)
    for item in sections or []:
        if not isinstance(item, dict):
            continue
        index = item.get("outline_index")
        if isinstance(index, bool) or not isinstance(index, int):
            continue
        if index <= last_index or index >= len(titles):
            continue
        anchor = clean_anchor(item.get("anchor"))
        if _anchor_words(anchor) < 4:
            continue
        pos = find_anchor(text, anchor, cursor, end)
        if pos is None:
            continue
        placed.append((index, pos))
        last_index = index
        cursor = pos + 1


def format_transcript(
    transcript: str,
    outline,
    *,
    scripture_references=None,
    client,
    chunk_chars: int = DEFAULT_CHUNK_CHARS,
    model: str | None = None,
) -> FormatResult:
    """Apply model edits to `transcript`. Raises FormatRejected when the words would change."""
    titles = outline_titles(outline)
    scripture = scripture_labels(scripture_references)
    preserve = has_existing_structure(transcript)
    prefix_end = min(len(transcript), PREAMBLE_WINDOW)
    system = _PREAMBLE_SYSTEM + ("\n\n" + _PRESERVE_EXTRA if preserve else "")
    preamble = client.complete_json(
        system=system,
        user=_preamble_user(transcript[:prefix_end], titles, scripture, preserve=preserve),
        schema=PREAMBLE_SCHEMA,
        max_tokens=2048,
    )
    anchor = clean_anchor(preamble.get("sermon_start_anchor") if isinstance(preamble, dict) else "")
    cut = 0
    if anchor:
        found = find_anchor(transcript, anchor, 0, prefix_end)
        short_header = anchor.startswith("## ") and _anchor_words(anchor) >= 2
        if found is None:
            print("  preamble anchor was not in the transcript; cutting nothing", file=sys.stderr)
        elif _anchor_words(anchor) < 4 and not short_header:
            print("  preamble anchor was too short; cutting nothing", file=sys.stderr)
        else:
            cut, reason = accept_cut(transcript, found, preserve=preserve)
            if reason:
                print(f"  preamble anchor ignored ({reason}); cutting nothing", file=sys.stderr)

    if preserve:
        formatted = transcript[cut:]
        assert_verbatim(transcript, cut, formatted, [], exact=True)
        return FormatResult(
            transcript=formatted,
            transcript_raw=transcript,
            formatted=formatted_marker(model),
            cut=cut,
            header_count=0,
            paragraph_count=0,
            preserved_structure=True,
        )

    breaks: list[int] = []
    placed: list[tuple[int, int]] = []
    # Overlap the next slice a little so a section that starts on a chunk
    # boundary is still visible to the model. Duplicate anchors collapse later.
    overlap = 400
    for start, end in iter_chunks(transcript, cut, len(transcript), chunk_chars):
        if start >= end:
            continue
        slice_start = start if start == cut else max(cut, start - overlap)
        pending = [index for index in range(len(titles)) if not placed or index > placed[-1][0]]
        response = client.complete_json(
            system=_STRUCTURE_SYSTEM,
            user=_structure_user(transcript[slice_start:end], titles, pending, scripture),
            schema=STRUCTURE_SCHEMA,
            max_tokens=8192,
        )
        if not isinstance(response, dict):
            raise FormatRejected("structure response was not a JSON object")
        _place_paragraphs(
            transcript,
            response.get("paragraph_anchors"),
            slice_start,
            end,
            breaks,
        )
        _place_sections(
            transcript,
            response.get("sections"),
            titles,
            slice_start,
            end,
            placed,
        )

    header_at: dict[int, str] = {}
    inserted: list[str] = []
    indexes = [index for index, _ in placed]
    positions = [pos for _, pos in placed]
    if titles and indexes == list(range(len(titles))) and positions == sorted(set(positions)):
        header_at = {pos: titles[index] for index, pos in placed}
        inserted = [titles[index] for index, _ in placed]
    elif titles:
        print(
            "  outline headers were not all located in order; leaving section headers off",
            file=sys.stderr,
        )

    formatted = assemble(transcript, cut, breaks, header_at)
    assert_verbatim(transcript, cut, formatted, inserted, exact=False)
    return FormatResult(
        transcript=formatted,
        transcript_raw=transcript,
        formatted=formatted_marker(model),
        cut=cut,
        header_count=len(header_at),
        paragraph_count=len(breaks),
        preserved_structure=False,
    )


def _warn_missing_key() -> None:
    global _warned_missing_key
    if _warned_missing_key:
        return
    _warned_missing_key = True
    print(
        "WARNING: ANTHROPIC_API_KEY is not set; skipping transcript formatting. "
        "The sermon will be saved with its original transcript.",
        file=sys.stderr,
    )


def format_lesson_record(lesson: dict, *, client=None, chunk_chars: int = DEFAULT_CHUNK_CHARS, reraise: bool = False) -> dict:
    """Return a new record with transcript_raw, formatted markdown, and a formatted marker.

    The input record is returned unchanged when the key is missing, the record is
    already formatted, or the edits are rejected. Callers can keep writing the sermon.
    The backfill passes reraise=True so it can skip that record and continue the batch.
    """
    if not isinstance(lesson, dict) or is_formatted(lesson):
        return lesson
    source = source_transcript(lesson)
    if not source.strip():
        return lesson
    if client is None and not api_key():
        _warn_missing_key()
        return lesson
    label = lesson.get("id") or lesson.get("title") or "lesson"
    print(f"  formatting transcript for {label}...")
    try:
        result = format_transcript(
            source,
            lesson.get("outline"),
            scripture_references=lesson.get("scripture_references"),
            client=client or AnthropicClient(),
            chunk_chars=chunk_chars,
            model=current_model(),
        )
    except Exception as exc:
        print(
            f"WARNING: transcript formatting failed for {label} ({exc}); leaving the transcript unchanged",
            file=sys.stderr,
        )
        if reraise:
            raise
        return lesson
    print(
        f"  formatted {label}: cut {result.cut} characters, "
        f"{result.header_count} headers, {result.paragraph_count} paragraph breaks"
        + (" (kept existing headers)" if result.preserved_structure else "")
    )
    updated = dict(lesson)
    updated["transcript"] = result.transcript
    updated["transcript_raw"] = result.transcript_raw
    updated["formatted"] = result.formatted
    return updated


def _header_value(headers, name: str) -> str | None:
    if headers is None:
        return None
    try:
        value = headers.get(name)
    except Exception:
        return None
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _retry_after_seconds(headers) -> float | None:
    raw = _header_value(headers, "retry-after") or _header_value(headers, "Retry-After")
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _error_type(body: str) -> str:
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        payload = None
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict) and isinstance(error.get("type"), str):
            return error["type"]
    lowered = body.lower()
    if "overloaded" in lowered:
        return "overloaded_error"
    if "rate_limit" in lowered or "rate limit" in lowered or "too many requests" in lowered:
        return "rate_limit_error"
    return ""


def urllib_send(url: str, headers: dict, payload: bytes, timeout: int):
    request = urllib.request.Request(url, data=payload, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.headers, response.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read() if exc.fp is not None else b""
        return exc.code, exc.headers, detail


class AnthropicClient:
    """Messages API client. Retries 429 and overload with backoff. No temperature."""

    def __init__(self, *, send=None, sleep=None, max_attempts: int = API_ATTEMPTS):
        self._send = send or urllib_send
        self._sleep = sleep or time.sleep
        self._max_attempts = max(1, max_attempts)

    def complete_json(self, *, system: str, user: str, schema: dict, max_tokens: int) -> dict:
        key = api_key()
        if not key:
            raise RuntimeError("ANTHROPIC_API_KEY is not set")
        effort = os.environ.get("ANTHROPIC_EFFORT", "").strip() or DEFAULT_EFFORT
        body = {
            "model": current_model(),
            "max_tokens": max_tokens,
            "system": system,
            "messages": [{"role": "user", "content": user}],
            "output_config": {
                "effort": effort,
                "format": {"type": "json_schema", "schema": schema},
            },
        }
        headers = {
            "content-type": "application/json",
            "x-api-key": key,
            "anthropic-version": ANTHROPIC_VERSION,
        }
        limit = max_tokens
        grew_limit = False
        for attempt in range(1, self._max_attempts + 1):
            body["max_tokens"] = limit
            payload = json.dumps(body).encode("utf-8")
            try:
                status, response_headers, raw = self._send(ANTHROPIC_URL, headers, payload, API_TIMEOUT)
            except urllib.error.URLError as exc:
                status, response_headers, raw = 0, {}, str(exc).encode()
            if status == 200:
                try:
                    return self._parse_message(raw)
                except _Truncated:
                    if grew_limit or attempt >= self._max_attempts:
                        raise FormatRejected("Anthropic response was truncated at max_tokens")
                    grew_limit = True
                    limit = min(limit * 2, 16000)
                    print(
                        f"  Anthropic response hit max_tokens; retrying with max_tokens={limit}",
                        file=sys.stderr,
                    )
                    continue
            retry, wait = self._should_retry(status, response_headers, raw, attempt)
            if not retry or attempt >= self._max_attempts:
                snippet = raw[:300].decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)[:300]
                raise RuntimeError(f"Anthropic API error {status}: {snippet}")
            print(
                f"  Anthropic HTTP {status} (attempt {attempt}/{self._max_attempts}); waiting {wait:.1f}s",
                file=sys.stderr,
            )
            self._sleep(wait)
        raise RuntimeError("Anthropic API failed")

    def _parse_message(self, raw: bytes) -> dict:
        try:
            payload = json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise FormatRejected("Anthropic response was not JSON") from exc
        # Thinking tokens count toward max_tokens. One larger retry happens in complete_json.
        if payload.get("stop_reason") == "max_tokens":
            raise _Truncated()
        parts = []
        for block in payload.get("content") or []:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(block.get("text") or "")
        text = "".join(parts).strip()
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            raise FormatRejected("model text was not JSON") from exc
        if not isinstance(parsed, dict):
            raise FormatRejected("model JSON was not an object")
        return parsed

    def _should_retry(self, status: int, headers, raw: bytes, attempt: int) -> tuple[bool, float]:
        body = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
        error_type = _error_type(body)
        # 429 and 529 are the rate-limit and overload responses. Other 5xx and
        # connection failures get the same backoff so one blip does not drop a sermon.
        retryable = status in _RETRY_STATUSES or status == 0 or error_type in {
            "overloaded_error",
            "rate_limit_error",
            "api_error",
            "timeout_error",
        }
        if not retryable:
            return False, 0.0
        wait = _retry_after_seconds(headers)
        if wait is None:
            wait = float(min(2 ** attempt, 60))
        return True, min(max(wait, 0.0), 180.0)


def rebuild_data_js(data_dir) -> int:
    """Rebuild js/data.js the way generate.yml does, without either transcript field.

    The catalog is the lesson list with `transcript` removed. `transcript_raw`
    is the same size as the transcript, so it is removed too. Sort and file
    shape match the weekly workflow.
    """
    from datetime import datetime, timezone
    from pathlib import Path

    data_dir = Path(data_dir)
    lessons = []
    for path in sorted(data_dir.glob("*.json")):
        try:
            stored = json.loads(path.read_text())
        except Exception:
            continue
        if not isinstance(stored, dict):
            continue
        lesson = dict(stored)
        lesson.pop("transcript", None)
        lesson.pop("transcript_raw", None)
        lessons.append(lesson)
    lessons.sort(key=lambda lesson: lesson.get("date") or "0000-00-00", reverse=True)
    payload = {
        "generated": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
        "count": len(lessons),
        "lessons": lessons,
    }
    dest = data_dir.parent / "js" / "data.js"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(
        "// Auto-generated from data/*.json\nwindow.LIBRARY_DATA = "
        + json.dumps(payload, ensure_ascii=False)
        + ";\n"
    )
    print(f"Rebuilt data.js with {len(lessons)} lessons")
    return len(lessons)
