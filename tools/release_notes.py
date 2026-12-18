#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Thomas Steiner
"""Writes the release notes of a macOS build of Chromium with Cross-Origin
Storage, from the notes of the release before it.

The fixed sections (the intro, "Turn the feature on", "Keep the bundle
intact", "Not included", "What works", and the older "Changes" sections) are
carried over. The version, the Linux link, the web platform test results,
"Built from", and the sha256 are filled in. "Changes since <previous date>" is
generated from what changed between the two builds:

- a newer Chromium `main`,
- new CLs, with the first paragraph of their commit message,
- CLs with newer patchsets: the descriptions given when the patchsets were
  uploaded, or a note that a patchset was only a rebase,
- CLs that landed or were abandoned.

Usage:
  release_notes.py --replay <tag> [--full]

`--replay` regenerates the "Changes since" section of a published release from
that release's own "Built from" and the release before it, to compare it with
the notes written by hand. The release pipeline (`macos_release.py`) imports
`write_notes()`.
"""

import argparse
import base64
import datetime
import json
import re
import subprocess
import sys
import urllib.request

GITHUB_REPO = 'tomayac/Chromium'
TAG_PREFIX = 'chromium-cos-macos-arm64-'
LINUX_PREFIX = 'chromium-cos-linux-x64-'
GERRIT = 'https://chromium-review.googlesource.com'
GITILES = 'https://chromium.googlesource.com'
PROJECTS = {'src': 'chromium/src', 'devtools': 'devtools/devtools-frontend'}
WPT_PR = 'https://github.com/web-platform-tests/wpt/pull/61811'
# Patchset kinds that change nothing but the parent.
REBASE_KINDS = {'TRIVIAL_REBASE', 'TRIVIAL_REBASE_WITH_MESSAGE_UPDATE',
                'MERGE_FIRST_PARENT_UPDATE', 'NO_CODE_CHANGE', 'NO_CHANGE'}


def gh_json(*args):
  out = subprocess.run(['gh', *args], check=True, capture_output=True,
                       text=True).stdout
  return json.loads(out)


def fetch(url):
  with urllib.request.urlopen(url, timeout=60) as response:
    return response.read().decode()


def gerrit(path):
  # Gerrit prefixes JSON with `)]}'` against XSSI.
  return json.loads(fetch(GERRIT + path).split('\n', 1)[1])


_changes = {}


def change(number):
  """A CL with all its patchsets and the commit message of each."""
  if number not in _changes:
    _changes[number] = gerrit(f'/changes/{number}?o=ALL_REVISIONS'
                              '&o=ALL_COMMITS&o=MESSAGES')
  return _changes[number]


def patchsets(number):
  return {r['_number']: r for r in change(number)['revisions'].values()}


def main_info(sha):
  """The version and committer date of a Chromium revision."""
  commit = json.loads(fetch(f'{GITILES}/chromium/src/+/{sha}?format=JSON')
                      .split('\n', 1)[1])
  version = base64.b64decode(fetch(
      f'{GITILES}/chromium/src/+/{commit["commit"]}/chrome/VERSION'
      '?format=TEXT')).decode()
  parts = dict(line.split('=') for line in version.split())
  # Gitiles gives the time in UTC, without a zone.
  when = datetime.datetime.strptime(commit['committer']['time'].split(' +')[0],
                                    '%a %b %d %H:%M:%S %Y')
  return {'sha': commit['commit'],
          'version': '{MAJOR}.{MINOR}.{BUILD}.{PATCH}'.format(**parts),
          'date': when.strftime('%Y-%m-%d')}


# Parsing a release's notes.

_CL_LINE = re.compile(
    r'^- \[(\d+)\]\(https://chromium-review\.googlesource\.com/c/'
    r'(chromium/src|devtools/devtools-frontend)/\+/\d+\) ps(\d+): (.*)$', re.M)
_DEVTOOLS_TAIL = re.compile(
    r', uploaded with .* on the devtools-frontend revision Chromium pins, '
    r'\[[0-9a-f]+\]\([^)]*/\+/([0-9a-f]+)\)$')


def section(body, title):
  """The text of `## <title>…` up to the next `## ` heading, or ''."""
  match = re.search(rf'^## {re.escape(title)}.*?(?=^## |\Z)', body, re.M | re.S)
  return match.group(0) if match else ''


def parse_build(body):
  """What a release's notes say it was built from."""
  built = section(body, 'Built from')
  # The release fixups after the CLs are not CLs of their own.
  built = built.split('\nWith these fixes for the newer `main` on top')[0]
  main = re.search(r'Chromium `main` at \[[0-9a-f]+\]\(https://chromium\.'
                   r'googlesource\.com/chromium/src/\+/([0-9a-f]+)\)', built)
  cls, devtools_base = [], None
  for number, project, ps, label in _CL_LINE.findall(built):
    project = 'src' if project == 'chromium/src' else 'devtools'
    tail = _DEVTOOLS_TAIL.search(label)
    if tail:
      devtools_base = tail.group(1)
      label = label[:tail.start()]
    cls.append({'project': project, 'number': int(number), 'ps': int(ps),
                'label': label})
  version = re.search(r'developer build of Chromium ([\d.]+)', body)
  return {'main': main.group(1) if main else None,
          'version': version.group(1) if version else None,
          'cls': cls, 'devtools_base': devtools_base}


def releases(prefix=TAG_PREFIX):
  """The published releases whose tags start with `prefix`, newest first."""
  found = gh_json('release', 'list', '-R', GITHUB_REPO, '-L', '100',
                  '--json', 'tagName,publishedAt,isDraft')
  found = [r for r in found
           if r['tagName'].startswith(prefix) and not r['isDraft']]
  return sorted(found, key=lambda r: r['publishedAt'], reverse=True)


def release_body(tag):
  return gh_json('release', 'view', tag, '-R', GITHUB_REPO, '--json',
                 'body')['body']


def tag_date(tag):
  return re.search(r'(\d{4}-\d\d-\d\d)', tag).group(1)


# Writing.

def cl_link(cl):
  return (f'[{cl["number"]}]({GERRIT}/c/{PROJECTS[cl["project"]]}/+/'
          f'{cl["number"]})')


def linkify(text):
  """Links `WICG/cross-origin-storage@<sha>` and the like to the commit."""
  return re.sub(
      r'(?<!\[)\b([\w.-]+/[\w.-]+)@([0-9a-f]{7,40})\b(?!\])',
      lambda m: (f'[{m.group(1)}@{m.group(2)}](https://github.com/'
                 f'{m.group(1)}/commit/{m.group(2)})'), text)


def sentence(text):
  text = ' '.join(text.split())
  return text if text.endswith(('.', '!', '?')) else text + '.'


def subject(cl):
  return re.sub(r'^\[cos\]\s*', '', change(cl['number'])['subject'])


def paragraphs(number, ps):
  """The prose paragraphs of a patchset's commit message, unwrapped.

  Leaves out the subject and the trailers (`Bug:`, `Spec:`, `Change-Id:`).
  """
  message = patchsets(number)[ps]['commit']['message']
  kept = []
  for paragraph in message.split('\n\n')[1:]:
    lines = [line for line in paragraph.strip().splitlines()
             if not re.match(r'^[\w-]+: ', line)]
    # A trailer's value may wrap onto lines of its own.
    if lines and len(lines) < len(paragraph.strip().splitlines()):
      continue
    if lines:
      kept.append(sentence(' '.join(lines)))
  return kept


def abandon_reason(number):
  """What the owner wrote when abandoning a CL, for example that a CL of
  Rezvan's that landed replaces it, or ''."""
  for message in reversed(change(number).get('messages', [])):
    text = message.get('message', '')
    if text.startswith('Abandoned'):
      return sentence(text[len('Abandoned'):].strip()) if \
          text[len('Abandoned'):].strip() else ''
  return ''


def human_list(items):
  if len(items) <= 2:
    return ' and '.join(items)
  return ', '.join(items[:-1]) + ', and ' + items[-1]


def fixup_lines(cur):
  """A list item for each release fixup: a fix for a newer `main` that the
  release pipeline applies on top of a CL, and that is not on Gerrit."""
  lines = []
  for fixup in cur.get('fixups', []):
    cl = {'project': fixup['project'], 'number': fixup['number']}
    lines.append(f'- {cl_link(cl)} ps{fixup["ps"]}: {fixup["description"]}')
  return lines


def changes_since(prev, cur, prev_date):
  """The "Changes since <prev_date>" section, from two parsed builds."""
  key = lambda cl: (cl['project'], cl['number'])
  before = {key(cl): cl for cl in prev['cls']}
  after = {key(cl): cl for cl in cur['cls']}
  items, rebased, undescribed = [], [], []

  for cl in cur['cls']:
    old = before.get(key(cl))
    if old is None:
      text = '\n\n'.join(linkify(p) for p in paragraphs(cl['number'],
                                                           cl['ps']))
      items.append(f'**{subject(cl)}** ({cl_link(cl)}, new).\n\n{text}'
                   .rstrip())
      continue
    if old['ps'] == cl['ps']:
      continue
    newer = [ps for number, ps in sorted(patchsets(cl['number']).items())
             if old['ps'] < number <= cl['ps']]
    notes = [linkify(sentence(ps['description'])) for ps in newer
             if ps.get('description')]
    span = f'{cl_link(cl)} ps{old["ps"]} to ps{cl["ps"]}'
    if notes:
      label = cl['label'][:1].upper() + cl['label'][1:]
      items.append(f'**{label}** ({span}): {" ".join(notes)}')
    elif all(ps['kind'] in REBASE_KINDS for ps in newer):
      rebased.append(cl)
    else:
      # What the commit message says now that it did not say before.
      added = [p for p in paragraphs(cl['number'], cl['ps'])
               if p not in paragraphs(cl['number'], old['ps'])]
      if added:
        label = cl['label'][:1].upper() + cl['label'][1:]
        items.append(f'**{label}** ({span}): ' +
                     ' '.join(linkify(p) for p in added))
      else:
        undescribed.append(f'{span}, {cl["label"]}')

  landed, dropped = [], []
  for cl in prev['cls']:
    if key(cl) in after:
      continue
    if change(cl['number'])['status'] == 'MERGED':
      landed.append(f'{cl["label"]} ({cl_link(cl)})')
    else:
      reason = abandon_reason(cl['number'])
      dropped.append(f'{cl["label"]} ({cl_link(cl)})' +
                     (f': {linkify(reason)}' if reason else ''))

  lines = [f'## Changes since {prev_date}', '']
  main_moved = prev['main'] and cur['main'] and \
      not cur['main'].startswith(prev['main']) and \
      not prev['main'].startswith(cur['main'])
  if main_moved:
    info = main_info(cur['main'])
    newer = f'{cur["version"]}, Chromium `main` of {info["date"]}'
    if not (items or undescribed or landed or dropped or
            cur.get('fixups')):
      lines.append(f'The build is rebased onto Chromium {newer}. The changes are the '
                   f'same as in the {prev_date} build.')
      return '\n'.join(lines) + '\n'
    lines += [f'**Newer Chromium.** The build moves from Chromium '
              f'{prev["version"]} to {newer}.', '']
  for item in items:
    lines += [item, '']
  if landed:
    lines += [f'**Landed on `main`,** so this build has them as landed: '
              f'{human_list(landed)}.', '']
  if dropped:
    lines += ['**No longer in the build:**', '']
    lines += [f'- {item}' for item in dropped] + ['']
  if undescribed:
    lines += ['**Updated without a patchset description:**', '']
    lines += [f'- {line}' for line in undescribed] + ['']
  if cur.get('fixups'):
    lines += ['**Fixes for the newer `main`,** in this build only, until the '
              'CLs have them:', ''] + fixup_lines(cur) + ['']
  if rebased and not main_moved:
    lines += [f'Rebased only: {human_list([cl_link(cl) for cl in rebased])}.',
              '']
  if len(lines) == 2:
    lines += [f'Built from the same source as the {prev_date} build.', '']
  return '\n'.join(lines).rstrip() + '\n'


def built_from(cur, prev_body, sha256):
  """The "Built from" section, keeping the hand-written main paragraph."""
  old = section(prev_body, 'Built from')
  intro = re.search(r'^Chromium `main` at .*$', old, re.M).group(0)
  intro = re.sub(r'\[[0-9a-f]+\]\(https://chromium\.googlesource\.com/'
                 r'chromium/src/\+/[0-9a-f]+\)',
                 f'[{cur["main"][:8]}]({GITILES}/chromium/src/+/'
                 f'{cur["main"][:13]})', intro)
  lines = ['## Built from', '', intro, '']
  devtools = [cl for cl in cur['cls'] if cl['project'] == 'devtools']
  for cl in cur['cls']:
    line = f'- {cl_link(cl)} ps{cl["ps"]}: {cl["label"]}'
    if devtools and cl is devtools[0] and cur.get('devtools_base'):
      others = len(devtools) - 1
      what = {0: 'on', 1: 'with the one below on',
              2: 'with the two below on', 3: 'with the three below on'}.get(
                  others, f'with the {others} below on')
      base = cur['devtools_base']
      line += (f', uploaded {what} the devtools-frontend revision Chromium '
               f'pins, [{base[:8]}]({GITILES}/devtools/devtools-frontend/+/'
               f'{base[:10]})')
    lines.append(line)
  if cur.get('fixups'):
    lines += ['', 'With these fixes for the newer `main` on top, which are not '
              'on Gerrit:', ''] + fixup_lines(cur)
  umbrella = re.search(r'^Umbrella: .*$', old, re.M)
  if umbrella:
    lines += ['', umbrella.group(0)]
  lines += ['', f'`chromium-cos-macos-arm64.zip` sha256: `{sha256}`']
  return '\n'.join(lines) + '\n'


def linux_sentence(cur):
  """Links the newest Linux release, saying whether its source matches."""
  linux = releases(LINUX_PREFIX)
  if not linux:
    return ''
  tag = linux[0]['tagName']
  url = f'https://github.com/{GITHUB_REPO}/releases/tag/{tag}'
  theirs = parse_build(release_body(tag))
  same = theirs['main'] and cur['main'].startswith(theirs['main']) and \
      [(c['project'], c['number'], c['ps']) for c in theirs['cls']] == \
      [(c['project'], c['number'], c['ps']) for c in cur['cls']]
  if same:
    return (f'The Linux release [{tag}]({url}) is built from the same source '
            '(see [Built from](#built-from)).')
  return (f'The newest Linux release, [{tag}]({url}), is built from an '
          'earlier source.')


def write_notes(prev_tag, cur, date, wpt, sha256):
  """The notes of a new release, from the release `prev_tag` before it.

  `cur` is the parsed build (as `parse_build()` returns it, with labels
  filled in for new CLs), `wpt` has `commit`, `files`, and `subtests`.
  """
  prev_body = release_body(prev_tag)
  prev = parse_build(prev_body)
  prev_date = tag_date(prev_tag)
  labels = {(cl['project'], cl['number']): cl['label'] for cl in prev['cls']}
  for cl in cur['cls']:
    cl['label'] = cl.get('label') or labels.get(
        (cl['project'], cl['number'])) or (
            subject(cl)[:1].lower() + subject(cl)[1:])
  if cur.get('devtools_base') is None:
    cur['devtools_base'] = prev['devtools_base']

  body = prev_body.replace('\r\n', '\n')
  body = re.sub(r'(developer build of Chromium )[\d.]+',
                rf'\g<1>{cur["version"]}', body, count=1)
  # The sentence about the Linux release ends the second paragraph.
  linux = linux_sentence(cur)
  body = re.sub(r'(Apple silicon only\.)[^\n]*', lambda m: (
      m.group(1) + (' ' + linux if linux else '')), body, count=1)

  # The new "Changes since" goes before the old one, which gets an end date.
  first = re.search(r'^## Changes (since|from) ', body, re.M)
  new_changes = changes_since(prev, cur, prev_date)
  body = body[:first.start()] + new_changes + '\n' + body[first.start():]
  old_heading = re.compile(r'^## Changes since ([\d-]+)\n', re.M)
  headings = list(old_heading.finditer(body))
  if len(headings) > 1:
    second = headings[1]
    body = (body[:second.start()] +
            f'## Changes from {second.group(1)} to {prev_date}\n' +
            body[second.end():])

  blocked = wpt.get('blocked', 0)
  if blocked:
    passed = (f'the {wpt["subtests"] - blocked} subtests that chromedriver can '
              f'drive, of {wpt["subtests"]} in {wpt["files"]} test files, pass')
  else:
    passed = (f'all {wpt["files"]} test files and all {wpt["subtests"]} '
              'subtests pass')
  body = re.sub(
      r'^Tested on macOS against \[web-platform-tests/wpt#61811\]\([^)]*\) '
      r'at `[0-9a-f]+`: (?:all \d+ test files and all \d+ subtests pass|'
      r'the \d+ subtests that chromedriver can drive, of \d+ in \d+ test '
      r'files, pass)',
      f'Tested on macOS against [web-platform-tests/wpt#61811]({WPT_PR}) at '
      f'`{wpt["commit"][:7]}`: {passed}', body, count=1, flags=re.M)
  # The test files a run left out, said once.
  body = re.sub(r' This release was not tested against [^\n]*? which test '
                r'behavior the CLs do not have yet\.', '', body)
  excluded = wpt.get('excluded') or []
  if excluded:
    names = [f'`{path.split("/", 1)[-1]}`' for path in excluded]
    names = (' and '.join(names) if len(names) < 3 else
             ', '.join(names[:-1]) + ', and ' + names[-1])
    body = re.sub(
        r'(^Tested on macOS against \[web-platform-tests/wpt#61811\][^\n]*?'
        r'\.)(?= |$)',
        lambda m: m.group(1) + f' This release was not tested against '
        f'{names}, which test behavior the CLs do not have yet.',
        body, count=1, flags=re.M)
  # The tests that need WebDriver commands chromedriver lacks, said once.
  body = re.sub(r' The other \d+ subtests use WebDriver commands for '
                r'Cross-Origin Storage that chromedriver does not have yet\.',
                '', body)
  if blocked:
    body = re.sub(
        r'(^Tested on macOS against \[web-platform-tests/wpt#61811\][^\n]*?'
        r'\.)(?= |$)',
        lambda m: m.group(1) + f' The other {blocked} subtests use WebDriver '
        'commands for Cross-Origin Storage that chromedriver does not have '
        'yet.', body, count=1, flags=re.M)

  old_built = section(body, 'Built from')
  body = body.replace(old_built, built_from(cur, prev_body, sha256) + '\n')
  return body.rstrip() + '\n'


def replay(tag, full=False):
  """Regenerates the "Changes since" of a published release."""
  tags = [r['tagName'] for r in releases()]
  prev_tag = tags[tags.index(tag) + 1]
  cur_body, prev_body = release_body(tag), release_body(prev_tag)
  cur, prev = parse_build(cur_body), parse_build(prev_body)
  if full:
    wpt = re.search(r'at `([0-9a-f]+)`: all (\d+) test files and all (\d+) '
                    r'subtests', cur_body)
    sha = re.search(r'sha256: `([0-9a-f]+)`', cur_body).group(1)
    return write_notes(prev_tag, cur, tag_date(tag),
                       {'commit': wpt.group(1), 'files': wpt.group(2),
                        'subtests': wpt.group(3)}, sha)
  return changes_since(prev, cur, tag_date(prev_tag))


def main():
  parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
  parser.add_argument('--replay', metavar='TAG', required=True,
                      help='a published release to regenerate the notes of')
  parser.add_argument('--full', action='store_true',
                      help='print the whole notes, not only "Changes since"')
  args = parser.parse_args()
  sys.stdout.write(replay(args.replay, args.full))


if __name__ == '__main__':
  main()
