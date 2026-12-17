<!-- SPDX-License-Identifier: Apache-2.0 -->
<!-- Copyright 2026 Thomas Steiner -->

# Weekly macOS releases

A launchd job on the Mac that builds Chromium with Cross-Origin Storage runs
`auto_release_macos.sh` every Wednesday at 10:00. It also starts the script
every other day at 10:00 and at login, and those runs release only when the
week's release is still missing, so a week the Mac was off on Wednesday
releases on the first day it is on. launchd catches up on a start the Mac
slept through. A run of the week that failed waits for its issue to be dealt
with. The script sets up its own environment, so it also
works pasted into any terminal. It keeps the Mac awake while it builds, and
logs to `/Volumes/SanDisk/chromium/release-tools/logs/macos-release-*.log`.

macOS does not let a launchd job read `~/Documents` or the SanDisk volume, so
the job only asks GitHub whether a release is due, and if so, opens Terminal
and runs the release there, with Terminal's access to both. macOS asks for
that access once, and `--check` brings the questions up right away. The
Terminal window closes itself after a run that succeeded, and stays open with
the log after one that failed.

```sh
tools/install_macos_release.sh            # Install or update the job.
tools/install_macos_release.sh --check    # Ask for Terminal's access now.
tools/install_macos_release.sh --remove   # Uninstall it.
```

## The pipeline

`macos_release.py` builds the newest Chromium `main` with the open `[cos]` CLs
on top, in a checkout of its own at `/Volumes/SanDisk/chromium-cos-release`,
and releases it here if the tests pass. Each stage can run again with
`--from <stage>`:

1. `fetch`: Chromium `main`, and the open CLs on their newest patchsets, read
   from Gerrit as the related changes of the CLs the last release was built
   from. A run stops here when a release of the last three days has the same
   patchsets.
2. `sync`: `gclient sync`. When googlesource throttles it with HTTP 429, it
   retries after 10, 20, and 40 minutes with 4 jobs. A cookie in
   `~/.gitcookies` (from https://chromium.googlesource.com/new-password)
   authenticates the fetches, which raises the limit.
3. `rebase`: cherry-picks the CLs onto `main`, and the devtools-frontend CLs
   onto the revision `main` pins, then applies the release fixups.
4. `build`, `package`, `test`: builds Chromium.app, zips it, and runs the
   release tests and the Cross-Origin Storage web platform tests on the
   unzipped app.
5. `notes`: writes the release notes with `release_notes.py`.
6. `publish`: creates the GitHub release.

It never uploads to Gerrit and never changes a CL.

## Conflicts and fixups

The rebase resolves two kinds of conflict by itself, and records each in
`results/rebase-resolutions-<date>.md` in the release checkout: numbered enum
entries that `main` and a CL both append, which it renumbers after `main`'s,
and entries both add at the same spot of a sorted list. git's `rerere` replays
any resolution made by hand before. A file that `main` deleted and a CL
changes keeps `main`'s deletion when the CL has a release fixup at its
patchset, since the fixup is where that change moves. Any other conflict stops
the run.

A CL that applies but no longer builds on the newest `main` gets a release
fixup: `release-fixups/<project>/<CL>-ps<N>-<name>.patch`, a patch whose first
paragraph describes it for the release notes. It applies only while the CL is
at patchset N, so a newer patchset is expected to carry the fix.

## Alerts

When a run fails, `auto_release_macos.sh` starts the release watchdog
workflow, which opens an issue that mentions the owner, with the end of the
log and the commands that resume the run. The workflow opens it, and not the
script, because GitHub emails nobody about an issue they opened themselves.

The watchdog also checks daily whether a macOS release has gone out since the
last scheduled run. If not, it opens an issue with the command to paste, for
when the Mac stays off, and it closes the issues again once a release
is out. Run it by hand with the `test` input to check that its email arrives.
