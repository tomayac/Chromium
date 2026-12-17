#!/bin/zsh
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Thomas Steiner
#
# Installs the launchd job for the weekly macOS release, due Wednesdays. The
# job starts every day at 10:00 and at login, and while the week's release is
# missing, it opens Terminal and runs `auto_release_macos.sh --scheduled`
# there. So a week the Mac was off on Wednesday releases on the first day it
# is on. If the Mac sleeps at 10:00, launchd starts the job once it wakes.
#
# macOS does not let a background job read `~/Documents` or the SanDisk
# volume, so the release runs with Terminal's own access to them, which macOS
# asks for once. `--check` opens Terminal on those folders right away, so the
# questions come up now and not on a release morning. The job itself only
# asks GitHub whether a release is due, which needs neither, so Terminal stays
# closed on the other days.
#
#   tools/install_macos_release.sh            # install or update
#   tools/install_macos_release.sh --check    # ask for Terminal's access
#   tools/install_macos_release.sh --remove   # uninstall

set -eu
LABEL=com.github.tomayac.chromium-cos.macos-release
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
SCRIPT=${0:A:h}/auto_release_macos.sh
# Outside `~/Documents`, so that the job may read them.
SUPPORT="$HOME/Library/Application Support/chromium-cos-macos-release"
GATE="$SUPPORT/release-if-due.sh"
COMMAND="$SUPPORT/release.command"
DOMAIN="gui/$(id -u)"

if [[ ${1:-} == --check ]]; then
  mkdir -p "$SUPPORT"
  CHECK="$SUPPORT/check-access.command"
  cat >"$CHECK" <<EOF
#!/bin/zsh
# Reads and writes what the macOS release needs, so that macOS asks for
# Terminal's access to it.
ls "${SCRIPT:h}" >/dev/null && print "Read ${SCRIPT:h}."
mkdir -p /Volumes/SanDisk/tmp &&
  touch /Volumes/SanDisk/tmp/.access-check && rm /Volumes/SanDisk/tmp/.access-check &&
  print "Wrote /Volumes/SanDisk/tmp."
EOF
  chmod +x "$CHECK"
  open -b com.apple.Terminal "$CHECK"
  print "Opened Terminal. Allow the access it asks for."
  exit 0
fi

launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
if [[ ${1:-} == --remove ]]; then
  rm -f "$PLIST" "$GATE" "$COMMAND"
  print "Removed $LABEL."
  exit 0
fi

mkdir -p "${PLIST:h}" "$SUPPORT" "$HOME/Library/Logs"

cat >"$COMMAND" <<EOF
#!/bin/zsh
# The macOS release, which the launchd job $LABEL opens in Terminal.
"$SCRIPT" --scheduled && {
  # Closes this window once the shell has exited. After a failure, it stays
  # open with the log, next to the issue.
  tty=\$(tty)
  ( sleep 1; osascript -e "tell application \\"Terminal\\" to close (every window whose tty of selected tab is \\"\$tty\\")" ) &!
  exit 0
}
EOF
chmod +x "$COMMAND"

cat >"$GATE" <<'EOF'
#!/bin/zsh
# Opens the macOS release in Terminal while the week's release, due
# Wednesdays, is missing and no run of this week has failed. The launchd job
# runs it daily at 10:00 and at login. It asks GitHub only, since a launchd
# job may not read `~/Documents` or the SanDisk volume.
export PATH=/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin
REPO=tomayac/Chromium
TAG_PREFIX=chromium-cos-macos-arm64-
# The newest Wednesday, today included.
wednesday=$(date -v-$(( ($(date +%u) + 4) % 7 ))d +%Y-%m-%d)
print "$(date '+%F %R'): due since $wednesday."
if ! newest=$(gh release list -R $REPO -L 30 --json tagName -q \
    "[.[].tagName | select(startswith(\"$TAG_PREFIX\"))] | sort | last // \"\""); then
  print -u2 "GitHub is out of reach. Trying again at the next start."
  exit 0
fi
released=${${newest#$TAG_PREFIX}[1,10]}
if [[ -n $released && ! $released < $wednesday ]]; then
  print "$newest is this week's release. Nothing to do."
  exit 0
fi
failed=$(gh issue list -R $REPO --state open --search "in:title \"macOS release\" created:>=$wednesday" \
  --json title -q '[.[].title | select(startswith("macOS release failed") or startswith("macOS release stopped"))] | length') || failed=0
if [[ $failed == <1-> ]]; then
  print "A run of this week failed. Resume it as its issue says."
  exit 0
fi
print "Opening the release in Terminal."
open -b com.apple.Terminal "${0:A:h}/release.command"
EOF
chmod +x "$GATE"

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
    <string>$GATE</string>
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
print "Installed $LABEL: it starts daily at 10:00 and at login, and opens the"
print "release in Terminal while the week's release is missing."
