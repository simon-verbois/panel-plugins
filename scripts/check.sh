#!/usr/bin/env bash
# Lint and index check, then every plugin installed, loaded with Panel's SDK and tested, in Docker.
# PANEL_SOURCE: archive or repository of Panel (URL or path). Defaults to the neighbouring ../panel repository.
set -euo pipefail
cd "$(dirname "$0")/.."

image="${CHECK_IMAGE:-panel-plugins-check:local}"
source="${PANEL_SOURCE:-../panel}"
context="$(mktemp -d)"
trap 'rm -rf "$context"' EXIT

if [[ -d "$source" ]]; then
  git -C "$source" archive --format=tar.gz -o "$context/panel.tar.gz" HEAD
else
  curl -fsSL "$source" -o "$context/panel.tar.gz"
fi

docker build -t "$image" -f - "$context" <<'DOCKERFILE'
FROM python:3.14-slim-trixie
COPY panel.tar.gz /tmp/
RUN pip install --no-cache-dir /tmp/panel.tar.gz pytest pytest-asyncio respx ruff
DOCKERFILE

# The code is copied, not mounted: the CI runner and the Docker daemon do not share their files.
git ls-files -z --cached --others --exclude-standard |
  tar --null -T - -cf - |
  docker run --rm -i "$image" sh -euc '
    mkdir /repo && cd /repo && tar -xf -
    ruff check --no-cache scripts plugins testing
    python scripts/build_index.py --check
    for plugin in plugins/*/; do
      [ -d "$plugin" ] || continue
      id=$(basename "$plugin")
      pip install --quiet --no-cache-dir --target "/tmp/targets/$id" "./$plugin"
      PYTHONPATH="scripts" python scripts/validate_plugin.py "$plugin" "/tmp/targets/$id"
      if [ -d "$plugin/tests" ]; then
        PYTHONPATH="/tmp/targets/$id:testing" python -m pytest -q -p no:cacheprovider -p flows -o asyncio_mode=auto -o asyncio_default_fixture_loop_scope=function "$plugin/tests"
      fi
    done
  '
