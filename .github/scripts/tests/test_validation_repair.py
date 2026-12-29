import copy
import io
import json
import os
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch
import zipfile

import test_sync_upstream as fixtures

sync = fixtures.sync
repair = sync.validation_repair


class ProvenanceTests(unittest.TestCase):
    def setUp(self):
        self.repo = "ajctrl/Sumire"
        common = dict(status="completed", conclusion="success", head_branch="dev", head_sha="a" * 40,
                      repository={"full_name": self.repo}, head_repository={"full_name": self.repo}, run_attempt=1)
        self.run = dict(common, event="workflow_run", path=".github/workflows/sync-upstream.yml",
                        conclusion="failure", display_title="Validate upstream 10:1")
        self.source = dict(common, event="workflow_dispatch", path=".github/workflows/prepare-upstream-sync.yml")
        self.plan = dict(version=2, repository=self.repo, run_id=10, run_attempt=1, changed=True,
                         paused=False, review_required=False, full_validation=True,
                         base="a" * 40, head="b" * 40, pr=6)
        self.jobs = [{"name": "prepare", "conclusion": "success"},
                     {"id": 3, "name": "validate / Full build, tests and lint", "conclusion": "failure", "html_url": "job-url"}]

    def api(self, path):
        if path.endswith("runs/20"):
            return self.run
        if path.endswith("runs/10/attempts/1"):
            return self.source
        if "/runs/10/artifacts?" in path:
            return {"artifacts": [{"name": "sumire-sync-plan-10-1", "id": 7, "expired": False}]}
        if "/runs/20/attempts/1/jobs?" in path:
            return {"jobs": self.jobs}
        self.fail(path)

    def raw(self, path):
        if path.endswith("artifacts/7/zip"):
            stream = io.BytesIO()
            with zipfile.ZipFile(stream, "w") as archive:
                archive.writestr("sync-plan.json", json.dumps(self.plan))
            return stream.getvalue()
        if path.endswith("jobs/3/logs"):
            return b"test failure: unexpected state"
        self.fail(path)

    def load(self):
        with patch.object(repair, "api", side_effect=self.api), patch.object(repair, "raw", side_effect=self.raw):
            return repair.failure(self.repo, "20")

    def test_nazuna_build_and_device_failures_are_repairable(self):
        for name in ("nazuna / unit-and-build", "nazuna / nazuna-emulator-test"):
            with self.subTest(job=name):
                self.jobs[1]["name"] = name
                plan, evidence = self.load()
                self.assertEqual(plan, self.plan)
                self.assertEqual([item["job"] for item in evidence], [name])

    def test_only_trusted_preparation_supplies_candidate(self):
        plan, logs = self.load()
        self.assertEqual(plan, self.plan)
        self.assertEqual(logs[0]["log"], "test failure: unexpected state")

    def test_rejects_foreign_runs_wrong_workflows_and_artifact_identity(self):
        for target, key, value in ((self.run, "event", "pull_request"),
                                   (self.run, "head_branch", "feature"),
                                   (self.run, "display_title", "arbitrary untrusted title"),
                                   (self.source, "path", ".github/workflows/fork-validation.yml"),
                                   (self.source, "head_repository", {"full_name": "attacker/fork"}),
                                   (self.plan, "run_attempt", 2), (self.plan, "repository", "attacker/fork")):
            old = copy.deepcopy(target[key])
            with self.subTest(key=key, value=value):
                target[key] = value
                with self.assertRaises(ValueError):
                    self.load()
                target[key] = old

    def test_success_cancelled_stale_base_and_nonvalidation_failures_do_not_repair(self):
        for conclusion in ("success", "cancelled"):
            self.run["conclusion"] = conclusion
            self.assertIsNone(self.load())
        self.run["conclusion"] = "failure"
        self.run["head_sha"] = "c" * 40
        self.assertIsNone(self.load())
        self.run["head_sha"] = "a" * 40
        for name in ("merge", "release / publish", "prepare"):
            self.jobs[1]["name"] = name
            self.assertIsNone(self.load())


class RepairIntegrationTests(fixtures.MergeFixture):
    def candidate(self):
        with patch.dict(os.environ, OPENAI_BUDGET_FILE=str(self.root / "ledger")):
            self.invoke()
        self.head = self.git("rev-parse", "HEAD")
        self.branch = self.git("branch", "--show-current")
        self.next_state = json.loads(Path(".github/upstream.json").read_text())
        self.git("switch", "dev")
        self.plan = dict(base=self.base, head=self.head, pr=42)
        self.pull = dict(state="open", draft=False, base={"ref": "dev"}, head={
            "sha": self.head, "ref": self.branch, "repo": {"full_name": "ajctrl/Sumire"}})
        (self.root / "outputs").unlink()

    def resume(self, edits=None, error=None, after_api=None):
        def response(payload, path, *, editable=False):
            if error:
                raise error
            if not editable:
                return {"requires_review": False, "reason": "通常の更新"}
            return {"completed": True, "requires_review": False, "reason": "diagnosed failure", "edits": edits or {}}
        def api(path):
            if path.endswith("/git/ref/heads/dev"):
                return {"object": {"sha": self.base}}
            return self.pull
        env = dict(OPENAI_API_KEY="test-only", OPENAI_BUDGET_FILE=str(self.root / "ledger"),
                   SUMIRE_FAILED_VALIDATION_RUN="20")
        with patch.dict(os.environ, **env), \
                patch.object(repair, "failure", return_value=(self.plan, [{"log": "test failed", "url": "job"}])), \
                patch.object(sync, "api", side_effect=after_api or api), \
                patch.object(sync, "run", side_effect=self.fake_run), \
                patch.object(sync.conflict_resolver.Resolver, "complete", side_effect=response) as complete:
            sync.main()
        return complete

    def test_clean_merge_failure_is_repaired_then_all_validation_is_requested(self):
        self.candidate()
        calls = self.resume({"fork.txt": {"text": "fixed integration\n", "executable": False}})
        repaired = self.git("rev-parse", "HEAD")
        self.assertNotEqual(repaired, self.head)
        self.assertEqual(self.git("show", "-s", "--format=%P", repaired), self.head)
        self.assertEqual(self.git("ls-remote", "origin", f"refs/heads/{self.branch}").split()[0], repaired)
        self.assertEqual(repair.candidate_depth(sync, self.base, self.target, repaired, self.next_state), 1)
        self.assertIn("full_validation=true", (self.root / "outputs").read_text())
        edit, review = calls.call_args_list
        self.assertTrue(edit.kwargs["editable"])
        self.assertFalse(review.kwargs.get("editable", False))
        self.assertIn(self.git("rev-parse", "HEAD^{tree}"), review.args[0]["input"])
        description = json.loads(edit.args[0]["input"])
        self.assertEqual(description["conflicts"], [])
        self.assertEqual(description["whole_update"]["candidate"], self.head)
        self.assertNotIn("diff", description["whole_update"])
        self.git("switch", "dev")
        self.git("branch", "-D", self.branch)
        with patch.dict(os.environ, OPENAI_BUDGET_FILE=str(self.root / "ledger")):
            self.invoke([{"number": 42, "state": "open"}])
        self.assertEqual(self.git("rev-parse", "HEAD"), repaired)

    def test_successful_repair_never_materializes_the_full_shift_jis_patch(self):
        path = os.fsdecode("docs/新規資料.txt".encode("cp932"))
        content = self.add_upstream_shift_jis(path)
        self.git("config", "core.quotePath", "false")
        self.candidate()
        with patch.object(sync, "review_patch") as capture:
            calls = self.resume({"fork.txt": {"text": "fixed\n", "executable": False}})
            capture.assert_not_called()
        self.assertEqual(calls.call_count, 2)
        self.assertEqual(Path(path).read_bytes(), content)
        self.assertIn(path, sync.diff_paths(self.base, "HEAD"))
        self.assertIn("full_validation=true", (self.root / "outputs").read_text())

    def test_validation_handoff_attaches_exact_failed_candidate_despite_local_edits(self):
        content = self.add_upstream_shift_jis()
        self.candidate()
        expected = subprocess.check_output(["git", "diff", self.base, self.head, "--"])
        self.assertIn(b"+" + content, expected)
        self.resume({"app/build.gradle": {"text": 'versionName "1.7.129"\nversionCode 999\n', "executable": False}})
        self.record_review.assert_called_once()
        self.assertEqual(self.record_review.call_args.args[5], expected)
        self.assertIn("review_required=true", (self.root / "outputs").read_text())

    def test_stale_candidate_never_calls_codex_or_pushes(self):
        self.candidate()
        self.pull["head"]["sha"] = "c" * 40
        calls = self.resume()
        calls.assert_not_called()
        self.assertIn("paused=true", (self.root / "outputs").read_text())
        self.assertEqual(self.git("rev-parse", "HEAD"), self.base)

    def test_stale_dev_never_calls_codex(self):
        self.candidate()
        self.plan["base"] = "c" * 40
        self.resume().assert_not_called()
        self.assertEqual(self.git("rev-parse", "HEAD"), self.base)

    def test_candidate_change_during_repair_prevents_push(self):
        self.candidate()
        changed = copy.deepcopy(self.pull)
        changed["head"]["sha"] = "c" * 40
        with self.assertRaisesRegex(RuntimeError, "changed during repair"):
            self.resume({"fork.txt": {"text": "fix\n", "executable": False}},
                        after_api=iter([self.pull, changed, {"object": {"sha": self.base}}]))
        self.assertEqual(self.git("ls-remote", "origin", f"refs/heads/{self.branch}").split()[0], self.head)

    def test_release_version_changes_are_handed_off(self):
        self.candidate()
        self.resume({"app/build.gradle": {"text": 'versionName "1.7.129"\nversionCode 999\n', "executable": False}})
        self.record_review.assert_called_once()
        self.assertIn("release version numbers", self.record_review.call_args.args[4])
        self.assertEqual(self.git("ls-remote", "origin", f"refs/heads/{self.branch}").split()[0], self.head)

    def test_budget_pause_records_candidate_and_scheduled_run_resumes_it(self):
        self.candidate()
        self.resume(error=sync.conflict_resolver.BudgetPaused("daily allowance"))
        state = json.loads((self.root / "ledger").read_text())
        self.assertEqual(state["repairs"][repair.pending_key(self.base, self.head)]["failed_run"], "20")
        self.assertIn("paused=true", (self.root / "outputs").read_text())
        self.git("switch", "dev")
        with patch.dict(os.environ, OPENAI_BUDGET_FILE=str(self.root / "ledger")), \
                patch.object(repair, "resume") as resume:
            self.invoke()
        resume.assert_called_once()
        self.assertEqual(resume.call_args.args[1], "20")

    def paused_candidate(self):
        self.candidate()
        self.resume(error=sync.conflict_resolver.BudgetPaused("daily allowance"))
        self.git("switch", "dev")
        self.git("branch", "-D", self.branch)  # Fresh checkout on the next run.
        (self.root / "outputs").unlink()
        self.pull.update(number=42, base={"ref": "dev", "sha": self.base})
        env = patch.dict(os.environ, OPENAI_API_KEY="test-only", OPENAI_BUDGET_FILE=str(self.root / "ledger"))
        env.start()
        self.addCleanup(env.stop)
        return repair.pending_key(self.base, self.head)

    def test_cancelled_rerun_expires_pending_repair_and_revalidates_exact_candidate(self):
        key = self.paused_candidate()
        ledger = self.root / "ledger"
        state = json.loads(ledger.read_text())
        state.update(used_tokens=123, pending={"reservation": 456})
        state["repairs"]["other"] = {"task": "another-task"}
        ledger.write_text(json.dumps(state))
        run = dict(status="completed", conclusion="cancelled", event="workflow_run",
                   path=".github/workflows/sync-upstream.yml", head_branch="dev",
                   repository={"full_name": "ajctrl/Sumire"}, head_repository={"full_name": "ajctrl/Sumire"})
        with patch.object(repair, "api", return_value=run) as lookup, \
                patch.object(sync.conflict_resolver.Resolver, "complete") as complete:
            self.invoke([self.pull])
            outputs = dict(line.split("=", 1) for line in (self.root / "outputs").read_text().splitlines())
            self.assertEqual(outputs, dict(changed="true", paused="false", full_validation="true",
                                           review_required="false", base=self.base, head=self.head, pr="42"))
            self.assertEqual(self.git("rev-parse", "HEAD"), self.head)
            restored = json.loads(ledger.read_text())
            self.assertNotIn(key, restored["repairs"])
            self.assertEqual(restored["repairs"]["other"], {"task": "another-task"})
            self.assertEqual(restored["used_tokens"], 123)
            self.assertEqual(restored["pending"], state["pending"])
            self.git("switch", "dev")
            self.git("branch", "-D", self.branch)
            self.invoke([self.pull])
            lookup.assert_called_once_with("repos/ajctrl/Sumire/actions/runs/20")
            complete.assert_not_called()

    def test_ineligible_repair_does_not_revalidate_a_changed_or_missing_pr(self):
        key = self.paused_candidate()
        changed = dict(self.pull, head=dict(self.pull["head"], sha="c" * 40))
        moved = dict(self.pull, base={"ref": "dev", "sha": "d" * 40})
        with patch.object(repair, "failure", return_value=None):
            for pulls in ([], [changed], [moved], [dict(self.pull, number=43)],
                          [dict(self.pull, draft=True)], [dict(self.pull, state="closed")]):
                with self.subTest(pulls=pulls):
                    self.invoke(pulls)
                    path = self.root / "outputs"
                    outputs = path.read_text()
                    path.unlink()
                    self.assertIn("paused=true", outputs)
                    self.assertNotIn("changed=true", outputs)
                    self.assertIn(key, json.loads((self.root / "ledger").read_text())["repairs"])
                    self.assertEqual(self.git("rev-parse", "HEAD"), self.base)

    def test_legacy_pending_repair_can_revalidate_without_saved_pr_number(self):
        key = self.paused_candidate()
        ledger = self.root / "ledger"
        state = json.loads(ledger.read_text())
        del state["repairs"][key]["pr"]
        ledger.write_text(json.dumps(state))
        with patch.object(repair, "failure", return_value=None):
            self.invoke([self.pull])
        self.assertIn("full_validation=true", (self.root / "outputs").read_text())
        self.assertNotIn(key, json.loads(ledger.read_text())["repairs"])

    def test_direct_dispatch_without_eligible_failure_stays_paused(self):
        with patch.dict(os.environ, SUMIRE_FAILED_VALIDATION_RUN="20"), \
                patch.object(repair, "failure", return_value=None), patch.object(sync, "api") as api:
            sync.main()
        api.assert_not_called()
        self.assertIn("paused=true", (self.root / "outputs").read_text())

    def test_no_progress_hands_off_instead_of_looping(self):
        self.candidate()
        self.resume()
        self.record_review.assert_called_once()
        self.assertIn("Repair made no changes", self.record_review.call_args.args[4])
        self.assertIn("review_required=true", (self.root / "outputs").read_text())

    def test_worker_failure_hands_off_with_validation_link(self):
        self.candidate()
        self.resume(error=RuntimeError("Codex changed a protected path"))
        self.record_review.assert_called_once()
        reason = self.record_review.call_args.args[4]
        self.assertIn("protected path", reason)
        self.assertIn("/actions/runs/20", reason)

    def apply_repairs(self, count):
        self.candidate()
        for attempt in range(1, count + 1):
            calls = self.resume({"fork.txt": {"text": f"fix {attempt}\n", "executable": False}})
            self.assertEqual([(call.args[1], call.kwargs.get("editable", False))
                              for call in calls.call_args_list],
                             [("direct-update", True), ("complete update", False)])
            self.record_review.assert_not_called()
            self.head = self.git("rev-parse", "HEAD")
            self.plan["head"] = self.head
            self.pull["head"]["sha"] = self.head
            self.git("switch", "dev")
        self.assertEqual(repair.candidate_depth(sync, self.base, self.target, self.head, self.next_state), count)

    def test_more_than_two_repairs_continue_but_repeated_candidate_is_handed_off(self):
        self.apply_repairs(5)
        calls = self.resume({"fork.txt": {"text": "fix 1\n", "executable": False}})
        calls.assert_called_once()
        self.record_review.assert_called_once()
        self.assertIn("previous candidate tree", self.record_review.call_args.args[4])
        self.assertEqual(self.git("ls-remote", "origin", f"refs/heads/{self.branch}").split()[0], self.head)
        self.git("reset", "--hard", self.head)
        self.git("switch", "dev")
        self.pending_review.return_value = {"html_url": "review-url", "body": "review pending"}
        calls = self.resume()
        calls.assert_not_called()
        self.assertEqual(self.record_review.call_count, 1)

    def test_ten_repairs_are_allowed_but_eleventh_is_handed_off_without_codex(self):
        self.apply_repairs(10)
        calls = self.resume({"fork.txt": {"text": "fix 11\n", "executable": False}})
        calls.assert_not_called()
        self.record_review.assert_called_once()
        self.assertIn("after 10 repairs", self.record_review.call_args.args[4])
        self.assertEqual(self.git("ls-remote", "origin", f"refs/heads/{self.branch}").split()[0], self.head)

    def test_hand_modified_candidate_cannot_be_reused(self):
        self.candidate()
        self.git("switch", "--detach", self.head)
        Path("fork.txt").write_text("unreviewed modification")
        self.commit("manual edit")
        modified = self.git("rev-parse", "HEAD")
        with self.assertRaises(sync.conflict_resolver.policy.ReviewRequired):
            repair.candidate_depth(sync, self.base, self.target, modified, self.next_state)


if __name__ == "__main__":
    unittest.main()
