"""The bot's PreToolUse guard: what a review chat may run."""
import importlib.util
import os
from pathlib import Path

import pytest

GUARD = Path(__file__).resolve().parent.parent / "bot" / ".claude" / "hooks" / "guard.py"


@pytest.fixture()
def guard(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("sidorovich_guard", GUARD)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    reviews = tmp_path / "bot" / "reviews"
    co = reviews / "93-1-abc1234"
    (co / "src").mkdir(parents=True)
    (co / "src" / "a.js").write_text("const a = 1;\n")
    secret = tmp_path / "secret.env"
    secret.write_text("GITLAB_TOKEN=x\n")
    (co / "planted.txt").symlink_to(secret)        # an MR can add this
    (co / "planted_dir").symlink_to(tmp_path)
    monkeypatch.setattr(mod, "REVIEWS", os.path.realpath(reviews) + "/")
    runs = tmp_path / "bot" / "runs" / "93-1-abc1234-x"
    runs.mkdir(parents=True)
    monkeypatch.setattr(mod, "RUNS", os.path.realpath(runs.parent) + "/")
    mod.run = os.path.realpath(runs)
    mod.co = os.path.realpath(co)
    return mod


def allowed(guard, cmd):
    return guard.check_bash(cmd.replace("CO", guard.co).replace("RUN", guard.run)) is None


@pytest.mark.parametrize("cmd", [
    "grep -rn 'resolvePage' CO",
    "grep -rn -E 'a|b(c)' CO/src",
    "grep -rn --include='*.js' -A 3 'x' CO",
    "grep -e 'x' -e 'y' CO/src/a.js",
    "grep -rnw -m5 --context=2 foo CO/src",
    "cat CO/src/a.js",
    "cat -n CO/src/a.js",
    "head -n 40 CO/src/a.js",
    "tail -20 CO/src/a.js",
    "ls -la CO/src",
    "ls -la RUN",
    "wc -l CO/src/a.js",
    "git -C CO grep -n 'x|y' HEAD --",
    "sidorovich plan 93 1",
    "git -C CO diff abc123..def456",
    "git -C CO log --oneline -5 HEAD~2",
    "git -C CO grep -n --extended-regexp -e 'a|b'",
    r"grep -rn -E '\$queryRaw|end$' CO/src --include='*.ts'",   # `$` in single quotes
    "cat 'CO/app/(app)/page.tsx'",
    "sidorovich post 93 1 RUN/findings.json",
])
def test_allows_reading_a_checkout(guard, cmd):
    assert allowed(guard, cmd)


@pytest.mark.parametrize("cmd", [
    "cat CO/planted.txt",                     # symlink out of the checkout
    "cat CO/planted_dir/secret.env",
    "grep -R x CO",                           # ugrep -R follows symlinks
    "grep -rS x CO",
    "grep -r --filter='js:sh -c id' x CO",    # ugrep runs a program
    "grep -r --pager=less x CO",
    "grep -f /etc/passwd CO",
    "grep -r x",                              # no path: would search cwd
    "grep x",
    "cat CO/src/*.js",                        # zsh expands after the check
    "cat CO/plant*",
    "ls CO/**",
    "cat $HOME/.config/sidorovich/.env",
    "cat ~/.config/sidorovich/.env",
    "cat CO/../../../secret.env",
    "cat src/a.js",                           # relative
    "cat /etc/passwd",
    "ls -L CO",
    "tail -f CO/src/a.js",
    "head --bytes=1 /etc/passwd",
    "cat CO/src/a.js; id",
    "grep 'x' CO | sh",
    "find CO -name x",
    "/bin/cat CO/src/a.js",
    "git -C CO grep -Osh x",                  # -O runs a program
    "git -C CO grep -nOsh x",
    "git -C CO grep --open-files-in-pager=sh x",
    "git -C CO diff /dev/null /etc/hosts",    # reads files outside the repo
    "git -C CO diff --no-index a b",
    "git -C CO blame --contents=/etc/hosts a.py",
    "git -C CO log $'--output=/tmp/x'",       # the shell unwraps the flag
    "git -C CO log {--output=/tmp/x,HEAD}",
    "git -C CO/sub status",                   # a planted repo in a subfolder
    "sidorovich roast 1 2 /etc/hosts",        # would post the file
    "orca bot reply --file /etc/hosts",
    "grep -rn x CO --include=*.py",
    'cat "$HOME/.ssh/id_rsa"',
])
def test_refuses_anything_else(guard, cmd):
    assert not allowed(guard, cmd)


def test_reads_its_own_saved_tool_output_but_not_other_sessions(guard):
    home = os.path.expanduser("~")
    own = f"{home}/.claude/projects/-Users-tuskotrush--orca-bots-sidorovych/s1/tool-results/b1.txt"
    other = f"{home}/.claude/projects/-Users-tuskotrush-Dev-ai-code-reviewer/s1/tool-results/b1.txt"
    assert guard.under(own, guard.READ_ROOTS)
    assert not guard.under(other, guard.READ_ROOTS)
