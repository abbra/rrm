# Request Review Memory (`rrm`) — Architecture & Design

## 1. Problem Statement

Most AI pull-request review systems are stateless: every review starts from scratch with only the current diff and whatever files the model happens to inspect. They lack:

1. **Project continuity & trending context**: ongoing architectural shifts, active mailing list / forum debates, hot subsystems, and recent git history.
2. **Contributor-specific review memory**: recurring mistakes or blind spots a contributor has exhibited in previous submissions (e.g., missing error handling, forgetting migration scripts, neglecting thread safety or docs).
3. **Shareable, decoupled knowledge stores**: teams and independent deployments (local developer workstation, CI bot, maintainer workstation) should be able to maintain their own SQLite databases per source type and selectively share/merge them to enrich context.

## 2. High-Level Architecture

```
                     ┌──────────────────────────────────────────┐
                     │             Source Ingestors             │
                     │  Git │ Mailing Lists │ Forums │ PR/Patch │
                     └──────┴───────┬───────┴───┬────┴────┬─────┘
                                    │           │         │
                                    ▼           ▼         ▼
             ┌──────────────────────────────────────────────────────┐
             │      Independent Per-Source SQLite Databases         │
             │  git.db │ mailing_lists.db │ forums.db │ reviews.db  │
             │             contributors.db │ trends.db              │
             │   (FTS5 search, provenance origin_id, merge/sync)    │
             └──────────────────────────┬───────────────────────────┘
                                        │
                    ┌───────────────────┴───────────────────┐
                    ▼                                       ▼
      ┌───────────────────────────┐           ┌───────────────────────────┐
      │   Context Pack Builder    │           │   Memory Tool Registry    │
      │ (Long-term prompt context │           │ (OpenAI/Anthropic schemas │
      │   in Markdown / JSON)     │           │   + CLI + MCP stdio)      │
      └─────────────┬─────────────┘           └─────────────┬─────────────┘
                    │                                       │
                    └───────────────────┬───────────────────┘
                                        ▼
                       ┌─────────────────────────────────┐
                       │     Built-in LLM Review Runner  │
                       │ (OpenAI / Anthropic / Ollama /  │
                       │  Heuristic; context|tools|hybrid│
                       └────────────────┬────────────────┘
                                        │
                                        ▼
                       Persists review findings -> reviews.db
                       Updates recurring notes  -> contributors.db
```

## 3. Per-Source SQLite Databases & Federation

Each knowledge domain lives in its own SQLite file under a data directory (default `.rrm/`):

| Database | Purpose | Primary Natural Keys |
|---|---|---|
| `git.db` | Commits, touched files, commit topics, FTS5 index | `commits.sha` |
| `mailing_lists.db` | Mailing list messages & threads (mbox, Maildir, HyperKitty/Mailman JSON), FTS5 index | `messages.message_id` |
| `forums.db` | Discussions & issues (Discourse, GitHub Issues, Pagure, Bugzilla), posts/comments, FTS5 index | `(source_kind, external_id)` |
| `reviews.db` | Submissions (PRs/patches), review runs, structured findings, FTS5 index | `submissions.submission_id`, `findings.finding_id` |
| `contributors.db` | Canonical contributor identities, aliases, recurring error notes, expertise areas | `contributors.contributor_id`, `(contributor_id, pattern_key)` |
| `trends.db` | Derived general project trends & per-topic trend snapshots across all sources, FTS5 index | `topic_trends.(topic, window_days)` |

### Independent Deployment & Sharing Model

Every database includes a `meta` table (`schema_version`, `db_type`, `project_id`, `origin_id`, `updated_at`) and every record tracks `origin_id` and `updated_at`.

Two sharing modes are supported:
1. **Merge/Sync (`rrm db merge <source.db>`)**: Merges another deployment's database of the same `db_type` into the local store using idempotent upserts on natural keys (row-by-row, not `ATTACH DATABASE`). For `contributors.db`, recurring note occurrence counts and evidence references are union-merged, and contributor totals/expertise are carried over rather than reset.
2. **Read-Only External Stores**: `config.shared_dbs` maps each source type to extra read-only DB paths; `StoreBundle.fanout_search`/`fanout_by_id` query the local store plus those paths and merge the results (used by the context builder).

## 4. Topic Classification & Trend Engine

Topics represent subsystems, components, or cross-cutting themes (e.g., `auth`, `storage`, `api`, `docs`, `ci`).
- Rules can be explicitly defined in the deployment `config.json` under `topic_rules` (path prefixes, keywords).
- When no rule matches, topics are automatically inferred from top-level directory prefixes (e.g., `src/<pkg>/...` or `<topdir>/...`), `[tag]` prefixes in commit/email subjects, and issue/forum labels.

`TrendAnalyzer` computes:
- **General Project Trends**: commit velocity, top active subsystems, active mailing list threads, open forum/issue discussions, and top review finding categories over configurable windows (default 30 and 90 days).
- **Per-Topic Trends**: recent commits touching the topic, hot files, active mailing list discussions mentioning the topic, open forum issues, and recurring review pitfalls in that topic.

Snapshots are persisted in `trends.db` so they can be shared directly or queried quickly during review.

## 5. Contributor Memory Model

`contributors.db` separates identity resolution from review observations:
- **Identity Resolution**: A contributor can have multiple aliases (`email`, `github`, `forum`, `name`) mapped to one `contributor_id` (e.g., normalized email or explicit alias mapping).
- **Contributor Notes (`contributor_notes`)**:
  - `pattern_key`: stable normalized identifier (e.g., `missing-error-handling`, `missing-tests`, `sql-injection-risk`, `concurrency-race`).
  - `category`: broad class (`correctness`, `security`, `testing`, `style`, `performance`, `maintainability`, `docs`, `architecture`).
  - `summary`: concise actionable reminder for future reviews.
  - `occurrences`: count of distinct submissions where this pattern appeared.
  - `severity`: highest or typical severity (`info`, `low`, `medium`, `high`, `critical`).
  - `status`: `active` (still relevant) or `resolved` (contributor consistently stopped making this mistake).
  - `evidence_json`: list of `{submission_id, finding_id, file_path, date}` references.
  - `topics_json`: topics where this issue tends to occur.

During review, active notes for the submission's author are surfaced as **focus areas** (instructing the reviewer to check carefully without assuming guilt). After each review, findings update `contributors.db` automatically.

## 6. Enriched Context Delivery (Dual Mode)

The system supplies memory to LLMs in two complementary ways:

1. **Long-Term Context Pack (`rrm context`)**:
   - Generates a token-budgeted Markdown or JSON bundle containing:
     - Submission metadata & diff summary
     - Author profile & active recurring-error focus notes
     - Per-topic trend summaries for every subsystem touched by the diff
     - General project trend summary
     - Relevant historical evidence (FTS5 matches from git commits, mailing list threads, forum/issue discussions, and past reviews)
2. **Advertised Tool Set (`rrm tools` & `rrm mcp-serve`)**:
   - Exposes read-only query tools with JSON schemas compatible with OpenAI function calling, Anthropic tool use, and MCP (Model Context Protocol over stdio):
   - `get_contributor_notes(author)`
   - `get_topic_trends(topic, window_days)`
   - `get_project_trends(window_days)`
   - `search_git_history(query, path_prefix, limit)`
   - `search_mailing_lists(query, list_name, limit)`
   - `search_forums(query, source_kind, limit)`
   - `get_issue_by_id(issue_id, source_kind)`
   - `search_past_reviews(query, author, limit)`
   - `get_file_history(file_path, limit)`

## 7. Built-in LLM Review Runner

`rrm review` supports three context modes:
- `context`: sends the full Context Pack + diff in a single LLM request.
- `tools`: sends a compact submission header + diff and lets the LLM call memory tools in an agentic loop.
- `hybrid` (default): sends a concise Context Pack (author notes + topic trends) AND advertises the memory tools so the LLM can drill into specific threads, commits, or past reviews on demand.

Supported LLM backends (stdlib `urllib.request`, zero mandatory third-party deps):
- `openai` (and any OpenAI-compatible API via `--base-url` / `OPENAI_BASE_URL`)
- `anthropic` (Messages API)
- `ollama` (local Ollama `/api/chat`)
- `heuristic` (deterministic offline analyzer for dry-runs, CI smoke checks, and testing)
