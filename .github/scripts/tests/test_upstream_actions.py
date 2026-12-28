import copy
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "upstream-actions.py"
spec = importlib.util.spec_from_file_location("actions_review", SCRIPT)
actions = importlib.util.module_from_spec(spec)
spec.loader.exec_module(actions)


class ActionsReviewTests(unittest.TestCase):
    def git(self, *args):
        return subprocess.check_output(["git", *args], text=True, stderr=subprocess.PIPE).strip()

    def commit(self, subject):
        self.git("add", ".")
        self.git("commit", "-m", subject)
        return self.git("rev-parse", "HEAD")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(root)
        self.git("init", "-b", "dev", "source")
        os.chdir(root / "source")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.com")
        self.workflow = Path(".github/workflows/android.yml")
        self.workflow.parent.mkdir(parents=True)
        self.workflow.write_text("original\n")
        self.start = self.commit("old upstream")
        self.state = dict(repository=actions.sync.UPSTREAM, tag="v1.0.0", commit=self.start)
        self.branch = "upstream-actions/" + self.start[:12]
        self.git("switch", "-c", "upstream")
        self.workflow.write_text("upstream </pre> change\n")
        Path("application.kt").write_text("unrelated")
        self.first = self.commit("upstream release")
        self.workflow.unlink()
        self.second = self.commit("delete workflow")
        Path("application.kt").write_text("unrelated change")
        self.third = self.commit("app only")
        self.git("tag", "-a", "v1.0.1", self.first, "-m", "annotated release")
        self.git("tag", "v1.0.2", self.second)
        self.git("tag", "v1.0.3", self.third)
        self.upstream = str(root / "upstream.git")
        self.git("clone", "--bare", ".", self.upstream)
        self.git("switch", "dev")
        self.workflow.write_text("fork policy\n")
        Path(actions.CHECKPOINT).write_text(json.dumps(self.state))
        self.base = self.commit("fork")
        self.git("init", "--bare", str(root / "remote"))
        self.git("remote", "add", "origin", str(root / "remote"))
        self.git("push", "origin", "dev")
        self.pulls = []
        self.writes = []
        self.comments = {}
        for context in (patch.object(actions.sync, "api", side_effect=self.api),
                        patch.object(actions, "UPSTREAM_URL", self.upstream),
                        patch.object(actions, "publish", side_effect=self.publish),
                        patch.dict(os.environ, OPENAI_API_KEY="", GITHUB_STEP_SUMMARY="")):
            context.start()
            self.addCleanup(context.stop)

    def api(self, endpoint):
        path = endpoint.removeprefix(f"repos/{actions.REPO}/").split("?")[0]
        if path == "pulls":
            return copy.deepcopy(self.pulls[::-1])
        if path.startswith("pulls/"):
            pull = self.pulls[int(path.split("/")[1]) - 1]
            pull["head"]["sha"] = self.git("rev-parse", "origin/" + pull["head"]["ref"])
            return copy.deepcopy(pull)
        if path.startswith("issues/"):
            return copy.deepcopy(self.comments[int(path.split("/")[1])])
        self.fail(endpoint)

    def publish(self, endpoint, data, method="POST"):
        self.writes.append((method, endpoint))
        if endpoint == "pulls":
            self.assertEqual(method, "POST")
            self.assertTrue(data["draft"])
            self.assertEqual(data["base"], "dev")
            number = len(self.pulls) + 1
            self.comments[number] = []
            head = dict(repo={"full_name": actions.REPO}, ref=data["head"],
                        sha=self.git("rev-parse", "origin/" + data["head"]))
            pull = dict(data, head=head, base={"ref": "dev"}, user={"login": actions.BOT},
                        number=number, state="open", html_url="pr-url")
            self.pulls.append(pull)
            return copy.deepcopy(pull)
        if method == "POST":
            number = int(endpoint.split("/")[1])
            self.assertEqual(endpoint, f"issues/{number}/comments")
            comment = dict(data, id=100 + number, user={"login": actions.BOT})
            self.comments[number].append(comment)
        else:
            self.assertEqual(method, "PATCH")
            comment_id = int(endpoint.split("/")[-1])
            self.assertEqual(endpoint, f"issues/comments/{comment_id}")
            comment = next(c for c in self.comments[comment_id - 100] if c["id"] == comment_id)
            self.assertEqual(comment["user"]["login"], actions.BOT)
            comment.update(data)
        return copy.deepcopy(comment)

    def checkpoint(self, branch=None):
        return json.loads(self.git("show", f"origin/{branch or self.branch}:{actions.CHECKPOINT}"))

    def change_upstream_workflow(self, content):
        self.git("switch", "upstream")
        self.workflow.parent.mkdir(parents=True, exist_ok=True)
        self.workflow.write_text(content)
        commit = self.commit("change upstream workflow")
        self.git("switch", "dev")
        return commit

    def fail_second_report_update(self):
        actions.review(self.state, "v1.0.1", self.first)
        with patch.object(actions, "publish", side_effect=RuntimeError("PATCH failed")):
            with self.assertRaisesRegex(RuntimeError, "PATCH failed"):
                actions.review(self.state, "v1.0.2", self.second)
        self.assertEqual(self.checkpoint()["commit"], self.second)
        self.assertIn(self.first, self.comments[1][0]["body"])

    def merge_first_review(self):
        actions.review(self.state, "v1.0.1", self.first)
        self.git("merge", "--no-ff", "--no-edit", "origin/" + self.branch)
        self.pulls[0].update(state="closed", merged_at="2026-01-01T00:00:00Z")

    def reopen_first_review(self, *, close_second=True):
        actions.review(self.state, "v1.0.1", self.first)
        self.pulls[0].update(state="closed", closed_at="2026-01-01T00:00:00Z")
        actions.review(self.state, "v1.0.2", self.second)
        if close_second:
            self.pulls[1].update(state="closed", closed_at="2026-01-02T00:00:00Z")
        self.pulls[0].update(state="open", closed_at=None)

    def test_cumulative_draft_and_no_workflow_or_app_installed(self):
        with patch.object(actions, "analysis", return_value="手動確認") as summary:
            actions.review(self.state, "v1.0.1", self.first)
            initial = self.git("rev-parse", "origin/" + self.branch)
            self.assertIn("手動確認", self.comments[1][0]["body"])
            self.assertIn("&lt;/pre&gt;", self.comments[1][0]["body"])
            self.assertNotIn("application.kt", self.comments[1][0]["body"])
            actions.review(self.state, "v1.0.1", self.first)
            self.assertEqual(self.writes, [("POST", "pulls"), ("POST", "issues/1/comments"),
                                           ("PATCH", "issues/comments/101")])
            actions.review(self.state, "v1.0.2", self.second)
            head = self.git("rev-parse", "origin/" + self.branch)
            self.assertEqual(self.git("rev-parse", head + "^"), initial)
            self.assertIn("deleted file mode", self.comments[1][0]["body"])
            self.assertIn("-original", self.comments[1][0]["body"])
            self.assertEqual(len(self.pulls), 1)
            actions.review(self.state, "v1.0.3", self.third)
            self.assertEqual(self.git("rev-parse", "origin/" + self.branch), head)
            self.assertEqual(summary.call_count, 2)
        self.assertEqual(self.git("diff", "--name-only", self.base, head), actions.CHECKPOINT)
        self.assertEqual(json.loads(self.git("show", head + ":" + actions.CHECKPOINT))["commit"], self.second)
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual(self.git("rev-parse", "HEAD"), self.base)

    def test_unchanged_actions_skip_pr(self):
        actions.review(self.state, "v1.0.1", self.start)
        self.assertFalse(self.pulls)

    def test_mixed_encodings_use_raw_patch_for_identity_and_readable_text_for_display(self):
        self.git("switch", "upstream")
        self.workflow.parent.mkdir(parents=True, exist_ok=True)
        self.workflow.write_text("署名手順\n", encoding="utf-8")
        Path(".github/notes.txt").write_bytes("日本語 </pre>\n".encode("shift_jis"))
        Path(".github/other.txt").write_bytes(b"broken \x81\n")
        target = self.commit("mixed encodings")
        self.git("switch", "dev")
        raw = subprocess.check_output(["git", "diff", "--no-renames", "--full-index",
                                       self.start, target, "--", ".github"])
        with patch.object(actions, "analysis", return_value="確認") as analyze:
            actions.review(self.state, "v1.0.4", target)
            actions.review(self.state, "v1.0.4", target)
            analyze.assert_called_once()
        body = self.comments[1][0]["body"]
        self.assertIn(hashlib.sha256(raw).hexdigest(), body)
        self.assertIn("+署名手順", body)
        self.assertIn("+日本語 &lt;/pre&gt;", body)
        self.assertIn(r"+broken \x81", body)
        self.assertEqual(len(self.pulls), 1)
        self.assertEqual(self.checkpoint()["commit"], target)

    def test_analysis_tracks_fork_automation_but_ignores_app_sync(self):
        with patch.object(actions, "analysis", side_effect=["old summary", "new summary"]) as analyze:
            actions.review(self.state, "v1.0.2", self.second)
            head = self.git("rev-parse", "origin/" + self.branch)
            actions.sync.STATE.write_text('{"tag":"v1.0.3"}\n')
            Path("application.kt").write_text("app update\n")
            self.commit("sync app")
            self.git("push", "origin", "dev")
            actions.review(self.state, "v1.0.3", self.third)
            self.assertEqual(analyze.call_count, 1)
            self.workflow.write_text("changed fork policy\n")
            self.commit("update fork automation")
            self.git("push", "origin", "dev")
            actions.review(self.state, "v1.0.3", self.third)
            actions.review(self.state, "v1.0.3", self.third)
            first, second = analyze.call_args_list
            self.assertEqual(first.args[:2], second.args[:2])
            self.assertNotEqual(first.args[2], second.args[2])
        self.assertEqual(len(self.pulls), 1)
        self.assertEqual(self.git("rev-parse", "origin/" + self.branch), head)
        self.assertEqual(len(self.comments[1]), 1)
        self.assertIn("new summary", self.comments[1][0]["body"])
        self.assertNotIn("old summary", self.comments[1][0]["body"])

    def test_deferred_analysis_publishes_diff_without_spending_then_reuses_draft(self):
        with patch.object(actions.sync.conflict_resolver, "Resolver", autospec=True) as resolver:
            actions.review(self.state, "v1.0.1", self.first)
            resolver.assert_not_called()
            self.assertIn("pending -->", self.comments[1][0]["body"])
            self.assertIn("-original", self.comments[1][0]["body"])
            resolver.return_value.complete.return_value = {"summary": "analysis after validation"}
            with patch.dict(os.environ, OPENAI_API_KEY="test"):
                actions.review(self.state, "v1.0.1", self.first)
            resolver.assert_called_once()
        self.assertEqual(len(self.pulls), 1)
        self.assertEqual(len(self.comments[1]), 1)
        self.assertIn("analysis after validation", self.comments[1][0]["body"])

    def test_analysis_uses_read_only_resolver_from_confirmed_commit(self):
        with patch.dict(os.environ, OPENAI_API_KEY="test"), \
                patch.object(actions.sync.conflict_resolver, "Resolver", autospec=True) as resolver:
            resolver.return_value.complete.return_value = {"summary": "分析"}
            actions.review(self.state, "v1.0.1", self.first)
        self.assertEqual(resolver.call_args.kwargs["revisions"], (self.start, self.first))
        call = resolver.return_value.complete.call_args
        self.assertEqual(call.args[1], "actions-review")
        self.assertFalse(call.kwargs.get("editable", False))
        self.assertIn("<pre>分析</pre>", self.comments[1][0]["body"])

    def test_upstream_revert_refreshes_open_draft_without_analysis(self):
        actions.review(self.state, "v1.0.1", self.first)
        reverted = self.change_upstream_workflow("original\n")
        with patch.object(actions, "analysis") as analyze:
            actions.review(self.state, "v1.0.4", reverted)
            analyze.assert_not_called()
        self.assertEqual(len(self.pulls), 1)
        self.assertEqual(self.checkpoint()["commit"], reverted)
        self.assertIn("現在の差分はありません", self.comments[1][0]["body"])

    def test_failed_draft_creation_reuses_pushed_checkpoint(self):
        with patch.object(actions, "publish", side_effect=RuntimeError("POST failed")):
            with self.assertRaisesRegex(RuntimeError, "POST failed"):
                actions.review(self.state, "v1.0.2", self.second)
        head = self.git("rev-parse", "origin/" + self.branch)
        actions.review(self.state, "v1.0.3", self.third)
        self.assertEqual(self.git("rev-parse", "origin/" + self.branch), head)
        self.assertEqual(self.writes, [("POST", "pulls"), ("POST", "issues/1/comments")])
        self.assertIn(self.second, self.comments[1][0]["body"])

    def test_latest_confirmed_tag_is_rechecked_without_starting_a_review(self):
        tag = self.state["tag"]
        release = dict(tag_name=tag, draft=False, prerelease=False)
        self.git("--git-dir", self.upstream, "tag", tag, self.start)
        with patch.dict(os.environ, GITHUB_REPOSITORY=actions.REPO, GITHUB_REF="refs/heads/dev"), \
                patch.object(actions.sync, "api", return_value=release), \
                patch.object(actions, "warn") as warning, patch.object(actions, "review") as review:
            actions.main()
            warning.assert_not_called()

            self.git("--git-dir", self.upstream, "tag", "-f", tag, self.first)
            actions.main()
            warning.assert_called_once()
            self.assertIn(tag, warning.call_args.args[0])
            self.assertIn(actions.CHECKPOINT, warning.call_args.args[0])
            review.assert_not_called()
        self.assertEqual(json.loads(Path(actions.CHECKPOINT).read_text()), self.state)

    def test_manual_commits_and_ready_pr_are_not_overwritten(self):
        actions.review(self.state, "v1.0.1", self.first)
        self.pulls[0]["draft"] = False
        actions.review(self.state, "v1.0.2", self.second)
        self.pulls[0]["draft"] = True
        self.git("switch", "--detach", "origin/" + self.branch)
        self.workflow.write_text("manual\n")
        manual = self.commit("adopt selected edits")
        self.git("push", "origin", f"HEAD:refs/heads/{self.branch}")
        self.git("switch", "dev")
        actions.review(self.state, "v1.0.2", self.second)
        self.assertEqual(self.git("rev-parse", "origin/" + self.branch), manual)
        self.assertEqual(self.writes, [("POST", "pulls"), ("POST", "issues/1/comments")])

    def test_pr_can_recover_after_analysis_failure(self):
        with patch.object(actions, "analysis", side_effect=RuntimeError("unavailable")):
            with self.assertRaisesRegex(RuntimeError, "unavailable"):
                actions.review(self.state, "v1.0.1", self.first)
        self.assertEqual(self.writes, [("POST", "pulls"), ("POST", "issues/1/comments")])
        with patch.object(actions, "analysis", return_value="分析"):
            actions.review(self.state, "v1.0.1", self.first)
        self.assertEqual(self.writes, [("POST", "pulls"), ("POST", "issues/1/comments"),
                                           ("PATCH", "issues/comments/101")])

    def test_does_not_update_another_authors_pr(self):
        actions.review(self.state, "v1.0.1", self.first)
        self.pulls[0]["user"]["login"] = "other"
        with self.assertRaisesRegex(RuntimeError, "owner"):
            actions.review(self.state, "v1.0.2", self.second)
        self.assertEqual(self.writes, [("POST", "pulls"), ("POST", "issues/1/comments")])

    def test_ready_during_analysis_preserves_manual_body_and_stops_posting(self):
        def take_over(*args):
            self.pulls[0].update(title="custom title", body="manual note", draft=False)
            return "obsolete analysis"

        with patch.object(actions, "analysis", side_effect=take_over):
            actions.review(self.state, "v1.0.1", self.first)
        self.assertEqual(self.pulls[0]["body"], "manual note")
        self.assertEqual(self.pulls[0]["title"], "custom title")
        self.assertNotIn("obsolete analysis", self.comments[1][0]["body"])
        self.assertEqual(len(self.writes), 2)

    def test_draft_body_and_other_comments_survive_auto_updates(self):
        actions.review(self.state, "v1.0.1", self.first)
        self.pulls[0]["body"] = "notes"
        manual = dict(id=10, user={"login": "maintainer"}, body=actions.REPORT + "notes")
        self.comments[1].insert(0, manual)
        with patch.object(actions, "analysis", return_value="new analysis"):
            actions.review(self.state, "v1.0.2", self.second)
        self.assertEqual(self.pulls[0]["body"], "notes")
        self.assertEqual(manual["body"], actions.REPORT + "notes")
        self.assertIn("new analysis", self.comments[1][1]["body"])
        self.assertEqual(len(self.comments[1]), 2)

    def test_failed_report_update_then_revert_reconciles_actual_checkpoint(self):
        self.fail_second_report_update()
        reverted = self.change_upstream_workflow("upstream </pre> change\n")
        actions.review(self.state, "v1.0.4", reverted)
        self.assertEqual(self.checkpoint()["commit"], reverted)
        self.assertIn(reverted, self.comments[1][0]["body"])
        self.assertIn("v1.0.4", self.comments[1][0]["body"])
        self.assertNotIn("deleted file mode", self.comments[1][0]["body"])

    def test_failed_update_retries_report_only_for_identical_target(self):
        self.fail_second_report_update()
        head = self.git("rev-parse", "origin/" + self.branch)
        actions.review(self.state, "v1.0.3", self.third)
        self.assertEqual(self.git("rev-parse", "origin/" + self.branch), head)
        self.assertEqual(self.checkpoint()["commit"], self.second)
        self.assertIn(self.second, self.comments[1][0]["body"])
        self.assertIn("v1.0.2", self.comments[1][0]["body"])

    def test_closed_deleted_branch_suppresses_only_last_proposed_diff(self):
        actions.review(self.state, "v1.0.1", self.first)
        self.pulls[0]["state"] = "closed"
        self.git("push", "origin", "--delete", self.branch)
        actions.review(self.state, "v1.0.1", self.first)
        self.assertEqual(len(self.pulls), 1)
        actions.review(self.state, "v1.0.2", self.second)
        branch = self.pulls[1]["head"]["ref"]
        self.assertNotEqual(branch, self.branch)
        self.assertEqual(self.checkpoint(branch)["commit"], self.second)
        self.assertIn("deleted file mode", self.comments[2][0]["body"])
        self.assertIn("-original", self.comments[2][0]["body"])
        actions.review(self.state, "v1.0.3", self.third)
        self.assertEqual(len(self.pulls), 2)
        self.assertEqual(len(self.comments[2]), 1)
        self.assertEqual(self.git("rev-parse", "dev"), self.base)

    def test_closed_branch_preserved_and_app_only_release_does_not_reopen(self):
        actions.review(self.state, "v1.0.1", self.first)
        actions.review(self.state, "v1.0.2", self.second)
        self.pulls[0]["state"] = "closed"
        actions.review(self.state, "v1.0.3", self.third)
        self.assertEqual(len(self.pulls), 1)
        self.assertEqual(self.checkpoint()["commit"], self.second)

    def test_closed_after_failed_comment_update_suppresses_the_actual_final_diff(self):
        self.fail_second_report_update()
        self.pulls[0]["state"] = "closed"
        self.writes.clear()
        with patch.object(actions, "warn") as warning, patch.object(actions, "analysis") as analyze:
            actions.review(self.state, "v1.0.3", self.third)
            warning.assert_not_called()
            analyze.assert_not_called()
        self.assertFalse(self.writes)
        self.assertEqual(len(self.pulls), 1)
        self.assertEqual(self.checkpoint("dev"), self.state)

    def test_stale_closed_comment_does_not_hide_return_to_earlier_diff(self):
        self.fail_second_report_update()
        self.pulls[0]["state"] = "closed"
        reverted = self.change_upstream_workflow("upstream </pre> change\n")
        actions.review(self.state, "v1.0.4", reverted)
        self.assertEqual(len(self.pulls), 2)
        self.assertEqual(self.checkpoint()["commit"], self.second)
        self.assertEqual(self.checkpoint(self.pulls[1]["head"]["ref"])["commit"], reverted)
        self.assertIn(reverted, self.comments[2][0]["body"])
        self.assertEqual(self.checkpoint("dev"), self.state)

    def test_closed_comment_cannot_override_moved_tag(self):
        actions.review(self.state, "v1.0.2", self.second)
        self.pulls[0]["state"] = "closed"
        self.git("--git-dir", self.upstream, "tag", "-f", "v1.0.2", self.third)
        self.writes.clear()
        with patch.object(actions, "warn") as warning:
            actions.review(self.state, "v1.0.3", self.third)
            warning.assert_called_once()
            self.assertIn("PR #1", warning.call_args.args[0])
        self.assertFalse(self.writes)

    def close_updated_review_without_report(self):
        actions.review(self.state, "v1.0.1", self.first)
        actions.review(self.state, "v1.0.2", self.second)
        self.pulls[0]["state"] = "closed"
        self.comments[1].clear()
        self.writes.clear()
        return self.pulls[0]["head"]["sha"]

    def test_deleted_report_and_branch_do_not_duplicate_last_review_on_fresh_runner(self):
        head = self.close_updated_review_without_report()
        self.git("push", "origin", f"{head}:refs/pull/1/head")
        self.git("push", "origin", "--delete", self.branch)
        # A new checkout has neither the deleted branch nor the PR's final commit.
        checkout = Path.cwd().parent / "fresh"
        self.git("clone", "--no-local", "-b", "dev",
                 self.git("remote", "get-url", "origin"), str(checkout))
        os.chdir(checkout)
        latest = actions.fetch_tag("v1.0.3")
        self.assertNotEqual(actions.sync.run("git", "cat-file", "-e", head, check=False).returncode, 0)
        with patch.object(actions, "analysis") as analyze:
            actions.review(self.state, "v1.0.3", latest)
            analyze.assert_not_called()
        self.assertFalse(self.writes)
        self.assertEqual(len(self.pulls), 1)

    def test_deleted_report_does_not_hide_return_to_original_diff(self):
        head = self.close_updated_review_without_report()
        reverted = self.change_upstream_workflow("upstream </pre> change\n")
        actions.review(self.state, "v1.0.4", reverted)
        self.assertEqual(len(self.pulls), 2)
        self.assertIn(reverted, self.comments[2][0]["body"])
        self.assertEqual(self.git("rev-parse", "origin/" + self.branch), head)
        self.assertEqual(self.checkpoint("dev"), self.state)

    def test_deleted_report_with_moved_tag_warns_and_leaves_review_untouched(self):
        self.close_updated_review_without_report()
        self.git("--git-dir", self.upstream, "tag", "-f", "v1.0.2", self.third)
        with patch.object(actions, "warn") as warning:
            actions.review(self.state, "v1.0.3", self.third)
            warning.assert_called_once()
            self.assertIn("PR #1", warning.call_args.args[0])
        self.assertFalse(self.writes)

    def test_deleted_report_rejects_mismatched_pull_ref(self):
        head = self.close_updated_review_without_report()
        self.git("push", "origin", f"{head}:refs/pull/1/head")
        self.pulls[0]["head"]["sha"] = "a" * 40
        with patch.object(actions, "warn") as warning:
            actions.review(self.state, "v1.0.3", self.third)
            warning.assert_called_once()
        self.assertFalse(self.writes)

    def test_reverted_merge_resumes_from_restored_dev_checkpoint_on_new_diff(self):
        self.merge_first_review()
        self.git("revert", "-m", "1", "--no-edit", "HEAD")
        self.git("push", "origin", "dev")
        restored = self.checkpoint("dev")
        self.assertEqual(restored, self.state)
        self.writes.clear()
        actions.review(restored, "v1.0.1", self.first)
        self.assertFalse(self.writes)
        actions.review(restored, "v1.0.2", self.second)
        self.assertEqual(len(self.pulls), 2)
        branch = self.pulls[1]["head"]["ref"]
        self.assertNotEqual(branch, self.branch)
        self.assertEqual(self.git("rev-parse", f"origin/{branch}^"), self.git("rev-parse", "dev"))
        self.assertEqual(self.checkpoint(branch)["commit"], self.second)
        self.assertIn("-original", self.comments[2][0]["body"])
        self.assertEqual(self.checkpoint("dev"), restored)

    def test_merge_during_review_does_not_create_pr_from_stale_checkout(self):
        self.merge_first_review()
        self.git("push", "origin", "dev")
        self.git("switch", "--detach", self.base)
        self.writes.clear()
        with patch.object(actions, "warn") as warning:
            actions.review(self.state, "v1.0.2", self.second)
            warning.assert_called_once()
        self.assertFalse(self.writes)
        self.assertFalse(self.git("ls-remote", "--heads", "origin", self.branch + "-after-*"))

    def test_reclosed_older_pr_suppresses_its_diff_and_never_reuses_newer_branch(self):
        self.reopen_first_review()
        second_branch = self.pulls[1]["head"]["ref"]
        updated = self.change_upstream_workflow("updated workflow\n")
        self.git("push", self.upstream, f"{updated}:refs/tags/v1.0.4")
        latest = self.change_upstream_workflow("another change\n")
        actions.review(self.state, "v1.0.4", updated)
        self.assertIn(updated, self.comments[1][0]["body"])
        self.pulls[0].update(state="closed", closed_at="2026-01-03T00:00:00Z")
        self.writes.clear()
        with patch.object(actions, "analysis") as analyze:
            actions.review(self.state, "v1.0.4", updated)
            analyze.assert_not_called()
        self.assertFalse(self.writes)
        actions.review(self.state, "v1.0.5", latest)
        self.assertEqual(len(self.pulls), 3)
        branch = self.pulls[2]["head"]["ref"]
        self.assertNotIn(branch, (self.branch, second_branch))
        self.assertEqual(self.checkpoint(branch)["commit"], latest)
        self.assertEqual(self.checkpoint(second_branch)["commit"], self.second)

    def test_moved_proposal_tag_is_checked_even_when_old_commit_is_local(self):
        actions.review(self.state, "v1.0.2", self.second)
        head = self.git("rev-parse", "origin/" + self.branch)
        self.git("--git-dir", self.upstream, "tag", "-f", "v1.0.2", self.third)
        self.assertEqual(self.git("rev-parse", "v1.0.2"), self.second)
        self.assertEqual(actions.fetch_tag("v1.0.2"), self.third)
        self.writes.clear()
        for tag in ("v1.0.2", "v1.0.3"):
            with self.subTest(tag=tag), patch.object(actions, "warn") as warning:
                actions.review(self.state, tag, self.third)
                warning.assert_called_once()
                self.assertIn("本家タグ", warning.call_args.args[0])
        self.assertFalse(self.writes)
        self.assertEqual(self.git("rev-parse", "origin/" + self.branch), head)

    def test_ready_after_failed_comment_update_warns_without_writing(self):
        self.fail_second_report_update()
        self.pulls[0]["draft"] = False
        head = self.git("rev-parse", "origin/" + self.branch)
        self.writes.clear()
        summary = Path.cwd().parent / "summary.md"
        with patch.dict(os.environ, GITHUB_STEP_SUMMARY=str(summary)), \
                patch.object(actions, "analysis") as analyze:
            actions.review(self.state, "v1.0.3", self.third)
            analyze.assert_not_called()
        self.assertIn("PR #1", summary.read_text())
        self.assertIn(self.second, summary.read_text())
        self.assertIn(self.first, self.comments[1][0]["body"])
        self.assertFalse(self.writes)
        self.assertEqual(self.git("rev-parse", "origin/" + self.branch), head)

    def test_ready_checks_proposal_not_latest_release_and_detects_missing_report(self):
        actions.review(self.state, "v1.0.1", self.first)
        self.pulls[0]["draft"] = False
        self.writes.clear()
        with patch.object(actions, "warn") as warning:
            actions.review(self.state, "v1.0.2", self.second)
            warning.assert_not_called()
            self.comments[1].clear()
            actions.review(self.state, "v1.0.2", self.second)
            warning.assert_called_once()
        self.assertFalse(self.writes)
        self.assertEqual(self.checkpoint()["commit"], self.first)

    def test_reopened_older_pr_takes_priority_over_newer_closed_pr(self):
        self.reopen_first_review()
        latest = self.change_upstream_workflow("different release\n")
        actions.review(self.state, "v1.0.4", latest)
        self.assertEqual(len(self.pulls), 2)
        self.assertEqual(self.checkpoint()["commit"], latest)
        self.assertIn(latest, self.comments[1][0]["body"])
        self.assertIn(self.second, self.comments[2][0]["body"])

    def test_multiple_open_reviews_are_left_for_manual_resolution(self):
        self.reopen_first_review(close_second=False)
        self.writes.clear()
        with patch.object(actions, "warn") as warning:
            actions.review(self.state, "v1.0.3", self.third)
            warning.assert_called_once()
            for number in ("#1", "#2"):
                self.assertIn(number, warning.call_args.args[0])
        self.assertFalse(self.writes)
        self.assertEqual(self.checkpoint()["commit"], self.first)
