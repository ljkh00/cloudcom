#!/usr/bin/env python3
"""Consistency check for the CloudEats course. Needs only Python 3 and Git.

  python3 checks/check_course.py                      check the course
  python3 checks/check_course.py --app ../cloudeatsapp   also compare the app
  python3 checks/check_course.py --impact origin/main    also list the pages
                                                         a change may affect

Problems inside the course fail the check (exit code 1). Differences from the
app and the impact list are only reported.
"""
import argparse
import collections
import html
import json
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
IDENTIFIER = re.compile(
    r'/api/[a-z][\w/:-]*'                         # routes
    r'|\bcloudeats[-_][\w-]+'                     # containers, database, network
    r'|\b[a-z]+[_-]data\b'                        # volumes
    r'|\b[A-Z][A-Z0-9]+(?:_[A-Z0-9]+)+\b'         # environment variables
    r'|\b(?:backend|frontend|services)/[\w./-]*\w'  # file paths
    r'|\b(?:user|menu|order)-service\b|\bapi-gateway\b'
    r'|\b(?:node|mysql|mongo|redis):\d{1,2}(?!\d)[\w.-]*')  # images


def plain(s):
    return html.unescape(re.sub(r'<!--.*?-->|</?[a-zA-Z][^>]*>', '', s, flags=re.S))


def read(path):
    return path.read_text(encoding='utf-8')


def load_pages(root):
    return {p.relative_to(root).as_posix(): read(p) for p in sorted(root.glob('week*/*.html'))}


def code_blocks(pages):
    """(page, line, code) for every <pre>, in week order, lectures before labs."""
    out = []
    for name, s in pages.items():
        for m in re.finditer(r'<pre[^>]*>(.*?)</pre>', s, re.S):
            out.append((name, s.count('\n', 0, m.start()) + 1, plain(m[1])))
    return out


def load_app(root):
    out = {}
    for folder, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in ('.git', 'node_modules')]
        for f in files:
            if f != 'package-lock.json' and (f == 'Dockerfile' or f.endswith(('.js', '.json', '.yml', '.sql'))):
                p = Path(folder, f)
                out[p.relative_to(root).as_posix()] = read(p)
    return out


def wrong_versions(text, wanted):
    found = re.findall(r'\b(node|mysql|mongo|redis):(\d{1,2}(?!\d)[\w.\-]*)', text)
    found += re.findall(r'(actions/[\w-]+)@(v\d+)', text)
    return sorted({f'{n}:{v} (course uses {wanted[n]})' for n, v in found if n in wanted and v != wanted[n]})


def check_course(root, facts):
    pages = load_pages(root)
    blocks = code_blocks(pages)
    labs = [b for b in blocks if '/lab' in b[0]]
    lab_code = '\n'.join(t for _, _, t in labs)
    problems = collections.OrderedDict()

    def bad(rule, msg):
        problems.setdefault(rule, []).append(msg)

    for n, line, t in blocks:
        for w in wrong_versions(t, facts['versions']):
            bad('Different version', f'{n}:{line} {w}')

    # one project folder for all weeks
    folder = facts['project_folder']
    for n, line, t in blocks:
        for f in re.findall(r'~/(cloudeats[\w-]*)', t):
            if f != folder:
                bad('Wrong project folder', f'{n}:{line} uses ~/{f}, not ~/{folder}')

    # a container must be created by a lab before "docker exec" uses it
    made = set()
    for n, line, t in labs:
        made |= set(re.findall(r'(?:container_name:|--name)\s+([\w-]+)', t))
        made |= set(re.findall(r'name\s*=\s*"(cloudeats-[\w-]+)"', t))
        for c in re.findall(r'docker exec (?:-\w+ )*(cloudeats-[\w-]+)', t):
            if c not in made:
                bad('Container not created yet', f'{n}:{line} uses {c}')

    # an account must be registered before a lab logs in with it
    known = set(facts['accounts_that_should_fail_to_log_in'])
    for n, line, t in labs:
        for cmd in re.split(r'\n(?=\s*(?:curl|#))|;|&&', t.replace('\\\n', ' ')):
            mails = re.findall(r'[\w.]+@example\.com', cmd)
            if 'auth/register' in cmd or 'INSERT' in cmd:
                known.update(mails)
            elif 'auth/login' in cmd:
                for e in mails:
                    if e not in known:
                        bad('Login before register', f'{n}:{line} logs in as {e}')

    # menu categories in URLs must exist in the sample data
    cats = {c for _, _, t in labs if 'INTO menu_items' in t
            for c in re.findall(r"\(\s*(?:\d+,\s*)?'[^']+',\s*'(\w+)'", t)}
    for n, line, t in labs:
        for c in re.findall(r'menu/category/([A-Z]\w+)', t):
            if c not in cats:
                bad('Unknown menu category', f'{n}:{line} asks for {c}; sample data has {", ".join(sorted(cats))}')

    # from Week 7 on, every page uses the Lab 7.1 volume names
    volumes = facts['volumes_from_week07']
    for n, s in pages.items():
        if n >= 'week07':
            for v in volumes:
                old = v.replace('_', '-')
                hits = re.findall(r'(?<![\w-])' + old + r'(?![\w-])', plain(s))
                if hits and 'lab3_terraform' not in n:      # Terraform makes its own volume
                    bad('Wrong volume name', f'{n} says {old}, Lab 7.1 creates {v}')

    # links to pages and to places on a page
    ids = {n: set(re.findall(r'\bid="([^"]+)"', s)) for n, s in pages.items()}
    for n, s in pages.items():
        body = re.sub(r'<(pre|script|style)\b.*?</\1>', '', s, flags=re.S)
        for url, anchor in re.findall(r'<a\b[^>]*\bhref="([^"#?:]*)(?:\?[^"#]*)?(?:#([^"]*))?"', body):
            target = os.path.normpath(os.path.join(os.path.dirname(n), url)) if url else n
            if not (root / target).exists():
                bad('Broken link', f'{n} -> {url}')
            elif anchor and target in ids and anchor not in ids[target]:
                bad('Broken link', f'{n} -> {url}#{anchor}')

    index = read(root / 'lab_index.md')
    for n in pages:
        if n not in index:
            bad('Missing from lab_index.md', n)

    for n, line, t in labs:
        if t.lstrip().startswith('{') and '"name"' in t and '"dependencies"' in t:
            try:
                json.loads(t)
            except ValueError as e:
                bad('package.json is not valid JSON', f'{n}:{line} {e}')

    return problems, pages, blocks, lab_code


def check_app(app, lab_code, facts):
    problems = collections.OrderedDict()
    for n, t in app.items():
        for w in wrong_versions(t, facts['versions']):
            problems.setdefault('Different version', []).append(f'{n} {w}')
    app_code = '\n'.join(app.values())
    for x in facts['must_be_in_labs_and_app']:
        if (x in lab_code) != (x in app_code):
            problems.setdefault('Fix not copied across', []).append(
                f'{x} is only in the ' + ('labs' if x in lab_code else 'app'))
    return problems


def impact(root, base, blocks):
    """Names on lines the change removed or edited -> other pages that still use them."""
    diff = subprocess.run(['git', '-C', str(root), 'diff', '-U0', base, '--', 'week*/*.html'],
                          check=True, capture_output=True, text=True, encoding='utf-8').stdout
    page, gone, kept = None, collections.defaultdict(set), collections.defaultdict(set)
    for line in diff.splitlines():
        if line.startswith('--- '):
            page = line[6:] if line.startswith('--- a/') else None
        elif line.startswith('+++ '):
            continue
        elif page and line[:1] in '+-':
            (gone if line[0] == '-' else kept)[page].update(IDENTIFIER.findall(plain(line[1:])))
    users = collections.defaultdict(set)
    for n, _, t in blocks:
        for x in IDENTIFIER.findall(t):
            users[x].add(n)
    out = []
    for page in sorted(gone):
        for x in sorted(gone[page] - kept[page]):
            others = sorted(users[x] - {page})
            if others:
                out.append(f'{page} changed or removed `{x}`, still used in: {", ".join(others)}')
    return out


def section(title, problems):
    lines = [f'## {title}', '']
    for rule, msgs in problems.items():
        lines += [f'**{rule}**', ''] + [f'- {m}' for m in msgs] + ['']
    return lines if problems else lines + ['Nothing found.', '']


def main():
    ap = argparse.ArgumentParser(description='Consistency check for the CloudEats course')
    ap.add_argument('--root', type=Path, default=ROOT)
    ap.add_argument('--app', type=Path, help='folder with a copy of cloudeatsapp')
    ap.add_argument('--impact', metavar='BASE', help='compare with this commit or branch')
    a = ap.parse_args()
    facts = json.loads(read(Path(__file__).with_name('facts.json')))

    problems, pages, blocks, lab_code = check_course(a.root, facts)
    report = [f'Checked {len(pages)} pages and {len(blocks)} code blocks.', '']
    report += section('Problems in the course', problems)
    if a.app:
        report += section('Differences from the app (does not fail the check)',
                          check_app(load_app(a.app), lab_code, facts))
    if a.impact and set(a.impact) != {'0'}:      # all zeros = GitHub has no earlier commit
        hits = impact(a.root, a.impact, blocks)
        report += section('Other pages this change may affect (does not fail the check)',
                          {'Look at these': hits} if hits else {})
    text = '\n'.join(report)
    print(text)
    if os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as f:
            f.write(text + '\n')
    return 1 if problems else 0


if __name__ == '__main__':
    sys.exit(main())
