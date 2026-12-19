"""AI transaction suggestions for Securo.

Runs in Securo's plugin runner with the standard library only. Securo hands
it `context.securo` (the backend API URL, the workspace id, timezone and a
short-lived token with this manifest's scopes); everything else goes through
that token and the plugin's own workspace store:

- `action(params, context)` serves the plugin page: `analyze`, `apply`, `decline`
- `routine(params, context)` runs the optional daily analysis

Store collections (all inside Securo's per-workspace plugin store):
- `settings` / `config`: the person's options and guidance for the AI
- `suggestions` / `<id>`: one document per suggestion, with its decision and feedback
- `runs` / `<id>`: one document per analysis run (what happened, when, how many)

Feedback is stored with every decision and the most relevant past decisions
are sent to the AI with each analysis, so declined ideas are not repeated
blindly and corrections teach the next run.
"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone

SETTINGS_COLLECTION = "settings"
SUGGESTIONS_COLLECTION = "suggestions"
RUNS_COLLECTION = "runs"
SETTINGS_KEY = "config"

FIELDS = ("category", "payee", "description", "notes")
DEFAULT_SETTINGS = {
    "agent_id": None,
    "max_transactions": 12,
    "lookback_days": 60,
    "min_confidence": 60,
    "include_categorized": True,
    "fields": list(FIELDS),
    "guidance": "",
    "ai_timeout_seconds": 45,
}
MAX_BATCH = 25
PAYEE_PROMPT_LIMIT = 120
PAST_DECISIONS_LIMIT = 40
DECLINED_BLOCK_DAYS = 30
PRUNE_KEEP_DECIDED = 300
PRUNE_TRIGGER = 450

SYSTEM_PROMPT = """You are a meticulous personal-finance assistant. You review bank transactions and propose concrete improvements to their category, payee, description or notes.

Reply with JSON only: no prose, no markdown fences.

Rules:
- Use only ids from the lists in the message (transaction_id, category_id, group_id, payee_id). Never invent ids.
- Only suggest a change that is clearly better than the current value. Skip anything speculative or already right; an empty suggestions list is a fine answer.
- category: pick the single best existing category_id, or propose new_category_name together with a group_id when no existing category fits.
- payee: pick an existing payee_id, or give payee_name to create a new one when the payee is missing or clearly wrong. Use the real merchant or person name, not generic words.
- description: turn noisy bank text into a short, recognizable description. Keep it at most 80 characters.
- notes: only add a short note when it carries useful context (e.g. "Split with Ana", "Annual renewal"), at most 140 characters.
- confidence is an integer from 0 to 100. Drop suggestions below the threshold the message states.
- Learn from the past decisions and feedback in the message: do not repeat a declined suggestion unless the transaction clearly changed, and follow corrections the person made.
- Obey the person's instructions for this workspace.

Output exactly this shape:
{"suggestions":[{"transaction_id":"...","field":"category|payee|description|notes","category_id":null,"new_category_name":null,"group_id":null,"payee_id":null,"payee_name":null,"value":null,"confidence":0,"reason":"short reason"}]}
Include only the fields relevant to each suggestion, and only the suggestions worth showing."""


class ApiError(Exception):
    """An HTTP error from Securo's API, with a safe message for the page."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


class SecuroApi:
    """The small client the plugin uses to call Securo's REST API with its token."""

    def __init__(self, context):
        securo = context.securo
        self.base = str(securo.get("api_url") or "").rstrip("/")
        self.token = securo.get("token")
        self.workspace_id = securo.get("workspace_id")
        self.timezone = securo.get("timezone") or "UTC"
        if not self.base or not self.token:
            raise ApiError(0, "Securo did not provide an API token for this plugin call.")

    def request(self, method: str, path: str, *, params=None, body=None, timeout: int = 50):
        # `api_url` already ends in `/api`; paths here are written in full so
        # they read like the API's own routes. Don't double the prefix.
        if self.base.endswith("/api") and path.startswith("/api/"):
            path = path[4:]
        url = self.base + path
        if params:
            clean = {k: v for k, v in params.items() if v is not None}
            if clean:
                url += "?" + urllib.parse.urlencode(clean)
        data = None
        headers = {"Authorization": "Bearer " + str(self.token), "Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read()
                if not raw:
                    return None
                return json.loads(raw.decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = _error_detail(exc)
            raise ApiError(exc.code, detail) from None
        except urllib.error.URLError as exc:
            raise ApiError(0, "Could not reach Securo: " + str(getattr(exc, "reason", exc))[:200]) from None
        except TimeoutError:
            raise ApiError(0, "Securo did not answer in time.") from None


def _error_detail(exc: "urllib.error.HTTPError") -> str:
    try:
        raw = exc.read().decode("utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        raw = ""
    try:
        parsed = json.loads(raw)
        detail = parsed.get("detail") if isinstance(parsed, dict) else None
        if isinstance(detail, dict):
            return str(detail.get("message") or detail.get("code") or detail)[:500]
        if isinstance(detail, str):
            return detail[:500]
        if isinstance(detail, list) and detail:
            first = detail[0]
            if isinstance(first, dict):
                return str(first.get("msg") or first)[:500]
    except ValueError:
        pass
    return (raw or f"Request failed with status {exc.code}").strip()[:500]


# --- store helpers ---------------------------------------------------------------


def _store_path(collection: str, key: str | None = None) -> str:
    path = "/plugin-store/" + urllib.parse.quote(collection, safe="")
    if key is not None:
        path += "/" + urllib.parse.quote(key, safe="")
    return path


def store_get(api: SecuroApi, collection: str, key: str):
    try:
        return api.request("GET", _store_path(collection, key))
    except ApiError as exc:
        if exc.status == 404:
            return None
        raise


def store_list(api: SecuroApi, collection: str, *, prefix: str | None = None, limit: int = 500) -> list:
    data = api.request(
        "GET", _store_path(collection), params={"prefix": prefix, "limit": min(limit, 500)}
    )
    return data if isinstance(data, list) else []


def store_put(api: SecuroApi, collection: str, key: str, data, expected_version: int | None = None) -> dict:
    body = {"data": data}
    if expected_version is not None:
        body["expected_version"] = expected_version
    return api.request("PUT", _store_path(collection, key), body=body)


def store_delete(api: SecuroApi, collection: str, key: str, expected_version: int | None = None) -> None:
    params = {"expected_version": expected_version} if expected_version is not None else None
    try:
        api.request("DELETE", _store_path(collection, key), params=params)
    except ApiError as exc:
        if exc.status != 404:
            raise


# --- small helpers ---------------------------------------------------------------


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _now_iso() -> str:
    return _now().strftime("%Y-%m-%dT%H:%M:%SZ")


def _local_today(api: SecuroApi):
    try:
        from zoneinfo import ZoneInfo

        return datetime.now(ZoneInfo(api.timezone)).date()
    except Exception:  # noqa: BLE001 - missing tzdata or invalid name: UTC is fine
        return datetime.now(timezone.utc).date()


def _clean_text(value, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.split()).strip()[:limit]


def _clean_multiline(value, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    return value.replace("\x00", "").strip()[:limit]


def _new_key(prefix: str) -> str:
    stamp = _now().strftime("%Y%m%dT%H%M%S")
    return f"{prefix}_{stamp}_{uuid.uuid4().hex[:8]}"


def _clamp_int(value, default: int, low: int, high: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


def load_settings(api: SecuroApi) -> tuple[dict, int | None]:
    record = store_get(api, SETTINGS_COLLECTION, SETTINGS_KEY)
    raw = record.get("data") if record and isinstance(record.get("data"), dict) else {}
    settings = dict(DEFAULT_SETTINGS)
    if raw.get("agent_id"):
        settings["agent_id"] = str(raw["agent_id"])
    settings["max_transactions"] = _clamp_int(raw.get("max_transactions"), 12, 1, MAX_BATCH)
    settings["lookback_days"] = _clamp_int(raw.get("lookback_days"), 60, 1, 365)
    settings["min_confidence"] = _clamp_int(raw.get("min_confidence"), 60, 0, 100)
    settings["include_categorized"] = bool(raw.get("include_categorized", True))
    fields = raw.get("fields")
    if isinstance(fields, list):
        picked = [f for f in FIELDS if f in fields]
        if picked:
            settings["fields"] = picked
    settings["guidance"] = _clean_multiline(raw.get("guidance"), 2000)
    # Seconds one AI completion may take; Securo clamps it the same way.
    settings["ai_timeout_seconds"] = _clamp_int(raw.get("ai_timeout_seconds"), 45, 10, 600)
    version = record.get("version") if record else None
    return settings, version


def _parse_ai_json(text: str):
    if not isinstance(text, str):
        return None
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        return json.loads(cleaned)
    except ValueError:
        pass
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end > start:
        try:
            return json.loads(cleaned[start : end + 1])
        except ValueError:
            return None
    return None


# --- context lists for the prompt -----------------------------------------------------


def _visible_categories(groups_raw):
    """Groups, groups by id and categories by id from `/api/category-groups`."""
    groups = {}
    categories = {}
    for group in groups_raw or []:
        if not isinstance(group, dict) or not group.get("id"):
            continue
        hidden_group = bool(group.get("is_hidden"))
        gid = group["id"]
        groups[gid] = {"id": gid, "name": group.get("name") or "?", "is_hidden": hidden_group}
        for cat in group.get("categories") or []:
            if not isinstance(cat, dict) or not cat.get("id"):
                continue
            cid = cat["id"]
            categories[cid] = {
                "id": cid,
                "name": cat.get("name") or "?",
                "group_id": cat.get("group_id") or gid,
                "group_name": group.get("name") if not hidden_group else "",
                "is_hidden": bool(cat.get("is_hidden")),
                "is_ignored": bool(cat.get("is_ignored")),
                "treat_as_transfer": bool(cat.get("treat_as_transfer")),
                "is_income": bool(cat.get("is_income")),
                "hidden_group": hidden_group,
            }
    return groups, categories


def _assignable_categories(categories) -> list:
    """Categories the AI may pick: visible, not ignored and not transfer categories."""
    out = []
    for cat in categories.values():
        if cat["is_hidden"] or cat["is_ignored"] or cat["treat_as_transfer"] or cat["hidden_group"]:
            continue
        out.append(cat)
    out.sort(key=lambda c: ((c["group_name"] or "").casefold(), c["name"].casefold()))
    return out


def _payee_index(payees):
    by_id = {}
    by_name = {}
    for payee in payees or []:
        if not isinstance(payee, dict) or not payee.get("id") or not payee.get("name"):
            continue
        item = {
            "id": payee["id"],
            "name": str(payee["name"]),
            "is_favorite": bool(payee.get("is_favorite")),
            "source": payee.get("source") or "manual",
        }
        by_id[item["id"]] = item
        by_name.setdefault(item["name"].casefold(), item)
    return by_id, by_name


def _words(*texts) -> set:
    found = set()
    for text in texts:
        for word in re.split(r"[^0-9A-Za-zÀ-ÿ]+", str(text or "").casefold()):
            if len(word) >= 4:
                found.add(word)
    return found


def _payees_for_prompt(by_id, candidates) -> list:
    if len(by_id) <= PAYEE_PROMPT_LIMIT:
        return sorted(by_id.values(), key=lambda p: p["name"].casefold())
    haystack = " ".join(
        (
            str(tx.get("description") or "")
            + " "
            + str(tx.get("payee_name") or "")
            + " "
            + str(tx.get("payee") or "")
        )
        for tx in candidates
    ).casefold()

    def score(payee):
        name = payee["name"].casefold()
        hit = 2 if len(name) >= 3 and name in haystack else 0
        return (-(hit + (1 if payee["is_favorite"] else 0) + (1 if payee["source"] == "manual" else 0)), name)

    return sorted(by_id.values(), key=score)[:PAYEE_PROMPT_LIMIT]


def _current_payee_label(tx) -> str:
    return str(tx.get("payee_name") or tx.get("payee") or "").strip()


def _current_value(tx, field, categories, groups) -> dict:
    if field == "category":
        cid = tx.get("category_id")
        cat = categories.get(cid) if cid else None
        nested = tx.get("category") if isinstance(tx.get("category"), dict) else None
        name = (cat or {}).get("name") or (nested or {}).get("name")
        gid = (cat or {}).get("group_id") or (nested or {}).get("group_id")
        group = groups.get(gid) if gid else None
        return {
            "kind": "existing" if cid else "none",
            "category_id": cid,
            "category_name": name,
            "group_id": gid,
            "group_name": (cat or {}).get("group_name") or (group or {}).get("name"),
        }
    if field == "payee":
        pid = tx.get("payee_id")
        label = _current_payee_label(tx)
        return {"kind": "existing" if pid else "none", "payee_id": pid, "payee_name": label or None}
    if field == "description":
        return {"value": tx.get("description") or ""}
    if field == "notes":
        return {"value": tx.get("notes") or ""}
    return {}


def _proposed_value(item, field, tx, categories, groups, payees_by_id, payees_by_name):
    if field == "category":
        cid = str(item.get("category_id") or "").strip()
        if cid and cid != "null":
            cat = categories.get(cid)
            if not cat:
                return None
            group = groups.get(cat.get("group_id")) if cat.get("group_id") else None
            return {
                "kind": "existing",
                "category_id": cid,
                "category_name": cat["name"],
                "group_id": cat.get("group_id"),
                "group_name": (group or {}).get("name") or cat.get("group_name"),
            }
        name = _clean_text(item.get("new_category_name"), 100)
        if not name:
            return None
        gid = str(item.get("group_id") or "").strip()
        if gid in ("", "null"):
            gid = None
        if gid and gid not in groups:
            return None
        for cat in categories.values():
            if cat["name"].casefold() == name.casefold() and (gid is None or cat.get("group_id") == gid):
                group = groups.get(cat.get("group_id")) if cat.get("group_id") else None
                return {
                    "kind": "existing",
                    "category_id": cat["id"],
                    "category_name": cat["name"],
                    "group_id": cat.get("group_id"),
                    "group_name": (group or {}).get("name") or cat.get("group_name"),
                }
        group = groups.get(gid) if gid else None
        return {"kind": "new", "name": name, "group_id": gid, "group_name": (group or {}).get("name")}
    if field == "payee":
        pid = str(item.get("payee_id") or "").strip()
        if pid and pid != "null":
            payee = payees_by_id.get(pid)
            if not payee:
                return None
            return {"kind": "existing", "payee_id": pid, "payee_name": payee["name"]}
        name = _clean_text(item.get("payee_name"), 255)
        if not name:
            return None
        existing = payees_by_name.get(name.casefold())
        if existing:
            return {"kind": "existing", "payee_id": existing["id"], "payee_name": existing["name"]}
        return {"kind": "new", "payee_name": name}
    if field == "description":
        value = _clean_text(item.get("value"), 500)
        return {"value": value} if value else None
    if field == "notes":
        value = _clean_text(item.get("value"), 1000)
        return {"value": value} if value else None
    return None


def _same_value(field, current, proposed) -> bool:
    if field == "category":
        if proposed.get("kind") == "existing":
            return current.get("category_id") == proposed.get("category_id")
        return False
    if field == "payee":
        if proposed.get("kind") == "existing":
            return current.get("payee_id") == proposed.get("payee_id")
        return _current_payee_label({"payee_name": current.get("payee_name")}).casefold() == str(
            proposed.get("payee_name") or ""
        ).casefold()
    return str(current.get("value") or "").strip() == str(proposed.get("value") or "").strip()


def _display_value(suggestion: dict) -> str:
    field = suggestion.get("field")
    proposed = suggestion.get("proposed") or {}
    if field == "category":
        if proposed.get("kind") == "new":
            name = proposed.get("name") or "?"
            return f"new category {name}" + (f" ({proposed.get('group_name')})" if proposed.get("group_name") else "")
        name = proposed.get("category_name") or "?"
        return name + (f" ({proposed.get('group_name')})" if proposed.get("group_name") else "")
    if field == "payee":
        return str(proposed.get("payee_name") or "?") + (" (new)" if proposed.get("kind") == "new" else "")
    return str(proposed.get("value") or "")


def _past_decisions(suggestions, candidates) -> list:
    decided = [
        s for s in suggestions
        if isinstance(s, dict) and s.get("status") in ("accepted", "declined") and s.get("decided_at")
    ]
    if not decided:
        return []
    tokens = _words(
        *[str(tx.get("description") or "") + " " + _current_payee_label(tx) for tx in candidates]
    )

    def score(s):
        tx = s.get("transaction") or {}
        text = (str(tx.get("description") or "") + " " + str(tx.get("payee_name") or "") + " " + str(tx.get("payee") or "")).casefold()
        overlap = sum(1 for word in tokens if word in text)
        return (-overlap, -_timestamp(s.get("decided_at")))

    picked = sorted(decided, key=score)[:PAST_DECISIONS_LIMIT]
    picked.sort(key=lambda s: _timestamp(s.get("decided_at")))
    return picked


def _timestamp(value) -> float:
    if not isinstance(value, str):
        return 0.0
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return 0.0


def _past_decisions_text(decisions: list) -> str:
    lines = []
    for s in decisions:
        tx = s.get("transaction") or {}
        label = str(tx.get("description") or "?")[:80]
        payee = _current_payee_label(tx)
        if payee:
            label += f" (payee: {payee[:60]})"
        field = s.get("field") or "?"
        verdict = "accepted" if s.get("status") == "accepted" else "declined"
        line = f'- "{label}" | {field} -> "{_display_value(s)[:100]}" | {verdict}'
        feedback = _clean_multiline(s.get("feedback"), 240)
        if feedback:
            line += f' | person wrote: "{feedback}"'
        lines.append(line)
    return "\n".join(lines) if lines else "(none yet)"


def _build_prompt(api: SecuroApi, settings: dict, candidates: list, categories, groups, payees, past, today) -> str:
    assignable = _assignable_categories(categories)
    visible_groups = sorted((g for g in groups.values() if not g.get("is_hidden")), key=lambda g: g["name"].casefold())
    payee_list = _payees_for_prompt({p["id"]: p for p in payees}, candidates)

    cat_lines = "\n".join(
        f"- {c['id']} | {c['name']} | group: {(c['group_name'] or '-')}{' (income)' if c['is_income'] else ''}"
        for c in assignable
    ) or "(no categories yet)"
    group_lines = "\n".join(f"- {g['id']} | {g['name']}" for g in visible_groups) or "(no groups yet)"
    payee_lines = "\n".join(f"- {p['id']} | {p['name']}" for p in payee_list) or "(no payees yet)"

    tx_lines = []
    for tx in candidates:
        current = tx.get("category_id")
        cat = categories.get(current) if current else None
        nested = tx.get("category") if isinstance(tx.get("category"), dict) else None
        cat_name = (cat or {}).get("name") or (nested or {}).get("name") or "-"
        gid = (cat or {}).get("group_id") or (nested or {}).get("group_id")
        group = groups.get(gid) if gid else None
        group_name = (group or {}).get("name") or "-"
        payee_label = _current_payee_label(tx) or "-"
        linked = " [linked]" if tx.get("payee_id") else (" [text only]" if payee_label != "-" else "")
        notes = _clean_text(tx.get("notes"), 200) or "-"
        tx_lines.append(
            f"- {tx['id']} | {tx.get('date')} | {tx.get('amount')} {tx.get('currency')} | {tx.get('type')}"
            f' | "{_clean_text(tx.get("description"), 200)}" | payee: {payee_label}{linked}'
            f" | category: {cat_name} / {group_name} | notes: {notes}"
        )

    guidance = settings.get("guidance") or ""
    return (
        f"Today is {today.isoformat()}. Minimum confidence: {settings['min_confidence']}.\n"
        f"Allowed fields: {', '.join(settings['fields'])}.\n\n"
        f"## Categories (id | name | group)\n{cat_lines}\n\n"
        f"## Category groups (id | name)\n{group_lines}\n\n"
        f"## Existing payees (id | name)\n{payee_lines}\n\n"
        f"## Past decisions and feedback (newest last; learn from these)\n{_past_decisions_text(past)}\n\n"
        f"## Person's instructions\n{guidance or '(none)'}\n\n"
        f"## Transactions to review (id | date | amount | type | description | payee | category / group | notes)\n"
        + "\n".join(tx_lines)
        + "\n\nSuggest improvements for these transactions as JSON."
    )


def _transactions_summary(tx) -> dict:
    cat = tx.get("category") if isinstance(tx.get("category"), dict) else {}
    return {
        "description": tx.get("description") or "",
        "payee_id": tx.get("payee_id"),
        "payee_name": _current_payee_label(tx) or None,
        "payee": tx.get("payee"),
        "amount": tx.get("amount"),
        "currency": tx.get("currency"),
        "date": tx.get("date"),
        "type": tx.get("type"),
        "category_id": tx.get("category_id"),
        "category_name": cat.get("name"),
        "notes": tx.get("notes") or "",
    }


def _prune(api: SecuroApi, records: list) -> list:
    """Drop the oldest decided suggestions once the collection gets large."""
    if len(records) < PRUNE_TRIGGER:
        return records
    decided = [r for r in records if isinstance(r.get("data"), dict) and r["data"].get("status") != "pending"]
    decided.sort(key=lambda r: _timestamp(r["data"].get("decided_at")))
    remove_count = max(0, len(decided) - PRUNE_KEEP_DECIDED)
    removed = set()
    for record in decided[:remove_count]:
        try:
            store_delete(api, SUGGESTIONS_COLLECTION, record["key"])
        except ApiError:
            continue
        removed.add(record["key"])
    return [r for r in records if r.get("key") not in removed]


# --- analysis --------------------------------------------------------------------


def _record_run(api: SecuroApi, run: dict) -> dict:
    try:
        saved = store_put(api, RUNS_COLLECTION, run["id"], run)
        return saved.get("data") if isinstance(saved, dict) else run
    except ApiError:
        return run


def analyze(api: SecuroApi, context, *, trigger: str) -> dict:
    """Review recent transactions with the workspace's AI agent and store suggestions."""
    run_id = _new_key("run")
    started = _now_iso()
    run = {
        "id": run_id,
        "started_at": started,
        "finished_at": None,
        "status": "running",
        "trigger": trigger,
        "scanned": 0,
        "suggested": 0,
        "agent_name": None,
        "error": None,
    }
    try:
        settings, _ = load_settings(api)
        today = _local_today(api)
        since = (today - timedelta(days=settings["lookback_days"])).isoformat()
        params = {
            "limit": 100,
            "from": since,
            "exclude_ignored": "true",
            "exclude_transfers": "true",
        }
        if not settings["include_categorized"]:
            params["uncategorized"] = "true"
        page = api.request("GET", "/api/transactions", params=params)
        items = page.get("items") if isinstance(page, dict) else []

        suggestion_records = store_list(api, SUGGESTIONS_COLLECTION, limit=500)
        suggestions = [r["data"] for r in suggestion_records if isinstance(r.get("data"), dict)]
        seen_pairs = set()
        for s in suggestions:
            if s.get("transaction_id") and s.get("field"):
                seen_pairs.add((s.get("transaction_id"), s.get("field")))

        candidates = []
        for tx in items or []:
            if not isinstance(tx, dict) or not tx.get("id"):
                continue
            if tx.get("splits"):
                continue
            if tx.get("transfer_pair_id"):
                continue
            open_fields = [f for f in settings["fields"] if (tx["id"], f) not in seen_pairs]
            if not open_fields:
                continue
            candidates.append(tx)
        # Uncategorized transactions first, newest first within each group.
        candidates.sort(key=lambda tx: (tx.get("category_id") is not None,))
        candidates = candidates[: settings["max_transactions"]]
        run["scanned"] = len(candidates)
        if not candidates:
            run.update({"status": "done", "finished_at": _now_iso()})
            return _record_run(api, run)

        groups_raw = api.request("GET", "/api/category-groups")
        groups, categories = _visible_categories(groups_raw)
        payees_raw = api.request("GET", "/api/payees")
        payees_by_id, payees_by_name = _payee_index(payees_raw)
        past = _past_decisions(suggestions, candidates)

        prompt = _build_prompt(
            api, settings, candidates, categories, groups, list(payees_by_id.values()), past, today
        )
        ai_timeout = settings["ai_timeout_seconds"]
        body = {
            "prompt": prompt,
            "system": SYSTEM_PROMPT,
            "temperature": 0.1,
            "timeout_seconds": ai_timeout,
        }
        if settings.get("agent_id"):
            body["agent_id"] = settings["agent_id"]
        try:
            answer = api.request("POST", "/api/plugin-ai/complete", body=body, timeout=ai_timeout + 10)
        except ApiError as exc:
            if exc.status == 409:
                raise ValueError(
                    "No AI agent is available. Create an agent with an AI provider in Securo first, "
                    "then pick it in this plugin's settings."
                ) from None
            raise ValueError(exc.message) from None

        text = answer.get("text") if isinstance(answer, dict) else ""
        run["agent_name"] = answer.get("agent_name") if isinstance(answer, dict) else None
        parsed = _parse_ai_json(text if isinstance(text, str) else "")
        if not isinstance(parsed, dict) or not isinstance(parsed.get("suggestions"), list):
            raise ValueError("The AI didn't answer with the JSON list of suggestions. Try again or pick another agent.")

        tx_by_id = {tx["id"]: tx for tx in candidates}
        by_pair = {}
        for item in parsed["suggestions"]:
            if not isinstance(item, dict):
                continue
            tx_id = str(item.get("transaction_id") or "").strip()
            field = str(item.get("field") or "").strip()
            tx = tx_by_id.get(tx_id)
            if tx is None or field not in settings["fields"] or (tx_id, field) in seen_pairs:
                continue
            confidence = item.get("confidence")
            if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
                confidence = 0
            confidence = max(0, min(100, int(round(confidence))))
            if confidence < settings["min_confidence"]:
                continue
            current = _current_value(tx, field, categories, groups)
            proposed = _proposed_value(item, field, tx, categories, groups, payees_by_id, payees_by_name)
            if proposed is None or _same_value(field, current, proposed):
                continue
            normalized = {
                "field": field,
                "confidence": confidence,
                "reason": _clean_text(item.get("reason"), 400),
                "current": current,
                "proposed": proposed,
            }
            key = (tx_id, field)
            if key not in by_pair or confidence > by_pair[key][0]["confidence"]:
                by_pair[key] = (normalized, tx)

        now = _now_iso()
        created = 0
        for (tx_id, field), (normalized, tx) in by_pair.items():
            suggestion_id = _new_key("sug")
            doc = {
                "id": suggestion_id,
                "transaction_id": tx_id,
                "field": field,
                "transaction": _transactions_summary(tx),
                "current": normalized["current"],
                "proposed": normalized["proposed"],
                "confidence": normalized["confidence"],
                "reason": normalized["reason"],
                "status": "pending",
                "created_at": now,
                "decided_at": None,
                "feedback": "",
                "run_id": run_id,
            }
            store_put(api, SUGGESTIONS_COLLECTION, suggestion_id, doc)
            created += 1
        run.update({"status": "done", "finished_at": _now_iso(), "suggested": created})
        saved_run = _record_run(api, run)
        if suggestion_records:
            _prune(api, suggestion_records)
        return saved_run
    except Exception as exc:  # noqa: BLE001 - recorded, then told to the person
        message = str(exc)[:500] or "The analysis failed."
        run.update({"status": "failed", "finished_at": _now_iso(), "error": message})
        _record_run(api, run)
        if isinstance(exc, ValueError):
            raise
        raise ValueError(message) from None


# --- deciding a suggestion ----------------------------------------------------------


def _resolve_category_choice(api: SecuroApi, tx_id: str, final: dict) -> dict:
    groups_raw = api.request("GET", "/api/category-groups")
    groups, categories = _visible_categories(groups_raw)
    kind = final.get("kind")
    if kind == "existing":
        cid = final.get("category_id")
        cat = categories.get(cid)
        if not cat:
            raise ValueError("That category no longer exists. Refresh and pick another one.")
        group = groups.get(cat.get("group_id")) if cat.get("group_id") else None
        api.request(
            "PATCH", "/api/transactions/" + urllib.parse.quote(tx_id, safe=""), body={"category_id": cid}
        )
        return {
            "kind": "existing",
            "category_id": cid,
            "category_name": cat["name"],
            "group_id": cat.get("group_id"),
            "group_name": (group or {}).get("name") or cat.get("group_name"),
        }
    if kind == "new":
        name = _clean_text(final.get("name") or final.get("category_name"), 100)
        if not name:
            raise ValueError("A new category needs a name.")
        gid = final.get("group_id") or None
        if gid and gid not in groups:
            raise ValueError("That category group no longer exists. Refresh and pick another one.")
        found = None
        for cat in categories.values():
            if cat["name"].casefold() == name.casefold() and (gid is None or cat.get("group_id") == gid):
                found = cat
                break
        if found is None:
            body = {"name": name}
            if gid:
                body["group_id"] = gid
            created = api.request("POST", "/api/categories", body=body)
            cat = {
                "id": created["id"],
                "name": created.get("name") or name,
                "group_id": created.get("group_id"),
            }
        else:
            cat = found
        group = groups.get(cat.get("group_id")) if cat.get("group_id") else None
        api.request(
            "PATCH",
            "/api/transactions/" + urllib.parse.quote(tx_id, safe=""),
            body={"category_id": cat["id"]},
        )
        return {
            "kind": "existing",
            "category_id": cat["id"],
            "category_name": cat["name"],
            "group_id": cat.get("group_id"),
            "group_name": (group or {}).get("name") or (cat.get("group_name") if isinstance(cat, dict) else None),
        }
    raise ValueError("Pick a category to apply.")


def _resolve_payee_choice(api: SecuroApi, tx_id: str, final: dict) -> dict:
    payees_raw = api.request("GET", "/api/payees")
    by_id, by_name = _payee_index(payees_raw)
    kind = final.get("kind")
    if kind == "existing":
        pid = final.get("payee_id")
        payee = by_id.get(pid)
        if not payee:
            raise ValueError("That payee no longer exists. Refresh and pick another one.")
        pid, name = payee["id"], payee["name"]
    elif kind == "new":
        name = _clean_text(final.get("payee_name") or final.get("name"), 255)
        if not name:
            raise ValueError("A new payee needs a name.")
        existing = by_name.get(name.casefold())
        if existing:
            pid, name = existing["id"], existing["name"]
        else:
            created = api.request("POST", "/api/payees", body={"name": name})
            pid, name = created["id"], created.get("name") or name
    else:
        raise ValueError("Pick a payee to apply.")
    api.request("PATCH", "/api/transactions/" + urllib.parse.quote(tx_id, safe=""), body={"payee_id": pid})
    return {"kind": "existing", "payee_id": pid, "payee_name": name}


def apply_suggestion(api: SecuroApi, args: dict) -> dict:
    suggestion_id = args.get("suggestion_id")
    if not isinstance(suggestion_id, str) or not suggestion_id:
        raise ValueError("suggestion_id is required")
    record = store_get(api, SUGGESTIONS_COLLECTION, suggestion_id)
    if not record or not isinstance(record.get("data"), dict):
        raise ValueError("Suggestion not found. It may have been removed.")
    suggestion = dict(record["data"])
    if suggestion.get("status") != "pending":
        raise ValueError("This suggestion has already been decided.")
    field = suggestion.get("field")
    tx_id = suggestion.get("transaction_id")
    if not isinstance(tx_id, str) or not tx_id:
        raise ValueError("This suggestion has no transaction.")
    override = args.get("proposed")
    final = override if isinstance(override, dict) else suggestion.get("proposed")
    if not isinstance(final, dict):
        raise ValueError("The suggestion has no proposed value.")

    if field == "category":
        applied = _resolve_category_choice(api, tx_id, final)
    elif field == "payee":
        applied = _resolve_payee_choice(api, tx_id, final)
    elif field == "description":
        value = _clean_text(final.get("value"), 500)
        if not value:
            raise ValueError("A description can't be empty.")
        api.request(
            "PATCH", "/api/transactions/" + urllib.parse.quote(tx_id, safe=""), body={"description": value}
        )
        applied = {"value": value}
    elif field == "notes":
        value = _clean_text(final.get("value"), 1000)
        if not value:
            raise ValueError("A note can't be empty.")
        api.request("PATCH", "/api/transactions/" + urllib.parse.quote(tx_id, safe=""), body={"notes": value})
        applied = {"value": value}
    else:
        raise ValueError("Unsupported suggestion field.")

    suggestion.update(
        {
            "status": "accepted",
            "proposed": applied,
            "feedback": _clean_multiline(args.get("feedback"), 1000),
            "decided_at": _now_iso(),
            "applied": True,
        }
    )
    saved = store_put(api, SUGGESTIONS_COLLECTION, suggestion_id, suggestion)
    return {"ok": True, "suggestion": saved.get("data") if isinstance(saved, dict) else suggestion}


def decline_suggestion(api: SecuroApi, args: dict) -> dict:
    suggestion_id = args.get("suggestion_id")
    if not isinstance(suggestion_id, str) or not suggestion_id:
        raise ValueError("suggestion_id is required")
    record = store_get(api, SUGGESTIONS_COLLECTION, suggestion_id)
    if not record or not isinstance(record.get("data"), dict):
        raise ValueError("Suggestion not found. It may have been removed.")
    suggestion = dict(record["data"])
    if suggestion.get("status") != "pending":
        raise ValueError("This suggestion has already been decided.")
    suggestion.update(
        {
            "status": "declined",
            "feedback": _clean_multiline(args.get("feedback"), 1000),
            "decided_at": _now_iso(),
            "applied": False,
        }
    )
    saved = store_put(api, SUGGESTIONS_COLLECTION, suggestion_id, suggestion)
    return {"ok": True, "suggestion": saved.get("data") if isinstance(saved, dict) else suggestion}


# --- the plugin entrypoint ----------------------------------------------------------


class Plugin:
    def action(self, params, context):
        name = params.get("name")
        args = params.get("args") if isinstance(params.get("args"), dict) else {}
        api = SecuroApi(context)
        if name == "analyze":
            run = analyze(api, context, trigger="action")
            return {"ok": True, "run": run}
        if name == "apply":
            return apply_suggestion(api, args)
        if name == "decline":
            return decline_suggestion(api, args)
        raise ValueError("Unknown action: " + str(name))

    def routine(self, params, context):
        state = dict(params.get("state") or {})
        if params.get("routine") != "analyze":
            return {"state": state}
        api = SecuroApi(context)
        try:
            run = analyze(api, context, trigger="routine")
        except Exception as exc:  # noqa: BLE001 - the run already holds the details
            raise RuntimeError(str(exc)[:300]) from None
        state.update(
            {
                "last_run_id": run.get("id"),
                "last_run_at": run.get("finished_at") or _now_iso(),
                "last_status": run.get("status"),
                "last_suggested": run.get("suggested", 0),
            }
        )
        return {"state": state}


plugin = Plugin()
