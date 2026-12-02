#!/usr/bin/env python3
"""Formatter tests.

Real sermon-library JSON is loaded from a local checkout or from GitHub.
Edit responses are mocked. The Anthropic API is not called.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

import format_transcript
from format_transcript import (
    PREAMBLE_SCHEMA,
    AnthropicClient,
    FormatRejected,
    accept_cut,
    assert_verbatim,
    format_lesson_record,
    formatted_marker,
    is_iso_date,
    newest_first_key,
    outline_titles,
    rebuild_data_js,
)
from backfill_transcripts import load_lesson_files, run, select_pending
from format_transcript import FormatRejected
from generate_sermons import write_lesson_page


ROOT = Path(__file__).resolve().parent
LIBRARY_DATA = Path("/tmp/sermon-library/data")
LIBRARY_APP = Path("/tmp/sermon-library/js/app.js")
RAW_ROOT = "https://raw.githubusercontent.com/adamjhunter-tech/sermon-library/main"
FIXTURE_CACHE = Path("/tmp/sermon-format-fixtures")


def load_real(name: str) -> dict:
    """Load one sermon-library JSON file. Prefer the checkout, then GitHub."""
    local = LIBRARY_DATA / name
    if local.exists():
        return json.loads(local.read_text())
    cache = FIXTURE_CACHE / name
    if cache.exists():
        return json.loads(cache.read_text())
    cache.parent.mkdir(parents=True, exist_ok=True)
    with urllib.request.urlopen(f"{RAW_ROOT}/data/{name}", timeout=60) as response:
        payload = response.read()
    cache.write_bytes(payload)
    return json.loads(payload.decode("utf-8"))


def app_js_path() -> Path:
    if LIBRARY_APP.exists():
        return LIBRARY_APP
    cache = FIXTURE_CACHE / "app.js"
    if not cache.exists():
        cache.parent.mkdir(parents=True, exist_ok=True)
        with urllib.request.urlopen(f"{RAW_ROOT}/js/app.js", timeout=60) as response:
            cache.write_bytes(response.read())
    return cache


def render_markdown(markdown: str) -> str:
    """Run the library's markdownToHtml from js/app.js."""
    script = r"""
const fs = require('fs');
const code = fs.readFileSync(process.argv[2], 'utf8');
const markdown = fs.readFileSync(process.argv[3], 'utf8');
const markdownToHtml = new Function('window', 'document', code + '\nreturn markdownToHtml;')(
  {},
  { addEventListener() {} }
);
process.stdout.write(markdownToHtml(markdown));
"""
    with tempfile.TemporaryDirectory() as tmp:
        source = Path(tmp) / "render.js"
        text = Path(tmp) / "transcript.md"
        source.write_text(script)
        text.write_text(markdown)
        result = subprocess.run(
            ["node", str(source), str(app_js_path()), str(text)],
            check=False,
            capture_output=True,
            text=True,
        )
    if result.returncode != 0:
        raise AssertionError(result.stderr or result.stdout)
    return result.stdout


def h2_texts(html: str) -> list[str]:
    import re
    return [re.sub(r"<[^>]+>", "", chunk) for chunk in re.findall(r"<h2>(.*?)</h2>", html)]


class SliceModel:
    """Returns mocked edits. Anchors are copied from the slice the formatter sends."""

    def __init__(self, preamble_anchor: str, sections: list[tuple[int, str]]):
        self.preamble_anchor = preamble_anchor
        self.sections = sections
        self.structure_calls = 0
        self.preamble_calls = 0

    def complete_json(self, *, system, user, schema, max_tokens):
        if "sermon_start_anchor" in schema.get("properties", {}):
            self.preamble_calls += 1
            return {"sermon_start_anchor": self.preamble_anchor}
        self.structure_calls += 1
        _, _, rest = user.partition("----- TRANSCRIPT SLICE -----\n")
        slice_text, _, _ = rest.partition("\n----- END SLICE -----")
        words = slice_text.split()
        paragraphs = []
        if len(words) > 60:
            # Break at a sentence, the way the prompt asks the model to.
            dot = slice_text.find(". ", max(0, len(slice_text) // 5))
            if dot != -1:
                paragraphs.append(" ".join(slice_text[dot + 2:].split()[:8]))
            else:
                paragraphs.append(" ".join(words[40:48]))
        found = []
        for index, anchor in self.sections:
            if anchor in slice_text:
                found.append({"outline_index": index, "anchor": anchor})
        return {"paragraph_anchors": paragraphs, "sections": found}


def liturgy(body: str) -> str:
    return (
        "If you're able, would you remain standing for the reading of God's Word. "
        "This is the word of the Lord. Let us pray. Father, open the text to us. Amen. "
        "Please be seated. " + body
    )


class FormatTranscriptTests(unittest.TestCase):
    def setUp(self):
        self._env = os.environ.copy()
        os.environ.pop("ANTHROPIC_API_KEY", None)
        os.environ.pop("ANTHROPIC_MODEL", None)
        format_transcript._warned_missing_key = False

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._env)

    def test_outline_titles_accept_strings_and_objects(self):
        titles = outline_titles([
            "First string point",
            {"title": "Second object point", "subpoints": []},
            {"title": "  trimmed  "},
            "",
            {"title": "skip\nbecause it breaks the header line"},
        ])
        self.assertEqual(titles, ["First string point", "Second object point", "trimmed"])

    def test_sort_puts_newest_dates_first_and_unknown_last(self):
        lessons = [
            {"id": "old", "date": "2020-01-01"},
            {"id": "new", "date": "2026-05-01"},
            {"id": "none", "date": None},
            {"id": "unk", "date": "Unknown"},
            {"id": "blank", "date": ""},
            {"id": "done", "date": "2026-12-01", "formatted": "claude-haiku-5-5/1"},
        ]
        pending = [lesson for lesson in lessons if not format_transcript.is_formatted(lesson)]
        pending.sort(key=newest_first_key)
        self.assertEqual([lesson["id"] for lesson in pending], ["new", "old", "blank", "none", "unk"])
        self.assertTrue(is_iso_date("2026-05-01"))
        self.assertFalse(is_iso_date("Unknown"))
        self.assertFalse(is_iso_date(None))

    def test_missing_key_skips_without_marking_the_record(self):
        lesson = {"id": "x", "transcript": liturgy("The Lord is kind to his people today."), "outline": []}
        updated = format_lesson_record(lesson)
        self.assertIs(updated, lesson)
        self.assertNotIn("formatted", lesson)
        self.assertNotIn("transcript_raw", lesson)

    def test_already_marked_record_is_not_sent_to_the_model(self):
        lesson = {
            "id": "x",
            "transcript": "Already done.",
            "formatted": formatted_marker(),
        }
        calls = []

        class Boom:
            def complete_json(self, **kwargs):
                calls.append(kwargs)
                raise AssertionError("model should not be called")

        updated = format_lesson_record(lesson, client=Boom())
        self.assertIs(updated, lesson)
        self.assertEqual(calls, [])

    def test_preamble_cut_is_refused_when_it_is_not_the_opening(self):
        body = "The sermon itself keeps going. " * 400
        text = liturgy(body)
        late = text.rfind("The sermon itself keeps going.")
        self.assertGreater(late, 6000)
        cut, reason = accept_cut(text, late, preserve=False)
        self.assertEqual(cut, 0)
        self.assertIn("6000", reason)

        structured = (
            "## Introduction\n\nIf you're able, remain standing. This is the word of the Lord. "
            "Let us pray. Amen. Please be seated.\n\nThe message starts here.\n\n"
            "## Second Point\n\n" + ("More of the message. " * 200)
        )
        second = structured.index("## Second Point")
        cut, reason = accept_cut(structured, second, preserve=True)
        self.assertEqual(cut, 0)
        self.assertIn("section header", reason)

    def test_rewritten_word_fails_validation_and_leaves_the_record(self):
        original = liturgy("The Lord is kind to his people today and every day after this one. " * 30)
        cut = original.index("The Lord is kind")
        formatted = original[cut:].replace("kind", "good", 1)
        with self.assertRaises(FormatRejected):
            assert_verbatim(original, cut, formatted, [], exact=False)

        lesson = {"id": "rewrite", "outline": [], "transcript": original}

        class CutOnly:
            def complete_json(self, *, schema, **kwargs):
                if "sermon_start_anchor" in schema["properties"]:
                    return {"sermon_start_anchor": "The Lord is kind to his people today"}
                return {"paragraph_anchors": [], "sections": []}

        with mock.patch("format_transcript.assemble", return_value="The Lord is good to his people.\n"):
            updated = format_lesson_record(lesson, client=CutOnly())
        self.assertIs(updated, lesson)
        self.assertNotIn("formatted", lesson)
        self.assertEqual(lesson["transcript"], original)

    def test_string_outline_headers_are_exact_and_words_stay_verbatim(self):
        body = (
            "Grace teaches the church to wait. "
            "The first point is that grace comes before our work and holds us. "
            "Mercy meets the people who know they have nothing to bring. "
            "The second point is that mercy answers the prayer for help."
        )
        original = liturgy(body)
        lesson = {
            "id": "strings",
            "outline": ["Grace comes before our work", "Mercy answers the prayer"],
            "transcript": original,
        }
        model = SliceModel(
            "Grace teaches the church to wait.",
            [
                (0, "The first point is that grace comes before our work"),
                (1, "The second point is that mercy answers the prayer"),
            ],
        )
        updated = format_lesson_record(lesson, client=model, chunk_chars=5000)
        self.assertEqual(updated["formatted"], formatted_marker())
        self.assertEqual(updated["transcript_raw"], original)
        self.assertNotIn("remain standing", updated["transcript"].lower())
        self.assertIn("## Grace comes before our work", updated["transcript"])
        self.assertIn("## Mercy answers the prayer", updated["transcript"])
        titles = outline_titles(lesson["outline"])
        assert_verbatim(
            original,
            original.index("Grace teaches"),
            updated["transcript"],
            titles,
            exact=False,
        )
        html = render_markdown(updated["transcript"])
        self.assertEqual(h2_texts(html), titles)
        self.assertGreaterEqual(html.count("<p>"), 2)

    def test_retry_on_429_and_overload_and_not_on_400(self):
        os.environ["ANTHROPIC_API_KEY"] = "test-key"
        os.environ["ANTHROPIC_MODEL"] = "claude-haiku-5-5"

        def ok_body():
            return json.dumps({
                "stop_reason": "end_turn",
                "content": [
                    {"type": "thinking", "thinking": "ignore"},
                    {"type": "text", "text": json.dumps({"sermon_start_anchor": ""})},
                ],
            }).encode()

        waits = []

        class Scripted:
            def __init__(self, responses):
                self.responses = list(responses)
                self.payloads = []
                self.headers = []

            def __call__(self, url, headers, payload, timeout):
                self.payloads.append(json.loads(payload.decode()))
                self.headers.append(headers)
                item = self.responses.pop(0)
                if isinstance(item, Exception):
                    raise item
                return item

        limited = Scripted([
            (429, {"retry-after": "1.5"}, b'{"error":{"type":"rate_limit_error","message":"slow"}}'),
            (200, {}, ok_body()),
        ])
        client = AnthropicClient(send=limited, sleep=waits.append, max_attempts=4)
        self.assertEqual(
            client.complete_json(system="s", user="u", schema=PREAMBLE_SCHEMA, max_tokens=100),
            {"sermon_start_anchor": ""},
        )
        self.assertEqual(waits, [1.5])
        self.assertEqual(limited.headers[0]["anthropic-version"], "2026-10-21")
        self.assertNotIn("temperature", limited.payloads[0])
        self.assertEqual(limited.payloads[0]["output_config"]["effort"], "low")
        self.assertEqual(limited.payloads[0]["model"], "claude-haiku-5-5")

        waits.clear()
        overloaded = Scripted([
            (529, {}, b'{"error":{"type":"overloaded_error","message":"busy"}}'),
            (200, {}, ok_body()),
        ])
        AnthropicClient(send=overloaded, sleep=waits.append, max_attempts=4).complete_json(
            system="s", user="u", schema=PREAMBLE_SCHEMA, max_tokens=100,
        )
        self.assertEqual(waits, [2.0])

        waits.clear()
        rejected = Scripted([
            (400, {}, b'{"error":{"type":"invalid_request_error","message":"nope"}}'),
        ])
        with self.assertRaises(RuntimeError):
            AnthropicClient(send=rejected, sleep=waits.append, max_attempts=4).complete_json(
                system="s", user="u", schema=PREAMBLE_SCHEMA, max_tokens=100,
            )
        self.assertEqual(waits, [])
        self.assertEqual(len(rejected.payloads), 1)

    def test_real_plain_transcripts_keep_every_word(self):
        spent = load_real("2026-11-29-spent-for-your-souls.json")
        hope = load_real("2020-07-12-hope.json")
        self._format_spent(spent)
        self._format_hope(hope)

    def _format_spent(self, lesson: dict):
        original = lesson["transcript"]
        preamble = "Starting next Lord's Day, we'll begin our Advent series"
        sections = [
            (0, "Now he's preparing himself to go there for a third time."),
            (1, "If we're going to seek people, if we want to spend and be spent for people like Paul was"),
            (2, "He doesn't care what they think of him. He doesn't care if they pay him."),
        ]
        for _, phrase in sections:
            self.assertIn(phrase, original)
        self.assertIn(preamble, original)
        cut = original.index(preamble)
        self.assertLess(cut, 6000)
        model = SliceModel(preamble, sections)
        updated = format_lesson_record(dict(lesson), client=model, chunk_chars=9000)
        self.assertGreaterEqual(model.structure_calls, 2)
        self.assertEqual(model.preamble_calls, 1)
        titles = outline_titles(lesson["outline"])
        self.assertEqual(titles, [
            "Paul's Third Visit and Financial Independence",
            "The Willingness to Be Spent",
            "Defending the Gospel, Not Self",
        ])
        assert_verbatim(original, cut, updated["transcript"], titles, exact=False)
        self.assertEqual(updated["transcript_raw"], original)
        self.assertEqual(updated["formatted"], formatted_marker())
        for title in titles:
            self.assertIn(f"## {title}", updated["transcript"])
        self.assertNotIn("remain standing", updated["transcript"][:500].lower())
        self.assertIn("remain standing", original[:500].lower())
        html = render_markdown(updated["transcript"])
        self.assertEqual(h2_texts(html), titles)
        self.assertGreaterEqual(html.count("<p>"), 2)
        self._write_excerpt(original, updated["transcript"], titles)

    def _format_hope(self, lesson: dict):
        original = lesson["transcript"]
        preamble = "Hope. That's the simple title I chose for this sermon."
        self.assertIn(preamble, original)
        cut = original.index(preamble)
        titles = outline_titles(lesson["outline"])
        self.assertGreaterEqual(len(titles), 3)
        sections = []
        for index, anchor in enumerate(self._spread_anchors(original, cut, len(titles), 9000)):
            sections.append((index, anchor))
        model = SliceModel(preamble, sections)
        updated = format_lesson_record(dict(lesson), client=model, chunk_chars=9000)
        assert_verbatim(original, cut, updated["transcript"], titles, exact=False)
        self.assertEqual(updated["transcript_raw"], original)
        self.assertNotIn("this is the word of our lord", updated["transcript"][:400].lower())
        html = render_markdown(updated["transcript"])
        self.assertEqual(h2_texts(html), titles)

    def _spread_anchors(self, text: str, cut: int, count: int, chunk_chars: int) -> list[str]:
        from format_transcript import iter_chunks

        chunks = list(iter_chunks(text, cut, len(text), chunk_chars))
        anchors = []
        for index in range(count):
            pos = cut + int((len(text) - cut) * ((index + 1) / (count + 1)))
            anchor = self._words_at(text, pos, 8)
            self.assertTrue(
                any(start <= text.find(anchor) and text.find(anchor) + len(anchor) <= end for start, end in chunks),
                anchor,
            )
            anchors.append(anchor)
        return anchors

    def _words_at(self, text: str, pos: int, count: int) -> str:
        while pos < len(text) and not text[pos].isspace():
            pos += 1
        while pos < len(text) and text[pos].isspace():
            pos += 1
        end = pos
        seen = 0
        while end < len(text) and seen < count:
            while end < len(text) and not text[end].isspace():
                end += 1
            seen += 1
            if seen < count:
                while end < len(text) and text[end].isspace():
                    end += 1
        return text[pos:end]

    def _write_excerpt(self, original: str, formatted: str, titles: list[str]):
        header_at = formatted.find("## " + titles[0])
        window = formatted[max(0, header_at - 180):header_at + 280]
        excerpt = (
            "Mocked edits on data/2026-11-29-spent-for-your-souls.json "
            "(real transcript, no API call).\n\n"
            "Before:\n"
            f"{original[:520].strip()}\n\n"
            "After:\n"
            f"{formatted[:520].strip()}\n\n"
            "First inserted header, in context:\n"
            f"{window.strip()}\n"
        )
        print("\n----- SAMPLE EXCERPT -----\n" + excerpt + "----- END EXCERPT -----\n")
        Path("/tmp/format-excerpt.md").write_text(excerpt)

    def test_real_structured_transcript_only_drops_the_leading_reading(self):
        lesson = load_real("2020-12-06-great-is-the-lord.json")
        original = lesson["transcript"]
        self.assertTrue(original.startswith("## Scripture Reading"))
        anchor = "## Introduction"
        self.assertIn(anchor, original)
        model = SliceModel(anchor, [])
        updated = format_lesson_record(dict(lesson), client=model)
        self.assertEqual(model.preamble_calls, 1)
        self.assertEqual(model.structure_calls, 0)
        cut = original.index(anchor)
        self.assertEqual(updated["transcript"], original[cut:])
        self.assertTrue(updated["transcript"].startswith("## Introduction"))
        self.assertNotIn("## Scripture Reading", updated["transcript"])
        self.assertIn("## Scripture Reading", updated["transcript_raw"])
        self.assertEqual(updated["transcript_raw"], original)
        # Later headers and paragraph breaks are the original bytes.
        self.assertIn("## Mary's Life Turned Upside Down", updated["transcript"])
        html = render_markdown(updated["transcript"])
        self.assertEqual(h2_texts(html)[0], "Introduction")
        self.assertNotIn("Scripture Reading: Luke 1:39-56", h2_texts(html))
        extra = (
            "\nMocked edits on data/2020-12-06-great-is-the-lord.json, "
            "which already had ## headers. Only the leading scripture reading was removed.\n\n"
            "Before:\n"
            f"{original[:280].strip()}\n\n"
            "After:\n"
            f"{updated['transcript'][:280].strip()}\n"
        )
        print(extra)
        path = Path("/tmp/format-excerpt.md")
        previous = path.read_text() if path.exists() else ""
        path.write_text(previous + extra)

    def test_redo_starts_from_transcript_raw(self):
        sermon = "The Lord is kind to his people today and every day after this one. " * 30
        raw = liturgy(sermon)
        lesson = {
            "id": "redo",
            "outline": [],
            "transcript": sermon,
            "transcript_raw": raw,
        }

        class CutOnly:
            def complete_json(self, *, schema, **kwargs):
                if "sermon_start_anchor" in schema["properties"]:
                    return {"sermon_start_anchor": "The Lord is kind to his people today"}
                return {"paragraph_anchors": [], "sections": []}

        updated = format_lesson_record(lesson, client=CutOnly())
        self.assertEqual(updated["transcript_raw"], raw)
        self.assertNotIn("remain standing", updated["transcript"].lower())
        self.assertTrue(updated["transcript"].startswith("The Lord is kind"))

    def test_lesson_page_overwrite_and_catalog_strip_raw_transcript(self):
        lesson = load_real("2026-11-29-spent-for-your-souls.json")
        original = lesson["transcript"]
        preamble = "Starting next Lord's Day, we'll begin our Advent series"
        model = SliceModel(preamble, [])
        formatted = format_lesson_record(dict(lesson), client=model, chunk_chars=20000)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = root / "data"
            data.mkdir()
            path = data / f"{formatted['id']}.json"
            path.write_text(json.dumps(formatted, indent=2) + "\n")
            page = write_lesson_page(formatted, data, overwrite=True)
            html = page.read_text()
            self.assertIn(formatted["title"], html)
            blob = html.split("window.LESSON_DATA = ", 1)[1]
            embedded = json.loads(blob[:blob.rindex(";")])
            self.assertEqual(embedded["transcript_raw"], original)
            self.assertNotIn("remain standing", embedded["transcript"][:400].lower())
            self.assertIn("formatted", embedded)
            stamped = page.read_bytes()
            changed = dict(formatted)
            changed["title"] = "A different title"
            self.assertIsNone(write_lesson_page(changed, data, overwrite=False))
            self.assertEqual(page.read_bytes(), stamped)
            write_lesson_page(changed, data, overwrite=True)
            self.assertIn("A different title", page.read_text())

            count = rebuild_data_js(data)
            catalog = (root / "js" / "data.js").read_text()
            self.assertEqual(count, 1)
            self.assertTrue(catalog.startswith("// Auto-generated from data/*.json\nwindow.LIBRARY_DATA = "))
            self.assertNotIn('"transcript":', catalog)
            self.assertNotIn('"transcript_raw":', catalog)
            self.assertIn(formatted["id"], catalog)

    def test_library_order_and_dry_run_do_not_write(self):
        if not LIBRARY_DATA.exists():
            self.skipTest("sermon-library checkout is not available")
        loaded = load_lesson_files(LIBRARY_DATA)
        pending = select_pending(loaded, 10000)
        self.assertGreaterEqual(len(pending), 3)
        self.assertEqual(
            [lesson["id"] for _, lesson in pending[:3]],
            [
                "2026-11-29-spent-for-your-souls",
                "2026-11-29-the-resurrection-and-the-reliability-of-the-bible",
                "2026-11-29-things-to-remember",
            ],
        )
        saw_undated = False
        for _, lesson in pending:
            if is_iso_date(lesson.get("date")):
                self.assertFalse(saw_undated)
            else:
                saw_undated = True
        before = subprocess.check_output(["git", "-C", "/tmp/sermon-library", "status", "--porcelain"], text=True)
        result = subprocess.run(
            [sys.executable, str(ROOT / "backfill_transcripts.py"), "--dry-run", "--limit", "3", "--data-dir", str(LIBRARY_DATA)],
            check=False,
            capture_output=True,
            text=True,
            env={**os.environ, "ANTHROPIC_API_KEY": ""},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        pending_lines = [line for line in result.stdout.splitlines() if line.startswith("PENDING\t")]
        self.assertEqual(len(pending_lines), 3)
        self.assertIn("2026-11-29-spent-for-your-souls", pending_lines[0])
        self.assertIn("add paragraphs and outline headers", pending_lines[0])
        after = subprocess.check_output(["git", "-C", "/tmp/sermon-library", "status", "--porcelain"], text=True)
        self.assertEqual(before, after)

    def test_backfill_skips_a_failed_record_and_still_fills_the_limit(self):
        calls = []

        def fake(lesson, **kwargs):
            calls.append(lesson["id"])
            if lesson["id"] == "bad-new":
                raise FormatRejected("retained text does not match")
            if lesson["id"] == "bad-api":
                raise RuntimeError("api down")
            updated = dict(lesson)
            updated["transcript"] = "Cleaned sermon text."
            updated["transcript_raw"] = lesson["transcript"]
            updated["formatted"] = "claude-haiku-5-5/1"
            return updated

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = root / "data"
            data.mkdir()
            lessons = [
                ("bad-new", "2026-11-29"),
                ("bad-api", "2026-11-22"),
                ("good-a", "2026-11-15"),
                ("good-b", "2026-11-08"),
                ("good-c", "2026-10-01"),
            ]
            for lesson_id, date in lessons:
                record = {
                    "id": lesson_id,
                    "title": lesson_id,
                    "date": date,
                    "speaker": "Pastor",
                    "transcript": f"Transcript for {lesson_id}.",
                    "outline": [],
                    "tags": [],
                    "scripture_references": [],
                    "summary": "",
                }
                (data / f"{lesson_id}.json").write_text(json.dumps(record))
            summary = root / "summary.md"
            with mock.patch.dict(os.environ, {
                "ANTHROPIC_API_KEY": "test-key",
                "GITHUB_STEP_SUMMARY": str(summary),
                "FORMAT_REPORT": str(root / "report.md"),
            }):
                with mock.patch("backfill_transcripts.format_lesson_record", side_effect=fake):
                    code = run(data, limit=2, dry_run=False)
            self.assertEqual(code, 0)
            self.assertEqual(calls, ["bad-new", "bad-api", "good-a", "good-b"])
            self.assertEqual(json.loads((data / "good-a.json").read_text())["formatted"], "claude-haiku-5-5/1")
            self.assertNotIn("formatted", json.loads((data / "bad-new.json").read_text()))
            self.assertNotIn("formatted", json.loads((data / "good-c.json").read_text()))
            text = summary.read_text()
            self.assertIn("- formatted: 2", text)
            self.assertIn("- skipped: 1", text)
            self.assertIn("- failed: 1", text)
            self.assertIn("- remaining unformatted: 3", text)
            self.assertIn("retained text does not match", text)
            self.assertTrue((root / "lesson" / "good-a.html").exists())
            self.assertTrue((root / "lesson" / "good-b.html").exists())
            self.assertFalse((root / "lesson" / "good-c.html").exists())

    def test_workflows_keep_schedule_limit_and_backfill_is_dispatch_only(self):
        generate = (ROOT / ".github/workflows/generate.yml").read_text()
        backfill = (ROOT / ".github/workflows/backfill-transcripts.yml").read_text()
        script = (ROOT / "generate_sermons.py").read_text()
        self.assertIn('cron: "0 14 * * 1"', generate)
        self.assertIn('default: "4"', generate)
        self.assertIn("soundcloud:users:944857777", generate)
        self.assertIn("soundcloud:users:189943678", generate)
        self.assertIn("group: sermon-library", generate)
        self.assertIn("group: sermon-library", backfill)
        self.assertNotIn("schedule:", backfill)
        self.assertIn("workflow_dispatch:", backfill)
        self.assertIn('default: "10"', backfill)
        self.assertIn("push_to_main:", backfill)
        self.assertIn("default: false", backfill)
        self.assertIn("github.event.inputs.push_to_main != 'true'", backfill)
        self.assertIn("github.event.inputs.push_to_main == 'true'", backfill)
        self.assertIn("git stash && git pull --rebase origin main && git stash pop", backfill)
        self.assertIn("secrets.SERMON_LIBRARY_TOKEN", backfill)
        self.assertIn("secrets.ANTHROPIC_API_KEY", backfill)
        self.assertIn('model="whisper-large-v3"', script)
        self.assertIn('model="qwen/qwen3.8-27b"', script)
        self.assertIn("format_lesson_record(lesson)", script)


if __name__ == "__main__":
    unittest.main()
