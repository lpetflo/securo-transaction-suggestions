"""Interrupted runs, limits and edits made in the meantime (stdlib unittest)."""
from __future__ import annotations

import io
import json
import sys
import urllib.error
from datetime import timedelta
from pathlib import Path

TESTS = Path(__file__).resolve().parent
for folder in (TESTS.parent, TESTS):
    if str(folder) not in sys.path:
        sys.path.insert(0, str(folder))

from suggestions import plugin as mod  # noqa: E402
from test_plugin import FakeApi, PluginTestCase, ai_json, seed_schedule  # noqa: E402
from test_scheduler import SchedulerTestCase, make_tx  # noqa: E402


def suggest(tx_id, field="category", **over):
    item = {"transaction_id": tx_id, "field": field, "confidence": 95, "reason": "because"}
    item.update({"category_id": "c-groceries"} if field == "category" else {}, **over)
    return item


class CronRetryTests(SchedulerTestCase):
    """A cron time without a window: one run, retried a few times, never lost and never endless."""

    def start(self, cron="0 2 * * *"):
        seed_schedule(self.api, {"enabled": True, "cron": cron})
        self.clock.at("2026-12-19T12:03:00Z")  # not on a cron time, which would run at once
        self.routine()

    def run_for(self, hours):
        """Call the routine whenever it asked to be woken, as Securo does."""
        end = self.clock.moment + timedelta(hours=hours)
        while self.clock.moment < end:
            out = self.routine()
            wake = mod._sched().parse_iso(out.get("next_run_at"))
            heartbeat = self.clock.moment + timedelta(minutes=15)
            soonest = self.clock.moment + timedelta(minutes=1)
            self.clock.at(max(soonest, min(heartbeat, wake or heartbeat)))

    def fail_transactions(self, *errors):
        original, left = self.api.request, list(errors)

        def request(method, path, **kwargs):
            if path == "/api/transactions" and left:
                raise left.pop(0)
            return original(method, path, **kwargs)

        self.api.request = request

    def test_securo_unreachable_for_a_moment_is_retried_a_minute_later(self):
        self.start()
        self.api.ai_replies = [ai_json([])]
        self.fail_transactions(mod.ApiError(503, "Service Unavailable"))
        self.clock.at("2026-12-20T02:00:00Z")
        self.assertEqual(self.routine()["next_run_at"], "2026-12-20T02:01:00Z")
        self.clock.at("2026-12-20T02:01:00Z")
        self.assertEqual(self.routine()["next_run_at"], "2026-12-21T02:00:00Z")
        self.assertEqual(len(self.api.prompts()), 1)
        self.assertEqual(self.stored_state()["phase"], "idle")

    def test_an_unexpected_failure_is_reported_and_the_run_is_caught_up(self):
        self.start()
        self.api.ai_replies = [ai_json([])]
        self.fail_transactions(ConnectionResetError("reset"))
        self.clock.at("2026-12-20T02:00:00Z")
        with self.assertRaises(RuntimeError):
            self.routine()
        # Securo backs a failed routine off by itself; whenever it calls next, the run happens.
        self.clock.at("2026-12-20T02:31:00Z")
        self.routine()
        self.assertEqual(len(self.api.prompts()), 1)

    def test_retries_end_and_the_next_cron_time_starts_afresh(self):
        self.start()
        self.api.ai_error = mod.ApiError(502, "LLM provider error")
        self.clock.at("2026-12-20T02:00:00Z")
        self.run_for(23)
        self.assertEqual(len(self.api.prompts()), 1 + mod.MAX_SINGLE_RETRIES)
        state = self.stored_state()
        self.assertEqual((state["phase"], state["next_run_at"]), ("config_error", "2026-12-21T02:00:00Z"))
        self.assertIn("LLM provider error", state["last_error"])
        self.api.ai_error, self.api.ai_replies = None, [ai_json([])]
        self.clock.at("2026-12-21T02:00:00Z")
        self.routine()
        self.assertEqual(self.stored_state()["phase"], "idle")

    def test_rejected_credentials_are_not_retried(self):
        self.start()
        self.api.ai_error = mod.ApiError(502, "LLM provider rejected the credentials.", code="auth")
        self.clock.at("2026-12-20T02:00:00Z")
        self.run_for(23)
        self.assertEqual(len(self.api.prompts()), 1)

    def test_a_frequent_cron_does_not_ask_a_refusing_provider_every_time(self):
        self.start(cron="*/5 * * * *")
        self.api.ai_error = mod.ApiError(502, "LLM provider rejected the credentials.", code="auth")
        self.clock.at("2026-12-20T02:00:00Z")
        self.run_for(6)
        self.assertEqual(len(self.api.prompts()), 12)  # every half hour, not 72 times

    def test_a_missing_agent_does_not_hold_back_the_next_cron_time(self):
        self.start(cron="*/5 * * * *")
        self.api.ai_error = mod.ApiError(409, "No AI agent is available.")
        self.clock.at("2026-12-20T02:00:00Z")
        self.assertEqual(self.routine()["next_run_at"], "2026-12-20T02:05:00Z")


class WindowBudgetTests(SchedulerTestCase):
    def test_no_batch_starts_with_too_little_budget_left(self):
        self.seed_config(max_transactions=5)
        self.api.transactions = [make_tx(f"t-{i}", "2026-12-19", f"Shop {i}") for i in range(60)]
        self.api.ai_replies = [ai_json([])] * 20
        self.setup_due_window()
        self.clock.at("2026-12-19T22:30:00Z")
        self.api.on_ai = lambda: self.clock.advance(156)  # three batches leave 12 of 480 seconds
        out = self.routine()
        state = self.stored_state()
        self.assertEqual((state["phase"], state["last_error"]), ("in_window", None))
        self.assertEqual(state["cycle"]["batches"], 3)
        self.assertEqual(out["next_run_at"], mod._iso(self.clock.moment))

    def test_every_time_limit_sent_is_one_securo_accepts(self):
        self.api.ai_replies = [ai_json([])]
        mod.analyze_batch(self.api, None, trigger="routine", deadline=self.clock.monotonic() + 12)
        body = next(c["body"] for c in self.api.calls if c["path"] == "/api/plugin-ai/complete")
        self.assertEqual(body["timeout_seconds"], 10)


class ChangedInTheMeantimeTests(PluginTestCase):
    def suggestion(self, item):
        self.api.ai_replies = [ai_json([item])]
        self.analyze()
        return self.api.docs("suggestions")[0]["id"]

    def test_a_category_set_by_hand_is_not_overwritten(self):
        sid = self.suggestion(suggest("t-1"))
        self.api.transactions[0]["category_id"] = "c-subs"
        result = mod.apply_suggestion(self.api, {"suggestion_id": sid})
        self.assertEqual((result["ok"], result["changed"]), (False, True))
        self.assertEqual(self.api.transactions[0]["category_id"], "c-subs")
        stored = self.api.docs("suggestions")[0]
        self.assertEqual(stored["status"], "pending")
        self.assertEqual(
            (stored["current"]["category_name"], stored["current"]["group_name"]), ("Subscriptions", "Leisure")
        )
        # Accepting it again, now that the card shows the new value, applies it.
        result = mod.apply_suggestion(self.api, {"suggestion_id": sid})
        self.assertTrue(result["ok"])
        self.assertEqual(self.api.transactions[0]["category_id"], "c-groceries")

    def test_payee_description_and_notes_are_checked_too(self):
        for field, item, change in (
            ("payee", {"payee_id": "p-netflix"}, {"payee_id": "p-uber", "payee_name": "Uber"}),
            ("description", {"value": "Netflix"}, {"description": "My streaming"}),
            ("notes", {"value": "Annual"}, {"notes": "Shared with Ana"}),
        ):
            with self.subTest(field=field):
                self.api = FakeApi()
                sid = self.suggestion(suggest("t-1", field, **item))
                self.api.transactions[0].update(change)
                self.assertTrue(mod.apply_suggestion(self.api, {"suggestion_id": sid})["changed"])
                self.assertEqual([c for c in self.api.calls if c["method"] == "PATCH"], [])

    def test_the_same_value_set_by_hand_and_other_fields_are_no_conflict(self):
        sid = self.suggestion(suggest("t-1"))
        self.api.transactions[0].update(category_id="c-groceries", description="Renamed")
        self.assertTrue(mod.apply_suggestion(self.api, {"suggestion_id": sid})["ok"])


class SplitTransactionTests(PluginTestCase):
    def test_a_category_split_gets_no_category_suggestion_and_is_not_first(self):
        split = make_tx("t-split", "2026-12-19", "Supermarket", has_category_lines=True,
                        category_lines=[{"category_id": "c-groceries"}])
        self.api.transactions = [split, make_tx("t-open", "2026-12-18", "Kiosk")]
        self.api.ai_replies = [ai_json([suggest("t-split"), suggest("t-split", "notes", value="Weekly shop")])]
        self.analyze()
        self.assertEqual(
            [(s["transaction_id"], s["field"]) for s in self.api.docs("suggestions")], [("t-split", "notes")]
        )
        prompt = self.api.prompts()[0]
        self.assertLess(prompt.index("- t-open"), prompt.index("- t-split"))
        self.assertIn("split across several categories", prompt)

    def test_nothing_is_asked_when_only_categories_are_reviewed(self):
        mod.store_put(self.api, "settings", "config", {"fields": ["category"]})
        self.api.transactions = [make_tx("t-split", "2026-12-19", "Supermarket", has_category_lines=True)]
        self.assertEqual(self.analyze()["scanned"], 0)
        self.assertEqual(self.api.prompts(), [])


class ManySuggestionsTests(SchedulerTestCase):
    def seed(self, count, stamp):
        for i in range(count):
            key = f"sug_{stamp(i)}_{i:08x}"
            mod.store_put(self.api, "suggestions", key, {
                "id": key, "transaction_id": f"old-{i}", "field": "category", "status": "pending",
            })

    def test_all_are_listed_whatever_time_they_were_created(self):
        spreads = {
            "one second": lambda i: f"20261201T02{i // 400:02d}00",
            "one night": lambda i: f"20261201T{i % 6:02d}{i % 60:02d}{i % 59:02d}",
            "two years": lambda i: f"202{5 + i % 2}{1 + i % 12:02d}{1 + i % 28:02d}T020000",
        }
        for name, stamp in spreads.items():
            with self.subTest(spread=name):
                self.api = FakeApi()
                self.seed(1300, stamp)
                self.api.calls.clear()
                rows = mod.store_list_all(self.api, "suggestions", "sug")
                keys = [r["key"] for r in rows]
                self.assertEqual(keys, sorted(k for c, k in self.api.records if c == "suggestions"))
                self.assertLess(len(self.api.calls), 150)

    def test_a_pair_beyond_the_first_500_is_not_suggested_twice(self):
        self.seed_config(fields=["category"])
        self.seed(500, lambda i: f"20261201T{i:06d}")
        self.api.transactions = [make_tx("t-new", "2026-12-19", "New shop")]
        self.api.ai_replies = [ai_json([suggest("t-new")])] * 3
        for _ in range(3):
            self.analyze()
            self.clock.advance(60)
        found = [s for s in self.api.docs("suggestions") if s["transaction_id"] == "t-new"]
        self.assertEqual(len(found), 1)
        self.assertEqual(len(self.api.prompts()), 1)


class LongPromptTests(PluginTestCase):
    def fill(self, transactions=25, notes=150):
        self.api.payees = [{"id": f"{i:036d}", "name": f"Some Merchant GmbH {i}", "source": "manual"} for i in range(300)]
        self.api.groups = [{
            "id": f"{g:036d}", "name": f"Group {g}", "is_hidden": False,
            "categories": [{"id": f"{g * 100 + c:036d}", "name": f"Category {c}", "group_id": f"{g:036d}"} for c in range(9)],
        } for g in range(12)]
        self.api.transactions = [
            make_tx(f"{i:036d}", "2026-12-19", "SEPA Lastschrift " + "0123456789 " * 17, notes="n" * notes)
            for i in range(transactions)
        ]
        for i in range(60):
            mod.store_put(self.api, "suggestions", f"sug_x{i:03d}", {
                "transaction_id": f"old-{i}", "field": "payee", "status": "declined",
                "decided_at": "2026-12-10T00:00:00Z", "feedback": "f" * 240,
                "transaction": {"description": "d" * 80, "payee_name": "p" * 60},
                "proposed": {"kind": "existing", "payee_name": "q" * 60},
            })

    def settings(self, **over):
        mod.store_put(self.api, "settings", "config", {"max_transactions": 25, "guidance": "g" * 2000, **over})

    def test_context_is_shortened_before_transactions_are_left_out(self):
        self.fill()
        self.settings()
        self.api.ai_replies = [ai_json([])]
        self.assertEqual(self.analyze()["scanned"], 25)
        self.assertLessEqual(len(self.api.prompts()[0]), mod.MAX_PROMPT_CHARS)

    def test_transactions_that_do_not_fit_wait_for_the_next_batch(self):
        self.fill()
        self.settings()
        self.api.ai_replies = [ai_json([])] * 9
        original, mod.MAX_PROMPT_CHARS = mod.MAX_PROMPT_CHARS, 24000
        try:
            run, more = mod.analyze_batch(self.api, None, trigger="action")
            self.assertTrue(0 < run["scanned"] < 25)
            self.assertTrue(more)
            self.assertEqual(len(self.api.docs("reviewed")), run["scanned"])
            total = run["scanned"]
            while more:
                run, more = mod.analyze_batch(self.api, None, trigger="action")
                total += run["scanned"]
        finally:
            mod.MAX_PROMPT_CHARS = original
        self.assertEqual(total, 25)
        self.assertTrue(all(len(p) <= 24000 for p in self.api.prompts()))


class CutOffAnswerTests(SchedulerTestCase):
    def test_complete_suggestions_are_kept_and_the_rest_is_asked_again(self):
        self.seed_config(fields=["category"])
        self.api.transactions = [make_tx(f"t-{i}", "2026-12-19", f"Shop {i}") for i in range(3)]
        cut = ai_json([suggest("t-0"), suggest("t-1"), suggest("t-2")])[:-30]
        self.api.ai_replies = ["```json\n" + cut, ai_json([])]
        run, more = mod.analyze_batch(self.api, None, trigger="action")
        self.assertEqual((run["status"], run["suggested"], more), ("done", 2, True))
        self.assertEqual(self.api.docs("reviewed"), [])
        run, more = mod.analyze_batch(self.api, None, trigger="action")
        self.assertEqual((run["scanned"], more), (1, False))
        self.assertIn("- t-2", self.api.prompts()[1])

    def test_nothing_usable_is_a_failure_so_a_window_never_spins(self):
        self.setup_due_window()
        self.clock.at("2026-12-19T03:00:00Z")
        for text in ('{"suggestions": [{"transaction_id": "t-1", "fie', '{"suggestions": ['):
            with self.subTest(text=text):
                self.api.ai_replies = [text]
                with self.assertRaisesRegex(mod.AnalyzeRetryable, "cut off"):
                    mod.analyze_batch(self.api, None, trigger="action")
        self.api.ai_replies = ['{"suggestions": ['] * 5
        before = len(self.api.prompts())
        self.assertEqual(self.routine()["next_run_at"], "2026-12-19T03:01:00Z")
        self.assertEqual(len(self.api.prompts()), before + 1)

    def test_an_answer_without_a_list_still_says_so(self):
        self.api.ai_replies = ["I can't help with that."]
        with self.assertRaisesRegex(mod.AnalyzeRetryable, "JSON list"):
            mod.analyze_batch(self.api, None, trigger="action")


class ErrorDetailTests(PluginTestCase):
    def test_the_code_securo_names_is_read(self):
        def detail(body):
            with urllib.error.HTTPError("u", 502, "m", {}, io.BytesIO(json.dumps(body).encode())) as error:
                return mod._error_detail(error)

        self.assertEqual(detail({"detail": {"code": "auth", "message": "Rejected"}}), ("Rejected", "auth"))
        self.assertEqual(detail({"detail": "Not found"}), ("Not found", None))
        self.assertEqual(detail({"detail": [{"msg": "too long"}]}), ("too long", None))
