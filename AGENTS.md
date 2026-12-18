# AGENTS.md — Interactive Setup & Onboarding Guide for AI Agents

This file tells an AI coding agent (`Claude Code`, `agy`, `Codex`, `T3 Code`, `OpenCode`, etc.) how to set up `lazy-log` for a brand-new user from start to finish.

**Your goal as the agent:**
Don't just dump commands on the user. Walk them through setup interactively, detect what's installed on their machine, help them connect their work repos and logging tool, **calibrate their writing voice using sample messages**, and verify everything safely in `--dry-run` mode before anything goes live.

---

## Non-Negotiable Agent Rules

1. **Never commit or expose secrets or personal specifics:**
   - Keep `config.yaml`, `auth.json`, `.env`, key files, and personal `voice-profile.md` / `logs/` out of git commits.
   - If the user asks you to commit changes to this repo itself, verify `.gitignore` excludes personal configs/logs and use **only generic placeholders** in tracked files, examples, and commit messages.
2. **Dry-run first, always:**
   - Never run `--live` or `--post-drafts --live` until the user has inspected `--dry-run` output and explicitly approved live posting.
3. **Work repos only:**
   - Never add personal repositories or home directories to `repos:` unless the user explicitly asks, and suggest `sensitive: true` for internal ops/meta repos.
4. **Stay concise during setup:**
   - Group related questions together so you don't drag the user through 20 tiny back-and-forth turns.

---

## Interactive Onboarding Playbook

Follow these 6 phases in order when a user asks you to set up `lazy-log`.

### Phase 1 — Inspect Environment & Install Dependencies

Run quick checks (without printing secrets) to see what the user has available:

1. Check Python (`>= 3.10`), `git`, and whether `.venv` exists.
2. If `.venv` doesn't exist, offer/create it and install:
   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   pip install -e ".[dev]"
   pytest -v
   ```
3. Detect available optional tools and report a short checklist to the user:
   - **LLM backends:** `ANTHROPIC_API_KEY` env var set? `agy` on `PATH`? `claude` on `PATH`? (If none, `template` fallback still works.)
   - **Desktop notifications:** `WAYLAND_DISPLAY`/`DISPLAY` + `dunstify` + `rofi` (or `zenity`).
   - **Playwright:** `playwright` installed + Chromium browser binary.

---

### Phase 2 — Discover Repos & Project Mapping

Help the user populate `repos:` in `config.yaml`:

1. Copy `config.example.yaml` → `config.yaml` (if `config.yaml` doesn't exist yet).
2. Ask the user:
   - Their git author name/email (`git config user.name` / `git config user.email` can be suggested as default).
   - Where their work git repositories live (you can scan their workspace parent folder to list candidate git repos and let them pick which ones to include).
   - The **exact project name** each repo maps to in their work-log tool (multiple repos can map to the same project).
   - Whether any repo should have `sensitive: true` (half-info privacy mode: writes a high-level 1-line summary and leaves `comments` blank).
   - Which sources they want enabled:
     - `git: true`
     - `ai_sessions: true` (T3 Code, agy, Claude Code, Codex, OpenCode — scoped strictly to configured repos)
     - `artifacts: true` (modified `.md`/`.html` docs in those repos)
     - `exclude_t3_checkpoints: true`
     - *(Note: `sources.uncommitted` is currently a config placeholder and not yet collected in code; keep `false`.)*

---

### Phase 3 — Configure the Writer Backend

Ask which destination tool they are logging into and set up **one** mode under `writer:`:

- **Option A — Coffee OS (`mode: coffee_os`):**
  - Ask for their Coffee OS `base_url` and API token (store via `${COFFEE_OS_API_KEY}` env var or a local key file like `api_key_file`, never hardcoded in tracked files).
  - Verify `default_status` (`"Completed"`) and `create_missing_projects` (`false` unless they want auto-created projects).
- **Option B — Generic Hidden API (`mode: api`):**
  - Guide them through [`scripts/audit_helper.md`](./scripts/audit_helper.md): open DevTools → Network → submit one row → capture method, URL, headers/auth (`cookie`/`bearer`/`header`), CSRF if any, and JSON body shape (`{project}`, `{date}`, `{entry}`).
  - Verify with a `cURL` test before putting `${AUTH_TOKEN}` into `config.yaml`.
- **Option C — Browser Automation (`mode: playwright`):**
  - Run [`scripts/record_playwright.py`](./scripts/record_playwright.py) to save login `auth.json` and inspect CSS selectors, then fill `writer.playwright.selectors`.
- **Option D — Preview Only (`mode: dry-run`):**
  - Use this if they only want daily markdown/JSON drafts first.

---

### Phase 4 — Voice Calibration (Interactive Interview — Required!)

A raw git log sounds robotic. Before finalizing `voice-profile.md`, **always calibrate the user's writing style** so the summarizer matches how they actually write logs.

#### Step 4.1 — Check for existing samples (optional)
Ask: *"Do you have 5–15 past work-log entries you already wrote (or an export/API we can read)? If yes, share them and I'll extract your style automatically. If not, we'll do a quick 4-example calibration."*

#### Step 4.2 — Show Example Messages & Ask How the User Would Write Them
Even if they share a few examples (and **especially** if they have none), present **3 to 4 generic sample scenarios** with a **neutral default draft**, and ask the user to rewrite or tweak each one in their own words.

Use generic examples like these (never hardcode another person's real commits/projects):

> **Calibration Prompt Template for the Agent to Show the User:**
>
> Here are 4 sample work items with a default draft log. Reply with how **you** would actually write each one (or say `looks good` / `skip` — this teaches `voice-profile.md` your tone, length, and level of detail):
>
> 1. **Small UI / Bug Fix Commit**
>    - *Raw commit:* `fix(table): preserve selected page when changing status filter` (`+12 / -4`, 2 files)
>    - *Default draft:* `Fixed table pagination resetting when changing status filter` *(Comments: none | Status: Completed)*
>    - **How would you write this?** *(shorter? more casual? include a comment explaining why?)*
>
> 2. **Multiple Related Backend Commits on the Same Day**
>    - *Raw commits:*
>      - `feat(auth): add refresh token rotation endpoint`
>      - `fix(auth): return 401 when expired refresh token is reused`
>      - `test(auth): cover token rotation edge cases`
>    - *Default draft (merged into 1 row):* `Added refresh token rotation and reuse checks in auth API` | *Comments:* `prevents silent logouts and blocks stale token reuse` *(Status: Completed)*
>    - **Would you merge these like above, or split them into separate rows? How would you word it?**
>
> 3. **Non-Commit Work (AI Debugging / Research Session, 0 Commits)**
>    - *Source:* 45-minute debugging session checking why a background worker spiked memory in staging.
>    - *Default draft:* `Investigated background worker memory spike on staging` | *Comments:* `profiled queue batch size and narrowed leak to unclosed client connections` *(Status: In Progress)*
>    - **Would you log non-commit debugging/research days like this, or keep it shorter / skip them?**
>
> 4. **Sensitive / Internal Tooling Work (`sensitive: true`)**
>    - *Raw commit:* `feat(ops): wire up local notification script and token loader`
>    - *Default draft (half-info mode):* `Updated daily log automation setup` *(Comments: blank | Status: Completed)*
>    - **Does this level of privacy/vagueness match what you want for sensitive repos?**

#### Step 4.3 — Ask 4 Quick Style Preference Questions
Along with (or right after) the examples above, confirm:
1. **Format:** Single daily paragraph vs. multiple short task rows (`task` + optional `comments` + optional `reference` branch)?
2. **Tone & slang:** Strict/formal corporate English, plain direct engineering English, or relaxed casual phrasing?
3. **Hard dislikes:** Anything to ban? (By default `voice-profile.example.md` bans em/en dashes `—`/`–`, commit hashes, emojis, and AI buzzwords like `robust`, `streamlined`, `leveraged`, `comprehensive`, `seamlessly`.)
4. **Comments & Branch References:** Include git branch in `reference`? Only write `comments` when `task` needs a "why", or always/never?

#### Step 4.4 — Generate `voice-profile.md`
Start from [`voice-profile.example.md`](./voice-profile.example.md), write the user's personalized rules + their rewritten examples into `voice-profile.md`, and show them a 5-line summary of the rules you saved.

---

### Phase 5 — Test & Dry-Run Verification

Before turning on live submission:

1. Run unit tests:
   ```bash
   pytest -v
   ```
2. Run a safe single-day dry run:
   ```bash
   lazy-log --config config.yaml --dry-run --verbose
   ```
   *(Or `PYTHONPATH=src python3 -m lazy_log.orchestrator --config config.yaml --dry-run --verbose`.)*
3. Open and review `logs/dry-run-YYYY-MM-DD.md` with the user.
4. If they want to test multi-day row drafting + voice quality without submitting:
   ```bash
   lazy-log --config config.yaml --backfill --dry-run --since "7 days ago"
   ```
   Inspect `logs/backfill-preview.md` together. If the tone/granularity feels off, refine `voice-profile.md` and re-run `--backfill --dry-run`.

---

### Phase 6 — Live Submission & Automation (Only After User Approval)

Once the user confirms the dry-run drafts look accurate:

1. **Test interactive review (`--notify` or `--tui`):**
   - Terminal test (safe dry-run first):
     ```bash
     lazy-log --config config.yaml --notify --tui --dry-run --since today
     ```
   - Live desktop popup (`dunstify` + `rofi`) when ready:
     ```bash
     lazy-log --config config.yaml --notify --live --since today
     ```
2. **Optional historical backfill post:**
   - Have the user review/edit `logs/backfill-drafts.json`, then run:
     ```bash
     lazy-log --config config.yaml --post-drafts logs/backfill-drafts.json --live
     ```
3. **Optional recurring automation (ask the user which they prefer):**
   - **Cron (end-of-day summary):**
     ```cron
     0 18 * * 1-5 cd /path/to/lazy-log && /path/to/lazy-log/.venv/bin/lazy-log --config config.yaml --live >> logs/cron.log 2>&1
     ```
   - **Interactive end-of-day prompt (cron or systemd timer with `--notify`):** runs `--notify --live` at 18:00 so you click **Approve & Log / Edit / Skip** on a popup before anything posts.
   - **Git post-commit hook:** update `APP_DIR` in [`scripts/post-commit-notify.sh`](./scripts/post-commit-notify.sh) and call it from repo `.git/hooks/post-commit` (debounced to once per 10 minutes).

---

## Troubleshooting Reference for Agents

| Symptom | Likely Cause | Fix |
| --- | --- | --- |
| `No module named 'lazy_log'` | Not installed in active Python / venv | Activate `.venv` (`pip install -e ".[dev]"`) or prefix `PYTHONPATH=src` |
| Raw/choppy fallback rows in backfill | `ANTHROPIC_API_KEY` unset and `agy`/`claude` CLI failed or timed out | Run `--provider agy` or `--provider claude` to test the CLI directly, or increase `summarizer.cli_timeout` |
| `Coffee OS project ... not found` | Project name in `config.yaml` doesn't match Coffee OS exactly | Fix spelling in `config.yaml` or set `create_missing_projects: true` |
| `dunstify` popup doesn't appear | Headless/SSH session or missing `dunstify`/`rofi` | Pass `--tui` for terminal prompts, or install `dunstify` + `rofi` |
| Dates missing commits | Git `--since` / `--until` boundary | Use `YYYY-MM-DD` (collector auto-normalizes to `T00:00:00` / `T23:59:59`) |
