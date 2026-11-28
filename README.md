# Frontier Lab Intelligence

Tracks what frontier labs, open-weight labs, key researchers, agent repos and AI podcasts publish. It pulls out the claims that matter, scores them for a reader (the **AI team**), and writes a daily briefing. Alerts go to Slack and email.

```
config/sources.yaml -> collect: ingest (feeds, sitemaps, Hugging Face, GitHub), summarize long documents,
                       extract insights (a bounded agent; quotes checked in code), score them (LLM judge + Jev)
                    -> digest: pick by relevance x freshness, write one note per reader, alert what's new
```

## 1. See it in two minutes (no API key needed)

You need [uv](https://docs.astral.sh/uv/). If you don't have it:

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

Then:

```bash
git clone https://github.com/trabelsiachraf01-lgtm/frontier-intl.git
cd frontier-intl
uv sync
mkdir -p data && cp seed/frontier.db data/
uv run frontier serve --no-schedule
```

Open **http://127.0.0.1:8000**. The seed holds real data: 723 documents from 33 sources, 1,495 checked insights, and a week of digests (Nov 3–10). Stop with `Ctrl+C`.

## 2. Run the pipeline yourself (needs an OpenRouter key)

```bash
cp .env.example .env
```

Open `.env` and set your key: `OPENROUTER_API_KEY=sk-or-...`. Then:

```bash
uv run frontier collect     # fetch what's new, extract and score it (safe to re-run: it only does what's missing)
uv run frontier report      # write today's digest for each reader, and send its alert
uv run frontier serve       # the board on http://127.0.0.1:8000, plus the daily schedule
```

The schedule (Europe/Berlin time): collect at 06:00 and 18:00, digest and alert at 09:00. One digest per reader per day; a missed run is made up when the app starts.

## 3. Watch the whole flow in five minutes

```bash
uv run frontier serve --demo 3
```

It collects right away, then three minutes later rewrites today's digest and sends its alert. Open http://127.0.0.1:8000 while it runs.

## 4. Or run it with Docker

```bash
cp .env.example .env        # then set OPENROUTER_API_KEY in .env
docker compose up --build
```

Board on http://127.0.0.1:8000, schedule running. The first start loads the seed data. The demo, in Docker:

```bash
docker compose run --rm --service-ports frontier frontier serve --host 0.0.0.0 --port 8000 --demo 3
```

The board has no login, so it only listens on your own machine.

## 5. Get alerts in Slack and email (optional)

Add to `.env` any of these (the full list with notes is in `.env.example`):

```bash
APP_URL=http://127.0.0.1:8000                       # so alerts link to the digest
ALERT_WEBHOOK_AI_TEAM=https://hooks.slack.com/...   # a Slack incoming webhook per reader
ALERT_EMAIL_AI_TEAM=engineer@example.com
SMTP_HOST=smtp.gmail.com                             # email needs an SMTP account
SMTP_USER=you@gmail.com
SMTP_PASSWORD=your-app-password
```

Check the settings with a test message to every channel:

```bash
uv run frontier test-alerts
```

If a scheduled job fails, every configured channel is told once (not on every retry).

## 6. Explore the data

```bash
uv run python -m tools.explore
```

Opens Datasette on http://127.0.0.1:8001. Start at `v_insights` and click a facet (`lab`, `kind`, `source`) to filter. The database is plain SQLite (`data/frontier.db`), so any SQLite app opens it too; `uv run python -m tools.explore --views-only` adds the views for it.

| View | What you see |
| --- | --- |
| `v_insights` | Every insight with its score, the judge's reasons, Jev's answers and the quote |
| `v_documents` | Every document: date, kind, title, length, summary, URL, insight count |
| `v_sources` | Each source: lab, document count, newest date, last error |
| `v_digests` | Each digest with its reader, source count, alert time and full text |
| `v_runs` | Each run: duration, LLM calls, cost, error |
| `v_costs` | Spend per day, prompt and model |
| `v_tool_calls` | What the extractor agent looked up |
| `v_labels` | Hand labels next to the judge's score and Jev's answer |

## 7. Check the quality

The digests:

```bash
uv run python -m tools.eval check     # free: every figure vs its cited source, link integrity, repetition
uv run python -m tools.eval grade     # grade digests yourself, blind, on http://127.0.0.1:8200
uv run python -m tools.eval judge     # Sonnet grades usefulness, factuality and engagement (~$0.50)
uv run python -m tools.eval report    # the checks, and how Sonnet's grades compare with yours
```

The insight scores:

```bash
uv run python -m tools.calibration            # label a sample yourself, blind, on http://127.0.0.1:8100
uv run python -m tools.calibration evaluate   # how the scores compare with your labels
```

The data lives in `eval/`: `labels.jsonl` (24 blind human labels of insights) and `digest_grades.jsonl` (human and Sonnet grades of those digests, with Sonnet's reasons).

## 8. Run the tests

```bash
uv run pytest                                      # no network: every API is faked
uv run ruff check . && uv run ruff format --check .
```

CI runs all three on every push.

## All commands

| Command | What it does |
| --- | --- |
| `frontier serve` | The board, plus the schedule. `--no-schedule` serves only; `--demo N` runs everything within N minutes |
| `frontier collect` | Ingest, summarize, extract and score what's missing. `--days 90` how far back; `--limit N` for a cheap trial |
| `frontier report` | Today's digest per reader, then its alert. `--force` replaces today's; `--date 2026-11-06` backfills a past day without an alert |
| `frontier test-alerts` | A test message to every configured channel |
| `frontier stats` | Source health, counts, cost per prompt |

## Where things are

| Path | What's in it |
| --- | --- |
| `config/sources.yaml` | The register: labs, people and podcasts, and how each source is read |
| `config/models.yaml` | Which model does which task (every call goes through OpenRouter) |
| `prompts/` | Every prompt; the audience files describe each reader |
| `src/frontier_intl/jobs.py` | The two jobs, `collect` and `digest`, and their schedule |
| `src/frontier_intl/pipeline/` | Ingest, summarize, extract, score, rank, report, alert |
| `src/frontier_intl/llm/` | The LLM client: retries, structured output, the agent loop, cost per call |
| `src/frontier_intl/notify/` | Slack and email |
| `src/frontier_intl/web/` | The board |
| `src/frontier_intl/models.py` | The database schema |
| `tools/` | Calibration, evaluation and exploration; not part of the product or the Docker image |
| `eval/` | The evaluation data |
| `seed/frontier.db` | The data a fresh clone starts with |
| `tests/` | Mirrors `src/` and `tools/` |
