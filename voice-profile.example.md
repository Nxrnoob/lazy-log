# Work-Log Voice & Style Profile

Copy this file to `voice-profile.md` (gitignored/local) and customize it to match how you write daily work logs.
An AI agent can build this file for you interactively using the calibration flow in `AGENTS.md`.

---

## Hard Rules

1. **Punctuation & formatting:**
   - Never use em dashes (`—`) or en dashes (`–`) in `task`, `comments`, or `reference`.
   - Use plain commas, colons, or simple sentences instead.
   - Avoid commit hashes, emojis, or markdown bullets inside the `task` field.

2. **Work scope only:**
   - Only summarize commits, sessions, and artifacts from configured work repositories.
   - Ignore personal directories and unrelated side projects.

3. **Privacy / half-info mode (`sensitive: true`):**
   - Never include credentials, internal IP addresses, private prompts, or local automation details.
   - For repos marked `sensitive: true`, output a single high-level outcome row and leave `comments` blank.

4. **Row granularity:**
   - One row per logical change (avoid dumping an entire day into one giant paragraph).
   - Merge tightly coupled small fix commits into one clean outcome row.
   - Split large multi-feature commits into 2-3 clear rows.

5. **Field structure (`task` / `comments` / `reference`):**
   - `task`: 1 direct sentence/phrase (around 5-15 words), starting with a past-tense verb (`Added`, `Fixed`, `Updated`, `Refactored`, `Investigated`, `Configured`). No trailing period.
   - `comments`: Optional 1-line "why" or context when the task alone isn't self-explanatory. Leave blank when obvious.
   - `reference`: Git branch name or ticket/PR reference when helpful (otherwise blank).

6. **Tone & banned words:**
   - Write like a real engineer talking to teammates, not a marketing press release.
   - Avoid AI filler words: `robust`, `streamlined`, `leveraged`, `comprehensive`, `seamlessly`, `ecosystem`, `synergy`, `utilize`, `delve`.

7. **Status rules:**
   - `Completed`: merged/shipped work, resolved bugs, finished audits or docs.
   - `In Progress`: ongoing multi-day features, active debugging, research, or benchmarks without final fixes.

---

## Example Entries (Replace With Your Own Style)

- `Added JWT refresh token endpoint and expiry tests` | comments: `prevents users from getting logged out mid-session` | ref: `feat/auth-refresh` (`Acme Backend`, `Completed`)
- `Fixed pagination reset when switching table filters` (`Acme Frontend`, `Completed`)
- `Investigated intermittent webhook timeout on payment retries` | comments: `added request timing logs to isolate slow downstream call` (`Acme Backend`, `In Progress`)
- `Updated daily log automation config and workflow` (`Internal Ops`, `Completed`)
