#!/usr/bin/env sh
# Daily Intel Radar automation script for Linux/macOS cron.
# Secrets (FEISHU_WEBHOOK_URL, DINGTALK_WEBHOOK_URL, SLACK_WEBHOOK_URL, SMTP_*)
# must come from environment variables or a chmod-600 env file sourced outside git.
#
# Crontab install hint (runs daily at 08:30 local time):
#   crontab -e
#   30 8 * * * /path/to/intel-radar-mcp/templates/automation/cron-daily.sh >> "$HOME/.intel-radar/cron.log" 2>&1

set -eu

export PYTHONUTF8=1
export PYTHONIOENCODING=utf-8

PRESET="${INTEL_RADAR_PRESET:-ai-radar}"
SEEN_SCOPE="${INTEL_RADAR_SEEN_SCOPE:-daily}"
HOURS="${INTEL_RADAR_HOURS:-48}"
EXPORT_FMT="${INTEL_RADAR_EXPORT_FMT:-md}"
PUSH_TARGET="${INTEL_RADAR_PUSH_TARGET:-}"
OUTPUT_DIR="${INTEL_RADAR_OUTPUT_DIR:-$HOME/.intel-radar/digests}"
PYTHON_BIN="${PYTHON_BIN:-python3}"

mkdir -p "$OUTPUT_DIR"
DATE_STR="$(date -u +%Y-%m-%d)"
JSON_OUT="$OUTPUT_DIR/radar-$DATE_STR.json"
MD_OUT="$OUTPUT_DIR/briefing-$DATE_STR.md"
EXPORT_OUT="$OUTPUT_DIR/briefing-$DATE_STR.$EXPORT_FMT"
TMP_JSON="$(mktemp "$OUTPUT_DIR/.radar-$DATE_STR.XXXXXX")"

trap 'rm -f "$TMP_JSON"' EXIT

intel-radar-cli radar \
  --preset "$PRESET" \
  --hours "$HOURS" \
  --exclude-seen \
  --seen-scope "$SEEN_SCOPE" \
  --mark-seen > "$TMP_JSON"
mv "$TMP_JSON" "$JSON_OUT"

"$PYTHON_BIN" - "$JSON_OUT" "$MD_OUT" "$EXPORT_OUT" "$DATE_STR" "$EXPORT_FMT" <<'PY'
import json
import pathlib
import sys
from intel_radar_mcp.delivery import export_briefing, render_radar_markdown

json_path, md_path, export_path, date_str, fmt = sys.argv[1:6]
envelope = json.loads(pathlib.Path(json_path).read_text(encoding="utf-8-sig"))
items = envelope.get("data") or []
title = f"Intel Radar Daily Briefing ({date_str})"
md = render_radar_markdown(items, title=title, date_str=date_str)
pathlib.Path(md_path).write_text(md, encoding="utf-8")
exported = export_briefing(md, fmt=fmt, title=title, meta=envelope.get("meta") or {})
pathlib.Path(export_path).write_text(exported, encoding="utf-8")
PY

echo "Saved briefing: $EXPORT_OUT"

if [ -n "$PUSH_TARGET" ]; then
  intel-radar-cli push \
    --target "$PUSH_TARGET" \
    --file "$MD_OUT" \
    --title "Intel Radar Daily Briefing ($DATE_STR)"
  echo "Pushed briefing to target: $PUSH_TARGET"
fi
