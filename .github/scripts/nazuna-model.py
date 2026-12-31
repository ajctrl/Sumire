"""Prepare and verify the exact Nazuna model used by a Full build, without credentials."""
import argparse
import hashlib
import os
from pathlib import Path
import re
import subprocess
import tempfile
import zipfile


ASSET = "assets/nazuna/nazuna-xsmall-q4_k_m.gguf"
# Only fetch public release assets. Never take a download URL or tag from a candidate.
RELEASES = {
    "7d0402f19eb824539d49b915a85145c5940190323a38aeaacc0dbb13d440e74b": "v1.7.205",
    "dca66f01e3d1ea430ce4ff4e5c9c277baca79232f74a7f81b101c29ef4dc17a1": "v1.7.211",
}


def expected_digest(gradle):
    # Both versions use the same asset name. Select the pin from the build being tested.
    defaults = re.findall(r'System\.getenv\("NAZUNA_MODEL_SHA256"\)\s*\?:\s*"([0-9a-f]{64})"', gradle)
    if len(defaults) != 1 or defaults[0] not in RELEASES:
        raise ValueError("Unknown or ambiguous Nazuna SHA-256 in app/build.gradle. Review the upstream model.")
    return defaults[0]


def verified_model(apk, expected):
    with zipfile.ZipFile(apk) as archive:
        if archive.namelist().count(ASSET) != 1:
            raise ValueError(f"Expected one bundled Nazuna model in {apk}")
        if archive.getinfo(ASSET).file_size > 64 * 1024 * 1024:
            raise ValueError("Oversized Nazuna model")
        model = archive.read(ASSET)
    actual = hashlib.sha256(model).hexdigest()
    if actual != expected:
        raise ValueError(f"Nazuna SHA-256 mismatch in {apk}: expected {expected}, got {actual}")
    print(f"Verified Nazuna {actual} in {apk}")
    return model


def prepare(expected):
    url = ("https://github.com/KazumaProject/JapaneseKeyboard/releases/download/"
           f"{RELEASES[expected]}/app-fullStandard-arm64-v8a-release.apk")
    runner = Path(os.environ["RUNNER_TEMP"])
    with tempfile.TemporaryDirectory(dir=runner) as tmp:
        apk = Path(tmp) / "upstream.apk"
        subprocess.run(["curl", "-q", "--fail", "--silent", "--show-error", "--location",
                        "--proto", "=https", "--retry", "3", "--max-time", "180",
                        "--output", str(apk), url], check=True)
        model = verified_model(apk, expected)
    with tempfile.NamedTemporaryFile(dir=runner, suffix=".gguf", delete=False) as output:
        output.write(model)
    with open(os.environ["GITHUB_ENV"], "a", encoding="utf-8") as env:
        print(f"NAZUNA_MODEL_PATH={output.name}", file=env)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("prepare")
    commands.add_parser("verify").add_argument("apks", nargs="+", type=Path)
    args = parser.parse_args()
    digest = expected_digest(Path("app/build.gradle").read_text(encoding="utf-8"))
    if args.command == "prepare":
        prepare(digest)
    else:
        for path in args.apks:
            verified_model(path, digest)
