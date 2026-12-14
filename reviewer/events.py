"""Which GitLab events Sidorovich acts on. Shared by the Docker webhook and
the Orca bot's `sidorovich event`, so both apply exactly the same rules."""

import logging
import re
from dataclasses import dataclass

from reviewer import config, gitlab_client

# A command has to be typed, not merely mentioned. Rejecting a preceding word
# character or slash keeps a path like app/review/service.py from resetting the
# budget; rejecting a preceding backtick keeps a documentation mention from
# doing it -- including Sidorovich's own budget note, quote-replied by a human,
# which the author filter cannot catch because a human really did write it.
REVIEW_RE = re.compile(r"(?<![\w/`])/review\b", re.IGNORECASE)
# Trailing \b so "/sidorovich stopwatch" is not a kill switch.
STOP_RE = re.compile(r"(?<![\w/`])/sidorovich\s+stop\b", re.IGNORECASE)


def strip_quotes(note: str) -> str:
    """Drops blockquoted lines: quoting a command is not issuing one.

    Without this, replying to a comment that says /review re-runs the review,
    and quoting Sidorovich's budget note lifts the mute he just set.
    """
    return "\n".join(
        line for line in note.splitlines() if not line.lstrip().startswith(">")
    )


@dataclass(frozen=True)
class ReviewJob:
    project_id: int
    mr_iid: int
    force: bool
    command: str      # "review" | "mute"


def should_review(event_type: str, data: dict) -> ReviewJob | None:
    """Returns the job this event warrants, or None.

    force is True for a manual '/review' comment, which must re-run even though
    the diff itself is by definition unchanged. It is False for the automatic
    Merge Request Hook paths, which defer to the ledger.

    The kill switch (config.SIDOROVICH_ENABLED) is checked first, before any
    GitLab call: it must work even when GitLab itself is unreachable.
    """
    if not config.SIDOROVICH_ENABLED:
        # Logged, not silent: "the bot stopped commenting" must be answerable
        # from the container log without anyone guessing at the config.
        logging.info("SIDOROVICH_ENABLED is false; ignoring %s", event_type)
        return None

    attrs = data.get("object_attributes", {})

    if event_type == "Note Hook":
        if attrs.get("noteable_type") != "MergeRequest":
            return None
        note = strip_quotes(attrs.get("note") or "")
        if not (STOP_RE.search(note) or REVIEW_RE.search(note)):
            return None
        # The budget note ends with "кинь `/review`", and GitLab fires a Note
        # Hook for notes the bot creates through the API. Without this check
        # a bot-authored note containing either command re-triggers itself:
        # /review would clear its own mute via unmute_and_reset, and a
        # /sidorovich stop the bot could issue to itself would be a kill
        # switch an attacker (or a bug) could pull the bot's own strings on.
        # Fail closed when authorship cannot be established.
        bot = gitlab_client.bot_username()
        if not bot:
            logging.error("Ignoring note command: cannot tell whose comment this is")
            return None
        author = ((data.get("user") or {}).get("username") or "")
        if author.lower() == bot.lower():
            logging.info("Ignoring note command: it is Sidorovich's own comment")
            return None
        # Read after the author check: a malformed hook we were going to
        # ignore anyway must not raise KeyError and fail the whole webhook.
        project_id = data["project"]["id"]
        mr_iid = data["merge_request"]["iid"]
        # Checked before /review so a comment containing both silences the bot.
        if STOP_RE.search(note):
            return ReviewJob(project_id, mr_iid, False, "mute")
        return ReviewJob(project_id, mr_iid, True, "review")

    if event_type == "Merge Request Hook":
        action = attrs.get("action")
        if action in ("open", "reopen"):
            return ReviewJob(data["project"]["id"], attrs["iid"], False, "review")
        # 'update' fires on title, description and label edits too. GitLab sets
        # oldrev only when new commits arrived, so it is our new-commits signal.
        if action == "update" and attrs.get("oldrev"):
            return ReviewJob(data["project"]["id"], attrs["iid"], False, "review")
        return None

    return None


def classify(headers: dict, body: dict) -> dict:
    """`sidorovich event`: the job a saved webhook call warrants, as JSON.

    Header names are matched case-insensitively; Orca lower-cases them.
    """
    lowered = {str(k).lower(): v for k, v in (headers or {}).items()}
    event_type = lowered.get("x-gitlab-event") or ""
    if not event_type:
        # Orca may hand over the body alone. GitLab names the event in it too.
        event_type = {
            "merge_request": "Merge Request Hook", "note": "Note Hook",
        }.get((body or {}).get("object_kind"), "")
    try:
        job = should_review(event_type, body or {})
    except (KeyError, TypeError) as exc:
        logging.error("Ignoring malformed %s: %s", event_type or "event", exc)
        job = None
    if job is None:
        return {"action": "ignore", "event": event_type}
    # A merged or closed MR is not worth a run: GitLab's "Test" button replays
    # the project's last MR whatever its state, and /review works on any MR.
    # Mute still goes through, so the bot stays quiet if the MR is reopened.
    mr = (body or {}).get("merge_request") if event_type == "Note Hook" \
        else (body or {}).get("object_attributes")
    state = (mr or {}).get("state")
    if job.command == "review" and state and state != "opened":
        return {"action": "ignore", "event": event_type, "reason": f"MR is {state}"}
    return {
        "action": job.command,
        "project_id": job.project_id,
        "mr_iid": job.mr_iid,
        "force": job.force,
        "event": event_type,
    }
