"""The `sidorovich` subcommands. The Orca bot's agent reaches GitLab only
through these, and every guardrail lives here or in pipeline.py, not in the
agent's prompt.

Each command returns (exit_code, result dict). 0 = done, 1 = error (the run
failed; report an outage), 2 = refused (the agent's input was wrong; fix it
and run the command again).
"""

import contextlib
import fcntl
import json
import logging
import os
import re
import shutil
import time
from dataclasses import asdict

from reviewer import (
    checkout, config, events, findings as findings_mod, gitlab_client,
    pipeline, prompt as prompt_mod,
)
from reviewer.diff_parser import FileDiff
from reviewer.ledger import LedgerStore, hunk_key
from reviewer.memes import closer_for, opener_for, review_opener_for

OK, ERROR, REFUSED = 0, 1, 2
LOCK_TIMEOUT_S = 900
MAX_ROAST_CHARS = 4000
MAX_REASON_CHARS = 120
RUN_RETENTION_S = 30 * 86400
FENCE_SPLIT_RE = re.compile(r"(```[\s\S]*?```)")
# An @mention outside code pings people. Text the agent writes is shaped by
# attacker-controlled MR content, so it must not be able to page `@all`.
MENTION_RE = re.compile(r"(?<![\w`])@(?=[\w.-])")


class Refused(Exception):
    """The command's input is wrong. Nothing was posted."""


def defang(text: str) -> str:
    """Breaks @mentions outside fenced code with a zero-width space."""
    parts = FENCE_SPLIT_RE.split(text or "")
    return "".join(
        part if i % 2 else MENTION_RE.sub("@​", part)
        for i, part in enumerate(parts)
    )


@contextlib.contextmanager
def mr_lock(project_id: int, mr_iid: int, timeout_s: int = LOCK_TIMEOUT_S):
    """One plan/post/roast/outage/mute at a time per MR."""
    folder = os.path.join(config.STATE_DIR, "locks")
    os.makedirs(folder, exist_ok=True)
    fh = open(os.path.join(folder, f"{int(project_id)}-{int(mr_iid)}.lock"), "a+")
    try:
        deadline = time.monotonic() + timeout_s
        while True:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > deadline:
                    raise Refused("another run still holds this MR's lock")
                time.sleep(1)
        yield
    finally:
        fh.close()


def bot_file(path: str) -> str:
    """Input files must be the bot's own: the agent names them, and the CLI
    can read what the agent's Read tool cannot."""
    real = os.path.realpath(os.path.expanduser(path))
    root = os.path.realpath(config.STATE_DIR) + os.sep
    if not real.startswith(root) or os.path.basename(real).startswith(".env"):
        raise Refused(f"{path} is not a file in the bot folder")
    return real


def _with_dry(result: dict) -> dict:
    result["dry_run"] = config.DRY_RUN
    if config.DRY_RUN:
        result["dry_posts"] = list(gitlab_client.DRY_POSTS)
    return result


def _stop(reason: str, **extra) -> "tuple[int, dict]":
    return OK, _with_dry({"action": "stop", "reason": reason, **extra})


def new_run_dir(project_id: int, mr_iid: int, tag: str) -> str:
    runs = os.path.join(config.STATE_DIR, "runs")
    name = f"{int(project_id)}-{int(mr_iid)}-{tag}-{time.strftime('%Y%m%d-%H%M%S')}"
    path = os.path.join(runs, name)
    os.makedirs(path, exist_ok=True)
    return path


# --- event / mute ---------------------------------------------------------

def cmd_event(path: str) -> "tuple[int, dict]":
    try:
        with open(bot_file(path), encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError) as exc:
        raise Refused(f"cannot read the call file: {type(exc).__name__}") from exc
    headers, body = {}, raw
    if isinstance(raw, dict) and isinstance(raw.get("payload"), dict):
        # Orca's call file: {"orca": note, "payload": {headers, body, truncated}}
        raw = raw["payload"]
        if raw.get("truncated"):
            raise Refused("the call body was truncated")
    if isinstance(raw, dict) and "body" in raw:
        headers = raw.get("headers") or {}
        body = raw["body"]
        if isinstance(body, dict) and set(body) == {"kind", "value"}:
            # Orca tags the body with how it parsed it: {"kind": "json"|"text", "value": ...}
            body = body["value"]
        if isinstance(body, str):
            try:
                body = json.loads(body)
            except ValueError as exc:
                raise Refused("the call body is not JSON") from exc
    if not isinstance(body, dict):
        raise Refused("the call body is not a JSON object")
    return OK, events.classify(headers, body)


def cmd_mute(project_id: int, mr_iid: int) -> "tuple[int, dict]":
    with mr_lock(project_id, mr_iid):
        _, mr = gitlab_client.fetch_mr(project_id, mr_iid)
        store = LedgerStore.load(mr)
        store.ledger = store.ledger.mute()
        store.save()
    return OK, _with_dry({"action": "muted"})


# --- plan -----------------------------------------------------------------

def _hunk_view(fd: FileDiff) -> list[dict]:
    out = []
    for h in fd.hunks:
        if not h.added_lines():
            continue  # deletions only: nothing to anchor a comment on
        new_lines = sum(1 for line in h.lines if not line.startswith("-"))
        out.append({
            "new_start": h.new_start,
            "new_lines": new_lines,
            "added": [n for n, _ in h.added_lines()],
        })
    return out


def _plan_release(project_id, mr_iid, prep, force) -> "tuple[int, dict]":
    commits = gitlab_client.fetch_commits(prep.mr)
    if not commits:
        return _stop("release or hotfix branch with no commits")
    fingerprint = gitlab_client.commit_fingerprint(project_id, mr_iid, commits)
    if not force and prep.store.ledger.head == fingerprint:
        return _stop("these release commits were already roasted")
    if prep.store.ledger.remaining() <= 0:
        return _stop("MR comment budget spent")
    run_dir = new_run_dir(project_id, mr_iid, "roast")
    return OK, _with_dry({
        "action": "roast",
        "project_id": project_id, "mr_iid": mr_iid, "force": force,
        "run_dir": run_dir,
        "roast_file": os.path.join(run_dir, "roast.md"),
        "system": prompt_mod.SIDOROVICH_SYSTEM_PROMPT,
        "prompt": prompt_mod.build_commit_summary_prompt(
            commits, opener=opener_for(fingerprint), closer=closer_for(fingerprint),
        ),
        "language_retry": prompt_mod.SIDOROVICH_UKRAINIAN_RETRY,
    })


def cmd_plan(project_id: int, mr_iid: int, force: bool = False) -> "tuple[int, dict]":
    with mr_lock(project_id, mr_iid):
        prep = pipeline.prepare_review(project_id, mr_iid, force=force, act=True)
        if prep.kind == "release":
            return _plan_release(project_id, mr_iid, prep, force)
        if prep.kind != "review":
            return _stop(prep.reason)
        # Before the review, not with its result: the state note shows up on
        # the MR within seconds, marked as in progress, and post rewrites it.
        # It also puts a /review reset on GitLab before post, which runs
        # without force. A /sidorovich stop landing after this still wins.
        prep.store.save(reviewing=True)

        mr, project = prep.mr, prep.project
        refs = getattr(mr, "diff_refs", None) or {}
        try:
            path = checkout.prepare(
                project_id, mr_iid,
                getattr(project, "path_with_namespace", str(project_id)),
                getattr(project, "http_url_to_repo", ""),
                getattr(mr, "target_branch", ""),
                refs.get("base_sha", ""), prep.head_sha,
            )
        except checkout.CheckoutError as exc:
            return ERROR, _with_dry({"action": "error", "reason": f"checkout: {exc}"})

        run_dir = new_run_dir(project_id, mr_iid, prep.head_sha[:7])
        files = [{
            "path": fd.new_path,
            "opener": review_opener_for(f"{fd.new_path}@{prep.head_sha}"),
            "hunks": _hunk_view(fd),
        } for fd in prep.kept]
        result = {
            "action": "review",
            "project_id": project_id, "mr_iid": mr_iid,
            "checkout": path,
            "base_sha": refs.get("base_sha", ""),
            "head_sha": prep.head_sha,
            "title": getattr(mr, "title", "") or "",
            "description": (getattr(mr, "description", "") or "")[:4000],
            "web_url": getattr(mr, "web_url", "") or "",
            "run_dir": run_dir,
            "findings_file": os.path.join(run_dir, "findings.json"),
            "budget_remaining": prep.store.ledger.remaining(),
            "max_suggestions_per_file": config.MAX_SUGGESTIONS_PER_FILE,
            "skipped": [asdict(o) for o in prep.skipped],
            "files": files,
            "review_rules": prompt_mod.AGENT_REVIEW_RULES,
            "voice": {
                "snark": config.SNARK,
                "instructions": prompt_mod.SIDOROVICH_REVIEW_VOICE_PROMPT,
            },
        }
        with open(os.path.join(run_dir, "plan.json"), "w", encoding="utf-8") as fh:
            json.dump(result, fh, ensure_ascii=False, indent=1)
        return OK, _with_dry(result)


# --- post -----------------------------------------------------------------

def _stale_ranges(full: "FileDiff | None", fresh: FileDiff) -> list[tuple[int, int]]:
    """Line ranges of this file's hunks that are no longer unreviewed."""
    if full is None:
        return []
    fresh_keys = {hunk_key(fresh.new_path, h) for h in fresh.hunks}
    out = []
    for h in full.hunks:
        if hunk_key(full.new_path, h) in fresh_keys:
            continue
        size = sum(1 for line in h.lines if not line.startswith("-"))
        out.append((h.new_start, h.new_start + max(size, 1) - 1))
    return out


def cmd_post(project_id: int, mr_iid: int, path: str) -> "tuple[int, dict]":
    try:
        found = findings_mod.load(bot_file(path))
    except findings_mod.FindingsError as exc:
        raise Refused(f"findings.json: {exc}") from exc

    with mr_lock(project_id, mr_iid):
        # Re-checked under the lock against fresh state: a mute, a hunk
        # recorded by another run, or a new push since plan all win here.
        prep = pipeline.prepare_review(project_id, mr_iid, force=False, act=False)
        if prep.kind != "review":
            return _stop(prep.reason, posted=False)
        if prep.head_sha != found.head_sha:
            raise Refused(
                f"the MR head moved since plan ({found.head_sha[:7]} -> "
                f"{prep.head_sha[:7]}); run plan again",
            )

        full = {fd.new_path: fd for fd in prep.file_diffs}
        drafts: dict = {}
        voice_fallbacks = 0
        for fd in prep.kept:
            got = found.files.get(fd.new_path)
            if got is None:
                # Absence of signal is never clean: kept out of the ledger.
                drafts[fd.new_path] = pipeline.FileOutcome(
                    fd.new_path, "error", "the reviewer did not report on this file",
                )
                continue
            stale = _stale_ranges(full.get(fd.new_path), fd)
            items = []
            for f in got:
                if f.line is not None and any(a <= f.line <= b for a, b in stale):
                    continue
                voice_fallbacks += int(config.SNARK and not f.voiced)
                items.append((f.line, defang(f.text), True))
            if items:
                drafts[fd.new_path] = pipeline.assemble_draft(fd, items)
            else:
                drafts[fd.new_path] = pipeline.FileOutcome(fd.new_path, "clean", "")
        unknown = sorted(set(found.files) - set(drafts))
        for p in unknown:
            logging.warning("MR !%s: dropping findings for %s, not in the plan", mr_iid, p)

        def produce(i, fd, charge):
            draft = drafts[fd.new_path]
            if isinstance(draft, pipeline.FileOutcome):
                return draft
            return pipeline.post_draft(prep.mr, fd.new_path, draft, charge)

        outcomes = pipeline.post_files(prep, mr_iid, produce)
        return OK, _with_dry({
            "action": "posted",
            "outcomes": [asdict(o) for o in outcomes],
            "dropped_paths": unknown,
            "voice_fallbacks": voice_fallbacks,
            "budget_remaining": prep.store.ledger.remaining(),
        })


# --- roast / outage / cleanup ---------------------------------------------

def cmd_roast(project_id: int, mr_iid: int, path: "str | None",
              force: bool = False, digest: bool = False) -> "tuple[int, dict]":
    text = ""
    if not digest:
        if not path:
            raise Refused("give the roast file, or --digest")
        try:
            with open(bot_file(path), encoding="utf-8") as fh:
                text = fh.read().strip()
        except OSError as exc:
            raise Refused(f"cannot read the roast file: {exc}") from exc
        if not text:
            raise Refused("the roast file is empty")
        if len(text) > MAX_ROAST_CHARS:
            raise Refused(f"the roast is over {MAX_ROAST_CHARS} characters")
        if prompt_mod.unusable_language(text):
            raise Refused(
                "the roast is not Ukrainian (Russian words or a foreign "
                "alphabet). Rewrite it once following language_retry; if it "
                "fails again, run roast with --digest",
            )

    with mr_lock(project_id, mr_iid):
        prep = pipeline.prepare_review(project_id, mr_iid, force=force, act=False)
        if prep.kind != "release":
            return _stop(prep.reason or "not a release or hotfix branch", posted=False)
        commits = gitlab_client.fetch_commits(prep.mr)
        if not commits:
            return _stop("no commits", posted=False)
        fingerprint = gitlab_client.commit_fingerprint(project_id, mr_iid, commits)
        if not force and prep.store.ledger.head == fingerprint:
            return _stop("these release commits were already roasted", posted=False)
        if prep.store.ledger.remaining() <= 0:
            return _stop("MR comment budget spent", posted=False)
        body = pipeline.render_commit_digest(commits) if digest else defang(text)
        if not pipeline._charge(prep.store, mr_iid, head=fingerprint):
            return ERROR, _with_dry({"action": "error", "reason": "state could not be saved"})
        gitlab_client.post_note(prep.mr, body)
        return OK, _with_dry({"action": "posted", "digest": digest})


def cmd_outage(project_id: int, mr_iid: int, reason: str,
               force: bool = False) -> "tuple[int, dict]":
    """The one free "couldn't review" note per outage."""
    reason = " ".join(defang(reason or "review failed").split())[:MAX_REASON_CHARS]
    with mr_lock(project_id, mr_iid):
        prep = pipeline.prepare_review(project_id, mr_iid, force=False, act=False)
        if prep.kind != "review":
            return _stop(prep.reason, posted=False)
        outcomes = list(prep.skipped) + [
            pipeline.FileOutcome(fd.new_path, "error", reason) for fd in prep.kept
        ]
        before = prep.store.ledger.outage_reported
        pipeline.close_run(prep, mr_iid, outcomes, force=force)
        return OK, _with_dry({
            "action": "outage",
            "already_reported": before and not force,
        })


def cmd_cleanup(project_id: int, mr_iid: int) -> "tuple[int, dict]":
    removed = checkout.cleanup(project_id, mr_iid)
    runs = os.path.join(config.STATE_DIR, "runs")
    pruned = 0
    if os.path.isdir(runs):
        cutoff = time.time() - RUN_RETENTION_S
        for name in os.listdir(runs):
            p = os.path.join(runs, name)
            if os.path.isdir(p) and os.path.getmtime(p) < cutoff:
                shutil.rmtree(p, ignore_errors=True)
                pruned += 1
    return OK, {"action": "cleaned", "removed": removed, "old_runs_pruned": pruned}
