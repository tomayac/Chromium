#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Thomas Steiner
"""Opens an issue when the weekly macOS release did not go out.

A launchd job on the Mac that builds Chromium with Cross-Origin Storage runs
`auto_release_macos.sh` every Wednesday at 10:00, and on each later day at
10:00 and at login until the week's release is out. It releases unless a release
of the three days before has the same CLs. The GitHub releases of this
repository are the record of what went out: when the newest macOS release is
older than the Mac's last run (minus those three days), and that run is more
than 12 hours past, this opens an issue that mentions the owner, with the
command to run by hand. Once a release is out, it closes that issue, and the
failure issues the Mac's runs opened through this workflow.

Usage (in the release watchdog workflow, with `GH_TOKEN` set):
  macos_release_watchdog.py [--test]
  macos_release_watchdog.py --title TITLE --body BODY

`--test` opens the reminder right away, marked as a test, to check that it
gets noticed. `--title` and `--body` open the issue the Mac's run sends when
it fails, so that it comes from the workflow and GitHub emails about it.
"""

import argparse
import datetime
import json
import subprocess

REPO = 'tomayac/Chromium'
OWNER = 'tomayac'
TAG_PREFIX = 'chromium-cos-macos-arm64-'
# The Mac's run starts Wednesdays at 10:00 in Europe, at 08:00 or 09:00 UTC,
# and a build, the tests, and the release take a few hours.
RUN_WEEKDAY = 2
RUN_HOUR_UTC = 9
GRACE = datetime.timedelta(hours=12)
# The run skips a release when one of the three days before has the same CLs.
RECENT = datetime.timedelta(days=3)
ISSUE_PREFIX = 'macOS release '
TITLE = 'macOS release due {date}'
COMMAND = '~/Documents/Chromium/tools/auto_release_macos.sh'


def gh(*args):
  return subprocess.run(['gh', *args, '-R', REPO], check=True,
                        capture_output=True, text=True).stdout


def parse_time(text):
  return datetime.datetime.fromisoformat(text.replace('Z', '+00:00'))


def last_run(now):
  """The Mac's newest scheduled run whose grace period is over."""
  run = now.replace(hour=RUN_HOUR_UTC, minute=0, second=0, microsecond=0)
  run -= datetime.timedelta(days=(run.weekday() - RUN_WEEKDAY) % 7)
  while run + GRACE > now:
    run -= datetime.timedelta(days=7)
  return run


def newest_release():
  releases = json.loads(gh('release', 'list', '-L', '100', '--json',
                           'tagName,publishedAt,isDraft'))
  releases = [r for r in releases
              if r['tagName'].startswith(TAG_PREFIX) and not r['isDraft']]
  return max(releases, key=lambda r: r['publishedAt'], default=None)


def open_issues():
  issues = json.loads(gh('issue', 'list', '--state', 'open', '--search',
                         f'in:title "{ISSUE_PREFIX.strip()}"', '--json',
                         'number,title,createdAt'))
  return [i for i in issues if i['title'].startswith(ISSUE_PREFIX) or
          i['title'].startswith('[Test] ' + ISSUE_PREFIX)]


def main():
  parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
  parser.add_argument('--test', action='store_true')
  parser.add_argument('--title', default='')
  parser.add_argument('--body', default='')
  args = parser.parse_args()

  if args.title and args.body:
    url = gh('issue', 'create', '--title', args.title, '--body',
             args.body).strip()
    print(f'Opened {url}.')
    return

  now = datetime.datetime.now(datetime.timezone.utc)
  run = last_run(now)
  release = newest_release()
  published = parse_time(release['publishedAt']) if release else None
  print(f'Last scheduled run: {run:%Y-%m-%d %H:%M} UTC. Newest release: '
        f'{release["tagName"] if release else "none"}.')

  if not args.test and published and published >= run - RECENT:
    for issue in open_issues():
      if issue['title'].startswith('[Test]'):
        continue
      if parse_time(issue['createdAt']) < published:
        gh('issue', 'close', str(issue['number']), '--comment',
           f'{release["tagName"]} is out. Closing.')
        print(f'Closed #{issue["number"]}.')
    return

  title = ('[Test] ' if args.test else '') + TITLE.format(date=f'{run:%Y-%m-%d}')
  issues = open_issues()
  if any(issue['title'] == title for issue in issues):
    print(f'"{title}" is open already.')
    return
  # A run that failed has said so in an issue of its own already.
  if not args.test and any(parse_time(i['createdAt']) >= run and
                           not i['title'].startswith(('[Test]', 'macOS release due'))
                           for i in issues):
    print('The run of that day opened a failure issue. Leaving it at that.')
    return
  since = f' since {published:%B %-d}' if published else ''
  body = f'''@{OWNER} The weekly macOS release on your Mac was due on {run:%B %-d}, but nothing has been released{since}. The Mac may have been off or asleep with the SanDisk volume unmounted, or the run may not have started.

The Mac releases on its own the next time it is on at 10:00 or you log in, with the SanDisk volume mounted. To release right away, paste this in any terminal:

```sh
{COMMAND}
```

It builds the newest Chromium `main` with the open CLs, tests it, and publishes the release. This issue closes itself once a release is out.'''
  if args.test:
    body += ('\n\n**This is a test of the release reminder.** No release is '
             'due. Close this issue.')
  url = gh('issue', 'create', '--title', title, '--body', body).strip()
  print(f'Opened {url}.')


if __name__ == '__main__':
  main()
