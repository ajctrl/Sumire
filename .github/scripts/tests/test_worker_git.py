import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "worker-git.py"
spec = importlib.util.spec_from_file_location("worker_git", SCRIPT)
worker_git = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker_git)


class WorkerGitTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.addCleanup(os.chdir, Path.cwd())
        self.source = root / "source"
        self.source.mkdir()
        os.chdir(self.source)
        self.copy = root / "worker"
        self.home = root / "home"
        self.home.mkdir()
        self.git("init", "-b", "dev")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.org")
        Path("conflict").write_text("original\n")
        self.git("add", ".")
        self.git("commit", "-m", "common")
        self.git("switch", "-c", "release")
        Path("conflict").write_text("upstream\n")
        Path("feature").write_text("clean addition\n")
        self.git("add", ".")
        self.git("commit", "-m", "upstream")
        self.upstream = self.git("rev-parse", "HEAD")
        self.git("switch", "dev")
        Path("conflict").write_text("fork\n")
        self.git("commit", "-am", "fork")
        self.base = self.git("rev-parse", "HEAD")
        result = subprocess.run(["git", "merge", "--no-commit", self.upstream], capture_output=True)
        self.assertEqual(result.returncode, 1)
        Path("new file").write_text("staged only\n")
        self.git("add", "new file")

    def git(self, *args, worker=False):
        return subprocess.check_output(["git", *args], text=True,
                                       cwd=self.copy if worker else self.source,
                                       env=dict(PATH=os.defpath, HOME=str(self.home),
                                                GIT_CONFIG_NOSYSTEM="1")).strip()

    def export(self):
        shutil.copytree(self.source, self.copy, ignore=shutil.ignore_patterns(".git"))
        worker_git.export(self.copy, self.home, self.base, self.upstream)

    def test_standalone_history_with_conflicts_and_staged_content(self):
        self.git("remote", "add", "origin", "https://example.org/secret")
        self.git("config", "http.extraheader", "secret")
        self.git("config", "credential.helper", "secret")
        Path(".git/hooks").mkdir(exist_ok=True)
        Path(".git/hooks/post-checkout").write_text("secret")
        self.git("branch", "unrelated")
        self.git("update-index", "--add", "--cacheinfo", "160000", "a"*40, "submodule")
        Path("submodule").mkdir()
        original = self.git("diff", "HEAD")
        stages = self.git("ls-files", "--stage")
        self.export()
        self.assertEqual(self.git("ls-files", "--stage"), stages)
        # Make source objects unavailable to rule out dependence on the checkout.
        Path(".git").rename(".original-git")
        self.assertEqual(self.git("ls-files", "--stage", worker=True), stages)
        self.assertEqual(self.git("diff", "review-base", worker=True), original)
        self.assertEqual(self.git("show", ":1:conflict", worker=True), "original")
        self.assertEqual(self.git("show", ":2:conflict", worker=True), "fork")
        self.assertEqual(self.git("show", ":3:conflict", worker=True), "upstream")
        self.assertEqual(self.git("show", ":new file", worker=True), "staged only")
        self.assertEqual(self.git("log", "-1", "--format=%s", "upstream-release", worker=True), "upstream")
        self.assertEqual(self.git("rev-parse", "HEAD", worker=True), self.base)
        self.assertEqual(self.git("remote", worker=True), "")
        self.assertNotIn("secret", self.git("config", "--list", worker=True))
        self.assertNotIn("unrelated", self.git("branch", "--list", worker=True))
        self.assertNotIn(str(self.source), self.git("config", "--list", worker=True))
        for path in ("objects/info/alternates", "hooks/post-checkout", "logs/HEAD", "FETCH_HEAD"):
            self.assertFalse((self.copy / ".git" / path).exists())
        self.assertEqual(self.git("config", "--global", "safe.directory", worker=True), str(self.copy))
        (self.copy / "conflict").write_text("worker edit\n")
        self.assertNotEqual(Path("conflict").read_text(), "worker edit\n")

    def test_non_utf8_index_entries_survive_export_byte_for_byte(self):
        name = b"legacy-\xff\tfile"
        Path(os.fsdecode(name)).write_bytes(b"\x81\r\n")
        self.git("add", "--", name)
        self.export()
        command = ["git", "ls-files", "--stage", "-z"]
        original = subprocess.check_output(command)
        self.assertIn(b"\t" + name + b"\0", original)
        self.assertEqual(subprocess.check_output(command, cwd=self.copy), original)

    def test_review_sees_staged_resolution_on_top_of_candidate(self):
        Path("conflict").write_text("merged\n")
        self.git("add", "conflict")
        self.git("commit", "-m", "candidate")
        Path("feature").write_text("validation repair\n")
        self.git("add", "feature")
        self.export()
        self.assertEqual(self.git("rev-parse", "HEAD", worker=True), self.git("rev-parse", "HEAD"))
        self.assertEqual(self.git("cat-file", "-t", self.git("write-tree"), worker=True), "tree")
        self.assertEqual(self.git("diff", "--cached", "review-base", worker=True),
                         self.git("diff", "--cached", self.base))
        self.assertIn("validation repair", self.git("diff", "review-base", worker=True))

    def test_unsafe_revision_and_existing_metadata_are_rejected(self):
        self.copy.mkdir()
        with self.assertRaises(ValueError):
            worker_git.export(self.copy, self.home, self.base, "--all")
        (self.copy / ".git").symlink_to(self.source / ".git")
        with self.assertRaises(ValueError):
            worker_git.export(self.copy, self.home, self.base, self.upstream)
