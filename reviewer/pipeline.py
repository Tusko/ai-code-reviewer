import logging
import re
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, replace
from typing import Callable, Sequence

from reviewer import (
    config, gitlab_client, hygiene, ollama_client, openrouter_client,
    prompt as prompt_mod,
)
from reviewer.chat_types import FINDING_TAGS, LGTM_TEXT, ChatResult
from reviewer.diff_parser import FileDiff, Hunk
from reviewer.filters import is_reviewable
from reviewer.ledger import Ledger, LedgerStore, LedgerUnavailable, hunk_key
from reviewer.memes import closer_for, opener_for, snark
from reviewer.openrouter_client import review_chat
from reviewer.queue import DedupeCache
from reviewer.voice import VoiceState, flavor_review, prefer_ukrainian

# Consecutive rate-limited review calls before the run gives up. On the paid
# tier this should never fire; it exists because OPENROUTER_REVIEW_MODEL is a
# knob and someone will eventually point it at a `:free` model.
REVIEW_FAILURE_LIMIT = 2


class ReviewState:
    """Per-MR circuit breaker for rate-limited review calls."""

    def __init__(self) -> None:
        self.ratelimits = 0

    @property
    def open(self) -> bool:
        return self.ratelimits < REVIEW_FAILURE_LIMIT

    def record(self, done_reason: str) -> None:
        # Only rate limits. "error" is per-file and content-dependent -- a 400
        # on one oversized payload, a moderation refusal -- and counting it
        # meant two unlucky files in a row stopped every later run of that MR
        # for good, since select_files sorts deterministically.
        if done_reason == "ratelimit":
            self.ratelimits += 1
            if not self.open:
                logging.warning(
                    "Review stopped for this MR after %s consecutive rate limits",
                    self.ratelimits,
                )
        else:
            self.ratelimits = 0


@dataclass(frozen=True)
class FileOutcome:
    path: str
    status: str   # "reviewed" | "clean" | "skipped" | "error"
    detail: str
    # False when the comment may never have reached GitLab. Such a file keeps
    # its budget slot (it may have posted) but stays out of the ledger, so the
    # next push retries it instead of losing the finding forever.
    settled: bool = True


dedupe = DedupeCache()

SKIP_BRANCH_PREFIXES = ("release/", "hotfix/")

# A finding heading, and the `(line N)` the prompt asks the model to end it with.
# NIT is no longer a tier but still matched, so a stray [NIT] heading is cut
# off and dropped instead of riding along inside the finding above it.
FINDING_HEADING_RE = re.compile(r"^.*\[(?:BLOCKER|SUGGESTION|NIT)\].*$", re.MULTILINE)
FINDING_LINE_RE = re.compile(r"\s*\(\s*line\s+(\d+)\s*\)", re.IGNORECASE)
# A finding the model retracts: "No bug here on closer inspection. [LGTM]".
TRAILING_LGTM_RE = re.compile(r"\bLGTM\b[\]\s*.!]*$", re.IGNORECASE)


def should_skip_branch(branch: str) -> bool:
    branch = branch or ""
    return any(branch.startswith(prefix) for prefix in SKIP_BRANCH_PREFIXES)


def partition_reviewable(
    file_diffs: Sequence[FileDiff],
) -> tuple[list[FileDiff], list[FileOutcome]]:
    """Splits diffs into reviewable files and named skip outcomes."""
    kept: list[FileDiff] = []
    outcomes: list[FileOutcome] = []
    for fd in file_diffs:
        ok, reason = is_reviewable(fd)
        if ok:
            kept.append(fd)
        else:
            outcomes.append(FileOutcome(fd.new_path, "skipped", reason))
    return kept, outcomes


def select_files(
    reviewable: Sequence[FileDiff], skipped: Sequence[FileOutcome] = (),
) -> tuple[list[FileDiff], list[FileOutcome]]:
    """Orders files smallest first, so the MR deadline cuts the largest."""
    return sorted(reviewable, key=lambda f: f.total_lines), list(skipped)


def drop_known_hunks(
    file_diffs: Sequence[FileDiff], value: "Ledger",
) -> list[FileDiff]:
    """Returns the diffs with already-reviewed hunks removed.

    A file whose every hunk is known disappears from the result entirely.
    """
    if value.saturated:
        # The ledger stopped being able to name what it has already reviewed.
        # Treating the untracked remainder as unseen is what let a /review
        # replay the whole merge request, so treat it as seen and go quiet.
        logging.error(
            "Ledger is saturated at LEDGER_MAX_HUNKS=%s; nothing further will "
            "be reviewed on this MR", config.LEDGER_MAX_HUNKS,
        )
        return []
    known = set(value.hunks)
    fresh: list[FileDiff] = []
    for fd in file_diffs:
        hunks = tuple(h for h in fd.hunks if hunk_key(fd.new_path, h) not in known)
        if hunks:
            fresh.append(replace(fd, hunks=hunks))
    return fresh


# With a 262k-token review context essentially every file fits at L1, so the L2
# per-hunk rung no longer fires in practice. It is kept because it is what
# guarantees no file is silently dropped for being too large.
def build_prompt_ladder(path: str, hunks: Sequence[Hunk], context: str) -> list[tuple[str, str]]:
    """Ordered attempts, richest-viable first. L3 is the absence of any fitting level.

    `context` is the whole file when we have it. L0 sends it entire, which is
    the only rung that shows the model the file's imports — a window centred on
    a hunk never reaches the top of the file, so the model saw `foo(x)` with no
    way to tell whether foo was local, imported or built in.

    L0w exists so an oversized file degrades to a window rather than falling
    straight to no context at all.
    """
    ladder: list[tuple[str, str]] = []
    if config.INCLUDE_FILE_CONTEXT and context:
        ladder.append(("L0", prompt_mod.build_file_prompt(path, hunks, context)))
        narrowed = gitlab_client.surgical_context(
            context, hunks, config.CONTEXT_WINDOW,
        )
        if narrowed and len(narrowed) < len(context):
            ladder.append(("L0w", prompt_mod.build_file_prompt(path, hunks, narrowed)))
    ladder.append(("L1", prompt_mod.build_file_prompt(path, hunks)))
    if len(hunks) > 1:
        for hunk in hunks:
            ladder.append(("L2", prompt_mod.build_file_prompt(path, [hunk])))
    return ladder


@dataclass(frozen=True)
class Draft:
    """A file's findings, voiced and anchored, not yet posted."""
    comments: tuple[tuple[int | None, str], ...]
    truncated: bool
    detail: str


def review_file(
    mr,
    file_diff: FileDiff,
    context: str,
    voice: "VoiceState | None" = None,
    review_state: "ReviewState | None" = None,
    charge: "Callable[[], bool] | None" = None,
    draft: "Future | None" = None,
) -> FileOutcome:
    """Reviews one file and posts each finding on the line it is about.

    `draft` is draft_file already running on a worker; without it the file is
    drafted here. Posting stays on the caller's thread either way.
    """
    result = draft.result() if draft is not None else draft_file(
        file_diff, context, voice, review_state,
    )
    if isinstance(result, FileOutcome):
        return result
    return post_draft(mr, file_diff.new_path, result, charge)


def draft_file(
    file_diff: FileDiff,
    context: str,
    voice: "VoiceState | None" = None,
    review_state: "ReviewState | None" = None,
) -> "Draft | FileOutcome":
    """Everything slow about a file: the review call and the voice. Touches
    neither GitLab nor the ledger, so files can be drafted side by side."""
    path = file_diff.new_path
    ladder = build_prompt_ladder(path, file_diff.hunks, context)
    attempts = [(level, text) for level, text in ladder if prompt_mod.fits(text)]

    if not attempts:
        return FileOutcome(path, "skipped", "single hunk exceeds context budget")

    # Take the first fitting level; if it is L2, take every L2 entry that fits.
    chosen_level = attempts[0][0]
    prompts = [text for level, text in attempts if level == chosen_level]

    # L2 hunk-prompts can individually fail to fit; the ladder's guarantee is
    # that no level is silent, so any dropped hunks must be named here.
    l2_detail = ""
    if chosen_level == "L2":
        total_l2 = sum(1 for level, _ in ladder if level == "L2")
        fit_l2 = len(prompts)
        missing = total_l2 - fit_l2
        if missing:
            hunk_word = "hunk" if missing == 1 else "hunks"
            verb = "exceeds" if missing == 1 else "exceed"
            l2_detail = (
                f"{fit_l2} of {total_l2} hunks reviewed; "
                f"{missing} {hunk_word} {verb} context budget"
            )

    findings: list[tuple[int | None, str, bool]] = []
    truncated = False
    for text in prompts:
        result = review_chat(
            prompt_mod.SYSTEM_PROMPT, text, deadline_s=config.PER_FILE_TIMEOUT_S,
        )
        if review_state is not None:
            review_state.record(result.done_reason)
        if result.failed:
            return FileOutcome(path, "error", result.done_reason)
        if result.done_reason == "timeout":
            return FileOutcome(path, "error", f"timeout after {config.PER_FILE_TIMEOUT_S}s")
        if result.done_reason == "incomplete":
            # Stream ended with no terminal payload. An absence of signal must
            # never render as a positive (clean) result.
            return FileOutcome(path, "error", "no response from model")
        if not result.text and result.done_reason == "stop":
            return FileOutcome(path, "error", "no response from model")
        if result.done_reason == "length":
            truncated = True
        if result.text and not is_lgtm(result.text):
            dry = result.done_reason == "length"
            findings.extend(
                (line, text, dry) for line, text in split_findings(result.text)
            )

    if not findings:
        if truncated:
            # Cut off before the first heading: unknown, not clean. Kept out of
            # the ledger, so the next push reviews it again.
            return FileOutcome(path, "error", "truncated at output token limit")
        return FileOutcome(path, "clean", l2_detail)

    return assemble_draft(file_diff, findings, voice, truncated, l2_detail)


def assemble_draft(
    file_diff: FileDiff,
    findings: "Sequence[tuple[int | None, str, bool]]",
    voice: "VoiceState | None" = None,
    truncated: bool = False,
    l2_detail: str = "",
) -> Draft:
    """Caps, anchors and groups one file's findings into comments.

    Each finding is (line, text, dry); a dry one is never sent to the voice,
    either because it was cut off or because it arrives already voiced.
    """
    findings = list(findings)
    # Every BLOCKER, then the capped rest. The model's order holds within a tier.
    blockers = [f for f in findings if "[BLOCKER]" in f[1]]
    rest = [f for f in findings if "[BLOCKER]" not in f[1]]
    findings = blockers + rest[:config.MAX_SUGGESTIONS_PER_FILE]

    added = sorted(n for h in file_diff.hunks for n, _ in h.added_lines())
    hunk_of = {n: i for i, h in enumerate(file_diff.hunks) for n, _ in h.added_lines()}
    # One comment per hunk, anchored on its worst finding's line.
    groups: dict[int | None, list[tuple[int | None, str, bool]]] = {}
    for line, text, dry in findings:
        anchor = snap_to_added(line, added)
        groups.setdefault(hunk_of.get(anchor), []).append((anchor, text, dry))

    comments: list[tuple[int | None, str]] = []
    for items in groups.values():
        if len(items) == 1:
            text = items[0][1]
        else:
            text = "\n\n".join(
                f"_Рядок {anchor}:_\n\n{t}" if anchor is not None else t
                for anchor, t, _ in items
            )
        if not any(dry for _, _, dry in items):
            text = flavor_review(text, voice)
        comments.append((items[0][0], text))

    detail = l2_detail if l2_detail else f"{len(comments)} comment(s)"
    if truncated:
        detail += ", truncated at output token limit"
    return Draft(tuple(comments), truncated, detail)


def post_draft(
    mr, path: str, draft: Draft, charge: "Callable[[], bool] | None" = None,
) -> FileOutcome:
    """Posts a draft. The caller has paid for one comment. Every further one is
    bought through `charge`; once it says no, the rest are dropped."""
    comments = list(draft.comments)
    slots = 1
    while slots < len(comments) and (charge is None or charge()):
        slots += 1
    if slots < len(comments):
        # Comments come worst first, so what falls off the end is the least of it.
        logging.info("%s: %s comment(s) dropped, MR comment budget reached",
                     path, len(comments) - slots)
        comments = comments[:slots]
    if draft.truncated:
        last_anchor, last_text = comments[-1]
        comments[-1] = (last_anchor, last_text + (
            "\n\n_⚠️ This review was truncated at the output token limit "
            "and may be incomplete._"
        ))

    try:
        for anchor, text in comments:
            posted = False
            if anchor is not None:
                posted = gitlab_client.post_inline(mr, path, anchor, text)
            if not posted:
                gitlab_client.post_note(mr, f"### 📄 `{path}`\n\n{text}")
    except Exception as exc:
        # post_inline only catches GitlabError; a connection reset while reading
        # the response of a discussion GitLab already created escapes it. The
        # comment may well be public, so this counts as reviewed and keeps its
        # slot charged. Paying twice for one comment is survivable; posting one
        # for free is how the ceiling silently disengages.
        logging.error("Post failed for %s (the comment may exist anyway): %s", path, exc)
        return FileOutcome(
            path, "reviewed", f"could not be posted ({exc})", settled=False,
        )

    return FileOutcome(path, "reviewed", draft.detail)


def split_findings(text: str) -> list[tuple[int | None, str]]:
    """Cuts a review into (line, finding) pairs, the `(line N)` removed.

    Anything before the first heading stays with it. A reply with no heading
    at all is prose -- "is X intended?", "looks fine" -- and yields nothing, as
    does any chunk whose heading is not one of FINDING_TAGS or that ends in
    an LGTM verdict.
    """
    starts = [m.start() for m in FINDING_HEADING_RE.finditer(text)]
    if not starts:
        return []
    starts[0] = 0
    out = []
    for begin, end in zip(starts, starts[1:] + [len(text)]):
        chunk = text[begin:end].strip()
        heading = FINDING_HEADING_RE.search(chunk)
        if not any(tag in heading.group() for tag in FINDING_TAGS):
            continue
        if TRAILING_LGTM_RE.search(chunk):
            continue
        match = FINDING_LINE_RE.search(heading.group())
        line = int(match.group(1)) if match else None
        if match:
            fixed = heading.group().replace(match.group(), "", 1)
            chunk = chunk[:heading.start()] + fixed + chunk[heading.end():]
        out.append((line, chunk))
    return out


def snap_to_added(line: int | None, added: Sequence[int]) -> int | None:
    """The added line closest to `line`. GitLab only takes a new_line alone
    on an added line, and the model sometimes names a context line."""
    if not added:
        return None
    if line is None:
        return added[0]
    return min(added, key=lambda n: (abs(n - line), n))


def is_lgtm(text: str) -> bool:
    """True for a clean verdict in any of the shapes the model emits."""
    stripped = (text or "").strip()
    if any(tag in stripped for tag in FINDING_TAGS):
        return False
    return stripped.startswith(LGTM_TEXT) or stripped.upper().startswith("LGTM")


def render_summary(outcomes: Sequence[FileOutcome]) -> str:
    reviewed = [o for o in outcomes if o.status == "reviewed"]
    clean = [o for o in outcomes if o.status == "clean"]
    skipped = [o for o in outcomes if o.status == "skipped"]
    errored = [o for o in outcomes if o.status == "error"]

    lines = []
    if config.SNARK:
        lines.append(f"\n_{snark()}_")

    delivered = [o for o in reviewed if o.settled]
    undelivered = [o for o in reviewed if not o.settled]

    if delivered:
        lines.append(f"\n**Findings on {len(delivered)} file(s):** "
                     + ", ".join(f"`{o.path}`" for o in delivered))
    if undelivered:
        lines.append("\n**Findings that could not be posted:**")
        lines.extend(f"- `{o.path}` — {o.detail}" for o in undelivered)
    if clean and not reviewed and not errored:
        lines.append("\nLGTM. No logic or security issues found in the changed lines.")
    elif clean:
        lines.append(f"\n**Clean:** {len(clean)} file(s)")
    if skipped:
        lines.append("\n**Skipped:**")
        lines.extend(f"- `{o.path}` — {o.detail}" for o in skipped)
    if errored:
        lines.append("\n**Errors:**")
        lines.extend(f"- `{o.path}` — {o.detail}" for o in errored)

    return "\n".join(lines)


def render_oversized(count: int) -> str:
    """The single comment an over-threshold MR receives."""
    lines = []
    if config.SNARK:
        lines.append(f"_{snark()}_\n")
    lines.append(
        f"**MR завеликий: {count} файлів до рев'ю, поріг — {config.MAX_MR_FILES}.**\n"
    )
    lines.append(
        "Пофайлове рев'ю пропущено. На такому обсязі воно дає сотні коментарів "
        "і нуль користі — розбий MR на менші або рев'юйте руками.\n"
    )
    lines.append("_Це єдиний коментар, який я лишу в цьому MR._")
    return "\n".join(lines)


def render_budget_exhausted(outcomes: Sequence[FileOutcome] = ()) -> str:
    """The closing comment when an MR has used its whole budget.

    `outcomes` is passed so a run whose comments never reached GitLab says so.
    This note is the only one such a run produces — the budget branch runs
    before the summary — so without it the reader is told thirty comments were
    spent and shown none of them.
    """
    lines = []
    if config.SNARK:
        lines.append(f"_{snark()}_\n")
    lines.append(
        f"**Ліміт вичерпано: {config.MR_COMMENT_BUDGET} коментарів у цьому MR.**\n"
    )
    undelivered = [o for o in outcomes if o.status == "reviewed" and not o.settled]
    if undelivered:
        lines.append("Частина з них до GitLab не долетіла:\n")
        lines.extend(f"- `{o.path}` — {o.detail}" for o in undelivered)
        lines.append("")
    if undelivered and len(undelivered) == len(
        [o for o in outcomes if o.status == "reviewed"]
    ):
        # Nothing this run wrote actually landed. Telling the reader to spend a
        # /review here is telling them to replay a merge request that produced
        # no visible comments at all.
        lines.append(
            "Дивитись поки нема на що. Полагодь звʼязок із GitLab, а тоді вже "
            "кидай `/review`.\n"
        )
    else:
        lines.append(
            "Далі мовчу до мержу. Розгреби те, що вже написав, а тоді кинь "
            "`/review` у коментар — лічильник обнулиться.\n"
        )
    return "\n".join(lines)


def render_commit_digest(commits: Sequence[dict]) -> str:
    """Plain commit list, posted when Sidorovich has no model that can voice it."""
    lines = ["**Release/hotfix — full review skipped.** Commits:"]
    for commit in list(commits)[:prompt_mod.MAX_COMMITS_IN_PROMPT]:
        title = (commit.get("title") or "").strip() or "(no message)"
        author = commit.get("author") or "unknown"
        lines.append(f"- {title} — _{author}_")
    omitted = len(commits) - min(len(commits), prompt_mod.MAX_COMMITS_IN_PROMPT)
    if omitted > 0:
        lines.append(f"- …and {omitted} more commit(s)")
    return "\n".join(lines)


def summary_chat(
    system: str, user: str, deadline_s: int, history: Sequence[dict] = (),
) -> ChatResult:
    """Sidorovich summaries: OpenRouter first, local Ollama only when allowed."""
    if config.OPENROUTER_API_KEY:
        result = openrouter_client.chat(
            system, user, deadline_s, temperature=1.0, history=history,
        )
        if not result.failed and result.text.strip():
            return result
        logging.warning(
            "OpenRouter summary failed (%s)", result.done_reason,
        )
        if result.done_reason == "ratelimit" and not config.SIDOROVICH_OLLAMA_FALLBACK:
            # Transient, not "this deployment has no voice model". Keep the
            # ratelimit reason so the caller retries instead of deduping the MR.
            return result
    if not config.SIDOROVICH_OLLAMA_FALLBACK:
        # A code model writing Ukrainian surzhyk produces gibberish under
        # Sidorovich's name. Report the voice as unavailable instead.
        return ChatResult(
            text="",
            done_reason="unavailable",
            prompt_eval_count=0,
            eval_count=0,
            elapsed_s=0.0,
        )
    logging.warning("Falling back to Ollama %s for the summary", config.OLLAMA_MODEL)
    return ollama_client.chat(
        system, user, deadline_s, temperature=0.95, seed=None, history=history,
    )


def _charge(store, mr_iid: int, head: str = None) -> bool:
    """Persists the cost of a comment BEFORE it is posted. Returns whether it
    is safe to post.

    Charging afterwards is what makes a failing save unbounded: the comment
    goes out, `posted` never reaches GitLab, and every later push starts from
    zero with no ceiling at all. Charging first turns that same failure into
    "one comment too few", which is the direction we can afford to be wrong in.
    """
    store.ledger = store.ledger.spend(1)
    if head is not None:
        store.ledger = store.ledger.at_head(head)
    try:
        store.save()
        return True
    except Exception as exc:
        logging.error(
            "MR !%s: review state could not be saved (%s); posting nothing",
            mr_iid, exc,
        )
        return False


def _save_quietly(store, mr_iid: int) -> bool:
    """Best-effort save for bookkeeping. Returns whether it stuck."""
    try:
        store.save()
        return True
    except Exception as exc:
        logging.error("MR !%s: review state could not be saved: %s", mr_iid, exc)
        return False


def render_saturated(live: int) -> str:
    """Said once per transition into saturation, not once per push.

    Going quiet is the right failure; going quiet without saying so is not.
    Before this the bot answered /review with "I have seen everything, push
    something new" while blind to brand new files.
    """
    lines = []
    if config.SNARK:
        lines.append(f"_{snark()}_\n")
    lines.append(
        f"**Цей MR переріс мою памʼять: {live} хунків, а я тримаю "
        f"{config.LEDGER_MAX_HUNKS}.**\n"
    )
    lines.append(
        "Я більше не можу відрізнити переглянуте від нового, тому далі мовчу. "
        "Поділи MR на менші — інакше я тут марний.\n"
    )
    return "\n".join(lines)


def render_nothing_to_do(reason: str) -> str:
    """Answers a manual /review that found no work. Silence reads as a crash."""
    lines = []
    if config.SNARK:
        lines.append(f"_{snark()}_\n")
    lines.append(f"**Нема чого дивитись.** {reason}\n")
    return "\n".join(lines)


def summarize_release_mr(project_id: int, mr_iid: int, mr, force: bool, store) -> None:
    """Skip full review; post a Sidorovich commit-list roast instead."""
    commits = gitlab_client.fetch_commits(mr)
    if not commits:
        logging.info("MR !%s source branch is release/ or hotfix/; no commits to summarise", mr_iid)
        return

    fingerprint = gitlab_client.commit_fingerprint(project_id, mr_iid, commits)
    if not force and (dedupe.seen(fingerprint) or store.ledger.head == fingerprint):
        # Checked against the ledger too, not just the in-process cache: the
        # cache is empty after every container restart, and this path used to
        # re-post the same roast on each one.
        logging.info("MR !%s release/hotfix commits unchanged; skipping", mr_iid)
        return
    if store.ledger.remaining() <= 0:
        logging.warning(
            "MR !%s: release summary suppressed, MR_COMMENT_BUDGET=%s spent",
            mr_iid, config.MR_COMMENT_BUDGET,
        )
        return

    # Seeded from the fingerprint, so the same commits always get the same
    # opener and two different merge requests almost never share one.
    user = prompt_mod.build_commit_summary_prompt(
        commits,
        opener=opener_for(fingerprint),
        closer=closer_for(fingerprint),
    )
    result = prefer_ukrainian(
        summary_chat(
            prompt_mod.SIDOROVICH_SYSTEM_PROMPT,
            user,
            deadline_s=config.PER_FILE_TIMEOUT_S,
        ),
        lambda bad: summary_chat(
            prompt_mod.SIDOROVICH_SYSTEM_PROMPT,
            prompt_mod.SIDOROVICH_UKRAINIAN_RETRY,
            deadline_s=config.PER_FILE_TIMEOUT_S,
            history=(
                {"role": "user", "content": user},
                {"role": "assistant", "content": bad},
            ),
        ),
    )
    if result.done_reason == "unavailable":
        # Not a transient failure — no model here can do the voice. Post the
        # plain digest and dedupe it, rather than retrying on every webhook.
        logging.info("MR !%s: no Sidorovich voice available; posting commit digest", mr_iid)
        if not _charge(store, mr_iid, head=fingerprint):
            return
        gitlab_client.post_note(mr, render_commit_digest(commits))
        dedupe.remember(fingerprint)
        return
    if result.failed or not result.text.strip():
        # Nothing is deduped here: the next webhook for this MR retries.
        logging.error(
            "Sidorovich summary failed for MR !%s: %s", mr_iid, result.done_reason,
        )
        return

    if not _charge(store, mr_iid, head=fingerprint):
        return
    gitlab_client.post_note(mr, result.text.strip())
    dedupe.remember(fingerprint)
    logging.info("MR !%s release/hotfix summarised (%s commits)", mr_iid, len(commits))


def nag_hygiene(mr_iid: int, mr, store) -> None:
    """Comments on the MR's title and assignment before the code is reviewed.

    The issue set is remembered in the ledger rather than re-derived from the
    comments, so a push that changes nothing costs nothing and fixing one of
    two problems produces exactly one new comment about the other.
    """
    issues = hygiene.check(
        getattr(mr, "title", "") or "",
        getattr(mr, "assignees", None) or [],
        getattr(mr, "reviewers", None) or [],
    )
    key = hygiene.issue_key(issues)
    if key == store.ledger.hygiene:
        return
    if not issues:
        # Cleaned up. Forget it, so a relapse is worth a comment again.
        store.ledger = store.ledger.report_hygiene("")
        _save_quietly(store, mr_iid)
        return
    if store.ledger.remaining() <= 1:
        # The last slot belongs to the closing note. A nag that silences the
        # review's own explanation is a bad trade.
        logging.warning(
            "MR !%s: hygiene nag suppressed, MR_COMMENT_BUDGET=%s spent",
            mr_iid, config.MR_COMMENT_BUDGET,
        )
        return

    store.ledger = store.ledger.report_hygiene(key)
    if not _charge(store, mr_iid):
        return
    try:
        gitlab_client.post_note(mr, hygiene.render(issues, getattr(mr, "title", "") or ""))
    except Exception as exc:
        # The slot stays spent — the note may well have landed — but the issue
        # set is forgotten, so a genuinely lost nag is said again next push.
        logging.error("MR !%s: hygiene nag could not be posted: %s", mr_iid, exc)
        store.ledger = store.ledger.report_hygiene("")
        _save_quietly(store, mr_iid)
        return
    logging.info("MR !%s: hygiene nag posted (%s)", mr_iid, key)


def mute_merge_request(project_id: int, mr_iid: int) -> None:
    """Silences the bot for one MR. Acknowledged by editing the state note.

    Deliberately posts no review comment: a mute that costs a comment defeats
    itself. The state note is the one exception, and only when this is the
    first thing the bot has ever written on the MR.
    """
    try:
        _, mr = gitlab_client.fetch_mr(project_id, mr_iid)
        store = LedgerStore.load(mr)
        store.ledger = store.ledger.mute()
        store.save()
        logging.info("MR !%s muted by /sidorovich stop", mr_iid)
    except Exception as exc:
        logging.error("Could not mute MR !%s: %s", mr_iid, exc)


@dataclass
class Prepared:
    """What review_merge_request knows when it reaches the draft pool.

    `kind` is "review" (kept has work), "release" (roast instead), or "stop"
    (nothing to draft; `reason` says why, and with act=True anything worth
    saying has already been said).
    """
    kind: str
    reason: str = ""
    project: object = None
    mr: object = None
    store: object = None
    file_diffs: tuple = ()
    head_sha: str = ""
    kept: tuple = ()
    skipped: tuple = ()


def prepare_review(
    project_id: int, mr_iid: int, force: bool = False, act: bool = True,
) -> Prepared:
    """Everything before drafting: ledger, mute, routing, hygiene, size, dedupe.

    act=False posts and saves nothing. It exists so a later step can re-check
    the same gates against fresh state without repeating their side effects.
    Exceptions from GitLab propagate.
    """
    project, mr = gitlab_client.fetch_mr(project_id, mr_iid)

    try:
        store = LedgerStore.load(mr)
    except LedgerUnavailable as exc:
        # An unreadable ledger must never be treated as an empty one: that
        # re-reviews the whole MR, which is the flood this prevents.
        logging.error("MR !%s: review state unreadable (%s); skipping", mr_iid, exc)
        return Prepared("stop", "ledger unreadable", project, mr)

    if store.ledger.muted and not force:
        logging.info("MR !%s is muted; skipping", mr_iid)
        return Prepared("stop", "muted", project, mr, store)
    if force:
        store.ledger = store.ledger.unmute_and_reset()

    if should_skip_branch(getattr(mr, "source_branch", "")):
        return Prepared("release", "release or hotfix branch", project, mr, store)

    if act:
        nag_hygiene(mr_iid, mr, store)

    file_diffs = gitlab_client.fetch_file_diffs(mr)
    head_sha = (getattr(mr, "diff_refs", None) or {}).get("head_sha", "")
    reviewable, skipped = partition_reviewable(file_diffs)

    def stop(reason: str) -> Prepared:
        return Prepared("stop", reason, project, mr, store, tuple(file_diffs), head_sha)

    if len(reviewable) > config.MAX_MR_FILES:
        if not act:
            return stop("oversized")
        if not store.ledger.oversized:
            store.ledger = store.ledger.mark_oversized()
            if not _charge(store, mr_iid, head=head_sha):
                return stop("oversized")
            gitlab_client.post_note(mr, render_oversized(len(reviewable)))
            logging.info(
                "MR !%s: %s reviewable files over MAX_MR_FILES=%s; posted one note",
                mr_iid, len(reviewable), config.MAX_MR_FILES,
            )
            return stop("oversized")
        if force and _charge(store, mr_iid, head=head_sha):
            # A human typed /review and deserves an answer, even a refusal.
            gitlab_client.post_note(mr, render_nothing_to_do(
                f"{len(reviewable)} файлів — це більше за MAX_MR_FILES="
                f"{config.MAX_MR_FILES}. Поділи MR."))
            return stop("oversized")
        store.ledger = store.ledger.at_head(head_sha)
        _save_quietly(store, mr_iid)
        return stop("oversized")

    # Against every file in the diff, not just the reviewable ones: a file
    # that turned non-reviewable this push must not lose its record.
    store.ledger = store.ledger.keep_only({
        hunk_key(fd.new_path, h) for fd in file_diffs for h in fd.hunks
    })

    fresh = drop_known_hunks(reviewable, store.ledger)
    if not fresh:
        # Every hunk has been reviewed already. Say nothing at all: this is
        # what makes a container restart or a no-op push cost zero comments.
        logging.info("MR !%s: no unreviewed hunks; staying silent", mr_iid)
        if not act:
            return stop("nothing to review")
        if force and _charge(store, mr_iid, head=head_sha):
            # render_budget_exhausted() tells the human to type /review.
            # Answering that with nothing at all reads as a dead bot.
            gitlab_client.post_note(mr, render_nothing_to_do(
                "Цей MR переріс мою памʼять, я вже нічого тут не бачу. "
                "Поділи його."
                if store.ledger.saturated
                else "Усе в цьому MR я вже дивився. Запуш щось нове."))
            return stop("nothing to review")
        store.ledger = store.ledger.at_head(head_sha)
        _save_quietly(store, mr_iid)
        return stop("nothing to review")

    kept, outcomes = select_files(fresh, skipped)
    return Prepared(
        "review", "", project, mr, store, tuple(file_diffs), head_sha,
        tuple(kept), tuple(outcomes),
    )


def post_files(
    prep: Prepared,
    mr_iid: int,
    produce: "Callable[[int, FileDiff, Callable[[], bool]], FileOutcome]",
    gate: "Callable[[int, FileDiff], str | None] | None" = None,
    discard: "Callable[[int], None] | None" = None,
    force: bool = False,
) -> list[FileOutcome]:
    """Charges, posts and records each kept file in order, then closes the run.

    `produce(i, file_diff, charge)` posts one file and returns its outcome;
    `charge` buys every comment past the first. `gate` may skip a file before
    it is charged; `discard` is told about every file that will not be
    produced, so a draft running ahead can be cancelled.
    """
    store, mr, head_sha = prep.store, prep.mr, prep.head_sha
    outcomes = list(prep.skipped)

    def skip(i: int, file_diff: FileDiff, reason: str) -> None:
        outcomes.append(FileOutcome(file_diff.new_path, "skipped", reason))
        if discard is not None:
            discard(i)

    for i, file_diff in enumerate(prep.kept):
        reason = gate(i, file_diff) if gate is not None else None
        if reason:
            skip(i, file_diff, reason)
            continue
        if store.ledger.remaining() <= 1:
            # The last slot is reserved for the closing note, so the run can
            # always tell the reader why it stopped.
            skip(i, file_diff, "MR comment budget reached")
            continue

        # Charged before produce posts anything, and refunded below if it
        # turns out nothing was posted. Saved per file, not once at the end: a
        # crash mid-run would otherwise leave comments posted but unrecorded,
        # and the next push would post every one of them again.
        if not _charge(store, mr_iid):
            skip(i, file_diff, "review state could not be saved")
            break

        try:
            outcome = produce(
                i, file_diff,
                # The last slot stays reserved for the closing note.
                lambda: store.ledger.remaining() > 1 and _charge(store, mr_iid),
            )
        except Exception as exc:
            logging.error("Review failed for %s: %s", file_diff.new_path, exc)
            outcomes.append(FileOutcome(file_diff.new_path, "error", str(exc)[:120]))
            # Safe only because review_file swallows its own post failures:
            # nothing can have been posted by the time we get here, so the
            # slot really is unspent.
            store.ledger = store.ledger.refund()
            # Persisted here, not left to the end of the loop body: the
            # bare continue skipped the save, so the last file's charge
            # stayed on the ledger and thirty outage pushes muted the MR.
            _save_quietly(store, mr_iid)
            continue

        outcomes.append(outcome)
        keys = [hunk_key(file_diff.new_path, h) for h in file_diff.hunks]
        gave_up = False
        if not outcome.settled:
            # One retry, then record it anyway. Retrying for ever looks
            # generous until you notice /review resets the budget: each
            # command replayed the whole merge request, so twenty-one of
            # them posted six hundred comments.
            if store.ledger.already_retried(keys):
                gave_up = True
                logging.error(
                    "MR !%s: %s failed to post twice; recording it rather "
                    "than replaying the MR on every /review",
                    mr_iid, file_diff.new_path,
                )
            else:
                store.ledger = store.ledger.mark_retried(keys)
        # Deliberately a local, not a rewrite of the outcome: the closing
        # note reads `settled` to tell the human which comments never
        # arrived, and marking them delivered for the ledger's benefit made
        # the note claim they had.
        if outcome.status in ("reviewed", "clean") and (outcome.settled or gave_up):
            # Only settled files are recorded. An errored or rate-limited
            # file must be retried on the next push, so its hunks stay out.
            store.ledger = store.ledger.record(keys)
        if outcome.status != "reviewed":
            store.ledger = store.ledger.refund()
        _save_quietly(store, mr_iid)

    close_run(prep, mr_iid, outcomes, force=force)
    return outcomes


def close_run(prep: Prepared, mr_iid: int, outcomes: Sequence[FileOutcome],
              force: bool = False) -> None:
    """Saturation, budget, outage and summary notes after the files."""
    store, mr, head_sha = prep.store, prep.mr, prep.head_sha
    if store.ledger.saturated:
        # Reached at most once per transition without needing a guard: a
        # ledger that was already saturated returns above, at `not fresh`,
        # because drop_known_hunks reports nothing new for it.
        if _charge(store, mr_iid, head=head_sha):
            gitlab_client.post_note(mr, render_saturated(
                sum(len(fd.hunks) for fd in prep.file_diffs),
            ))
        logging.error(
            "MR !%s saturated the ledger at LEDGER_MAX_HUNKS=%s",
            mr_iid, config.LEDGER_MAX_HUNKS,
        )

    settled = any(o.status in ("reviewed", "clean") for o in outcomes)
    if settled and store.ledger.outage_reported:
        # The backend answered again, so the next outage is worth a report.
        store.ledger = store.ledger.clear_outage()
    if store.ledger.remaining() <= 1:
        store.ledger = store.ledger.mute()
        if _charge(store, mr_iid, head=head_sha):
            gitlab_client.post_note(mr, render_budget_exhausted(outcomes))
        logging.warning(
            "MR !%s hit MR_COMMENT_BUDGET=%s; muted until /review",
            mr_iid, config.MR_COMMENT_BUDGET,
        )
    elif not settled:
        # A run that got nothing out of the model must cost nothing. Keying
        # this on the head SHA was wrong: developers push, so a day-long
        # outage spent one slot per push and muted the MR, and a muted MR
        # reviews nothing once the backend comes back. Report it free, once
        # per outage, and record nothing so the next push retries the lot.
        if force or not store.ledger.outage_reported:
            store.ledger = store.ledger.report_outage()
            # Persisted first even though the note is free: if the flag
            # cannot be stored, the note would repeat on every push.
            if _save_quietly(store, mr_iid):
                gitlab_client.post_note(mr, render_summary(outcomes))
        else:
            logging.error(
                "MR !%s: still nothing reviewable; already reported", mr_iid,
            )
            _save_quietly(store, mr_iid)
    elif _charge(store, mr_iid, head=head_sha):
        gitlab_client.post_note(mr, render_summary(outcomes))


def review_merge_request(project_id: int, mr_iid: int, force: bool = False) -> None:
    started = time.monotonic()
    try:
        prep = prepare_review(project_id, mr_iid, force)
        if prep.kind == "release":
            summarize_release_mr(project_id, mr_iid, prep.mr, force, prep.store)
            return
        if prep.kind != "review":
            return

        project, mr, store, kept = prep.project, prep.mr, prep.store, prep.kept
        voice = VoiceState()
        review_state = ReviewState()

        def draft_job(file_diff: FileDiff) -> "Draft | FileOutcome":
            # The same gates the loop applies, checked again when the worker
            # picks the file up, so a run that has already stopped does not
            # keep paying for reviews nobody will post.
            if time.monotonic() - started > config.MR_TIMEOUT_S:
                return FileOutcome(file_diff.new_path, "skipped",
                                   f"MR deadline of {config.MR_TIMEOUT_S}s reached")
            if not review_state.open:
                return FileOutcome(file_diff.new_path, "skipped",
                                   "review backend rate limited")
            if store.ledger.remaining() <= 1:
                return FileOutcome(file_diff.new_path, "skipped",
                                   "MR comment budget reached")
            context = ""
            if config.INCLUDE_FILE_CONTEXT:
                # The whole file, not a pre-cut window: the ladder decides how
                # much of it actually fits, and narrows only when it must.
                context = gitlab_client.fetch_file_content(
                    project, file_diff.new_path, mr.source_branch,
                )
            return draft_file(file_diff, context, voice, review_state)

        # Workers only draft. Charging, posting and the ledger stay on this
        # thread, in file order, exactly as when review was sequential. The
        # window is kept REVIEW_CONCURRENCY files ahead of the loop rather than
        # submitting the lot, so a run that stops early wastes at most that
        # many reviews.
        pool = ThreadPoolExecutor(max_workers=config.REVIEW_CONCURRENCY)
        drafts: dict[int, Future] = {}

        def gate(i: int, file_diff: FileDiff) -> "str | None":
            for j in range(i, min(i + config.REVIEW_CONCURRENCY, len(kept))):
                if j not in drafts:
                    drafts[j] = pool.submit(draft_job, kept[j])
            if time.monotonic() - started > config.MR_TIMEOUT_S:
                return f"MR deadline of {config.MR_TIMEOUT_S}s reached"
            if not review_state.open:
                return "review backend rate limited"
            return None

        def discard(i: int) -> None:
            future = drafts.pop(i, None)
            if future is not None:
                future.cancel()

        def produce(i: int, file_diff: FileDiff, charge) -> FileOutcome:
            return review_file(
                mr, file_diff, "", voice, review_state, draft=drafts.pop(i),
                charge=charge,
            )

        try:
            post_files(prep, mr_iid, produce, gate=gate, discard=discard,
                       force=force)
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        logging.info("MR !%s reviewed in %.1fs", mr_iid, time.monotonic() - started)

    except Exception as exc:
        logging.error("Critical error reviewing MR !%s: %s", mr_iid, exc)
