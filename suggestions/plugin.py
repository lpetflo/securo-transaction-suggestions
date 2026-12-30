"""AI transaction suggestions for Securo.

Runs in Securo's plugin runner with the standard library only. Securo hands
it `context.securo` (the backend API URL, the workspace id, timezone and a
short-lived token with this manifest's scopes); everything else goes through
that token and the plugin's own workspace store:

- `action(params, context)` serves the plugin page: `analyze`, `apply`,
  `decline` and `preview_schedule`
- `routine(params, context)` runs automatic analyses according to the cron
  expression and processing window stored in `settings / schedule`, looping
  batches inside the window until work runs out, the window closes or its
  time budget ends

Store collections (all inside Securo's per-workspace plugin store):
- `settings` / `config`: the person's options and guidance for the AI
- `settings` / `schedule`: when automatic analysis runs (cron, window)
- `schedule` / `state`: runtime state of the scheduler (read-only for the page)
- `suggestions` / `<id>`: one document per suggestion, with its decision and feedback
- `runs` / `<id>`: one document per analysis run (what happened, when, how many)
- `reviewed` / `YYYY-MM:<transaction_id>`: which fields of a transaction the
  AI already looked at under the current settings without suggesting a change

Feedback is stored with every decision and the most relevant past decisions
are sent to the AI with each analysis, so declined ideas are not repeated
blindly and corrections teach the next run.
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

_schedule_module = None


def _sched():
    """Load the schedule helpers lazily: Accept/Decline don't need them and pay less import time."""
    global _schedule_module
    if _schedule_module is None:
        try:  # imported as part of the `suggestions` package by the runner
            from . import schedule as module
        except ImportError:  # pragma: no cover - loaded as a top-level module in some setups
            import schedule as module
        _schedule_module = module
    return _schedule_module

SETTINGS_COLLECTION = "settings"
SUGGESTIONS_COLLECTION = "suggestions"
RUNS_COLLECTION = "runs"
REVIEWED_COLLECTION = "reviewed"
SCHEDULE_COLLECTION = "schedule"
SETTINGS_KEY = "config"
SCHEDULE_KEY = "schedule"
SCHEDULE_STATE_KEY = "state"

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
RUNS_KEEP = 200
REVIEWED_LIST_LIMIT = 500

#: How long one scheduled routine call may keep processing batches. The
#: manifest timeout is 570 s, leaving the runner time to collect the result.
ROUTINE_BUDGET_SECONDS = 480
#: A window loop starts no further batch with less budget left than this: the
#: AI would be cut off mid-answer. The next call, a minute later, continues.
MIN_BATCH_SECONDS = 60
#: The shortest and longest completion Securo accepts, in seconds.
MIN_AI_TIMEOUT_SECONDS = 10
MAX_AI_TIMEOUT_SECONDS = 600
#: The longest prompt Securo's completion endpoint accepts, in characters.
MAX_PROMPT_CHARS = 48000
#: Async cron slots that passed this recently before activation still fire.
ACTIVATION_GRACE_SECONDS = 120
#: Retry delays after an AI failure inside a window (seconds), last repeated.
RETRY_BACKOFF_SECONDS = (60, 300, 900, 1800)
#: Retries of one cron run without a window; after them it waits for the next trigger.
MAX_SINGLE_RETRIES = len(RETRY_BACKOFF_SECONDS)
#: After giving up on the AI provider, cron times this close are skipped (seconds).
PROVIDER_HOLD_SECONDS = 1800
#: Provider errors that stay until the person fixes the agent's connection.
PERMANENT_AI_ERRORS = ("auth", "not_supported")
#: Heartbeat Securo allows between routine calls without an earlier hint.
HEARTBEAT_SECONDS = 15 * 60
#: Pause before looking for new transactions again inside an open window.
WINDOW_RECHECK_SECONDS = 15 * 60
SCAN_PAGE_SIZE = 100
#: The most records one store list returns.
STORE_LIST_LIMIT = 500
MAX_SCAN_PAGES = 10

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

    def __init__(self, status: int, message: str, retry_after: int | None = None, code: str | None = None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.retry_after = retry_after
        self.code = code

    @property
    def transient(self) -> bool:
        """Whether the same request may work in a moment (unreachable, busy, server error)."""
        return self.status in (0, 408, 425, 429) or self.status >= 500


class AnalyzeConfigError(ValueError):
    """A problem the person has to fix (no AI agent, invalid setup).

    With `hold`, the AI provider was asked and refused: frequent cron times
    are skipped for a while instead of asking it again each time.
    """

    def __init__(self, message: str, hold: bool = False):
        super().__init__(message)
        self.hold = hold


class AnalyzeRetryable(ValueError):
    """A temporary failure worth retrying after `retry_after` seconds."""

    def __init__(self, message: str, retry_after: int | None = None):
        super().__init__(message)
        self.retry_after = retry_after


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
            detail, code = _error_detail(exc)
            retry_after = None
            header = exc.headers.get("Retry-After") if getattr(exc, "headers", None) else None
            if header and str(header).strip().isdigit():
                retry_after = max(1, min(int(str(header).strip()), 3600))
            raise ApiError(exc.code, detail, retry_after=retry_after, code=code) from None
        except urllib.error.URLError as exc:
            raise ApiError(0, "Could not reach Securo: " + str(getattr(exc, "reason", exc))[:200]) from None
        except TimeoutError:
            raise ApiError(0, "Securo did not answer in time.") from None


def _error_detail(exc: "urllib.error.HTTPError") -> tuple[str, str | None]:
    """The error's message, and its code when Securo names one."""
    try:
        raw = exc.read().decode("utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        raw = ""
    try:
        parsed = json.loads(raw)
        detail = parsed.get("detail") if isinstance(parsed, dict) else None
        if isinstance(detail, dict):
            code = detail.get("code")
            message = str(detail.get("message") or code or detail)[:500]
            return message, code if isinstance(code, str) else None
        if isinstance(detail, str):
            return detail[:500], None
        if isinstance(detail, list) and detail:
            first = detail[0]
            if isinstance(first, dict):
                return str(first.get("msg") or first)[:500], None
    except ValueError:
        pass
    return (raw or f"Request failed with status {exc.code}").strip()[:500], None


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


def store_list_all(api: SecuroApi, collection: str, name: str) -> list:
    """Every record of a collection whose keys come from `_new_key(name)`, oldest first.

    One list returns the 500 lowest keys and has no way to ask for the next
    ones. The keys start with their creation time, so a full list is read
    again in narrower time prefixes until each part fits.
    """
    base = name + "_"
    rows = store_list(api, collection, limit=STORE_LIST_LIMIT)
    if len(rows) < STORE_LIST_LIMIT:
        return rows
    low = next((str(r["key"]) for r in rows if str(r.get("key") or "").startswith(base)), base)
    high = base + (_now() + timedelta(days=1)).strftime("%Y%m%dT%H%M%S")
    stamp_end = len(high)

    def narrow(prefix: str) -> list:
        found = []
        # The date and the time are digits, with one "T" between them.
        for char in "T" if len(prefix) == len(base) + 8 else "0123456789":
            child = prefix + char
            if not low[: len(child)] <= child <= high[: len(child)]:
                continue
            part = store_list(api, collection, prefix=child, limit=STORE_LIST_LIMIT)
            found += narrow(child) if len(part) >= STORE_LIST_LIMIT and len(child) < stamp_end else part
        return found

    return narrow(base)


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


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _monotonic() -> float:
    return time.monotonic()


def _now() -> datetime:
    return _utc_now()


def _now_iso() -> str:
    return _now().strftime("%Y-%m-%dT%H:%M:%SZ")


def _iso(moment: datetime | None) -> str | None:
    return _sched().iso_z(moment)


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
    import uuid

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
    settings["ai_timeout_seconds"] = _clamp_int(
        raw.get("ai_timeout_seconds"), 45, MIN_AI_TIMEOUT_SECONDS, MAX_AI_TIMEOUT_SECONDS
    )
    version = record.get("version") if record else None
    return settings, version


def _parse_ai_json(text: str):
    import re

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


def _salvage_suggestions(text) -> list | None:
    """The complete suggestions of an answer that was cut off, or None when it holds no list."""
    import re

    match = re.search(r'"suggestions"\s*:\s*\[', text) if isinstance(text, str) else None
    if match is None:
        return None
    decoder = json.JSONDecoder()
    items = []
    position = match.end()
    while True:
        while position < len(text) and text[position] in " \t\r\n,":
            position += 1
        try:
            item, position = decoder.raw_decode(text, position)
        except ValueError:
            return items
        items.append(item)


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
    import re

    found = set()
    for text in texts:
        for word in re.split(r"[^0-9A-Za-zÀ-ÿ]+", str(text or "").casefold()):
            if len(word) >= 4:
                found.add(word)
    return found


def _payees_for_prompt(by_id, candidates, limit: int = PAYEE_PROMPT_LIMIT) -> list:
    if len(by_id) <= limit:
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

    return sorted(by_id.values(), key=score)[:limit]


def _is_category_split(tx) -> bool:
    """Whether the amount is split across categories: such a row can't take a single one."""
    return bool(tx.get("has_category_lines") or tx.get("category_lines"))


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


def _past_decisions(suggestions, candidates, limit: int = PAST_DECISIONS_LIMIT) -> list:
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

    picked = sorted(decided, key=score)[:limit]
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


def _build_prompt(
    api: SecuroApi, settings: dict, candidates: list, categories, groups, payees, past, today,
    payee_limit: int = PAYEE_PROMPT_LIMIT,
) -> str:
    assignable = _assignable_categories(categories)
    visible_groups = sorted((g for g in groups.values() if not g.get("is_hidden")), key=lambda g: g["name"].casefold())
    payee_list = _payees_for_prompt({p["id"]: p for p in payees}, candidates, payee_limit)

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
        category_label = (
            "split across several categories, don't suggest one" if _is_category_split(tx)
            else f"{cat_name} / {group_name}"
        )
        tx_lines.append(
            f"- {tx['id']} | {tx.get('date')} | {tx.get('amount')} {tx.get('currency')} | {tx.get('type')}"
            f' | "{_clean_text(tx.get("description"), 200)}" | payee: {payee_label}{linked}'
            f" | category: {category_label} | notes: {notes}"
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


def _fit_prompt(
    api: SecuroApi, settings: dict, candidates: list, categories, groups, payees, suggestions, today
) -> tuple[str, int]:
    """A prompt Securo accepts and how many of the candidates it asks about.

    A long one gives up context first (older decisions, then payees that
    match least), and only then leaves transactions for the next batch.
    """
    count = len(candidates)
    past_limit, payee_limit = PAST_DECISIONS_LIMIT, PAYEE_PROMPT_LIMIT
    while True:
        batch = candidates[:count]
        past = _past_decisions(suggestions, batch, past_limit)
        prompt = _build_prompt(api, settings, batch, categories, groups, payees, past, today, payee_limit)
        if len(prompt) <= MAX_PROMPT_CHARS:
            return prompt, count
        if past_limit > 10:
            past_limit //= 2
        elif payee_limit > 30:
            payee_limit //= 2
        elif count > 1:
            count = count * 3 // 4
        elif past_limit or payee_limit:
            past_limit = payee_limit = 0
        else:
            raise AnalyzeConfigError(
                "Your categories and instructions are too long for one AI request. "
                "Shorten the instructions or hide categories you don't use."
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


def _prune_runs(api: SecuroApi) -> None:
    """Keep the newest RUNS_KEEP run documents so long loops stay inside the store cap."""
    try:
        rows = store_list(api, RUNS_COLLECTION, limit=RUNS_KEEP + 100)
    except ApiError:
        return
    if len(rows) <= RUNS_KEEP:
        return
    for row in rows[: len(rows) - RUNS_KEEP]:
        try:
            store_delete(api, RUNS_COLLECTION, row["key"])
        except ApiError:
            continue


def _prune_reviewed(api: SecuroApi, today, lookback_days: int) -> None:
    """Drop reviewed-progress records older than the lookback window."""
    cutoff = (today - timedelta(days=lookback_days)).isoformat()
    try:
        rows = store_list(api, REVIEWED_COLLECTION, limit=REVIEWED_LIST_LIMIT)
    except ApiError:
        return
    for row in rows:
        data = row.get("data") if isinstance(row.get("data"), dict) else {}
        tx_date = str(data.get("tx_date") or "")[:10]
        if tx_date and tx_date < cutoff:
            try:
                store_delete(api, REVIEWED_COLLECTION, row["key"])
            except ApiError:
                continue


def _month_of(tx) -> str:
    date = str(tx.get("date") or "")
    if (len(date) >= 7 and date[4] == "-" and date[:4].isascii() and date[:4].isdigit()
            and date[5:7].isascii() and date[5:7].isdigit()):
        return date[:7]
    return "0000-00"


def _review_signature(tx, field: str, settings: dict) -> str:
    """Identifies what the AI was asked about: the transaction's values, one field and the review settings."""
    payload = {
        "field": field,
        "description": tx.get("description") or "",
        "payee_id": tx.get("payee_id"),
        "payee_name": _current_payee_label(tx),
        "category_id": tx.get("category_id"),
        "notes": tx.get("notes") or "",
        "date": tx.get("date"),
        "amount": None if tx.get("amount") is None else str(tx.get("amount")),
        "fields": list(settings.get("fields") or []),
        "min_confidence": settings.get("min_confidence"),
        "guidance": settings.get("guidance") or "",
        "agent_id": settings.get("agent_id"),
    }
    import hashlib

    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:32]


class _ReviewedCache:
    """Reviewed-progress records, loaded per transaction month so lists stay small."""

    def __init__(self, api: SecuroApi):
        self.api = api
        self.months: dict[str, dict[str, dict]] = {}
        self.complete: dict[str, bool] = {}

    def _load(self, month: str) -> None:
        if month in self.months:
            return
        rows = store_list(self.api, REVIEWED_COLLECTION, prefix=month + ":", limit=REVIEWED_LIST_LIMIT)
        bucket: dict[str, dict] = {}
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            key = str(row.get("key") or "")
            tx_id = key.split(":", 1)[1] if ":" in key else key
            data = row.get("data") if isinstance(row.get("data"), dict) else {}
            bucket[tx_id] = {"key": key, "data": data, "version": row.get("version")}
        self.months[month] = bucket
        self.complete[month] = len(rows or []) < REVIEWED_LIST_LIMIT

    def get(self, month: str, tx_id: str) -> dict | None:
        self._load(month)
        record = self.months[month].get(tx_id)
        if record is None and not self.complete.get(month, True):
            # A busy month has more records than one list returns: ask for this one directly.
            key = month + ":" + tx_id
            try:
                row = store_get(self.api, REVIEWED_COLLECTION, key)
            except ApiError:
                row = None
            if isinstance(row, dict):
                data = row.get("data") if isinstance(row.get("data"), dict) else {}
                record = {"key": key, "data": data, "version": row.get("version")}
                self.months[month][tx_id] = record
        return record

    def matches(self, month: str, tx_id: str, field: str, signature: str) -> bool:
        record = self.get(month, tx_id)
        if not record:
            return False
        sigs = record["data"].get("sigs") if isinstance(record["data"], dict) else None
        return isinstance(sigs, dict) and sigs.get(field) == signature

    def mark(self, month: str, tx: dict, signatures: dict, checked_at: str) -> None:
        tx_id = tx["id"]
        self._load(month)
        existing = self.get(month, tx_id)
        key = month + ":" + tx_id
        tx_date = str(tx.get("date") or "")
        if existing:
            data = dict(existing["data"])
            data["sigs"] = dict(data.get("sigs") or {})
            data["sigs"].update(signatures)
            data.update({"transaction_id": tx_id, "tx_date": tx_date, "checked_at": checked_at})
            version = existing.get("version")
        else:
            data = {"transaction_id": tx_id, "tx_date": tx_date, "sigs": dict(signatures), "checked_at": checked_at}
            version = 0  # only if it still doesn't exist; a concurrent writer's record is merged below
        try:
            saved = store_put(self.api, REVIEWED_COLLECTION, key, data, version)
        except ApiError as exc:
            if exc.status != 409:
                raise
            fresh = store_get(self.api, REVIEWED_COLLECTION, key)
            if isinstance(fresh, dict):
                merged = dict(fresh.get("data") or {})
                sigs = dict(merged.get("sigs") or {})
                sigs.update(signatures)
                merged.update({"transaction_id": tx_id, "tx_date": tx_date, "sigs": sigs, "checked_at": checked_at})
                saved = store_put(self.api, REVIEWED_COLLECTION, key, merged, fresh.get("version"))
                data = merged
            else:
                saved = store_put(self.api, REVIEWED_COLLECTION, key, data, 0)
        self.months[month][tx_id] = {
            "key": key,
            "data": saved.get("data") if isinstance(saved, dict) and isinstance(saved.get("data"), dict) else data,
            "version": saved.get("version") if isinstance(saved, dict) else None,
        }


# --- analysis --------------------------------------------------------------------


def _record_run(api: SecuroApi, run: dict) -> dict:
    try:
        saved = store_put(api, RUNS_COLLECTION, run["id"], run)
        return saved.get("data") if isinstance(saved, dict) else run
    except ApiError:
        return run


def analyze_batch(
    api: SecuroApi,
    context,
    *,
    trigger: str,
    today=None,
    deadline: float | None = None,
    reviewed: "_ReviewedCache | None" = None,
) -> tuple[dict, bool]:
    """Review one batch of recent transactions; returns (run, more_may_be_waiting).

    A transaction/field pair is skipped when it already has a suggestion or
    when the AI looked at it under the same values and review settings and
    suggested nothing (a `reviewed` record). After a successful answer every
    asked pair that produced no suggestion gets such a record, so repeated
    batches advance instead of asking again. Failed answers mark nothing.
    """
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
        if today is None:
            today = _local_today(api)
        since = (today - timedelta(days=settings["lookback_days"])).isoformat()
        params = {
            "limit": SCAN_PAGE_SIZE,
            "from": since,
            "exclude_ignored": "true",
            "exclude_transfers": "true",
        }
        if not settings["include_categorized"]:
            params["uncategorized"] = "true"

        suggestion_records = store_list_all(api, SUGGESTIONS_COLLECTION, "sug")
        suggestions = [r["data"] for r in suggestion_records if isinstance(r.get("data"), dict)]
        seen_pairs = set()
        for s in suggestions:
            if s.get("transaction_id") and s.get("field"):
                seen_pairs.add((s.get("transaction_id"), s.get("field")))
        if reviewed is None:
            reviewed = _ReviewedCache(api)

        limit = settings["max_transactions"]
        candidates: list[dict] = []
        pending: list[tuple[dict, str, list[str], dict]] = []
        page_no = 1
        more_pages_possible = False
        while page_no <= MAX_SCAN_PAGES and len(candidates) < limit:
            request_params = dict(params)
            if page_no > 1:
                request_params["page"] = page_no
            page = api.request("GET", "/api/transactions", params=request_params)
            items = page.get("items") if isinstance(page, dict) else []
            items = items if isinstance(items, list) else []
            for tx in items:
                if not isinstance(tx, dict) or not tx.get("id"):
                    continue
                if tx.get("splits"):
                    continue
                if tx.get("transfer_pair_id"):
                    continue
                tx_id = tx["id"]
                month = _month_of(tx)
                open_fields = []
                sigs = {}
                for field in settings["fields"]:
                    if field == "category" and _is_category_split(tx):
                        continue
                    if (tx_id, field) in seen_pairs:
                        continue
                    signature = _review_signature(tx, field, settings)
                    if reviewed.matches(month, tx_id, field, signature):
                        continue
                    open_fields.append(field)
                    sigs[field] = signature
                if not open_fields:
                    continue
                candidates.append(tx)
                pending.append((tx, month, open_fields, sigs))
            total = page.get("total") if isinstance(page, dict) else None
            has_more_pages = len(items) >= SCAN_PAGE_SIZE and not (
                isinstance(total, int) and page_no * SCAN_PAGE_SIZE >= total
            )
            if len(candidates) >= limit:
                more_pages_possible = has_more_pages
                break
            if not has_more_pages:
                break
            page_no += 1

        # Uncategorized transactions first, newest first within each group (API order).
        collected = len(candidates)
        order = sorted(range(collected), key=lambda i: (
            candidates[i].get("category_id") is not None or _is_category_split(candidates[i]),
        ))
        candidates = [candidates[i] for i in order][:limit]
        pending = [pending[i] for i in order][:limit]
        more_possible = collected > limit or (collected >= limit and more_pages_possible)
        run["scanned"] = len(candidates)
        if not candidates:
            run.update({"status": "done", "finished_at": _now_iso()})
            saved = _record_run(api, run)
            _prune_runs(api)
            return saved, False

        groups_raw = api.request("GET", "/api/category-groups")
        groups, categories = _visible_categories(groups_raw)
        payees_raw = api.request("GET", "/api/payees")
        payees_by_id, payees_by_name = _payee_index(payees_raw)

        prompt, asked = _fit_prompt(
            api, settings, candidates, categories, groups, list(payees_by_id.values()), suggestions, today
        )
        if asked < len(candidates):
            candidates, pending = candidates[:asked], pending[:asked]
            run["scanned"] = asked
            more_possible = True
        ai_timeout = settings["ai_timeout_seconds"]
        if deadline is not None:
            remaining = deadline - _monotonic()
            ai_timeout = max(MIN_AI_TIMEOUT_SECONDS, min(ai_timeout, int(remaining) - 5))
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
                raise AnalyzeConfigError(
                    "No AI agent is available. Create an agent with an AI provider in Securo first, "
                    "then pick it in this plugin's settings."
                ) from None
            if exc.status == 429:
                raise AnalyzeRetryable(exc.message, retry_after=exc.retry_after) from None
            if exc.code in PERMANENT_AI_ERRORS:
                raise AnalyzeConfigError(exc.message, hold=True) from None
            if exc.transient:
                raise AnalyzeRetryable(exc.message or "The AI did not answer in time.") from None
            raise AnalyzeConfigError(exc.message) from None

        text = answer.get("text") if isinstance(answer, dict) else ""
        run["agent_name"] = answer.get("agent_name") if isinstance(answer, dict) else None
        parsed = _parse_ai_json(text if isinstance(text, str) else "")
        cut_off = False
        if not isinstance(parsed, dict) or not isinstance(parsed.get("suggestions"), list):
            salvaged = _salvage_suggestions(text)
            if salvaged is None:
                raise AnalyzeRetryable("The AI didn't answer with the JSON list of suggestions. Try again or pick another agent.")
            parsed = {"suggestions": salvaged}
            cut_off = True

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
            if field == "category" and _is_category_split(tx):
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

        if cut_off and not by_pair:
            raise AnalyzeRetryable(
                "The AI's answer was cut off before it held a usable suggestion. "
                "Lower the number of transactions per analysis in the settings."
            )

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

        # A cut-off answer says nothing about the pairs it doesn't mention: they stay open.
        if cut_off:
            more_possible = True
        marked_at = _now_iso()
        for tx, month, open_fields, sigs in [] if cut_off else pending:
            remaining_sigs = {f: sigs[f] for f in open_fields if (tx["id"], f) not in by_pair}
            if remaining_sigs:
                reviewed.mark(month, tx, remaining_sigs, marked_at)
        _prune_reviewed(api, today, settings["lookback_days"])

        run.update({"status": "done", "finished_at": _now_iso(), "suggested": created})
        saved_run = _record_run(api, run)
        _prune_runs(api)
        if suggestion_records:
            _prune(api, suggestion_records)
        return saved_run, more_possible
    except Exception as error:  # noqa: BLE001 - recorded, then raised to the caller
        exc = error
        if isinstance(exc, ApiError) and exc.transient:
            # Securo itself was busy or unreachable for a moment: worth another try.
            exc = AnalyzeRetryable(exc.message, retry_after=exc.retry_after)
        message = str(exc)[:500] or "The analysis failed."
        run.update({"status": "failed", "finished_at": _now_iso(), "error": message})
        _record_run(api, run)
        _prune_runs(api)
        if isinstance(exc, (AnalyzeConfigError, AnalyzeRetryable)):
            exc.run = run
        if exc is not error:
            raise exc from None
        raise


def analyze(api: SecuroApi, context, *, trigger: str) -> dict:
    """Review recent transactions with the workspace's AI agent and store suggestions."""
    try:
        run, _ = analyze_batch(api, context, trigger=trigger)
        return run
    except (AnalyzeConfigError, AnalyzeRetryable):
        raise
    except Exception as exc:  # noqa: BLE001 - told to the person as a plain message
        raise ValueError(str(exc)[:500] or "The analysis failed.") from None


# --- scheduling --------------------------------------------------------------------


def load_schedule(api: SecuroApi) -> tuple[dict, int | None]:
    record = store_get(api, SETTINGS_COLLECTION, SCHEDULE_KEY)
    raw = record.get("data") if record and isinstance(record.get("data"), dict) else {}
    version = record.get("version") if record else None
    return _sched().normalize_schedule(raw), version


def load_schedule_state(api: SecuroApi) -> dict:
    record = store_get(api, SCHEDULE_COLLECTION, SCHEDULE_STATE_KEY)
    data = record.get("data") if record and isinstance(record.get("data"), dict) else {}
    return dict(data)


def save_schedule_state(api: SecuroApi, state: dict) -> None:
    try:
        store_put(api, SCHEDULE_COLLECTION, SCHEDULE_STATE_KEY, state)
    except ApiError:
        # Losing a state note is not worth failing a run over: the next call
        # recomputes the schedule and progress lives in its own records.
        pass


def _next_trigger_after(schedule: dict, tz, now_utc: datetime) -> tuple[datetime | None, str | None]:
    cron_text = schedule.get("cron") or ""
    window_enabled = bool(schedule.get("window_enabled"))
    start = schedule.get("window_start") or ""
    end = schedule.get("window_end") or ""
    if cron_text:
        cron = _sched().parse_cron(cron_text)
        if window_enabled:
            return _sched().next_cron_in_window(cron, now_utc, tz, start, end), "cron"
        return cron.next_after(now_utc, tz), "cron"
    if window_enabled:
        return _sched().next_window_open(now_utc, tz, start, end), "window"
    return None, None


def _baseline_slot(cron, tz, now_utc: datetime) -> datetime | None:
    """The last cron occurrence to treat as already handled when a schedule starts or changes."""
    latest = cron.latest_on_or_before(now_utc, tz)
    if latest is not None and (now_utc - latest) <= timedelta(seconds=ACTIVATION_GRACE_SECONDS):
        return cron.latest_on_or_before(latest - timedelta(seconds=1), tz)
    return latest


def _retry_delay(failures_before: int, override: int | None = None) -> int:
    if override:
        return max(15, min(int(override), 3600))
    index = max(0, min(failures_before, len(RETRY_BACKOFF_SECONDS) - 1))
    return RETRY_BACKOFF_SECONDS[index]


def _give_up_until_next_trigger(state: dict, message: str, now_utc: datetime, *, hold: bool) -> None:
    state.update({
        "phase": "config_error", "last_error": _clean_text(message, 500) or "The analysis failed.",
        "retry_after": None, "retry_mode": None, "consecutive_failures": 0,
        "hold_until": _iso(now_utc + timedelta(seconds=PROVIDER_HOLD_SECONDS)) if hold else None,
    })


def _plan_single_retry(state: dict, message: str, now_utc: datetime, override: int | None = None) -> datetime | None:
    """When to repeat a failed cron run, or None once it gave up until the next trigger."""
    failures = int(state.get("consecutive_failures") or 0) + 1
    if failures > MAX_SINGLE_RETRIES:
        _give_up_until_next_trigger(state, message, now_utc, hold=True)
        return None
    retry_at = now_utc + timedelta(seconds=_retry_delay(failures - 1, override))
    state.update({
        "phase": "retry", "consecutive_failures": failures,
        "retry_after": _iso(retry_at), "retry_mode": "single",
        "last_error": _clean_text(message, 500) or "The analysis failed.",
        "next_run_at": _iso(retry_at), "next_trigger_kind": "retry",
    })
    return retry_at


def _new_cycle(now_utc: datetime, trigger: str) -> dict:
    return {
        "id": _new_key("cycle"),
        "started_at": _iso(now_utc),
        "trigger": trigger,
        "batches": 0,
        "suggested": 0,
        "scanned": 0,
    }


def _finish_cycle(state: dict, outcome: str, now_utc: datetime) -> None:
    cycle = state.get("cycle")
    if isinstance(cycle, dict):
        state["last_cycle"] = {
            "id": cycle.get("id"),
            "started_at": cycle.get("started_at"),
            "finished_at": _iso(now_utc),
            "trigger": cycle.get("trigger"),
            "batches": int(cycle.get("batches") or 0),
            "suggested": int(cycle.get("suggested") or 0),
            "scanned": int(cycle.get("scanned") or 0),
            "outcome": outcome,
        }
    state["cycle"] = None


def _record_batch_summary(state: dict, run: dict | None, now_utc: datetime) -> None:
    if not isinstance(run, dict):
        return
    state["last_run_id"] = run.get("id")
    state["last_run_at"] = run.get("finished_at") or _iso(now_utc)
    state["last_status"] = run.get("status") or "failed"
    state["last_suggested"] = int(run.get("suggested") or 0)
    state["last_scanned"] = int(run.get("scanned") or 0)


def preview_schedule(api: SecuroApi, args: dict) -> dict:
    raw = args.get("schedule") if isinstance(args, dict) else None
    if isinstance(raw, dict):
        schedule = _sched().normalize_schedule(raw)
    else:
        schedule, _ = load_schedule(api)
    error = _sched().validate_schedule(schedule)
    now = _utc_now()
    runs = _sched().next_runs(schedule, api.timezone, now) if error is None else []
    return {
        "ok": error is None,
        "error": error,
        "schedule": schedule,
        "timezone": api.timezone,
        "now": _iso(now),
        "next_runs": runs,
    }


def _run_scheduled(
    api: SecuroApi,
    context,
    params: dict,
    schedule: dict,
    state: dict,
    now_utc: datetime,
    today,
) -> tuple[dict, datetime | None]:
    """One scheduled routine call: consume due triggers, loop batches inside the window, save state."""
    tz = _sched().get_zone(api.timezone)
    deadline = _monotonic() + ROUTINE_BUDGET_SECONDS
    cron_text = schedule.get("cron") or ""
    window_enabled = bool(schedule.get("window_enabled"))
    window_start = schedule.get("window_start") or ""
    window_end = schedule.get("window_end") or ""
    fingerprint = _sched().schedule_fingerprint(schedule)

    def window_open(moment: datetime) -> bool:
        return window_enabled and _sched().window_contains(moment.astimezone(tz), window_start, window_end)

    def held_until() -> datetime | None:
        """Until when the AI provider isn't asked again after it refused, if it did."""
        hold = _sched().parse_iso(state.get("hold_until")) if state.get("phase") == "config_error" else None
        return hold if hold is not None and hold > now_utc else None

    def next_trigger(after: datetime) -> tuple[datetime | None, str | None]:
        hold = held_until()
        if hold is not None:
            after = max(after, hold - timedelta(seconds=1))
        return _next_trigger_after(schedule, tz, after)

    def idle_after(after: datetime) -> tuple[datetime | None, str | None]:
        if window_enabled and not cron_text and window_open(after):
            recheck = after + timedelta(seconds=WINDOW_RECHECK_SECONDS)
            if window_open(recheck):
                return recheck, "window"
            return _sched().next_window_open(after, tz, window_start, window_end), "window"
        return next_trigger(after)

    state["timezone"] = api.timezone

    if not schedule.get("enabled", True):
        if state.get("cycle"):
            _finish_cycle(state, "disabled", now_utc)
        state.update({
            "phase": "disabled", "next_run_at": None, "next_trigger_kind": None,
            "retry_after": None, "retry_mode": None, "last_error": None,
            "config_fingerprint": fingerprint, "cycle": None,
        })
        save_schedule_state(api, state)
        return state, None

    error = _sched().validate_schedule(schedule)
    if error is not None:
        if state.get("cycle"):
            _finish_cycle(state, "config_error", now_utc)
        state.update({
            "phase": "config_error", "next_run_at": None, "next_trigger_kind": None,
            "retry_after": None, "retry_mode": None, "last_error": error,
            "config_fingerprint": fingerprint, "cycle": None,
        })
        save_schedule_state(api, state)
        return state, None

    cron = _sched().parse_cron(cron_text) if cron_text else None

    if state.get("config_fingerprint") != fingerprint:
        if state.get("cycle"):
            _finish_cycle(state, "config_changed", now_utc)
        state.update({
            "config_fingerprint": fingerprint,
            "activated_at": _iso(now_utc),
            "last_slot": _iso(_baseline_slot(cron, tz, now_utc)) if cron else None,
            "retry_after": None,
            "retry_mode": None,
            "consecutive_failures": 0,
            "hold_until": None,
            "last_error": None,
            "phase": "idle",
            "next_run_at": None,
            "next_trigger_kind": None,
            "cycle": None,
        })

    # Cron occurrences are consumed whether they trigger work or are skipped.
    slot_due = False
    if cron is not None:
        latest = cron.latest_on_or_before(now_utc, tz)
        if latest is not None:
            last_slot = _sched().parse_iso(state.get("last_slot"))
            if last_slot is None or latest > last_slot:
                state["last_slot"] = _iso(latest)
                if window_enabled and not _sched().occurrence_in_window(latest, tz, window_start, window_end):
                    state["last_skipped_at"] = _iso(latest)
                elif held_until() is not None:
                    state["last_skipped_at"] = _iso(latest)
                else:
                    slot_due = True

    retry_at = _sched().parse_iso(state.get("retry_after"))
    retry_mode = state.get("retry_mode") or ("loop" if state.get("cycle") else "single")
    in_retry = state.get("phase") == "retry" and retry_at is not None
    cycle = state.get("cycle") if isinstance(state.get("cycle"), dict) else None

    if cycle is not None and window_enabled and not window_open(now_utc):
        _finish_cycle(state, "window_closed", now_utc)
        cycle = None
        if in_retry:
            state["retry_after"] = None
            state["retry_mode"] = None
            state["phase"] = "idle"
            in_retry = False

    if in_retry:
        if window_enabled and cycle is not None and not window_open(retry_at):
            _finish_cycle(state, "window_closed", retry_at)
            cycle = None
            state["retry_after"] = None
            state["retry_mode"] = None
            state["phase"] = "idle"
            in_retry = False
        elif now_utc < retry_at:
            state["phase"] = "retry"
            state["next_run_at"] = _iso(retry_at)
            state["next_trigger_kind"] = "retry"
            save_schedule_state(api, state)
            return state, retry_at

    work_mode = None
    if window_enabled:
        if cycle is not None and window_open(now_utc):
            if in_retry:
                state["retry_after"] = None
                state["retry_mode"] = None
            work_mode = "loop"
        elif window_open(now_utc) and (slot_due or not cron_text):
            blocked = state.get("phase") == "config_error" and not slot_due
            if blocked:
                resume_at = _sched().parse_iso(state.get("next_run_at"))
                blocked = resume_at is not None and now_utc < resume_at
            if not blocked:
                cycle = _new_cycle(now_utc, "cron" if slot_due else "window")
                state["cycle"] = cycle
                state["retry_after"] = None
                state["retry_mode"] = None
                work_mode = "loop"
    else:
        if slot_due or (in_retry and retry_mode == "single"):
            work_mode = "single"

    if work_mode is None:
        if state.get("phase") == "config_error":
            nxt, kind = next_trigger(now_utc)
        else:
            state["phase"] = "idle"
            if not in_retry:
                state["retry_after"] = None
            nxt, kind = idle_after(now_utc)
        state["next_run_at"] = _iso(nxt)
        state["next_trigger_kind"] = kind
        save_schedule_state(api, state)
        return state, nxt

    if work_mode == "single":
        try:
            run, _more = analyze_batch(
                api, context, trigger="routine", today=today, deadline=deadline, reviewed=_ReviewedCache(api)
            )
        except AnalyzeConfigError as exc:
            _record_batch_summary(state, getattr(exc, "run", None), now_utc)
            _give_up_until_next_trigger(state, str(exc), now_utc, hold=exc.hold)
            nxt, kind = next_trigger(now_utc)
            state["next_run_at"] = _iso(nxt)
            state["next_trigger_kind"] = kind
            save_schedule_state(api, state)
            return state, nxt
        except AnalyzeRetryable as exc:
            _record_batch_summary(state, getattr(exc, "run", None), now_utc)
            retry_at = _plan_single_retry(state, str(exc), now_utc, exc.retry_after)
            if retry_at is None:
                retry_at, kind = next_trigger(now_utc)
                state["next_run_at"] = _iso(retry_at)
                state["next_trigger_kind"] = kind
            save_schedule_state(api, state)
            return state, retry_at
        except Exception as exc:
            # The cron time is already consumed: without a retry this run would be lost.
            if _plan_single_retry(state, str(exc), now_utc) is None:
                nxt, kind = next_trigger(now_utc)
                state["next_run_at"] = _iso(nxt)
                state["next_trigger_kind"] = kind
            save_schedule_state(api, state)
            raise
        state.update({
            "phase": "idle", "consecutive_failures": 0,
            "retry_after": None, "retry_mode": None, "last_error": None,
        })
        _record_batch_summary(state, run, now_utc)
        nxt, kind = next_trigger(now_utc)
        state["next_run_at"] = _iso(nxt)
        state["next_trigger_kind"] = kind
        save_schedule_state(api, state)
        return state, nxt

    # Window loop: keep running batches back to back inside the window.
    reviewed = _ReviewedCache(api)
    while True:
        current = _utc_now()
        if not window_open(current):
            _finish_cycle(state, "window_closed", current)
            state["phase"] = "idle"
            break
        if deadline - _monotonic() < MIN_BATCH_SECONDS:
            state["phase"] = "in_window"
            state["next_run_at"] = _iso(current)
            state["next_trigger_kind"] = "window"
            save_schedule_state(api, state)
            return state, current
        batch_today = current.astimezone(tz).date()
        try:
            run, more_possible = analyze_batch(
                api, context, trigger="routine", today=batch_today, deadline=deadline, reviewed=reviewed
            )
        except AnalyzeConfigError as exc:
            _record_batch_summary(state, getattr(exc, "run", None), current)
            _finish_cycle(state, "error", current)
            _give_up_until_next_trigger(state, str(exc), current, hold=exc.hold)
            nxt, kind = next_trigger(current)
            state["next_run_at"] = _iso(nxt)
            state["next_trigger_kind"] = kind
            save_schedule_state(api, state)
            return state, nxt
        except AnalyzeRetryable as exc:
            _record_batch_summary(state, getattr(exc, "run", None), current)
            failures = int(state.get("consecutive_failures") or 0) + 1
            retry_at = current + timedelta(seconds=_retry_delay(failures - 1, exc.retry_after))
            state["consecutive_failures"] = failures
            state["last_error"] = _clean_text(str(exc), 500)
            if not window_open(retry_at):
                _finish_cycle(state, "window_closed", current)
                state.update({"phase": "idle", "retry_after": None, "retry_mode": None})
                nxt, kind = next_trigger(current)
                state["next_run_at"] = _iso(nxt)
                state["next_trigger_kind"] = kind
                save_schedule_state(api, state)
                return state, nxt
            state.update({
                "phase": "retry", "retry_after": _iso(retry_at), "retry_mode": "loop",
                "next_run_at": _iso(retry_at), "next_trigger_kind": "retry",
            })
            save_schedule_state(api, state)
            return state, retry_at
        except Exception as exc:
            state["phase"] = "retry"
            state["last_error"] = _clean_text(str(exc), 500) or "The analysis failed."
            state["retry_after"] = None
            state["retry_mode"] = None
            save_schedule_state(api, state)
            raise
        if int(run.get("scanned") or 0) == 0:
            _finish_cycle(state, "exhausted", _utc_now())
            break
        cycle = state.get("cycle") if isinstance(state.get("cycle"), dict) else {}
        cycle["batches"] = int(cycle.get("batches") or 0) + 1
        cycle["suggested"] = int(cycle.get("suggested") or 0) + int(run.get("suggested") or 0)
        cycle["scanned"] = int(cycle.get("scanned") or 0) + int(run.get("scanned") or 0)
        state["cycle"] = cycle
        state["consecutive_failures"] = 0
        state["retry_after"] = None
        state["retry_mode"] = None
        state["last_error"] = None
        state["phase"] = "in_window"
        _record_batch_summary(state, run, current)
        save_schedule_state(api, state)
        if not more_possible:
            _finish_cycle(state, "exhausted", _utc_now())
            break

    after = _utc_now()
    state["phase"] = "idle"
    nxt, kind = idle_after(after)
    state["next_run_at"] = _iso(nxt)
    state["next_trigger_kind"] = kind
    save_schedule_state(api, state)
    return state, nxt


def _run_manual_routine(
    api: SecuroApi,
    context,
    params: dict,
    schedule: dict,
    state: dict,
    now_utc: datetime,
    today,
) -> tuple[dict, datetime | None]:
    """A forced routine call ("Run now"): one batch now, ignoring cron and window."""
    try:
        run, _more = analyze_batch(
            api, context, trigger="routine_manual", today=today, reviewed=_ReviewedCache(api)
        )
    except AnalyzeConfigError as exc:
        _record_batch_summary(state, getattr(exc, "run", None), now_utc)
        state["last_error"] = _clean_text(str(exc), 500)
        save_schedule_state(api, state)
    except AnalyzeRetryable as exc:
        _record_batch_summary(state, getattr(exc, "run", None), now_utc)
        state["last_error"] = _clean_text(str(exc), 500)
        save_schedule_state(api, state)
    except Exception as exc:
        state["last_error"] = _clean_text(str(exc), 500) or "The analysis failed."
        save_schedule_state(api, state)
        raise
    else:
        _record_batch_summary(state, run, now_utc)
        state["last_error"] = None
        save_schedule_state(api, state)
    hint = _sched().parse_iso(state.get("next_run_at"))
    return state, hint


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


def _changed_since(suggestion: dict, field: str, tx: dict, final: dict) -> bool:
    """Whether the transaction's value is neither what the suggestion saw nor what it would set."""
    seen = suggestion.get("current")
    if not isinstance(seen, dict) or field not in FIELDS:
        return False
    fresh = _current_value(tx, field, {}, {})
    if field in ("category", "payee"):
        same = seen.get(field + "_id") == fresh.get(field + "_id")
    else:
        same = str(seen.get("value") or "").strip() == str(fresh.get("value") or "").strip()
    return not same and not _same_value(field, fresh, final)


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

    tx = api.request("GET", "/api/transactions/" + urllib.parse.quote(tx_id, safe=""))
    if isinstance(tx, dict) and _changed_since(suggestion, field, tx, final):
        # Someone edited the transaction meanwhile. Nothing is overwritten: the
        # suggestion shows the new value, and accepting it again is a decision
        # made knowing it.
        groups, categories = {}, {}
        if field == "category":
            groups, categories = _visible_categories(api.request("GET", "/api/category-groups"))
        suggestion["current"] = _current_value(tx, field, categories, groups)
        suggestion["transaction"] = _transactions_summary(tx)
        saved = store_put(api, SUGGESTIONS_COLLECTION, suggestion_id, suggestion, record.get("version"))
        return {
            "ok": False,
            "changed": True,
            "suggestion": saved.get("data") if isinstance(saved, dict) else suggestion,
        }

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
        if name == "preview_schedule":
            return preview_schedule(api, args)
        raise ValueError("Unknown action: " + str(name))

    def routine(self, params, context):
        params = params if isinstance(params, dict) else {}
        core_state_in = params.get("state") if isinstance(params.get("state"), dict) else {}
        if params.get("routine") != "analyze":
            return {"state": dict(core_state_in)}
        api = SecuroApi(context)
        schedule, _ = load_schedule(api)
        stored = load_schedule_state(api)
        now_utc = _sched().parse_iso(params.get("now")) or _utc_now()
        tz = _sched().get_zone(api.timezone)
        today = now_utc.astimezone(tz).date()
        scheduled = params.get("scheduled", True) is not False
        try:
            if scheduled:
                result_state, hint = _run_scheduled(api, context, params, schedule, stored, now_utc, today)
            else:
                result_state, hint = _run_manual_routine(api, context, params, schedule, stored, now_utc, today)
        except Exception as exc:  # noqa: BLE001 - the run/state already hold the details
            raise RuntimeError(str(exc)[:300]) from None
        core_state = dict(core_state_in)
        for key in ("last_run_id", "last_run_at", "last_status", "last_suggested", "last_scanned"):
            if key in result_state:
                core_state[key] = result_state[key]
        result = {"state": core_state}
        if hint is not None:
            iso = _iso(hint)
            core_state["next_run_at"] = iso
            result["next_run_at"] = iso
        return result


plugin = Plugin()
