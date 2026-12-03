#!/usr/bin/env bash
# Send an iPhone notification through ntfy (https://ntfy.sh).
# Usage: notify.sh TITLE MESSAGE [TAGS] [PRIORITY] [CLICK_URL]
# Does nothing if the NTFY_TOPIC secret isn't set.
[ -z "$NTFY_TOPIC" ] && exit 0
args=(-s -o /dev/null --max-time 15 -H "Title: $1")
[ -n "$3" ] && args+=(-H "Tags: $3")
[ -n "$4" ] && args+=(-H "Priority: $4")
[ -n "$5" ] && args+=(-H "Click: $5")
curl "${args[@]}" --data-binary "$2" "https://ntfy.sh/$NTFY_TOPIC" || true
