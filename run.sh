#!/usr/bin/env bash
set -e

# Find python3
PY=""
for candidate in python3 python3.12 python3.11 python3.10 python3.9; do
    if command -v "$candidate" &>/dev/null; then
        PY="$candidate"
        break
    fi
done

if [ -z "$PY" ]; then
    echo "Python 3 not found. Install it first:"
    echo "  macOS:  brew install python"
    echo "  Linux:  sudo apt install python3 python3-pip"
    exit 1
fi

echo "Using $($PY --version)"

# Install deps if missing
if ! $PY -c "import psutil, textual, rich" 2>/dev/null; then
    echo "Installing dependencies..."
    $PY -m pip install --quiet psutil textual rich
fi

exec $PY "$(dirname "$0")/macos_monitor.py" "$@"
