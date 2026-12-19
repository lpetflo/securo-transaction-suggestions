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
- Agents enabled (`AGENTS_ENABLED=true`) with at least one AI agent connected to a provider you configured in Securo. The plugin never uses its own API key or contacts any AI service directly: completions run through your chosen agent and count toward the normal agent usage.

> **Version note:** `min_securo_version` is set to `0.27.0` so the plugin can be tested against a local build. Once the plugin features are in an official release, set it to that release's version. The plugin itself starts at version `0.1.0`.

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
- **Accept** applies the change to the transaction. **Change…** lets you pick another category or payee, or edit the text, before accepting. **Decline** leaves the transaction untouched.
- **Feedback** is optional and stored with every decision. Declining something with "this payee is already right" or correcting a category teaches the next run; declined transaction/field pairs are not suggested again automatically.
- **History** shows every accepted and declined suggestion with your feedback, and reminds you that it is used for future analyses.
- **Settings** are stored per workspace:
  - AI agent (your own agents on a self-hosted instance; the workspace assistant on a managed instance)
  - transactions per run (1–25), look-back days, minimum confidence
  - whether to also review already-categorized transactions
  - which fields the AI may suggest
  - free-text instructions for the AI (for example naming conventions for payees)
  - how long the AI may take per analysis, in seconds (10–600), for slow providers
- **Automatic analysis (optional):** install the plugin's *Scheduled analysis* connection (plugin page → Connections). It runs once a day on the plugin runner, using the same settings and feedback, and stores suggestions for review. It never applies changes on its own.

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
- `suggestions / sug_…` — one document per suggestion: transaction snapshot, current and proposed values, confidence, reason, status (`pending`, `accepted`, `declined`), your feedback and timestamps
- `runs / run_…` — one document per analysis run (scanned/suggested counts, agent name, status, error)

Old decided suggestions are pruned automatically once the collection grows large. Removing the plugin deletes its stored records unless you tick **Keep the plugin's saved data** in the removal dialog (kept records are found again if you reinstall it). Workspace backups include the plugin's records.

## Development

```bash
# UI bundle (stdlib Node, no dependencies): concatenates the bridge SDK and the app
node ui/build.mjs
# -> ui/dist/index.js and ui/dist/index.css (committed; Securo serves these from the release commit)

# Plugin logic tests (standard library unittest; no server needed)
python3 -m unittest discover -s tests -v
```

- `suggestions/plugin.py` — the runner entrypoint (`action` and `routine` methods) and the analysis/decision logic
- `ui/src/app.js`, `ui/src/styles.css` — the page (vanilla JS/CSS, themed with the host's CSS variables, English and German)
- `ui/vendor/securo-plugin-sdk.js` — the bridge client, copied from Securo's `packages/plugin-sdk`
- `tests/test_plugin.py` — unit tests with an in-memory fake Securo API

## License

[AGPL-3.0-only](LICENSE), the same license as Securo. `ui/vendor/securo-plugin-sdk.js` is copied from Securo's `packages/plugin-sdk` and stays under Securo's AGPL-3.0 license.
