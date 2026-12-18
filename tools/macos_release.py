#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Thomas Steiner
"""Builds, tests, and releases Chromium with Cross-Origin Storage for macOS.

It builds the newest Chromium `main` with the open `[cos]` CLs on top, in a
release checkout of its own: a git worktree of the main checkout at
/Volumes/SanDisk/chromium-cos-release/src, so whatever the main checkout is
doing stays untouched. It never uploads to Gerrit and never changes a CL.

Stages, each of which can run again:

1. fetch: fetches Chromium `main`, and reads the open CLs and their newest
   patchsets from Gerrit, as the related changes of the CLs the last release
   was built from. Stops when nothing changed since a release of the last
   three days.
2. sync: checks out `main` in the release checkout and runs `gclient sync`.
3. rebase: cherry-picks the CLs onto `main`, and the devtools-frontend CLs
   onto the revision `main` pins. On a conflict it stops in the middle of the
   cherry-pick. Resolve it there, run `git cherry-pick --continue`, and run
   this again with `--from rebase`.
4. build: builds `chrome` and `chromedriver`.
5. package: zips Chromium.app, and unzips it again for the tests.
6. test: runs `run-release-tests.sh` on the unzipped app, and the
   Cross-Origin Storage web platform tests of wpt#61811 with `./wpt run`.
7. notes: writes `release-notes-<MMDD>.md` from the last release's notes (see
   `release_notes.py`).
8. publish: creates the GitHub release, only if the tests passed.

Usage:
  macos_release.py [--from STAGE] [--no-publish] [--force]
"""

import argparse
import datetime
import glob
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
import urllib.request

TOOLS = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, TOOLS)
# The release tests and the release notes, on the volume next to the checkout.
RELEASE_TOOLS = '/Volumes/SanDisk/chromium/release-tools'
import release_notes  # pylint: disable=wrong-import-position

MAIN_ROOT = '/Volumes/SanDisk/chromium'
MAIN_SRC = os.path.join(MAIN_ROOT, 'src')
ROOT = os.environ.get('COS_RELEASE_ROOT', '/Volumes/SanDisk/chromium-cos-release')
SRC = os.path.join(ROOT, 'src')
DEVTOOLS = os.path.join(SRC, 'third_party', 'devtools-frontend', 'src')
OUT = os.path.join(SRC, 'out', 'Release')
APP = os.path.join(OUT, 'Chromium.app')
RESULTS = os.path.join(ROOT, 'results')
STATE = os.path.join(ROOT, 'state.json')
FAILURE = os.path.join(ROOT, 'failure.json')
WPT_MAIN = '/Volumes/SanDisk/wpt'
WPT = os.path.join(ROOT, 'wpt')
WPT_REPO = 'web-platform-tests/wpt'
WPT_PR = 61811
GITHUB_REPO = release_notes.GITHUB_REPO
TAG_PREFIX = release_notes.TAG_PREFIX
ASSET = 'chromium-cos-macos-arm64.zip'
CHROMIUM_URL = 'https://chromium.googlesource.com/chromium/src.git'
DEVTOOLS_URL = 'https://chromium.googlesource.com/devtools/devtools-frontend.git'
BRANCH = 'cos-release'
# A release this recent with the same CLs makes a new one pointless.
RECENT = datetime.timedelta(days=3)
# The suite shares one profile and one top-level site, so it needs more than
# the default budget and limit. The exhaustion and lookup-budget tests use
# those up on purpose, so they run alone, with the defaults.
WPT_RAISED = 'CrossOriginStorage:max_cross_site_lookups/400/max_writes/400'
STAGES = ['fetch', 'sync', 'rebase', 'build', 'package', 'test', 'notes',
          'publish']

os.environ['PATH'] = os.pathsep.join([
    '/opt/homebrew/bin', os.path.join(MAIN_ROOT, 'depot_tools'),
    os.path.expanduser('~/bin/depot_tools'), os.environ['PATH']])
os.environ.setdefault('TMPDIR', '/Volumes/SanDisk/tmp')
# depot_tools updates itself through a login that a launchd job lacks.
os.environ['DEPOT_TOOLS_UPDATE'] = '0'
for name in ('CLAUDECODE', 'AI_AGENT'):
  os.environ.pop(name, None)


def public_gitconfig():
  """Points git at the global config minus its URL rewrites.

  The global config rewrites https://*.googlesource.com to sso://, which
  needs a login, but Chromium, devtools-frontend, and their dependencies are
  all public.
  """
  source = os.path.expanduser('~/.gitconfig')
  kept, skipping = [], False
  if os.path.exists(source):
    with open(source) as f:
      for line in f:
        if line.lstrip().startswith('['):
          skipping = line.lstrip().lower().startswith('[url ')
        if not skipping:
          kept.append(line)
  # googlesource throttles anonymous fetches hard enough to fail a sync.
  cookies = os.path.expanduser('~/.gitcookies')
  if os.path.exists(cookies) and not any('cookiefile' in l for l in kept):
    kept.append(f'[http]\n\tcookiefile = {cookies}\n')
  os.makedirs(ROOT, exist_ok=True)
  path = os.path.join(ROOT, 'gitconfig')
  with open(path, 'w') as f:
    f.writelines(kept)
  os.environ['GIT_CONFIG_GLOBAL'] = path


class Failed(Exception):
  """A stage that cannot go on, with what to do about it."""

  def __init__(self, message, conflict=None):
    super().__init__(message)
    self.conflict = conflict


def run(*cmd, cwd=None, check=True, capture=False, log=None):
  print('+', ' '.join(cmd), flush=True)
  if log:
    with open(log, 'a') as f:
      result = subprocess.run(cmd, cwd=cwd, stdout=f, stderr=subprocess.STDOUT,
                              text=True)
  else:
    result = subprocess.run(cmd, cwd=cwd, text=True, capture_output=capture)
  if check and result.returncode:
    if capture:
      sys.stderr.write(result.stdout + result.stderr)
    raise Failed(f'Failed ({result.returncode}): {" ".join(cmd)}' +
                 (f'\nSee {log}.' if log else ''))
  return result


def git(*args, cwd=SRC, check=True):
  return run('git', *args, cwd=cwd, check=check, capture=True)


def load_state():
  if not os.path.exists(STATE):
    raise Failed('There is no run to resume. Start one without --from.')
  with open(STATE) as f:
    return json.load(f)


def save_state(state):
  with open(STATE, 'w') as f:
    json.dump(state, f, indent=2)


# fetch

def stack(seed):
  """The open CLs related to `seed`, bottom first, on their newest patchsets."""
  related = release_notes.gerrit(f'/changes/{seed}/revisions/current/related')
  cls = []
  for item in reversed(related['changes']):
    if item.get('status') != 'NEW':
      continue
    number = item['_change_number']
    info = release_notes.gerrit(f'/changes/{number}?o=CURRENT_REVISION')
    cls.append({'number': number, 'ps': item['_current_revision_number'],
                'sha': info['current_revision'], 'subject': info['subject'],
                'change_id': info['change_id']})
  return cls


def change_ref(number, ps):
  return f'refs/changes/{number % 100:02d}/{number}/{ps}'


def fetch(state, args):
  tags = release_notes.releases()
  if not tags:
    raise Failed(f'{GITHUB_REPO} has no macOS release to start from.')
  last = tags[0]
  built = release_notes.parse_build(release_notes.release_body(last['tagName']))
  seeds = {}
  for project in ('src', 'devtools'):
    for cl in built['cls']:
      if cl['project'] == project and release_notes.change(
          cl['number'])['status'] == 'NEW':
        seeds[project] = cl['number']
        break
  if 'src' not in seeds:
    raise Failed(f'None of the CLs {last["tagName"]} was built from is open.')
  cls = {project: stack(seed) for project, seed in seeds.items()}
  cls.setdefault('devtools', [])
  for project, items in cls.items():
    print(f'{project}: ' + ', '.join(f'{c["number"]} ps{c["ps"]}'
                                     for c in items))

  same = [(c['project'], c['number'], c['ps']) for c in built['cls']] == [
      (p, c['number'], c['ps']) for p in ('src', 'devtools') for c in cls[p]]
  published = datetime.datetime.fromisoformat(
      last['publishedAt'].replace('Z', '+00:00'))
  age = datetime.datetime.now(datetime.timezone.utc) - published
  if same and age < RECENT and not args.force:
    print(f'{last["tagName"]} is {age.days} days old and has the same CLs. '
          'Up to date.')
    return False

  git('fetch', '--no-tags', CHROMIUM_URL,
      '+refs/heads/main:refs/cos-release/main', cwd=MAIN_SRC)
  # Refs keep the patchsets from being collected as garbage while they wait.
  git('fetch', '--no-tags', CHROMIUM_URL, *[
      f'+{change_ref(c["number"], c["ps"])}:refs/cos-release/changes/'
      f'{c["number"]}' for c in cls['src']], cwd=MAIN_SRC)
  base = git('rev-parse', 'refs/cos-release/main', cwd=MAIN_SRC).stdout.strip()

  date = datetime.date.today().isoformat()
  tag = TAG_PREFIX + date
  if tag in [t['tagName'] for t in tags] and not args.no_publish:
    raise Failed(f'{tag} exists already. Delete it or wait for tomorrow.')
  state.clear()
  state.update({'date': date, 'tag': tag, 'previous': last['tagName'],
                'base': base, 'cls': cls})
  save_state(state)
  return True


# sync

def git_dependencies(root):
  """The paths of the git repositories that gclient checked out under root."""
  revinfo = run('gclient', 'revinfo', cwd=root, capture=True).stdout
  paths = []
  for line in revinfo.splitlines():
    path = line.split(': ', 1)[0]
    # CIPD packages and Cloud Storage files have colons in their names.
    if path != 'src' and ':' not in path and \
        os.path.isdir(os.path.join(root, path, '.git')):
      paths.append(path)
  return paths


def seed_dependencies():
  """Clones the dependencies of the new release checkout from the main one.

  `--shared` borrows the main checkout's objects, so this takes seconds and
  little space, and `gclient sync` then fetches only what is new.
  """
  for path in git_dependencies(MAIN_ROOT):
    source = os.path.join(MAIN_ROOT, path)
    target = os.path.join(ROOT, path)
    if os.path.exists(target):
      continue
    url = git('remote', 'get-url', 'origin', cwd=source).stdout.strip()
    run('git', 'clone', '--quiet', '--shared', '--no-checkout', source, target)
    git('remote', 'set-url', 'origin', url, cwd=target)


def in_progress(cwd):
  for name in ('CHERRY_PICK_HEAD', 'sequencer', 'rebase-merge', 'rebase-apply'):
    path = git('rev-parse', '--git-path', name, cwd=cwd).stdout.strip()
    if os.path.exists(os.path.join(cwd, path)):
      return True
  return False


# googlesource answers anonymous fetches it throttles with HTTP 429. These are
# the waits, in minutes, before each retry of a throttled sync.
THROTTLE_WAITS = (10, 20, 40)
THROTTLED_JOBS = 4


def gclient_sync(log):
  """Runs `gclient sync`, and retries it with fewer jobs while it is throttled.

  Each attempt starts `log` afresh, so it holds the output of the last one.
  """
  waits = list(THROTTLE_WAITS)
  jobs = []
  while True:
    if os.path.exists(log):
      os.remove(log)
    try:
      run('gclient', 'sync', '-D', '--force', '--reset', '--no-history', *jobs,
          cwd=ROOT, log=log)
      return
    except Failed as error:
      with open(log) as f:
        throttled = 'HTTP 429' in f.read()
      if not throttled:
        raise
      if not waits:
        raise Failed(
            f'googlesource kept answering HTTP 429 (Too Many Requests) after '
            f'{len(THROTTLE_WAITS)} retries. Check that ~/.gitcookies holds a '
            'current cookie from https://chromium.googlesource.com/new-password'
            ', then resume with `--from sync`.\n' + str(error)) from error
      wait = waits.pop(0)
      print(f'googlesource answered HTTP 429. Retrying in {wait} minutes with '
            f'{THROTTLED_JOBS} jobs.', flush=True)
      time.sleep(wait * 60)
      jobs = ['-j', str(THROTTLED_JOBS)]


def sync(state, args):
  if not os.path.exists(SRC):
    git('worktree', 'add', '--detach', SRC, state['base'], cwd=MAIN_SRC)
    with open(os.path.join(ROOT, '.gclient'), 'w') as f:
      f.write(GCLIENT)
    seed_dependencies()
  for repo in (SRC, DEVTOOLS):
    if os.path.isdir(repo) and in_progress(repo):
      raise Failed(f'{repo} is in the middle of a cherry-pick. Finish it with '
                   '`git cherry-pick --continue` and run this with '
                   '`--from rebase`, or drop it with `git cherry-pick --abort`.')
  git('checkout', '--force', '-B', BRANCH, state['base'])
  log = os.path.join(ROOT, 'gclient-sync.log')
  try:
    gclient_sync(log)
  except Failed:
    # When `main` moves to a newer Xcode, `mac_toolchain.py` accepts its
    # license with `sudo`, which only a person at a terminal can do.
    with open(log) as f:
      license = re.search(r'Accepting new Xcode ([\d.]+) \((\w+)\) '
                          r'license.*Requires sudo', f.read())
    if license:
      version, license_id = license.groups()
      plist = '/Library/Preferences/com.apple.dt.Xcode.plist'
      # The four keys `mac_toolchain.py` writes and checks.
      commands = '\n'.join(
          f'sudo defaults write {plist} {key} {value}' for key, value in (
              ('IDEXcodeVersionForAgreedToGMLicense', version),
              ('IDELastGMLicenseAgreedTo', license_id),
              ('IDEXcodeVersionForAgreedToPTRLicense', version),
              ('IDELastPTRLicenseAgreedTo', license_id)))
      raise Failed(
          f'Chromium now builds with Xcode {version}, whose license needs '
          'accepting once, with sudo. Run this in a terminal, then resume '
          f'with `--from sync`:\n\n{commands}')
    raise
  os.makedirs(OUT, exist_ok=True)
  shutil.copy(os.path.join(MAIN_SRC, 'out', 'Release', 'args.gn'), OUT)


GCLIENT = '''solutions = [
  {
    "name": "src",
    "url": "https://chromium.googlesource.com/chromium/src.git",
    "managed": False,
    "custom_deps": {},
    "custom_vars": {
      "download_remoteexec_cfg": True,
    },
  },
]
target_os = ["mac"]
'''


# rebase

def change_ids(cwd, base):
  log = git('log', '--format=%(trailers:key=Change-Id,valueonly,separator=)',
            f'{base}..HEAD', cwd=cwd).stdout
  return {line.strip() for line in log.splitlines() if line.strip()}


# Numbered enum entries, in C++ and mojom, and in histograms' enums.xml.
_ENTRY_PATTERNS = (
    re.compile(r'^(?P<indent>\s*)(?P<name>\w+) = (?P<value>\d+),\s*$'),
    re.compile(r'^(?P<indent>\s*)<int value="(?P<value>\d+)" '
               r'label="(?P<name>[^"]*)"/>\s*$'),
)


def _entries(lines):
  """The (pattern, match) of each line, if every line is a numbered entry of
  the same kind, or None."""
  for pattern in _ENTRY_PATTERNS:
    matches = [pattern.match(line) for line in lines]
    if lines and all(matches):
      return pattern, matches
  return None


def _renumber(ours, theirs):
  """Resolves `main` and a CL both appending entries to the end of an enum.

  Keeps `main`'s entries and numbers the CL's after them. Returns the lines
  and {old value: new value}, or None when the conflict is anything else.

  A CL stacked on another one can repeat that one's entries in its hunk, as
  context it was written against. When an earlier pick has put them on
  `main`'s side already, they keep the number they have there, and only the
  CL's own entries are appended.
  """
  head, picked = _entries(ours), _entries(theirs)
  if not head or not picked or head[0] is not picked[0]:
    return None
  head_values = [int(m['value']) for m in head[1]]
  picked_values = [int(m['value']) for m in picked[1]]
  have = {m['name']: int(m['value']) for m in head[1]}
  repeated = {int(m['value']): have[m['name']] for m in picked[1]
              if m['name'] in have}
  in_sequence = lambda values: values == list(
      range(values[0], values[0] + len(values)))
  if not in_sequence(head_values) or not in_sequence(picked_values) or \
      head_values[0] != picked_values[0]:
    return None
  start = head_values[-1] + 1
  mapping, lines = dict(repeated), list(ours)
  for line, match in zip(theirs, picked[1]):
    if match['name'] in have:
      continue
    mapping[int(match['value'])] = start
    lines.append(line[:match.start('value')] + str(start) +
                 line[match.end('value'):])
    start += 1
  return lines, mapping


_LIST_ENTRY = re.compile(r'^(\s*)"[^"]+",\s*$')


def _sorted_union(ours, theirs):
  """Resolves `main` and a CL both adding entries at the same spot of a
  sorted list of strings, such as the sources of a GN target.

  Returns the sorted lines of both, or None when the conflict is anything
  else. There is nothing to renumber, so the mapping is empty.
  """
  lines = ours + theirs
  matches = [_LIST_ENTRY.match(line) for line in lines]
  if not ours or not theirs or not all(matches) or \
      len({m.group(1) for m in matches}) != 1:
    return None
  for side in (ours, theirs):
    if side != sorted(side):
      return None
  return sorted(set(lines)), {}


_TEST_FILE = re.compile(r'_(?:browser|unit|api)?tests?\.(?:cc|mm|ts|js)$')
_DIFF3_HUNK = re.compile(r'^<<<<<<< [^\n]*\n(.*?)^\|\|\|\|\|\|\| [^\n]*\n(.*?)'
                         r'^=======\n(.*?)^>>>>>>> [^\n]*\n', re.M | re.S)


def _insertion_union(cwd, name):
  """Resolves a file whose conflicts are all of two plain kinds, which need
  the merge base to tell apart, so this merges the index stages again with it:

  - `main` and a CL both add code at the same spot, and the base has nothing
    there, such as new tests appended to the end of a file. Only in test
    files, it keeps both, `main`'s first, with #include lines in sorted order.
  - `main` deletes lines, such as an API it moved elsewhere, that the CL kept
    unchanged and added its own lines next to. It keeps the deletion and the
    CL's added lines.

  Returns the file's text, or None.
  """
  with tempfile.TemporaryDirectory() as tmp:
    paths = []
    for stage in (2, 1, 3):
      shown = git('show', f':{stage}:{name}', cwd=cwd, check=False)
      if shown.returncode:
        return None
      paths.append(os.path.join(tmp, str(stage)))
      with open(paths[-1], 'w') as f:
        f.write(shown.stdout)
    merged = run('git', 'merge-file', '--diff3', '-p', *paths, cwd=cwd,
                 check=False, capture=True).stdout
  hunks = list(_DIFF3_HUNK.finditer(merged))
  if not hunks:
    return None
  out, pos = [], 0
  for h in hunks:
    ours, base, theirs = (part.splitlines(True) for part in h.groups())
    if not base and _TEST_FILE.search(name):
      lines = ours + theirs
      if all(line.startswith('#include ') for line in lines):
        lines.sort()
    elif base and not ours and len(theirs) > len(base) and \
        theirs[:len(base)] == base:
      lines = theirs[len(base):]
    elif base and not ours and len(theirs) > len(base) and \
        theirs[-len(base):] == base:
      lines = theirs[:-len(base)]
    else:
      return None
    out += [merged[pos:h.start()], *lines]
    pos = h.end()
  out.append(merged[pos:])
  text = ''.join(out)
  return None if conflict_text(text) else text


def conflict_text(text):
  return any(line.startswith(('<<<<<<< ', '>>>>>>> '))
             for line in text.split('\n'))


def resolve_enum_appends(cwd, files):
  """Resolves the files in `files` whose every conflict `_renumber()` or
  `_sorted_union()` can resolve, and leaves the others as they are.

  Returns ([(file, mapping)], [file left]). A file is left when any of its
  blocks is another kind of conflict, so that a person resolves only those,
  and every file is left when the same entry would get different numbers. A
  test file left that way is resolved by `_insertion_union()` if it can.
  """
  results, texts, left = [], {}, []
  for name in files:
    path = os.path.join(cwd, name)
    with open(path) as f:
      lines = f.read().split('\n')
    out, mapping, i = [], {}, 0
    while i < len(lines):
      if not lines[i].startswith('<<<<<<< '):
        out.append(lines[i])
        i += 1
        continue
      ours, theirs, part = [], [], 'ours'
      i += 1
      while i < len(lines) and not lines[i].startswith('>>>>>>> '):
        if lines[i].startswith('||||||| '):
          part = 'base'
        elif lines[i] == '=======':
          part = 'theirs'
        elif part == 'ours':
          ours.append(lines[i])
        elif part == 'theirs':
          theirs.append(lines[i])
        i += 1
      i += 1
      resolved = _renumber(ours, theirs) or _sorted_union(ours, theirs)
      if not resolved:
        break
      out += resolved[0]
      mapping.update(resolved[1])
    else:
      texts[path] = '\n'.join(out)
      results.append((name, mapping))
      continue
    union = _insertion_union(cwd, name)
    if union is not None:
      texts[path] = union
      results.append((name, None))
      continue
    left.append(name)
  # The same entry must get the same number in every file, such as a
  # WebFeature in web_feature.mojom and in enums.xml.
  numbers = {}
  for _, mapping in results:
    for old, new in (mapping or {}).items():
      if numbers.setdefault(old, new) != new:
        return [], list(files)
  for path, text in texts.items():
    with open(path, 'w') as f:
      f.write(text)
  return results, left


# git remembers how a conflict was resolved, by hand or by this script, and
# resolves the same conflict the same way next time: until a CL is rebased on
# Gerrit, every run would otherwise stop at the same conflict.
RERERE = ('-c', 'rerere.enabled=true', '-c', 'rerere.autoupdate=true')


def pick(cwd, base, cls, project, state):
  done = change_ids(cwd, base)
  todo = [c for c in cls if c['change_id'] not in done]
  if in_progress(cwd):
    result = None
  elif not todo:
    return
  else:
    result = run('git', *RERERE, 'cherry-pick', '--allow-empty',
                 *[c['sha'] for c in todo], cwd=cwd, check=False, capture=True)
    sys.stdout.write(result.stdout + result.stderr)
    if not result.returncode:
      return
  # Each stop is a conflict. Resolve the ones that are only numbering, and
  # stop for a person at any other.
  while in_progress(cwd):
    info = conflict_info(cwd, project)
    if not info['files']:
      # Every conflict had a resolution on record, which git staged.
      replayed = git('diff', '--cached', '--name-only', cwd=cwd).stdout.split()
      if any(conflict_markers(cwd, name) for name in replayed):
        raise Failed(f'A recorded resolution left conflict markers in {cwd}.',
                     conflict=info)
      state.setdefault('resolutions', []).append(
          {'commit': info['commit'], 'replayed': True})
      print(f'Resolved "{info["commit"]}" as recorded before.')
    else:
      files = info['files']
      dropped = deleted_by_main(cwd, files) if fixup_for_pick(
          cwd, cls, project) else []
      if dropped:
        git('rm', '-q', '--', *dropped, cwd=cwd)
        state.setdefault('resolutions', []).append(
            {'commit': info['commit'], 'deleted': dropped})
        print(f'Kept main\'s deletion of {", ".join(dropped)}, which '
              f'"{info["commit"]}" changes: its release fixup ports that.')
        files = [name for name in files if name not in dropped]
      resolved, left = resolve_enum_appends(cwd, files)
      done = [name for name, _ in resolved]
      if done:
        git('add', '--', *done, cwd=cwd)
      for name, mapping in resolved:
        record = {'commit': info['commit'], 'file': name,
                  'renumbered': {str(k): v for k, v in (mapping or {}).items()}}
        if mapping is None:
          record['kept_both'] = True
        state.setdefault('resolutions', []).append(record)
        if mapping is None:
          print(f'Merged what main and "{info["commit"]}" add to and delete '
                f'from {name}, with both sides\' additions.')
        elif mapping:
          print(f'Renumbered the entries "{info["commit"]}" appends to '
                f'{name}: ' + ', '.join(f'{k} to {v}'
                                        for k, v in mapping.items()))
        else:
          print(f'Merged the list entries "{info["commit"]}" adds to {name}, '
                'sorted.')
      if left or not (resolved or dropped):
        # The issue lists only the files left for a person, with the others
        # resolved and staged already.
        save_state(state)
        raise Failed(f'A CL no longer applies in {cwd}.',
                     conflict={**info, 'files': left or files})
    save_state(state)
    result = run('git', *RERERE, '-c', 'core.editor=true', 'cherry-pick',
                 '--continue', cwd=cwd, check=False, capture=True)
    sys.stdout.write(result.stdout + result.stderr)
    if result.returncode and not in_progress(cwd):
      raise Failed(f'git cherry-pick --continue failed in {cwd}.')


def deleted_by_main(cwd, files):
  """The conflicted `files` that `main` deleted and the CL being picked
  changed: those with the CL's version (stage 3) and no `main` one (stage 2).
  """
  stages = {}
  for line in git('ls-files', '-u', '--', *files, cwd=cwd).stdout.splitlines():
    meta, name = line.split('\t', 1)
    stages.setdefault(name, set()).add(meta.split()[2])
  return sorted(name for name, found in stages.items()
                if '2' not in found and '3' in found)


def fixup_for_pick(cwd, cls, project):
  """Whether the CL being picked has a release fixup at its patchset.

  `rerere` replays content conflicts only, so a file `main` deleted would stop
  every run. When the CL has a fixup, which is where its change to that file
  moves, the deletion stands.
  """
  head = git('rev-parse', '--verify', '-q', 'CHERRY_PICK_HEAD', cwd=cwd,
             check=False).stdout.strip()
  cl = next((c for c in cls if c['sha'] == head), None)
  return bool(cl and glob.glob(os.path.join(
      FIXUPS, project, f'{cl["number"]}-ps{cl["ps"]}-*.patch')))


def conflict_markers(cwd, name):
  path = os.path.join(cwd, name)
  if not os.path.isfile(path):
    return False
  with open(path, errors='replace') as f:
    return any(line.startswith(('<<<<<<< ', '>>>>>>> ')) for line in f)


def duplicate_entries(cwd, base):
  """Numbered entries that the CLs added and that share a value with another
  entry of the same enum, which git can merge without a conflict."""
  # A diff tool of the user's own would hide the lines this looks for.
  diff = git('diff', '--no-ext-diff', '-U0', f'{base}..HEAD', cwd=cwd).stdout
  added, current = {}, None
  for line in diff.splitlines():
    if line.startswith('+++ '):
      current = line[6:] if line.startswith('+++ b/') else None
    elif line.startswith('+') and current:
      entries = _entries([line[1:]])
      if entries:
        added.setdefault(current, set()).add(entries[1][0]['name'])
  problems = []
  block_start = re.compile(r'^\s*(?:enum(?: class)?\s+(\w+)|<enum name="([^"]+)")')
  for name, names in added.items():
    blocks, block = {}, None
    with open(os.path.join(cwd, name)) as f:
      for line in f:
        start = block_start.match(line)
        if start:
          block = start.group(1) or start.group(2)
        entries = _entries([line.rstrip('\n')])
        if entries and block:
          match = entries[1][0]
          blocks.setdefault((block, match['value']), []).append(match['name'])
    for (block, value), entry_names in blocks.items():
      if len(entry_names) > 1 and names & set(entry_names):
        problems.append(f'{name}: {block} has {", ".join(entry_names)} all at '
                        f'{value}')
    # The same entry twice in an enum, at different numbers.
    values = {}
    for (block, value), entry_names in blocks.items():
      for entry in entry_names:
        values.setdefault((block, entry), []).append(value)
    for (block, entry), found in values.items():
      if len(found) > 1 and entry in names:
        problems.append(f'{name}: {block} has {entry} at '
                        f'{", ".join(map(str, sorted(found, key=int)))}')
  return problems


def expired_flags(cwd, base):
  """The about://flags entries the CLs add that this Chromium has expired.

  An expired flag is hidden from about://flags and does nothing when it is
  on, which happens to a CL's flag as soon as `main` passes its milestone.
  """
  metadata = 'chrome/browser/flag-metadata.json'
  with open(os.path.join(cwd, 'chrome', 'VERSION')) as f:
    major = int(re.search(r'MAJOR=(\d+)', f.read()).group(1))
  # The file has comments, so it is not JSON, but each entry is a flat object.
  with open(os.path.join(cwd, metadata)) as f:
    expiry = {name: int(milestone) for name, milestone in re.findall(
        r'"name":\s*"([^"]+)"[^{}]*?"expiry_milestone":\s*(-?\d+)',
        f.read())}
  diff = git('diff', '--no-ext-diff', '-U0', f'{base}..HEAD', '--', metadata,
             cwd=cwd).stdout
  added = set(re.findall(r'^\+\s*"name": "([^"]+)"', diff, re.M))
  return [f'{name} expires at milestone {expiry[name]}, and main is {major}'
          for name in sorted(added)
          if isinstance(expiry.get(name), int) and expiry[name] != -1 and
          expiry[name] < major]


FIXUPS = os.path.join(TOOLS, 'release-fixups')


def apply_fixups(cwd, base, cls, project, state):
  """Applies the release fixups of `project` on top of its CLs.

  A fixup is a patch, `release-fixups/<project>/<CL>-ps<N>-<name>.patch`, for
  a CL that applies but no longer builds on the newest `main`. It applies only
  while the CL is still at patchset N, as a commit of its own: a newer
  patchset is expected to have the fix. Nothing of it goes to Gerrit.
  """
  patchsets = {c['number']: c['ps'] for c in cls}
  applied = git('log', '--format=%s', f'{base}..HEAD', cwd=cwd).stdout
  for patch in sorted(glob.glob(os.path.join(FIXUPS, project, '*.patch'))):
    name = os.path.basename(patch)
    match = re.match(r'(\d+)-ps(\d+)-', name)
    if not match:
      raise Failed(f'{patch} is not named <CL>-ps<N>-<name>.patch.')
    number, ps = int(match.group(1)), int(match.group(2))
    if patchsets.get(number) != ps:
      print(f'Skipped {name}: {number} is at ps{patchsets.get(number)} now.')
      continue
    subject = f'[release fixup] {name}'
    if subject in applied.splitlines():
      continue
    result = run('git', 'apply', '--index', '--3way', patch, cwd=cwd,
                 check=False, capture=True)
    if result.returncode:
      sys.stdout.write(result.stdout + result.stderr)
      raise Failed(f'The release fixup {patch} no longer applies. Update it, '
                   'or delete it if main or the CL made it unneeded, then '
                   'resume with `--from rebase`.')
    git('commit', '-q', '-m', subject, cwd=cwd)
    print(f'Applied the release fixup {name}.')


def applied_fixups(cwd, base, project):
  """The release fixups committed in `cwd`, as `<project>/<file name>`."""
  subjects = git('log', '--reverse', '--format=%s', f'{base}..HEAD',
                 cwd=cwd).stdout.splitlines()
  prefix = '[release fixup] '
  return [f'{project}/{s[len(prefix):]}' for s in subjects
          if s.startswith(prefix)]


def fixup_notes(state):
  """Each applied fixup with its CL, patchset, and the description that
  opens its patch file."""
  notes = []
  for fixup in state.get('fixups', []):
    project, name = fixup.split('/', 1)
    number, ps = re.match(r'(\d+)-ps(\d+)-', name).groups()
    with open(os.path.join(FIXUPS, project, name)) as f:
      description = ' '.join(f.read().split('diff --git')[0].split())
    notes.append({'project': project, 'number': int(number), 'ps': int(ps),
                  'description': description or name})
  return notes


def write_resolutions(state):
  path = os.path.join(RESULTS, f'rebase-resolutions-{state["date"]}.md')
  lines = [f'# Rebase onto main {state["base"][:13]}: resolved by renumbering',
           '']
  for record in state.get('resolutions', []):
    if record.get('replayed'):
      lines.append(f'- {record["commit"]}: resolved as recorded in an earlier '
                   'run (git rerere)')
      continue
    if record.get('deleted'):
      lines.append(f'- {record["commit"]}: kept main\'s deletion of ' +
                   ', '.join(f'`{name}`' for name in record['deleted']) +
                   '; the release fixup ports the change')
      continue
    if record.get('kept_both'):
      lines.append(f'- {record["commit"]}, `{record["file"]}`: kept what both '
                   'sides add, and the lines main deletes deleted')
      continue
    if not record['renumbered']:
      lines.append(f'- {record["commit"]}, `{record["file"]}`: merged the '
                   'list entries both sides added, sorted')
      continue
    lines.append(f'- {record["commit"]}, `{record["file"]}`: ' + ', '.join(
        f'{old} to {new}' for old, new in record['renumbered'].items()))
  with open(path, 'w') as f:
    f.write('\n'.join(lines) + '\n')
  print(f'Wrote {path}.')


def conflict_info(cwd, project):
  files = git('diff', '--name-only', '--diff-filter=U', cwd=cwd,
              check=False).stdout.split()
  head = git('rev-parse', '--verify', '-q', 'CHERRY_PICK_HEAD', cwd=cwd,
             check=False).stdout.strip()
  subject = git('log', '-1', '--format=%s', head, cwd=cwd,
                check=False).stdout.strip() if head else ''
  return {'dir': cwd, 'project': project, 'files': files, 'commit': subject}


def devtools_pin():
  with open(os.path.join(SRC, 'DEPS')) as f:
    return re.search(r"'devtools_frontend_revision': '([0-9a-f]+)'",
                     f.read()).group(1)


def rebase(state, args):
  pick(SRC, state['base'], state['cls']['src'], 'src', state)
  apply_fixups(SRC, state['base'], state['cls']['src'], 'src', state)
  if state['cls']['devtools']:
    base = devtools_pin()
    state['devtools_base'] = base
    save_state(state)
    if not in_progress(DEVTOOLS):
      git('fetch', '--no-tags', DEVTOOLS_URL, *[
          change_ref(c['number'], c['ps'])
          for c in state['cls']['devtools']], cwd=DEVTOOLS)
      if not change_ids(DEVTOOLS, base):
        git('checkout', '--force', '-B', BRANCH, base, cwd=DEVTOOLS)
    pick(DEVTOOLS, base, state['cls']['devtools'], 'devtools', state)
    apply_fixups(DEVTOOLS, base, state['cls']['devtools'], 'devtools', state)
  # The tree must be exactly the CLs on `main`.
  missing = [c['number'] for c in state['cls']['src']
             if c['change_id'] not in change_ids(SRC, state['base'])]
  if missing:
    raise Failed(f'These CLs are missing from {SRC}: {missing}.')
  expired = expired_flags(SRC, state['base'])
  if expired:
    raise Failed('about://flags hides an expired flag, and it does nothing '
                 'when on:\n' + '\n'.join(expired) + '\nRaise its '
                 '`expiry_milestone` in chrome/browser/flag-metadata.json, in '
                 'the CL or in a release fixup, then resume with '
                 '`--from rebase`.')
  duplicates = duplicate_entries(SRC, state['base'])
  if duplicates:
    raise Failed('The CLs number enum entries that main numbers too:\n' +
                 '\n'.join(duplicates))
  state['fixups'] = applied_fixups(SRC, state['base'], 'src')
  if state['cls']['devtools']:
    state['fixups'] += applied_fixups(DEVTOOLS, state['devtools_base'],
                                      'devtools')
  save_state(state)
  if state.get('resolutions'):
    write_resolutions(state)


# build

def build(state, args):
  if not os.path.exists(os.path.join(OUT, 'build.ninja')):
    run('gn', 'gen', OUT, cwd=SRC)
  # `-k 0` reports every failing step at once, not only the first.
  run('autoninja', '-k', '0', '-C', OUT, 'chrome', 'chromedriver', cwd=SRC,
      log=os.path.join(RESULTS, f'build-{state["date"]}.log'))
  with open(os.path.join(SRC, 'chrome', 'VERSION')) as f:
    parts = dict(line.strip().split('=') for line in f if '=' in line)
  state['version'] = '{MAJOR}.{MINOR}.{BUILD}.{PATCH}'.format(**parts)
  save_state(state)


# package

def package(state, args):
  dist = os.path.join(ROOT, 'dist')
  shutil.rmtree(dist, ignore_errors=True)
  os.makedirs(dist)
  zip_path = os.path.join(dist, ASSET)
  run('ditto', '-c', '-k', '--sequesterRsrc', '--keepParent', APP, zip_path)
  unzipped = os.path.join(ROOT, 'unzip')
  shutil.rmtree(unzipped, ignore_errors=True)
  os.makedirs(unzipped)
  run('ditto', '-x', '-k', zip_path, unzipped)
  binary = os.path.join('Contents', 'MacOS', 'Chromium')
  run('cmp', os.path.join(APP, binary),
      os.path.join(unzipped, 'Chromium.app', binary))
  for name in ('cross_origin_storage_public_hash_list.bin',
               'cross_origin_storage_public_hash_list_sources.bin'):
    if not glob.glob(os.path.join(unzipped, 'Chromium.app', '**', name),
                     recursive=True):
      raise Failed(f'{name} is missing from Chromium.app.')
  sha = hashlib.sha256()
  with open(zip_path, 'rb') as f:
    for block in iter(lambda: f.read(1 << 20), b''):
      sha.update(block)
  state['zip'] = zip_path
  state['sha256'] = sha.hexdigest()
  save_state(state)
  print(f'{zip_path}: {os.path.getsize(zip_path)} bytes, sha256 '
        f'{state["sha256"]}')


# test

def release_tests(state):
  app = os.path.join(ROOT, 'unzip', 'Chromium.app')
  out = os.path.join(RESULTS, f'release-tests-{state["date"]}.log')
  run('bash', os.path.join(RELEASE_TOOLS, 'run-release-tests.sh'), app, out,
      log=os.path.join(RESULTS, f'release-tests-{state["date"]}.out'))
  with open(out) as f:
    summary = re.search(r'^PASS: (\d+)  FAIL: (\d+)$', f.read(), re.M)
  if not summary:
    raise Failed(f'The release tests ended without a summary. See {out}.')
  passed, failed = int(summary.group(1)), int(summary.group(2))
  state['release_tests'] = {'passed': passed, 'failed': failed, 'log': out}
  save_state(state)
  print(f'Release tests: {passed} passed, {failed} failed.')
  if failed or not passed:
    with open(out) as f:
      fails = [line for line in f if line.startswith('FAIL')]
    raise Failed(f'{failed} release test checks failed:\n' + ''.join(fails))


def wpt_checkout():
  """A worktree of the WPT checkout at the head of wpt#61811."""
  pr = json.loads(run('gh', 'pr', 'view', str(WPT_PR), '-R', WPT_REPO,
                      '--json', 'headRefOid,state', capture=True).stdout)
  if pr['state'] == 'MERGED':
    ref, commit = 'refs/heads/master', None
  else:
    ref, commit = f'refs/pull/{WPT_PR}/head', pr['headRefOid']
  git('fetch', '--no-tags', f'https://github.com/{WPT_REPO}.git',
      f'+{ref}:refs/cos-release/wpt', cwd=WPT_MAIN)
  commit = commit or git('rev-parse', 'refs/cos-release/wpt',
                         cwd=WPT_MAIN).stdout.strip()
  if not os.path.exists(WPT):
    git('worktree', 'add', '--detach', WPT, commit, cwd=WPT_MAIN)
  git('checkout', '--force', '--detach', commit, cwd=WPT)
  return commit


def wpt_run(name, flags, paths, excludes=()):
  report = os.path.join(RESULTS, f'wpt-{name}.json')
  if os.path.exists(report):
    os.remove(report)
  driver = os.path.join(OUT, 'chromedriver')
  binary = os.path.join(ROOT, 'unzip', 'Chromium.app', 'Contents', 'MacOS',
                        'Chromium')
  run('./wpt', 'run', '--yes', f'--binary={binary}',
      f'--webdriver-binary={driver}', f'--binary-arg=--enable-features={flags}',
      '--binary-arg=--use-mock-keychain', '--no-pause-after-test',
      *[f'--exclude={e}' for e in excludes], f'--log-wptreport={report}',
      'chrome', *paths, cwd=WPT, check=False,
      log=os.path.join(RESULTS, f'wpt-{name}.out'))
  if not os.path.exists(report):
    raise Failed(f'./wpt run wrote no report. See {RESULTS}/wpt-{name}.out.')
  with open(report) as f:
    return json.load(f)['results']


# A test that calls a test-driver action this chromedriver lacks, such as
# the Cross-Origin Storage commands the WPT pull request adds ahead of a CL
# for chromedriver, fails before it tests anything about the build.
_MISSING_ACTION = re.compile(r'Action \w+ not implemented|'
                             r'is not implemented by testdriver-vendor\.js')


def _needs_action(subtest):
  return bool(_MISSING_ACTION.search(subtest.get('message') or ''))


def _blocked(test):
  """The subtests of `test` that a missing test-driver action keeps from
  running: those failing on it, and once one has, those left unrun."""
  if not any(_needs_action(s) for s in test['subtests']) and \
      not _MISSING_ACTION.search(test.get('message') or ''):
    return []
  return [s for s in test['subtests']
          if _needs_action(s) or s['status'] == 'NOTRUN']


def failures(results):
  """The tests that fail, leaving out what a missing test-driver action
  blocks, but not the other failures of the same test file."""
  bad = []
  for test in results:
    blocked = _blocked(test)
    subtests = [s for s in test['subtests']
                if s['status'] != 'PASS' and s not in blocked]
    status_ok = test['status'] in ('OK', 'PASS') or bool(blocked)
    if not status_ok or subtests:
      bad.append(f'{test["test"]}: {test["status"]}' + ''.join(
          f'\n  {s["name"]}: {s["status"]}' for s in subtests[:5]))
  return bad


def web_platform_tests(state, left_out=()):
  commit = wpt_checkout()
  left_out = sorted(path.lstrip('/') for path in left_out)
  for path in left_out:
    # A test generated from a .any.js file is named .any.html, .any.worker.html,
    # and so on, which only exist on the server.
    source = re.sub(r'\.any(?:\.\w+)?\.html$', '.any.js', path)
    if not os.path.exists(os.path.join(WPT, source)):
      raise Failed(f'--wpt-exclude {path}: no such file at {commit[:7]}.')
  # These use up a budget or a limit on purpose, which the raised values would
  # never let them reach, so each runs alone with the defaults. The
  # lookup-budget tests spend the alt site's budget the same way the
  # exhaustion test does.
  exhaustion = sorted({os.path.relpath(p, WPT) for pattern in (
      '*-exhaustion*.html', 'lookup-budget-*.html') for p in glob.glob(
          os.path.join(WPT, 'cross-origin-storage', pattern))})
  exhaustion = [path for path in exhaustion if path not in left_out]
  results = wpt_run(state['date'], WPT_RAISED, ['cross-origin-storage/'],
                    excludes=exhaustion + left_out)
  # A flaky test gets a second chance, alone.
  retried = []
  failing = [t for t in results if failures([t])]
  for i, test in enumerate(failing):
    again = wpt_run(f'{state["date"]}-retry-{i}', WPT_RAISED,
                    [test['test'].lstrip('/').split('?')[0]])
    match = [t for t in again if t['test'] == test['test']]
    if match:
      test.update(match[0])
      if not failures(match):
        retried.append(test['test'])
  for path in exhaustion:
    name = os.path.basename(path).split('.')[0]
    results += wpt_run(f'{state["date"]}-{name}', 'CrossOriginStorage', [path])
  bad = failures(results)
  subtests = sum(len(t['subtests']) for t in results)
  blocked = sum(len(_blocked(t)) for t in results)
  state['wpt'] = {'commit': commit, 'files': len(results),
                  'subtests': subtests, 'failed': len(bad),
                  'blocked': blocked, 'retried': retried,
                  'excluded': left_out}
  save_state(state)
  print(f'WPT at {commit[:7]}: {len(results)} files, {subtests} subtests, '
        f'{len(bad)} failing.' +
        (f' Left out: {", ".join(left_out)}.' if left_out else '') +
        (f' Not counted: {blocked} subtests that need a test-driver action '
         'chromedriver lacks.' if blocked else '') +
        (f' Passed on a retry: {", ".join(retried)}.' if retried else ''))
  if bad:
    raise Failed('Web platform tests failed:\n' + '\n'.join(bad))


def test(state, args):
  os.makedirs(RESULTS, exist_ok=True)
  release_tests(state)
  web_platform_tests(state, args.wpt_exclude)


# notes

def cur_build(state):
  cls = [{'project': project, 'number': c['number'], 'ps': c['ps']}
         for project in ('src', 'devtools') for c in state['cls'][project]]
  return {'main': state['base'], 'version': state['version'], 'cls': cls,
          'devtools_base': state.get('devtools_base'),
          'fixups': fixup_notes(state)}


def notes(state, args):
  body = release_notes.write_notes(
      state['previous'], cur_build(state), state['date'], state['wpt'],
      state['sha256'])
  mmdd = state['date'][5:7] + state['date'][8:10]
  # Never overwrite notes written by hand on the same day.
  path = state.get('notes')
  if not path:
    path = os.path.join(RELEASE_TOOLS, f'release-notes-{mmdd}.md')
    suffix = ord('b')
    while os.path.exists(path):
      path = os.path.join(RELEASE_TOOLS,
                          f'release-notes-{mmdd}{chr(suffix)}.md')
      suffix += 1
  with open(path, 'w') as f:
    f.write(body)
  state['notes'] = path
  save_state(state)
  print(f'Wrote {path}.')


# publish

def publish(state, args):
  if state.get('release_tests', {}).get('failed', 1) or \
      state.get('wpt', {}).get('failed', 1):
    raise Failed('The tests have not passed, so there is nothing to publish.')
  if state['tag'] in [t['tagName'] for t in release_notes.releases()]:
    raise Failed(f'{state["tag"]} exists already.')
  title = f'Chromium with Cross-Origin Storage (macOS arm64, {state["date"]})'
  run('gh', 'release', 'create', state['tag'], '-R', GITHUB_REPO, '--target',
      'main', '--title', title, '--notes-file', state['notes'], '--latest',
      state['zip'])
  for attempt in range(5):
    assets = json.loads(run('gh', 'release', 'view', state['tag'], '-R',
                            GITHUB_REPO, '--json', 'assets',
                            capture=True).stdout)['assets']
    digest = next((a.get('digest') for a in assets if a['name'] == ASSET), None)
    if digest:
      break
    time.sleep(10)
  if digest != f'sha256:{state["sha256"]}':
    raise Failed(f'The uploaded {ASSET} has digest {digest}, not '
                 f'sha256:{state["sha256"]}.')
  state['published'] = True
  save_state(state)
  print(f'Published https://github.com/{GITHUB_REPO}/releases/tag/'
        f'{state["tag"]}.')


def main():
  parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
  parser.add_argument('--from', dest='start', choices=STAGES, default='fetch',
                      help='resume at this stage of the last run')
  parser.add_argument('--no-publish', action='store_true',
                      help='stop before publishing')
  parser.add_argument('--force', action='store_true',
                      help='release even if a recent release has the same CLs')
  parser.add_argument('--wpt-exclude', action='append', default=[],
                      metavar='PATH',
                      help='leave this web platform test file out of this '
                      'run, for tests that are ahead of the CLs; the release '
                      'notes name it')
  args = parser.parse_args()

  public_gitconfig()
  os.makedirs(RESULTS, exist_ok=True)
  if os.path.exists(FAILURE):
    os.remove(FAILURE)
  state = {} if args.start == 'fetch' else load_state()
  stages = STAGES[STAGES.index(args.start):]
  if args.no_publish and 'publish' in stages:
    stages.remove('publish')
  funcs = {'fetch': fetch, 'sync': sync, 'rebase': rebase, 'build': build,
           'package': package, 'test': test, 'notes': notes,
           'publish': publish}
  for stage in stages:
    print(f'\n== {stage} ({datetime.datetime.now():%H:%M})', flush=True)
    try:
      if funcs[stage](state, args) is False:
        return 0
    except Exception as failure:  # pylint: disable=broad-except
      # Anything unexpected still says which stage to resume at.
      if not isinstance(failure, Failed):
        traceback.print_exc()
      conflict = getattr(failure, 'conflict', None)
      print(f'\n{failure}', file=sys.stderr, flush=True)
      with open(FAILURE, 'w') as f:
        json.dump({'stage': stage, 'message': str(failure),
                   'conflict': conflict, 'tag': state.get('tag')},
                  f, indent=2)
      return 3 if conflict else 1
  if 'publish' not in stages:
    print(f'\nStopped before publishing. Notes: {state.get("notes")}. '
          f'Zip: {state.get("zip")}. Publish with `--from publish`.')
  return 0


if __name__ == '__main__':
  sys.exit(main())
