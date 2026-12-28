from contextlib import contextmanager
import importlib.util
import io
import json
import os
import pwd
import shutil
import subprocess
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

SCRIPT = Path(__file__).resolve().parents[1] / "codex-resolver.py"
spec = importlib.util.spec_from_file_location("codex_bridge_tests", SCRIPT)
bridge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bridge)


@contextmanager
def worker_source():
    original = Path.cwd()
    with tempfile.TemporaryDirectory(prefix="sumire-worker-test-") as directory:
        source = Path(directory) / "source"
        source.mkdir(mode=0o700)
        (source / "Feature.kt").write_text("source context")
        (source / "Feature.kt").chmod(0o600)
        try:
            os.chdir(source)
            yield source
        finally:
            os.chdir(original)


class GatewayTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        env = patch.dict(os.environ, OPENAI_API_KEY="not-real", SUMIRE_ARTIFACT_CLIENT="",
                         OPENAI_BUDGET_FILE=str(Path(temporary.name) / "repair-state.json"),
                         OPENAI_DAILY_TOKEN_BUDGET="200000")
        env.start()
        self.addCleanup(env.stop)
        self.resolver = bridge.Resolver()
        self.gateway = object.__new__(bridge.Gateway)
        self.gateway.resolver = self.resolver
        self.gateway.token = "local-only"
        self.gateway.failure = None
        self.gateway.progress_key = None
        self.payload = {"instructions": "Review source", "input": "Feature.kt",
                        "text": {"format": {"schema": {"type": "object"}}}}

    def answer(self, usage=1000):
        return {"id": "resp_test", "status": "completed", "output": [],
                "usage": {"total_tokens": usage}}

    def test_large_validation_logs_are_available_without_inlining_in_cli_prompt(self):
        failures = [{"job": "validate", "log": "失敗\n" * 10000}]
        data = {"conflicts": [], "whole_update": {"failures": failures}}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            payload = {"instructions": "Inspect", "input": json.dumps(data)}
            prompt = bridge.worker_prompt(root, payload, "direct-update")
            self.assertLess(len(prompt), 1000)
            file = ".github/sumire-review-input/failures.json"
            self.assertIn(file, prompt)
            self.assertEqual(json.loads((root / file).read_text()), failures)

    def test_every_codex_tool_round_is_counted_reserved_and_settled(self):
        payload = {"model": "other-model", "input": "tool result", "max_output_tokens": 999999,
                   "store": True, "reasoning": {"effort": "low"}}
        with patch.object(self.resolver, "request", side_effect=[
                {"input_tokens": 100}, self.answer(), {"input_tokens": 200}, self.answer()]) as send:
            self.gateway.exchange(dict(payload))
            self.gateway.exchange(dict(payload))
        self.assertEqual(self.resolver.state.data["used_tokens"], 2000)
        self.assertEqual(self.resolver.state.data["pending"], {})
        self.assertEqual([call.args[0] for call in send.call_args_list], ["responses/input_tokens", "responses"] * 2)
        for call in send.call_args_list:
            endpoint, data = call.args
            self.assertEqual(data["model"], bridge.transport.DEFAULT_MODEL)
            self.assertEqual(data["reasoning"], {"effort": bridge.transport.REASONING_EFFORT})
            if endpoint == "responses":
                self.assertEqual(data["max_output_tokens"], 128000)
                self.assertFalse(data["store"])

    def test_large_investigation_and_failure_logs_can_be_read_separately(self):
        failures = [{"log": "失敗" * 12000}]
        transcript = [{"type": "function_call_output", "output": "調査" * 12000}]
        payload = dict(self.payload, input=json.dumps({"whole_update": {"failures": failures}}))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            prompt = bridge.worker_prompt(root, payload, "direct-update", transcript)
            self.assertLess(len(prompt), 1000)
            folder = root / ".github/sumire-review-input"
            self.assertIn("investigation.jsonl", prompt)
            self.assertEqual(json.loads((folder / "failures.json").read_text()), failures)
            self.assertEqual([json.loads(line) for line in (folder / "investigation.jsonl").read_text().splitlines()],
                             transcript)

    def test_budget_pause_saves_last_tool_result_without_repeating_resumed_prompts(self):
        key, _ = self.resolver._session("complete update", self.payload)
        self.gateway.progress_key = key
        first = {"type": "function_call_output", "call_id": "one", "output": "first result"}
        latest = {"type": "function_call_output", "call_id": "two", "output": "last result"}
        with patch.object(self.resolver, "request", side_effect=[
                {"input_tokens": 98400}, self.answer(100000), {"input_tokens": 102000}]) as send:
            self.gateway.exchange({"input": [first]})
            # Normal rounds have one reservation, one settlement and one history save.
            self.assertEqual(self.resolver.state.data["revision"], 3)
            with self.assertRaises(bridge.BudgetPaused):
                self.gateway.exchange({"input": [first, latest]})
            self.assertEqual([c.args[0] for c in send.call_args_list],
                             ["responses/input_tokens", "responses", "responses/input_tokens"])
        for _ in range(2):
            resumed = bridge.Resolver()
            _, progress = resumed._session("complete update", self.payload)
            self.assertEqual(progress["transcript"], [first, latest])
            self.assertEqual(resumed.state.data["used_tokens"], 100000)
            self.assertFalse(resumed.state.data["pending"])
            with tempfile.TemporaryDirectory() as directory:
                prompt = bridge.worker_prompt(Path(directory), self.payload, "complete update", progress["transcript"])
            self.assertEqual(prompt.count("last result"), 1)
            with patch.object(resumed, "request", return_value={"input_tokens": 102000}):
                with self.assertRaises(bridge.BudgetPaused):
                    resumed.generate({"input": [{"role": "user", "content": prompt}]}, key)

    def test_daily_exhaustion_blocks_generation_and_unknown_response_keeps_reservation(self):
        with patch.object(self.resolver, "request", side_effect=[
                {"input_tokens": 100}, RuntimeError("connection lost")]):
            with self.assertRaisesRegex(RuntimeError, "connection lost"):
                self.gateway.exchange({"input": "prompt"})
        self.assertEqual(sum(self.resolver.state.data["pending"].values()), 128356)
        self.resolver.state.data["used_tokens"] = 200000
        with patch.object(self.resolver, "request", return_value={"input_tokens": 100}) as send:
            with self.assertRaises(bridge.BudgetPaused):
                self.gateway.exchange({"input": "prompt"})
            self.assertEqual(send.call_count, 1)

    def test_investigation_is_saved_before_the_next_codex_round(self):
        key, _ = self.resolver.state.entry(self.resolver.task, "codex-session", "request")
        self.gateway.progress_key = key
        transcript = [{"type": "function_call_output", "call_id": "read1", "output": "source context"}]
        with patch.object(self.resolver, "request", side_effect=[{"input_tokens": 100}, self.answer()]):
            self.gateway.exchange({"input": transcript})
        saved = json.loads(self.resolver.state.file.read_text())
        self.assertEqual(saved["repairs"][key]["transcript"], transcript)

    def test_next_model_round_keeps_previously_saved_partial_edits(self):
        key, _ = self.resolver.state.entry(self.resolver.task, "codex-session", "request")
        changed = {"Feature.kt": {"text": "partial edit", "executable": False}}
        self.resolver.state.remember(key, self.resolver.task, edits=changed)
        self.gateway.progress_key = key
        with patch.object(self.resolver, "request", side_effect=[{"input_tokens": 100}, self.answer()]):
            self.gateway.exchange({"input": "next tool round"})
        self.assertEqual(self.resolver.state.data["repairs"][key]["edits"], changed)

    def test_worker_has_only_gateway_token_and_fresh_git_metadata(self):
        with worker_source() as source:
            (source / "AGENTS.md").write_text("fixture project instructions")
            (source / ".codex").mkdir()
            (source / ".codex/config").write_text("private configuration")
            real_run = subprocess.run

            def git(*args):
                return subprocess.check_output(["git", *args], cwd=source, text=True).strip()

            git("init", "-q", "-b", "dev")
            git("add", "Feature.kt")
            git("-c", "user.name=Test", "-c", "user.email=test@example.org",
                "commit", "-m", "worker fixture")
            git("config", "http.extraheader", "private-github-token")
            head = git("rev-parse", "HEAD")
            (source / ".agents").mkdir()
            (source / ".agents/notes.md").write_text("staged content")
            git("add", "--force", ".agents/notes.md")
            self.resolver.revisions = (head, head)
            worker = Mock(failure=None, token="gateway-only", server_port=12345)

            def run(command, **kwargs):
                if command[0] == "git":
                    return real_run(command, **kwargs)
                if command[:2] in (["sudo", "chown"], ["sudo", "rm"]):
                    return Mock(returncode=0)
                self.assertEqual(command[:4], ["sudo", "-u", "sumire-codex", "env"])
                self.assertIn("-i", command)
                self.assertNotIn("not-real", " ".join(command))
                self.assertNotIn("private-github-token", " ".join(command))
                copy = kwargs["cwd"]
                self.assertEqual(command[command.index("--model") + 1], bridge.transport.DEFAULT_MODEL)
                self.assertIn(f'model_reasoning_effort = "{bridge.transport.REASONING_EFFORT}"',
                              (copy.parent / "home/config.toml").read_text())
                self.assertEqual((copy / "Feature.kt").read_text(), "source context")
                self.assertEqual(command[command.index("-c") + 1], "project_doc_max_bytes=0")
                self.assertEqual((copy / "AGENTS.md").read_text(), "fixture project instructions")
                self.assertNotIn("fixture project instructions", kwargs["input"])
                self.assertIn("git diff --cached --stat review-base", kwargs["input"])
                self.assertIn("git diff --cached review-base -- <path>", kwargs["input"])
                self.assertNotIn("git diff review-base", kwargs["input"])
                self.assertFalse((copy / ".agents").exists())
                self.assertEqual(git("-C", str(copy), "diff", "--name-only", "review-base"), "")
                self.assertEqual(git("-C", str(copy), "diff", "--cached", "--name-only", "review-base"),
                                 ".agents/notes.md")
                self.assertEqual(git("-C", str(copy), "show", ":.agents/notes.md"), "staged content")
                self.assertNotIn("private-github-token", (copy / ".git/config").read_text())
                self.assertFalse((copy / ".git/config").stat().st_mode & 0o022)
                self.assertEqual(git("-C", str(copy), "rev-parse", "review-base"), head)
                self.assertFalse((copy / ".codex").exists())
                self.assertIn("--sandbox", command)
                self.assertIn("read-only", command)
                output = Path(command[command.index("--output-last-message") + 1])
                output.write_text('{"requires_review": false}')
                return Mock(returncode=0)

            with patch.dict(os.environ, SUMIRE_CODEX_BIN=str(SCRIPT), GH_TOKEN="private-github-token"), \
                    patch.object(bridge, "Gateway", return_value=worker), \
                    patch.object(bridge.pwd, "getpwnam", return_value=Mock(pw_uid=65534, pw_gid=65534)), \
                    patch.object(bridge.subprocess, "run", side_effect=run):
                self.assertEqual(self.resolver.complete(self.payload, "complete update"),
                                 {"requires_review": False})

    def test_undecodable_worker_changes_stop_before_checkpoint_or_transfer(self):
        with worker_source() as source:
            worker = Mock(editable=True, workspace=source, before=bridge.edits.inventory(source))
            self.gateway.progress_key = "test-edit"
            for name, data in [(os.fsdecode(b"file-\xff"), b"new"), ("new.kt", b"\xff")]:
                with self.subTest(name=name):
                    path = source / name
                    path.write_bytes(data)
                    with self.assertRaisesRegex(bridge.policy.ReviewRequired, "Non-UTF-8") as review:
                        self.resolver._worker_result(worker, self.gateway, 0)
                    str(review.exception).encode("utf-8")
                    self.assertNotIn("test-edit", self.resolver.state.data["repairs"])
                    path.unlink()

    def test_paused_worker_keeps_restored_edits_and_the_latest_transcript(self):
        key, _ = self.resolver._session("direct-update", self.payload)
        restored = {"Feature.kt": {"text": "saved edit", "executable": False}}
        self.resolver.state.remember(key, self.resolver.task, edits=restored, transcript=["earlier"])
        gateway = Mock(token="gateway-only", server_port=12345, failure=None)

        def run(command, **kwargs):
            if command[:2] == ["sudo", "-u"]:
                workspace = kwargs["cwd"]
                self.assertIn("earlier", kwargs["input"])
                self.assertEqual((workspace / "Feature.kt").read_text(), "saved edit")
                (workspace / "Other.kt").write_text("new edit")
                self.resolver.state.data["used_tokens"] = self.resolver.limit
                with patch.object(self.resolver, "request", return_value={"input_tokens": 100}):
                    with self.assertRaises(bridge.BudgetPaused) as pause:
                        self.resolver.generate({"input": ["latest"]}, key)
                    gateway.failure = pause.exception
                return Mock(returncode=1)
            return Mock(returncode=0)

        with worker_source() as source, patch.dict(os.environ, SUMIRE_CODEX_BIN=str(SCRIPT)), \
                patch.object(bridge, "Gateway", return_value=gateway), \
                patch.object(bridge.pwd, "getpwnam", return_value=Mock(pw_uid=65534, pw_gid=65534)), \
                patch.object(bridge.subprocess, "run", side_effect=run), \
                patch.object(bridge, "reclaim_workspace") as reclaim:
            with self.assertRaises(bridge.BudgetPaused):
                self.resolver.complete(self.payload, "direct-update", editable=True)
            reclaim.assert_called_once()
            gateway.shutdown.assert_called_once()
            gateway.server_close.assert_called_once()
            saved = json.loads(self.resolver.state.file.read_text())["repairs"][key]
            self.assertEqual(saved["transcript"], ["earlier", "latest"])
            self.assertEqual(saved["edits"]["Feature.kt"], restored["Feature.kt"])
            self.assertEqual(saved["edits"]["Other.kt"]["text"], "new edit")
            self.assertEqual((source / "Feature.kt").read_text(), "source context")
            self.assertFalse((source / "Other.kt").exists())

    def test_real_worker_uid_can_start_write_results_and_cleanup_on_all_outcomes(self):
        if os.getuid() == 0 or not shutil.which("sudo"):
            self.skipTest("Requires a non-root parent and passwordless sudo")
        probe = subprocess.run(["sudo", "-n", "-u", "nobody", "true"], capture_output=True)
        if probe.returncode:
            self.skipTest("Passwordless sudo is unavailable")
        real_temporary_directory = tempfile.TemporaryDirectory
        worker_uid = pwd.getpwnam("nobody").pw_uid
        with worker_source() as source:
            source.parent.chmod(0o755)
            fake = source.parent / "codex"
            fake.write_text("#!/usr/bin/python3\n" +
                "import json, os, pathlib, sys\n" +
                "assert os.getuid() == " + str(worker_uid) + "\n" +
                "assert 'OPENAI_API_KEY' not in os.environ and 'GH_TOKEN' not in os.environ\n" +
                "editable = sys.argv[sys.argv.index('--sandbox') + 1] == 'workspace-write'\n" +
                "assert pathlib.Path('Feature.kt').read_text() in (('source context', 'direct edit') if editable else ('source context',))\n" +
                "assert os.access('Feature.kt', os.W_OK) == editable\n" +
                "if editable:\n" +
                "    replacement = pathlib.Path('replacement.tmp')\n" +
                "    replacement.write_text('direct edit'); replacement.chmod(0o600)\n" +
                "    replacement.replace('Feature.kt')\n" +
                "    pathlib.Path('related').mkdir(mode=0o700, exist_ok=True)\n" +
                "    pathlib.Path('related', 'New.kt').write_text('related change')\n" +
                "assert pathlib.Path(os.environ['CODEX_HOME'], 'config.toml').is_file()\n" +
                "assert pathlib.Path(sys.argv[sys.argv.index('--output-schema') + 1]).is_file()\n" +
                "pathlib.Path(os.environ['HOME'], 'nested').mkdir()\n" +
                "pathlib.Path(os.environ['HOME'], 'nested', 'private').write_text('worker state')\n" +
                "output = pathlib.Path(sys.argv[sys.argv.index('--output-last-message') + 1])\n" +
                "assert output.stat().st_uid != os.getuid()\n" +
                "output.write_text(json.dumps({'requires_review': False}))\n" +
                "sys.exit(23 if sys.stdin.read().endswith('fail') else 0)\n")
            fake.chmod(0o755)
            for outcome in ("success", "failure", "budget_pause", "editable", "editable_pause"):
                with self.subTest(outcome=outcome):
                    directories = []

                    def temporary_directory(*args, **kwargs):
                        temporary = real_temporary_directory(*args, **kwargs)
                        directories.append(Path(temporary.name))
                        return temporary

                    editable = outcome.startswith("editable")
                    paused = outcome.endswith("pause")
                    gateway = Mock(token="gateway-only", server_port=12345,
                                   failure=bridge.BudgetPaused("Daily allowance reached") if paused else None)
                    request = dict(self.payload, input="fail" if outcome == "failure" else "Feature.kt")
                    with patch.dict(os.environ, SUMIRE_CODEX_BIN=str(fake), SUMIRE_CODEX_USER="nobody"), \
                            patch.object(bridge, "Gateway", return_value=gateway), \
                            patch.object(bridge.tempfile, "TemporaryDirectory", side_effect=temporary_directory):
                        if paused:
                            with self.assertRaises(bridge.BudgetPaused):
                                self.resolver.complete(request, "Feature.kt", editable=editable)
                            if editable:
                                progress = self.resolver.state.data["repairs"][gateway.progress_key]
                                self.assertEqual(progress["edits"]["Feature.kt"]["text"], "direct edit")
                        elif outcome == "failure":
                            with self.assertRaisesRegex(RuntimeError, "Codex did not finish"):
                                self.resolver.complete(request, "Feature.kt")
                        else:
                            result = self.resolver.complete(request, "Feature.kt", editable=editable)
                            if editable:
                                self.assertEqual(result["edits"]["Feature.kt"]["text"], "direct edit")
                                self.assertEqual((source / "Feature.kt").read_text(), "source context")
                            else:
                                self.assertEqual(result, {"requires_review": False})
                    self.assertEqual(len(directories), 1)
                    self.assertFalse(directories[0].exists())

    def test_direct_edits_are_applied_and_cached_but_human_review_edits_are_not(self):
        with worker_source():
            Path("Feature.kt").write_text("<<<<<<< ours\nold\n=======\nnew\n>>>>>>> theirs\n")
            conflict = [("Feature.kt", Path("Feature.kt").read_text())]
            changed = {"Feature.kt": {"text": "merged code\n", "executable": False},
                       "related.kt": {"text": "related adjustment\n", "executable": False}}
            with patch.object(self.resolver, "complete", return_value={
                    "completed": True, "requires_review": False, "reason": "通常の更新", "edits": changed}):
                self.resolver.repair_update(conflict)
            self.assertEqual(Path("related.kt").read_text(), "related adjustment\n")
            Path("Feature.kt").write_text(conflict[0][1])
            with patch.object(self.resolver, "complete") as complete:
                self.resolver.repair_update(conflict)
                complete.assert_not_called()
            self.assertEqual(Path("Feature.kt").read_text(), "merged code\n")
            other = bridge.Resolver(task="different-update")
            with patch.object(other, "complete", return_value={
                    "completed": False, "requires_review": True, "reason": "互換性の破壊", "edits": changed}):
                with self.assertRaisesRegex(RuntimeError, "互換性"):
                    other.repair_update(conflict)
            self.assertEqual(Path("Feature.kt").read_text(), "merged code\n")

    def test_cached_invalid_edit_never_changes_the_source(self):
        with worker_source() as source:
            conflict = [("Feature.kt", "source context")]
            for task, text in (("marker", "<<<<<<< HEAD\n"), ("binary", "bad\0text")):
                client = bridge.Resolver(task=task)
                answer = {"completed": True, "requires_review": False,
                          "edits": {"Feature.kt": {"text": text, "executable": False}}}
                with self.subTest(text=text), patch.object(client, "complete", return_value=answer) as run:
                    for _ in range(2):
                        with self.assertRaises(RuntimeError):
                            client.repair_update(conflict)
                    run.assert_called_once()
                    self.assertEqual((source / "Feature.kt").read_text(), "source context")

    def test_large_conflict_is_referenced_by_path_and_review_decision_is_reused(self):
        with worker_source() as source:
            original = "unchanged\n" * 50000 + "<<<<<<< ours\na\n||||||| base\nb\n=======\nc\n>>>>>>> theirs\n"
            (source / "Feature.kt").write_text(original)
            answer = {"completed": False, "requires_review": True, "reason": "要確認"}
            with patch.object(bridge.Resolver, "complete", return_value=answer) as run:
                for _ in range(2):
                    with self.assertRaisesRegex(bridge.policy.ReviewRequired, "要確認"):
                        bridge.Resolver().repair_update([("Feature.kt", original)])
                run.assert_called_once()
                self.assertEqual(json.loads(run.call_args.args[0]["input"]),
                                 {"conflicts": ["Feature.kt"], "whole_update": {}})
            self.assertEqual((source / "Feature.kt").read_text(), original)

    def handler(self, authenticated=True):
        handler = object.__new__(bridge.Handler)
        handler.path = "/v1/responses"
        handler.headers = {"Content-Length": "2", "Authorization": "Bearer local-only" if authenticated else "Bearer wrong"}
        handler.rfile = io.BytesIO(b"{}")
        handler.wfile = io.BytesIO()
        handler.server = self.gateway
        handler.send_error = Mock()
        handler.send_response = Mock()
        handler.send_header = Mock()
        handler.end_headers = Mock()
        return handler

    def test_sse_final_event_is_emitted_only_after_usage_was_saved(self):
        with patch.object(self.resolver, "request", side_effect=[{"input_tokens": 100}, self.answer()]):
            handler = self.handler()
            handler.do_POST()
        self.assertIn(b"event: response.completed", handler.wfile.getvalue())
        persisted = json.loads(self.resolver.state.file.read_text())
        self.assertEqual(persisted["used_tokens"], 1000)
        self.assertEqual(persisted["pending"], {})

    def test_unauthorized_request_never_reaches_api(self):
        with patch.object(self.resolver, "request") as send:
            handler = self.handler(authenticated=False)
            handler.do_POST()
            handler.send_error.assert_called_once_with(403)
            send.assert_not_called()

    def test_gateway_failure_is_latched_across_codex_retries(self):
        with patch.object(self.resolver, "request", side_effect=RuntimeError("unavailable")) as send:
            first = self.handler()
            first.do_POST()
            second = self.handler()
            second.do_POST()
            self.assertEqual(send.call_count, 1)
            self.assertIsInstance(self.gateway.failure, RuntimeError)
            second.send_response.assert_called_once_with(502)


if __name__ == "__main__":
    unittest.main()
