"""The file the Orca bot's agent hands to `sidorovich post`.

Everything the agent can get wrong is caught here, before anything is
posted. A malformed file is refused whole, so the agent can fix it and run
`post` again. A voice rewrite that lost a finding is not an error: that
finding goes out dry, the same as when the OpenRouter voice failed.
"""

import json
import logging
import re
from dataclasses import dataclass

from reviewer import config, prompt as prompt_mod
from reviewer.chat_types import FINDING_TAGS
from reviewer.voice import preserves_findings

HEADINGS = {
    "BLOCKER": "**🔴 [BLOCKER]**",
    "SUGGESTION": "**🟡 [SUGGESTION]**",
}
FENCE_RE = re.compile(r"```[\s\S]*?```")
# One finding is a few sentences and a fix. Anything near this is a dump.
MAX_BODY_CHARS = 6000
MAX_FINDINGS_PER_FILE = 40


class FindingsError(ValueError):
    """findings.json is unusable. Nothing may be posted from it."""


@dataclass(frozen=True)
class Finding:
    line: "int | None"
    severity: str
    text: str        # heading + body, ready to post
    voiced: bool     # False when the dry text is what goes out


@dataclass(frozen=True)
class Findings:
    head_sha: str
    # path -> findings; an empty tuple means the agent called the file clean.
    files: dict


def _require(cond: bool, msg: str) -> None:
    if not cond:
        raise FindingsError(msg)


def _choose_text(dry: str, voiced: str, where: str) -> "tuple[str, bool]":
    """The voiced body when it is safe to post, else the dry one."""
    if not config.SNARK or not voiced or voiced == dry:
        return dry, False
    if not preserves_findings(dry, voiced):
        logging.warning("%s: voice rewrite changed the fix; posting dry", where)
        return dry, False
    if prompt_mod.unusable_language(voiced):
        logging.warning("%s: voice rewrite is not Ukrainian; posting dry", where)
        return dry, False
    return voiced, True


def _finding(raw, where: str) -> Finding:
    _require(isinstance(raw, dict), f"{where}: a finding must be an object")
    line = raw.get("line")
    _require(
        line is None or (isinstance(line, int) and not isinstance(line, bool) and line > 0),
        f"{where}: line must be a positive integer or null",
    )
    severity = raw.get("severity")
    _require(severity in HEADINGS,
             f"{where}: severity must be one of {sorted(HEADINGS)}, got {severity!r}")
    dry = raw.get("dry_body")
    _require(isinstance(dry, str) and dry.strip(), f"{where}: dry_body is required")
    voiced = raw.get("body", "")
    _require(isinstance(voiced, str), f"{where}: body must be a string")
    for name, text in (("dry_body", dry), ("body", voiced)):
        _require(len(text) <= MAX_BODY_CHARS,
                 f"{where}: {name} is over {MAX_BODY_CHARS} characters")
        _require(not any(tag in text for tag in FINDING_TAGS),
                 f"{where}: {name} must not contain a [BLOCKER]/[SUGGESTION] "
                 "heading; post adds it from severity")
    if severity == "BLOCKER":
        _require("*Fix:*" in dry and FENCE_RE.search(dry),
                 f"{where}: a BLOCKER's dry_body must end with a *Fix:* fenced block")
    text, is_voiced = _choose_text(dry.strip(), voiced.strip(), where)
    return Finding(line, severity, f"{HEADINGS[severity]}\n\n{text}", is_voiced)


def parse(raw_text: str) -> Findings:
    try:
        data = json.loads(raw_text)
    except ValueError as exc:
        raise FindingsError(f"not valid JSON: {exc}") from exc
    _require(isinstance(data, dict), "top level must be an object")
    head = data.get("head_sha")
    _require(isinstance(head, str) and head.strip(), "head_sha is required")
    files = data.get("files")
    _require(isinstance(files, list), "files must be a list")

    out: dict = {}
    for n, entry in enumerate(files):
        where = f"files[{n}]"
        _require(isinstance(entry, dict), f"{where}: must be an object")
        path = entry.get("path")
        _require(isinstance(path, str) and path, f"{where}: path is required")
        where = f"{where} ({path})"
        _require(path not in out, f"{where}: listed twice")
        status = entry.get("status")
        if status == "clean":
            _require(not entry.get("findings"), f"{where}: clean but has findings")
            out[path] = ()
            continue
        _require(status == "findings",
                 f"{where}: status must be 'clean' or 'findings', got {status!r}")
        items = entry.get("findings")
        _require(isinstance(items, list) and items,
                 f"{where}: status 'findings' needs a non-empty findings list")
        _require(len(items) <= MAX_FINDINGS_PER_FILE,
                 f"{where}: more than {MAX_FINDINGS_PER_FILE} findings")
        out[path] = tuple(
            _finding(item, f"{where} findings[{i}]") for i, item in enumerate(items)
        )
    return Findings(head.strip(), out)


def load(path: str) -> Findings:
    try:
        with open(path, encoding="utf-8") as fh:
            return parse(fh.read())
    except OSError as exc:
        raise FindingsError(f"cannot read {path}: {exc}") from exc
