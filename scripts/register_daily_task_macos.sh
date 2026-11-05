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
RETRY_ONE_HOUR=$((RETRY_ONE_MINUTES / 60))
RETRY_ONE_MINUTE=$((RETRY_ONE_MINUTES % 60))
RETRY_TWO_HOUR=$((RETRY_TWO_MINUTES / 60))
RETRY_TWO_MINUTE=$((RETRY_TWO_MINUTES % 60))

mkdir -p "$LOG_DIR" "$AGENT_DIR"

# Replace an existing registration before installing the new definition.  A
# missing service is expected on the first install, so that result is ignored.
/bin/launchctl bootout "$USER_DOMAIN" "$PLIST_PATH" 2>/dev/null || true

cat > "$PLIST_PATH" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>$PYTHON_EXE</string>
    <string>$RUNNER</string>
  </array>
  <key>WorkingDirectory</key>
  <string>$PROJECT_ROOT</string>
  <key>RunAtLoad</key>
  <true/>
  <key>StartInterval</key>
  <integer>1800</integer>
  <key>StartCalendarInterval</key>
  <array>
    <dict>
      <key>Hour</key>
      <integer>$((10#$HOUR))</integer>
      <key>Minute</key>
      <integer>$((10#$MINUTE))</integer>
    </dict>
    <dict>
      <key>Hour</key>
      <integer>$RETRY_ONE_HOUR</integer>
      <key>Minute</key>
      <integer>$RETRY_ONE_MINUTE</integer>
    </dict>
    <dict>
      <key>Hour</key>
      <integer>$RETRY_TWO_HOUR</integer>
      <key>Minute</key>
      <integer>$RETRY_TWO_MINUTE</integer>
    </dict>
  </array>
  <key>StandardOutPath</key>
  <string>$LOG_DIR/launchd-daily.log</string>
  <key>StandardErrorPath</key>
  <string>$LOG_DIR/launchd-daily-error.log</string>
</dict>
</plist>
PLIST

chmod 600 "$PLIST_PATH"
/usr/bin/plutil -lint "$PLIST_PATH"
/bin/launchctl bootstrap "$USER_DOMAIN" "$PLIST_PATH"

print "已安裝 $LABEL：登入／載入時先檢查，之後每 30 分鐘補檢；每天 $TIME_OF_DAY 執行，並於 30、60 分鐘後自動補跑。"
print "成功報表會檢查完整 report 與 Daily 日記；完整資料失敗時會改用有日期的最近有效快取。"
print "日誌：$LOG_DIR/launchd-daily.log"
print "狀態：/bin/launchctl print $USER_DOMAIN/$LABEL"
