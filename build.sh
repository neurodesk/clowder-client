#!/bin/bash
# Builds the clowder-client and jupyterlab-clowder packages into dist/.
# Needs uv and Node.
set -euo pipefail
cd "$(dirname "$0")"

rm -rf dist panel/labextension/labextension
uv build --out-dir dist .

(
    cd panel/labextension
    npm ci --ignore-scripts --no-audit --no-fund
    # shellcheck disable=SC2016
    uv run --project .. --frozen --only-group dev bash -c \
        'jupyter-builder build --core-package-file="$(python -c "import jupyterlab, os; print(os.path.dirname(jupyterlab.__file__))")/static/package.json" .'
)
uv build --wheel --out-dir dist panel
