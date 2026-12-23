"""A read-only checkout of an MR head for the Orca bot's reviewer.

One bare mirror per project under <state>/repos, one detached worktree per
review under <state>/reviews. The token reaches git through GIT_CONFIG_*
environment variables: never in argv (visible in `ps`) and never in a config
file the agent could read.
"""

import base64
import logging
import os
import re
import shutil
import subprocess

from reviewer import config

# Files that would steer an agent reading the checkout. The run's working
# directory is the bot folder, so project settings would not load anyway;
# nested CLAUDE.md files are still picked up as context next to files read.
AGENT_FILES = {"CLAUDE.md", "CLAUDE.local.md", "AGENTS.md", ".mcp.json"}
AGENT_DIRS = {".claude"}
SAFE_PART = re.compile(r"[^A-Za-z0-9._-]+")
GIT_TIMEOUT_S = 600


class CheckoutError(RuntimeError):
    pass


def repos_dir() -> str:
    return os.path.join(config.STATE_DIR, "repos")


def reviews_dir() -> str:
    return os.path.join(config.STATE_DIR, "reviews")


def _safe(text: str) -> str:
    return SAFE_PART.sub("_", str(text)).strip("._") or "_"


def mirror_path(path_with_namespace: str) -> str:
    parts = [_safe(p) for p in path_with_namespace.split("/") if p]
    return os.path.join(repos_dir(), *parts) + ".git"


def worktree_prefix(project_id: int, mr_iid: int) -> str:
    return f"{int(project_id)}-{int(mr_iid)}-"


def _auth_env() -> dict:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    # Never let a repo's own hooks or config reach the host.
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    token = config.GITLAB_TOKEN or ""
    if token:
        user = config.SIDOROVICH_BOT_USERNAME or "oauth2"
        basic = base64.b64encode(f"{user}:{token}".encode()).decode()
        env["GIT_CONFIG_COUNT"] = "1"
        env["GIT_CONFIG_KEY_0"] = "http.extraHeader"
        env["GIT_CONFIG_VALUE_0"] = f"Authorization: Basic {basic}"
    return env


def _git(*args: str, cwd: "str | None" = None, auth: bool = False) -> str:
    cmd = ["git", *args]
    try:
        done = subprocess.run(
            cmd, cwd=cwd, env=_auth_env() if auth else None,
            capture_output=True, text=True, timeout=GIT_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired as exc:
        raise CheckoutError(f"git {args[0]} timed out") from exc
    if done.returncode != 0:
        # stderr can echo the remote URL but never the header.
        raise CheckoutError(f"git {args[0]} failed: {done.stderr.strip()[:300]}")
    return done.stdout


def _has_commit(mirror: str, sha: str) -> bool:
    try:
        _git("-C", mirror, "cat-file", "-e", f"{sha}^{{commit}}")
        return True
    except CheckoutError:
        return False


def prepare(project_id: int, mr_iid: int, path_with_namespace: str,
            remote_url: str, target_branch: str, base_sha: str,
            head_sha: str) -> str:
    """Returns the path of a fresh worktree at head_sha."""
    if not re.fullmatch(r"[0-9a-f]{7,64}", head_sha or ""):
        raise CheckoutError(f"bad head sha {head_sha!r}")
    gitlab = (config.GITLAB_URL or "").rstrip("/") + "/"
    if not (remote_url or "").startswith(gitlab):
        # The token goes with the fetch, so it may only go to our GitLab.
        raise CheckoutError(f"remote {remote_url!r} is not on {gitlab}")
    mirror = mirror_path(path_with_namespace)
    if not os.path.isdir(mirror):
        os.makedirs(os.path.dirname(mirror), exist_ok=True)
        _git("init", "--bare", "--quiet", mirror)
    _git(
        "-C", mirror, "fetch", "--quiet", "--no-tags", "--force", remote_url,
        f"+refs/merge-requests/{int(mr_iid)}/head:refs/mr/{int(mr_iid)}",
        f"+refs/heads/{target_branch}:refs/heads/{target_branch}",
        auth=True,
    )
    for sha in (head_sha, base_sha):
        if sha and not _has_commit(mirror, sha):
            raise CheckoutError(f"commit {sha} not in the fetched refs")

    os.makedirs(reviews_dir(), exist_ok=True)
    path = os.path.join(
        reviews_dir(), worktree_prefix(project_id, mr_iid) + head_sha[:7],
    )
    if os.path.exists(path):
        remove_worktree(mirror, path)
    _git("-C", mirror, "worktree", "add", "--detach", "--quiet", path, head_sha)
    strip_agent_files(path)
    return path


def strip_agent_files(root: str) -> list[str]:
    removed = []
    for dirpath, dirnames, filenames in os.walk(root):
        if ".git" in dirnames:
            dirnames.remove(".git")
        for d in list(dirnames):
            if d in AGENT_DIRS:
                shutil.rmtree(os.path.join(dirpath, d), ignore_errors=True)
                dirnames.remove(d)
                removed.append(os.path.join(dirpath, d))
        for f in filenames:
            if f in AGENT_FILES:
                os.remove(os.path.join(dirpath, f))
                removed.append(os.path.join(dirpath, f))
    return removed


def remove_worktree(mirror: str, path: str) -> None:
    try:
        _git("-C", mirror, "worktree", "remove", "--force", path)
    except CheckoutError as exc:
        logging.warning("worktree remove failed (%s); deleting the folder", exc)
        shutil.rmtree(path, ignore_errors=True)
        try:
            _git("-C", mirror, "worktree", "prune")
        except CheckoutError:
            pass


def _mirror_of(worktree: str) -> str:
    """The bare mirror a worktree belongs to, read from its .git file."""
    try:
        with open(os.path.join(worktree, ".git"), encoding="utf-8") as fh:
            gitdir = fh.read().strip().removeprefix("gitdir:").strip()
    except OSError:
        return ""
    mirror, sep, _ = gitdir.partition(os.sep + "worktrees" + os.sep)
    return mirror if sep and os.path.isdir(mirror) else ""


def cleanup(project_id: int, mr_iid: int) -> list[str]:
    """Removes every worktree of this MR. Safe to call twice."""
    root = reviews_dir()
    if not os.path.isdir(root):
        return []
    prefix = worktree_prefix(project_id, mr_iid)
    removed = []
    for name in sorted(os.listdir(root)):
        if not name.startswith(prefix):
            continue
        path = os.path.join(root, name)
        mirror = _mirror_of(path)
        if mirror:
            remove_worktree(mirror, path)
        else:
            shutil.rmtree(path, ignore_errors=True)
        removed.append(path)
    return removed
