"""Scheduling, looping, retries and reviewed-progress tests for the plugin (stdlib unittest)."""
from __future__ import annotations

import copy
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
TESTS = Path(__file__).resolve().parent
if str(TESTS) not in sys.path:
    sys.path.insert(0, str(TESTS))

from suggestions import plugin as mod  # noqa: E402
from test_plugin import (  # noqa: E402
    FakeApi, PluginTestCase, TRANSACTIONS, ai_json, context, seed_schedule,
)


def make_tx(tx_id, day, description, **over):
    tx = {
        "id": tx_id, "date": day, "amount": "-10.00", "currency": "USD", "type": "debit",
        "description": description, "payee": None, "payee_id": None, "payee_name": None,
        "category_id": None, "category": None, "notes": "", "splits": [], "transfer_pair_id": None,
    }
    tx.update(over)
    return tx


class Clock:
    def __init__(self, start):
        self.moment = self._parse(start)
        self.mono = 1000.0

    @staticmethod
    def _parse(value):
        if isinstance(value, datetime):
            return value
        return datetime.fromisoformat(value.replace("Z", "+00:00"))

    def now(self):
        return self.moment

    def monotonic(self):
        return self.mono

    def at(self, value):
        self.moment = self._parse(value)

    def advance(self, seconds=0, mono=None):
        self.moment += timedelta(seconds=seconds)
        self.mono += seconds if mono is None else mono


class SchedulerTestCase(PluginTestCase):
    def setUp(self):
        super().setUp()
        self.clock = Clock("2026-12-19T12:00:00Z")
        self._orig_now = mod._utc_now
        self._orig_mono = mod._monotonic
        mod._utc_now = self.clock.now
        mod._monotonic = self.clock.monotonic

    def tearDown(self):
        mod._utc_now = self._orig_now
        mod._monotonic = self._orig_mono
        super().tearDown()

    def routine(self, *, scheduled=True, state=None):
        params = {
            "routine": "analyze",
            "state": dict(state or {}),
            "scheduled": scheduled,
            "now": mod._iso(self.clock.moment),
        }
        return mod.Plugin().routine(params, context())

    def seed_config(self, **data):
        seed_schedule(self.api, data, key="config")

    def stored_state(self):
        return mod.load_schedule_state(self.api)

    def setup_due_window(self, start="22:00", end="06:00", cron=""):
        seed_schedule(self.api, {
            "enabled": True, "cron": cron, "window_enabled": True,
            "window_start": start, "window_end": end,
        })


class DisabledAndConfigTests(SchedulerTestCase):
    def test_disabled_schedule_runs_nothing_and_returns_no_hint(self):
        self.clock.at("2026-12-19T12:00:00Z")
        seed_schedule(self.api, {"enabled": False, "cron": "0 2 * * *"})
        out = self.routine()
        self.assertEqual(self.api.prompts(), [])
        self.assertEqual(self.api.docs("runs"), [])
        self.assertNotIn("next_run_at", out)
        state = self.stored_state()
        self.assertEqual(state["phase"], "disabled")
        self.assertIsNone(state["next_run_at"])

    def test_invalid_schedule_is_a_config_error_without_ai_calls(self):
        self.clock.at("2026-12-19T12:00:00Z")
        seed_schedule(self.api, {"enabled": True, "cron": "not a cron"})
        out = self.routine()
        self.assertEqual(self.api.prompts(), [])
        self.assertNotIn("next_run_at", out)
        state = self.stored_state()
        self.assertEqual(state["phase"], "config_error")
        self.assertEqual(state["last_error"], "invalid_cron")

        seed_schedule(self.api, {"enabled": True, "cron": "", "window_enabled": False})
        self.routine()
        self.assertEqual(self.stored_state()["last_error"], "needs_trigger")
        seed_schedule(self.api, {
            "enabled": True, "cron": "", "window_enabled": True,
            "window_start": "09:00", "window_end": "09:00",
        })
        self.routine()
        self.assertEqual(self.stored_state()["last_error"], "invalid_window")

    def test_changing_the_schedule_activates_from_now_without_catch_up(self):
        self.clock.at("2026-12-19T12:03:00Z")
        seed_schedule(self.api, {"enabled": True, "cron": "*/5 * * * *"})
        out = self.routine()
        self.assertEqual(out["next_run_at"], "2026-12-19T12:05:00Z")
        self.assertEqual(self.api.docs("runs"), [])
        self.assertEqual(self.stored_state()["last_slot"], "2026-12-19T12:00:00Z")

        # Saving a new cron later never replays an occurrence from before the save.
        self.clock.at("2026-12-19T12:04:00Z")
        seed_schedule(self.api, {"enabled": True, "cron": "0 2 * * *"})
        out = self.routine()
        self.assertEqual(out["next_run_at"], "2026-12-20T02:00:00Z")
        self.assertEqual(self.api.docs("runs"), [])
        self.assertEqual(self.stored_state()["last_slot"], "2026-12-19T02:00:00Z")


class CronOnlyTests(SchedulerTestCase):
    def test_a_cron_occurrence_runs_one_batch_and_the_same_slot_never_repeats(self):
        seed_schedule(self.api, {"enabled": True, "cron": "*/5 * * * *"})
        self.clock.at("2026-12-19T12:03:00Z")
        out = self.routine()
        self.assertEqual(out["next_run_at"], "2026-12-19T12:05:00Z")
        self.assertEqual(self.api.docs("runs"), [])

        self.clock.at("2026-12-19T12:05:00Z")
        self.api.ai_replies = [ai_json([])]
        out = self.routine()
        self.assertEqual(len(self.api.docs("runs")), 1)
        self.assertEqual(len(self.api.prompts()), 1)
        self.assertEqual(out["next_run_at"], "2026-12-19T12:10:00Z")

        self.clock.at("2026-12-19T12:05:40Z")
        out = self.routine()
        self.assertEqual(len(self.api.docs("runs")), 1)
        self.assertEqual(len(self.api.prompts()), 1)
        self.assertEqual(out["next_run_at"], "2026-12-19T12:10:00Z")

    def test_missed_occurrences_coalesce_into_one_batch(self):
        seed_schedule(self.api, {"enabled": True, "cron": "*/5 * * * *"})
        self.clock.at("2026-12-19T12:05:00Z")
        self.api.ai_replies = [ai_json([])]
        self.routine()
        self.assertEqual(len(self.api.docs("runs")), 1)
        # The worker was down across 12:10, 12:15 and 12:20.
        self.clock.at("2026-12-19T12:21:30Z")
        out = self.routine()
        self.assertEqual(len(self.api.docs("runs")), 2)
        self.assertEqual(out["next_run_at"], "2026-12-19T12:25:00Z")
        self.assertEqual(self.stored_state()["last_slot"], "2026-12-19T12:20:00Z")
        self.assertEqual(self.stored_state()["last_status"], "done")

    def test_cron_outside_the_window_is_skipped_and_consumed(self):
        self.setup_due_window(cron="* * * * *")
        self.clock.at("2026-12-19T12:00:30Z")
        out = self.routine()
        self.assertEqual(self.api.docs("runs"), [])
        self.assertEqual(out["next_run_at"], "2026-12-19T22:00:00Z")
        state = self.stored_state()
        self.assertEqual(state["last_slot"], "2026-12-19T12:00:00Z")
        self.assertEqual(state["last_skipped_at"], "2026-12-19T12:00:00Z")

        self.clock.at("2026-12-19T22:00:05Z")
        self.api.ai_replies = [ai_json([])]
        out = self.routine()
        self.assertEqual(len(self.api.docs("runs")), 1)
        state = self.stored_state()
        self.assertEqual(state["last_cycle"]["outcome"], "exhausted")
        self.assertEqual(out["next_run_at"], "2026-12-19T22:01:00Z")

    def test_forced_run_does_not_consume_the_cron_slot(self):
        self.clock.at("2026-12-19T01:00:00Z")
        seed_schedule(self.api, {"enabled": True, "cron": "0 2 * * *"})
        out = self.routine()
        self.assertEqual(self.stored_state()["last_slot"], "2026-12-18T02:00:00Z")
        self.assertEqual(out["next_run_at"], "2026-12-19T02:00:00Z")

        # The plugin page's Analyze button does not touch the schedule state.
        self.api.ai_replies = [ai_json([])]
        result = mod.Plugin().action({"name": "analyze", "args": {}}, context())
        self.assertEqual(result["run"]["status"], "done")
        self.assertEqual(len(self.api.prompts()), 1)
        self.assertEqual(self.stored_state()["last_slot"], "2026-12-18T02:00:00Z")

        # "Run now" from Securo (scheduled=False) runs one batch but leaves the slot untouched.
        self.clock.at("2026-12-19T02:00:00Z")
        out = self.routine(scheduled=False)
        self.assertEqual(self.stored_state()["last_slot"], "2026-12-18T02:00:00Z")
        self.assertEqual(out["next_run_at"], "2026-12-19T02:00:00Z")
        runs_after_manual = len(self.api.docs("runs"))
        self.assertEqual(runs_after_manual, 2)

        self.clock.at("2026-12-19T02:00:10Z")
        out = self.routine()
        self.assertEqual(len(self.api.docs("runs")), runs_after_manual + 1)
        self.assertEqual(self.stored_state()["last_slot"], "2026-12-19T02:00:00Z")
        self.assertEqual(out["next_run_at"], "2026-12-20T02:00:00Z")


class WindowLoopTests(SchedulerTestCase):
    def test_cron_inside_window_loops_batches_until_work_is_exhausted(self):
        self.seed_config(max_transactions=1)
        self.api.transactions = [
            make_tx("t-1", "2026-12-18", "NETFLIX.COM 1234"),
            make_tx("t-2", "2026-12-17", "UBER TRIP 88"),
            make_tx("t-3", "2026-12-16", "PADARIA SAO JOAO"),
        ]
        self.api.ai_replies = [ai_json([]), ai_json([]), ai_json([])]
        self.setup_due_window(cron="0 2 * * *", start="01:00", end="05:00")
        self.clock.at("2026-12-19T02:00:05Z")
        out = self.routine()

        prompts = self.api.prompts()
        self.assertEqual(len(prompts), 3)
        for keyword, prompt in zip(["NETFLIX.COM 1234", "UBER TRIP 88", "PADARIA SAO JOAO"], prompts):
            self.assertIn(keyword, prompt)
        self.assertEqual(len(self.api.docs("runs")), 3)
        state = self.stored_state()
        self.assertEqual(state["last_cycle"]["batches"], 3)
        self.assertEqual(state["last_cycle"]["scanned"], 3)
        self.assertEqual(state["last_cycle"]["suggested"], 0)
        self.assertEqual(state["last_cycle"]["outcome"], "exhausted")
        self.assertEqual(state["phase"], "idle")
        self.assertIsNone(state["cycle"])
        self.assertEqual(out["next_run_at"], "2026-12-20T02:00:00Z")
        self.assertEqual(state["next_run_at"], "2026-12-20T02:00:00Z")
        reviewed = self.api.docs("reviewed")
        self.assertEqual(len(reviewed), 3)
        for record in reviewed:
            self.assertEqual(set(record["sigs"]), {"category", "payee", "description", "notes"})

        # The next day the same transactions are not asked again.
        self.clock.at("2026-12-20T02:00:05Z")
        out = self.routine()
        self.assertEqual(len(self.api.prompts()), 3)
        state = self.stored_state()
        self.assertEqual(state["last_cycle"]["batches"], 0)
        self.assertEqual(state["last_cycle"]["scanned"], 0)

    def test_window_closing_between_batches_stops_the_loop(self):
        self.seed_config(max_transactions=1)
        self.api.transactions = [
            make_tx("t-1", "2026-12-18", "NETFLIX.COM 1234"),
            make_tx("t-2", "2026-12-17", "UBER TRIP 88"),
        ]
        self.api.ai_replies = [ai_json([]), ai_json([])]
        self.setup_due_window(start="22:00", end="06:00")
        self.clock.at("2026-12-20T05:59:40Z")

        def on_ai():
            self.clock.advance(30)

        self.api.on_ai = on_ai
        out = self.routine()
        self.assertEqual(len(self.api.prompts()), 1)
        state = self.stored_state()
        self.assertEqual(state["last_cycle"]["outcome"], "window_closed")
        self.assertEqual(state["last_cycle"]["batches"], 1)
        self.assertEqual(state["phase"], "idle")
        self.assertEqual(out["next_run_at"], "2026-12-20T22:00:00Z")
        self.assertIsNone(state["cycle"])

    def test_budget_exhaustion_continues_on_the_next_call(self):
        self.seed_config(max_transactions=1)
        self.api.transactions = [
            make_tx("t-1", "2026-12-18", "NETFLIX.COM 1234"),
            make_tx("t-2", "2026-12-17", "UBER TRIP 88"),
            make_tx("t-3", "2026-12-16", "PADARIA SAO JOAO"),
        ]
        self.api.ai_replies = [ai_json([]), ai_json([]), ai_json([])]
        self.setup_due_window(start="22:00", end="06:00")
        self.clock.at("2026-12-19T03:00:00Z")
        advanced = {"done": False}

        def on_ai():
            if not advanced["done"]:
                advanced["done"] = True
                self.clock.advance(10, mono=500)

        self.api.on_ai = on_ai
        out = self.routine()
        self.assertEqual(len(self.api.prompts()), 1)
        state = self.stored_state()
        self.assertEqual(state["phase"], "in_window")
        self.assertEqual(state["cycle"]["batches"], 1)
        self.assertEqual(out["next_run_at"], "2026-12-19T03:00:10Z")
        self.assertEqual(state["next_run_at"], "2026-12-19T03:00:10Z")

        # Next beat resumes the same cycle and finishes the remaining transactions.
        self.clock.advance(50)
        out = self.routine()
        self.assertEqual(len(self.api.prompts()), 3)
        state = self.stored_state()
        self.assertEqual(state["last_cycle"]["batches"], 3)
        self.assertEqual(state["last_cycle"]["scanned"], 3)
        self.assertEqual(state["last_cycle"]["outcome"], "exhausted")
        self.assertEqual(state["phase"], "idle")
        self.assertEqual(out["next_run_at"], "2026-12-19T03:16:00Z")

    def test_window_only_runs_inside_the_window_and_rechecks_on_the_heartbeat(self):
        self.setup_due_window()
        self.clock.at("2026-12-19T12:00:00Z")
        out = self.routine()
        self.assertEqual(self.api.prompts(), [])
        self.assertEqual(out["next_run_at"], "2026-12-19T22:00:00Z")

        self.clock.at("2026-12-19T23:00:00Z")
        self.api.ai_replies = [ai_json([])]
        out = self.routine()
        self.assertEqual(len(self.api.prompts()), 1)
        state = self.stored_state()
        self.assertEqual(state["last_cycle"]["outcome"], "exhausted")
        self.assertEqual(state["last_cycle"]["scanned"], 2)
        self.assertEqual(out["next_run_at"], "2026-12-19T23:15:00Z")

        # New transaction arrives; the heartbeat finds and reviews it.
        self.api.transactions.append(make_tx("t-3", "2026-12-19", "PADARIA SAO JOAO"))
        self.clock.at("2026-12-19T23:15:00Z")
        self.api.ai_replies = [ai_json([])]
        out = self.routine()
        prompts = self.api.prompts()
        self.assertEqual(len(prompts), 2)
        self.assertIn("PADARIA SAO JOAO", prompts[-1])
        self.assertNotIn("NETFLIX.COM 1234", prompts[-1])
        self.assertEqual(out["next_run_at"], "2026-12-19T23:30:00Z")

        # After midnight the overnight window is still open; with nothing new no AI call happens.
        self.clock.at("2026-12-20T03:00:00Z")
        out = self.routine()
        self.assertEqual(len(self.api.prompts()), 2)
        state = self.stored_state()
        self.assertEqual(state["last_cycle"]["batches"], 0)
        self.assertEqual(state["phase"], "idle")
        self.assertEqual(out["next_run_at"], "2026-12-20T03:15:00Z")

        # Once the window is closed, the next opening is the next trigger.
        self.clock.at("2026-12-20T12:00:00Z")
        out = self.routine()
        self.assertEqual(out["next_run_at"], "2026-12-20T22:00:00Z")
        self.assertEqual(len(self.api.prompts()), 2)

    def test_disabling_the_schedule_mid_window_stops_the_cycle(self):
        self.setup_due_window()
        self.clock.at("2026-12-19T03:00:00Z")
        self.api.ai_replies = [ai_json([])]
        self.routine()
        self.assertIn("next_run_at", self.stored_state())
        seed_schedule(self.api, {
            "enabled": False, "cron": "", "window_enabled": True,
            "window_start": "22:00", "window_end": "06:00",
        })
        self.clock.advance(60)
        out = self.routine()
        self.assertNotIn("next_run_at", out)
        state = self.stored_state()
        self.assertEqual(state["phase"], "disabled")
        self.assertIsNone(state["cycle"])
        self.assertIsNone(state["next_run_at"])
        self.assertEqual(len(self.api.prompts()), 1)


class RetryTests(SchedulerTestCase):
    def test_rate_limit_sets_a_retry_time_without_marking_transactions(self):
        self.setup_due_window()
        self.clock.at("2026-12-19T03:00:00Z")
        self.api.ai_error = mod.ApiError(429, "LLM provider is rate-limiting. Slow down.")
        out = self.routine()
        self.assertEqual(out["next_run_at"], "2026-12-19T03:01:00Z")
        state = self.stored_state()
        self.assertEqual(state["phase"], "retry")
        self.assertEqual(state["retry_after"], "2026-12-19T03:01:00Z")
        self.assertIn("rate-limiting", state["last_error"])
        self.assertEqual(self.api.docs("reviewed"), [])
        self.assertEqual(self.api.docs("runs")[0]["status"], "failed")
        self.assertEqual(len(self.api.prompts()), 1)
        cycle = state["cycle"]
        self.assertIsNotNone(cycle)

        # Before the retry time nothing runs, not even a prompt.
        self.clock.at("2026-12-19T03:00:30Z")
        out = self.routine()
        self.assertEqual(out["next_run_at"], "2026-12-19T03:01:00Z")
        self.assertEqual(len(self.api.prompts()), 1)
        self.assertEqual(len(self.api.docs("runs")), 1)

        # At the retry time the same cycle resumes; only the successful answer marks progress.
        self.clock.at("2026-12-19T03:01:00Z")
        self.api.ai_error = None
        self.api.ai_replies = [ai_json([])]
        out = self.routine()
        self.assertEqual(len(self.api.prompts()), 2)
        state = self.stored_state()
        self.assertEqual(state["phase"], "idle")
        self.assertEqual(state["consecutive_failures"], 0)
        self.assertIsNone(state["last_error"])
        self.assertEqual(state["last_cycle"]["outcome"], "exhausted")
        self.assertEqual(len(self.api.docs("reviewed")), 2)
        self.assertEqual([r["status"] for r in self.api.docs("runs")], ["failed", "done"])
        self.assertEqual(out["next_run_at"], "2026-12-19T03:16:00Z")

    def test_retry_after_header_overrides_the_backoff(self):
        self.setup_due_window()
        self.clock.at("2026-12-19T03:00:00Z")
        self.api.ai_error = mod.ApiError(429, "Slow down.", retry_after=120)
        out = self.routine()
        self.assertEqual(out["next_run_at"], "2026-12-19T03:02:00Z")

    def test_backoff_grows_and_caps_at_thirty_minutes(self):
        self.assertEqual(mod._retry_delay(0), 60)
        self.assertEqual(mod._retry_delay(1), 300)
        self.assertEqual(mod._retry_delay(2), 900)
        self.assertEqual(mod._retry_delay(3), 1800)
        self.assertEqual(mod._retry_delay(9), 1800)
        self.assertEqual(mod._retry_delay(0, 45), 45)
        self.assertEqual(mod._retry_delay(0, 99999), 3600)

    def test_no_agent_stops_the_cycle_until_the_next_window(self):
        self.setup_due_window()
        self.clock.at("2026-12-19T03:00:00Z")
        self.api.ai_error = mod.ApiError(409, "No AI agent is available.")
        out = self.routine()
        self.assertEqual(out["next_run_at"], "2026-12-19T22:00:00Z")
        state = self.stored_state()
        self.assertEqual(state["phase"], "config_error")
        self.assertIn("No AI agent is available", state["last_error"])
        self.assertIsNone(state["cycle"])
        self.assertEqual(state["last_cycle"]["outcome"], "error")
        self.assertEqual(len(self.api.prompts()), 1)

        # A later heartbeat inside the same window does not retry the failing call.
        self.clock.at("2026-12-19T03:15:00Z")
        out = self.routine()
        self.assertEqual(out["next_run_at"], "2026-12-19T22:00:00Z")
        self.assertEqual(len(self.api.prompts()), 1)
        self.assertEqual(self.stored_state()["phase"], "config_error")

        # At the next window opening it tries once more.
        self.clock.at("2026-12-19T22:00:05Z")
        out = self.routine()
        self.assertEqual(len(self.api.prompts()), 2)
        self.assertEqual(out["next_run_at"], "2026-12-20T22:00:00Z")

    def test_unexpected_failure_raises_and_keeps_state_for_the_next_call(self):
        self.setup_due_window()
        self.clock.at("2026-12-19T03:00:00Z")
        original = mod.load_settings

        def broken(api):
            raise RuntimeError("Securo is down")

        mod.load_settings = broken
        try:
            with self.assertRaises(RuntimeError):
                self.routine()
        finally:
            mod.load_settings = original
        self.assertEqual(self.stored_state()["phase"], "retry")
        self.assertIn("Securo is down", self.stored_state()["last_error"])


class ProgressAndPaginationTests(SchedulerTestCase):
    def test_unchanged_transactions_without_suggestions_are_not_asked_again(self):
        self.seed_config(fields=["category"])
        self.api.ai_replies = [ai_json([])]
        first = self.analyze()
        self.assertEqual((first["scanned"], first["suggested"]), (2, 0))
        self.assertEqual(len(self.api.prompts()), 1)
        self.assertEqual(len(self.api.docs("reviewed")), 2)

        second = self.analyze()
        self.assertEqual((second["scanned"], second["suggested"]), (0, 0))
        self.assertEqual(len(self.api.prompts()), 1)

        # Changing the transaction makes it eligible again, without asking about the other one.
        self.api.transactions[0]["description"] = "NETFLIX SUBSCRIPTION"
        self.api.ai_replies = [ai_json([])]
        third = self.analyze()
        self.assertEqual(third["scanned"], 1)
        prompt = self.api.prompts()[-1]
        self.assertIn("NETFLIX SUBSCRIPTION", prompt)
        self.assertNotIn("UBER TRIP 88", prompt)

        # Changing review settings makes everything eligible again.
        self.seed_config(fields=["category"], guidance="Prefer short descriptions")
        self.api.ai_replies = [ai_json([])]
        fourth = self.analyze()
        self.assertEqual(fourth["scanned"], 2)
        self.assertIn("Prefer short descriptions", self.api.prompts()[-1])

        self.seed_config(fields=["category"], guidance="Prefer short descriptions", min_confidence=90)
        self.api.ai_replies = [ai_json([])]
        fifth = self.analyze()
        self.assertEqual(fifth["scanned"], 2)
        self.assertIn("Minimum confidence: 90", self.api.prompts()[-1])

    def test_failed_ai_answers_mark_nothing(self):
        self.seed_config(fields=["category"])
        self.api.ai_error = mod.ApiError(429, "rate limit")
        with self.assertRaises(ValueError):
            self.analyze()
        self.assertEqual(self.api.docs("reviewed"), [])
        self.assertEqual(self.api.docs("runs")[0]["status"], "failed")

        self.api.ai_error = None
        self.api.ai_replies = ["not json"]
        with self.assertRaises(ValueError):
            self.analyze()
        self.assertEqual(self.api.docs("reviewed"), [])

        self.api.ai_replies = [ai_json([])]
        run = self.analyze()
        self.assertEqual(run["status"], "done")
        self.assertEqual(len(self.api.docs("reviewed")), 2)

    def test_scanning_pages_past_already_handled_transactions(self):
        self.seed_config(fields=["category"])
        self.api.transactions = []
        for index in range(130):
            tx = make_tx(f"t-{index:03d}", "2026-12-18", f"Merchant {index}")
            self.api.transactions.append(tx)
            if index < 129:
                self.api.records[("suggestions", f"sug-{index:03d}")] = {
                    "collection": "suggestions", "key": f"sug-{index:03d}", "version": 1,
                    "data": {"id": f"sug-{index:03d}", "transaction_id": f"t-{index:03d}",
                             "field": "category", "status": "pending", "created_at": "x"},
                    "created_at": "x", "updated_at": "x",
                }
        self.api.ai_replies = [ai_json([])]
        run = self.analyze()
        self.assertEqual((run["scanned"], run["suggested"]), (1, 0))
        prompt = self.api.prompts()[0]
        self.assertIn("Merchant 129", prompt)
        self.assertNotIn("Merchant 0 ", prompt)
        tx_calls = [c for c in self.api.calls if c["path"] == "/api/transactions"]
        self.assertEqual(len(tx_calls), 2)
        self.assertNotIn("page", tx_calls[0]["params"])
        self.assertEqual(tx_calls[1]["params"]["page"], 2)

    def test_pruning_keeps_runs_and_reviewed_records_bounded(self):
        for index in range(203):
            key = f"run_20261219T0000{index:02d}_x"
            self.api.records[("runs", key)] = {
                "collection": "runs", "key": key, "version": 1, "data": {"id": key},
                "created_at": "x", "updated_at": "x",
            }
        mod._prune_runs(self.api)
        self.assertEqual(len(self.api.docs("runs")), mod.RUNS_KEEP)

        for key, tx_date in [
            ("2026-01:t-old", "2026-01-05"),
            ("2026-10:t-edge", "2026-10-19"),
            ("2026-10:t-keep", "2026-10-21"),
            ("2026-12:t-new", "2026-12-18"),
        ]:
            self.api.records[("reviewed", key)] = {
                "collection": "reviewed", "key": key, "version": 1,
                "data": {"transaction_id": key.split(":")[1], "tx_date": tx_date, "sigs": {}},
                "created_at": "x", "updated_at": "x",
            }
        mod._prune_reviewed(self.api, date(2026, 12, 19), 60)
        remaining = sorted(key for (collection, key) in self.api.records if collection == "reviewed")
        self.assertEqual(remaining, ["2026-10:t-keep", "2026-12:t-new"])


class PreviewActionTests(SchedulerTestCase):
    def preview(self, args=None):
        return mod.Plugin().action({"name": "preview_schedule", "args": args or {}}, context())

    def test_preview_returns_next_runs_and_problem_codes(self):
        self.clock.at("2026-12-19T12:00:00Z")
        result = self.preview({"schedule": {
            "enabled": True, "cron": "*/15 9-17 * * 1-5", "window_enabled": False,
        }})
        self.assertTrue(result["ok"])
        self.assertIsNone(result["error"])
        self.assertEqual(result["timezone"], "UTC")
        self.assertEqual([r["at"] for r in result["next_runs"]], [
            "2026-12-21T09:00:00Z", "2026-12-21T09:15:00Z", "2026-12-21T09:30:00Z",
        ])
        self.assertEqual(result["next_runs"][0]["local"], "2026-12-21 09:00")
        self.assertEqual(result["next_runs"][0]["kind"], "cron")

        bad_cron = self.preview({"schedule": {"cron": "0 2 * *"}})
        self.assertFalse(bad_cron["ok"])
        self.assertEqual((bad_cron["error"], bad_cron["next_runs"]), ("invalid_cron", []))
        needs = self.preview({"schedule": {"cron": "", "window_enabled": False}})
        self.assertEqual((needs["ok"], needs["error"]), (False, "needs_trigger"))
        bad_window = self.preview({"schedule": {
            "cron": "", "window_enabled": True, "window_start": "22:00", "window_end": "22:00",
        }})
        self.assertEqual((bad_window["ok"], bad_window["error"]), (False, "invalid_window"))
        off = self.preview({"schedule": {"enabled": False, "cron": "0 2 * * *"}})
        self.assertTrue(off["ok"])
        self.assertEqual(off["next_runs"], [])

    def test_preview_reads_the_stored_schedule_when_none_is_given(self):
        self.clock.at("2026-12-19T12:00:00Z")
        seed_schedule(self.api, {
            "enabled": True, "cron": "", "window_enabled": True,
            "window_start": "22:00", "window_end": "06:00",
        })
        result = self.preview()
        self.assertTrue(result["ok"])
        self.assertEqual(result["next_runs"][0]["at"], "2026-12-19T22:00:00Z")
        self.assertEqual(result["next_runs"][0]["kind"], "window")


if __name__ == "__main__":
    __import__("unittest").main()
