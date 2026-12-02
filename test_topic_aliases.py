#!/usr/bin/env python3
"""Topic and Bible-book aliases: approved merges, citation prefixes, and a field-only rewrite."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from generate_sermons import (
    CANONICAL_BIBLE_BOOKS,
    apply_topic_and_book_aliases,
    build_lesson,
    canonical_book_name,
    canonical_reference,
    canonical_tags,
    canonical_topic,
    load_book_aliases,
    load_topic_aliases,
    write_lesson_page,
)
from normalize_topics import book_dropdown_values, run, topic_dropdown_labels


class TopicAliasTests(unittest.TestCase):
    def test_map_covers_the_approved_rows_and_leaves_uncertain_ones(self):
        aliases = load_topic_aliases()
        self.assertEqual(len(aliases.entries), 497)
        drops = [old for old, new in aliases.entries if new is None]
        self.assertEqual(len(drops), 52)
        self.assertIn("Philippians", drops)
        self.assertIn("Psalm 23", canonical_topic("Psalm 23") or "")
        self.assertIsNone(canonical_topic("Philippians"))
        self.assertIsNone(canonical_topic("Hebrews 11"))
        self.assertIsNone(canonical_topic("Titus 2"))
        self.assertEqual(canonical_topic("sanctification"), "Sanctification")
        self.assertEqual(canonical_topic("Sanctification"), "Sanctification")
        self.assertEqual(canonical_topic("Divine Sovereignty"), "Sovereignty of God")
        self.assertEqual(canonical_topic("Divine Grace"), "Grace")
        self.assertEqual(canonical_topic("Christian Identity"), "Identity in Christ")
        self.assertEqual(canonical_topic("Christian Fellowship"), "Fellowship")
        self.assertEqual(canonical_topic("Exodus Typology"), "Biblical Typology")
        self.assertEqual(canonical_topic("Substitutionary Atonement"), "Atonement")
        self.assertEqual(canonical_topic("God's Word"), "Word of God")
        self.assertEqual(canonical_topic("government"), "Government")
        self.assertEqual(canonical_topic("Church as Body"), "Church As Body")
        # Decisions that stay put, including ones that used to be open.
        self.assertEqual(canonical_topic("Government"), "Government")
        self.assertEqual(canonical_topic("Salvation"), "Salvation")
        self.assertEqual(canonical_topic("Love of God"), "Love of God")
        self.assertEqual(canonical_topic("Lord's Prayer"), "Lord's Prayer")
        self.assertEqual(canonical_topic("Psalmody"), "Psalmody")
        self.assertEqual(canonical_topic("John the Baptist"), "John the Baptist")
        self.assertEqual(canonical_topic("Westminster Standards"), "Westminster Standards")
        self.assertEqual(canonical_topic("Westminster Catechism"), "Westminster Catechism")
        self.assertEqual(canonical_topic("revelation"), "revelation")
        self.assertIsNone(canonical_topic(None))
        self.assertEqual(canonical_topic(""), "")

    def test_duplicate_tags_keep_one_and_the_stronger_source(self):
        tags = canonical_tags([
            {"tag": "grace", "source": "detected"},
            {"tag": "Divine Grace", "source": "index"},
            {"tag": "Grace", "source": "detected"},
            {"tag": "Philippians", "source": "detected"},
            {"tag": "sanctification", "source": "detected"},
            {"tag": "Sovereignty", "source": "detected"},
        ])
        self.assertEqual(tags, [
            {"tag": "Grace", "source": "index"},
            {"tag": "Sanctification", "source": "detected"},
            {"tag": "Sovereignty of God", "source": "detected"},
        ])
        both = canonical_tags([
            {"tag": "love", "source": "detected"},
            {"tag": "Love", "source": "both"},
        ])
        self.assertEqual(both, [{"tag": "Love", "source": "both"}])

    def test_punctuation_variants_match_the_listed_topic(self):
        curly = "God\u2019s Word"
        self.assertEqual(canonical_topic(curly), "Word of God")
        self.assertEqual(canonical_topic("Walking in God\u2019s Ways"), "Obedience")


class BookAliasTests(unittest.TestCase):
    def test_citations_expand_abbreviations_and_keep_psalm_numbering(self):
        aliases = load_book_aliases()
        self.assertEqual(len(aliases.entries), 36)
        self.assertEqual(canonical_book_name("Psalm"), "Psalms")
        self.assertEqual(canonical_book_name("Psalms"), "Psalms")
        self.assertEqual(canonical_book_name("Ps"), "Psalms")
        self.assertEqual(canonical_book_name("Song of Songs"), "Song of Solomon")
        self.assertEqual(canonical_book_name("Song of Solomon"), "Song of Solomon")
        self.assertEqual(canonical_reference("Psalm 23"), "Psalm 23")
        self.assertEqual(canonical_reference("Psalm 23:1-4"), "Psalm 23:1-4")
        self.assertEqual(canonical_reference("Psalms 78:1-7"), "Psalms 78:1-7")
        self.assertEqual(canonical_reference("Ps 84:5"), "Psalm 84:5")
        self.assertEqual(canonical_reference("1 Cor 15:12-28"), "1 Corinthians 15:12-28")
        self.assertEqual(canonical_reference("1 Cor 15"), "1 Corinthians 15")
        self.assertEqual(canonical_reference("2 Pet 1:5-7"), "2 Peter 1:5-7")
        self.assertEqual(canonical_reference("Matt 5:39"), "Matthew 5:39")
        self.assertEqual(canonical_reference("Rom 13:4"), "Romans 13:4")
        self.assertEqual(canonical_reference("Romans 8:28"), "Romans 8:28")
        self.assertEqual(canonical_reference("Is 49:14"), "Isaiah 49:14")
        self.assertEqual(canonical_reference("Is 53:7"), "Isaiah 53:7")
        self.assertEqual(canonical_reference("is 49:14"), "is 49:14")
        self.assertEqual(canonical_reference("IS 49:14"), "IS 49:14")
        self.assertEqual(canonical_reference("This is 49:14"), "This is 49:14")
        self.assertEqual(canonical_book_name("is"), "is")
        self.assertEqual(canonical_book_name("Is"), "Isaiah")
        self.assertEqual(
            canonical_reference("Westminster Confession 21"),
            "Westminster Confession of Faith 21",
        )
        self.assertEqual(
            canonical_reference("Westminster Confession 30.3"),
            "Westminster Confession of Faith 30.3",
        )
        self.assertEqual(
            canonical_reference("Westminster Confession of Faith 1:4-5"),
            "Westminster Confession of Faith 1:4-5",
        )
        self.assertEqual(canonical_reference("Heidelberg Catechism Q&A 1"), "Heidelberg Catechism 1")
        self.assertEqual(canonical_reference("WLC Q. 86"), "Westminster Larger Catechism 86")
        self.assertEqual(
            canonical_reference("Westminster Shorter Catechism Q. 127"),
            "Westminster Shorter Catechism 127",
        )
        self.assertEqual(
            canonical_reference("Westminster Larger Catechism Q154"),
            "Westminster Larger Catechism Q154",
        )
        self.assertEqual(
            canonical_reference("Westminster Shorter Catechism Q.86-87"),
            "Westminster Shorter Catechism Q.86-87",
        )
        self.assertEqual(
            canonical_reference("Institutes of the Christian Religion 3.20.42"),
            "Institutes of the Christian Religion 3.20.42",
        )
        self.assertEqual(canonical_reference("Song of Songs 2:10-13"), "Song of Solomon 2:10-13")
        self.assertNotIn("Psalm", CANONICAL_BIBLE_BOOKS)
        self.assertNotIn("Song of Songs", CANONICAL_BIBLE_BOOKS)
        self.assertIn("Psalms", CANONICAL_BIBLE_BOOKS)
        self.assertIn("Song of Solomon", CANONICAL_BIBLE_BOOKS)
        self.assertEqual(len(CANONICAL_BIBLE_BOOKS), 66)
        self.assertNotIn(canonical_book_name("Westminster Confession"), CANONICAL_BIBLE_BOOKS)
        self.assertNotIn(canonical_book_name("Heidelberg Catechism Q&A"), CANONICAL_BIBLE_BOOKS)

    def test_confessions_do_not_enter_the_book_dropdown(self):
        lessons = [{
            "tags": [{"tag": "grace", "source": "detected"}],
            "scripture_references": [
                {"reference": "Psalm 23", "type": "quoted", "source": "detected"},
                {"reference": "Psalms 78:1-7", "type": "referenced", "source": "detected"},
                {"reference": "1 Cor 15", "type": "referenced", "source": "detected"},
                {"reference": "1 Corinthians 13", "type": "referenced", "source": "detected"},
                {"reference": "Westminster Confession 21", "type": "referenced", "source": "detected"},
                {"reference": "Romans", "type": "referenced", "source": "detected"},
            ],
        }]
        self.assertEqual(
            set(book_dropdown_values(lessons, canonical=False)),
            {"1 Cor", "1 Corinthians", "Psalm", "Psalms", "Romans"},
        )
        self.assertEqual(
            book_dropdown_values(lessons, canonical=True),
            ["Psalms", "Romans", "1 Corinthians"],
        )


class BuildLessonTests(unittest.TestCase):
    def test_build_lesson_writes_canonical_topics_and_books(self):
        lesson = build_lesson(
            {"title": "Giving", "pubDate": "", "link": ""},
            {
                "title": "Giving",
                "date": "2026-10-18",
                "series": "Second Corinthians",
                "series_part": 3,
                "tags": [
                    {"tag": "grace", "source": "detected"},
                    {"tag": "Philippians", "source": "detected"},
                    {"tag": "Sovereignty", "source": "detected"},
                ],
                "scripture_references": [
                    {"reference": "1 Cor 15:12-28", "type": "quoted", "source": "detected"},
                    {"reference": "Psalm 23", "type": "referenced", "source": "detected"},
                    {"reference": "Is 53:7", "type": "referenced", "source": "detected"},
                ],
                "outline": [{
                    "title": "Is the gift enough?",
                    "subpoints": ["Love is the point."],
                    "scripture": ["Ps 84:5", "Matt 5:39"],
                }],
                "summary": "This is a summary that cites Psalm 23 and 1 Cor 15.",
            },
            "The transcript says is and Psalm 23 and Is 53:7 and must stay.",
        )
        self.assertEqual(lesson["series"], "2 Corinthians")
        self.assertEqual(lesson["tags"], [
            {"tag": "Grace", "source": "detected"},
            {"tag": "Sovereignty of God", "source": "detected"},
        ])
        self.assertEqual(lesson["scripture_references"][0]["reference"], "1 Corinthians 15:12-28")
        self.assertEqual(lesson["scripture_references"][1]["reference"], "Psalm 23")
        self.assertEqual(lesson["scripture_references"][2]["reference"], "Isaiah 53:7")
        self.assertEqual(lesson["outline"][0]["title"], "Is the gift enough?")
        self.assertEqual(lesson["outline"][0]["subpoints"], ["Love is the point."])
        self.assertEqual(lesson["outline"][0]["scripture"], ["Psalm 84:5", "Matthew 5:39"])
        self.assertEqual(lesson["summary"], "This is a summary that cites Psalm 23 and 1 Cor 15.")
        self.assertIn("is and Psalm 23", lesson["transcript"])


class NormalizeTopicTests(unittest.TestCase):
    def test_normalize_rewrites_topics_and_book_prefixes_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = root / "data"
            data.mkdir()
            changed = {
                "id": "2026-01-01-grace",
                "title": "Is Grace Enough?",
                "date": "2026-01-01",
                "series": "Psalm 119",
                "series_part": 2,
                "tags": [
                    {"tag": "grace", "source": "detected"},
                    {"tag": "Divine Grace", "source": "index"},
                    {"tag": "Philippians", "source": "detected"},
                    {"tag": "Gospel of John", "source": "detected"},
                ],
                "scripture_references": [
                    {"reference": "Psalm 23", "type": "quoted", "source": "detected"},
                    {"reference": "1 Cor 13:4", "type": "referenced", "source": "detected"},
                    {"reference": "Westminster Confession 21", "type": "referenced", "source": "detected"},
                ],
                "outline": [{
                    "title": "Is love patient?",
                    "subpoints": ["This is the subpoint. WLC Q. 86 is not a citation field."],
                    "scripture": ["Is 49:14", "Ps 84:5", "is not a book"],
                }],
                "summary": "This is the summary. Psalm 23 and 1 Cor 13 stay in this sentence.",
                "transcript": "The transcript says is, Psalm 23, Is 49:14, and 1 Cor 13, and must stay.",
            }
            untouched = {
                "id": "2026-02-02-kept",
                "title": "Already Canonical",
                "date": "2026-02-02",
                "series": "Romans",
                "tags": [{"tag": "Grace", "source": "detected"}],
                "scripture_references": [
                    {"reference": "Romans 8:28", "type": "quoted", "source": "detected"},
                ],
                "outline": [{"title": "One point", "subpoints": ["Stay."], "scripture": ["Romans 8:28"]}],
                "summary": "Leave this summary alone.",
                "transcript": "Untouched transcript must stay.",
            }
            for lesson in (changed, untouched):
                (data / f"{lesson['id']}.json").write_text(
                    json.dumps(lesson, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8",
                )
                write_lesson_page(lesson, data, overwrite=True, records=[changed, untouched])
            untouched_bytes = (data / "2026-02-02-kept.json").read_bytes()
            untouched_page = (root / "lesson" / "2026-02-02-kept.html").read_bytes()
            original_text = (data / "2026-01-01-grace.json").read_text(encoding="utf-8")

            self.assertEqual(run(data, dry_run=True), 0)
            self.assertEqual((data / "2026-02-02-kept.json").read_bytes(), untouched_bytes)
            self.assertEqual((root / "lesson" / "2026-02-02-kept.html").read_bytes(), untouched_page)
            self.assertEqual((data / "2026-01-01-grace.json").read_text(encoding="utf-8"), original_text)
            self.assertFalse((root / "js" / "data.js").exists())

            self.assertEqual(run(data, dry_run=False), 0)
            self.assertEqual((data / "2026-02-02-kept.json").read_bytes(), untouched_bytes)
            self.assertEqual((root / "lesson" / "2026-02-02-kept.html").read_bytes(), untouched_page)
            rewritten = json.loads((data / "2026-01-01-grace.json").read_text(encoding="utf-8"))
            self.assertEqual(rewritten["title"], changed["title"])
            self.assertEqual(rewritten["series"], "Psalm 119")
            self.assertEqual(rewritten["summary"], changed["summary"])
            self.assertEqual(rewritten["transcript"], changed["transcript"])
            self.assertEqual(rewritten["tags"], [
                {"tag": "Grace", "source": "index"},
            ])
            self.assertEqual(rewritten["scripture_references"][0]["reference"], "Psalm 23")
            self.assertEqual(rewritten["scripture_references"][1]["reference"], "1 Corinthians 13:4")
            self.assertEqual(
                rewritten["scripture_references"][2]["reference"],
                "Westminster Confession of Faith 21",
            )
            self.assertEqual(rewritten["outline"][0]["title"], "Is love patient?")
            self.assertEqual(
                rewritten["outline"][0]["subpoints"],
                ["This is the subpoint. WLC Q. 86 is not a citation field."],
            )
            self.assertEqual(
                rewritten["outline"][0]["scripture"],
                ["Isaiah 49:14", "Psalm 84:5", "is not a book"],
            )
            raw = (data / "2026-01-01-grace.json").read_text(encoding="utf-8")
            self.assertIn(changed["transcript"], raw)
            self.assertIn(changed["summary"], raw)
            self.assertIn(changed["title"], raw)

            page = (root / "lesson" / "2026-01-01-grace.html").read_text(encoding="utf-8")
            self.assertIn(">Grace</span>", page)
            self.assertNotIn(">Philippians</span>", page)
            self.assertNotIn(">Gospel of John</span>", page)
            self.assertIn("Is Grace Enough?", page)
            self.assertIn("Psalm 119", page)
            self.assertIn(changed["transcript"], page)
            self.assertIn(changed["summary"], page)
            self.assertIn("Isaiah 49:14", page)
            self.assertIn("Psalm 23", page)
            self.assertNotIn("1 Cor 13:4", page)
            catalog = (root / "js" / "data.js").read_text(encoding="utf-8")
            self.assertIn("Isaiah 49:14", catalog)
            self.assertNotIn(changed["transcript"], catalog)

            self.assertEqual(run(data, dry_run=True), 0)

    def test_dropdown_counts_fold_case_and_books(self):
        lessons = []
        for index in range(5):
            lessons.append({
                "tags": [{"tag": "grace", "source": "detected"}],
                "scripture_references": [{"reference": "Psalm 23"}],
            })
        lessons.append({
            "tags": [{"tag": "Grace", "source": "detected"}, {"tag": "Philippians", "source": "detected"}],
            "scripture_references": [{"reference": "1 Cor 15"}, {"reference": "Psalms 78"}],
        })
        exact = topic_dropdown_labels(lessons, casefold=False, legacy_books=True)
        folded = topic_dropdown_labels(lessons, casefold=True, legacy_books=False)
        self.assertEqual(exact, ["grace"])
        self.assertEqual(folded, ["Grace"])
        self.assertNotIn("Philippians", exact)
        normalized = [apply_topic_and_book_aliases(dict(lesson)) for lesson in lessons]
        self.assertEqual(topic_dropdown_labels(normalized, casefold=False, legacy_books=False), ["Grace"])
        kept = []
        for index in range(6):
            kept.append({"tags": [{"tag": "Lament", "source": "detected"}, {"tag": "Psalmody", "source": "detected"}]})
        kept.append({"tags": [{"tag": "Philippians", "source": "detected"}, {"tag": "Psalm 12", "source": "detected"}, {"tag": "John Calvin", "source": "detected"}]})
        labels = topic_dropdown_labels(kept, casefold=False, legacy_books=False)
        self.assertIn("Lament", labels)
        self.assertIn("Psalmody", labels)
        self.assertNotIn("Philippians", labels)
        self.assertNotIn("Psalm 12", labels)
        self.assertEqual(book_dropdown_values(lessons, canonical=False), ["Psalm", "Psalms", "1 Cor"])
        self.assertEqual(book_dropdown_values(normalized, canonical=True), ["Psalms", "1 Corinthians"])


class NormalizeWorkflowTests(unittest.TestCase):
    def test_workflow_is_dispatch_only_and_dry_run_by_default(self):
        workflow = (Path(__file__).resolve().parent / ".github/workflows/normalize-topics.yml").read_text()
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
        self.assertIn("normalize_topics.py", workflow)


class ArchiveTopicTests(unittest.TestCase):
    def test_archive_import_writes_canonical_topics_and_books(self):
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
                return "archive transcript says is and Psalm 23 and must stay"

            def fake_analysis(_transcript, _description, rss_date):
                return {
                    "title": "The Grace of Giving",
                    "speaker": "Rev. Tim Prussic",
                    "date": rss_date,
                    "session": "AM",
                    "series": "Psalm 119",
                    "series_part": 2,
                    "tags": [
                        {"tag": "sanctification", "source": "detected"},
                        {"tag": "Colossians", "source": "detected"},
                        {"tag": "Lord's Prayer", "source": "detected"},
                    ],
                    "scripture_references": [
                        {"reference": "1 Tim 2:1-2", "type": "quoted", "source": "detected"},
                        {"reference": "Psalm 23", "type": "referenced", "source": "detected"},
                    ],
                    "outline": [{
                        "title": "Is prayer the point?",
                        "subpoints": ["It is."],
                        "scripture": ["Eph 6:18"],
                    }],
                    "summary": "A summary that mentions is and 1 Tim 2.",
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
            self.assertEqual(written["series"], "Psalm 119")
            self.assertEqual(written["tags"], [
                {"tag": "Sanctification", "source": "detected"},
                {"tag": "Lord's Prayer", "source": "detected"},
            ])
            self.assertEqual(written["scripture_references"][0]["reference"], "1 Timothy 2:1-2")
            self.assertEqual(written["scripture_references"][1]["reference"], "Psalm 23")
            self.assertEqual(written["outline"][0]["scripture"], ["Ephesians 6:18"])
            self.assertEqual(written["outline"][0]["title"], "Is prayer the point?")
            self.assertEqual(written["transcript"], "archive transcript says is and Psalm 23 and must stay")
            self.assertEqual(written["summary"], "A summary that mentions is and 1 Tim 2.")
            self.assertEqual(written["archive_url"], row["archive_url"])


class OwnerTopicDecisionTests(unittest.TestCase):
    def test_owner_decisions_map_and_drop_without_touching_the_kept_tags(self):
        cases = {
            "Soteriology": "Salvation",
            "soteriology": "Salvation",
            "SOTERIOLOGY": "Salvation",
            "Sovereignty": "Sovereignty of God",
            "sovereignty": "Sovereignty of God",
            "Sovereignty of God": "Sovereignty of God",
            "Sovereignty of Christ": "Lordship of Christ",
            "Perseverance of the Saints": "Perseverance",
            "Perseverance of Saints": "Perseverance",
            "Eternal Security": "Perseverance",
            "eternal security": "Perseverance",
            "Perseverance": "Perseverance",
            "Blessed Hope": "Second Coming",
            "Divine Faithfulness": "Faithfulness of God",
            "God's Faithfulness": "Faithfulness of God",
            "God\u2019s Faithfulness": "Faithfulness of God",
            "Covenant Faithfulness": "Faithfulness of God",
            "Faithfulness": "Faithfulness",
            "faithfulness": "Faithfulness",
            "Divine Love": "Love of God",
            "Love of Christ": "Love of God",
            "love of Christ": "Love of God",
            "Love": "Love",
            "Love of Neighbor": "Love of Neighbor",
            "Love of Money": "Love of Money",
            "Love of God and Neighbor": "Love of God and Neighbor",
            "Predestination": "Election",
            "Sovereign Grace": "Grace",
            "Propitiation": "Atonement",
            "propitiation": "Atonement",
            "Substitution": "Atonement",
            "Cross of Christ": "Cross of Christ",
            "government": "Government",
            "Government": "Government",
            "Confession": "Confession",
            "confession": "Confession",
            "Intercession": "Prayer",
            "INTERCESSION": "Prayer",
            "Church Community": "Fellowship",
            "Community": "Fellowship",
            "community": "Fellowship",
            "Covenant Community": "Covenant Community",
            "Christian Community": "Christian Community",
            "Body of Christ": "Body of Christ",
            "Apostolic Authority": "Apostolic Authority",
            "apostolic authority": "apostolic authority",
            "Apostolic Ministry": "Apostles",
            "APOSTOLIC TRADITION": "Apostles",
            "Apostolic Joy": "Apostles",
            "False Apostles": "False Teaching",
            "Paul": "Apostle Paul",
            "paul": "Apostle Paul",
            "Pauline Theology": "Apostle Paul",
            "pauline epistles": "Apostle Paul",
            "Pauline Ministry": "Apostle Paul",
            "Pauline Exhortation": "Apostle Paul",
            "Pauline Christology": "Pauline Christology",
            "Paul's Ministry": "Apostle Paul",
            "Paul\u2019s Imprisonment": "Apostle Paul",
            "Paul the Apostle": "Paul the Apostle",
            "Church Offices": "Church Leadership",
            "Leadership": "Church Leadership",
            "leadership": "Church Leadership",
            "Church Leadership": "Church Leadership",
            "Leadership Diversity": "Leadership Diversity",
            "Servant Leadership": "Servant Leadership",
            "Offices of Christ": "Offices of Christ",
            "Elders": "Elders",
            "Wisdom": "Wisdom",
            "Wisdom Literature": "Wisdom Literature",
            "Divine Wisdom": "Wisdom",
            "Manhood": "Gender Roles",
            "Biblical Manhood": "Gender Roles",
            "Womanhood": "Gender Roles",
            "Biblical Womanhood": "Gender Roles",
            "Masculinity": "Gender Roles",
            "Biblical Masculinity": "Gender Roles",
            "Christian Masculinity": "Gender Roles",
            "Femininity": "Gender Roles",
            "Biblical Femininity": "Gender Roles",
            "Christian Femininity": "Gender Roles",
            "Family Roles": "Gender Roles",
            "Motherhood": "Motherhood",
            "Fatherhood": "Fatherhood",
            "Great Commission": "Great Commission",
            "Church Planting": "Church Planting",
            "New Year Resolution": "New Year Resolution",
            "Christian Nationalism": "Christian Nationalism",
            "Theonomy": "Theonomy",
            "Psychological Diagnosis": "Biblical Counseling",
            "ADHD": "Biblical Counseling",
            "adhd": "Biblical Counseling",
            "Westminster Standards": "Westminster Standards",
            "Westminster Catechism": "Westminster Catechism",
            "Synod of Dort": "Canons of Dort",
            "synod of dort": "Canons of Dort",
            "Salvation": "Salvation",
            "Redemption": "Redemption",
            "revelation": "revelation",
            "Old Testament History": "Old Testament History",
            "Old Testament Prophecy": "Prophecy",
            "Biblical Theology": "Biblical Theology",
            "Theology of God": "Attributes of God",
            "Medieval Theology": "Medieval Theology",
        }
        for old, new in cases.items():
            self.assertEqual(canonical_topic(old), new, old)
        for dropped in (
            "Gospel of John",
            "gospel of john",
            "Gospel of Matthew",
            "Hebrews Exegesis",
            "Hebrews Commentary",
            "Philippians Exegesis",
            "Authorship of Hebrews",
            "Davidic Psalms",
            "Penitential Psalm",
            "Theology",
            "theology",
            "THEOLOGY",
            "Historical Context",
            "Old Testament",
            "old testament",
        ):
            self.assertIsNone(canonical_topic(dropped), dropped)

    def test_mapping_drops_a_tag_and_keeps_one_canonical_name(self):
        tags = canonical_tags([
            {"tag": "Soteriology", "source": "detected"},
            {"tag": "Salvation", "source": "index"},
            {"tag": "Gospel of John", "source": "detected"},
            {"tag": "Propitiation", "source": "detected"},
            {"tag": "Atonement", "source": "index"},
            {"tag": "Apostolic Ministry", "source": "detected"},
            {"tag": "Apostles", "source": "detected"},
            {"tag": "Love of Neighbor", "source": "detected"},
        ])
        self.assertEqual(tags, [
            {"tag": "Salvation", "source": "index"},
            {"tag": "Atonement", "source": "index"},
            {"tag": "Apostles", "source": "detected"},
            {"tag": "Love of Neighbor", "source": "detected"},
        ])


if __name__ == "__main__":
    unittest.main()
