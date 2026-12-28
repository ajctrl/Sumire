import importlib.util
from pathlib import Path
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "conflict-policy.py"
spec = importlib.util.spec_from_file_location("test_conflict_policy_module", SCRIPT)
policy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(policy)


def conflict(ours="fork\n", base="old\n", theirs="upstream\n"):
    return f"<<<<<<< ours\n{ours}||||||| base\n{base}=======\n{theirs}>>>>>>> theirs\n"


class PolicyTests(unittest.TestCase):
    def test_crlf_hunks_and_unresolved_markers_are_detected_without_conversion(self):
        original = conflict().replace("\n", "\r\n")
        policy.check_conflict("app/build.gradle", original)
        with self.assertRaises(policy.ReviewRequired):
            policy.check_edits([], {"helper.kt": {"text": "code\r\n=======\r\n"}})

    def test_application_tests_build_and_sensitive_topics_are_not_blanket_blocked(self):
        for path in ("app/build.gradle", "gradle/libs.versions.toml", "app/src/main/AndroidManifest.xml",
                     "app/src/main/java/Feature.kt", "app/src/test/java/FeatureTest.kt",
                     "app/src/main/java/syncbridge/Clipboard.kt", "docs/SECURITY.md",
                     ".gitattributes", "app/src/main/res/values/strings.xml"):
            with self.subTest(path=path):
                self.assertEqual(policy.check_conflict(path, conflict()), "text")

    def test_large_code_hunks_and_many_hunks_are_not_arbitrarily_blocked(self):
        code = '    val value = "clipboard permission"\n' * 50
        policy.check_conflict("app/src/main/java/Feature.kt", conflict(code) * 5)

    def test_missing_or_unresolved_edits_require_review(self):
        conflicts = [("Feature.kt", conflict())]
        merged = {"text": "merged\n", "executable": False}
        invalid = {"text": "<<<<<<< HEAD\n", "executable": False}
        for changes in ({}, {"Feature.kt": invalid}, {"Feature.kt": merged, "Other.kt": invalid}):
            with self.subTest(changes=changes), self.assertRaises(policy.ReviewRequired):
                policy.check_edits(conflicts, changes)

    def test_resolution_may_delete_a_file_or_add_related_code(self):
        conflicts = [("Feature.kt", conflict())]
        policy.check_edits(conflicts, {"Feature.kt": None, "Other.kt": {"text": "new", "executable": False}})

    def test_automation_noncanonical_binary_and_malformed_conflicts_require_review(self):
        for path in (".github/workflows/android.yml", ".git/config", "../Feature.kt", "/Feature.kt",
                     "app//Feature.kt", "app/./Feature.kt", "app\\Feature.kt"):
            with self.subTest(path=path), self.assertRaises(policy.ReviewRequired):
                policy.check_conflict(path, conflict())
        for content in ("<<<<<<< HEAD\nincomplete\n", conflict() + "=======\n", conflict("a\0b\n"),
                        conflict(conflict())):
            with self.subTest(content=content), self.assertRaises(policy.ReviewRequired):
                policy.check_conflict("Feature.kt", content)


if __name__ == "__main__":
    unittest.main()
