#!/usr/bin/env python3
"""Series alias map: exact names, punctuation folding, and a series-only rewrite."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from generate_sermons import build_lesson, canonical_series, load_series_aliases, write_lesson_page
from normalize_series import replace_series_value, run


class SeriesAliasTests(unittest.TestCase):
    def test_map_covers_the_approved_names(self):
        aliases = load_series_aliases()
        self.assertEqual(
            [old for old, _new in aliases.entries],
            [
                "Second Corinthians",
                "Second Letter to the Church at Corinth",
                "Reliability of the Bible",
                "Reliability of Scripture",
                "American Presbyterians and the Revolutionary Era",
                "Core of Calvinism",
                "The Core of the Reformed Faith - Living for God’s Glory",
                "The First Year of the Life of Christ",
                "John the Baptizer",
                "John’s Testimony of Jesus",
                "A Call to Discernment",
                "Your Truth and Other Lies",
                "Praying with Paul: A Call to Spiritual Reformation",
                "City's Ecclesiology",
                "Soteriology: The Westminster Confession of Faith",
                "Westminster Standards",
                "The Larger Catechism and the Lord's Supper",
                "Westminster Larger Catechism: Prayer",
                "Ordo Salutis",
                "Covenant Theology",
                "Reformation Series: Men of the Church Pre-Reformation",
                "Reformation Series: Medieval Thinkers",
                "Reformation Series: Minds of the Medieval Ages",
                "Calm in the Character of God",
                "Anxiety",
                "An Ominous Beginning",
                "The Book of Job",
                "Jesus Christ—The Final Revelation",
                "2020 Ron Tabor Lecture Series",
                "Runtabers Lecture Series",
                "Runtabers Lecture Series on Historic Pre-Millennialism",
            ],
        )
        self.assertEqual(canonical_series("Second Corinthians"), "2 Corinthians")
        self.assertEqual(canonical_series("Covenant Theology"), "A Journey into Covenant Theology")
        self.assertEqual(canonical_series("Anxiety"), "Anxiety and the Character of God")
        self.assertEqual(canonical_series("Reformation Series: Medieval Thinkers"), "Reformation Series")
        self.assertEqual(
            canonical_series("2020 Ron Tabor Lecture Series"),
            "2020 Ron Taber Lecture Series",
        )
        self.assertEqual(
            canonical_series("2020 Ron Taber Lecture Series"),
            "2020 Ron Taber Lecture Series",
        )
        self.assertEqual(
            canonical_series("Runtabers Lecture Series"),
            "Ron Taber Lecture Series on Historic Pre-Millennialism",
        )
        self.assertEqual(
            canonical_series("Runtabers Lecture Series on Historic Pre-Millennialism"),
            "Ron Taber Lecture Series on Historic Pre-Millennialism",
        )
        self.assertEqual(
            canonical_series("Ron Taber Lecture Series on Historic Pre-Millennialism"),
            "Ron Taber Lecture Series on Historic Pre-Millennialism",
        )

    def test_punctuation_variants_match_and_other_names_do_not(self):
        straight_john = "John's Testimony of Jesus"
        curly_john = "John’s Testimony of Jesus"
        self.assertEqual(canonical_series(straight_john), "The First Year of Jesus' Ministry")
        self.assertEqual(canonical_series(curly_john), "The First Year of Jesus' Ministry")
        straight_glory = "The Core of the Reformed Faith - Living for God's Glory"
        self.assertEqual(canonical_series(straight_glory), "Core of the Reformed Faith")
        self.assertEqual(
            canonical_series("Jesus Christ-The Final Revelation"),
            "Hebrews",
        )
        self.assertEqual(
            canonical_series("Jesus Christ–The Final Revelation"),
            "Hebrews",
        )
        self.assertEqual(
            canonical_series("Jesus Christ—The Final Revelation"),
            "Hebrews",
        )
        # Hebrews 11 was filed under a similar Corinthian name. It is not an alias.
        self.assertEqual(
            canonical_series("Second Letter to the Corinthians"),
            "Second Letter to the Corinthians",
        )
        self.assertIsNone(canonical_series(None))
        self.assertEqual(canonical_series("Fears, Worries, Anxiety"), "Fears, Worries, Anxiety")
        self.assertEqual(canonical_series("2 Corinthians"), "2 Corinthians")
        self.assertEqual(canonical_series("Reformation Series"), "Reformation Series")

    def test_build_lesson_writes_the_canonical_series(self):
        lesson = build_lesson(
            {"title": "Giving", "pubDate": "", "link": ""},
            {"title": "Giving", "date": "2026-10-18", "series": "Second Corinthians", "series_part": 3},
            "transcript",
        )
        self.assertEqual(lesson["series"], "2 Corinthians")
        self.assertEqual(lesson["series_part"], 3)
        self.assertEqual(lesson["transcript"], "transcript")

    def test_replace_series_value_leaves_every_other_byte(self):
        old = "Second Corinthians"
        body = {
            "id": "example",
            "series": old,
            "summary": 'He said "series": "Second Corinthians" in passing.',
            "transcript": "The series Second Corinthians stays in the transcript.",
            "tags": [{"tag": "giving", "source": "detected"}],
        }
        text = json.dumps(body, indent=2, ensure_ascii=False) + "\n"
        updated = replace_series_value(text, old, "2 Corinthians")
        parsed = json.loads(updated)
        self.assertEqual(parsed["series"], "2 Corinthians")
        parsed["series"] = old
        self.assertEqual(parsed, body)
        self.assertIn("The series Second Corinthians stays in the transcript.", updated)
        # The series token is the only replacement. The summary's quoted name stays.
        self.assertEqual(text.replace('"series": "Second Corinthians"', '"series": "2 Corinthians"', 1), updated)

    def test_normalize_rewrites_series_only_and_refreshes_pages(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = root / "data"
            data.mkdir()
            kept = {
                "id": "2026-06-14-hoped-for",
                "title": "The Substance of Things Hoped For",
                "date": "2026-06-14",
                "series": "Second Letter to the Corinthians",
                "series_part": None,
                "transcript": "Hebrews 11 transcript must stay",
            }
            renamed = {
                "id": "2026-05-24-sovereignty",
                "title": "The Sovereignty of God",
                "date": "2026-05-24",
                "series": "Calm in the Character of God",
                "series_part": 4,
                "transcript": "anxious heart transcript must stay",
                "summary": "Leave this summary alone.",
            }
            sibling = {
                "id": "2026-05-17-omniscience",
                "title": "Omniscience",
                "date": "2026-05-17",
                "series": "Anxiety and the Character of God",
                "series_part": 2,
                "transcript": "sibling transcript must stay",
            }
            originals = (kept, renamed, sibling)
            for lesson in originals:
                (data / f"{lesson['id']}.json").write_text(
                    json.dumps(lesson, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8",
                )
            for lesson in originals:
                write_lesson_page(lesson, data, overwrite=True, records=list(originals))
            kept_bytes = (data / "2026-06-14-hoped-for.json").read_bytes()
            kept_page = (root / "lesson" / "2026-06-14-hoped-for.html").read_bytes()
            sibling_before = (root / "lesson" / "2026-05-17-omniscience.html").read_text()
            self.assertIn("Part 2 of 1", sibling_before)
            self.assertEqual(run(data, dry_run=True), 0)
            self.assertEqual((data / "2026-06-14-hoped-for.json").read_bytes(), kept_bytes)
            self.assertEqual((root / "lesson" / "2026-06-14-hoped-for.html").read_bytes(), kept_page)
            self.assertEqual(
                (root / "lesson" / "2026-05-17-omniscience.html").read_text(),
                sibling_before,
            )
            self.assertFalse((root / "js" / "data.js").exists())

            self.assertEqual(run(data, dry_run=False), 0)
            self.assertEqual((data / "2026-06-14-hoped-for.json").read_bytes(), kept_bytes)
            self.assertEqual((root / "lesson" / "2026-06-14-hoped-for.html").read_bytes(), kept_page)
            rewritten = json.loads((data / "2026-05-24-sovereignty.json").read_text())
            self.assertEqual(rewritten["series"], "Anxiety and the Character of God")
            self.assertEqual(rewritten["transcript"], renamed["transcript"])
            self.assertEqual(rewritten["summary"], renamed["summary"])
            self.assertEqual(rewritten["series_part"], 4)
            sibling_after = json.loads((data / "2026-05-17-omniscience.json").read_text())
            self.assertEqual(sibling_after, sibling)

            renamed_page = (root / "lesson" / "2026-05-24-sovereignty.html").read_text()
            sibling_page = (root / "lesson" / "2026-05-17-omniscience.html").read_text()
            self.assertIn("Anxiety and the Character of God", renamed_page)
            self.assertNotIn("Calm in the Character of God", renamed_page)
            self.assertIn("anxious heart transcript must stay", renamed_page)
            self.assertIn("Part 2 of 2", sibling_page)
            self.assertIn("sibling transcript must stay", sibling_page)
            self.assertNotEqual(sibling_page, sibling_before)
            catalog = (root / "js" / "data.js").read_text()
            self.assertIn("Anxiety and the Character of God", catalog)
            self.assertNotIn("anxious heart transcript must stay", catalog)
            self.assertNotIn("Hebrews 11 transcript must stay", catalog)

            self.assertEqual(run(data, dry_run=True), 0)


class NormalizeWorkflowTests(unittest.TestCase):
    def test_workflow_is_dispatch_only(self):
        workflow = (Path(__file__).resolve().parent / ".github/workflows/normalize-series.yml").read_text()
        self.assertNotIn("schedule:", workflow)
        self.assertIn("workflow_dispatch:", workflow)
        self.assertIn("push_to_main:", workflow)
        self.assertIn("default: false", workflow)
        self.assertIn("group: sermon-library", workflow)
        self.assertIn("cancel-in-progress: false", workflow)
        self.assertIn("secrets.SERMON_LIBRARY_TOKEN", workflow)
        self.assertIn("github.event.inputs.push_to_main != 'true'", workflow)
        self.assertIn("github.event.inputs.push_to_main == 'true'", workflow)
        self.assertIn("git stash && git pull --rebase origin main && git stash pop", workflow)
        self.assertIn("git add data lesson js/data.js", workflow)
        self.assertIn("git add data/ js/data.js lesson/", workflow)
        self.assertIn("normalize_series.py", workflow)


class ArchiveSeriesTests(unittest.TestCase):
    def test_archive_import_writes_the_canonical_series(self):
        from archive_import import import_one

        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            data.mkdir()
            row = {
                "identifier": "new-sermon",
                "parsed_date": "2026-10-18",
                "session": "AM",
                "title": "The Grace of Giving",
                "mp3_url": "https://archive.org/download/new-sermon/a.mp3",
                "archive_url": "https://archive.org/details/new-sermon",
                "original_filename": "10-18-26.mp3",
            }

            def fake_download(_url, dest):
                dest.write_bytes(b"mp3")

            def fake_transcribe(_path):
                return "archive transcript stays intact"

            def fake_analysis(_transcript, _description, rss_date):
                return {
                    "title": "The Grace of Giving",
                    "speaker": "Pastor Tito Lyro",
                    "date": rss_date,
                    "session": "AM",
                    "series": "Jesus Christ-The Final Revelation",
                    "series_part": 2,
                    "tags": [{"tag": "revelation", "source": "detected"}],
                    "scripture_references": [],
                    "outline": [],
                    "summary": "A summary.",
                }

            env = {"GROQ_API_KEY": "test-key", "ANTHROPIC_API_KEY": "", "ARCHIVE_GROQ_PAUSE_SECONDS": "0"}
            with mock.patch.dict(os.environ, env, clear=False):
                with mock.patch("archive_import.download_audio", fake_download):
                    with mock.patch("archive_import.transcribe_archive_audio", fake_transcribe):
                        with mock.patch("archive_import.analyze_with_groq", fake_analysis):
                            status, detail = import_one(row, data)
            self.assertEqual(status, "imported", detail)
            written = json.loads((data / f"{detail}.json").read_text())
            self.assertEqual(written["series"], "Hebrews")
            self.assertEqual(written["series_part"], 2)
            self.assertEqual(written["transcript"], "archive transcript stays intact")
            self.assertEqual(written["archive_url"], row["archive_url"])


if __name__ == "__main__":
    unittest.main()
