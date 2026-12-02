#!/usr/bin/env python3
"""Decisions, date parsing, and a mocked import for the archive.org one-off."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import archive_import
from archive_import import (
    DATE_FILL,
    IMPORT,
    SKIP_DUPLICATE,
    SKIP_EXISTING,
    SKIP_NON_SERMON,
    SKIP_OTHER_YEAR,
    SKIP_UNCERTAIN,
    LibraryIndex,
    apply_date_fill,
    decide_item,
    dedupe_rows,
    display_title_from_filename,
    load_manifest,
    parse_sermon_date,
    run_date_fill,
    run_import,
    run_manifest,
    titles_are_similar,
)
from generate_sermons import render_lesson_page


ROOT = Path(__file__).resolve().parent
FIXTURES = ROOT / "tests" / "fixtures" / "archive"


def _lesson(lesson_id, title, date=None, session=None):
    return {"id": lesson_id, "title": title, "date": date, "session": session}


def _load_fixture(identifier):
    return json.loads((FIXTURES / f"{identifier}.json").read_text())


class DateParsingTests(unittest.TestCase):
    def test_real_filename_patterns(self):
        cases = [
            ("01-31-10-the-lord-is-king.mp3", "", "", "2010-01-31", None),
            ("06-08-2025-pm-the-day-of-the-lord.mp3", "", "", "2025-06-08", "PM"),
            ("12-28-08-Rev.TitoLyro-A2009Resolution-christFirst.mp3", "", "", "2008-12-28", None),
            ("02-15-15 - He is Not a Tame God - 1 Samuel 5 - Rev. Tito Lyro.mp3", "", "", "2015-02-15", None),
            ("Who Are You Following? - Pastor Tito Lyro - Luke 9-23-27.mp3", "", "", None, None),
            ("Church Growth and Sound Doctrine (Acts 15) - Rev. Steve Brinegar - 8:5:14, 8.32 PM.mp3", "", "", "2014-08-05", "PM"),
            ("050408__Rev._Tito_Lyro__God_is_Spirit__John_4.2026.mp3", "", "", "2008-05-04", None),
            ("7–21-24 - The Core of Calvinism.mp3", "", "", "2024-07-21", None),
            ("03–29-20 - All You Need is Love - John 21.mp3", "", "", "2020-03-29", None),
            ("11-12-23 -PM- Spheres of Government.mp3", "", "", "2023-11-12", "PM"),
            ("9-22-24 - The Ministry of the Holy Spirit.mp3", "", "", "2024-09-22", None),
        ]
        for filename, title, identifier, expected_date, expected_session in cases:
            found_date, session, _source = parse_sermon_date(filename, title, identifier)
            self.assertEqual(found_date, expected_date, filename)
            self.assertEqual(session, expected_session, filename)

    def test_metadata_date_is_not_a_sermon_date(self):
        # The metadata date on this item is 2014-02-15. The filename says 2015-02-15.
        meta = _load_fixture("021515HeIsNotATameGod1Samuel5Rev.TitoLyro")
        filename = next(
            entry["name"] for entry in meta["files"]
            if str(entry.get("name", "")).lower().endswith(".mp3")
        )
        found, _session, source = parse_sermon_date(filename, meta["metadata"]["title"], "")
        self.assertEqual(found, "2015-02-15")
        self.assertEqual(source, "filename")
        self.assertNotEqual(found, "2014-02-15")

    def test_compact_filename_title_drops_speaker_and_passage(self):
        title = display_title_from_filename(
            "09-20-09-Rev.TitoLyro-DontGiveUp-Hebrews4.14-16.mp3"
        )
        self.assertEqual(title, "Dont Give Up")


class DecisionTests(unittest.TestCase):
    def setUp(self):
        self.library = [
            _lesson("undated-living-by-the-book", "Living by the Book"),
            _lesson("2021-06-06-who-are-you-following", "Who Are You Following?", "2021-06-06", "PM"),
            _lesson("2014-02-15-he-is-not-a-tame-god", "He is Not a Tame God", "2014-02-15", "AM"),
            _lesson("2008-12-28-christ-first", "Christ First", "2008-12-28", "AM"),
            _lesson("2020-03-29-all-you-need-is-love", "All You Need is Love", "2020-03-29"),
            _lesson("undated-dont-give-up", "Don't Give Up!"),
            _lesson("2024-06-14-the-love-of-christ-compels-us", "The Love of Christ Compels Us", "2024-06-14", "AM"),
        ]
        self.index = LibraryIndex(self.library)
        scrape = json.loads((FIXTURES / "scrape.json").read_text())
        self.items = {item["identifier"]: item for item in scrape["items"]}

    def _row(self, identifier):
        return decide_item(self.items[identifier], _load_fixture(identifier), self.index)

    def test_real_items_get_conservative_decisions(self):
        living = self._row("01-01-23-living-by-the-book-psalm-119-169-176-pastor-tito-lyro")
        self.assertEqual(living["decision"], DATE_FILL)
        self.assertEqual(living["library_id"], "undated-living-by-the-book")
        self.assertEqual(living["parsed_date"], "2023-01-01")
        self.assertIn("archive.org/download/", living["mp3_url"])

        following = self._row("who-are-you-following-pastor-tito-lyro-luke-9-23-27")
        self.assertIsNone(following["parsed_date"])
        self.assertEqual(following["decision"], SKIP_UNCERTAIN)
        self.assertIn("2021-06-06-who-are-you-following", following["reason"])

        tame = self._row("021515HeIsNotATameGod1Samuel5Rev.TitoLyro")
        self.assertEqual(tame["parsed_date"], "2015-02-15")
        self.assertEqual(tame["decision"], SKIP_OTHER_YEAR)
        self.assertEqual(tame["library_id"], "2014-02-15-he-is-not-a-tame-god")

        christ = self._row("A2009Resolution-christFirst-Colossians1.15-23-PastorTitoLyro")
        self.assertEqual(christ["parsed_date"], "2008-12-28")
        self.assertEqual(christ["decision"], SKIP_EXISTING)
        self.assertEqual(christ["library_id"], "2008-12-28-christ-first")

        love = self._row("03-2920allyouneedislovejohn21rev.titolyro")
        self.assertEqual(love["parsed_date"], "2020-03-29")
        self.assertEqual(love["decision"], SKIP_EXISTING)

        spheres = self._row("11-12-23-pm-spheres-of-government-1-peter-2-13-17-pastor-tito-lyro")
        self.assertEqual(spheres["decision"], IMPORT)
        self.assertEqual(spheres["session"], "PM")
        self.assertEqual(spheres["parsed_date"], "2023-11-12")

        self.assertEqual(
            self._row("AACLOW031614Rev.TitoLyroEspeciallyTheHouseholdOfFaithJohn13117")["decision"],
            SKIP_NON_SERMON,
        )
        self.assertEqual(self._row("112215SpecialMusic")["decision"], SKIP_NON_SERMON)

    def test_same_title_other_year_is_not_imported(self):
        # A second preaching of a title the library already has, in another year.
        item = {
            "identifier": "06-14-18-the-love-of-christ-compels-us",
            "title": "06 14 18 The Love of Christ Compels Us",
        }
        metadata = {
            "metadata": {"identifier": item["identifier"], "title": item["title"], "date": "2019-01-01"},
            "files": [{
                "name": "06-14-18 - The Love of Christ Compels Us - Pastor Tito Lyro.mp3",
                "source": "original",
                "format": "VBR MP3",
                "size": "1000",
            }],
        }
        row = decide_item(item, metadata, self.index)
        self.assertEqual(row["parsed_date"], "2018-06-14")
        self.assertEqual(row["decision"], SKIP_OTHER_YEAR)
        self.assertNotEqual(row["decision"], IMPORT)

    def test_part_numbers_are_different_sermons(self):
        self.assertFalse(titles_are_similar(
            "its war part 1",
            "its war part 2",
        ))
        self.assertTrue(titles_are_similar(
            "its war",
            "its war part 1",
        ))

    def test_internal_duplicate_keeps_one_copy(self):
        first = {
            "identifier": "alpha",
            "parsed_date": "2010-01-03",
            "normalized_title": "remembering gods deliverance",
            "decision": IMPORT,
            "original_filename": "a.mp3",
            "audio_source": "original",
            "file_size": 10,
            "reason": "new",
            "library_id": "",
        }
        second = dict(first, identifier="beta", file_size=5, original_filename="b-leveled.mp3")
        dedupe_rows([first, second])
        self.assertEqual(first["decision"], IMPORT)
        self.assertEqual(second["decision"], SKIP_DUPLICATE)
        self.assertIn("alpha", second["reason"])

    def test_mocked_manifest_build_uses_fixture_api_payloads(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            data.mkdir()
            (data / "undated-living-by-the-book.json").write_text(json.dumps(
                _lesson("undated-living-by-the-book", "Living by the Book")
            ))
            out = Path(tmp) / "manifest.json"
            calls = []

            def fake_fetch(url, timeout=60):
                calls.append(url)
                raise AssertionError(f"network call {url}")

            with mock.patch("archive_import.fetch_json", fake_fetch):
                code = run_manifest(
                    data,
                    out,
                    scrape_file=str(FIXTURES / "scrape.json"),
                    metadata_cache=str(FIXTURES),
                )
            self.assertEqual(code, 0)
            self.assertEqual(calls, [])
            manifest = load_manifest(out)
            self.assertEqual(manifest["counts"]["total"], 9)
            by_id = {row["identifier"]: row for row in manifest["items"]}
            self.assertEqual(
                by_id["01-01-23-living-by-the-book-psalm-119-169-176-pastor-tito-lyro"]["decision"],
                DATE_FILL,
            )
            self.assertTrue(out.with_suffix(".csv").is_file())


class PageAndApplyTests(unittest.TestCase):
    def test_missing_soundcloud_url_still_renders_and_archive_link_is_added(self):
        lesson = {
            "id": "2010-01-31-the-lord-is-king",
            "title": "The Lord Is King",
            "speaker": "Pastor Tito Lyro",
            "date": "2010-01-31",
            "session": "AM",
            "outline": [],
            "scripture_references": [],
            "tags": [],
            "archive_url": "https://archive.org/details/01-31-10-the-lord-is-king",
            "transcript": "The Lord is king.",
        }
        html = render_lesson_page(lesson, [])
        self.assertIn("Listen on Archive.org", html)
        self.assertIn("https://archive.org/details/01-31-10-the-lord-is-king", html)
        self.assertNotIn("Listen on SoundCloud", html)
        self.assertIn("The Lord Is King", html)

        both = dict(lesson, soundcloud_url="https://soundcloud.com/olympiabp/example")
        both_html = render_lesson_page(both, [])
        self.assertIn("Listen on SoundCloud", both_html)
        self.assertIn("Listen on Archive.org", both_html)

        neither = dict(lesson)
        neither.pop("archive_url")
        quiet = render_lesson_page(neither, [])
        self.assertNotIn("Listen on SoundCloud", quiet)
        self.assertNotIn("Listen on Archive.org", quiet)
        self.assertIn("window.LESSON_DATA", quiet)

    def test_date_fill_changes_only_date_session_and_archive_url(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            data.mkdir()
            original = {
                "id": "undated-living-by-the-book",
                "title": "Living by the Book",
                "speaker": "Pastor Tito Lyro",
                "date": None,
                "session": "",
                "transcript": "Keep this transcript.",
                "summary": "Keep this summary.",
                "tags": [{"tag": "scripture", "source": "detected"}],
            }
            path = data / "undated-living-by-the-book.json"
            path.write_text(json.dumps(original))
            row = {
                "identifier": "01-01-23-living-by-the-book",
                "library_id": "undated-living-by-the-book",
                "parsed_date": "2023-01-01",
                "session": "AM",
                "archive_url": "https://archive.org/details/01-01-23-living-by-the-book",
            }
            status, detail = apply_date_fill(row, data)
            self.assertEqual(status, "date-filled")
            self.assertEqual(detail, "undated-living-by-the-book")
            updated = json.loads(path.read_text())
            self.assertEqual(updated["date"], "2023-01-01")
            self.assertEqual(updated["session"], "AM")
            self.assertEqual(updated["archive_url"], row["archive_url"])
            self.assertEqual(updated["title"], original["title"])
            self.assertEqual(updated["transcript"], original["transcript"])
            self.assertEqual(updated["summary"], original["summary"])
            self.assertEqual(updated["id"], original["id"])
            self.assertNotIn("soundcloud_url", updated)
            page = (Path(tmp) / "lesson" / "undated-living-by-the-book.html").read_text()
            self.assertIn("Listen on Archive.org", page)
            self.assertIn("2023-01-01", page)

            # A second run does not rewrite a finished row, and a different date is left alone.
            status, _detail = apply_date_fill(row, data)
            self.assertEqual(status, "skipped")
            updated["date"] = "2024-05-19"
            path.write_text(json.dumps(updated))
            status, detail = apply_date_fill(row, data)
            self.assertEqual(status, "skipped")
            self.assertIn("2024-05-19", detail)
            self.assertEqual(json.loads(path.read_text())["title"], "Living by the Book")

    def test_import_reuses_pipeline_and_resumes(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            data.mkdir()
            manifest = {
                "items": [
                    {
                        "identifier": "old-fail",
                        "decision": IMPORT,
                        "parsed_date": "2008-01-06",
                        "session": "AM",
                        "title": "A Salutation",
                        "mp3_url": "https://archive.org/download/old-fail/a.mp3",
                        "archive_url": "https://archive.org/details/old-fail",
                        "original_filename": "01-06-08.mp3",
                    },
                    {
                        "identifier": "new-sermon",
                        "decision": IMPORT,
                        "parsed_date": "2008-01-13",
                        "session": "PM",
                        "title": "The Affection of Christ",
                        "mp3_url": "https://archive.org/download/new-sermon/b.mp3",
                        "archive_url": "https://archive.org/details/new-sermon",
                        "original_filename": "01-13-08 -PM- The Affection of Christ.mp3",
                    },
                    {
                        "identifier": "already",
                        "decision": IMPORT,
                        "parsed_date": "2008-01-20",
                        "session": None,
                        "title": "Already There",
                        "mp3_url": "https://archive.org/download/already/c.mp3",
                        "archive_url": "https://archive.org/details/already",
                        "original_filename": "01-20-08.mp3",
                    },
                ]
            }
            (data / "2008-01-20-already-there.json").write_text(json.dumps({
                "id": "2008-01-20-already-there",
                "title": "Already There",
                "date": "2008-01-20",
                "archive_url": "https://archive.org/details/already",
                "transcript": "do not replace",
            }))
            seen = []

            def fake_download(url, dest):
                dest.write_bytes(b"mp3")

            def fake_transcribe(_path):
                seen.append("transcribe")
                if len(seen) == 1:
                    raise RuntimeError("whisper 429")
                return "The affection of Christ is the sermon text."

            def fake_analysis(_transcript, description, rss_date):
                title = "The Affection of Christ"
                for line in description.splitlines():
                    if line.startswith("Archive title:"):
                        title = line.split(":", 1)[1].strip() or title
                return {
                    "title": title,
                    "speaker": "Pastor Tito Lyro",
                    "date": "1999-01-01",
                    "session": "SS",
                    "series": None,
                    "series_part": None,
                    "tags": [{"tag": "christ", "source": "detected"}],
                    "scripture_references": [],
                    "outline": [{"title": "The affection", "subpoints": [], "scripture": []}],
                    "summary": "Christ's affection for his people.",
                }

            env = {"GROQ_API_KEY": "test-key", "ANTHROPIC_API_KEY": "", "ARCHIVE_GROQ_PAUSE_SECONDS": "0"}
            with mock.patch.dict(os.environ, env, clear=False):
                with mock.patch("archive_import.download_audio", fake_download):
                    with mock.patch("archive_import.transcribe_archive_audio", fake_transcribe):
                        with mock.patch("archive_import.analyze_with_groq", fake_analysis):
                            with mock.patch("archive_import.time.sleep"):
                                code = run_import(manifest, data, limit=1, dry_run=False)
            self.assertEqual(code, 0)
            written = json.loads((data / "2008-01-13-the-affection-of-christ.json").read_text())
            self.assertEqual(written["date"], "2008-01-13")
            self.assertEqual(written["session"], "PM")
            self.assertEqual(written["archive_url"], "https://archive.org/details/new-sermon")
            self.assertNotIn("soundcloud_url", written)
            self.assertIn("affection of Christ", written["transcript"])
            page = (Path(tmp) / "lesson" / "2008-01-13-the-affection-of-christ.html").read_text()
            self.assertIn("Listen on Archive.org", page)
            self.assertNotIn("Listen on SoundCloud", page)
            self.assertEqual(json.loads((data / "2008-01-20-already-there.json").read_text())["transcript"], "do not replace")
            self.assertTrue((Path(tmp) / "js" / "data.js").is_file())
            catalog = (Path(tmp) / "js" / "data.js").read_text()
            self.assertNotIn("affection of Christ is the sermon", catalog)
            self.assertIn("archive_url", catalog)

            # A collision with a different lesson is not overwritten.
            blocker = data / "2008-02-03-to-live-is-christ.json"
            blocker.write_text(json.dumps({
                "id": "2008-02-03-to-live-is-christ",
                "title": "To Live is Christ",
                "date": "2008-02-03",
                "soundcloud_url": "https://soundcloud.com/example/to-live",
                "transcript": "original",
            }))
            clash = {
                "items": [{
                    "identifier": "clash",
                    "decision": IMPORT,
                    "parsed_date": "2008-02-03",
                    "session": None,
                    "title": "To Live is Christ",
                    "mp3_url": "https://archive.org/download/clash/d.mp3",
                    "archive_url": "https://archive.org/details/clash",
                    "original_filename": "02-03-08.mp3",
                }]
            }
            with mock.patch.dict(os.environ, env, clear=False):
                with mock.patch("archive_import.download_audio", fake_download):
                    with mock.patch("archive_import.transcribe_archive_audio", lambda _path: "new words"):
                        with mock.patch("archive_import.analyze_with_groq", fake_analysis):
                            with mock.patch("archive_import.time.sleep"):
                                code = run_import(clash, data, limit=1, dry_run=False)
            self.assertEqual(code, 1)
            self.assertEqual(json.loads(blocker.read_text())["transcript"], "original")
            self.assertNotIn("archive_url", json.loads(blocker.read_text()))

    def test_dry_run_and_missing_key_do_not_download(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            data.mkdir()
            manifest = {"items": [{
                "identifier": "pending",
                "decision": IMPORT,
                "parsed_date": "2009-04-05",
                "title": "A Sure Promise",
                "mp3_url": "https://archive.org/download/pending/a.mp3",
                "archive_url": "https://archive.org/details/pending",
            }]}
            with mock.patch("archive_import.download_audio", side_effect=AssertionError("downloaded")):
                code = run_import(manifest, data, limit=5, dry_run=True)
            self.assertEqual(code, 0)
            self.assertEqual(list(data.glob("*.json")), [])
            env = os.environ.copy()
            env.pop("GROQ_API_KEY", None)
            with mock.patch.dict(os.environ, env, clear=True):
                code = run_import(manifest, data, limit=5, dry_run=False)
            self.assertEqual(code, 1)

    def test_date_fill_run_stops_at_the_success_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            data.mkdir()
            for lesson_id, title in (
                ("undated-one", "One"),
                ("undated-two", "Two"),
                ("undated-three", "Three"),
            ):
                (data / f"{lesson_id}.json").write_text(json.dumps({
                    "id": lesson_id, "title": title, "date": None, "session": "AM", "transcript": title,
                }))
            manifest = {"items": [
                {"decision": DATE_FILL, "library_id": "undated-one", "parsed_date": "2009-01-01",
                 "identifier": "a", "session": None, "archive_url": "https://archive.org/details/a"},
                {"decision": DATE_FILL, "library_id": "missing", "parsed_date": "2009-01-02",
                 "identifier": "b", "session": None, "archive_url": "https://archive.org/details/b"},
                {"decision": DATE_FILL, "library_id": "undated-two", "parsed_date": "2009-01-03",
                 "identifier": "c", "session": None, "archive_url": "https://archive.org/details/c"},
                {"decision": DATE_FILL, "library_id": "undated-three", "parsed_date": "2009-01-04",
                 "identifier": "d", "session": None, "archive_url": "https://archive.org/details/d"},
            ]}
            summary = Path(tmp) / "summary.md"
            with mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(summary)}):
                code = run_date_fill(manifest, data, limit=2, dry_run=False)
            self.assertEqual(code, 0)
            self.assertEqual(json.loads((data / "undated-one.json").read_text())["date"], "2009-01-01")
            self.assertEqual(json.loads((data / "undated-two.json").read_text())["date"], "2009-01-03")
            self.assertIsNone(json.loads((data / "undated-three.json").read_text())["date"])
            text = summary.read_text()
            self.assertIn("- date-filled: 2", text)
            self.assertIn("- failed: 1", text)
            # The missing lesson failed and the third row was past the success limit.
            self.assertIn("- remaining: 2", text)

    def test_transcription_chunks_a_file_over_the_upload_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            audio = Path(tmp) / "sermon.mp3"
            audio.write_bytes(b"x" * 30)

            def fake_compress(source, dest):
                dest.write_bytes(b"y" * 20)

            chunks = []

            def fake_split(_source, dest_dir):
                first = dest_dir / "chunk-000.mp3"
                second = dest_dir / "chunk-001.mp3"
                first.write_bytes(b"a")
                second.write_bytes(b"b")
                return [first, second]

            with mock.patch.object(archive_import, "GROQ_UPLOAD_LIMIT_BYTES", 10):
                with mock.patch("archive_import._compress_audio", fake_compress):
                    with mock.patch("archive_import._split_audio", fake_split):
                        with mock.patch("archive_import.transcribe_groq", side_effect=lambda path: path.name):
                            with mock.patch("archive_import.time.sleep"):
                                text = archive_import.transcribe_archive_audio(audio)
            self.assertEqual(text, "chunk-000.mp3\nchunk-001.mp3")

    def test_groq_429_is_retried(self):
        calls = {"n": 0}

        def action():
            calls["n"] += 1
            if calls["n"] == 1:
                error = RuntimeError("Error code: 429")
                error.status_code = 429
                raise error
            return "ok"

        with mock.patch("archive_import.time.sleep") as slept:
            self.assertEqual(archive_import.call_with_groq_retry(action, "transcription"), "ok")
        self.assertEqual(calls["n"], 2)
        self.assertTrue(slept.called)

    def test_workflow_is_dispatch_only_and_weekly_job_is_unchanged(self):
        workflow = (ROOT / ".github/workflows/import-archive.yml").read_text()
        generate = (ROOT / ".github/workflows/generate.yml").read_text()
        self.assertNotIn("schedule:", workflow)
        self.assertIn("workflow_dispatch:", workflow)
        self.assertIn("group: sermon-library", workflow)
        self.assertIn("default: manifest", workflow)
        self.assertIn('default: "50"', workflow)
        self.assertIn("push_to_main:", workflow)
        self.assertIn("default: false", workflow)
        self.assertIn("github.event.inputs.push_to_main != 'true'", workflow)
        self.assertIn("github.event.inputs.push_to_main == 'true'", workflow)
        self.assertIn("git stash && git pull --rebase origin main && git stash pop", workflow)
        self.assertIn("secrets.SERMON_LIBRARY_TOKEN", workflow)
        self.assertIn("secrets.GROQ_API_KEY", workflow)
        self.assertIn("secrets.ANTHROPIC_API_KEY", workflow)
        self.assertIn('cron: "0 14 * * 1"', generate)
        self.assertIn('default: "4"', generate)
        self.assertIn("soundcloud:users:944857777", generate)
        self.assertIn("soundcloud:users:189943678", generate)


if __name__ == "__main__":
    unittest.main()
