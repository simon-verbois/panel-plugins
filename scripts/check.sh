#!/usr/bin/env bash
# Lint, contrôle de l'index, puis chaque plugin installé, chargé avec le SDK de Panel et testé, dans Docker.
# PANEL_SOURCE : archive ou dépôt de Panel (URL ou chemin). Par défaut, le dépôt voisin ../panel.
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

# Le code est copié, pas monté : le runner de CI et le démon Docker ne partagent pas leurs fichiers.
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
