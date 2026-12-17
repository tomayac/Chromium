#!/bin/zsh
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Thomas Steiner
#
# Installs the launchd job that starts `auto_release_macos.sh --scheduled`
# every day at 10:00 and at login. If the Mac sleeps then, launchd starts it
# once it wakes. The script releases only when the week's release, due
# Wednesdays, is still missing, so a week the Mac was off on Wednesday
# releases on the first day it is on. Until then, the release watchdog
# workflow on GitHub opens an issue.
#
#   tools/install_macos_release.sh            # install or update
#   tools/install_macos_release.sh --remove   # uninstall

set -eu
LABEL=com.github.tomayac.chromium-cos.macos-release
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
SCRIPT=${0:A:h}/auto_release_macos.sh
DOMAIN="gui/$(id -u)"

launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
if [[ ${1:-} == --remove ]]; then
  rm -f "$PLIST"
  print "Removed $LABEL."
  exit 0
fi

mkdir -p "${PLIST:h}" "$HOME/Library/Logs"
cat >"$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/zsh</string>
    <string>$SCRIPT</string>
    <string>--scheduled</string>
  </array>
  <key>StartCalendarInterval</key>
  <dict>
    <key>Hour</key>
    <integer>10</integer>
    <key>Minute</key>
    <integer>0</integer>
  </dict>
  <key>RunAtLoad</key>
  <true/>
  <key>StandardOutPath</key>
  <string>$HOME/Library/Logs/chromium-cos-macos-release.log</string>
  <key>StandardErrorPath</key>
  <string>$HOME/Library/Logs/chromium-cos-macos-release.log</string>
  <key>ProcessType</key>
  <string>Background</string>
</dict>
</plist>
EOF
plutil -lint "$PLIST" >/dev/null
launchctl bootstrap "$DOMAIN" "$PLIST"
print "Installed $LABEL: $SCRIPT starts daily at 10:00 and at login, releasing when a week's release is missing."
