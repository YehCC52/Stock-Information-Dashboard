#!/bin/zsh
# Register the daily stock report as a per-user macOS LaunchAgent.
# Usage: scripts/register_daily_task_macos.sh [HH:MM]

set -euo pipefail

LABEL="com.ycc.stock-daily-research"
TIME_OF_DAY="${1:-08:00}"

if [[ ! "$TIME_OF_DAY" =~ '^[0-2][0-9]:[0-5][0-9]$' ]]; then
  print -u2 "時間格式必須是 HH:MM，例如 08:00。"
  exit 2
fi

HOUR="${TIME_OF_DAY%%:*}"
MINUTE="${TIME_OF_DAY##*:}"
if (( 10#$HOUR > 23 )); then
  print -u2 "小時必須介於 00 和 23。"
  exit 2
fi

SCRIPT_PATH="${0:A}"
PROJECT_ROOT="${SCRIPT_PATH:h:h}"
PYTHON_EXE="$PROJECT_ROOT/.venv/bin/python"
RUNNER="$PROJECT_ROOT/scripts/run_daily_resilient.py"
LOG_DIR="$PROJECT_ROOT/logs"
AGENT_DIR="$HOME/Library/LaunchAgents"
PLIST_PATH="$AGENT_DIR/$LABEL.plist"
USER_DOMAIN="gui/$UID"

if [[ ! -x "$PYTHON_EXE" ]]; then
  print -u2 "找不到可執行的虛擬環境 Python：$PYTHON_EXE"
  exit 1
fi
if [[ ! -f "$RUNNER" ]]; then
  print -u2 "找不到具備重試與產物檢查的日報程式：$RUNNER"
  exit 1
fi

BASE_MINUTES=$((10#$HOUR * 60 + 10#$MINUTE))
RETRY_ONE_MINUTES=$(((BASE_MINUTES + 30) % 1440))
RETRY_TWO_MINUTES=$(((BASE_MINUTES + 60) % 1440))

mkdir -p "$LOG_DIR" "$AGENT_DIR"

TEMP_PLIST="$(mktemp "$AGENT_DIR/.$LABEL.XXXXXX")"
trap 'rm -f -- "$TEMP_PLIST"' EXIT

"$PYTHON_EXE" - "$TEMP_PLIST" "$LABEL" "$PYTHON_EXE" "$RUNNER" "$PROJECT_ROOT" "$LOG_DIR" \
  "$BASE_MINUTES" "$RETRY_ONE_MINUTES" "$RETRY_TWO_MINUTES" <<'PY'
import plistlib
import sys
from pathlib import Path

target, label, python, runner, root, log_dir, *times = sys.argv[1:]
# Calendar triggers are coalesced on wake. A StartInterval firing can be missed
# during sleep even when the report still needs a refresh.
triggers = [{"Minute": 0}, {"Minute": 30}]
for minute_of_day in map(int, times):
    hour, minute = divmod(minute_of_day, 60)
    if minute not in (0, 30):
        triggers.append({"Hour": hour, "Minute": minute})
with Path(target).open("wb") as handle:
    plistlib.dump({
        "Label": label,
        "ProgramArguments": [python, runner],
        "WorkingDirectory": root,
        "RunAtLoad": True,
        "StartCalendarInterval": triggers,
        "StandardOutPath": str(Path(log_dir) / "launchd-daily.log"),
        "StandardErrorPath": str(Path(log_dir) / "launchd-daily-error.log"),
    }, handle)
PY
/usr/bin/plutil -lint "$TEMP_PLIST"

BACKUP=""
if [[ -f "$PLIST_PATH" ]]; then
  BACKUP="$(mktemp "$LOG_DIR/$LABEL.previous.XXXXXX")"
  cp -p "$PLIST_PATH" "$BACKUP"
fi
if /bin/launchctl print "$USER_DOMAIN/$LABEL" >/dev/null 2>&1; then
  /bin/launchctl bootout "$USER_DOMAIN/$LABEL"
fi
if ! mv -f "$TEMP_PLIST" "$PLIST_PATH" || ! /bin/launchctl bootstrap "$USER_DOMAIN" "$PLIST_PATH"; then
  print -u2 "新排程載入失敗，嘗試恢復原設定。"
  if [[ -n "$BACKUP" ]]; then
    cp -p "$BACKUP" "$PLIST_PATH"
    /bin/launchctl bootstrap "$USER_DOMAIN" "$PLIST_PATH"
  fi
  exit 1
fi

"$PROJECT_ROOT/scripts/register_research_api_macos.sh"

print "已安裝 $LABEL。登入時檢查，整點與半點定期檢查，休眠漏過的日曆事件於喚醒後補跑。"
print "晨報時間 $TIME_OF_DAY。當日報表會重新核對最新交易日與資料完整性。"
print "日誌：$LOG_DIR/launchd-daily.log"
print "狀態：/bin/launchctl print $USER_DOMAIN/$LABEL"
