#!/bin/zsh
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Thomas Steiner
#
# Builds, tests, and releases Chromium with Cross-Origin Storage for macOS:
# what the weekly launchd job runs, and what to paste when it couldn't.
#
#   ~/Documents/Chromium/tools/auto_release_macos.sh [macos_release.py options]
#
# launchd starts it with `--scheduled` every day at 10:00 and at login. Those
# runs stop right away when the week's release, due Wednesdays, is out
# already, or when a run of this week failed and its issue is waiting for a
# fix. So a week the Mac was off on Wednesday releases on the first day it is
# on, and a failed run opens a single issue.
#
# It works from any directory and without a terminal of its own: it sets up
# the PATH and git's credentials, keeps the Mac awake while it builds, and
# logs to $RELEASE_LOGS/macos-release-*.log. If `macos_release.py` fails, the
# release watchdog workflow on GitHub opens an issue with the end of the log
# and the commands that resume the run. The workflow opens it, and not this
# script, because GitHub emails nobody about an issue they opened themselves.

set -u
TOOLS=${0:A:h}
GITHUB_REPO=tomayac/Chromium
WORKFLOW=macos-release-watchdog.yml
VOLUME=/Volumes/SanDisk
RELEASE_LOGS=${RELEASE_LOGS:-$VOLUME/chromium/release-tools/logs}
ROOT=${COS_RELEASE_ROOT:-$VOLUME/chromium-cos-release}
COMMAND="~/Documents/Chromium/tools/auto_release_macos.sh"

# `autoninja` builds with the rbe-chrome-untrusted RBE project only where it
# finds `gcert` on the PATH, which corp Macs install to /usr/local/bin.
export PATH="/opt/homebrew/bin:$VOLUME/chromium/depot_tools:$HOME/bin/depot_tools:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
export TMPDIR=${TMPDIR_OVERRIDE:-$VOLUME/tmp}
# Pushes and fetches from GitHub go over HTTPS with gh's token, so nothing
# asks for an SSH passphrase.
export GIT_CONFIG_COUNT=2
export GIT_CONFIG_KEY_0='url.https://github.com/.insteadOf'
export GIT_CONFIG_VALUE_0='git@github.com:'
export GIT_CONFIG_KEY_1=credential.helper
export GIT_CONFIG_VALUE_1='!gh auth git-credential'

scheduled=0
if [[ ${1:-} == --scheduled ]]; then
  scheduled=1
  shift
fi

if [[ ! -d $VOLUME/chromium/src ]]; then
  print -u2 "$VOLUME is not mounted, so there is no Chromium checkout to build."
  (( scheduled )) && exit 0
  exit 1
fi

if (( scheduled )); then
  # The newest Wednesday, today included.
  wednesday=$(date -v-$(( ($(date +%u) + 4) % 7 ))d +%Y-%m-%d)
  if ! newest=$(gh release list -R "$GITHUB_REPO" -L 30 --json tagName -q \
      '[.[].tagName | select(startswith("chromium-cos-macos-arm64-"))] | sort | last // ""'); then
    print -u2 "GitHub is out of reach. Trying again at the next start."
    exit 0
  fi
  released=${${newest#chromium-cos-macos-arm64-}[1,10]}
  if [[ -n $released && ! $released < $wednesday ]]; then
    print "$newest is this week's release. Nothing to do."
    exit 0
  fi
  if [[ -e $ROOT/failure.json && ! $(date -r "$ROOT/failure.json" +%Y-%m-%d) < $wednesday ]]; then
    print "A run of this week failed. Resume it as its issue says."
    exit 0
  fi
fi
mkdir -p "$RELEASE_LOGS" "$TMPDIR" "$ROOT"

# One run at a time, whether launchd or a terminal started it: the second to
# come stops. A scheduled run stops quietly, and one started by hand says why.
# The lock is the kernel's, on a file this shell keeps open, so it ends with
# the shell even after a crash, and two runs can never both take it. Nothing
# else may open `run.flock`, since closing any file descriptor of it drops the
# lock. `run.pid` names the run that has it, for the message.
zmodload zsh/system
LOCK="$ROOT/run.flock"
# `zsystem flock` opens the file without creating it.
: >>"$LOCK"
if ! zsystem flock -t 0 -f lock_fd "$LOCK" 2>/dev/null; then
  print -u2 "Another run is going (pid $(cat "$ROOT/run.pid" 2>/dev/null)). Stopping."
  (( scheduled )) && exit 0
  exit 1
fi
print $$ >"$ROOT/run.pid"
# The lock directory of the runs before the kernel lock, which a run started
# with the old script may still hold.
if [[ -d $ROOT/run.lock ]] && kill -0 "$(cat "$ROOT/run.lock/pid" 2>/dev/null)" 2>/dev/null; then
  print -u2 "Another run is going (pid $(cat "$ROOT/run.lock/pid")). Stopping."
  (( scheduled )) && exit 0
  exit 1
fi
rm -rf "$ROOT/run.lock"

LOG="$RELEASE_LOGS/macos-release-$(date +%Y-%m-%d-%H%M).log"
print "Logging to $LOG"

# The newest pipeline, fixups, and watchdog, from the repository they live in.
git -C "${TOOLS:h}" pull -q --ff-only "https://github.com/$GITHUB_REPO.git" main \
  >>"$LOG" 2>&1

# `caffeinate -i` keeps the Mac from sleeping in the middle of the build.
caffeinate -i python3 "$TOOLS/macos_release.py" "$@" >>"$LOG" 2>&1
code=$?
tail -5 "$LOG"
(( code )) || exit 0

# What failed and how to go on, from `macos_release.py`'s failure.json.
failure="$ROOT/failure.json"
stage=$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["stage"])' "$failure" 2>/dev/null)
conflict=$(python3 -c 'import json, sys
c = json.load(open(sys.argv[1])).get("conflict")
if c:
    print("dir=" + c["dir"])
    print("commit=" + c["commit"])
    for f in c["files"]: print("file=" + f)' "$failure" 2>/dev/null)

if [[ -n $conflict ]]; then
  dir=$(print -r -- "$conflict" | sed -n 's/^dir=//p')
  commit=$(print -r -- "$conflict" | sed -n 's/^commit=//p')
  files=$(print -r -- "$conflict" | sed -n 's/^file=/- `/p' | sed 's/$/`/')
  add=$(print -r -- "$conflict" | sed -n 's/^file=//p' | tr '\n' ' ')
  title="macOS release stopped at a rebase conflict ($(date +%Y-%m-%d))"
  body=$(cat <<EOF
@tomayac The macOS release on your Mac stopped: "$commit" no longer applies to the newest Chromium \`main\`.

Conflicting files, in \`$dir\`:

$files

Resolve them there, then continue the cherry-pick and the release from any directory:

\`\`\`sh
cd $dir
git add -- ${add% } && GIT_EDITOR=true git cherry-pick --continue
$COMMAND --from rebase
\`\`\`

To start over from a fresh \`main\` instead:

\`\`\`sh
git -C $dir cherry-pick --abort
$COMMAND
\`\`\`

The end of \`$LOG\`:

\`\`\`
$(tail -30 "$LOG")
\`\`\`
EOF
)
else
  resume=${stage:-fetch}
  title="macOS release failed at ${resume} ($(date +%Y-%m-%d))"
  body=$(cat <<EOF
@tomayac The macOS release on your Mac stopped with exit code $code, in the \`$resume\` stage.

The end of \`$LOG\`:

\`\`\`
$(tail -40 "$LOG")
\`\`\`

Once fixed, resume at that stage from any directory:

\`\`\`sh
$COMMAND --from $resume
\`\`\`

Or start over from a fresh \`main\`:

\`\`\`sh
$COMMAND
\`\`\`
EOF
)
fi

if gh workflow run "$WORKFLOW" -R "$GITHUB_REPO" -f "title=$title" \
    -f "body=$body" >>"$LOG" 2>&1; then
  print "Asked the release watchdog to open an issue: $title"
else
  # Without the workflow, an issue of one's own is better than none.
  url=$(gh issue create -R "$GITHUB_REPO" --title "$title" --body "$body") &&
    print "Opened $url."
fi
exit $code
