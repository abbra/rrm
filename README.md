# Request Review Memory (`rrm`)

A stateful pull-request and patch review system with persistent project continuity, per-topic trend tracking, and contributor-specific review memory backed by independent per-source SQLite databases.

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the full design specification and [docs/EXAMPLE_SCENARIO.md](docs/EXAMPLE_SCENARIO.md) for a complete walkthrough reviewing `freeipa/ci-freeipa#9` with a local LLM.

## Key Features

- **Independent Per-Source SQLite Databases** (`.rrm/`):
  - `git.db` — commit history, touched files, topics, FTS5 search
  - `mailing_lists.db` — mbox, Maildir, and HyperKitty/Mailman JSON archives
  - `forums.db` — Discourse, GitHub Issues, Pagure, and Bugzilla discussions
  - `reviews.db` — change submissions, reviews, structured findings
  - `contributors.db` — canonical contributor identities, aliases, and recurring review focus notes
  - `trends.db` — general project trends and per-topic trend snapshots
- **Federated Sharing Across Deployments**: merge any single source database from another deployment (`rrm db merge path/to/other/mailing_lists.db`) safely and idempotently.
- **Dual LLM Integration**:
  - **Long-term Context Pack** (`rrm context`): generates token-budgeted Markdown or JSON context for any LLM.
  - **Advertised Memory Tools** (`rrm tools` / `rrm mcp-serve`): exports OpenAI, Anthropic, and MCP tool schemas and runs a zero-dependency stdio MCP server.
- **Built-in Review Runner** (`rrm review`): supports `openai`, `anthropic`, `ollama`, and offline `heuristic` providers in `context`, `tools`, or `hybrid` modes, automatically persisting findings and updating contributor notes.

## Quickstart

```bash
# Install editable (or run directly with PYTHONPATH=src python3 -m rrm)
pip install -e .

# 1. Initialize per-source SQLite databases
rrm init --project-id my-project

# 2. Ingest project history from multiple sources
rrm ingest git /path/to/repo --max-count 200
rrm ingest ml mbox /path/to/dev-list.mbox --list-name dev
rrm ingest forum github /path/to/issues.json

# 3. Compute general & per-topic trends
rrm trends update --window-days 30
rrm trends show

# 4. Generate a long-term context pack for any external LLM
rrm context --diff my-change.diff --author-email alice@example.com --author-name Alice

# 5. Run a stateful review (updates reviews.db & contributors.db)
rrm review --diff my-change.diff --author-email alice@example.com --provider heuristic --mode hybrid
# Or with an LLM provider:
# OPENAI_API_KEY=... rrm review --git-range main..HEAD --provider openai --model gpt-4o-mini --mode hybrid

# 6. Inspect contributor recurring notes
rrm contributors show alice@example.com

# 7. Operate directly over GitHub (`gh`), GitLab (`glab`), or Forgejo (`fj`)
rrm ingest forge gh --forge-repo owner/repo
rrm ingest forge glab --forge-repo group/project
rrm ingest forge fj --forge-host codeberg.org

rrm review --forge gh --pr-id 42 --provider heuristic --mode hybrid --post-comment
rrm review --forge glab --pr-id 15 --provider openai --model gpt-4o-mini --post-comment
rrm review --forge fj --pr-id 99 --provider ollama --model llama3.1 --post-comment

# Split-forge setup (e.g. FreeIPA: issues on Codeberg/Forgejo, PRs on GitHub mirror)
rrm config set-forge --role issues --forge fj --forge-host codeberg.org --forge-repo freeipa/freeipa
rrm config set-forge --role prs --forge gh --forge-repo freeipa/freeipa
rrm contributors add-alias alice@redhat.com github alice-gh

# Now ingest pulls issues from Codeberg, and context/review pulls PRs from GitHub
# while automatically resolving Codeberg issue references (e.g. Fixes: https://codeberg.org/.../issues/9876)
rrm ingest forge
rrm context --pr-id 7500
rrm review --pr-id 7500 --provider openai --model gpt-4o-mini --post-comment

# 8. Share/merge a DB from another deployment
rrm db merge /shared/team-rrm/mailing_lists.db

# 9. Expose memory tools over MCP stdio
rrm mcp-serve
```

## Web admin UI and webhook backend

`rrm web serve` runs an admin UI, webhook endpoints and a worker that queues PR reviews and issue triage (duplicate detection) for approval before anything is posted to the forge. To use it, read the [user guide](docs/WEB_USER_GUIDE.md); to install, operate, integrate with or change it, the [developer guide](docs/WEB_DEVELOPER_GUIDE.md). New workflows must meet [docs/WORKFLOWS.md](docs/WORKFLOWS.md).

![Review queue: the inbox beside a pull request review with two findings, ready to approve or drop](docs/images/review-findings.png)
