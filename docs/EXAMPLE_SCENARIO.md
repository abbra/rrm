# Example Scenario: Reviewing `freeipa/ci-freeipa#9` with a Local LLM

This walkthrough demonstrates an end-to-end stateful review using `rrm` against a real pull request ([freeipa/ci-freeipa#9](https://github.com/freeipa/ci-freeipa/pull/9)) and a local OpenAI-compatible LLM server (`http://127.0.0.1:8902/v1` serving `qwen4-35b-a3b-heretic-exl3-4bpw`).

## 1. Initialize the Per-Source Memory Directory

Create an isolated data directory (`.rrm-ci-freeipa/`) with independent SQLite databases (`git.db`, `mailing_lists.db`, `forums.db`, `reviews.db`, `contributors.db`, `trends.db`) and bind the forge roles:

```bash
rrm --data-dir .rrm-ci-freeipa init --project-id ci-freeipa

# Bind GitHub (`gh` CLI) for both issues and PRs
rrm --data-dir .rrm-ci-freeipa config set-forge --role issues --forge gh --forge-repo freeipa/ci-freeipa
rrm --data-dir .rrm-ci-freeipa config set-forge --role prs    --forge gh --forge-repo freeipa/ci-freeipa
```

> **Split-Forge Variant (e.g. `freeipa/freeipa`)**:
> If issues live on Codeberg (Forgejo) while PRs are accepted on a GitHub mirror, bind the roles independently:
> ```bash
> rrm --data-dir .rrm-freeipa config set-forge --role issues --forge fj --forge-host codeberg.org --forge-repo freeipa/freeipa
> rrm --data-dir .rrm-freeipa config set-forge --role prs    --forge gh --forge-repo freeipa/freeipa
> ```

## 2. Ingest Project History & Compute Trends

Clone (or point to an existing local checkout of) the repository, ingest recent git commits and forge issues, and compute 90-day general and per-topic trends:

```bash
git clone --depth 100 https://github.com/freeipa/ci-freeipa.git /tmp/ci-freeipa

# Ingest commit history into git.db
rrm --data-dir .rrm-ci-freeipa ingest git /tmp/ci-freeipa --max-count 100

# Ingest issues into forums.db (uses configured 'issues' forge)
rrm --data-dir .rrm-ci-freeipa ingest forge

# Compute project-wide and per-topic trend snapshots into trends.db
rrm --data-dir .rrm-ci-freeipa trends update --window-days 90
```

Sample trend summary produced from the 100 ingested commits:

```text
Project activity (90d): 100 commits, 0 mailing list messages, 0 forum/issue items, 0 reviews.
Most active topics: env (80), docs (54), nested (13), logs (10), readme (10).
```

## 3. (Optional) Preview the Long-Term Context Pack

Before invoking an LLM—or when feeding context manually into an external AI client—inspect the generated context pack:

```bash
rrm --data-dir .rrm-ci-freeipa context --pr-id 9 --window-days 90
```

## 4. Run the Stateful Review Against the Local LLM

Run `rrm review` in `hybrid` mode (provides concise trend & contributor memory upfront while advertising all 9 memory tools for on-demand lookups):

```bash
rrm --data-dir .rrm-ci-freeipa review \
  --pr-id 9 \
  --provider openai \
  --model qwen4-35b-a3b-heretic-exl3-4bpw \
  --base-url http://127.0.0.1:8902/v1 \
  --mode hybrid \
  --window-days 90
```

*(Add `--post-comment` to post the formatted Markdown review back to the PR via `gh`, or `--json` for machine-readable output.)*

### Observed Review Output (`rev-279ea4feb630`)

- **Verdict**: `COMMENT`
- **Summary**:
  > Solid, well-documented change that adds SSH connection multiplexing across the nested and external providers, with correct master cleanup on `down()` (including a `try`/`finally` in the external provider so masters are closed even if collection fails). The refactor of `down()` into `_down_collect()` preserves existing behavior. A few minor robustness/consistency issues worth addressing: the loopback check in `_close_master` is hardcoded and may drift from the loopback detection used when generating the ssh config, and the cached `mux_options()` hides a filesystem side effect.

- **Findings**:
  1. **[MEDIUM] `duplicated-loopback-detection`** (`env/freeipa_env/external_provider.py`, `correctness`)
     - `_close_master()` gates on `h.address != '127.0.0.1'`, while multiplexing directives are injected inside the loopback branch of `_write_ssh_config()`. If `_write_ssh_config()` matches broader loopback addresses (`::1`, `localhost`), those hosts never get their SSH master closed.
     - *Suggestion*: Extract a single shared helper (`is_loopback_host(h)`) and use it in both `_write_ssh_config()` and `_close_master()`.
  2. **[LOW] `cached-function-side-effect`** (`env/freeipa_env/vmbackend.py`, `maintainability`)
     - `mux_options()` is decorated with `@lru_cache` but runs `os.makedirs()` as a side effect. If the temp socket directory is cleaned up during a long run, the cached result prevents recreating it.
     - *Suggestion*: Call `mkdir(parents=True, exist_ok=True)` at each mux use site instead of inside the cached function.
  3. **[LOW] `missing-tests`** (`env/freeipa_env/vmbackend.py`, `testing`)
     - No unit tests cover the new SSH config multiplexing directives, `_mux_opts()` rendering, or `close_master()` when no master exists.
  4. **[INFO] `posix-only-api`** (`env/freeipa_env/vmbackend.py`, `portability`)
     - `mux_dir()` uses `os.getuid()`, which is POSIX-only (fine for Linux-centric FreeIPA tooling).

- **Contributor Observation**:
  - **`shared-helper-consistency`** (`maintainability`, `low`): Prefer introducing a single shared helper in `vmbackend` when adding cross-cutting SSH behavior across multiple provider modules (`external`, `nested`, `vmbackend`) rather than re-deriving conditions per provider.

## 5. Inspect Updated Contributor Memory

After the review finishes, `reviews.db` stores the review and findings, and `contributors.db` automatically records active focus notes for the PR author:

```bash
rrm --data-dir .rrm-ci-freeipa contributors show abbra@users.noreply.github.com
```

If the contributor commits under a different email (e.g. corporate email vs GitHub handle), link their identities so future reviews unify history across git, issues, and PRs:

```bash
rrm --data-dir .rrm-ci-freeipa contributors add-alias abbra@users.noreply.github.com email abokovoy@redhat.com
```

On the contributor's next PR, these active notes (`duplicated-loopback-detection`, `cached-function-side-effect`, `missing-tests`, `shared-helper-consistency`) will automatically appear under **Contributor Focus Notes** in the review context and via the `get_contributor_notes` tool.

## 6. Share Memory Across Deployments

Any individual SQLite database from `.rrm-ci-freeipa/` can be shared with another developer or CI runner and merged idempotently:

```bash
# On another workstation or CI instance:
rrm --data-dir .rrm-local db merge /shared/ci-freeipa/git.db
rrm --data-dir .rrm-local db merge /shared/ci-freeipa/contributors.db
rrm --data-dir .rrm-local db merge /shared/ci-freeipa/reviews.db
```
