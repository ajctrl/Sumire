import hashlib
import importlib.util
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile


SCRIPT = Path(__file__).resolve().parents[1] / "nazuna-model.py"
spec = importlib.util.spec_from_file_location("nazuna", SCRIPT)
nazuna = importlib.util.module_from_spec(spec)
spec.loader.exec_module(nazuna)


class NazunaModelTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.env = self.root / "env"
        self.enterContext(patch.dict(os.environ, GITHUB_ENV=str(self.env), RUNNER_TEMP=str(self.root)))

    def test_selects_one_known_pin_from_gradle(self):
        gradle = (SCRIPT.parents[2] / "app/build.gradle").read_text()
        current = nazuna.expected_digest(gradle)
        for digest in nazuna.RELEASES:
            self.assertEqual(nazuna.expected_digest(gradle.replace(current, digest)), digest)
        for invalid in ("", gradle * 2, gradle.replace(current, "0" * 64)):
            with self.assertRaisesRegex(ValueError, "Unknown or ambiguous"):
                nazuna.expected_digest(invalid)

    def test_uses_only_verified_model_and_discards_apk(self):
        content = b"test model"
        digest = hashlib.sha256(content).hexdigest()

        def download(command, check):
            self.assertTrue(check)
            self.assertEqual(command[-1], "https://github.com/KazumaProject/JapaneseKeyboard/"
                             "releases/download/v1.7.211/app-fullStandard-arm64-v8a-release.apk")
            with zipfile.ZipFile(command[command.index("--output") + 1], "w") as apk:
                apk.writestr(nazuna.ASSET, content)
                apk.writestr("classes.dex", b"not a model")

        with patch.dict(nazuna.RELEASES, {digest: "v1.7.211"}), \
                patch.object(nazuna.subprocess, "run", side_effect=download):
            nazuna.prepare(digest)
        key, path = self.env.read_text().strip().split("=", 1)
        self.assertEqual(key, "NAZUNA_MODEL_PATH")
        self.assertEqual(Path(path).read_bytes(), content)
        self.assertEqual(set(self.root.iterdir()), {self.env, Path(path)})

    def test_wrong_model_is_never_exposed_to_gradle(self):
        def download(command, check):
            with zipfile.ZipFile(command[command.index("--output") + 1], "w") as apk:
                apk.writestr(nazuna.ASSET, b"wrong generation")

        with patch.object(nazuna.subprocess, "run", side_effect=download):
            with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
                nazuna.prepare(next(iter(nazuna.RELEASES)))
        self.assertEqual(list(self.root.iterdir()), [])

    def test_missing_model_fails_apk_verification(self):
        path = self.root / "empty.apk"
        with zipfile.ZipFile(path, "w"):
            pass
        with self.assertRaisesRegex(ValueError, "Expected one"):
            nazuna.verified_model(path, next(iter(nazuna.RELEASES)))
