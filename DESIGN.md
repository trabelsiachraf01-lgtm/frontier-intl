# Frontier Lab Intelligence: system design

Achref Trabelsi · 2026-11-10

## 1. Architecture and data flow

**What it has to do.** Follow 25 entities (labs, people, podcasts) through 33 channels. Turn what they publish into insights that cite their source. Score each insight for a reader (the AI team; more readers are configuration, not new code). Send each reader a daily note, plus an alert when something can't wait.

### High-level design

The pipeline is deterministic code with an LLM at five points: summarize, extract, score, write the digest, and the talent wire. Everything else is plain code: fetching, deduplication, the quote check, ranking, citation mapping, scheduling and the alert thresholds.

```mermaid
flowchart LR
  REG[("Register<br/>config/sources.yaml")] --> ING["Ingest<br/>feeds, sitemaps, Hugging Face,<br/>GitHub, OpenAlex, podcasts"]
  TW["Talent wire<br/>search agent"] --> DOC
  ING --> DOC[("Documents")]
  DOC --> SUM["Summarize<br/>long documents only"] --> EXT["Extract<br/>bounded agent"]
  EXT --> INS[("Insights<br/>quote checked in code")]
  INS --> SCO["Score per reader<br/>LLM judge + Jev"]
  SCO --> MAT["Material alert<br/>relevance 0.90 or more"]
  SCO --> RANK["Rank<br/>relevance x freshness"] --> DIG["Digest writer<br/>one note per reader"]
  MAT --> OUT["Board, Slack, email"]
  DIG --> OUT
```

Two jobs run on a schedule (Europe/Berlin). `collect` at 06:00 and 18:00 runs ingest, summarize, extract and score, then sends material alerts. It only adds data. `digest` at 09:00 writes the day's note for each reader and sends its alert. Every step does only the work that isn't done yet, so repeating a run is safe.

### Deep dive

Three blocks carry most of the complexity: the ingestor, because every source is shaped differently, and the two agents, the talent wire and the extractor. Both agents use the same loop. The model gets a goal and a few tools. Each round it either calls a tool or gives its final answer. A tool's result is added to the conversation and the model goes again. The number of rounds is capped, and in the last round tools are switched off, so the model has to answer with what it has. The answer must match a JSON schema, so code can check it before anything is stored.

#### Ingestor

The ingestor has no LLM in it. It reads `config/sources.yaml` and polls each source with an adapter that matches how that source publishes:

| Adapter | Used for | What becomes a document |
| --- | --- | --- |
| RSS / Atom | Lab blogs, newsletters, podcasts, arXiv team feeds | One post or episode. When a feed only carries a teaser, the article page is fetched. |
| Sitemap | Sites with no feed (Anthropic) | Each new page listed in the sitemap |
| Hugging Face | Open-weight labs' model releases | One model card |
| GitHub | Agent repos (Codex, opencode, Hermes) | One document per repo per day: that day's merged pull requests and releases |
| OpenAlex | Each lab's papers, found by institution | One paper with its abstract, computer science only |

Every fetch goes through one fetcher. It honours `robots.txt` for web pages, waits between requests to the same host, and retries on rate limits and server errors. Some sites allow us in `robots.txt` but block bots anyway (OpenAI's blog only returned teasers), so those pages are read through Jina Reader.

A page becomes a document only if it is inside the 90-day window, its URL is new (with tracking parameters stripped), its text isn't a copy of a stored one (content hash), and it has at least 200 characters of real text. Every fetched page is kept as a raw page, including the rejected ones. That is the crawler's memory: a URL already turned down isn't fetched again, and cleaning can be redone without crawling again.

#### Talent wire

A researcher leaving a lab to found a startup is a signal worth catching, but moves mostly surface on X and LinkedIn, which we can't use. So the talent wire is an agent that searches the open web for them on every `collect`.

```mermaid
flowchart LR
  IN["Since the last sweep<br/>+ tracked companies and people"] --> M["Model"]
  M -- "search query" --> WS["web_search<br/>10 results per query"]
  WS -- "results with URLs" --> M
  M -- "final answer, at most 8 searches" --> MV["Moves (JSON)<br/>person, from, to, role, URL"]
  MV --> C{"URL in this run's<br/>search results?"}
  C -- yes --> DOC[("Document<br/>kind: talent_move")]
  C -- no --> X["Dropped"]
```

The model gets the date of the last sweep and the list of tracked companies and people. It decides what to search for, reads the results and searches again until it has covered them, up to 8 searches. It returns a list of moves, each with the URL that reported it. Code then keeps a move only if that URL really came back from one of this run's searches, so the model can't invent a source. Each kept move becomes a normal document, and from there it is extracted, scored and cited like any blog post.

#### Extractor

Every document goes through the same agent loop. What changes is the set of tools it gets, and that depends on the document:

- **A normal document** (under 24,000 characters) goes into the prompt whole. Its only tool is `web_search`, for context. In practice the model reads it and answers in one round.
- **A long document** (a podcast transcript, a big release post) is replaced by its summary, and the model gets two tools over the full text. `search_document` takes a few words and returns the four best-matching passages. `read_passages` returns passages by number, to read around a hit.
- **A day of repo activity** also gets `github_pull_request`, which returns a PR's description, changed files and diff, and `read_file`, which reads one file of that repo.

`search_document` uses BM25, a classic keyword ranking with no embeddings and no index on disk. The text is cut into passages of about 1,200 characters. A passage scores high when it contains the query's words, especially words that are rare in the document. A real example: a 43,000-character safety report reached the model as a summary that said a model solved 93% of 198 ExploitGym tasks. To quote that, the model searched for `93% 198 ExploitGym tasks`. BM25 rewards terms that are rare in the document, so a passage holding all four ranks above the rest, and the model copies its quote from there. Keyword matching fits here because the model searches for exact names, numbers and product terms it has just read in the summary.

```mermaid
flowchart TD
  D["Document"] --> T["Tools picked by document type<br/>long: search_document, read_passages<br/>repo day: github_pull_request, read_file<br/>all: web_search, at most 2"]
  T --> M["Model reads the document"]
  M -- "needs more" --> TC["Calls a tool"]
  TC -- "result added to the conversation" --> M
  M -- "done, or 6 rounds used" --> O["Insights (JSON)<br/>each with a verbatim quote"]
  O --> Q{"Quote found in the document<br/>or in a page a tool fetched?"}
  Q -- yes --> V["Kept"]
  Q -- no --> U["Stored and flagged<br/>never scored or shown"]
```

The quote check is what makes the output trustworthy. It runs in code, against the primary source only. Web search results never count, because they are someone else's account of the news. If the API fails, the document stays unextracted and the next run picks it up.

### Scheduler

The scheduler is a background thread inside the same process that serves the board (`frontier serve`). There is no cron, no queue and no external scheduling service. The clock triggers it: every 15 minutes, and once right at start-up, it asks two questions for each job. Has today's latest scheduled time passed? Is there a successful run of this job in the `runs` table since then? If the time has passed and there is no such run, it runs the job.

The principle is that the database is the scheduler's memory. Restarting the app or waking a laptop from sleep needs no special handling, because the next check sees the missed slot and catches up. The jobs only do missing work, so running one twice does no harm. A failed run stores its error, is retried every 30 minutes, and alerts Slack and email on the first failure of a streak, not on every retry. Each run's id is attached to every LLM call made during it, so the cost of a run is a single query.

It has two limits. Only one process may run the scheduler, because two would run every job twice. And a run that crosses midnight is dated by when it finished, not by its slot.

### Data model

```mermaid
classDiagram
  direction LR
  class Lab {
    +String slug
    +String name
    +String type
    +String about
  }
  class Source {
    +String url
    +Boolean official
    +DateTime last_checked_at
    +String last_error
  }
  class RawPage {
    +String url
    +Int status
    +Bytes body_gzip
  }
  class Document {
    +String url
    +String kind
    +DateTime published_at
    +String text
    +String summary
    +String content_hash
    +DateTime extracted_at
  }
  class Insight {
    +String text
    +String quote
    +Boolean quote_verified
  }
  class Score {
    +String metric
    +Int value
    +String reason
    +Float jev
    +Json jev_detail
  }
  class Report {
    +String audience
    +String markdown
    +DateTime created_at
  }
  class ReportCitation {
    +Int number
  }
  class Alert {
    +String audience
    +String text
  }
  class Run {
    +String job
    +DateTime started_at
    +DateTime finished_at
    +String error
  }
  class LlmCall {
    +String prompt
    +String model
    +Int input_tokens
    +Int cached_tokens
    +Int output_tokens
    +Float cost_usd
  }
  class ToolCall {
    +String tool
    +String arguments
    +Int output_chars
    +Boolean error
  }
  Lab "1" --> "*" Source
  Source "1" --> "*" Document
  RawPage "1" <-- "*" Document
  Document "1" --> "*" Insight
  Insight "1" --> "*" Score : one per reader
  Document "1" --> "*" ToolCall
  Report "1" --> "*" ReportCitation
  ReportCitation "*" --> "1" Document
  Alert "*" --> "0..1" Report
  Alert "*" --> "0..1" Insight
  Run "1" --> "*" LlmCall
```

- `labs`, `sources`: the register. One row per lab, person or podcast, with all of its channels under it.
- `documents`, `raw_pages`: what was published, and the crawler's memory.
- `insights`, `scores`: the claims with their quotes, and one score per reader.
- `reports`, `report_citations`, `alerts`: what each reader received, and which documents back it.
- `runs`, `llm_calls`, `tool_calls`: operations, meaning what ran, what it cost, and what the agent looked up.

### End to end

```mermaid
sequenceDiagram
  autonumber
  participant S as Scheduler
  participant I as Ingest
  participant T as Talent wire
  participant E as Summarize + Extract
  participant J as Judge + Jev
  participant D as SQLite
  participant W as Digest writer
  participant N as Slack / email
  participant B as Board

  Note over S,D: collect, 06:00 and 18:00
  S->>I: poll every source
  I->>D: new documents (URL and content hash dedupe)
  S->>T: sweep for people moves
  T->>D: moves whose source URL the agent actually searched
  S->>E: unextracted documents, newest first
  E->>D: insights with quote_verified, tool_calls
  S->>J: verified insights, once per reader
  J->>D: score 1 to 5 with reason, Jev's answers
  S->>N: material alert: relevance 0.90 or more, published in the last 2 days

  Note over S,D: digest, 09:00
  S->>W: top 20 per reader, at most 4 per lab
  W->>D: markdown, citations mapped by code
  S->>N: alert: what is new since the previous digest
  B->>D: reads digests, insights, register

  alt a job raises
    S->>N: failure alert, once per streak
    S->>S: retry after 30 minutes
  end
```

## 2. Key decisions

**The scale this is built for.** This is an internal tool for a small team, and I sized it for that. After 90 days the database holds 723 documents and about 1,500 insights in 22 MB. Writes come in three bursts a day: a few hundred rows on a normal day. Reads are a handful of people opening the board and their morning email. Every decision below follows from those numbers, and each one says what would change at a larger scale.

**SQLite, not a database server.** At this volume SQLite is fast enough and adds nothing to deploy. The database is one file that ships with the repo as the seed.

**A scheduler thread, not workers and events.** Three runs a day don't need a queue and a worker pool. The scheduler is a thread in the app process, and the `runs` table is its memory. 

**A search agent for people moves, not X or LinkedIn.** Moves of researchers between labs mostly surface on X and LinkedIn. X's API costs about $200 a month, and LinkedIn's terms forbid scraping. The talent wire searches the open web instead, for about $0.09 a sweep, or roughly $5 a month at two sweeps a day. The trade-off is reach and trust. It only sees moves that someone wrote about.

**The extractor as an agent, not one prompt or a chunking pipeline.** A single prompt fails on the documents that matter most: a three-hour transcript doesn't fit, and a day of pull request titles doesn't say what changed. Chunking every long document and extracting from each chunk would call the model once per chunk, and each chunk would lose the context of the whole. The agent gets a summary plus the tools to dig: it searches the full text, reads around a hit, or opens the pull request, and stops when it has enough. Most documents need none of this and finish in one call, so the agent only costs extra where a document is hard. The price of that flexibility is predictability, which is why the loop is capped at 6 rounds and every tool call is logged.

**Keyword search inside one document, not a vector database.** The extractor never searches across documents. It searches inside one document for terms it has just read in that document's summary: names, numbers, model names. BM25 over that one text matches those exactly, runs in milliseconds in memory, and needs no embeddings, no index and no service to keep in sync. Podcasts are the weak case. Speakers wander and paraphrase, so a passage about "Nvidia's new chip" won't match a search for "Blackwell". 

## 3. Model choices

Every call goes through one client (the OpenAI SDK's Responses API, pointed at OpenRouter). The model for each task is one line in `config/models.yaml`.

| Task | Model | Why |
| --- | --- | --- |
| Summarize | `openai/gpt-6-luna`, low reasoning | Compresses long documents so the extractor can read a summary and search the rest. Plain compression, so the cheap setting is enough. |
| Extract | `openai/gpt-6-luna`, medium reasoning | Reads one document and calls tools when it needs them. The model never decides what is true: the code checks the quote. |
| Web search tool | `openai/gpt-6-luna`, low reasoning, OpenRouter's Exa search | Gives the extractor context on a claim. At most 2 searches per document, and never used as evidence. |
| Judge (score) | `z-ai/glm-5.3-flash`, high reasoning | A different vendor from the extractor, so it doesn't share the extractor's blind spots. It was the cheapest judge I tried. It is lenient by default, so the prompt anchors each score and asks for the reason first. |
| Jev | `typesafe/jev-1.13` | A decision model: it answers yes/no questions with probabilities instead of text. Very cheap, and an independent second opinion next to the text judge. |
| Digest writer | `openai/gpt-6-luna`, high reasoning | Writes one note per reader from the picked insights and its last three notes, so it doesn't repeat itself. Citations are mapped by code. |
| Talent wire | `openai/gpt-6-luna`, medium reasoning, with web search | Searches for people moving between labs. A move is kept only if its source URL came back from one of its own searches. |

## 4. Evaluation

**The dataset.** `eval/` holds one fixed week: the 7 digests from Nov 3 to Nov 9, with the documents and insights they were written from. The digest checks run on that week. The quote check runs on every insight the system has ever extracted.

**Checks with no model.** They cost nothing and give the same answer every run.

| Check | What it tests | Result |
| --- | --- | --- |
| Quote | Each insight's quote appears word for word in its source | (96.6%) |
| Figures | Every number in a digest appears in the insights it cites | 100% |
| Links | Every `[n]` in a digest points to source n in its Sources list | 100% |
| Repetition | Does the lead reuse a recent lead's sources? How many words does the headline share with recent headlines? | 100% |

**LLM as judge.** Sonnet 5.5 grades each digest on three metrics. Each metric is its own call with its own rubric, so a good impression on one can't lift the others. The judge writes its reason before the score and is told to use the full 1 to 5 scale. Factuality reads the evidence each digest cites. Usefulness and engagement read only the digest and a description of its reader.

| Metric | The question | AI team |
| --- | --- | ---: |
| Usefulness | Is this reader better off for having read it? | 3.1 |
| Factuality | Is every claim backed by the source it cites? | 4.3 |
| Engagement | Would this reader read it to the end? | 3.3 |

**What it tells me.** The notes are factual and don't repeat themselves. Usefulness is the weak spot: on most days little of what the labs publish is worth a reader's time. A slow news day can also affect the scorers.


## 5. Cost

10,741 billed calls between Nov 2 and Nov 10 cost **$12.17** in total. Every call is a row in `llm_calls`.

| Prompt | Model | Calls | Cached input | Cost |
| --- | --- | ---: | ---: | ---: |
| score* | Sonnet 5.5 | 3,052 | 0% | $9.38 |
| extract_insights | gpt-6-luna | 1,573 | 44% | $0.68 |
| eval (three digest metrics) | Sonnet 5.5 | 42 | 0% | $0.49 |
| web_search | gpt-6-luna | 39 | 27% | $0.45 |
| score* | GLM-5.3 Flash | 3,483 | 25% | $0.43 |
| summarize | gpt-6-luna | 582 | 0% | $0.37 |
| report | gpt-6-luna | 69 | 9% | $0.29 |
| jev | jev-1.13 | 1,882 | 0% | $0.08 |
| track_moves | gpt-6-luna | 19 | 45% | $0.01 |

\* The first scoring pass over the whole corpus ran on Sonnet 5.5, and it alone is 77% of all spend. Daily scoring was then switched to GLM-5.3 Flash.

**What one day costs.** Taken from one normal `collect` (13 new documents, 31 new insights) and one `digest`. Ingest costs nothing because it calls no LLM.

```
collect = talent wire + summarize + extract + score
        ≈ $0.093      + $0.004    + $0.008  + $0.011   ≈ $0.12

one day = 2 × collect + digest
        ≈ 2 × $0.12   + $0.012                         ≈ $0.25   (≈ $7.50 a month)
```

The talent wire is about 80% of a collect, because each sweep runs up to 8 web searches. The rest of the pipeline is cheap per item: about $0.0006 to extract a document and $0.006 to write one reader's note.

**Cache.** 18% of all input tokens were served from cache, most of it in the extractor, whose agent loop resends the whole conversation every round. Summarize and Sonnet got no cache hits.

## 6. How I worked

**Decisions before code.** Then I worked through the main decisions with Claude: which sources to ingest and how, which model does what at what cost, how the schedule should work, and what we can't use. X's API costs about $200 a month and LinkedIn's terms forbid scraping, so both were out, and people moves needed another route.

**Version one.** I used Opus as the main driver for the overall design and the core blocks, then Sonnet for the heavy lifting once the repo had taken shape. I built the main blocks first with a handful of sources and ran the whole pipeline from the CLI only. My role was the reviewer: I read every prompt and every file, and pushed on modularity and on keeping things small. Then came the UI, the real scheduler, Docker Compose and a minimal CI. That was version one.

**Scaling up, and what broke.** Once everything was wired, I added more sources and started generating real reports. Reading them showed what didn't work. Naive extraction hit a limit: one prompt per document couldn't handle long transcripts or a day of pull requests, so I turned the extraction prompt into the agent described above. Some sources needed research too. OpenAI's blog only gave us teasers until Claude found that Jina Reader fetches the full pages, and papers came in properly only once we moved to OpenAlex.

**Prompt refinement loops.** I tuned the prompts in loops. I said what I wanted and what was missing, Claude rewrote the prompt, and we re-ran it on the same fixed sample to see whether it got better. 

**What the agents checked themselves.** A test suite that fakes every API at the HTTP layer and runs in CI on every push. A tiny real call before trusting any new API feature (structured output with tools, web search, caching). The quote check on every insight. And the app run for real in Docker and in a browser before calling anything done.

**Where the loop broke.** Cost estimates: the first full scoring run cost nearly twice what Claude predicted. Claude treated Sonnet's scores as ground truth until I pushed back: agreement with another model is a proxy, not the truth. And a batch of re-generation runs failed halfway and deleted the stored citations of a week of digests. Claude also was too eager to make big commitements to certain technoligies without asking about scale or real needs which is why I spent some time tuning those into notes.


## 7. What works, what's next, and the real insights

### What works

- **It runs on its own.** Two collects and a digest a day, catching up after downtime and alerting on the first failure of a streak. 
- **Everything is traceable.** We have citations which brings trust in the report.
- **One core, any number of readers.** A reader is an audience description, a few yes/no questions and a relevance bar, so adding one needs no new pipeline.
- **It is cheap.** About $0.25 a day, most of it the talent wire.

### What doesn't, yet

The hard part turned out to be the data, not the pipeline. On most days very little of what the labs publish is worth a reader's time. That is why usefulness is the weakest metric, and why only about one insight a week is material enough for an instant alert.

### What's next

1. **Evaluate every step, at scale.** Run the evaluation on a full month, not one week, and go below the digest: tool-call precision (did the extractor search when it should have, and find the right passage), whether it used what the tools returned, and the quality of the summaries the extractor reads instead of long documents.
2. **Replay the past.** Build a ground truth of days when something major happened, replay the system as of each day, and check whether it surfaced the event, and how early.
3. **Filter podcasts by topic.** Cut transcripts into topics before extraction, so long off-topic stretches are dropped early and cheaply.
4. **Enrich the data.** Add richer people records: affiliations, history, and who they have worked with.
5. **Stress test it.** A month of backfill in one run, sources going down, rate limits, an expired API key, and the board under load while a collect writes.
6. **Trace every LLM call.** Langfuse or a similar tool, for full traces of prompts, tool calls and outputs, beyond the cost rows and logs the system keeps today.
