# AI Transaction Suggestions for Securo

A plugin for [Securo](https://github.com/securo-finance/securo) that reviews your transactions with **your workspace's own AI agent** and suggests concrete improvements:

- **Category** (and its group) — pick an existing category, or propose a new category in one of your groups
- **Payee** — link an existing payee or create a new one
- **Description** — clean up noisy bank text
- **Notes** — add a short note only when it carries useful context

Every suggestion waits for you on its own page: **accept**, **correct** and accept, or **decline** — each with optional feedback explaining why it is right or wrong. Decisions and feedback are stored in the workspace's plugin store and the most relevant past decisions are sent to the agent with the next analysis, so the suggestions get better over time.

It is built on Securo's plugin pages, plugin store and plugin actions ([issue #2113](https://github.com/securo-finance/securo/issues/2113)) and on a small AI completion endpoint for plugins.

## Requirements

- A Securo build that includes plugin pages, the plugin store, plugin actions and the plugin AI scope (`ai:write`). Set `PLUGINS_ENABLED=true` and run the `plugins` profile (the plugin runner), as for any plugin with code.
- For exact schedule minutes and back-to-back batches inside a processing window, a Securo build that supports `next_run_at` in routine results (ADR 0098) and checks plugin routines every minute. Older cores still run the plugin, but wake it only every 15 minutes and ignore its timing hint; the plugin still respects the cron expression and window internally, just with coarser timing.
- Agents enabled (`AGENTS_ENABLED=true`) with at least one AI agent connected to a provider you configured in Securo. The plugin never uses its own API key or contacts any AI service directly: completions run through your chosen agent and count toward the normal agent usage.

> **Version note:** `min_securo_version` is set to `0.27.0` so the plugin can be tested against a local build. Once the plugin features are in an official release, set it to that release's version (and raise it to the first release that includes ADR 0098).

## Install

1. Publish this folder as a public GitHub repository, add the `securo-plugin` topic and create a release (for example `v0.1.0`). Rename `lpetflo` in `securo-plugin.json` (`id` and `repository`) and in the plugin id references to your GitHub owner.
2. In Securo, open the plugin catalog, find **AI Transaction Suggestions** and install it (workspace owners/managers only, since it has code).
3. Open **Transaction suggestions** in the sidebar (under *Analysis*), or the plugin's page from the catalog.
4. Go to **Settings** in the plugin page and pick which agent should analyze your transactions (or leave it on your default agent) and tune what it may suggest.

### Testing locally before publishing

```bash
# 1. Build a local catalog that includes this folder
git clone https://github.com/securo-finance/plugins securo-plugins
python3 securo-plugins/build_index.py local path/to/securo-transaction-suggestions --out site
python3 -m http.server 8787 --bind 127.0.0.1 --directory site

# 2. Start Securo with plugins + runner (see the docs)
PLUGINS_ENABLED=true
PLUGINS_INDEX_URL=http://host.docker.internal:8787/v1/index.json
PLUGINS_RUNNER_URL=http://plugins-runner:8090
COMPOSE_PROFILES=plugins,agents
```

The plugin's runtime uses only the Python standard library (`runtime.lockfile` is omitted on purpose).

## Using it

- **Analyze transactions** asks the selected agent to review up to 25 recent transactions you have not decided on yet. Uncategorized transactions come first. Suggestions appear under **Pending**.
- **Accept** applies the change to the transaction. **Change…** lets you pick another category or payee, or edit the text, before accepting. If the transaction's value was changed since the suggestion was made, nothing is overwritten: the card shows the new value and you decide again. **Decline** leaves the transaction untouched.
- **Feedback** is optional and stored with every decision. Declining something with "this payee is already right" or correcting a category teaches the next run; declined transaction/field pairs are not suggested again automatically.
- **History** shows every accepted and declined suggestion with your feedback, and reminds you that it is used for future analyses.
- **Settings** are stored per workspace:
  - AI agent (your own agents on a self-hosted instance; the workspace assistant on a managed instance)
  - transactions per run (1–25), look-back days, minimum confidence
  - whether to also review already-categorized transactions
  - which fields the AI may suggest
  - free-text instructions for the AI (for example naming conventions for payees)
  - how long the AI may take per analysis, in seconds (10–600), for slow providers
  - **Automatic analysis schedule** (below)

### Automatic analysis

Install the plugin's optional *Scheduled analysis* connection (plugin page → Connections). It runs on the plugin runner, uses the same settings and feedback as manual analysis, and never applies changes on its own. The schedule itself lives in the plugin's **Settings** tab and is evaluated in the **workspace timezone**:

- **Enabled** turns automatic analyses on or off.
- **Cron expression** — five fields, standard cron syntax: `minute hour day-of-month month weekday`. Supports `*`, lists (`1,15`), ranges (`9-17`), steps (`*/15`, `5/20`), month names (`JAN`–`DEC`) and weekday names (`SUN`–`SAT`, with `0` and `7` both Sunday). When both day-of-month and weekday are restricted, a day matches if either matches. Macros (`@daily`), `L`/`W`/`#` and 6-field expressions are rejected. Examples: `0 2 * * *` every day at 02:00, `30 8 * * 1-5` at 08:30 on weekdays. Leave it empty to rely on the processing window alone.
- **Processing window** (optional) — a start and end time (`HH:MM`). Start is included, end is excluded. If the end is earlier than the start, the window runs overnight (for example `22:00` to `06:00`). Start and end must differ.

How cron and the window interact:

| Cron | Window | Behavior |
| --- | --- | --- |
| set | off | Each cron time runs **one** analysis batch. |
| set | set | A cron time **inside** the window starts a cycle that runs batch after batch, back to back, until no eligible transactions are left or the window closes. Cron times outside the window are skipped (not deferred). Cron times during an active cycle are coalesced. |
| empty | set | While the window is open the plugin keeps analyzing batches until nothing is eligible; if new transactions arrive later in the same window, the 15-minute heartbeat picks them up. Outside the window nothing runs. |

A routine call has a time budget of about 8 minutes. If the window is still open and eligible transactions remain when the budget ends, the plugin saves its progress and asks Securo to wake it on the next minute. Saving a schedule takes effect from that moment: past occurrences are never replayed, and disabling it stops an active cycle.

Manual analysis (the **Analyze transactions** button and Securo's **Run now** on the routine) always runs immediately, ignores cron and the window, and processes one batch. It does not consume a cron slot.

Progress is tracked so loops never spin on the same transactions: after a successful AI answer, every transaction/field pair in the batch that produced no suggestion is recorded as *reviewed* under the current values and review settings. Repeated batches and calls skip those pairs. Changing the transaction (for example its description or category), editing the AI instructions, the allowed fields, the minimum confidence or the chosen agent makes the affected pairs eligible again. Failed AI calls (rate limits, timeouts, malformed answers) mark nothing and are retried with a backoff (60 s, 5 min, 15 min, then every 30 min) while the window is open; without a window a cron run is retried four times and then waits for the next cron time. A missing AI agent or credentials the AI provider rejects pause the schedule until its next trigger; after the provider refused or the retries ran out, cron times within the next 30 minutes are skipped.

When a request would be too long for Securo, older decisions and less likely payees are left out first, then transactions wait for the next batch. If the AI's answer is cut off, its complete suggestions are kept and the other pairs are asked again. A transaction split across categories gets no category suggestion.

The Settings tab also shows a live preview of the next three runs in the workspace timezone (validated by the read-only `preview_schedule` action), the current scheduler status, the last window cycle summary and any error.

## Permissions and privacy

The manifest declares, and Securo shows before installation:

| Scope | Why |
| --- | --- |
| `ai:write` | Ask one of the workspace's AI agents for a completion |
| `transactions:read`, `transactions:write` | Read transactions to review; apply accepted suggestions |
| `categories:read`, `categories:write` | Use existing categories/groups; create a new category when you accept one |
| `payees:read`, `payees:write` | Use existing payees; create a new payee when you accept one |

The plugin declares **no external hosts** in `network`: its code only talks to your Securo instance. The page bundle runs in a sandboxed iframe with no access to your token, cookies or storage, and asks the host page for each read or action; the host checks every request against the installed manifest and your role.

### What is stored, and where

All data lives in Securo's per-workspace plugin store for this plugin (not in the plugin runner and not on any external server):

- `settings / config` — your options and AI instructions
- `settings / schedule` — when automatic analysis runs: `enabled`, `cron`, `window_enabled`, `window_start`, `window_end`
- `schedule / state` — runtime state written by the routine and shown read-only in the Settings tab: phase (`disabled`, `idle`, `in_window`, `retry`, `config_error`), next run, active cycle and last cycle summary, last error, timezone
- `suggestions / sug_…` — one document per suggestion: transaction snapshot, current and proposed values, confidence, reason, status (`pending`, `accepted`, `declined`), your feedback and timestamps
- `runs / run_…` — one document per analysis run (scanned/suggested counts, agent name, status, error)
- `reviewed / YYYY-MM:<transaction_id>` — which fields of a transaction the AI already looked at under the current values and review settings without suggesting a change (hashed signatures, so loops and repeated runs do not ask again)

Old decided suggestions are pruned automatically once the collection grows large, the newest 200 run documents are kept, and reviewed-progress records older than the look-back window are dropped. Removing the plugin deletes its stored records unless you tick **Keep the plugin's saved data** in the removal dialog (kept records are found again if you reinstall it). Workspace backups include the plugin's records.

## Development

```bash
# UI bundle (stdlib Node, no dependencies): concatenates the bridge SDK and the app
node ui/build.mjs
# -> ui/dist/index.js and ui/dist/index.css (committed; Securo serves these from the release commit)

# Plugin logic tests (standard library unittest; no server needed)
python3 -m unittest discover -s tests -v

# Page tests against the built bundle (Node's own test runner, no dependencies)
node --test tests/test_page.mjs
```

- `suggestions/plugin.py` — the runner entrypoint (`action` and `routine` methods), analysis/decision logic, reviewed-progress tracking and the scheduler
- `suggestions/schedule.py` — cron parser, processing windows (including overnight and DST handling), schedule validation and preview
- `ui/src/app.js`, `ui/src/styles.css` — the page (vanilla JS/CSS, themed with the host's CSS variables, English and German)
- `ui/vendor/securo-plugin-sdk.js` — the bridge client, copied from Securo's `packages/plugin-sdk`
- `tests/test_plugin.py` — unit tests with an in-memory fake Securo API
- `tests/test_schedule.py` — cron, window and schedule-document tests
- `tests/test_scheduler.py` — runtime tests for looping, retries, overnights, budget continuation and reviewed progress
- `tests/test_robustness.py` — failed and cut-off runs, size limits, split transactions and edits made in the meantime
- `tests/test_page.mjs` — the built page against a fake host

## License

[AGPL-3.0-only](LICENSE), the same license as Securo. `ui/vendor/securo-plugin-sdk.js` is copied from Securo's `packages/plugin-sdk` and stays under Securo's AGPL-3.0 license.
