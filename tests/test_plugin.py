"""Unit tests for the Transaction Suggestions plugin (stdlib unittest).

Run from the plugin folder:  python3 -m unittest discover -s tests -v
The Securo API is replaced by an in-memory FakeApi, so no server is needed.
"""
from __future__ import annotations

import copy
import json
import sys
import types
import unittest
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from suggestions import plugin as mod  # noqa: E402


def _cat(cid, name, gid, **over):
    base = {
        "id": cid, "name": name, "group_id": gid, "is_hidden": False, "is_ignored": False,
        "treat_as_transfer": False, "is_income": False,
    }
    base.update(over)
    return base


GROUPS = [
    {
        "id": "g-food", "name": "Food", "is_hidden": False,
        "categories": [
            _cat("c-groceries", "Groceries", "g-food"),
            _cat("c-restaurants", "Restaurants", "g-food"),
            _cat("c-hidden", "Secret", "g-food", is_hidden=True),
        ],
    },
    {
        "id": "g-fun", "name": "Leisure", "is_hidden": False,
        "categories": [_cat("c-subs", "Subscriptions", "g-fun")],
    },
    {"id": "g-hidden", "name": "Hidden group", "is_hidden": True, "categories": [_cat("c-nope", "Nope", "g-hidden")]},
]
PAYEES = [
    {"id": "p-netflix", "name": "Netflix", "source": "manual", "is_favorite": True},
    {"id": "p-uber", "name": "Uber", "source": "manual", "is_favorite": False},
]
TRANSACTIONS = [
    {
        "id": "t-1", "date": "2026-12-18", "amount": "-42.50", "currency": "USD", "type": "debit",
        "description": "NETFLIX.COM 1234", "payee": None, "payee_id": None, "payee_name": None,
        "category_id": None, "category": None, "notes": None, "splits": [], "transfer_pair_id": None,
    },
    {
        "id": "t-2", "date": "2026-12-17", "amount": "-18.00", "currency": "USD", "type": "debit",
        "description": "UBER TRIP 88", "payee": "Uber", "payee_id": "p-uber", "payee_name": "Uber",
        "category_id": "c-restaurants", "category": {"id": "c-restaurants", "name": "Restaurants", "group_id": "g-food"},
        "notes": "", "splits": [], "transfer_pair_id": None,
    },
]


class FakeApi:
    def __init__(self, *, transactions=None, groups=None, payees=None, ai_replies=None, ai_error=None, timezone="UTC"):
        self.records = {}
        self.calls = []
        self.transactions = copy.deepcopy(transactions if transactions is not None else TRANSACTIONS)
        self.groups = copy.deepcopy(groups if groups is not None else GROUPS)
        self.payees = copy.deepcopy(payees if payees is not None else PAYEES)
        self.ai_replies = list(ai_replies or [])
        self.ai_error = ai_error
        self.timezone = timezone
        self.sequence = 0
        self.on_ai = None

    def _next(self, prefix):
        self.sequence += 1
        return f"{prefix}-{self.sequence}"

    def request(self, method, path, *, params=None, body=None, timeout=50):
        self.calls.append(
            {"method": method, "path": path, "params": copy.deepcopy(params), "body": copy.deepcopy(body), "timeout": timeout}
        )
        if path.startswith("/plugin-store/"):
            return self._store(method, path, params, body)
        if method == "GET" and path == "/api/transactions":
            items = self.transactions
            if (params or {}).get("uncategorized") == "true":
                items = [t for t in items if not t.get("category_id")]
            total = len(items)
            page = int((params or {}).get("page") or 1)
            limit = int((params or {}).get("limit") or 100)
            chunk = items[(page - 1) * limit: page * limit]
            return {"items": copy.deepcopy(chunk), "total": total, "page": page, "limit": limit}
        if method == "GET" and path == "/api/category-groups":
            return copy.deepcopy(self.groups)
        if method == "GET" and path == "/api/payees":
            return copy.deepcopy(self.payees)
        if method == "POST" and path == "/api/plugin-ai/complete":
            if self.on_ai is not None:
                self.on_ai()
            if self.ai_error is not None:
                raise self.ai_error
            text = self.ai_replies.pop(0) if self.ai_replies else ""
            return {
                "text": text, "agent_id": "agent-1", "agent_name": "Test Agent",
                "usage": {"input_tokens": 10, "output_tokens": 5}, "latency_ms": 12,
            }
        if method == "GET" and path.startswith("/api/transactions/"):
            tx_id = path.rsplit("/", 1)[1]
            tx = next((t for t in self.transactions if t["id"] == tx_id), None)
            if tx is None:
                raise mod.ApiError(404, "Transaction not found")
            return copy.deepcopy(tx)
        if method == "PATCH" and path.startswith("/api/transactions/"):
            tx_id = path.rsplit("/", 1)[1]
            tx = next((t for t in self.transactions if t["id"] == tx_id), None)
            if tx is None:
                raise mod.ApiError(404, "Transaction not found")
            for key, value in (body or {}).items():
                tx[key] = value
            if "category_id" in (body or {}):
                cat = next(
                    (c for g in self.groups for c in g.get("categories", []) if c["id"] == body["category_id"]), None
                )
                tx["category"] = (
                    {"id": cat["id"], "name": cat["name"], "group_id": cat.get("group_id")} if cat else None
                )
            if "payee_id" in (body or {}):
                payee = next((p for p in self.payees if p["id"] == body["payee_id"]), None)
                tx["payee_name"] = payee["name"] if payee else None
            return {"id": tx_id}
        if method == "POST" and path == "/api/categories":
            gid = (body or {}).get("group_id")
            cid = self._next("new-cat")
            cat = _cat(cid, body["name"], gid)
            group = next((g for g in self.groups if g["id"] == gid), None)
            if group is not None:
                group.setdefault("categories", []).append(cat)
            else:
                self.groups.append({"id": "g-other", "name": "Other", "is_hidden": False, "categories": [cat]})
            return {"id": cid, "name": body["name"], "group_id": gid}
        if method == "POST" and path == "/api/payees":
            payee = {"id": self._next("new-payee"), "name": body["name"], "source": "manual", "is_favorite": False}
            self.payees.append(payee)
            return copy.deepcopy(payee)
        raise AssertionError(f"Unexpected call: {method} {path}")

    def _store(self, method, path, params, body):
        parts = [unquote(part) for part in path[len("/plugin-store/"):].split("/")]
        collection = parts[0]
        key = parts[1] if len(parts) > 1 else None
        if key is None:
            rows = [copy.deepcopy(r) for (c, _), r in sorted(self.records.items()) if c == collection]
            prefix = (params or {}).get("prefix")
            if prefix:
                rows = [r for r in rows if r["key"].startswith(prefix)]
            return rows[: int((params or {}).get("limit") or 500)]
        ident = (collection, key)
        if method == "GET":
            if ident not in self.records:
                raise mod.ApiError(404, "Record not found")
            return copy.deepcopy(self.records[ident])
        if method == "PUT":
            existing = self.records.get(ident)
            expected = (body or {}).get("expected_version")
            if expected is not None:
                if existing is None:
                    if expected not in (None, 0):
                        raise mod.ApiError(409, "the record changed since it was read")
                elif existing["version"] != expected:
                    raise mod.ApiError(409, "the record changed since it was read")
            version = existing["version"] + 1 if existing else 1
            record = {
                "collection": collection, "key": key, "data": copy.deepcopy(body["data"]), "version": version,
                "created_at": "2026-12-19T10:00:00Z", "updated_at": "2026-12-19T10:00:00Z",
            }
            self.records[ident] = record
            return copy.deepcopy(record)
        if method == "DELETE":
            if ident not in self.records:
                raise mod.ApiError(404, "Record not found")
            expected = (params or {}).get("expected_version")
            if expected is not None and self.records[ident]["version"] != expected:
                raise mod.ApiError(409, "version conflict")
            del self.records[ident]
            return None
        raise AssertionError(f"Unexpected store call: {method} {path}")

    # helpers for assertions
    def docs(self, collection):
        return [r["data"] for (c, _), r in sorted(self.records.items()) if c == collection]

    def suggestion_docs(self):
        return self.docs("suggestions")

    def prompts(self):
        return [c["body"]["prompt"] for c in self.calls if c["path"] == "/api/plugin-ai/complete"]


def context():
    return types.SimpleNamespace(
        securo={
            "api_url": "http://backend:8000/api",
            "workspace_id": "ws-1",
            "plugin_id": "lpetflo/securo-transaction-suggestions",
            "timezone": "UTC",
            "token": "sct_test",
        },
        secrets={},
        config={},
    )


def ai_json(suggestions):
    return json.dumps({"suggestions": suggestions})


def seed_schedule(api, data, key="schedule"):
    api.records[("settings", key)] = {
        "collection": "settings", "key": key, "version": 1, "data": data,
        "created_at": "x", "updated_at": "x",
    }


def reset_schedule_state(api):
    api.records.pop(("schedule", "state"), None)


class PluginTestCase(unittest.TestCase):
    def setUp(self):
        self.api = FakeApi()
        self._original = mod.SecuroApi
        mod.SecuroApi = lambda ctx: self.api

    def tearDown(self):
        mod.SecuroApi = self._original

    def analyze(self, get_api=None):
        api = get_api() if get_api is not None else self.api
        return mod.analyze(api, context(), trigger="action")


class ManifestAndPiecesTests(unittest.TestCase):
    def test_manifest_matches_the_files_in_the_repo(self):
        manifest = json.loads((ROOT / "securo-plugin.json").read_text())
        self.assertEqual(manifest["id"], "lpetflo/securo-transaction-suggestions")
        self.assertTrue(manifest["runtime"]["entrypoint"])
        contributes = manifest["contributes"]
        self.assertEqual([p["key"] for p in contributes["pages"]], ["suggestions"])
        page = contributes["pages"][0]
        self.assertTrue((ROOT / page["entry"]).is_file())
        self.assertTrue((ROOT / page["style"]).is_file())
        action_keys = [a["key"] for a in contributes["actions"]]
        self.assertEqual(action_keys, ["analyze", "apply", "decline", "preview_schedule"])
        writes = {a["key"]: a["writes"] for a in contributes["actions"]}
        self.assertEqual(writes, {"analyze": True, "apply": True, "decline": True, "preview_schedule": False})
        scopes = {s["scope"] for s in manifest["api_scopes"]}
        self.assertEqual(
            scopes,
            {
                "ai:write", "transactions:read", "transactions:write", "categories:read", "categories:write",
                "payees:read", "payees:write",
            },
        )
        routine = contributes["integrations"][0]["routines"][0]
        self.assertEqual((routine["key"], routine["every_minutes"], routine["timeout_seconds"]), ("analyze", 15, 570))

    def test_parse_ai_json_handles_fences_and_surrounding_prose(self):
        self.assertEqual(mod._parse_ai_json('```json\n{"suggestions": []}\n```'), {"suggestions": []})
        self.assertEqual(
            mod._parse_ai_json('Sure! Here you go: {"suggestions": [{"a": 1}]} hope that helps'),
            {"suggestions": [{"a": 1}]},
        )
        self.assertIsNone(mod._parse_ai_json("not json at all"))

    def test_csp_style_bundle_has_no_closing_script_tag(self):
        bundle = (ROOT / "ui/dist/index.js").read_text()
        self.assertNotIn("</script", bundle.lower())
        self.assertIn("SecuroPlugin", bundle)


class AnalyzeTests(PluginTestCase):
    def test_analyze_sends_context_and_stores_valid_suggestions_only(self):
        self.api.ai_replies = [
            "```json\n"
            + ai_json(
                [
                    {"transaction_id": "t-1", "field": "category", "category_id": "c-subs", "confidence": 92,
                     "reason": "Netflix is a streaming subscription"},
                    {"transaction_id": "t-1", "field": "payee", "payee_id": "p-netflix", "confidence": 88,
                     "reason": "The merchant is Netflix"},
                    {"transaction_id": "t-1", "field": "category", "category_id": "c-groceries", "confidence": 70,
                     "reason": "duplicate, lower confidence"},
                    {"transaction_id": "t-2", "field": "category", "category_id": "c-restaurants", "confidence": 99,
                     "reason": "already right"},
                    {"transaction_id": "t-2", "field": "category", "new_category_name": "Taxi", "group_id": "g-food",
                     "confidence": 81, "reason": "Uber is a taxi ride"},
                    {"transaction_id": "t-1", "field": "description", "value": "Netflix", "confidence": 40,
                     "reason": "below the threshold"},
                    {"transaction_id": "t-1", "field": "category", "category_id": "not-a-category",
                     "confidence": 95, "reason": "invented id"},
                    {"transaction_id": "ghost", "field": "category", "category_id": "c-subs", "confidence": 95,
                     "reason": "unknown transaction"},
                    {"transaction_id": "t-1", "field": "notes", "value": "", "confidence": 90,
                     "reason": "empty note"},
                    "garbage",
                ]
            )
            + "\n```"
        ]
        run = self.analyze()

        self.assertEqual(run["status"], "done")
        self.assertEqual(run["scanned"], 2)
        self.assertEqual(run["suggested"], 3)
        self.assertEqual(run["agent_name"], "Test Agent")
        self.assertEqual(run["trigger"], "action")

        docs = {d["field"] + ":" + d["transaction_id"]: d for d in self.api.suggestion_docs()}
        self.assertEqual(
            set(docs), {"category:t-1", "payee:t-1", "category:t-2"}
        )
        cat = docs["category:t-1"]
        self.assertEqual(cat["confidence"], 92)
        self.assertEqual(cat["status"], "pending")
        self.assertEqual(cat["proposed"]["category_name"], "Subscriptions")
        self.assertEqual(cat["proposed"]["group_name"], "Leisure")
        self.assertIsNone(cat["current"]["category_id"])
        self.assertEqual(cat["transaction"]["description"], "NETFLIX.COM 1234")
        self.assertEqual(cat["reason"], "Netflix is a streaming subscription")
        self.assertEqual(cat["decided_at"], None)
        self.assertEqual(cat["feedback"], "")

        new_cat = docs["category:t-2"]["proposed"]
        self.assertEqual(new_cat, {"kind": "new", "name": "Taxi", "group_id": "g-food", "group_name": "Food"})
        self.assertEqual(docs["category:t-2"]["current"]["category_name"], "Restaurants")
        self.assertEqual(docs["payee:t-1"]["proposed"], {"kind": "existing", "payee_id": "p-netflix", "payee_name": "Netflix"})

        prompt = self.api.prompts()[0]
        self.assertIn("c-subs | Subscriptions | group: Leisure", prompt)
        self.assertIn("g-fun | Leisure", prompt)
        self.assertIn("p-netflix | Netflix", prompt)
        self.assertNotIn("Secret", prompt)
        self.assertNotIn("Hidden group", prompt)
        self.assertIn("NETFLIX.COM 1234", prompt)
        self.assertIn("Minimum confidence: 60", prompt)
        self.assertIn("Past decisions and feedback", prompt)
        # Uncategorized transactions come first.
        self.assertLess(prompt.index("t-1 |"), prompt.index("t-2 |"))
        ai_call = next(c for c in self.api.calls if c["path"] == "/api/plugin-ai/complete")
        self.assertEqual(ai_call["body"]["temperature"], 0.1)
        self.assertNotIn("agent_id", ai_call["body"])

        runs = self.api.docs("runs")
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["id"], run["id"])

    def test_settings_shape_prompt_and_agent(self):
        self.api.records[("settings", "config")] = {
            "collection": "settings", "key": "config", "version": 3,
            "data": {
                "agent_id": "agent-42", "max_transactions": 1, "lookback_days": 30, "min_confidence": 80,
                "include_categorized": False, "fields": ["category", "notes"],
                "guidance": "Only suggest subscriptions for streaming.",
            },
            "created_at": "x", "updated_at": "x",
        }
        self.api.ai_replies = [ai_json([])]
        run = self.analyze()
        self.assertEqual(run["scanned"], 1)  # max_transactions = 1
        body = next(c for c in self.api.calls if c["path"] == "/api/plugin-ai/complete")["body"]
        self.assertEqual(body["agent_id"], "agent-42")
        prompt = body["prompt"]
        self.assertIn("Allowed fields: category, notes", prompt)
        self.assertIn("Minimum confidence: 80", prompt)
        self.assertIn("Only suggest subscriptions for streaming.", prompt)
        tx_call = next(c for c in self.api.calls if c["path"] == "/api/transactions")
        self.assertEqual(tx_call["params"]["uncategorized"], "true")
        self.assertEqual(tx_call["params"]["limit"], 100)

    def test_ai_timeout_setting_reaches_the_completion_request(self):
        self.api.ai_replies = [ai_json([])]

        def settings_with(value, tag):
            return {
                "collection": "settings", "key": "config", "version": 1,
                "data": {"ai_timeout_seconds": value, "guidance": tag},
            }

        def completion_call():
            calls = [c for c in self.api.calls if c["path"] == "/api/plugin-ai/complete"]
            return calls[-1]

        self.api.records[("settings", "config")] = settings_with(120, "one")
        run = self.analyze()
        self.assertEqual(run["status"], "done")
        call = completion_call()
        self.assertEqual(call["body"]["timeout_seconds"], 120)
        # The plugin waits a little longer than the time it asks the AI for.
        self.assertEqual(call["timeout"], 130)

        # Changed guidance makes the transactions eligible for review again.
        self.api.ai_replies = [ai_json([])]
        self.api.records[("settings", "config")] = settings_with(5000, "two")
        self.assertEqual(self.analyze()["status"], "done")
        self.assertEqual(completion_call()["body"]["timeout_seconds"], 600)

        self.api.ai_replies = [ai_json([])]
        self.api.records[("settings", "config")] = settings_with("nonsense", "three")
        self.assertEqual(self.analyze()["status"], "done")
        self.assertEqual(completion_call()["body"]["timeout_seconds"], 45)

        # No record at all: the default of 45 seconds applies.
        self.api.ai_replies = [ai_json([])]
        self.api.records.pop(("settings", "config"))
        self.assertEqual(self.analyze()["status"], "done")
        self.assertEqual(completion_call()["body"]["timeout_seconds"], 45)

    def test_a_second_run_does_not_repeat_seen_suggestions_and_learns_from_decisions(self):
        first = [
            {"transaction_id": "t-1", "field": "category", "category_id": "c-subs", "confidence": 92, "reason": "subs"},
            {"transaction_id": "t-1", "field": "payee", "payee_id": "p-netflix", "confidence": 88, "reason": "merchant"},
        ]
        self.api.ai_replies = [ai_json(first)]
        self.analyze()
        docs = {d["field"] + ":" + d["transaction_id"]: d for d in self.api.suggestion_docs()}
        # Accept the category suggestion with feedback; decline the payee one with a reason.
        result = mod.apply_suggestion(
            self.api, {"suggestion_id": docs["category:t-1"]["id"], "feedback": "Yes, streaming is a subscription"}
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["suggestion"]["status"], "accepted")
        self.assertEqual(self.api.transactions[0]["category_id"], "c-subs")
        declined = mod.decline_suggestion(
            self.api, {"suggestion_id": docs["payee:t-1"]["id"], "feedback": "Leave the payee empty for now"}
        )
        self.assertEqual(declined["suggestion"]["status"], "declined")
        self.assertEqual(self.api.transactions[0]["payee_id"], None)

        # Next run: the AI repeats them plus one new suggestion; seen pairs are dropped.
        self.api.ai_replies = [
            ai_json(
                first
                + [
                    {"transaction_id": "t-1", "field": "description", "value": "Netflix", "confidence": 85,
                     "reason": "cleaner description"},
                ]
            )
        ]
        run = self.analyze()
        self.assertEqual(run["suggested"], 1)
        prompt = self.api.prompts()[-1]
        self.assertIn('category -> "Subscriptions (Leisure)" | accepted', prompt)
        self.assertIn('person wrote: "Yes, streaming is a subscription"', prompt)
        self.assertIn('payee -> "Netflix" | declined', prompt)
        self.assertIn('person wrote: "Leave the payee empty for now"', prompt)

        # The new description suggestion now appears; older transactions stay blocked for those fields.
        fresh = [d for d in self.api.suggestion_docs() if d["status"] == "pending"]
        self.assertEqual([(d["transaction_id"], d["field"]) for d in fresh], [("t-1", "description")])

    def test_analysis_without_candidates_is_a_clean_empty_run(self):
        self.api.records[("settings", "config")] = {
            "collection": "settings", "key": "config", "version": 1,
            "data": {"fields": ["category"]}, "created_at": "x", "updated_at": "x",
        }
        self.api.transactions = []
        run = self.analyze()
        self.assertEqual((run["status"], run["scanned"], run["suggested"]), ("done", 0, 0))
        self.assertEqual(self.api.prompts(), [])

    def test_ai_failures_are_recorded_and_reported_clearly(self):
        self.api.ai_replies = ["I cannot answer that"]
        with self.assertRaises(ValueError) as raised:
            self.analyze()
        self.assertIn("JSON list of suggestions", str(raised.exception))
        runs = self.api.docs("runs")
        self.assertEqual(runs[0]["status"], "failed")
        self.assertIn("JSON", runs[0]["error"])

        other = FakeApi(ai_error=mod.ApiError(409, "No AI agent is available."))
        with self.assertRaises(ValueError) as raised:
            self.analyze(lambda: other)
        self.assertIn("No AI agent is available", str(raised.exception))
        self.assertEqual(other.docs("runs")[0]["status"], "failed")

        limited = FakeApi(ai_error=mod.ApiError(429, "LLM provider is rate-limiting. Slow down."))
        with self.assertRaises(ValueError) as raised:
            self.analyze(lambda: limited)
        self.assertIn("rate-limiting", str(raised.exception))

    def test_plugin_actions_and_routine_dispatch(self):
        plugin = mod.Plugin()
        self.api.ai_replies = [ai_json([])]
        self.api.transactions = []
        result = plugin.action({"name": "analyze", "args": {}}, context())
        self.assertTrue(result["ok"])
        self.assertEqual(result["run"]["status"], "done")
        seed_schedule(self.api, {"enabled": True, "cron": "* * * * *"})
        out = plugin.routine(
            {"routine": "analyze", "state": {"runs": 1}, "scheduled": True, "now": "2026-12-19T12:00:05Z"},
            context(),
        )
        state = out["state"]
        self.assertEqual(state["runs"], 1)
        self.assertEqual(state["last_status"], "done")
        self.assertEqual(out["next_run_at"], "2026-12-19T12:01:00Z")
        with self.assertRaises(ValueError):
            plugin.action({"name": "unknown"}, context())

    def test_routine_ai_failure_is_retried_and_unexpected_failures_raise(self):
        plugin = mod.Plugin()
        seed_schedule(self.api, {"enabled": True, "cron": "* * * * *"})
        self.api.ai_replies = ["bad answer"]
        params = {"routine": "analyze", "state": {}, "scheduled": True, "now": "2026-12-19T12:00:05Z"}
        out = plugin.routine(params, context())
        self.assertEqual(out["state"]["last_status"], "failed")
        self.assertEqual(out["next_run_at"], "2026-12-19T12:01:05Z")
        self.assertEqual(self.api.docs("runs")[0]["status"], "failed")

        # An unexpected failure (not an AI answer problem) goes back to Securo's backoff.
        reset_schedule_state(self.api)
        def broken(api):
            raise RuntimeError("settings unavailable")
        original = mod.load_settings
        mod.load_settings = broken
        try:
            with self.assertRaises(RuntimeError):
                plugin.routine(
                    {"routine": "analyze", "state": {}, "scheduled": True, "now": "2026-12-19T12:01:10Z"},
                    context(),
                )
        finally:
            mod.load_settings = original
        self.assertEqual(self.api.docs("runs")[-1]["status"], "failed")


class DecideTests(PluginTestCase):
    def _seed(self, suggestion):
        sid = suggestion.get("id", "sug-1")
        self.api.request(
            "PUT", f"/plugin-store/suggestions/{sid}",
            body={"data": dict(suggestion, id=sid, status="pending")},
        )

    def test_apply_existing_category_and_guard_against_double_decisions(self):
        self._seed(
            {
                "transaction_id": "t-1", "field": "category", "transaction": {"description": "NETFLIX.COM 1234"},
                "current": {"kind": "none", "category_id": None},
                "proposed": {"kind": "existing", "category_id": "c-subs", "category_name": "Subscriptions",
                             "group_id": "g-fun", "group_name": "Leisure"},
                "confidence": 90, "reason": "subs", "created_at": "x",
            }
        )
        result = mod.apply_suggestion(self.api, {"suggestion_id": "sug-1", "feedback": "right"})
        self.assertEqual(result["suggestion"]["status"], "accepted")
        self.assertEqual(result["suggestion"]["feedback"], "right")
        self.assertTrue(result["suggestion"]["applied"])
        self.assertEqual(self.api.transactions[0]["category_id"], "c-subs")
        self.assertEqual(result["suggestion"]["transaction"]["description"], "NETFLIX.COM 1234")
        with self.assertRaises(ValueError):
            mod.apply_suggestion(self.api, {"suggestion_id": "sug-1"})

    def test_apply_with_a_correction_uses_the_persons_choice(self):
        self._seed(
            {
                "transaction_id": "t-1", "field": "category", "transaction": {"description": "NETFLIX.COM 1234"},
                "current": {"kind": "none"}, "proposed": {"kind": "existing", "category_id": "c-subs",
                                                           "category_name": "Subscriptions"},
                "confidence": 70, "reason": "maybe", "created_at": "x",
            }
        )
        correction = {"kind": "existing", "category_id": "c-groceries", "category_name": "Groceries"}
        result = mod.apply_suggestion(self.api, {"suggestion_id": "sug-1", "proposed": correction, "feedback": "not subs"})
        self.assertEqual(self.api.transactions[0]["category_id"], "c-groceries")
        self.assertEqual(result["suggestion"]["proposed"]["category_id"], "c-groceries")
        self.assertEqual(result["suggestion"]["proposed"]["category_name"], "Groceries")

    def test_apply_new_category_creates_it_in_the_chosen_group(self):
        self._seed(
            {
                "transaction_id": "t-2", "field": "category", "transaction": {"description": "UBER TRIP 88"},
                "current": {"kind": "existing", "category_id": "c-restaurants"},
                "proposed": {"kind": "new", "name": "Taxi", "group_id": "g-food", "group_name": "Food"},
                "confidence": 82, "reason": "taxi rides", "created_at": "x",
            }
        )
        result = mod.apply_suggestion(self.api, {"suggestion_id": "sug-1"})
        applied = result["suggestion"]["proposed"]
        self.assertEqual(applied["kind"], "existing")
        self.assertEqual(applied["category_name"], "Taxi")
        self.assertEqual(applied["group_name"], "Food")
        self.assertEqual(self.api.transactions[1]["category_id"], applied["category_id"])
        created = [c for g in self.api.groups for c in g["categories"] if c["name"] == "Taxi"]
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0]["group_id"], "g-food")

    def test_apply_new_payee_creates_or_reuses_one(self):
        self._seed(
            {
                "transaction_id": "t-2", "field": "payee", "transaction": {"description": "UBER TRIP 88"},
                "current": {"kind": "existing", "payee_id": "p-uber", "payee_name": "Uber"},
                "proposed": {"kind": "new", "payee_name": "Uber Eats"},
                "confidence": 80, "reason": "food delivery", "created_at": "x",
            }
        )
        result = mod.apply_suggestion(self.api, {"suggestion_id": "sug-1"})
        applied = result["suggestion"]["proposed"]
        self.assertEqual(applied["kind"], "existing")
        self.assertEqual(applied["payee_name"], "Uber Eats")
        self.assertEqual(self.api.transactions[1]["payee_id"], applied["payee_id"])
        self.assertTrue(any(p["name"] == "Uber Eats" for p in self.api.payees))

        # A payee name that already exists links to it instead of duplicating.
        self._seed(
            {
                "id": "sug-2", "transaction_id": "t-1", "field": "payee", "transaction": {"description": "NETFLIX"},
                "current": {"kind": "none"}, "proposed": {"kind": "new", "payee_name": "Netflix"},
                "confidence": 90, "reason": "merchant", "created_at": "x",
            }
        )
        linked = mod.apply_suggestion(self.api, {"suggestion_id": "sug-2"})
        self.assertEqual(linked["suggestion"]["proposed"], {"kind": "existing", "payee_id": "p-netflix", "payee_name": "Netflix"})
        self.assertEqual(self.api.transactions[0]["payee_id"], "p-netflix")
        self.assertEqual(len([p for p in self.api.payees if p["name"] == "Netflix"]), 1)

    def test_apply_description_and_notes(self):
        for field, current, proposed, expected in [
            ("description", "NETFLIX.COM 1234", {"value": "Netflix subscription"}, "Netflix subscription"),
            ("notes", "", {"value": "Shared with Ana"}, "Shared with Ana"),
        ]:
            self._seed(
                {
                    "id": f"sug-{field}", "transaction_id": "t-1", "field": field,
                    "transaction": {"description": "NETFLIX.COM 1234"}, "current": {"value": current},
                    "proposed": proposed, "confidence": 80, "reason": "cleaner", "created_at": "x",
                }
            )
            result = mod.apply_suggestion(self.api, {"suggestion_id": f"sug-{field}"})
            self.assertEqual(result["suggestion"]["status"], "accepted")
            self.assertEqual(self.api.transactions[0][field], expected)

        self._seed(
            {
                "id": "sug-empty", "transaction_id": "t-1", "field": "description",
                "transaction": {"description": "x"}, "current": {"value": "Netflix subscription"},
                "proposed": {"value": "   "}, "confidence": 80, "reason": "x", "created_at": "x",
            }
        )
        with self.assertRaises(ValueError):
            mod.apply_suggestion(self.api, {"suggestion_id": "sug-empty"})

    def test_decline_keeps_the_transaction_and_stores_feedback(self):
        self._seed(
            {
                "transaction_id": "t-2", "field": "category", "transaction": {"description": "UBER TRIP 88"},
                "current": {"kind": "existing", "category_id": "c-restaurants"},
                "proposed": {"kind": "existing", "category_id": "c-groceries", "category_name": "Groceries"},
                "confidence": 65, "reason": "unlikely", "created_at": "x",
            }
        )
        before = copy.deepcopy(self.api.transactions[1])
        result = mod.decline_suggestion(self.api, {"suggestion_id": "sug-1", "feedback": "Restaurants is right"})
        self.assertEqual(result["suggestion"]["status"], "declined")
        self.assertEqual(result["suggestion"]["feedback"], "Restaurants is right")
        self.assertEqual(self.api.transactions[1], before)
        with self.assertRaises(ValueError):
            mod.decline_suggestion(self.api, {"suggestion_id": "sug-1"})
        with self.assertRaises(ValueError):
            mod.decline_suggestion(self.api, {"suggestion_id": "missing"})


if __name__ == "__main__":
    unittest.main()
