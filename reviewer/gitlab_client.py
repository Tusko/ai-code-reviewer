import hashlib
import logging
from typing import Sequence

import gitlab

from reviewer import config
from reviewer.diff_parser import FileDiff, Hunk, file_diff_from_change

_client = None
_bot_username = None
# What a dry run would have written, in order. Read by the CLI.
DRY_POSTS: list[dict] = []


class _DryNote:
    """Stands in for a note a dry run created."""

    def __init__(self, body: str) -> None:
        self.id = -(len(DRY_POSTS) + 1)
        self.body = body

    def save(self) -> None:
        pass


def _dry(kind: str, **fields) -> None:
    DRY_POSTS.append({"kind": kind, **fields})
    logging.info("DRY RUN: would %s %s", kind,
                 {k: v for k, v in fields.items() if k != "body"})


def get_client():
    global _client
    if _client is None and config.GITLAB_TOKEN:
        _client = gitlab.Gitlab(config.GITLAB_URL, private_token=config.GITLAB_TOKEN)
    if _client is None:
        logging.warning("GITLAB_TOKEN not provided; GitLab calls will fail")
    return _client


def bot_username() -> str:
    """Returns the username GITLAB_TOKEN authenticates as, or "" if unknown.

    Callers must read "" as *unknown*, never as *not the bot*: GitLab fires a
    Note Hook for the bot's own comments, and Sidorovich's budget note tells
    the human to type /review. Acting on a comment we cannot attribute would
    let the bot clear its own mute and start the flood over.
    """
    global _bot_username
    if config.SIDOROVICH_BOT_USERNAME:
        return config.SIDOROVICH_BOT_USERNAME
    if _bot_username is None:
        client = get_client()
        if client is not None:
            try:
                client.auth()
                _bot_username = getattr(client.user, "username", "") or None
            except Exception as exc:
                # Left as None on purpose, so the next webhook tries again.
                logging.error("Could not resolve the bot's own username: %s", exc)
    return _bot_username or ""


def fetch_mr(project_id: int, mr_iid: int):
    client = get_client()
    project = client.projects.get(project_id)
    return project, project.mergerequests.get(mr_iid)


def fetch_file_diffs(mr) -> list[FileDiff]:
    changes = mr.changes().get("changes", [])
    return [file_diff_from_change(change) for change in changes]


def fetch_commits(mr) -> list[dict]:
    """Returns oldest-first commit dicts: short_id, title, author."""
    commits = []
    for commit in mr.commits():
        raw_id = getattr(commit, "id", "") or ""
        short_id = getattr(commit, "short_id", "") or raw_id[:8]
        title = (getattr(commit, "title", None) or getattr(commit, "message", "") or "")
        title = title.split("\n", 1)[0].strip()
        commits.append({
            "short_id": short_id,
            "title": title,
            "author": getattr(commit, "author_name", "") or "",
        })
    return commits


def fetch_file_content(project, path: str, ref: str) -> str:
    try:
        blob = project.files.get(file_path=path, ref=ref)
        return blob.decode().decode("utf-8")
    except Exception as exc:
        logging.warning("Could not fetch %s@%s: %s", path, ref, exc)
        return ""


def surgical_context(full_text: str, hunks: Sequence[Hunk], window: int) -> str:
    """Returns non-overlapping context windows around each hunk, in file order."""
    lines = full_text.splitlines()
    if not lines:
        return ""

    ranges: list[list[int]] = []
    for hunk in hunks:
        start = max(0, hunk.new_start - 1 - window)
        end = min(len(lines), hunk.new_start - 1 + window)
        if start >= end:
            continue
        if ranges and start <= ranges[-1][1]:
            ranges[-1][1] = max(ranges[-1][1], end)
        else:
            ranges.append([start, end])

    blocks = [
        f"Lines {start + 1}-{end}:\n" + "\n".join(lines[start:end])
        for start, end in ranges
    ]
    return "\n...\n".join(blocks)


def post_inline(mr, path: str, new_line: int, body: str) -> bool:
    """Posts an inline discussion. Returns False if GitLab rejects the position."""
    refs = getattr(mr, "diff_refs", None)
    if not refs:
        return False

    # Build position dict outside try so KeyError and AttributeError propagate
    position = {
        "base_sha": refs["base_sha"],
        "start_sha": refs["start_sha"],
        "head_sha": refs["head_sha"],
        "position_type": "text",
        "new_path": path,
        "old_path": path,
        "new_line": new_line,
    }

    if config.DRY_RUN:
        _dry("inline", path=path, line=new_line, body=body)
        return True
    try:
        mr.discussions.create({"body": body, "position": position})
        return True
    except gitlab.exceptions.GitlabError as exc:
        logging.info("Inline discussion rejected for %s:%s (%s)", path, new_line, exc)
        return False


def post_note(mr, body: str) -> None:
    if config.DRY_RUN:
        _dry("note", body=body)
        return
    mr.notes.create({"body": body})


def diff_fingerprint(project_id: int, mr_iid: int, file_diffs: Sequence[FileDiff]) -> str:
    """Stable hash of project + MR identity and diff content, used for dedupe.

    DedupeCache is a single process-wide instance shared across every project
    the bot serves, so project_id and mr_iid must be part of the digest —
    otherwise two merge requests with byte-identical diffs (backports,
    cross-project cherry-picks, a re-created MR) collide and the second is
    silently skipped.
    """
    digest = hashlib.sha256()
    digest.update(str(project_id).encode())
    digest.update(b"\x00")
    digest.update(str(mr_iid).encode())
    digest.update(b"\x00")
    for fd in file_diffs:
        digest.update(fd.new_path.encode())
        digest.update(b"\x00")
        for hunk in fd.hunks:
            digest.update(str(hunk.new_start).encode())
            digest.update(b"\x00")
            for line in hunk.lines:
                digest.update(line.encode())
                digest.update(b"\x00")
        digest.update(b"\x00")
    return digest.hexdigest()


def find_note_with(mr, marker: str):
    """First note on the MR whose body contains `marker`, or None.

    API failures propagate: the caller must be able to tell "no state yet" from
    "could not read state".
    """
    for note in mr.notes.list(iterator=True):
        if marker in (getattr(note, "body", None) or ""):
            return note
    return None


def create_note(mr, body: str):
    if config.DRY_RUN:
        _dry("state note", body=body)
        return _DryNote(body)
    return mr.notes.create({"body": body})


def update_note(note, body: str) -> None:
    if config.DRY_RUN:
        _dry("state note", body=body)
        note.body = body
        return
    note.body = body
    note.save()


def commit_fingerprint(project_id: int, mr_iid: int, commits: Sequence[dict]) -> str:
    """Stable hash of project + MR identity and commit SHAs, used for dedupe."""
    digest = hashlib.sha256()
    digest.update(str(project_id).encode())
    digest.update(b"\x00")
    digest.update(str(mr_iid).encode())
    digest.update(b"\x00")
    digest.update(b"commits")
    digest.update(b"\x00")
    for commit in commits:
        digest.update((commit.get("short_id") or "").encode())
        digest.update(b"\x00")
        digest.update((commit.get("title") or "").encode())
        digest.update(b"\x00")
    return digest.hexdigest()
