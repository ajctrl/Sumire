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
        self.git("switch", "dev")
        self.workflow.write_text("fork policy\n")
        Path(actions.CHECKPOINT).write_text(json.dumps(self.state))
        self.base = self.commit("fork")
        self.git("init", "--bare", str(root / "remote"))
        self.git("remote", "add", "origin", str(root / "remote"))
        self.git("push", "origin", "dev")
        self.pulls = []
        self.writes = []
        for context in (patch.object(actions.sync, "api", side_effect=self.list_pulls),
                        patch.object(actions, "publish", side_effect=self.publish),
                        patch.dict(os.environ, OPENAI_API_KEY="", GITHUB_STEP_SUMMARY="")):
            context.start()
            self.addCleanup(context.stop)

    def list_pulls(self, endpoint):
        self.assertIn("head=ajctrl:" + self.branch, endpoint)
        if self.pulls:
            self.pulls[0]["head"]["sha"] = self.git("rev-parse", "origin/" + self.branch)
        return self.pulls

    def publish(self, endpoint, data, method="POST"):
        self.writes.append(method)
        if method == "POST":
            self.assertEqual(endpoint, "pulls")
            self.assertEqual(data["head"], self.branch)
            self.assertTrue(data["draft"])
            self.assertEqual(data["base"], "dev")
            self.pulls.append(dict(data, head={"repo": {"full_name": actions.REPO}},
                                   user={"login": actions.BOT}, number=1, state="open", html_url="pr-url"))
        else:
            self.assertEqual(endpoint, "pulls/1")
            self.pulls[0].update(data)
        return self.pulls[0].copy()

    def test_cumulative_draft_and_no_workflow_or_app_installed(self):
        with patch.object(actions, "analysis", return_value="手動確認") as summary:
            actions.review(self.state, "v1.0.1", self.first)
            initial = self.git("rev-parse", "origin/" + self.branch)
            self.assertIn("手動確認", self.pulls[0]["body"])
            self.assertIn("&lt;/pre&gt;", self.pulls[0]["body"])
            self.assertNotIn("application.kt", self.pulls[0]["body"])
            actions.review(self.state, "v1.0.1", self.first)
            self.assertEqual(self.writes, ["POST", "PATCH"])
            actions.review(self.state, "v1.0.2", self.second)
            head = self.git("rev-parse", "origin/" + self.branch)
            self.assertEqual(self.git("rev-parse", head + "^"), initial)
            self.assertIn("deleted file mode", self.pulls[0]["body"])
            self.assertIn("-original", self.pulls[0]["body"])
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
        self.assertEqual(self.writes, ["POST"])

    def test_pr_can_recover_after_analysis_failure(self):
        with patch.object(actions, "analysis", side_effect=RuntimeError("unavailable")):
            with self.assertRaisesRegex(RuntimeError, "unavailable"):
                actions.review(self.state, "v1.0.1", self.first)
        self.assertEqual(self.writes, ["POST"])
        with patch.object(actions, "analysis", return_value="分析"):
            actions.review(self.state, "v1.0.1", self.first)
        self.assertEqual(self.writes, ["POST", "PATCH"])

    def test_does_not_update_another_authors_pr(self):
        actions.review(self.state, "v1.0.1", self.first)
        self.pulls[0]["user"]["login"] = "other"
        with self.assertRaisesRegex(RuntimeError, "owner"):
            actions.review(self.state, "v1.0.2", self.second)
        self.assertEqual(self.writes, ["POST"])
