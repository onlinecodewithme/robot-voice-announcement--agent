#!/bin/bash
# Start the server in the foreground, reading announce.env if present.
cd "$(dirname "$0")"
set -a; [ -f announce.env ] && . ./announce.env; set +a
exec .venv/bin/python -m announce_server "$@"
