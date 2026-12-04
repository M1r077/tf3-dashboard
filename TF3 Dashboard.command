#!/bin/sh
# macOS: double-click in Finder to start TF3 Dashboard. Finder opens it in Terminal; closing that window stops
# everything. Same as running ./run_dashboard.sh (options are passed through when started from a terminal).
cd "$(dirname "$0")" || exit 1
exec ./run_dashboard.sh "$@"
