#!/usr/bin/env python3
"""Speaker aliases: exact names, the generator write path, and the library normalizer."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from generate_sermons import (
    ANALYSIS_PROMPT,
    build_lesson,
    canonical_speaker,
    load_speaker_aliases,
    metadata_prompt,
    speaker_prompt_clause,
    write_lesson_page,
)
from normalize_speakers import patch_speaker_html, replace_speaker_value, run


EXPECTED = {
    "Rev. Tito Lyro": "Pastor Tito Lyro",
    "Rev. Tito": "Pastor Tito Lyro",
    "Andrew Hoy": "Elder Andrew Hoy",
    "Pastor Brett McNeil": "Pastor Brett McNeill",
    "Rev. Chris Lensch": "Rev. Christopher Lensch",
    "Pastor Chris Lensch": "Rev. Christopher Lensch",
    "Pastor Dennis Leaman": "Rev. Dennis Leaman",
    "Pastor Doug Leaman": "Elder Doug Leaman",
    "Rev. Doug Leaman": "Elder Doug Leaman",
    "Pastor": "Elder Doug Leaman",
    "Jason Anspach": "Elder Jason Anspach",
    "Mr. Jason Anspach": "Elder Jason Anspach",
    "Elder Jim Blizzard": "Pastor Jim Blizzard",
    "Rev. James S. Blizzard": "Pastor Jim Blizzard",
    "Rev. John Battle": "Dr. John Battle",
    "Rev. John Dyck": "Pastor John Dyck",
    "Pastor Kevin Backus": "Dr. Kevin Backus",
    "Rev. Kevin Backus": "Dr. Kevin Backus",
    "Dr. Len Pine": "Pastor Len Pine",
    "Rev. Mark Baldwin": "Pastor Mark Baldwin",
    "Pastor Nick Wilborn": "Dr. Nick Wilborn",
    "Ray Nearhood": "Deacon Ray Nearhood",
    "Pastor Renan de Olivera": "Pastor Renan de Oliveira",
    "Pastor Renan Pereira": "Pastor Renan de Oliveira",
    "Mr. Estêvão Battistin": "Mr. Steve Battistin",
    "Rev. Steve Brinegar": "Pastor Steve Brinegar",
    "Rev. Thomas MacGregor": "Pastor Thomas MacGregor",
    "Tim Prussic": "Pastor Tim Prussic",
    "Mr. Tim Prussic": "Pastor Tim Prussic",
    "Rev. Tim Prussic": "Pastor Tim Prussic",
    "Carol": "Carol Hughey",
}


class SpeakerAliasTests(unittest.TestCase):
    def test_map_is_exact_and_tim_prussic_is_pastor(self):
        aliases = load_speaker_aliases()
        self.assertEqual(dict(aliases.entries), EXPECTED)
        self.assertNotIn("Pastor Tim Prussic", aliases.by_exact)
        self.assertEqual(canonical_speaker("Mr. Tim Prussic"), "Pastor Tim Prussic")
        self.assertEqual(canonical_speaker("Tim Prussic"), "Pastor Tim Prussic")
        self.assertEqual(canonical_speaker("Rev. Tim Prussic"), "Pastor Tim Prussic")
        self.assertEqual(canonical_speaker("Pastor Tim Prussic"), "Pastor Tim Prussic")
        self.assertEqual(canonical_speaker("Rev. Tito Lyro"), "Pastor Tito Lyro")
        self.assertEqual(canonical_speaker("Pastor Tito Lyro"), "Pastor Tito Lyro")
        self.assertEqual(canonical_speaker("Pastor"), "Elder Doug Leaman")
        self.assertEqual(canonical_speaker("pastor"), "pastor")
        self.assertEqual(canonical_speaker("Carol"), "Carol Hughey")
        self.assertEqual(canonical_speaker("Unknown"), "Unknown")
        self.assertEqual(canonical_speaker("Unknown Speaker"), "Unknown Speaker")
        self.assertEqual(canonical_speaker("Rev. Morris McDonald, D.D."), "Rev. Morris McDonald, D.D.")
        self.assertIsNone(canonical_speaker(None))
        self.assertEqual(canonical_speaker(""), "")

    def test_prompt_names_the_canonical_form_and_keeps_unknown(self):
        clause = speaker_prompt_clause()
        self.assertIn("Pastor Tim Prussic", clause)
        self.assertNotIn("Mr. Tim Prussic", clause)
        self.assertIn('"Unknown"', clause)
        self.assertIn("Unknown", ANALYSIS_PROMPT)
        prompt = metadata_prompt("A guest", "Rev. Tim Prussic preached.")
        self.assertIn("Pastor Tim Prussic", prompt)
        self.assertIn("Pastor Tito Lyro", prompt)
        self.assertIn("Elder Doug Leaman", prompt)
        self.assertIn("Rev. Tim Prussic preached.", prompt)

    def test_build_lesson_writes_the_canonical_speaker(self):
        lesson = build_lesson(
            {"title": "Grace", "pubDate": "", "link": ""},
            {"title": "Grace", "date": "2026-10-18", "speaker": "Mr. Tim Prussic"},
            "transcript",
        )
        self.assertEqual(lesson["speaker"], "Pastor Tim Prussic")
        missing = build_lesson(
            {"title": "Grace", "pubDate": "", "link": ""},
            {"title": "Grace", "date": "2026-10-18"},
            "transcript",
        )
        self.assertEqual(missing["speaker"], "Unknown")
        kept = build_lesson(
            {"title": "Grace", "pubDate": "", "link": ""},
            {"title": "Grace", "date": "2026-10-18", "speaker": "Carol"},
            "transcript",
        )
        self.assertEqual(kept["speaker"], "Carol Hughey")
        bare = build_lesson(
            {"title": "Grace", "pubDate": "", "link": ""},
            {"title": "Grace", "date": "2026-10-18", "speaker": "Pastor"},
            "transcript",
        )
        self.assertEqual(bare["speaker"], "Elder Doug Leaman")


class NormalizeSpeakerTests(unittest.TestCase):
    def test_replace_speaker_leaves_every_other_byte(self):
        body = {
            "id": "example",
            "title": "Rev. Tim Prussic on Grace",
            "speaker": "Rev. Tim Prussic",
            "summary": "The name Rev. Tim Prussic stays in the summary.",
            "transcript": "Rev. Tim Prussic stays in the transcript. Pastor stays too.",
        }
        text = json.dumps(body, indent=2, ensure_ascii=False) + "\n"
        updated = replace_speaker_value(text, "Rev. Tim Prussic", "Pastor Tim Prussic")
        parsed = json.loads(updated)
        self.assertEqual(parsed["speaker"], "Pastor Tim Prussic")
        self.assertEqual(parsed["title"], body["title"])
        self.assertEqual(parsed["summary"], body["summary"])
        self.assertEqual(parsed["transcript"], body["transcript"])
        self.assertIn("Rev. Tim Prussic stays in the transcript.", updated)
        self.assertIn("Rev. Tim Prussic on Grace", updated)

    def test_html_header_and_lesson_data_change_together(self):
        lesson = {
            "id": "2026-03-03-grace",
            "title": "Rev. Tim Prussic on Grace",
            "speaker": "Rev. Tim Prussic",
            "date": "2026-03-03",
            "tags": [{"tag": "Grace", "source": "detected"}],
            "summary": "Rev. Tim Prussic preached on grace.",
            "transcript": 'class="transcript" is not a speaker field. Rev. Tim Prussic stays.',
        }
        page = (
            '<span>&#128100; Rev. Tim Prussic</span>\n'
            '<div class="transcript" id="transcript-body"></div>\n'
            "<script>\n"
            "window.LESSON_DATA = "
            + json.dumps(lesson, ensure_ascii=False)
            + ";\n</script>\n"
        )
        patched = patch_speaker_html(page, "Rev. Tim Prussic", "Pastor Tim Prussic")
        self.assertIn("<span>&#128100; Pastor Tim Prussic</span>", patched)
        self.assertNotIn("<span>&#128100; Rev. Tim Prussic</span>", patched)
        self.assertIn('"speaker": "Pastor Tim Prussic"', patched)
        self.assertIn("Rev. Tim Prussic on Grace", patched)
        self.assertIn("Rev. Tim Prussic preached on grace.", patched)
        self.assertIn("Rev. Tim Prussic stays.", patched)
        self.assertIn('class="transcript"', patched)

    def test_normalize_rewrites_speaker_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = root / "data"
            data.mkdir()
            changed = {
                "id": "2026-04-04-tim",
                "title": "Mr. Tim Prussic on Prayer",
                "speaker": "Mr. Tim Prussic",
                "date": "2026-04-04",
                "tags": [{"tag": "Prayer", "source": "detected"}],
                "summary": "Mr. Tim Prussic stays in the summary.",
                "transcript": "Mr. Tim Prussic stays in the transcript. Pastor stays too.",
            }
            kept = {
                "id": "2026-05-05-carol",
                "title": "Carol on Hope",
                "speaker": "Unknown Speaker",
                "date": "2026-05-05",
                "tags": [{"tag": "Hope", "source": "detected"}],
                "summary": "Leave Carol's summary alone.",
                "transcript": "Carol's transcript must stay.",
            }
            already = {
                "id": "2026-06-06-tim",
                "title": "Already canonical",
                "speaker": "Pastor Tim Prussic",
                "date": "2026-06-06",
                "tags": [{"tag": "Grace", "source": "detected"}],
                "summary": "Pastor Tim Prussic is already the canonical name.",
                "transcript": "No rewrite.",
            }
            for lesson in (changed, kept, already):
                (data / f"{lesson['id']}.json").write_text(
                    json.dumps(lesson, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8",
                )
                write_lesson_page(lesson, data, overwrite=True, records=[changed, kept, already])
            kept_bytes = (data / "2026-05-05-carol.json").read_bytes()
            kept_page = (root / "lesson" / "2026-05-05-carol.html").read_bytes()
            already_bytes = (data / "2026-06-06-tim.json").read_bytes()
            original = (data / "2026-04-04-tim.json").read_text(encoding="utf-8")

            self.assertEqual(run(data, dry_run=True), 0)
            self.assertEqual((data / "2026-04-04-tim.json").read_text(encoding="utf-8"), original)
            self.assertEqual((data / "2026-05-05-carol.json").read_bytes(), kept_bytes)
            self.assertEqual((root / "lesson" / "2026-05-05-carol.html").read_bytes(), kept_page)
            self.assertFalse((root / "js" / "data.js").exists())

            self.assertEqual(run(data, dry_run=False), 0)
            rewritten = json.loads((data / "2026-04-04-tim.json").read_text(encoding="utf-8"))
            self.assertEqual(rewritten["speaker"], "Pastor Tim Prussic")
            self.assertEqual(rewritten["title"], changed["title"])
            self.assertEqual(rewritten["summary"], changed["summary"])
            self.assertEqual(rewritten["transcript"], changed["transcript"])
            self.assertEqual((data / "2026-05-05-carol.json").read_bytes(), kept_bytes)
            self.assertEqual((root / "lesson" / "2026-05-05-carol.html").read_bytes(), kept_page)
            self.assertEqual((data / "2026-06-06-tim.json").read_bytes(), already_bytes)
            page = (root / "lesson" / "2026-04-04-tim.html").read_text(encoding="utf-8")
            self.assertIn("<span>&#128100; Pastor Tim Prussic</span>", page)
            self.assertNotIn("<span>&#128100; Mr. Tim Prussic</span>", page)
            self.assertIn('"speaker": "Pastor Tim Prussic"', page)
            self.assertIn("Mr. Tim Prussic on Prayer", page)
            self.assertIn("Mr. Tim Prussic stays in the transcript.", page)
            catalog = (root / "js" / "data.js").read_text(encoding="utf-8")
            self.assertIn("Pastor Tim Prussic", catalog)
            self.assertIn("Carol", catalog)
            self.assertNotIn(changed["transcript"], catalog)

            self.assertEqual(run(data, dry_run=True), 0)


class SpeakerWorkflowTests(unittest.TestCase):
    def test_workflow_is_dispatch_only_and_dry_run_by_default(self):
        workflow = (Path(__file__).resolve().parent / ".github/workflows/normalize-speakers.yml").read_text()
        self.assertNotIn("schedule:", workflow)
        self.assertIn("workflow_dispatch:", workflow)
        self.assertIn("dry_run:", workflow)
        self.assertIn("default: true", workflow)
        self.assertIn("push_to_main:", workflow)
        self.assertIn("default: false", workflow)
        self.assertIn("group: sermon-library", workflow)
        self.assertIn("cancel-in-progress: false", workflow)
        self.assertIn("secrets.SERMON_LIBRARY_TOKEN", workflow)
        self.assertIn("github.event.inputs.dry_run", workflow)
        self.assertIn("--dry-run", workflow)
        self.assertIn("github.event.inputs.push_to_main != 'true'", workflow)
        self.assertIn("github.event.inputs.push_to_main == 'true'", workflow)
        self.assertIn("git stash && git pull --rebase origin main && git stash pop", workflow)
        self.assertIn("git add data lesson js/data.js", workflow)
        self.assertIn("git add data/ js/data.js lesson/", workflow)
        self.assertIn("normalize_speakers.py", workflow)
        topics = (Path(__file__).resolve().parent / ".github/workflows/normalize-topics.yml").read_text()
        self.assertIn("dry_run:", topics)
        self.assertIn("default: true", topics)
        self.assertIn("push_to_main:", topics)
        self.assertIn("default: false", topics)
        self.assertIn("normalize_topics.py", topics)


class ArchiveSpeakerTests(unittest.TestCase):
    def test_archive_import_writes_the_canonical_speaker(self):
        from archive_import import import_one

        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            data.mkdir()
            row = {
                "identifier": "tim-sermon",
                "parsed_date": "2026-10-18",
                "session": "AM",
                "title": "Prayer",
                "mp3_url": "https://archive.org/download/tim-sermon/a.mp3",
                "archive_url": "https://archive.org/details/tim-sermon",
                "original_filename": "10-18-26.mp3",
            }

            def fake_download(_url, dest):
                dest.write_bytes(b"mp3")

            def fake_transcribe(_path):
                return "archive transcript"

            def fake_analysis(_transcript, _description, rss_date):
                return {
                    "title": "Prayer",
                    "speaker": "Tim Prussic",
                    "date": rss_date,
                    "session": "AM",
                    "series": None,
                    "tags": [{"tag": "Prayer", "source": "detected"}],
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
            self.assertEqual(written["speaker"], "Pastor Tim Prussic")


if __name__ == "__main__":
    unittest.main()
