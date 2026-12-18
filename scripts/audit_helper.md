# Audit Helper — Capture the Hidden API (Step 0)

Before you can use **Branch A (hidden API)** or **Branch B (Playwright)**, you
must discover how your internal tool accepts a log entry. This is done by
watching the real browser request in DevTools, then replaying it.

## Step 1 — Open DevTools and reproduce a manual submit

1. Open the internal tool in your browser (Chrome/Edge/Firefox).
2. Press **F12** (or **Cmd/Ctrl+Shift+I**) to open DevTools.
3. Go to the **Network** tab.
4. Tick **Preserve log** (so the request isn't lost on navigation).
5. Manually fill in a log entry (project, date, text) and click **Save/Submit**.

## Step 2 — Find the request

1. In the Network list, look for the request fired on submit. Common signals:
   - Method `POST` / `PUT` / `PATCH`
   - Type `fetch` / `xhr` / `json`
   - A URL containing `api`, `log`, `entry`, `timesheet`, `submit`, etc.
2. Click it and open the **Headers** sub-tab.

## Step 3 — Identify method / URL / payload / auth

From the Headers view, copy:

- **Request Method** → `writer.api.method` (e.g. `POST`)
- **Request URL** → `writer.api.endpoint`
- **Request Headers** → note any of:
  - `Cookie:` → auth type `cookie`, value = full cookie string
  - `Authorization: Bearer <token>` → auth type `bearer`, value = token
  - `Authorization: <something>` or a custom header → auth type `header`,
    `header_name` = that header, value = its content
  - No auth header → auth type `none`
- **CSRF**: if there is an `x-csrf-token` / `_csrf` / similar header or a
  hidden form field, set `writer.api.csrf.enabled: true` and capture its
  `header_name` / `value` / `body_field`.
- **Payload** (Request / Payload tab, "view source" or JSON):
  - Copy the JSON shape into `writer.api.payload_template`, replacing the
    concrete values with placeholders:
    - project value → `{project}`
    - date value → `{date}`
    - entry text → `{entry}`
  - Example:
    ```json
    {
      "projectId": "{project}",
      "workDate": "{date}",
      "description": "{entry}"
    }
    ```

## Step 4 — Replay with Copy as cURL (sanity check)

1. Right-click the request → **Copy** → **Copy as cURL**.
2. Paste into a terminal and run it. If you get `200`/`201`, your captured
   method/URL/headers/payload are correct and Branch A will work.

## Decision: Branch A (API) vs Branch B (Playwright)

| Condition | Use |
|-----------|-----|
| A clean API endpoint exists (you got a 2xx from cURL) | **Branch A** (`mode: api`) |
| No usable API; form needs JS, dropdowns, auth cookies, SPA state | **Branch B** (`mode: playwright`) |
| You just want to preview what would be sent | `mode: dry-run` |

Branch A is faster, cheaper, and more reliable. Prefer it whenever the endpoint
is reachable without a full browser session.

## What to fill in `config.example.yaml`

### Branch A — hidden API

```yaml
writer:
  mode: api
  api:
    endpoint: "https://tool.internal/api/v1/logs"
    method: POST
    auth:
      type: bearer          # cookie | bearer | header | none
      value: "<TOKEN>"
      header_name: Authorization
    csrf:
      enabled: false
      header_name: x-csrf-token
      value: ""
      body_field: null
    payload_template:
      projectId: "{project}"
      workDate: "{date}"
      description: "{entry}"
    extra_headers: {}
```

### Branch B — Playwright

```yaml
writer:
  mode: playwright
  playwright:
    url: "https://tool.internal/logs/new"
    storage_state: "auth.json"     # produced by scripts/record_playwright.py
    headless: true
    timeout_ms: 10000
    screenshot_on_failure: true
    screenshot_path: "logs/playwright-failure.png"
    selectors:
      add_row_button: "button:has-text('Add Row')"
      project_dropdown: "select[name='project']"
      project_option_template: "option[value='{project}']"
      date_field: "input[name='workDate']"
      entry_field: "textarea[name='description']"
      save_button: "button:has-text('Save')"
```

### Auth types (Branch A)

- `none` — no authentication header added.
- `cookie` — adds `Cookie: <value>` (paste the full cookie string from DevTools).
- `bearer` — adds `Authorization: Bearer <value>`.
- `header` — adds `<header_name>: <value>` (for custom auth headers).

> Never commit real tokens/cookies. Use env-var expansion in the config:
> `value: "${LOG_API_TOKEN}"` and export it from your shell / `.env`.
