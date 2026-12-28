#!/usr/bin/env bash
set -euo pipefail
sudo npm install --global --ignore-scripts --no-audit --no-fund @openai/codex@0.169.0
sudo useradd --system --create-home --shell /usr/sbin/nologin sumire-codex
chmod 700 "$HOME" "$GITHUB_WORKSPACE/.git"
npm install --prefix "$RUNNER_TEMP/sumire-artifact-client" --ignore-scripts --no-audit --no-fund @actions/artifact@2.3.2
