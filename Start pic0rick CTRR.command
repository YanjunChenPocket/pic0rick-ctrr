#!/bin/zsh

set -e

PROJECT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$PROJECT_DIR"

URL="http://127.0.0.1:5177/"
PYTHON="../.venv/bin/python"
PORT="5177"

echo "pic0rick CTRR launcher"
echo "Project: $PROJECT_DIR"
echo

OLD_PIDS=$(/usr/sbin/lsof -ti tcp:"$PORT" 2>/dev/null || true)
if [ -n "$OLD_PIDS" ]; then
    echo "Stopping old server on port $PORT..."
    echo "$OLD_PIDS" | while read -r pid; do
        if [ -n "$pid" ]; then
            /bin/kill -TERM "$pid" 2>/dev/null || true
        fi
    done
    sleep 1
fi

OLD_PIDS=$(/usr/sbin/lsof -ti tcp:"$PORT" 2>/dev/null || true)
if [ -n "$OLD_PIDS" ]; then
    echo "Old server did not stop cleanly. Forcing it to close..."
    echo "$OLD_PIDS" | while read -r pid; do
        if [ -n "$pid" ]; then
            /bin/kill -KILL "$pid" 2>/dev/null || true
        fi
    done
    sleep 0.5
fi

if [ ! -x "$PYTHON" ]; then
    echo "Cannot find Python virtual environment:"
    echo "$PROJECT_DIR/$PYTHON"
    echo
    echo "Please start it manually from this folder once:"
    echo "../.venv/bin/python serve_ctrr.py"
    echo
    echo "Press Enter to close this window."
    read
    exit 1
fi

echo "Starting CTRR server..."
echo "The browser will open automatically."
echo "Keep this Terminal window open while using the page."
echo

(
    sleep 2
    /usr/bin/open "$URL"
) &

exec "$PYTHON" serve_ctrr.py
