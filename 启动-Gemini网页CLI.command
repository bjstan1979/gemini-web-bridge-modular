#!/usr/bin/env bash
export PATH="/opt/homebrew/bin:/usr/local/bin:${PATH:-/usr/bin:/bin:/usr/sbin:/sbin}"
cd "$(dirname "$0")"
exec bash "./scripts/mac/launch-all.sh" "$@"
