#!/bin/zsh
# Install the loopback research-state service for this login.
set -euo pipefail
project_root="${0:A:h:h}"
python_exe="$project_root/.venv/bin/python"
label=com.ycc.stock-research-api
domain="gui/$UID"
agent_dir="$HOME/Library/LaunchAgents"
plist="$agent_dir/$label.plist"
[[ -x "$python_exe" ]] || { print -u2 "找不到專案的 Python 環境。"; exit 1; }
mkdir -p "$agent_dir" "$project_root/logs"
candidate="$(mktemp "$agent_dir/.$label.XXXXXX")"
trap 'rm -f -- "$candidate"' EXIT
"$python_exe" - "$candidate" "$label" "$project_root" "$python_exe" <<'PY'
from pathlib import Path
import plistlib, sys
out, label, project, python = sys.argv[1:]
with Path(out).open("wb") as f:
    plistlib.dump({"Label": label, "ProgramArguments": [python, "-m", "stock_daily_research.api_server"],
                   "WorkingDirectory": project, "RunAtLoad": True, "KeepAlive": True, "ThrottleInterval": 30,
                   "StandardErrorPath": str(Path(project)/"logs"/"research-api-error.log"),
                   "StandardOutPath": str(Path(project)/"logs"/"research-api.log")}, f)
PY
/usr/bin/plutil -lint "$candidate"
backup=""
if [[ -f "$plist" ]]; then
  backup="$(mktemp "$project_root/logs/$label.previous.XXXXXX")"
  cp -p "$plist" "$backup"
fi
if /bin/launchctl print "$domain/$label" >/dev/null 2>&1; then
  /bin/launchctl bootout "$domain/$label"
fi
if ! mv -f "$candidate" "$plist" || ! /bin/launchctl bootstrap "$domain" "$plist"; then
  if [[ -n "$backup" ]]; then
    cp -p "$backup" "$plist"
    /bin/launchctl bootstrap "$domain" "$plist"
  fi
  exit 1
fi
print "已載入本機研究同步服務 127.0.0.1:8765。"
