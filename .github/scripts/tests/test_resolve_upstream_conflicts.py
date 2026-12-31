import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError


SCRIPT = Path(__file__).resolve().parents[1] / "codex-resolver.py"
spec = importlib.util.spec_from_file_location("codex", SCRIPT)
codex = importlib.util.module_from_spec(spec)
spec.loader.exec_module(codex)
transport = codex.transport


def response(usage=300, status="completed"):
    return {"status": status, "usage": {"total_tokens": usage}}


class ResolverTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.ledger = self.root / "budget.json"
        env = patch.dict(os.environ, OPENAI_API_KEY="test-not-a-real-key", SUMIRE_ARTIFACT_CLIENT="",
                         OPENAI_BUDGET_FILE=str(self.ledger), OPENAI_DAILY_TOKEN_BUDGET="20000")
        env.start()
        self.addCleanup(env.stop)
        self.client = codex.Resolver()

    def generate(self, client=None, count=100, usage=300):
        """Exercise the same count, reservation and settlement as one CLI round."""
        client = client or self.client
        with patch.object(client, "request", side_effect=[{"input_tokens": count}, response(usage)]) as send:
            client.generate({"input": "tool result"})
        self.assertEqual([call.args[0] for call in send.call_args_list], ["responses/input_tokens", "responses"])
        return send.call_args.args[1]

    def test_model_uses_shared_settings_even_with_legacy_environment_variable(self):
        with patch.object(transport, "DEFAULT_MODEL", "configured-default"), \
                patch.object(transport, "REASONING_EFFORT", "configured-effort"), \
                patch.dict(os.environ, OPENAI_MODEL="legacy-model"):
            payload = self.generate(codex.Resolver())
        self.assertEqual(payload["model"], "configured-default")
        self.assertEqual(payload["reasoning"], {"effort": "configured-effort"})

    def test_budget_blocks_generation_and_survives_new_client(self):
        self.generate()
        other = codex.Resolver()
        other.limit = 400
        with patch.object(other, "request", return_value={"input_tokens": 100}) as request:
            with self.assertRaisesRegex(codex.BudgetPaused, "Daily allowance reached"):
                other.generate({"input": "next"})
        self.assertEqual(request.call_count, 1)
        self.assertEqual(json.loads(self.ledger.read_text())["used_tokens"], 300)

    def test_ambiguous_failure_retains_reservation_without_retry(self):
        with patch.object(self.client, "request", side_effect=[
                {"input_tokens": 100}, RuntimeError("connection lost")]) as request:
            with self.assertRaisesRegex(RuntimeError, "connection lost"):
                self.client.generate({})
        self.assertEqual(request.call_count, 2)
        state = json.loads(self.ledger.read_text())
        self.assertEqual(state["used_tokens"], 0)
        self.assertEqual(sum(state["pending"].values()), 20000)

    def test_budget_resets_on_utc_day_change(self):
        self.client.state.data.update(date="2000-01-01", used_tokens=999999)
        self.client.reserve(20)
        saved = json.loads(self.ledger.read_text())
        self.assertEqual(saved["used_tokens"], 0)
        self.assertEqual(sum(saved["pending"].values()), 20)

    def test_day_change_during_checkpoint_upload_does_not_start_generation(self):
        day = self.client.state.data["date"]
        with patch.object(transport.repair_state, "today", side_effect=[day, "2000-01-01"]):
            with self.assertRaisesRegex(codex.BudgetPaused, "UTC day changed"):
                self.client.reserve(20)
        self.assertEqual(sum(json.loads(self.ledger.read_text())["pending"].values()), 20)

    def test_actual_usage_including_reasoning_replaces_the_reservation(self):
        payload = self.generate()
        self.assertEqual(payload["max_output_tokens"], 19644)
        self.assertFalse(payload["store"])
        saved = json.loads(self.ledger.read_text())
        self.assertEqual(saved["used_tokens"], 300)
        self.assertEqual(saved["pending"], {})

    def test_fresh_runner_restores_review_and_same_day_usage_from_artifact(self):
        self.generate(usage=9700)
        with patch.object(self.client, "complete", return_value={"requires_review": False}):
            self.client.assess_update("review-base to tree-a")
        saved = json.loads(self.ledger.read_text())
        fresh_file = self.root / "fresh-runner" / "repair-state.json"
        with patch.dict(os.environ, OPENAI_BUDGET_FILE=str(fresh_file),
                        OPENAI_DAILY_TOKEN_BUDGET="10000", SUMIRE_ARTIFACT_CLIENT="mock-client"), \
                patch.object(transport.repair_state, "restore_remote", return_value=saved) as restore:
            fresh = codex.Resolver()
            with patch.object(fresh, "complete") as complete:
                fresh.assess_update("review-base to tree-a")
                complete.assert_not_called()
            with patch.object(fresh, "request", return_value={"input_tokens": 100}) as request:
                with self.assertRaises(codex.BudgetPaused):
                    fresh.generate({})
                self.assertEqual(request.call_count, 1)
        restore.assert_called_once()
        self.assertEqual(fresh.state.data["used_tokens"], 9700)

    def test_full_model_output_limit_is_available_on_the_first_request(self):
        self.client.limit = 200000
        self.assertEqual(self.generate()["max_output_tokens"], 128000)

    def test_output_allowance_accounts_for_spent_and_pending_tokens(self):
        self.client.state.data.update(used_tokens=1000, pending={"unknown-request": 500})
        self.assertEqual(self.generate()["max_output_tokens"], 18144)
        self.assertEqual(self.client.state.data["used_tokens"], 1300)
        self.assertEqual(self.client.state.data["pending"], {"unknown-request": 500})

    def test_model_context_space_also_bounds_output(self):
        with patch.object(transport, "MODEL_CONTEXT_WINDOW", 1000):
            self.assertEqual(self.generate()["max_output_tokens"], 644)

    def test_new_model_uses_configured_limits_without_model_registry(self):
        with patch.object(transport, "DEFAULT_MODEL", "new-model"), \
                patch.object(transport, "MODEL_CONTEXT_WINDOW", 10000), \
                patch.object(transport, "MODEL_MAX_OUTPUT_TOKENS", 2500):
            payload = self.generate(codex.Resolver())
        self.assertEqual(payload["model"], "new-model")
        self.assertEqual(payload["max_output_tokens"], 2500)

    def test_old_saved_small_output_allowance_does_not_limit_new_requests(self):
        key, _ = self.client.state.entry(self.client.task, "direct-update", "old repair")
        self.client.state.remember(key, self.client.task, max_output_tokens=8192)
        self.assertEqual(self.generate()["max_output_tokens"], 19644)

    def test_daily_output_exhaustion_pauses_without_regenerating(self):
        incomplete = dict(response(19744, "incomplete"), incomplete_details={"reason": "max_output_tokens"})
        with patch.object(self.client, "request", side_effect=[{"input_tokens": 100}, incomplete]) as request:
            with self.assertRaisesRegex(codex.BudgetPaused, "remaining daily allowance"):
                self.client.generate({})
        self.assertEqual(request.call_count, 2)
        self.assertEqual(self.client.state.data["used_tokens"], 19744)

    def test_model_output_exhaustion_stops_without_doubling_or_retrying(self):
        self.client.limit = 200000
        incomplete = dict(response(128100, "incomplete"), incomplete_details={"reason": "max_output_tokens"})
        with patch.object(self.client, "request", side_effect=[{"input_tokens": 100}, incomplete]) as request:
            with self.assertRaises(codex.policy.ReviewRequired):
                self.client.generate({})
        self.assertEqual(request.call_count, 2)

    def test_input_cannot_exceed_the_model_context(self):
        with patch.object(transport, "MODEL_CONTEXT_WINDOW", 1000), \
                patch.object(self.client, "request", return_value={"input_tokens": 1000}) as request:
            with self.assertRaisesRegex(codex.policy.ReviewRequired, "Input cannot fit"):
                self.client.generate({})
        self.assertEqual(request.call_count, 1)
        self.assertFalse(self.ledger.exists())

    def test_invalid_input_count_cannot_start_generation(self):
        for count in (0, -1, True, None):
            with self.subTest(count=count), patch.object(self.client, "request", return_value={"input_tokens": count}) as send:
                with self.assertRaisesRegex(RuntimeError, "Invalid Codex input token count"):
                    self.client.generate({})
                send.assert_called_once()
        self.assertFalse(self.ledger.exists())

    def test_nonblocking_warning_is_one_annotation_even_after_resume(self):
        answer = {"requires_review": False, "reason": "上流の懸念%0A\r\n::error::text"}
        with patch.object(self.client, "complete", return_value=answer) as run, patch("builtins.print") as log:
            self.client.assess_update("tree")
            codex.Resolver().assess_update("tree")
        run.assert_called_once()
        self.assertEqual([call.args for call in log.call_args_list],
                         [("::warning::Sumire upstream: 上流の懸念%250A%0D%0A::error::text",)] * 2)

    def test_whole_update_review_is_reused_only_for_the_same_staged_tree(self):
        with patch.object(self.client, "complete", side_effect=[
                {"requires_review": False}, {"requires_review": True, "reason": "同期通知が欠落"}]) as run:
            for _ in range(2):
                self.client.assess_update("review-base to tree-a")
                with self.assertRaisesRegex(codex.policy.ReviewRequired, "同期通知が欠落"):
                    self.client.assess_update("review-base to tree-b")
        self.assertEqual([call.args[0]["input"] for call in run.call_args_list],
                         ["review-base to tree-a", "review-base to tree-b"])

    def test_review_and_edit_require_api_key(self):
        self.client.key = ""
        with patch.object(self.client, "complete") as run:
            with self.assertRaisesRegex(codex.policy.ReviewRequired, "OPENAI_API_KEY"):
                self.client.assess_update("target")
            with self.assertRaisesRegex(codex.policy.ReviewRequired, "OPENAI_API_KEY"):
                self.client.repair_update([])
            run.assert_not_called()

    def test_http_error_does_not_echo_api_credentials_or_retry(self):
        error = HTTPError("https://api.openai.com/v1/responses", 401,
                          "test-not-a-real-key", {}, None)
        with patch.object(transport, "urlopen", side_effect=error) as send:
            with self.assertRaisesRegex(RuntimeError, "HTTP 401") as caught:
                self.client.request("responses", {})
        send.assert_called_once()
        self.assertNotIn("test-not-a-real-key", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
