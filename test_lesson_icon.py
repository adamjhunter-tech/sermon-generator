#!/usr/bin/env python3
"""Lesson pages the generator writes or rewrites keep the iOS home-screen icon."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from archive_import import apply_date_fill
from backfill_transcripts import run as run_backfill
from generate_sermons import (
    LESSON_APPLE_TOUCH_ICON,
    ensure_lesson_apple_touch_icon,
    render_lesson_page,
    write_lesson_page,
)
from normalize_series import run as run_series
from normalize_speakers import run as run_speakers
from normalize_topics import run as run_topics


ICON_LINK = f"  {LESSON_APPLE_TOUCH_ICON}"
ROOT_ICON = 'href="apple-touch-icon.png"'


def _lesson(**overrides):
    lesson = {
        "id": "2026-01-01-grace",
        "title": "Is Grace Enough?",
        "speaker": "Pastor Tito Lyro",
        "date": "2026-01-01",
        "session": "AM",
        "series": None,
        "outline": [],
        "scripture_references": [],
        "tags": [],
        "summary": "Keep this summary.",
        "transcript": "Keep this transcript.",
    }
    lesson.update(overrides)
    return lesson


def _assert_lesson_icon(test, html):
    test.assertIn(ICON_LINK, html)
    test.assertEqual(html.count('rel="apple-touch-icon"'), 1)
    test.assertIn('href="../apple-touch-icon.png"', html)
    test.assertNotIn(f'  <link rel="apple-touch-icon" sizes="180x180" {ROOT_ICON}>', html)
    head = html.split("</head>", 1)[0]
    test.assertIn(ICON_LINK, head)
    viewport_at = head.find('name="viewport"')
    icon_at = head.find("apple-touch-icon")
    title_at = head.find("<title>")
    test.assertLess(viewport_at, icon_at)
    test.assertLess(icon_at, title_at)


def _strip_icon(html: str) -> str:
    return html.replace(ICON_LINK + "\n", "", 1)


class LessonIconTemplateTests(unittest.TestCase):
    def test_render_and_write_include_the_lesson_icon_link(self):
        lesson = _lesson()
        html = render_lesson_page(lesson, [])
        _assert_lesson_icon(self, html)
        self.assertIn("Is Grace Enough?", html)
        self.assertIn("Keep this transcript.", html)

        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            data.mkdir()
            page = write_lesson_page(lesson, data, overwrite=True)
            written = page.read_text(encoding="utf-8")
            _assert_lesson_icon(self, written)
            self.assertEqual(written, html)

            stamped = page.read_bytes()
            changed = dict(lesson, title="A different title")
            self.assertIsNone(write_lesson_page(changed, data, overwrite=False))
            self.assertEqual(page.read_bytes(), stamped)

            write_lesson_page(changed, data, overwrite=True)
            rewritten = page.read_text(encoding="utf-8")
            _assert_lesson_icon(self, rewritten)
            self.assertIn("A different title", rewritten)

    def test_ensure_inserts_a_missing_icon_and_leaves_an_existing_one(self):
        html = render_lesson_page(_lesson(), [])
        self.assertEqual(ensure_lesson_apple_touch_icon(html), html)
        missing = _strip_icon(html)
        self.assertNotIn("apple-touch-icon", missing)
        restored = ensure_lesson_apple_touch_icon(missing)
        _assert_lesson_icon(self, restored)
        self.assertEqual(restored, html)


class LessonIconRewriteTests(unittest.TestCase):
    def test_backfill_rewrite_keeps_the_icon_link(self):
        def fake(lesson, client=None, reraise=False):
            updated = dict(lesson)
            updated["transcript"] = "Cleaned sermon text."
            updated["transcript_raw"] = lesson["transcript"]
            updated["formatted"] = "claude-haiku-5-5/1"
            return updated

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = root / "data"
            data.mkdir()
            lesson = _lesson(id="good-a", title="good-a", date="2026-11-15")
            (data / "good-a.json").write_text(json.dumps(lesson), encoding="utf-8")
            page = write_lesson_page(lesson, data, overwrite=True)
            page.write_text(_strip_icon(page.read_text(encoding="utf-8")), encoding="utf-8")
            self.assertNotIn("apple-touch-icon", page.read_text(encoding="utf-8"))

            with mock.patch.dict("os.environ", {"ANTHROPIC_API_KEY": "test-key"}):
                with mock.patch("backfill_transcripts.format_lesson_record", side_effect=fake):
                    with mock.patch("backfill_transcripts.AnthropicClient"):
                        code = run_backfill(data, limit=1, dry_run=False)
            self.assertEqual(code, 0)
            rewritten = (root / "lesson" / "good-a.html").read_text(encoding="utf-8")
            _assert_lesson_icon(self, rewritten)
            self.assertIn("Cleaned sermon text.", rewritten)

    def test_archive_date_fill_rewrite_keeps_the_icon_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            data.mkdir()
            original = _lesson(
                id="undated-living-by-the-book",
                title="Living by the Book",
                date=None,
                session="",
            )
            (data / "undated-living-by-the-book.json").write_text(
                json.dumps(original), encoding="utf-8"
            )
            page = write_lesson_page(original, data, overwrite=True)
            page.write_text(_strip_icon(page.read_text(encoding="utf-8")), encoding="utf-8")

            status, detail = apply_date_fill(
                {
                    "identifier": "01-01-23-living-by-the-book",
                    "library_id": "undated-living-by-the-book",
                    "parsed_date": "2023-01-01",
                    "session": "AM",
                    "archive_url": "https://archive.org/details/01-01-23-living-by-the-book",
                },
                data,
            )
            self.assertEqual(status, "date-filled")
            self.assertEqual(detail, "undated-living-by-the-book")
            rewritten = (Path(tmp) / "lesson" / "undated-living-by-the-book.html").read_text(
                encoding="utf-8"
            )
            _assert_lesson_icon(self, rewritten)
            self.assertIn("Listen on Archive.org", rewritten)
            self.assertIn("2023-01-01", rewritten)
            self.assertIn("Keep this transcript.", rewritten)

    def test_series_normalization_rewrite_keeps_the_icon_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = root / "data"
            data.mkdir()
            renamed = _lesson(
                id="2026-05-24-sovereignty",
                title="The Sovereignty of God",
                date="2026-05-24",
                series="Calm in the Character of God",
                series_part=4,
                transcript="anxious heart transcript must stay",
            )
            sibling = _lesson(
                id="2026-05-17-omniscience",
                title="Omniscience",
                date="2026-05-17",
                series="Anxiety and the Character of God",
                series_part=2,
                transcript="sibling transcript must stay",
            )
            for lesson in (renamed, sibling):
                (data / f"{lesson['id']}.json").write_text(
                    json.dumps(lesson, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8",
                )
                page = write_lesson_page(lesson, data, overwrite=True, records=[renamed, sibling])
                page.write_text(_strip_icon(page.read_text(encoding="utf-8")), encoding="utf-8")

            self.assertEqual(run_series(data, dry_run=False), 0)
            renamed_page = (root / "lesson" / "2026-05-24-sovereignty.html").read_text(
                encoding="utf-8"
            )
            sibling_page = (root / "lesson" / "2026-05-17-omniscience.html").read_text(
                encoding="utf-8"
            )
            _assert_lesson_icon(self, renamed_page)
            _assert_lesson_icon(self, sibling_page)
            self.assertIn("Anxiety and the Character of God", renamed_page)
            self.assertIn("anxious heart transcript must stay", renamed_page)
            self.assertIn("sibling transcript must stay", sibling_page)

    def test_speaker_and_topic_rewrites_restore_a_missing_icon_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = root / "data"
            data.mkdir()
            speaker_lesson = _lesson(
                id="2026-04-04-tim",
                title="Mr. Tim Prussic on Prayer",
                speaker="Mr. Tim Prussic",
                date="2026-04-04",
                tags=[{"tag": "Prayer", "source": "detected"}],
                transcript="Mr. Tim Prussic stays in the transcript.",
            )
            topic_lesson = _lesson(
                id="2026-01-01-grace",
                title="Is Grace Enough?",
                date="2026-01-01",
                series="Psalm 119",
                tags=[
                    {"tag": "grace", "source": "detected"},
                    {"tag": "Philippians", "source": "detected"},
                ],
                scripture_references=[
                    {"reference": "Psalm 23", "type": "quoted", "source": "detected"},
                ],
                transcript="The transcript must stay.",
            )
            for lesson in (speaker_lesson, topic_lesson):
                (data / f"{lesson['id']}.json").write_text(
                    json.dumps(lesson, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8",
                )
                page = write_lesson_page(
                    lesson, data, overwrite=True, records=[speaker_lesson, topic_lesson]
                )
                page.write_text(_strip_icon(page.read_text(encoding="utf-8")), encoding="utf-8")
                self.assertNotIn("apple-touch-icon", page.read_text(encoding="utf-8"))

            self.assertEqual(run_speakers(data, dry_run=False), 0)
            speaker_page = (root / "lesson" / "2026-04-04-tim.html").read_text(encoding="utf-8")
            _assert_lesson_icon(self, speaker_page)
            self.assertIn("<span>&#128100; Pastor Tim Prussic</span>", speaker_page)
            self.assertIn("Mr. Tim Prussic stays in the transcript.", speaker_page)

            topic_page_before = (root / "lesson" / "2026-01-01-grace.html").read_text(
                encoding="utf-8"
            )
            self.assertNotIn("apple-touch-icon", topic_page_before)
            self.assertEqual(run_topics(data, dry_run=False), 0)
            topic_page = (root / "lesson" / "2026-01-01-grace.html").read_text(encoding="utf-8")
            _assert_lesson_icon(self, topic_page)
            self.assertIn(">Grace</span>", topic_page)
            self.assertIn("The transcript must stay.", topic_page)


if __name__ == "__main__":
    unittest.main()
