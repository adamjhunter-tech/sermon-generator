# Sermon Library Generator

Generates JSON files for the [sermon-library](https://github.com/adamjhunter-tech/sermon-library) site from the OBPC Lessons RSS feed.

## What it does

1. Fetches the public SoundCloud RSS feed.
2. Skips episodes that already have a matching JSON file in `data/`.
3. Downloads the MP3 and transcribes it with Groq Whisper.
4. Calls a Groq LLM to extract title, speaker, series, tags, scripture references, outline, and summary.
5. Formats the transcript with Claude Haiku. The model returns edit positions only, and Python applies them to the original words.
6. Writes a JSON file and a `lesson/<id>.html` page that match the existing site schema.

## Requirements

- Python 3.9+
- `GROQ_API_KEY` environment variable (free tier at https://console.groq.com)
- `ANTHROPIC_API_KEY` for transcript formatting (https://console.anthropic.com). Optional for the weekly run: if it is missing, that job logs a warning and still saves the sermon with the raw transcript.

## Rate limits

The free-tier Groq analysis model (`qwen/qwen3.8-27b`) has a low output-token limit.  
**Keep manual runs at 9 episodes or fewer** to avoid 429 rate-limit errors.  
The Monday scheduled run uses `--limit 4` and stays well under the limit.

The analysis call sets `max_tokens` under the on-demand output-token limit and retries HTTP 429s with backoff. If an episode still fails, it is skipped so later episodes can finish. The script then prints an error summary and exits non-zero. The workflow still commits episodes that succeeded, and the job fails afterward so the skipped episode is visible and picked up on the next run.

## Usage

```bash
# Process up to 5 new episodes
GROQ_API_KEY=gsk_... python generate_sermons.py

# See what would be created
python generate_sermons.py --dry-run

# Re-process a specific episode
python generate_sermons.py --force "Thomas Aquinas"

# Point at the real data directory
DATA_DIR=/path/to/sermon-library/data python generate_sermons.py
```

## Transcript formatting

Formatting runs after the Groq outline exists and before the JSON file and lesson page are written.

The model is Claude Haiku (`claude-haiku-5-5` unless `ANTHROPIC_MODEL` is set). It does not rewrite the sermon. It returns the verbatim words where the sermon proper begins, where paragraphs break, and which existing outline item starts where. Python inserts blank lines and `##` headers (the header text is the outline title, unchanged) and checks that the retained words still match the original from the cut point. A failed check leaves that record unchanged.

The opening liturgy, the oral scripture reading, and the short opening prayer are the only text that can be removed, and only from the start. If that opening is not clear, nothing is cut. Records that already have `##` headers keep those headers and paragraphs; only a leading reading or prayer section can be removed.

`transcript_raw` keeps the untouched original. `transcript` becomes the markdown. `formatted` is set to `<model>/1` so a later run skips the record. Clearing `formatted` queues it again, and the formatter starts from `transcript_raw` when that field is present.

Formatting the whole library is about 3 million Haiku tokens. The backfill default of 10 records spreads that out. Haiku 5.5's short-prompt rates are $0.10 per million input tokens and $0.50 per million output tokens.

The call is plain HTTPS to the Anthropic Messages API, with retries and backoff on HTTP 429 and overload (529). No extra Python package is required. `ANTHROPIC_EFFORT` defaults to `low`.

## Backfill

The weekly workflow only formats sermons it creates. Existing lessons are formatted by **Backfill transcript formatting** (`.github/workflows/backfill-transcripts.yml`).

It has no schedule. In GitHub: Actions → Backfill transcript formatting → Run workflow. The `limit` input defaults to 10 and is how many records to format successfully, newest `date` first. A missing date, a blank date, and `Unknown` go last. A record that fails validation or errors is logged and not tried again in that run, and the walk continues until `limit` successes or the queue is exhausted. The job summary prints formatted, skipped, failed, and remaining unformatted.

The workflow checks out `adamjhunter-tech/sermon-library` with `SERMON_LIBRARY_TOKEN`, the same way the weekly job does. It rewrites `data/<id>.json` for that batch, regenerates those `lesson/<id>.html` pages, and rebuilds `js/data.js` (transcripts stay out of the catalog).

By default it pushes a `format-transcripts-<run id>` branch and opens a pull request against `main` on sermon-library. Set `push_to_main` to commit directly to sermon-library `main` instead. That path uses the weekly job's sequence: stash, `git pull --rebase origin main`, stash pop, then commit and push, so a commit that landed during the run is not overwritten. The commit message is `Format sermon transcripts [skip ci]`. `push_to_main` defaults to false.

It uses the concurrency group `sermon-library`, shared with the weekly generator, so the two jobs cannot run at the same time.

`SERMON_LIBRARY_TOKEN` needs contents write on sermon-library, because both the weekly job and `push_to_main` push with it. Opening the review pull request also needs pull-request write on that repository. If the token cannot open a pull request, the branch is still pushed and the log prints the compare URL. `push_to_main` does not open a pull request.

Local dry run, with no API calls:

```bash
DATA_DIR=/path/to/sermon-library/data python backfill_transcripts.py --dry-run --limit 10
```

## GitHub Actions

The weekly job is `.github/workflows/generate.yml` in this repository. It checks out sermon-library, runs `generate_sermons.py`, and pushes new lessons to sermon-library `main`. Store `GROQ_API_KEY` and `ANTHROPIC_API_KEY` as secrets on this repository. The Monday schedule and the workflow's default limit of 4 are unchanged.

## Notes

- Audio is downloaded only temporarily and is not stored.
- Transcription and metadata use the `groq` package. Transcript formatting uses the standard-library HTTP client.
- If the Groq metadata call fails, a minimal stub is still written so the episode is not lost.
- If transcript formatting fails, the episode is still written and the raw transcript is left in `transcript`.
- Topic lists should be reviewed occasionally; the prompt asks for concise tags, but periodic cleanup may still be useful.
