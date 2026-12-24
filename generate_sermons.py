#!/usr/bin/env python3
"""
generate_sermons.py

Polls the OBPC Lessons and Sermons RSS feeds, detects new episodes, and generates
JSON files matching the sermon-library schema. Each new JSON file also gets a
lesson/<id>.html page in the sermon-library format, unless that page already exists.

Usage:
  # Process any new episodes (requires GROQ_API_KEY for transcription)
  python generate_sermons.py

  # Dry-run: show what would be created
  python generate_sermons.py --dry-run

  # Force reprocess a specific episode by title fragment
  python generate_sermons.py --force "Thomas Aquinas"

Environment variables:
  GROQ_API_KEY       - Required for transcription (https://console.groq.com)
  ANTHROPIC_API_KEY  - Formats the transcript after metadata. If unset, the raw
                       transcript is kept and the run continues.
  ANTHROPIC_MODEL    - Haiku model id (default: claude-haiku-5-5)
  DATA_DIR           - Path to sermon-library/data/ (default: ./data)
  LESSON_DIR         - Path to sermon-library/lesson/ (default: sibling of DATA_DIR)
  RSS_URL            - Override RSS feed URL
"""

import argparse
import json
import os
import re
import sys
import tempfile
import time
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path

from format_transcript import format_lesson_record

# ── Configuration ──────────────────────────────────────────────
RSS_FEEDS = [
    # OBPC Lessons (Sunday school)
    "https://feeds.soundcloud.com/users/soundcloud:users:944857777/sounds.rss",
    # OBPC Sermons (worship services)
    "https://feeds.soundcloud.com/users/soundcloud:users:189943678/sounds.rss",
]
# Allow override via env for testing a single feed
if os.environ.get("RSS_URL"):
    RSS_FEEDS = [os.environ["RSS_URL"]]
DATA_DIR = Path(os.environ.get("DATA_DIR", "data"))
GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "")
# qwen/qwen3.8-27b on the on-demand tier allows 1000 output tokens per minute.
# Omitting max_tokens makes Groq request 2048 and reject the call with
# rate_limit_exceeded ("Request too large ... Requested 2048"). Stay under
# that cap. The prompt asks for short JSON: a full response at those limits
# is roughly 750 tokens, so 900 leaves room and is not truncated.
GROQ_MAX_TOKENS = 900
GROQ_RATE_LIMIT_ATTEMPTS = 3
GROQ_RATE_LIMIT_DEFAULT_WAIT = 60
# Honor a reset up to a few minutes; ignore a bad header that would stall the run.
GROQ_RATE_LIMIT_MAX_WAIT = 180

# LLM prompt for metadata extraction (works with Groq, OpenAI, etc.)
ANALYSIS_PROMPT = """You are processing a church sermon/Sunday school transcript.
Extract structured metadata and return ONLY valid JSON with this exact shape:

{
  "title": "string (clean title, no speaker in parentheses)",
  "speaker": "string (one canonical name and title, e.g. 'Pastor Tito Lyro', or \\"Unknown\\")",
  "date": "YYYY-MM-DD",
  "session": "AM" | "PM" | null,
  "series": "string or null",
  "series_part": number or null,
  "tags": [{"tag": "string", "source": "detected"}],
  "scripture_references": [
    {"reference": "Book Chapter:Verse", "type": "quoted"|"referenced", "source": "detected"}
  ],
  "outline": [
    {
      "title": "string",
      "subpoints": ["string"],
      "scripture": ["Book Chapter:Verse"]
    }
  ],
  "summary": "string (2 short paragraphs, about 80-100 words total, pastoral tone, no first person)"
}

Rules:
- Return concise JSON only. Keep every string short so the object is not cut off.
- speaker: use one canonical name and title for a known person. A list of canonical names follows these rules. If the transcript uses another title or spelling for that person, still write the canonical name. If the speaker is not named, use "Unknown".
- tags: 4-6 concise topics. Prefer theological terms, capitalized as a topic name (for example "Sanctification", "Sovereignty of God"). Do not invent series names as tags. Do not use a Bible book or chapter as a tag.
- scripture_references: at most 6 of the most important passages. Normalize to standard form (e.g. "1 Corinthians 15:12-28", not "1 Cor"). Cite a psalm as "Psalm 23", not "Psalms 23". Mark the primary text as "quoted".
- outline: 3-4 major points. Each point has a short title, 1-2 brief subpoints (one short sentence each), and at most 2 scripture references in that same book form.
- summary: exactly 2 short paragraphs (about 80-100 words together), accurate and suitable for a public library page.
- date: extract from transcript or description; if unknown use the RSS pubDate.

Transcript and description:
"""

# ── Helpers ────────────────────────────────────────────────────

def slugify(text: str) -> str:
    text = text.lower()
    text = re.sub(r"[^a-z0-9]+", "-", text)
    return text.strip("-")[:80]


def fetch_rss(url: str) -> list[dict]:
    """Return list of episode dicts from RSS."""
    req = urllib.request.Request(url, headers={"User-Agent": "sermon-library-generator/1.0"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = resp.read()
    root = ET.fromstring(data)
    ns = {"itunes": "http://www.itunes.com/dtds/podcast-1.0.dtd"}
    episodes = []
    for item in root.findall(".//item"):
        title = (item.findtext("title") or "").strip()
        pub = item.findtext("pubDate") or ""
        enclosure = item.find("enclosure")
        audio_url = enclosure.get("url") if enclosure is not None else ""
        desc = (item.findtext("description") or item.findtext("itunes:summary", namespaces=ns) or "").strip()
        link = (item.findtext("link") or "").strip()
        episodes.append({
            "title": title,
            "pubDate": pub,
            "audio_url": audio_url,
            "description": desc,
            "link": link,
            "guid": (item.findtext("guid") or title),
        })
    return episodes


def existing_ids(data_dir: Path) -> set[str]:
    """Return both filenames and SoundCloud URL slugs of existing lessons."""
    if not data_dir.exists():
        return set()
    ids = set()
    for p in data_dir.glob("*.json"):
        ids.add(p.stem)
        try:
            data = json.loads(p.read_text())
            sc = data.get("soundcloud_url") or ""
            if sc:
                ids.add(sc.rstrip("/").split("/")[-1])
        except Exception:
            pass
    return ids


def parse_date(pub_date: str) -> str:
    """Best-effort RFC 2822 → YYYY-MM-DD."""
    if not pub_date:
        return datetime.utcnow().strftime("%Y-%m-%d")
    # email.utils handles the common RSS date formats reliably
    try:
        from email.utils import parsedate_to_datetime
        dt = parsedate_to_datetime(pub_date)
        if dt:
            return dt.strftime("%Y-%m-%d")
    except Exception:
        pass
    for fmt in (
        "%a, %d %b %Y %H:%M:%S %z",
        "%a, %d %b %Y %H:%M:%S %Z",
        "%Y-%m-%d",
    ):
        try:
            return datetime.strptime(pub_date.strip(), fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return datetime.utcnow().strftime("%Y-%m-%d")


def download_audio(url: str, dest: Path) -> None:
    """Download audio using yt-dlp with options that avoid SoundCloud 403s."""
    import subprocess
    # Download original format (no ffmpeg conversion needed) and use a browser UA
    cmd = [
        "yt-dlp",
        "--no-playlist",
        "--format", "bestaudio/best",
        "-o", str(dest.with_suffix(".%(ext)s")),
        "--user-agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "--add-header", "Accept-Language:en-US,en;q=0.9",
        "--no-warnings",
        "--no-check-certificates",
        url,
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    if result.returncode != 0:
        err = (result.stderr or result.stdout or "").strip()
        raise RuntimeError(f"yt-dlp failed (url={url}): {err[:500]}")
    # Find the downloaded file and rename to dest
    candidates = list(dest.parent.glob(dest.stem + ".*"))
    if not candidates:
        raise RuntimeError(f"yt-dlp produced no output for {url}")
    # Prefer audio extensions
    audio_exts = {".mp3", ".m4a", ".opus", ".ogg", ".wav", ".aac"}
    chosen = next((c for c in candidates if c.suffix.lower() in audio_exts), candidates[0])
    if chosen != dest:
        chosen.rename(dest)


def transcribe_groq(audio_path: Path) -> str:
    """Transcribe with Groq Whisper via the official client.
    Compresses large files first to stay under the upload limit."""
    if not GROQ_API_KEY:
        raise RuntimeError("GROQ_API_KEY not set")
    import subprocess
    from groq import Groq

    # Compress to ~64 kbps mono if the file is large
    compressed = audio_path.with_suffix(".compressed.mp3")
    if audio_path.stat().st_size > 20 * 1024 * 1024:
        print("  compressing audio...")
        subprocess.run(
            [
                "ffmpeg", "-y", "-i", str(audio_path),
                "-ac", "1", "-ar", "16000", "-b:a", "64k",
                str(compressed),
            ],
            check=True, capture_output=True,
        )
        send_path = compressed
    else:
        send_path = audio_path

    client = Groq(api_key=GROQ_API_KEY)
    with open(send_path, "rb") as f:
        result = client.audio.transcriptions.create(
            file=(send_path.name, f),
            model="whisper-large-v3",
            response_format="text",
        )
    return result if isinstance(result, str) else getattr(result, "text", str(result))


def _is_rate_limit_error(exc: BaseException) -> bool:
    """True for Groq 429 / rate_limit_exceeded responses."""
    status = getattr(exc, "status_code", None)
    if status == 429 or status == "429":
        return True
    if type(exc).__name__ in {"RateLimitError", "TooManyRequestsError"}:
        return True
    text = str(exc).lower()
    return (
        "rate_limit_exceeded" in text
        or "rate limit" in text
        or "error code: 429" in text
        or "too many requests" in text
    )


def _header_value(exc: BaseException, name: str) -> str | None:
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None) if response is not None else None
    if headers is None:
        headers = getattr(exc, "headers", None)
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


def _parse_duration_seconds(raw: str) -> float | None:
    """Parse a Retry-After delta, a '20s' / '1m20s' / '250ms' span, or an HTTP date."""
    text = raw.strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        pass
    total = 0.0
    found = False
    # 'ms' before 'm'/'s' so "250ms" and "1m30s" both parse. No word boundary:
    # there is none between the "m" and the "30" in "1m30s".
    for match in re.finditer(r"(\d+(?:\.\d+)?)\s*(ms|h|m|s)", text, re.I):
        found = True
        value = float(match.group(1))
        unit = match.group(2).lower()
        total += value * {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0}[unit]
    if found:
        return total
    try:
        from email.utils import parsedate_to_datetime
        when = parsedate_to_datetime(text)
        if when is not None:
            return (when - datetime.now(when.tzinfo)).total_seconds()
    except Exception:
        pass
    return None


def _suggested_wait_from_message(text: str) -> str | None:
    match = re.search(
        r"try again in\s+((?:\d+(?:\.\d+)?\s*(?:ms|h|m|s)\s*)+)",
        text,
        re.I,
    )
    if not match:
        return None
    return match.group(1).strip()


def _retry_wait_seconds(exc: BaseException) -> float:
    """Honor Retry-After or the server's suggested wait; otherwise about 60s."""
    candidates = (
        _header_value(exc, "retry-after"),
        _suggested_wait_from_message(str(exc)),
        _header_value(exc, "x-ratelimit-reset-tokens"),
        _header_value(exc, "x-ratelimit-reset-requests"),
    )
    for raw in candidates:
        if not raw:
            continue
        seconds = _parse_duration_seconds(raw)
        if seconds is not None and seconds > 0:
            return min(seconds, float(GROQ_RATE_LIMIT_MAX_WAIT))
    return float(GROQ_RATE_LIMIT_DEFAULT_WAIT)


def _create_metadata_completion(client, prompt: str):
    """Call the metadata model, retrying 429s a few times before giving up."""
    for attempt in range(1, GROQ_RATE_LIMIT_ATTEMPTS + 1):
        try:
            return client.chat.completions.create(
                model="qwen/qwen3.8-27b",
                messages=[{"role": "user", "content": prompt}],
                temperature=0.2,
                max_tokens=GROQ_MAX_TOKENS,
                response_format={"type": "json_object"},
            )
        except Exception as exc:
            if not _is_rate_limit_error(exc) or attempt >= GROQ_RATE_LIMIT_ATTEMPTS:
                raise
            wait = _retry_wait_seconds(exc)
            print(
                f"  rate limited (attempt {attempt}/{GROQ_RATE_LIMIT_ATTEMPTS}); "
                f"waiting {wait:.1f}s before retry",
                file=sys.stderr,
                flush=True,
            )
            time.sleep(wait)
    raise RuntimeError("Groq metadata call failed")


def analyze_with_groq(transcript: str, description: str, rss_date: str) -> dict:
    """Call Groq LLM for structured metadata. Falls back to simple extraction if no key."""
    if not GROQ_API_KEY:
        # Minimal fallback so the script still produces a usable stub
        return {
            "title": description.split("\n")[0][:80] if description else "Untitled",
            "speaker": "Unknown",
            "date": rss_date,
            "session": None,
            "series": None,
            "series_part": None,
            "tags": [{"tag": "sermon", "source": "detected"}],
            "scripture_references": [],
            "outline": [],
            "summary": description[:500] if description else "",
        }

    from groq import Groq
    client = Groq(api_key=GROQ_API_KEY)
    prompt = metadata_prompt(description, transcript)
    result = _create_metadata_completion(client, prompt)
    content = result.choices[0].message.content or ""
    try:
        return json.loads(content)
    except json.JSONDecodeError as exc:
        finish = getattr(result.choices[0], "finish_reason", None)
        if finish == "length":
            raise RuntimeError(
                f"Groq metadata JSON was truncated at max_tokens={GROQ_MAX_TOKENS}"
            ) from exc
        raise


# Curly apostrophes and dash characters fold to ASCII so an alias matches the
# library string either way. The stored canonical name is written unchanged.
_SERIES_PUNCT = str.maketrans({
    "\u2018": "'",  # ‘
    "\u2019": "'",  # ’
    "\u02bc": "'",  # ʼ
    "\u2010": "-",  # ‐
    "\u2011": "-",  # ‑
    "\u2012": "-",  # ‒
    "\u2013": "-",  # –
    "\u2014": "-",  # —
    "\u2015": "-",  # ―
    "\u2212": "-",  # −
})
_SERIES_ALIASES = None


def series_match_key(value: str) -> str:
    """Exact series text, with apostrophe and dash variants folded."""
    return value.translate(_SERIES_PUNCT)


class SeriesAliases:
    """Old series name -> canonical name, in file order."""

    def __init__(self, entries: list[tuple[str, str]]):
        self.entries = entries
        self.by_key: dict[str, str] = {}
        self.key_name: dict[str, str] = {}
        for old, new in entries:
            key = series_match_key(old)
            if key in self.by_key:
                raise RuntimeError(
                    f"series alias {old!r} duplicates {self.key_name[key]!r} "
                    "after apostrophe and dash folding"
                )
            self.by_key[key] = new
            self.key_name[key] = old
        alias_keys = set(self.by_key)
        for _old, new in entries:
            if series_match_key(new) in alias_keys:
                raise RuntimeError(f"canonical series name {new!r} is also an alias")

    def canonical(self, value):
        if not isinstance(value, str) or not value:
            return value
        return self.by_key.get(series_match_key(value), value)

    def matched_name(self, value) -> str | None:
        """The alias-file spelling of the old name, or None when it is not an alias."""
        if not isinstance(value, str) or not value:
            return None
        return self.key_name.get(series_match_key(value))


def load_series_aliases(path: Path | None = None) -> SeriesAliases:
    """Read series_aliases.json. The default file is cached for the process."""
    global _SERIES_ALIASES
    if path is None and _SERIES_ALIASES is not None:
        return _SERIES_ALIASES
    src = path or Path(__file__).with_name("series_aliases.json")
    raw = json.loads(src.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or not raw:
        raise RuntimeError(f"{src} must be an object of old series names to canonical names")
    entries: list[tuple[str, str]] = []
    for old, new in raw.items():
        if not isinstance(old, str) or not isinstance(new, str) or old == "" or new == "":
            raise RuntimeError(f"{src} has an invalid alias: {old!r} -> {new!r}")
        entries.append((old, new))
    loaded = SeriesAliases(entries)
    if path is None:
        _SERIES_ALIASES = loaded
    return loaded


def canonical_series(value, aliases: SeriesAliases | None = None):
    """Return the canonical series name when value is an alias. Other values stay put.

    None, blank, and any name that is not in the map are returned unchanged.
    Matching is exact aside from curly versus straight apostrophes and dash variants.
    """
    if not isinstance(value, str) or not value:
        return value
    return (aliases or load_series_aliases()).canonical(value)


_SPEAKER_ALIASES = None


class SpeakerAliases:
    """Old speaker string -> canonical name. Matching is the exact string."""

    def __init__(self, entries: list[tuple[str, str]]):
        self.entries = entries
        self.by_exact: dict[str, str] = {}
        for old, new in entries:
            if old in self.by_exact:
                raise RuntimeError(f"speaker alias {old!r} is duplicated")
            self.by_exact[old] = new
        for _old, new in entries:
            if new in self.by_exact:
                raise RuntimeError(f"canonical speaker {new!r} is also an alias")

    def canonical(self, value):
        if not isinstance(value, str) or value == "":
            return value
        return self.by_exact.get(value, value)

    def matched_name(self, value) -> str | None:
        """The alias-file spelling of the old name, or None when it is not an alias."""
        if not isinstance(value, str) or value not in self.by_exact:
            return None
        return value


def load_speaker_aliases(path: Path | None = None) -> SpeakerAliases:
    """Read speaker_aliases.json. The default file is cached for the process."""
    global _SPEAKER_ALIASES
    if path is None and _SPEAKER_ALIASES is not None:
        return _SPEAKER_ALIASES
    src = path or Path(__file__).with_name("speaker_aliases.json")
    raw = json.loads(src.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or not raw:
        raise RuntimeError(f"{src} must be an object of old speaker names to canonical names")
    entries: list[tuple[str, str]] = []
    for old, new in raw.items():
        if not isinstance(old, str) or not isinstance(new, str) or old == "" or new == "":
            raise RuntimeError(f"{src} has an invalid speaker alias: {old!r} -> {new!r}")
        entries.append((old, new))
    loaded = SpeakerAliases(entries)
    if path is None:
        _SPEAKER_ALIASES = loaded
    return loaded


def canonical_speaker(value, aliases: SpeakerAliases | None = None):
    """Return the canonical speaker when value is an exact alias. Other values stay put.

    None, blank, and any name that is not in the map are returned unchanged,
    including "Unknown" and "Unknown Speaker".
    """
    return (aliases or load_speaker_aliases()).canonical(value)


def speaker_prompt_clause(aliases: SpeakerAliases | None = None) -> str:
    """Tell the metadata model which speaker strings to write."""
    names: list[str] = []
    seen: set[str] = set()
    for _old, new in (aliases or load_speaker_aliases()).entries:
        if new in seen:
            continue
        seen.add(new)
        names.append(new)
    listed = "; ".join(names)
    return (
        "Canonical speaker names: when the speaker is one of these people, write that "
        f"name exactly and no other title or spelling: {listed}. "
        "Match the person even if the transcript uses a different title or a shortened name. "
        'If the speaker is not named, use "Unknown".'
    )


def metadata_prompt(description: str, transcript: str) -> str:
    """Prompt for one lesson, including the canonical speaker names."""
    return (
        ANALYSIS_PROMPT
        + "\n"
        + speaker_prompt_clause()
        + f"\n\nDescription:\n{description}\n\nTranscript:\n{transcript[:12000]}"
    )


# Protestant canon, with Psalms (not Psalm) and Song of Solomon (not Song of Songs).
CANONICAL_BIBLE_BOOKS = (
    "Genesis", "Exodus", "Leviticus", "Numbers", "Deuteronomy", "Joshua", "Judges", "Ruth",
    "1 Samuel", "2 Samuel", "1 Kings", "2 Kings", "1 Chronicles", "2 Chronicles",
    "Ezra", "Nehemiah", "Esther", "Job", "Psalms", "Proverbs", "Ecclesiastes",
    "Song of Solomon", "Isaiah", "Jeremiah", "Lamentations", "Ezekiel",
    "Daniel", "Hosea", "Joel", "Amos", "Obadiah", "Jonah", "Micah", "Nahum", "Habakkuk",
    "Zephaniah", "Haggai", "Zechariah", "Malachi",
    "Matthew", "Mark", "Luke", "John", "Acts", "Romans",
    "1 Corinthians", "2 Corinthians", "Galatians", "Ephesians", "Philippians",
    "Colossians", "1 Thessalonians", "2 Thessalonians", "1 Timothy", "2 Timothy",
    "Titus", "Philemon", "Hebrews", "James", "1 Peter", "2 Peter",
    "1 John", "2 John", "3 John", "Jude", "Revelation",
)
_BIBLE_SPELLING = {name.casefold(): name for name in CANONICAL_BIBLE_BOOKS}
_CONFESSION_SPELLING = {
    "westminster confession of faith": "Westminster Confession of Faith",
    "westminster larger catechism": "Westminster Larger Catechism",
    "westminster shorter catechism": "Westminster Shorter Catechism",
    "heidelberg catechism": "Heidelberg Catechism",
    "institutes of the christian religion": "Institutes of the Christian Religion",
}
# Chapter or verse starts at the first space or colon before a digit.
# "1 Corinthians 15:12-28" keeps its leading number; "Psalm 23" splits at the space.
_CHAPTER_SPLIT = re.compile(r"[:\s]\d")
# " Q154", " Q.86-87", " Q90" stay attached to a catechism citation.
_QUESTION_SUFFIX = re.compile(r"\s*Q\.?\s*\d.*\Z")
_TOPIC_ALIASES = None
_BOOK_ALIASES = None
_TAG_SOURCE_RANK = {"both": 3, "index": 2, "detected": 1}


def topic_match_key(value: str) -> str:
    """Exact topic text, with apostrophe and dash variants folded. Case stays distinct."""
    return value.translate(_SERIES_PUNCT)


# Owner decisions match in any letter case. The alias file stores one spelling.
# The rest of the map stays case-sensitive, so the Bible-book drop "Revelation"
# does not remove the topic "revelation".
_OWNER_CASEFOLD_TOPICS = frozenset({
    "soteriology",
    "sovereignty",
    "perseverance of the saints",
    "perseverance of saints",
    "eternal security",
    "blessed hope",
    "divine faithfulness",
    "god's faithfulness",
    "covenant faithfulness",
    "divine love",
    "love of christ",
    "predestination",
    "sovereign grace",
    "propitiation",
    "substitution",
    "intercession",
    "church community",
    "community",
    "paul",
    "pauline theology",
    "pauline epistles",
    "pauline ministry",
    "pauline exhortation",
    "church offices",
    "leadership",
    "divine wisdom",
    "manhood",
    "biblical manhood",
    "womanhood",
    "biblical womanhood",
    "masculinity",
    "biblical masculinity",
    "christian masculinity",
    "femininity",
    "biblical femininity",
    "christian femininity",
    "family roles",
    "psychological diagnosis",
    "adhd",
    "synod of dort",
    "gospel of john",
    "gospel of matthew",
    "hebrews exegesis",
    "hebrews commentary",
    "philippians exegesis",
    "authorship of hebrews",
    "davidic psalms",
    "penitential psalm",
    "theology",
    "historical context",
    "old testament",
})
_PAUL_EXACT = frozenset({
    "paul",
    "pauline theology",
    "pauline epistles",
    "pauline ministry",
    "pauline exhortation",
})
_NO_TOPIC_RULE = object()


def topic_pattern_kind(value) -> str | None:
    """'apostolic' or 'paul' when an open owner rule matches this tag."""
    if not isinstance(value, str) or value == "":
        return None
    folded = topic_match_key(value).casefold()
    if folded.startswith("apostolic ") and folded != "apostolic authority":
        return "apostolic"
    if folded in _PAUL_EXACT or folded.startswith("paul's "):
        return "paul"
    return None


def _topic_pattern_canonical(value):
    kind = topic_pattern_kind(value)
    if kind == "apostolic":
        return "Apostles"
    if kind == "paul":
        return "Apostle Paul"
    return _NO_TOPIC_RULE


class TopicAliases:
    """Old topic tag -> canonical tag. None means the tag is dropped."""

    def __init__(self, entries: list[tuple[str, str | None]]):
        self.entries = entries
        self.by_key: dict[str, str | None] = {}
        self.key_name: dict[str, str] = {}
        self.by_fold: dict[str, str | None] = {}
        for old, new in entries:
            key = topic_match_key(old)
            if key in self.by_key:
                raise RuntimeError(
                    f"topic alias {old!r} duplicates {self.key_name[key]!r} "
                    "after apostrophe and dash folding"
                )
            self.by_key[key] = new
            self.key_name[key] = old
            folded = key.casefold()
            if folded not in _OWNER_CASEFOLD_TOPICS:
                continue
            if folded in self.by_fold and self.by_fold[folded] != new:
                raise RuntimeError(
                    f"topic alias {old!r} disagrees with another casing of the same owner decision"
                )
            self.by_fold[folded] = new
        for _old, new in entries:
            if not isinstance(new, str):
                continue
            key = topic_match_key(new)
            if key in self.by_key and self.by_key[key] != new:
                raise RuntimeError(f"canonical topic {new!r} is also an alias")

    def canonical(self, value):
        """Canonical tag, None when the tag is dropped, or value when it is not an alias.

        Apostolic and Paul pattern rules run first. Exact alias-file spelling is
        next. Owner decisions then match in any letter case.
        """
        if not isinstance(value, str) or value == "":
            return value
        ruled = _topic_pattern_canonical(value)
        if ruled is not _NO_TOPIC_RULE:
            return ruled
        key = topic_match_key(value)
        if key in self.by_key:
            return self.by_key[key]
        folded = key.casefold()
        if folded in self.by_fold:
            return self.by_fold[folded]
        return value


def load_topic_aliases(path: Path | None = None) -> TopicAliases:
    """Read topic_aliases.json. The default file is cached for the process."""
    global _TOPIC_ALIASES
    if path is None and _TOPIC_ALIASES is not None:
        return _TOPIC_ALIASES
    src = path or Path(__file__).with_name("topic_aliases.json")
    raw = json.loads(src.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or not raw:
        raise RuntimeError(f"{src} must be an object of old topic tags to canonical tags")
    entries: list[tuple[str, str | None]] = []
    for old, new in raw.items():
        if not isinstance(old, str) or old == "":
            raise RuntimeError(f"{src} has an invalid topic alias key: {old!r}")
        if new is None:
            entries.append((old, None))
            continue
        if not isinstance(new, str) or new == "":
            raise RuntimeError(f"{src} has an invalid topic alias: {old!r} -> {new!r}")
        entries.append((old, new))
    loaded = TopicAliases(entries)
    if path is None:
        missing = _OWNER_CASEFOLD_TOPICS - set(loaded.by_fold)
        if missing:
            raise RuntimeError(
                f"{src} is missing owner topic decisions: {', '.join(sorted(missing))}"
            )
        _TOPIC_ALIASES = loaded
    return loaded


def canonical_topic(value, aliases: TopicAliases | None = None):
    """Return the canonical topic. None means the tag should be removed.

    Matching folds apostrophes and dashes. Owner-approved decisions also match
    any letter case. Other tags stay as written, including ones left unchanged
    on purpose. Two pattern rules are open-ended: every tag that starts with
    "Apostolic " except Apostolic Authority becomes Apostles, and Paul, the
    listed Pauline names, and any tag that starts with "Paul's " become
    Apostle Paul.
    """
    return (aliases or load_topic_aliases()).canonical(value)


def prefer_tag_source(current, incoming):
    """Keep the source that says more about where the tag came from.

    An index tag outranks a detected one. "both" outranks either. Equal ranks
    keep the earlier tag's source.
    """
    if _TAG_SOURCE_RANK.get(incoming, 0) > _TAG_SOURCE_RANK.get(current, 0):
        return incoming
    return current


def canonical_tags(tags, aliases: TopicAliases | None = None):
    """Map tags, drop Bible-book labels, and keep one entry per canonical tag."""
    if not isinstance(tags, list):
        return tags
    aliases = aliases or load_topic_aliases()
    result = []
    seen: dict[str, int] = {}
    for item in tags:
        if isinstance(item, dict):
            raw = item.get("tag")
            if not isinstance(raw, str):
                result.append(dict(item))
                continue
            new = aliases.canonical(raw)
            if not isinstance(new, str) or new == "":
                continue
            key = topic_match_key(new)
            if key in seen:
                kept = result[seen[key]]
                kept["source"] = prefer_tag_source(kept.get("source"), item.get("source"))
                continue
            copied = dict(item)
            copied["tag"] = new
            seen[key] = len(result)
            result.append(copied)
            continue
        if isinstance(item, str):
            new = aliases.canonical(item)
            if not isinstance(new, str) or new == "":
                continue
            key = topic_match_key(new)
            if key in seen:
                continue
            seen[key] = len(result)
            result.append(new)
            continue
        result.append(item)
    return result


class BookAliases:
    """Old book token -> canonical book name. Applied to the book prefix only."""

    def __init__(self, entries: list[tuple[str, str]]):
        self.entries = entries
        self.by_exact: dict[str, str] = {}
        self.by_fold: dict[str, str] = {}
        self.key_name: dict[str, str] = {}
        for old, new in entries:
            if old in self.by_exact:
                raise RuntimeError(f"book alias {old!r} is duplicated")
            self.by_exact[old] = new
            # "Is" must not claim the English word "is".
            if old.casefold() == "is":
                continue
            folded = old.casefold()
            if folded in self.by_fold and self.by_fold[folded] != new:
                raise RuntimeError(
                    f"book alias {old!r} duplicates {self.key_name[folded]!r} after case folding"
                )
            self.by_fold[folded] = new
            self.key_name[folded] = old
        for _old, new in entries:
            folded = new.casefold()
            if folded in self.by_fold and self.by_fold[folded] != new:
                raise RuntimeError(f"canonical book name {new!r} is also an alias")

    def lookup(self, book: str):
        """Canonical book for an extracted token, or None when it is not an alias."""
        if not isinstance(book, str) or book == "":
            return None
        if book.casefold() == "is":
            if book == "Is":
                return self.by_exact.get("Is")
            return None
        if book in self.by_exact:
            return self.by_exact[book]
        return self.by_fold.get(book.casefold())


def load_book_aliases(path: Path | None = None) -> BookAliases:
    """Read book_aliases.json. The default file is cached for the process."""
    global _BOOK_ALIASES
    if path is None and _BOOK_ALIASES is not None:
        return _BOOK_ALIASES
    src = path or Path(__file__).with_name("book_aliases.json")
    raw = json.loads(src.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or not raw:
        raise RuntimeError(f"{src} must be an object of old book names to canonical names")
    entries: list[tuple[str, str]] = []
    for old, new in raw.items():
        if not isinstance(old, str) or not isinstance(new, str) or old == "" or new == "":
            raise RuntimeError(f"{src} has an invalid book alias: {old!r} -> {new!r}")
        entries.append((old, new))
    loaded = BookAliases(entries)
    if path is None:
        _BOOK_ALIASES = loaded
    return loaded


def _split_reference(reference: str) -> tuple[str, str]:
    """Split a citation into the book token and the chapter/verse tail.

    The tail keeps its leading space or colon. A reference with no chapter is
    returned whole, so "Westminster Larger Catechism Q154" stays one token.
    """
    match = _CHAPTER_SPLIT.search(reference)
    if not match:
        return reference, ""
    return reference[: match.start()], reference[match.start() :]


def _question_suffix(book: str, canon: str) -> str | None:
    if not book.startswith(canon):
        return None
    extra = book[len(canon) :]
    if _QUESTION_SUFFIX.fullmatch(extra):
        return extra
    return None


def canonical_book_name(name, aliases: BookAliases | None = None) -> str:
    """Filter name for a book token. Psalm, Psalms, and Ps are all Psalms.

    Confessions return their canonical document name. Those names are not Bible
    books, so the homepage book filter leaves them out. An unrecognized token
    is returned unchanged.
    """
    if not isinstance(name, str):
        return name
    token = name.strip()
    if token == "":
        return name
    aliases = aliases or load_book_aliases()
    found = aliases.lookup(token)
    if found:
        return found
    return _BIBLE_SPELLING.get(token.casefold()) or _CONFESSION_SPELLING.get(token.casefold()) or token


def canonical_reference(reference, aliases: BookAliases | None = None):
    """Rewrite the book prefix of a citation. The chapter and verse stay put.

    "Psalm 23" is not rewritten to "Psalms 23". "Ps 84:5" expands to "Psalm 84:5".
    "Is 49:14" expands to "Isaiah 49:14"; the word "is" does not.
    """
    if not isinstance(reference, str) or reference == "":
        return reference
    aliases = aliases or load_book_aliases()
    book, rest = _split_reference(reference)
    if book == "":
        return reference
    canon = aliases.lookup(book)
    if canon is None:
        spelled = _BIBLE_SPELLING.get(book.casefold()) or _CONFESSION_SPELLING.get(book.casefold())
        if spelled and spelled != book:
            return spelled + rest
        return reference
    if canon == book:
        return reference
    if canon == "Psalms":
        if book.casefold() == "psalm":
            if book == "Psalm":
                return reference
            return "Psalm" + rest
        if book.casefold() == "ps":
            return "Psalm" + rest
        if book.casefold() == "psalms":
            if book == "Psalms":
                return reference
            return "Psalms" + rest
        return reference
    suffix = _question_suffix(book, canon)
    if suffix is not None and rest == "":
        return canon + suffix
    return canon + rest


def canonical_scripture_references(references, aliases: BookAliases | None = None):
    if not isinstance(references, list):
        return references
    rewritten = []
    for item in references:
        if isinstance(item, dict):
            copied = dict(item)
            if isinstance(copied.get("reference"), str):
                copied["reference"] = canonical_reference(copied["reference"], aliases)
            rewritten.append(copied)
        elif isinstance(item, str):
            rewritten.append(canonical_reference(item, aliases))
        else:
            rewritten.append(item)
    return rewritten


def canonical_outline(outline, aliases: BookAliases | None = None):
    """Rewrite outline scripture citations. Titles and subpoints stay as they are."""
    if not isinstance(outline, list):
        return outline
    rewritten = []
    for point in outline:
        if not isinstance(point, dict):
            rewritten.append(point)
            continue
        copied = dict(point)
        scripture = copied.get("scripture")
        if isinstance(scripture, list):
            copied["scripture"] = [
                canonical_reference(item, aliases) if isinstance(item, str) else item
                for item in scripture
            ]
        rewritten.append(copied)
    return rewritten


def apply_topic_and_book_aliases(
    lesson: dict,
    topic_aliases: TopicAliases | None = None,
    book_aliases: BookAliases | None = None,
) -> dict:
    """Canonicalize tags and citation book names on a lesson about to be written."""
    if not isinstance(lesson, dict):
        return lesson
    if "tags" in lesson:
        lesson["tags"] = canonical_tags(lesson.get("tags"), topic_aliases)
    if "scripture_references" in lesson:
        lesson["scripture_references"] = canonical_scripture_references(
            lesson.get("scripture_references"), book_aliases
        )
    if "outline" in lesson:
        lesson["outline"] = canonical_outline(lesson.get("outline"), book_aliases)
    return lesson


def build_lesson(ep: dict, analysis: dict, transcript: str) -> dict:
    date = analysis.get("date") or parse_date(ep["pubDate"])
    title = analysis.get("title") or ep["title"]
    # Prefer clean title without speaker parenthetical for id
    clean_title = re.sub(r"\s*\([^)]*\)\s*$", "", title).strip()
    lesson_id = f"{date}-{slugify(clean_title)}"

    lesson = {
        "id": lesson_id,
        "title": title,
        "speaker": canonical_speaker(analysis.get("speaker") or "Unknown"),
        "date": date,
        "session": analysis.get("session"),
        "series": canonical_series(analysis.get("series")),
        "series_part": analysis.get("series_part"),
        "parts": 1,
        "source_files": [f"{lesson_id}.txt"],
        "tags": analysis.get("tags") or [],
        "scripture_references": analysis.get("scripture_references") or [],
        "outline": analysis.get("outline") or [],
        "summary": analysis.get("summary") or "",
        "transcript": transcript,
    }
    if ep.get("link"):
        lesson["soundcloud_url"] = ep["link"]
    return apply_topic_and_book_aliases(lesson)


def _html_escape(value) -> str:
    """Escape text for the lesson page shell. Apostrophes use &#39; like the existing pages."""
    text = "" if value is None else str(value)
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&#39;")
    )


def lesson_dir_for(data_dir: Path) -> Path:
    override = os.environ.get("LESSON_DIR")
    if override:
        return Path(override)
    return data_dir.parent / "lesson"


def lesson_page_path(data_dir: Path, lesson_id: str) -> Path:
    return lesson_dir_for(data_dir) / f"{lesson_id}.html"


def _is_series_part(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _series_sort_key(rec: dict):
    """Numbered parts first, then newest real date, then id.

    Lesson pages link to the previous and next record in this order.
    """
    part = rec.get("series_part")
    if _is_series_part(part):
        part_key = (0, part)
    else:
        part_key = (1, 0)
    date = rec.get("date")
    if isinstance(date, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
        year, month, day = (int(piece) for piece in date.split("-"))
        date_key = (0, -year, -month, -day)
    else:
        date_key = (1, 0, 0, 0)
    return (part_key, date_key, rec.get("id") or "")


def _load_records(data_dir: Path) -> list[dict]:
    if not data_dir.exists():
        return []
    records = []
    for path in data_dir.glob("*.json"):
        try:
            data = json.loads(path.read_text())
        except Exception:
            continue
        if isinstance(data, dict):
            records.append(data)
    return records


def _series_members(lesson: dict, records: list[dict]) -> list[dict]:
    series = lesson.get("series")
    if not isinstance(series, str) or not series.strip():
        return []
    group = [rec for rec in records if rec.get("series") == series]
    lesson_id = lesson.get("id")
    if lesson_id and not any(rec.get("id") == lesson_id for rec in group):
        group.append(lesson)
    group.sort(key=_series_sort_key)
    return group


def _series_banner(lesson: dict, records: list[dict]) -> str | None:
    group = _series_members(lesson, records)
    if not group:
        return None
    lesson_id = lesson.get("id")
    index = next((i for i, rec in enumerate(group) if rec.get("id") == lesson_id), None)
    prev_rec = group[index - 1] if index else None
    next_rec = (
        group[index + 1]
        if index is not None and index + 1 < len(group)
        else None
    )
    part = lesson.get("series_part")
    part_html = ""
    if _is_series_part(part):
        part_html = f" &middot; Part {part} of {len(group)}"
    links = []
    if prev_rec and prev_rec.get("id"):
        links.append(
            f'<a href="{_html_escape(prev_rec["id"])}.html">'
            f'&#8592; {_html_escape(prev_rec.get("title") or "")}</a>'
        )
    if next_rec and next_rec.get("id"):
        links.append(
            f'<a href="{_html_escape(next_rec["id"])}.html">'
            f'{_html_escape(next_rec.get("title") or "")} &#8594;</a>'
        )
    nav = f'<div class="series-nav">{"".join(links)}</div>' if links else ""
    return (
        f'<div class="series-banner"><span>Series: <strong>{_html_escape(lesson.get("series"))}</strong>'
        f"{part_html}</span>{nav}</div>"
    )


def _tag_html(tags) -> str:
    spans = []
    for tag in tags or []:
        if isinstance(tag, dict):
            label = tag.get("tag") or ""
            source = tag.get("source")
        else:
            label = "" if tag is None else str(tag)
            source = None
        if source == "index":
            cls = "tag index-tag"
            title = "From index"
        else:
            cls = "tag"
            title = "AI-detected"
        spans.append(f'<span class="{cls}" title="{title}">{_html_escape(label)}</span>')
    inner = "" if not spans else spans[0] + "".join("\n" + span for span in spans[1:])
    return f'<div class="tag-list" style="margin-top:.5rem">{inner}</div>'


def _list_count(value) -> int:
    return len(value) if isinstance(value, list) else 0


# Lesson pages live under lesson/, so the iOS home-screen icon is one directory up.
LESSON_APPLE_TOUCH_ICON = (
    '<link rel="apple-touch-icon" sizes="180x180" href="../apple-touch-icon.png">'
)
_VIEWPORT_META = '  <meta name="viewport" content="width=device-width, initial-scale=1.0">'


def ensure_lesson_apple_touch_icon(html: str) -> str:
    """Keep the lesson-page apple-touch-icon link on HTML that is being rewritten.

    Speaker and topic jobs patch an existing page instead of regenerating it.
    If that page is missing the icon link, insert the same tag the lesson
    template writes. Pages that already have the link are left unchanged.
    """
    if 'rel="apple-touch-icon"' in html:
        return html
    icon_line = f"  {LESSON_APPLE_TOUCH_ICON}\n"
    if _VIEWPORT_META + "\n" in html:
        return html.replace(_VIEWPORT_META + "\n", _VIEWPORT_META + "\n" + icon_line, 1)
    if "<head>\n" in html:
        return html.replace("<head>\n", "<head>\n" + icon_line, 1)
    return html


def render_lesson_page(lesson: dict, records: list[dict] | None = None) -> str:
    """Static lesson shell plus the record embedded as window.LESSON_DATA.

    Outline, transcript, and sidebar bodies stay empty; js/app.js fills them
    from LESSON_DATA. Visible text is the record's own fields.
    """
    records = list(records or [])
    title = lesson.get("title") or ""
    speaker = lesson.get("speaker") or ""
    date = lesson.get("date")
    session = lesson.get("session")
    banner = _series_banner(lesson, records)
    outline_n = _list_count(lesson.get("outline"))
    outline_unit = "point" if outline_n == 1 else "points"
    ref_n = _list_count(lesson.get("scripture_references"))
    payload = json.dumps(lesson, ensure_ascii=False)

    lines = [
        "<!DOCTYPE html>",
        '<html lang="en">',
        "<head>",
        '  <meta charset="UTF-8">',
        _VIEWPORT_META,
        f"  {LESSON_APPLE_TOUCH_ICON}",
        f"  <title>{_html_escape(title)} — Sermon &amp; Study Library</title>",
        '  <link rel="stylesheet" href="../css/style.css">',
        "</head>",
        '<body data-page="lesson">',
        "",
        '<header class="site-header">',
        '  <a href="../index.html">&#128218; Sermon &amp; Study Library</a>',
        '  <nav class="header-nav">',
        '    <a href="../series.html">Series</a>',
        '    <a href="../topics.html">Topics</a>',
        '    <a href="../scripture.html">Scripture</a>',
        "  </nav>",
        "</header>",
        "",
        '<div class="container">',
        '  <div style="display:flex;align-items:center;gap:.75rem;margin-bottom:1.5rem">',
        '    <a href="../index.html" class="back-btn">&#8592; Back to Search</a>',
        '    <button class="print-btn" id="print-btn">&#128438; Print</button>',
        "  </div>",
        "",
        f"  {banner}" if banner else "  ",
        "",
        '  <header class="lesson-header">',
        f'    <h1 class="lesson-title">{_html_escape(title)}</h1>',
        '    <div class="lesson-meta">',
        f"      <span>&#128100; {_html_escape(speaker)}</span>",
        f"      <span>&#128197; {_html_escape(date)}</span>" if date else "      <span>&#128197; </span>",
    ]
    if session:
        if session == "AM":
            icon = "&#9728;"
        elif session == "PM":
            icon = "&#127769;"
        else:
            icon = "&#128197;"
        lines.append(f"      <span>{icon} {_html_escape(session)}</span>")
    else:
        lines.append("      ")
    lines.extend([
        "      ",
        "    </div>",
        "    " + _tag_html(lesson.get("tags")),
        "    ",
    ])
    soundcloud = lesson.get("soundcloud_url")
    if soundcloud:
        lines.append(
            f'    <a href="{_html_escape(soundcloud)}" target="_blank" rel="noopener" '
            'class="soundcloud-btn">&#9654; Listen on SoundCloud</a>'
        )
    # archive.org imports have no SoundCloud URL. app.js never draws a listen
    # link, so the button has to be in this shell. A missing URL adds nothing.
    archive = lesson.get("archive_url")
    if isinstance(archive, str) and archive.strip():
        lines.append(
            f'    <a href="{_html_escape(archive.strip())}" target="_blank" rel="noopener" '
            'class="soundcloud-btn" style="background:#1f4b3a">&#9654; Listen on Archive.org</a>'
        )
    lines.extend([
        "  </header>",
        "",
        '  <div class="lesson-layout">',
        "    <main>",
        '      <div id="top-outline"></div>',
        '      <div class="transcript" id="transcript-body"></div>',
        "    </main>",
        '    <aside class="lesson-sidebar">',
        '      <div class="sidebar-panel">',
        "        <details open>",
        f'          <summary>Outline <span style="font-weight:400;font-size:.8rem">({outline_n} {outline_unit})</span></summary>',
        '          <div class="sidebar-panel-body" id="outline-body"></div>',
        "        </details>",
        "      </div>",
        '      <div class="sidebar-panel">',
        "        <details open>",
        f'          <summary>Scripture References <span style="font-weight:400;font-size:.8rem">({ref_n})</span></summary>',
        '          <div class="sidebar-panel-body" id="refs-body"></div>',
        "        </details>",
        "      </div>",
        '      <div class="sidebar-panel">',
        "        <details>",
        "          <summary>Topics</summary>",
        '          <div class="sidebar-panel-body" id="tags-body"></div>',
        "        </details>",
        "      </div>",
        "    </aside>",
        "  </div>",
        "</div>",
        "",
        "<script>",
        "// Lesson data embedded at build time",
        f"window.LESSON_DATA = {payload};",
        "</script>",
        '<script src="../js/app.js"></script>',
        "</body>",
        "</html>",
    ])
    return "\n".join(lines) + "\n"


def write_lesson_page(lesson: dict, data_dir: Path, *, overwrite: bool = False, records: list[dict] | None = None) -> Path | None:
    """Write lesson/<id>.html for a record.

    The weekly run leaves an existing page untouched. The backfill passes
    overwrite=True for the records it just formatted.
    """
    lesson_id = lesson.get("id")
    if not isinstance(lesson_id, str) or not lesson_id.strip():
        raise RuntimeError("lesson is missing an id; no lesson page written")
    out = lesson_page_path(data_dir, lesson_id)
    if out.exists() and not overwrite:
        print(f"  lesson page exists, left unchanged: {out}")
        return None
    if records is None:
        records = _load_records(data_dir)
    html = render_lesson_page(lesson, records)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html)
    print(f"  wrote {out}")
    return out


def write_lesson_pages(paths: list[Path], data_dir: Path) -> list[tuple[str, BaseException]]:
    """Write pages for JSON files created in this run. Does not replace existing HTML."""
    failures: list[tuple[str, BaseException]] = []
    for path in paths:
        label = path.name
        try:
            lesson = json.loads(path.read_text())
            if not isinstance(lesson, dict):
                raise RuntimeError("lesson JSON is not an object")
            label = lesson.get("id") or label
            write_lesson_page(lesson, data_dir)
        except Exception as exc:
            print(f"  ERROR writing lesson page for {label}: {exc}", file=sys.stderr)
            failures.append((str(label), exc))
    return failures


def process_episode(ep: dict, data_dir: Path, dry_run: bool = False) -> Path | None:
    date = parse_date(ep["pubDate"])
    clean_title = re.sub(r"\s*\([^)]*\)\s*$", "", ep["title"]).strip()
    lesson_id = f"{date}-{slugify(clean_title)}"
    out_path = data_dir / f"{lesson_id}.json"

    if out_path.exists() and not dry_run:
        return None  # already present

    print(f"Processing: {ep['title']}")

    if dry_run:
        print(f"  [dry-run] would write {out_path}")
        page = lesson_page_path(data_dir, lesson_id)
        if page.exists():
            print(f"  [dry-run] lesson page exists, would leave {page}")
        else:
            print(f"  [dry-run] would write {page}")
        return out_path

    # 1. Transcribe
    with tempfile.TemporaryDirectory() as tmp:
        audio_path = Path(tmp) / "audio.mp3"
        if ep["audio_url"]:
            print("  downloading audio...")
            dl_url = ep.get("link") or ep["audio_url"]
            print(f"  url: {dl_url}")
            try:
                download_audio(dl_url, audio_path)
            except Exception as e1:
                print(f"  page URL failed ({e1}), trying enclosure...")
                download_audio(ep["audio_url"], audio_path)
            print(f"  downloaded {audio_path.stat().st_size} bytes")
            print("  transcribing...")
            transcript = transcribe_groq(audio_path)
        else:
            transcript = ep.get("description", "")

    # 2. Analyze
    print("  analyzing metadata...")
    analysis = analyze_with_groq(transcript, ep["description"], date)

    # 3. Format the transcript, then build and write. Formatting runs after the
    # outline exists and before the JSON file, so the lesson page embeds it.
    # A missing key or a rejected edit keeps the Groq transcript.
    lesson = build_lesson(ep, analysis, transcript)
    lesson = format_lesson_record(lesson)
    # Recompute path in case analysis changed the date/title
    final_path = data_dir / f"{lesson['id']}.json"
    final_path.parent.mkdir(parents=True, exist_ok=True)
    final_path.write_text(json.dumps(lesson, indent=2, ensure_ascii=False) + "\n")
    print(f"  wrote {final_path}")
    return final_path


def main():
    parser = argparse.ArgumentParser(description="Generate sermon-library JSON from RSS")
    parser.add_argument("--dry-run", action="store_true", help="Show what would be created")
    parser.add_argument("--force", type=str, help="Force process episodes whose title contains this string")
    parser.add_argument("--limit", type=int, default=5, help="Max new episodes to process (default 5)")
    args = parser.parse_args()

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    all_episodes = []
    for feed_url in RSS_FEEDS:
        print(f"Fetching RSS: {feed_url}")
        try:
            eps = fetch_rss(feed_url)
            print(f"  Found {len(eps)} episodes")
            all_episodes.extend(eps)
        except Exception as e:
            print(f"  ERROR fetching feed: {e}", file=sys.stderr)
    episodes = all_episodes
    print(f"Total episodes across feeds: {len(episodes)}")

    existing = existing_ids(DATA_DIR)
    to_process = []
    for ep in episodes:
        date = parse_date(ep["pubDate"])
        clean = re.sub(r"\s*\([^)]*\)\s*$", "", ep["title"]).strip()
        lid = f"{date}-{slugify(clean)}"
        sc_slug = (ep.get("link") or "").rstrip("/").split("/")[-1]
        if args.force and args.force.lower() in ep["title"].lower():
            to_process.append(ep)
        elif lid not in existing and sc_slug not in existing:
            to_process.append(ep)
        if len(to_process) >= args.limit:
            break

    if not to_process:
        print("No new episodes to process.")
        return

    print(f"Will process {len(to_process)} episode(s)")
    created = []
    failed: list[tuple[str, BaseException]] = []
    for ep in to_process:
        try:
            path = process_episode(ep, DATA_DIR, dry_run=args.dry_run)
            if path:
                created.append(path)
        except Exception as e:
            print(f"  ERROR: {e}", file=sys.stderr)
            failed.append((ep.get("title") or "untitled episode", e))

    # Pages are written after every new JSON file exists, so a batch of new
    # episodes in one series can link to each other. Existing HTML is not replaced.
    page_failures: list[tuple[str, BaseException]] = []
    if created and not args.dry_run:
        page_failures = write_lesson_pages(created, DATA_DIR)

    print(f"Done. Created/updated {len(created)} file(s).")
    if failed or page_failures:
        if failed:
            print(
                f"ERROR SUMMARY: {len(failed)} episode(s) failed and were not written:",
                flush=True,
            )
            for title, err in failed:
                print(f"  - {title}: {err}", flush=True)
        if page_failures:
            print(
                f"ERROR SUMMARY: {len(page_failures)} lesson page(s) failed and were not written:",
                flush=True,
            )
            for label, err in page_failures:
                print(f"  - {label}: {err}", flush=True)
        # Non-zero so the workflow can fail after it commits the episodes that did succeed.
        sys.exit(1)


if __name__ == "__main__":
    main()
