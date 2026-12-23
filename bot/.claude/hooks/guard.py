#!/usr/bin/env python3
"""PreToolUse allowlist for the Sidorovych bot.

Orca starts bot chats with --dangerously-skip-permissions, which makes the
`allow` list in settings.json meaningless. Deny rules and hooks still run, so
this hook is the real allowlist: anything not explicitly allowed is denied.
It also fires for subagent tool calls.

Exit 0 with no output = fall through (allowed). A JSON deny = blocked.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import sys
import time

HOME = os.path.expanduser("~")
BOT = os.path.join(HOME, ".orca/bots/sidorovych")
REVIEWS = os.path.join(BOT, "reviews") + "/"
RUNS = os.path.join(BOT, "runs") + "/"
ORCA_SUPPORT = os.path.join(HOME, "Library/Application Support/orca") + "/"
LOG = os.path.join(BOT, "logs", "guard.log")

# Readable trees. Secrets live outside all of them (~/.config/sidorovich), and
# Orca's own state (tokens, pairings) stays unreadable: only the attachment,
# scratch and linked-skill folders a chat needs are opened up.
READ_ROOTS = (
    BOT + "/",
    ORCA_SUPPORT + "agent-session-attachments/",
    ORCA_SUPPORT + "chat-scratch/",
    ORCA_SUPPORT + "bot-linked-skills/d1536b91-86c9-4827-8a47-5d70dcdb8f44/",
    # Claude Code saves a long tool output (a big `sidorovich plan`) here and
    # hands the chat the path. Only this bot's own sessions live under it.
    os.path.join(HOME, ".claude/projects/-Users-tuskotrush--orca-bots-sidorovych") + "/",
)
# Never readable, even inside a readable tree.
READ_DENY = (os.path.join(BOT, ".env"),)

ALWAYS_OK = {"Glob", "Grep", "Task", "Agent", "SubagentHandback", "TodoWrite", "Skill", "ToolSearch"}
SIDOROVICH_SUBCOMMANDS = {"event", "mute", "plan", "post", "roast", "outage", "cleanup"}
GIT_SUBCOMMANDS = {"diff", "show", "log", "blame", "status", "rev-parse", "ls-files",
                   "grep", "cat-file", "merge-base", "ls-tree"}
# Anything that lets one command become two, or write a file. Outside quotes
# all of these are operators; inside double quotes only the expansions are
# live; inside single quotes nothing is. Parentheses too: the Bash tool runs
# zsh here, where a glob qualifier like *(e:'cmd':) executes code.
UNQUOTED_META = set(";&|<>`()")
# The shell rewrites these into other arguments after the checks below run.
EXPAND_CHARS = set("*?[]{}")
# Flags that write a file, run a program or read outside the checkout. Prefixes,
# because git accepts abbreviated long options.
GIT_BAD_FLAGS = re.compile(
    r"^(-c|-O|--op|--out|--exec|--upload|--ext-|--textc|--no-ind|--con(?!text)|"
    r"--ignore-revs|--exclude-f|--pathspec-from)")
# Short flags that do the same, also inside a cluster such as `-nOsh`.
GIT_BAD_SHORT = {"grep": "Of", "blame": "S", "ls-files": "X"}
# Short flags whose value is the rest of the cluster.
GIT_VALUE_SHORT = {"grep": "eABCm", "blame": "CLM", "ls-files": "x"}

# Read-only file commands, only on absolute paths inside a checkout. Flags are
# allowlisted, not denylisted: `grep` here is ugrep, where -R and -S follow
# symlinks out of the checkout and --filter/--pager run other programs.
# Globs are refused outright (zsh would expand them after this check, e.g. onto
# a symlink the MR planted), so patterns must be quoted.
FILE_COMMANDS = {"grep", "cat", "head", "tail", "ls", "wc"}
GLOB_CHARS = set("*?[]{}~^#!")
FLAGS_BARE = {  # short flags that take no value, combinable as -rn
    "grep": set("rnilLcwxEFhHvosIq"), "cat": set("n"), "ls": set("la1hRFtS"),
    "wc": set("lwc"), "head": set(), "tail": set(),
}
FLAGS_VALUE = {  # flags that take a value, as `-A 3`, `-A3` or `--context=3`
    "grep": {"-e", "--regexp", "-m", "--max-count", "-A", "-B", "-C", "--after-context",
             "--before-context", "--context", "--include", "--exclude", "--exclude-dir"},
    "head": {"-n", "-c"}, "tail": {"-n", "-c"},
}
GREP_LONG = {"--line-number", "--ignore-case", "--files-with-matches", "--files-without-match",
             "--count", "--word-regexp", "--line-regexp", "--fixed-strings", "--extended-regexp",
             "--no-filename", "--with-filename", "--invert-match", "--only-matching",
             "--no-messages", "--recursive"}


def log(decision: str, tool: str, detail: str) -> None:
    try:
        os.makedirs(os.path.dirname(LOG), exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {decision} {tool} {detail[:300]}\n")
    except OSError:
        pass


def deny(tool: str, reason: str, detail: str = "") -> None:
    log("DENY", tool, f"{reason} | {detail}")
    json.dump({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": f"Sidorovich guard: {reason}",
    }}, sys.stdout)
    sys.exit(0)


def real(path: str) -> str:
    return os.path.realpath(os.path.expanduser(path or ""))


def under(path: str, roots) -> bool:
    p = real(path)
    return any(p == r.rstrip("/") or p.startswith(r) for r in roots)


def has_shell_operator(cmd: str) -> bool:
    """True when bash would see an operator or an expansion in `cmd`.

    A regex like "a|b" in quotes is one literal argument, so it is allowed;
    `$(`, `${` and backticks expand even inside double quotes, so they are not.
    """
    if "\n" in cmd or "\r" in cmd:
        return True
    quote = ""
    i = 0
    while i < len(cmd):
        c = cmd[i]
        nxt = cmd[i + 1] if i + 1 < len(cmd) else ""
        if quote == "'":
            if c == "'":
                quote = ""
        elif quote == '"':
            if c == "\\":
                i += 1
            elif c == '"':
                quote = ""
            elif c == "`" or (c == "$" and nxt in "({"):
                return True
        else:
            if c == "\\":
                i += 1
            elif c in "'\"":
                quote = c
            elif c in UNQUOTED_META or (c == "$" and nxt in "({"):
                return True
        i += 1
    return bool(quote)  # unbalanced quote: refuse rather than guess


def unquoted_chars(cmd: str) -> set:
    """Characters of `cmd` outside any quotes (has_shell_operator ran first)."""
    out, quote, i = set(), "", 0
    while i < len(cmd):
        c = cmd[i]
        if quote:
            if c == quote:
                quote = ""
            elif c == "\\" and quote == '"':
                i += 1
        elif c == "\\":
            i += 1
        elif c in "'\"":
            quote = c
        else:
            out.add(c)
        i += 1
    return out


def has_expansion(cmd: str) -> bool:
    """True for a `$` or backtick outside single quotes, or a bare leading ~ or =.

    This covers `$var` and `$'...'`; the latter would smuggle a banned flag past
    the checks, which only see `$--output=`. Escaped ones count too: in double
    quotes shlex keeps the backslash of `\\$` and the shell drops it, so the
    checks would see another path. zsh expands `~+` to $PWD and `=ls` to a path.
    """
    quote, i = "", 0
    while i < len(cmd):
        c = cmd[i]
        if quote == "'":
            if c == "'":
                quote = ""
        elif c == "\\" and cmd[i + 1:i + 2] not in ("$", "`"):
            i += 1
        elif c in "$`":
            return True
        elif not quote and c in "~=" and cmd[:i].rstrip("'\"")[-1:] in ("", " ", "\t"):
            return True  # a word start, also after empty quotes: ""~+
        elif quote:
            if c == quote:
                quote = ""
        elif c in "'\"":
            quote = c
        i += 1
    return False


def names_outside(args: list, base: str, roots) -> bool:
    """True when an argument names an existing file outside `roots`."""
    for arg in args:
        # The whole argument too: after `--`, git takes `--x/../f` as a path.
        flag_value = arg.partition("=")[2] if arg.startswith("-") else ""
        for value in filter(None, (arg, flag_value)):
            path = real(os.path.join(base, os.path.expanduser(value)))
            if os.path.exists(path) and (not under(path, roots) or path in READ_DENY):
                return True
    return False


def bad_git_flag(sub: str, arg: str) -> bool:
    if GIT_BAD_FLAGS.match(arg):
        return True
    if arg.startswith("-") and not arg.startswith("--"):
        for c in arg[1:]:
            if c in GIT_VALUE_SHORT.get(sub, ""):
                break
            if c in GIT_BAD_SHORT.get(sub, ""):
                return True
    return False


def check_git(argv: list) -> str | None:
    # Only a checkout's root: a subfolder the MR controls could pose as a repo
    # of its own, with a config that runs commands.
    if len(argv) < 4 or argv[1] != "-C" or os.path.dirname(real(argv[2])) != real(REVIEWS):
        return "git only as `git -C <bot>/reviews/<checkout> <read-only subcommand>`"
    sub, args = argv[3], argv[4:]
    if sub not in GIT_SUBCOMMANDS:
        return f"git {sub} is not read-only"
    if any(bad_git_flag(sub, a) for a in args):
        return "git flag not allowed"
    # `git diff <a> <b>` reads any two files when one is outside the repo.
    if sub == "diff" and names_outside(args, real(argv[2]), (REVIEWS, RUNS)):
        return "git diff only on files inside the checkout"
    return None


def check_file_command(cmd: str, argv: list) -> str | None:
    name = argv[0]
    usage = (f"{name} only on absolute paths inside {REVIEWS} or {RUNS}, with simple "
             "flags; quote patterns and globs (--include='*.py')")
    if unquoted_chars(cmd) & GLOB_CHARS:
        return usage
    if any(a.startswith("=") for a in argv):  # zsh: =name expands to a path
        return usage
    bare, valued = FLAGS_BARE[name], FLAGS_VALUE.get(name, set())
    positional, pattern_given, i = [], False, 1
    while i < len(argv):
        a = argv[i]
        if a == "--":
            positional += argv[i + 1:]
            break
        if a.startswith("--"):
            flag, eq, _ = a.partition("=")
            if flag in valued:
                if not eq:
                    i += 1
                pattern_given |= flag == "--regexp"
            elif not (name == "grep" and a in GREP_LONG):
                return f"{name} flag {a} not allowed. {usage}"
        elif a.startswith("-") and len(a) > 1:
            if a[:2] in valued:
                if len(a) == 2:
                    i += 1
                pattern_given |= a[:2] == "-e"
            elif name in ("head", "tail") and a[1:].isdigit():
                pass
            elif not set(a[1:]) <= bare:
                return f"{name} flag {a} not allowed. {usage}"
        else:
            positional.append(a)
        i += 1
    if name == "grep" and not pattern_given:
        positional = positional[1:]  # the first one is the pattern
    if not positional:
        return f"{name} needs an explicit path. {usage}"
    for p in positional:
        if not os.path.isabs(p) or not under(p, (REVIEWS, RUNS)):
            return usage
    return None


def check_bash(cmd: str) -> str | None:
    """Returns a denial reason, or None when the command is allowed."""
    if has_shell_operator(cmd):
        return "shell operators are not allowed"
    if has_expansion(cmd):
        return "`$` and backticks only inside single quotes; quote a leading ~ or ="
    if unquoted_chars(cmd) & EXPAND_CHARS:
        return "quote globs and braces, e.g. --include='*.py'"
    try:
        argv = shlex.split(cmd)
    except ValueError:
        return "unparseable command"
    if not argv:
        return "empty command"
    if argv[0] == "git":
        return check_git(argv)
    if argv[0] in FILE_COMMANDS:
        return check_file_command(cmd, argv)
    if argv[0] == "sidorovich":
        if len(argv) < 2 or argv[1] not in SIDOROVICH_SUBCOMMANDS:
            return "unknown sidorovich subcommand"
    elif argv[:3] not in (["orca", "bot", "memory"], ["orca", "bot", "reply"]):
        return f"command `{argv[0]}` is not on the allowlist"
    # Both send text out, so their file arguments stay inside the readable trees.
    if names_outside(argv[1:], BOT, READ_ROOTS):
        return "file arguments must stay inside the bot's readable trees"
    return None


def main() -> None:
    try:
        event = json.load(sys.stdin)
    except ValueError:
        deny("?", "hook got no input")
    tool = event.get("tool_name", "")
    inp = event.get("tool_input") or {}

    if tool in ALWAYS_OK:
        # Glob/Grep take an optional path; keep them inside readable trees.
        path = inp.get("path")
        if tool in ("Glob", "Grep") and path and not under(path, READ_ROOTS):
            deny(tool, "path outside the bot's readable trees", path)
        return
    if tool == "Read":
        path = inp.get("file_path", "")
        if not under(path, READ_ROOTS) or real(path) in READ_DENY:
            deny(tool, "path outside the bot's readable trees", path)
        return
    if tool in ("Write", "Edit", "MultiEdit"):
        path = inp.get("file_path", "")
        if not under(path, (RUNS,)):
            deny(tool, "writes are allowed only under runs/", path)
        return
    if tool == "Bash":
        reason = check_bash(inp.get("command", ""))
        if reason:
            deny(tool, reason, inp.get("command", ""))
        return
    deny(tool, "tool is not on the allowlist")


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as exc:  # fail closed: a crashing hook must not allow
        deny("?", f"guard crashed ({type(exc).__name__})")
