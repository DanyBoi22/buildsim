#!/usr/bin/env bash
set -euo pipefail

# Always execute relative to the repository root
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$REPO_ROOT"

echo "==> [1/6] Checking prerequisites (git, Python >= 3.10)..."
if ! command -v git >/dev/null 2>&1; then
    echo "ERROR: git is required but not found in PATH." >&2
    exit 1
fi

PYTHON_BIN=""
for candidate in python3 python; do
    if command -v "$candidate" >/dev/null 2>&1; then
        if "$candidate" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)"; then
            PYTHON_BIN="$candidate"
            break
        fi
    fi
done

if [ -z "$PYTHON_BIN" ]; then
    echo "ERROR: Python 3.10 or newer is required." >&2
    exit 1
fi
echo "    Using $($PYTHON_BIN --version)"

echo "==> [2/6] Initializing and updating Git submodules..."
if [ -f ".gitmodules" ]; then
    git submodule sync --recursive
    git submodule update --init --recursive
fi

if [ ! -f "external/districtgenerator/pyproject.toml" ] && [ ! -f "external/districtgenerator/setup.py" ]; then
    echo "ERROR: external/districtgenerator is missing setup.py/pyproject.toml." >&2
    exit 1
fi

echo "==> [3/6] Creating virtual environment (.venv)..."
if [ ! -d ".venv" ]; then
    "$PYTHON_BIN" -m venv .venv
fi

if [ -x ".venv/bin/python" ]; then
    VENV_PYTHON=".venv/bin/python"
    ACTIVATE_CMD="source .venv/bin/activate"
elif [ -x ".venv/Scripts/python.exe" ]; then
    VENV_PYTHON=".venv/Scripts/python.exe"
    ACTIVATE_CMD="source .venv/Scripts/activate"
else
    echo "ERROR: Could not locate Python executable inside .venv." >&2
    exit 1
fi

echo "==> [4/6] Upgrading pip, setuptools, and wheel..."
"$VENV_PYTHON" -m pip install --upgrade pip setuptools wheel

echo "==> [5/6] Installing upstream DistrictGenerator and platform requirements..."
"$VENV_PYTHON" -m pip install -e ./external/districtgenerator
"$VENV_PYTHON" -m pip install -r requirements.txt

echo "==> [6/6] Verifying core and upstream imports..."
"$VENV_PYTHON" -c "from districtgenerator import Datahandler; from src.simulation import run_simulation; print('    Import verification passed.')"

echo ""
echo "Setup complete."
echo "Activate the environment with:  $ACTIVATE_CMD"
echo "Start the local web dashboard:  python scripts/run_web.py"