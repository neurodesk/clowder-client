#!/bin/bash
# Tests the panel from the packages in dist/, against a real JupyterLab server.
set -euo pipefail
cd "$(dirname "$0")/../.."
work="$(mktemp -d)"
server=""
trap '[ -z "${server}" ] || { kill "${server}"; wait "${server}"; } 2>/dev/null || true; rm -rf "${work}"' EXIT

export UV_PROJECT_ENVIRONMENT="${work}/venv" VIRTUAL_ENV="${work}/venv"
uv sync -q --project panel --frozen --only-group dev
export PATH="${work}/venv/bin:${PATH}" HOME="${work}/home"
export XDG_CONFIG_HOME="${HOME}/.config" XDG_CACHE_HOME="${HOME}/.cache"
mkdir -p "${HOME}/workspace"
uv pip install -q dist/clowder_client-*.whl dist/jupyterlab_clowder-*.whl

jupyter labextension list 2>&1 | grep 'jupyterlab-clowder.*enabled.*OK'
python panel/tests/test_handlers.py

base=/user/clowder-test/
port="$(python -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')"
url="http://127.0.0.1:${port}${base}"
jupyter lab --no-browser --ip=127.0.0.1 --port="${port}" --ServerApp.port_retries=0 \
    --ServerApp.base_url="${base}" --IdentityProvider.token=clowder-test \
    --ServerApp.root_dir="${HOME}/workspace" >"${work}/jupyter.log" 2>&1 &
server=$!
if ! curl -fsS -o /dev/null --retry 60 --retry-delay 1 --retry-connrefused "${url}api/status?token=clowder-test" \
    || ! python panel/tests/server_check.py "${url}" clowder-test "${HOME}/workspace"; then
    tail -n 100 "${work}/jupyter.log"
    exit 1
fi
