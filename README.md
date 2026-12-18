# lazy-log — Automated Daily Work-Log Pipeline

> Collect git commits, AI coding sessions, and repo artifacts → summarize in your own writing voice → review or auto-submit to your work-log tool.

> **Using an AI coding agent to set this up?** Point your agent to [`AGENTS.md`](./AGENTS.md). It includes an interactive step-by-step onboarding flow, tool discovery checks, and a voice-calibration interview so the generated logs sound like you.

---

## Architecture

```
┌──────────────────────────────────┐
│           1. Collector           │
│ - git log (--numstat / --stat)   │
│ - AI coding sessions (scoped)    │
│ - Modified .md / .html artifacts │
└─────────────────┬────────────────┘
                  ▼
┌──────────────────────────────────┐
│          2. Summarizer           │
│ - Voice profile (voice-profile)  │
│ - Anthropic / agy / claude / tpl │
│ - Half-info privacy sanitization │
└─────────────────┬────────────────┘
                  ▼
┌──────────────────────────────────┐
│    3. Writer / Review Loop       │
│ - dry-run (logs preview only)    │
│ - coffee_os (REST + dedup)       │
│ - api (generic hidden HTTP API)  │
│ - playwright (browser fill)      │
│ - notify/review (dunstify/rofi)  │
└──────────────────────────────────┘
```

---

## Prerequisites

### Required
- **Python >= 3.10**
- **Git** (installed on `PATH`)
- Local git repositories for the work projects you want to track

### Optional (depending on the features you enable)
| Feature | What you need |
| --- | --- |
| **LLM Summarization** | `ANTHROPIC_API_KEY` env var (for `anthropic`), OR `agy` CLI, OR `claude` CLI. Without any of these, `lazy-log` automatically falls back to deterministic template formatting. |
| **Playwright Writer (`mode: playwright`)** | `playwright install chromium` + saved auth session via [`scripts/record_playwright.py`](./scripts/record_playwright.py). |
| **Desktop Review Popups (`--notify` / `--review`)** | Wayland/X11 display + `dunstify` + `rofi` (or `zenity`). On headless machines or with `--tui`, it cleanly falls back to terminal prompts. |
| **Coffee OS Writer (`mode: coffee_os`)** | Your Coffee OS base URL and personal Bearer API token (`COFFEE_OS_API_KEY` or a key file). |

---

## Installation

```bash
# 1. Create and activate a virtual environment
python3 -m venv .venv
source .venv/bin/activate

# 2. Install lazy-log and dev dependencies
pip install -e ".[dev]"

# 3. Optional: install Chromium if using Playwright writer mode
playwright install chromium

# 4. Copy starter config and voice profile
cp config.example.yaml config.yaml
cp voice-profile.example.md voice-profile.md

# 5. Run the test suite to verify installation
pytest -v
```

> If you run without installing into a venv, invoke the CLI with `PYTHONPATH=src python3 -m lazy_log.orchestrator ...`.

---

## Features & How Each One Works

### 1. Multi-Source Activity Collector (`collector.py` & `sources.py`)

`lazy-log` collects work activity strictly from repositories listed under `repos:` in `config.yaml`:

- **Git Commits (`sources.git: true`):**
  - Runs two `git log` passes (`--numstat` and `--stat`) per repo using control-character delimiters so multi-line commit bodies parse cleanly.
  - Normalizes bare `YYYY-MM-DD` dates (`T00:00:00` / `T23:59:59`) so commits on boundary dates are never silently dropped.
  - Never aborts a full run if one repo path is missing or broken; records a warning and continues.
  - **T3 Checkpoint Exclusion (`sources.exclude_t3_checkpoints: true`):** Filters out automatic checkpoint commits (`T3 Code` author or `t3 checkpoint...` subjects).
- **AI Coding Sessions (`sources.ai_sessions: true`):**
  - Captures non-commit work (debugging, audits, architecture research) from local tool histories:
    - **T3 Code** (`~/.t3/userdata/statev2.sqlite`)
    - **agy CLI** (`~/.gemini/antigravity-cli/history.jsonl`)
    - **Claude Code** (`~/.claude/projects/*/*.jsonl`)
    - **Codex CLI** (`~/.codex/sessions/*/*/*/*.jsonl`)
    - **OpenCode** (`~/.local/share/opencode/opencode.db`)
  - **Strict work-repo scoping:** Every session is matched against your configured `repos` paths. Personal repos and home-directory sessions are always skipped.
- **Repo Artifacts (`sources.artifacts: true`):**
  - Detects recently created or modified `.md` and `.html` files inside configured work repos (skipping `.git`, `node_modules`, `logs`, `README.md`, `CLAUDE.md`, `AGENTS.md`, `voice-profile.md`, etc.).
- **Uncommitted Changes (`sources.uncommitted`):**
  - Reserved in config schema for future support; **currently not collected** by `collector.py` / `sources.py`.

---

### 2. Summarizer & Voice Profile (`summarizer.py`)

Turns raw commits, session notes, and artifacts into clean entries:

- **Provider Cascade (`summarizer.provider: "auto"`):**
  - For structured multi-row bundles (`--backfill`, `--notify`, `--review`), `auto` tries:
    1. `anthropic` (when `ANTHROPIC_API_KEY` is set)
    2. `agy` CLI (`agy -p ... --model flash`)
    3. `claude` CLI (`claude -p ...`)
    4. Deterministic fallback (`template_rows_fallback`) if no LLM backend succeeds and `fallback_to_template: true`.
  - For standard single-paragraph pipeline runs (`run_pipeline`), `summarize_project` uses the Anthropic API when `ANTHROPIC_API_KEY` is set, otherwise `template_summarize`.
- **Voice Profile (`voice_profile_path`):**
  - Reads `voice-profile.md` (up to 4,000 chars) and injects your formatting rules, tone, verb style, and examples into the LLM prompt.
  - Enforces `sanitize_log_text()`: replaces em dashes (`—`) and en dashes (`–`) with commas, collapses whitespace, and strips trailing periods from task titles.
- **Half-Info Privacy Mode (`sensitive: true` on a repo):**
  - Designed for internal tooling, security checks, or meta-repos.
  - Instructs the LLM (and deterministic fallback) to output only a single high-level outcome row, strip local tool names/internal details, and leave `comments` blank.

---

### 3. Writer Backends (`writer*.py`)

Choose a backend via `writer.mode` or `--mode`:

1. **`dry-run` (Safe default):**
   - Performs no HTTP or browser writes. Logs previews to `logs/dry-run-YYYY-MM-DD.md` and `logs/submissions-YYYY-MM-DD.jsonl`.
2. **`coffee_os` ([`writer_coffee_os.py`](./src/lazy_log/writer_coffee_os.py)):**
   - Talks directly to `/api/projects` and `/api/tasks` using a Bearer token (`writer.coffee_os.api_key` or `api_key_file`).
   - Resolves project names to UUIDs (optionally creating missing projects if `create_missing_projects: true`).
   - Checks existing tasks for that date first and skips exact duplicates (`(project_id, task.lower())`), with automatic retries on `5xx` responses.
3. **`api` — Branch A Generic Hidden API ([`writer_api.py`](./src/lazy_log/writer_api.py)):**
   - Replays an internal HTTP endpoint captured from browser DevTools (see [`scripts/audit_helper.md`](./scripts/audit_helper.md)).
   - Supports `POST`/`PUT`/`PATCH`, `none`/`cookie`/`bearer`/`header` auth, optional CSRF header or body field, and recursive `{project}`, `{date}`, `{entry}` payload templating.
4. **`playwright` — Branch B Deterministic Browser Fill ([`writer_playwright.py`](./src/lazy_log/writer_playwright.py)):**
   - Uses Playwright Chromium with saved `storage_state` (`auth.json`) and CSS/Playwright selectors — zero LLM calls at submission time.
   - Bootstrap login & selector hints using [`scripts/record_playwright.py`](./scripts/record_playwright.py):
     ```bash
     python scripts/record_playwright.py --url https://tool.example.com/logs --storage auth.json
     python scripts/record_playwright.py --url https://tool.example.com/logs --storage auth.json --inspect
     ```
   - Saves a screenshot (`logs/playwright-failure.png`) if submission fails.

---

### 4. Interactive Desktop Review & Edit Loop (`notify.py` & `state.py`)

Instead of blindly auto-posting everything, you can review drafts before they are submitted:

- **`--notify`:** Collects unseen activity (skipping anything already recorded in `logs/state.json`), generates draft Coffee OS rows, saves pending batches in `logs/pending/`, and starts the review loop.
- **`--review`:** Re-opens saved batches in `logs/pending/` without re-scanning repos.
- **Actions per batch:**
  - **Approve & Log:** Submits rows to Coffee OS (unless `--dry-run`), records item IDs under `logged_ids` in `logs/state.json`, and deletes the pending file.
  - **Edit:** Prompts via `rofi` (or `zenity`, or terminal with `--tui`) for feedback (e.g., *"merge rows 1 and 2, mark as In Progress"*), calls `revise_bundle_rows()`, updates the pending draft, and shows the revised preview.
  - **Skip:** Records item IDs under `skipped_ids` in `logs/state.json` so they won't be drafted again.
  - **Dismiss / Quit:** Leaves the batch in `logs/pending/` for later.

---

### 5. Historical Backfill (`--backfill` & `--post-drafts`)

Catch up on missed days across a date range:

```bash
# 1. Generate a date-by-date preview without submitting
lazy-log --config config.yaml --backfill --dry-run --since 2026-01-01 --until 2026-01-14

# 2. Inspect and optionally edit logs/backfill-preview.md and logs/backfill-drafts.json

# 3. Post the reviewed drafts live
lazy-log --config config.yaml --post-drafts logs/backfill-drafts.json --live
```

---

### 6. Automation (Cron, Systemd Timer, or Git Hook)

- **Daily Cron (e.g. Mon–Fri at 18:00):**
  ```cron
  0 18 * * 1-5 cd /path/to/lazy-log && /path/to/lazy-log/.venv/bin/lazy-log --config config.yaml --live >> logs/cron.log 2>&1
  ```
- **Debounced Post-Commit Notification Hook:**
  - [`scripts/post-commit-notify.sh`](./scripts/post-commit-notify.sh) runs `--notify --since today` with a 10-minute cooldown lock (`/tmp/lazy-log-notify.stamp`) so rapid commits don't spam notifications. Update `APP_DIR` inside the script to match your install path before symlinking or calling it from a `.git/hooks/post-commit` hook or systemd user timer.

---

## CLI Reference

```text
lazy-log [--config PATH] [--dry-run | --live]
         [--mode {dry-run,api,playwright,coffee_os}]
         [--provider {auto,agy,claude,anthropic,template}]
         [--backfill] [--post-drafts PATH]
         [--notify] [--review] [--tui]
         [--since STR] [--until STR] [--author STR]
         [--log-dir PATH] [--date YYYY-MM-DD] [--verbose]
```

| Flag | Description |
| --- | --- |
| `--config` | Path to YAML config (default: `config.yaml`). |
| `--dry-run` / `--live` | Force preview-only mode vs. allow real submissions via configured writer. |
| `--mode` | Override `writer.mode` for this run. |
| `--provider` | Override `summarizer.provider` (`auto`, `agy`, `claude`, `anthropic`, `template`). |
| `--backfill` | Group activity by `YYYY-MM-DD` across date range; write `logs/backfill-drafts.json` & `logs/backfill-preview.md`. |
| `--post-drafts` | Submit an edited `backfill-drafts.json` file to Coffee OS. |
| `--notify` | Queue unseen work into `logs/pending/` and launch interactive review (`dunstify`/`rofi` or `--tui`). |
| `--review` | Review already-queued `logs/pending/` batches. |
| `--tui` | Force terminal prompts instead of desktop GUI notifications. |
| `--since` / `--until` | Override date bounds (`"yesterday"`, `"7 days ago"`, `"2026-01-15"`). |
| `--author` | Override global git `--author` filter. |
| `--log-dir` | Override output directory for logs. |
| `--date` | Override run date label (`YYYY-MM-DD`), useful for testing. |
| `--verbose` | Enable debug logging. |

---

## Project Layout

```text
lazy-log/
├── AGENTS.md                   # Interactive agent onboarding & voice-calibration guide
├── README.md                   # Full documentation
├── config.example.yaml         # Generic configuration template
├── voice-profile.example.md    # Generic writing-style template
├── auto-work-log-plan.md       # Original architecture & Step 0 plan
├── pyproject.toml              # Package metadata & dependencies
├── scripts/
│   ├── audit_helper.md         # Step 0 DevTools network audit checklist
│   ├── post-commit-notify.sh   # Debounced --notify wrapper for hooks/timers
│   └── record_playwright.py    # Branch B session recorder & selector inspector
├── src/lazy_log/
│   ├── config.py               # YAML loader + ${VAR:default} env expansion
│   ├── collector.py            # Git log collector + date/project bucketing
│   ├── sources.py              # Scoped AI session & repo artifact readers
│   ├── summarizer.py           # LLM / template summarizer + voice enforcement
│   ├── state.py                # Seen-ID deduplication + pending batch queue
│   ├── notify.py               # Interactive dunstify/rofi & terminal review loop
│   ├── writer.py               # Writer mode dispatcher
│   ├── writer_coffee_os.py     # Coffee OS API client & task deduplication
│   ├── writer_api.py           # Branch A generic HTTP writer
│   ├── writer_playwright.py    # Branch B deterministic Playwright writer
│   └── orchestrator.py         # Main CLI & pipeline runner
└── tests/
    └── test_lazy_log.py        # Unit tests
```

---

## Security & Privacy Checklist

- Never commit `config.yaml`, `auth.json`, `.env`, API key files, or personal `voice-profile.md` / `logs/` outputs containing proprietary project details.
- Prefer `${ENV_VAR}` placeholders in `config.yaml` over hardcoded tokens.
- Always run `--dry-run` (and inspect `logs/dry-run-*.md` or `logs/backfill-preview.md`) before enabling `--live` or cron.
