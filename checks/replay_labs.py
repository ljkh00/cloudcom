#!/usr/bin/env python3
"""Does the labs the way a student does: Weeks 1 to 9 in order, in one project folder.

  python3 checks/replay_labs.py --list           check that every code block has a tag
  python3 checks/replay_labs.py                  run everything (needs Docker, Node, Git)
  python3 checks/replay_labs.py --until week04   stop after Week 4

It uses a temporary home folder and a pretend GitHub, but the real Docker on this
machine. It removes containers named cloudeats-* and the cloudeats-app volumes,
so do not run it on a machine where you keep CloudEats data.

The tags are explained in checks/README.md.
"""
import argparse
import html
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

from check_course import ROOT, load_pages, plain

PROJECT = 'cloudeats-app'
KEYS = {'do', 'skip', 'files', 'edit', 'in', 'pre', 'expect', 'fails', 'until', 'for', 'wait', 'needs', 'same_as'}
ACTIONS = {'bash', 'shell', 'mysql', 'redis', 'mongosh', 'write', 'append', 'edit', 'compare'}
SHELLS = {
    'mysql': 'docker exec -i cloudeats-db mysql --table -u cloudeats_user -pcloudeats_password cloudeats_db',
    'redis': 'docker exec -i cloudeats-redis redis-cli',
    'mongosh': 'docker exec -i cloudeats-mongo mongosh --quiet cloudeats_db',
}
ERRORS = re.compile(r'^ERROR \d+ |command not found|No such file or directory|SyntaxError|^\(error\)'
                    r'|MongoServerError|Error response from daemon', re.M)

# What a student does by hand, or what GitHub does for them.
HELPERS = r'''
set -E
docker() {
  if [ "$1" = exec ] && [ "$2" = -it ]; then shift 2; command docker exec -i "$@"; return; fi
  if [ "$1 $2 $3" = "compose logs -f" ]; then shift 3; command docker compose logs "$@"; return; fi
  command docker "$@" || return
  # nobody types the next command in the same second
  case "$1 $2 $3" in "compose up "*|"compose start "*|"compose down "*) sleep 4;; esac
}
code() { :; }
nano() { :; }
watch() { while [ "$1" = -n ]; do shift 2; done; "$@"; }
type tree >/dev/null 2>&1 || tree() { find "$@"; }
terraform() {
  case "$1" in apply|destroy) local c=$1; shift; command terraform "$c" -auto-approve "$@";; *) command terraform "$@";; esac
}
# Press "Merge pull request" on GitHub
github_merge() {
  rm -rf "$HOME/.merge" && git clone -q "$FAKE_GITHUB" "$HOME/.merge" &&
  git -C "$HOME/.merge" -c user.name=GitHub -c user.email=noreply@github.com merge -q --no-ff "origin/$1" -m "Merge pull request: $1" &&
  git -C "$HOME/.merge" push -q origin HEAD:main
}
# Run the deploy job of ci.yml, as the self-hosted runner would
deploy_job() {
  python3 - "$HOME/cloudeats-app/.github/workflows/ci.yml" > "$HOME/.deploy.sh" <<'PY'
import re, sys, textwrap
s = open(sys.argv[1], encoding='utf-8').read()
job = s[s.index('runs-on: self-hosted'):]
body = job[re.search(r'run: \|\n', job).end():]
print(textwrap.dedent(re.match(r'(?:          .*\n|\s*\n)*', body + '\n')[0]))
PY
  bash "$HOME/.deploy.sh"
}
'''


def tagged_blocks(pages):
    """[(page, line, code, tag or None)] for every lab code block."""
    out = []
    for name, s in pages.items():
        if '/lab' not in name:
            continue
        for m in re.finditer(r'<pre([^>]*)>(.*?)</pre>', s, re.S):
            t = re.search(r"data-replay='([^']*)'", m[1])
            out.append((name, s.count('\n', 0, m.start()) + 1, plain(m[2]), html.unescape(t[1]) if t else None))
    return out


def check_tags(blocks):
    bad = []
    for page, line, _, raw in blocks:
        if raw is None:
            bad.append(f'{page}:{line} has no data-replay tag')
            continue
        try:
            tag = json.loads(raw)
        except ValueError as e:
            bad.append(f'{page}:{line} tag is not valid JSON: {e}')
            continue
        if set(tag) - KEYS or ('skip' in tag) == ('do' in tag) or tag.get('do', 'bash') not in ACTIONS:
            bad.append(f'{page}:{line} tag is wrong: {raw}')
    return bad


class Failed(Exception):
    pass


def find_line(lines, pattern, nth, start=0):
    hits = [i for i in range(start, len(lines)) if re.search(pattern, lines[i])]
    if not hits:
        raise Failed(f'no line matches {pattern!r}')
    if nth is None and len(hits) > 1:
        raise Failed(f'{len(hits)} lines match {pattern!r}')
    return hits[(nth or 1) - 1]


def edit_file(path, code, edits):
    for e in edits if isinstance(edits, list) else [edits]:
        new = code.split('\n')
        if 'lines' in e:
            a, _, b = str(e['lines']).partition('-')
            new = new[int(a) - 1:int(b or a)]
        if 'suffix' in e:
            new[-1] += e['suffix']
        lines = path.read_text(encoding='utf-8').split('\n')
        where = next(k for k in ('after', 'before', 'replace') if k in e)
        i = find_line(lines, e[where], e.get('nth'))
        if where == 'replace':
            j = find_line(lines, e['until'], 1, i) if 'until' in e else i
            lines[i:j + 1] = new
        else:
            i += (where == 'after') + e.get('shift', 0)
            lines[i:i] = new
        path.write_text('\n'.join(lines), encoding='utf-8')


class Terminal:
    """One Bash window: variables and the current folder carry over between blocks."""

    def __init__(self, home, env):
        self.home, self.env, self.n = home, env, 0
        self.p = subprocess.Popen(['bash', '--noprofile', '--norc'], stdin=subprocess.PIPE, text=True,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  cwd=home / PROJECT if (home / PROJECT).exists() else home,
                                  env=env, start_new_session=True)
        (home / '.helpers.sh').write_text(HELPERS)
        self.p.stdin.write('source ~/.helpers.sh\n')

    def run(self, script, limit=900):
        self.n += 1
        base = self.home / f'.block{self.n}'
        src, out, err, done = (Path(f'{base}.{x}') for x in ('sh', 'out', 'err', 'done'))
        for f in (out, err, done):          # a new terminal starts counting again
            f.unlink(missing_ok=True)
        src.write_text(script + '\n', encoding='utf-8')
        err.write_text('')
        self.p.stdin.write(f"trap 'echo \"$BASH_COMMAND\" >> {err}' ERR\n"
                           f'source {src} </dev/null >{out} 2>&1\ntrap - ERR\ntouch {done}\n')
        self.p.stdin.flush()
        end = time.time() + limit
        while not done.exists():
            if self.p.poll() is not None:
                raise Failed('the terminal closed')
            if time.time() > end:
                self.close()
                raise Failed(f'still running after {limit} seconds\n' + tail(out))
            time.sleep(0.1)
        failed = [x for x in err.read_text().split('\n') if x and x != 'return' and not x.startswith('source ')]
        return re.sub(r'\x1b\[[0-9;]*m', '', out.read_text(errors='replace')), '\n'.join(failed) or err.read_text().strip()

    def run_until(self, script, text, limit):
        """For commands that never end, such as a web server."""
        cwd, _ = self.run('pwd')
        src, out = self.home / '.endless.sh', self.home / '.endless.out'
        src.write_text('source ~/.helpers.sh\n' + script, encoding='utf-8')
        with open(out, 'w') as f:
            p = subprocess.Popen(['bash', str(src)], cwd=cwd.strip(), env=self.env, stdin=subprocess.DEVNULL,
                                 stdout=f, stderr=subprocess.STDOUT, start_new_session=True)
        end = time.time() + limit
        while time.time() < end and p.poll() is None and not (text and text in out.read_text(errors='replace')):
            time.sleep(0.2)
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        p.wait()
        got = out.read_text(errors='replace')
        if text and text not in got:
            raise Failed(f'never printed {text!r}\n{got[-2000:]}')
        return got

    def close(self):
        try:
            os.killpg(self.p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        self.p.wait()


def tail(path):
    return path.read_text(errors='replace')[-2000:]


def typed_into_shell(code):
    """'docker exec -it ... redis-cli' followed by what is typed at its prompt."""
    lines = [x for x in code.split('\n') if x.strip() and not x.lstrip().startswith('#')]
    i = 0
    while lines[i].endswith('\\'):
        i += 1
    return '\n'.join(lines[:i + 1]), '\n'.join(lines[i + 1:])


def heredoc(command, text):
    return f"{command} <<'REPLAY_END'\n{text}\nREPLAY_END"


def no_comments(text):
    return '\n'.join(x for x in (re.sub(r'(^|\s+)#\s.*$', '', y) for y in text.split('\n')) if x.strip())


def wait_for(url, limit=120):
    end = time.time() + limit
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    while True:
        try:
            return opener.open(url, timeout=3).close()
        except OSError as e:
            if getattr(e, 'code', 500) < 500:      # it answered; the block itself shows what is wrong
                return
            if time.time() > end:
                raise Failed(f'{url} did not answer within {limit} seconds: {e}')
            time.sleep(1)


def do_block(term, project, root, code, tag):
    do = tag['do']
    if 'pre' in tag:
        out, err = term.run(tag['pre'])
        if err:
            raise Failed(f'preparation failed at: {err}\n{out[-2000:]}')
    if 'wait' in tag:
        wait_for(tag['wait'])
    if do in ('write', 'append', 'edit'):
        for name in tag['files']:
            path = project / name
            if do == 'edit':
                edit_file(path, code, tag['edit'])
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                with open(path, 'w' if do == 'write' else 'a', encoding='utf-8') as f:
                    f.write(('\n' if do == 'append' else '') + code + '\n')
        return ''
    if do == 'compare':
        def resolved(path):
            return subprocess.run(['docker', 'compose', '--project-directory', str(project), '-f', str(path),
                                   'config', '--format', 'json'], check=True, capture_output=True, text=True).stdout
        if json.loads(resolved(project / 'docker-compose.yml')) != json.loads(resolved(root / tag['same_as'])):
            raise Failed(f'docker-compose.yml does not match {tag["same_as"]}')
        return ''

    if do == 'bash':
        script = code
    elif do == 'shell':
        command, text = typed_into_shell(code)
        script = heredoc(command, no_comments(text) if 'redis-cli' in command else text)
    else:
        script = heredoc(SHELLS[do], no_comments(code) if do == 'redis' else code)
    if 'in' in tag:
        script = f'cd ~/{PROJECT}/{tag["in"]}\n{script}'
    if 'until' in tag or 'for' in tag:
        out, err = term.run_until(script, tag.get('until'), tag.get('for', 180)), ''
    else:
        out, err = term.run(script)
    missing = [x for x in tag.get('expect', []) if x not in out]
    if missing:
        raise Failed(f'expected to see {missing}\n--- output ---\n{out[-3000:]}')
    if not tag.get('fails'):
        if err:
            raise Failed(f'this command failed: {err}\n--- output ---\n{out[-3000:]}')
        if ERRORS.search(out):
            raise Failed(f'the output shows an error\n--- output ---\n{out[-3000:]}')
    return out


def clean_docker():
    script = ('docker rm -f $(docker ps -aq --filter name=cloudeats- --filter name=^menu$ --filter name=^redis$ '
              '--filter name=^tester$ --filter name=^outsider$) 2>/dev/null;'
              f'docker volume rm $(docker volume ls -q --filter name={PROJECT}_ --filter name=cloudeats-tf) 2>/dev/null;'
              f'docker network rm {PROJECT}_cloudeats-network {PROJECT}_default cloudeats-net isolated-net 2>/dev/null; true')
    subprocess.run(['bash', '-c', script], stdout=subprocess.DEVNULL)


def replay(blocks, root, until, keep_going, verbose):
    home = Path(tempfile.mkdtemp(prefix='cloudeats-replay-'))
    fake = home / 'github.git'
    subprocess.run(['git', 'init', '-q', '--bare', '-b', 'main', str(fake)], check=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_') and k != 'NODE_ENV'}
    env.update(HOME=str(home), FAKE_GITHUB=str(fake), PYTHONUNBUFFERED='1', GIT_EDITOR='true', PAGER='cat',
               COMPOSE_PROGRESS='plain', CHECKPOINT_DISABLE='1')
    (home / '.gitconfig').write_text('[init]\n\tdefaultBranch = main\n[pull]\n\trebase = false\n'
                                     f'[url "file://{fake}"]\n\tinsteadOf = https://github.com/YOUR-USERNAME/cloudeats-app.git\n')
    clean_docker()
    failures, ran, skipped, lab, term, broken = [], 0, 0, None, None, False
    try:
        for page, line, code, raw in blocks:
            if until and page.split('/')[0] > until:
                break
            tag = json.loads(raw)
            if page != lab:
                if term:
                    term.close()
                lab, term = page, Terminal(home, env)
                print(f'\n{page}', flush=True)
            missing = [t for t in tag.get('needs', []) if subprocess.run(['which', t], capture_output=True).returncode]
            if 'skip' in tag or missing:
                skipped += 1
                if missing:
                    print(f'  skip  line {line}: {", ".join(missing)} is not installed')
                continue
            t0 = time.time()
            try:
                out = do_block(term, home / PROJECT, root, code, tag)
                ran += 1
                print(f'  ok    line {line}  {tag["do"]}  {time.time() - t0:.0f}s', flush=True)
                if verbose and out:
                    print(re.sub('^', '        | ', out[-1500:].rstrip(), flags=re.M))
            except (Failed, subprocess.CalledProcessError, OSError) as e:
                msg = str(e) + (f'\n{e.stderr}' if getattr(e, 'stderr', None) else '')
                failures.append((page, line, code, msg))
                print(f'  FAIL  line {line}  {tag["do"]}\n' + re.sub('^', '        ', msg, flags=re.M), flush=True)
                if os.environ.get('GITHUB_ACTIONS'):
                    print(f'::error file={page},line={line}::' + msg.replace('%', '%25').replace('\n', '%0A')[:3000])
                if not keep_going:
                    broken = True
                    break
                if term.p.poll() is not None:
                    term = Terminal(home, env)
    finally:
        if term:
            term.close()
        if failures:
            subprocess.run('docker ps -a --filter name=cloudeats-; for c in $(docker ps -aq --filter name=cloudeats-); '
                           'do echo "== $(docker inspect -f {{.Name}} $c)"; docker logs --tail 15 $c 2>&1; done',
                           shell=True)
        clean_docker()
        if failures:
            print(f'The project folder is still in {home}')
        else:
            shutil.rmtree(home, ignore_errors=True)
    summary = f'{ran} blocks passed, {len(failures)} failed, {skipped} skipped.'
    if broken:
        summary += ' Stopped at the first failure, because later labs build on it.'
    print('\n' + summary)
    if os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as f:
            f.write(f'## Lab replay\n\n{summary}\n\n')
            for page, line, code, msg in failures:
                f.write(f'**{page}, line {line}**\n\n~~~\n{code[:1500]}\n~~~\n\n~~~\n{msg[-3000:]}\n~~~\n\n')
    return 1 if failures else 0


def main():
    ap = argparse.ArgumentParser(description='Run the lab code, week by week')
    ap.add_argument('--root', type=Path, default=ROOT)
    ap.add_argument('--list', action='store_true', help='only check the tags')
    ap.add_argument('--until', metavar='weekNN', help='stop after this week')
    ap.add_argument('--keep-going', action='store_true', help='do not stop at the first failure')
    ap.add_argument('--verbose', action='store_true', help='show the output of every block')
    a = ap.parse_args()
    blocks = tagged_blocks(load_pages(a.root))
    bad = check_tags(blocks)
    if bad:
        print('\n'.join(bad))
        return 1
    if a.list:
        skips = [json.loads(r).get('skip') for *_, r in blocks]
        print(f'{len(blocks)} lab code blocks, all tagged: {len(blocks) - sum(map(bool, skips))} run, {sum(map(bool, skips))} skipped.')
        return 0
    return replay(blocks, a.root, a.until, a.keep_going, a.verbose)


if __name__ == '__main__':
    sys.exit(main())
