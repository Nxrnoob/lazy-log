# Auto Work-Log Pipeline — Project Context & Plan

## Background / Problem

There's an internal work-logging tool (built in-house, not third-party) that looks and behaves like Excel aesthetically, but is a custom web app — no ability to add new sheets, just a fixed-looking grid UI. Work gets done fine day-to-day, but manually typing it into this tool every day gets skipped because it's tedious.

Goal: automatically populate that internal tool's daily log entries, per project, using git commit history as the source of truth — instead of typing logs by hand.

Constraints / context about the person building this:
- Runs Linux, works primarily in VS Code + terminal.
- Prefers self-hosted / open-source tooling over managed third-party services.
- Works across multiple git repos for different projects/clients (each project = separate repo on disk).
- Wants the system to be dynamic — adding a new project later should be a trivial config change, not a rewrite.
- The internal log tool does **not** expose any documented/public API.
- Confirmed: it's a custom internal tool (not Airtable/Smartsheet/monday.com etc. styled to look like Excel).

## Prior Art (found via research, for inspiration — none of these solve the "write into a custom internal tool" part, only the "read git commits" part)
- `dev-journal` — tracks git commits/file changes/shell activity, generates standup notes, weekly summaries, blog drafts.
- `gitlog-weekly` — generates weekly git activity summaries across multiple repos (terminal/Markdown/JSON).
- `git-timesheet` (`ggts`) — pip package, reverse-engineers timesheets from commit timestamps across multiple repos.
- Various shell/Python scripts that run `git log --author=X --since=Y` and template the output into a report.

Conclusion: the "collector" half of this problem is well-trodden. The "writer" half (getting data INTO a specific custom internal tool with no API) is always bespoke — that's the real work here.

## Pipeline Design

### Step 0 — Audit the internal tool's network traffic (do this FIRST, before writing collector/writer code)
Even though the tool has no *documented* API, it likely calls some backend endpoint under the hood when you manually save a row (most web apps do — the frontend talks to a REST/GraphQL backend even if nobody exposed it as a public API).

How to check:
1. Open the log tool, open browser DevTools → Network tab, filter to Fetch/XHR.
2. Manually fill in one row and hit save/submit as normal.
3. Inspect the request that fires: method (POST/PUT), URL, payload shape/JSON body, and — critically — what auth is attached (session cookie? bearer token in a header? CSRF token in the body?).
4. Right-click that request → "Copy as cURL" and try replaying it from a terminal. If it works, you have a de-facto API and can skip browser automation entirely.

This determines which of the two branches below applies.

### Branch A — Hidden API/backend endpoint exists
- Writer becomes a plain HTTP script (`requests`/`httpx` in Python, or `fetch` in Node).
- Capture session cookie/token from the browser (or automate a simple login flow if it's just a form).
- POST each day's log entries directly to the discovered endpoint.
- Fast (sub-second per entry), no browser dependency, easy to run headless/on cron.

### Branch B — Genuinely no backend endpoint, server-rendered form only
- Use Playwright, but keep the LLM OUT of the runtime browser-driving step (that's what would make it slow/flaky).
- One-time setup: use `playwright codegen <url>` to record a manual login + one row fill, to get exact selectors for the project dropdown/row and text field.
- Save the authenticated session via Playwright's `storageState` so you don't need to re-login every run.
- The daily writer script is then a deterministic, scripted Playwright flow: go to page → find field by selector → `.fill()` the text → click save. A few seconds per entry, fully deterministic, no LLM involved at this stage.
- LLM is only used upstream (see Summarizer step below) to generate the text that gets typed in — never to drive the browser itself.

### Step 1 — Collector (runs daily, e.g. via cron)
- Config file (JSON/YAML) listing local repo paths, each mapped to the project name/field as it appears in the log tool.
  - Adding a new project later = one new entry in this config file. Nothing else in the pipeline changes.
- Script runs `git log --author="<you>" --since="yesterday" --stat` (or similar) per repo.
- Extracts commit hash, message, files changed, insertions/deletions per repo.
- Dumps structured JSON: `[{ project: "...", commits: [...] }, ...]`.

### Step 2 — Summarizer
- For each project's commits from that day, make one Claude API call: "turn these commit messages + diffstat into a 1–2 line status update."
- Turns terse/raw commit messages ("fix bug", "wip", "update deps") into a readable log entry, instead of dumping raw git log text into the tool.
- This is a one-off call per project per day — not per keystroke, not involved in the actual typing/submission.

### Step 3 — Writer
- Branch A (API) or Branch B (Playwright) script from above, called once per project per day with the summarized text.

### Step 4 — Orchestration
- Single daily cron job (e.g. end of workday) chains: Collector → Summarizer → Writer.
- Writer should log what it submitted (to a local file) so results can be sanity-checked without reopening the tool every time.

### Step 5 — Dynamic project additions
- Purely a config file change: add the new repo's local path + the matching project name/field in the log tool. No pipeline code changes needed.

## Recommended rollout order
1. Do the Step 0 network audit first — this decides the entire Writer implementation (Branch A vs B) and should happen before writing any other code.
2. Build the Collector (safe, no side effects, useful on its own even before the rest exists).
3. Add the Summarizer (test its output quality on real commit history before wiring it to anything else).
4. Build the Writer per whichever branch applies.
5. Run the Writer in **dry-run mode** for about a week — print what it *would* submit instead of actually submitting — to catch bad summaries or wrong project mappings before anything gets silently written into a tool the team can see.
6. Wire up cron once dry-run output looks trustworthy.
