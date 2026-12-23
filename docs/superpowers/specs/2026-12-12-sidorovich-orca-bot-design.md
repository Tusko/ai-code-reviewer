# Sidorovich as an Orca bot — design

Date: 2026-12-12
Status: approved 2026-12-13; implemented on `tusko/Sidorovych` (plan: `docs/superpowers/plans/2026-12-13-sidorovich-orca-bot.md`)
Host: Vitalii's Mac mini (Orca `--host local`)
GitLab: https://gitlab.traff.band, bot user `sidorovych` (Developer, not
Maintainer, so a project Maintainer adds the webhooks by hand)
Secrets: `~/.config/sidorovich/.env` (token `sidorovich-orca-bot`, scope `api`,
expires 2027-12-11); the bot's agent is denied Read on `~/.config/sidorovich/`
Test project: `monocms-core/mono-checker`

## Problem

Sidorovich today is a Docker app: Flask webhook → in-process queue →
per-file OpenRouter review (Sonnet 5) → Gemini voice rewrite → GitLab. It is
reached through a Cloudflare tunnel and billed on OpenRouter.

Two things are wrong with that:

1. **The reviewer cannot see the repo.** Each call gets one file's hunks.
   That is why `SYSTEM_PROMPT` has to forbid comments on anything off-screen
   (bans 1, 2 and 8), and why cross-file bugs are invisible.
2. **Three moving parts and two model bills** (review model and voice model)
   for what is one job.

The goal is to move the whole bot into an Orca bot on the Mac mini. Claude
Code runs on the owner's subscription, reviews in a real checkout with the
superpowers code-review skill, and writes in Sidorovich's voice itself.

## Goals

- GitLab webhooks reach an Orca bot directly. Docker, Flask, the queue, the
  Cloudflare tunnel and OpenRouter are all gone after cutover.
- Review is done by Claude Code with `superpowers:requesting-code-review`,
  in a checkout of the MR head, so it can read callers, tests and history.
- **Every guardrail from 2026-08-25 survives unchanged in behaviour:** the
  ledger, `MR_COMMENT_BUDGET`, `MAX_MR_FILES`, `MAX_SUGGESTIONS_PER_FILE`,
  `/review`, `/sidorovich stop`, hygiene and the kill switch. They stay
  deterministic Python, not prompt instructions.
- The 🔒 state note format doesn't change, so MRs already in flight keep
  their history across the cutover.

## Non-goals

- Re-tuning what counts as a finding. The bar from 9021b55 ("only what a
  senior would block on") carries over as is.
- Running on the MacBook, or on more than one host.
- Supporting a second LLM provider. If the subscription is unavailable, the
  bot is down. See Risks.

## Approach: Claude thinks, code guards

The LLM never talks to GitLab directly. It gets everything it needs from one
CLI command, and it hands back one file. A second CLI command does all the
posting, with the same charge-before-post / refund / settle logic
`review_merge_request` has today.

```
GitLab project webhook ──► Orca bot "Sidorovich" (Mac mini)
                              automation "MR events"    (webhook.call)
                              automation "MR commands"  (webhook.call)
                              │
                              ▼  one run = one Claude Code conversation
                           sidorovich event  <call body file>   → ignore | mute | review | roast
                           sidorovich plan   <project> <iid> [--force]
                              ├─ hygiene nag, oversized note, nothing-to-do, ledger GC   (posts, deterministic)
                              └─ JSON: base/head SHA, checkout path, fresh hunks, budget, voice brief
                           Claude: superpowers:requesting-code-review on the checkout
                              └─ writes runs/<id>/findings.json
                           sidorovich post   <project> <iid> runs/<id>/findings.json
                              └─ ledger/budget/anchor/group/cap → inline comments + summary   (deterministic)
                           sidorovich cleanup <project> <iid>
```

There is exactly **one** posting step per run, and it runs at the end. A run
that crashes, times out or gets confused anywhere before `post` posts
nothing and records nothing, so the next push retries it. This is the same
"absence of signal is never clean" rule the pipeline has now.

## Webhooks

Each reviewed GitLab project gets three webhooks, one per Orca automation
URL ("MR events", "MR /review", "MR /sidorovich stop"). The owner copies each URL from the automation card. Orca never prints
it, and nobody types it into a chat.

**MR events** (GitLab trigger: *Merge request events*)

```
--on "webhook.call
      where=\"headers.x-gitlab-event = Merge Request Hook\"
      where=\"body.object_attributes.action in open,reopen,update\"
      subject-from=body.object_attributes.url
      pick=body.project.id,body.project.path_with_namespace,body.object_attributes.iid,body.object_attributes.action,body.object_attributes.oldrev,body.object_attributes.source_branch"
```

`subject-from` on the MR URL folds a burst of pushes into the MR's unfinished
run. That replaces `queue.py`'s coalescing. The brief tells the bot what to do
with a folded event: after `post`, run `plan` again. The ledger makes the
second pass return only what is still unreviewed.

**MR /review** and **MR /sidorovich stop** (GitLab trigger: *Comments*,
both)

```
--on "webhook.call
      where=\"headers.x-gitlab-event = Note Hook\"
      where=\"body.object_attributes.noteable_type = MergeRequest\"
      where=\"body.user.username != sidorovych\"
      contains=\"/review\""          # the other: contains=\"/sidorovich stop\"
```

These are two automations, not one with two rules. An automation has one
webhook with one filter set, and a second `--on` silently replaced the first
(verified 2026-12-13). `contains="/"` would have worked as a single rule, but
it starts a full Claude session for every comment that contains a URL or a
path.

There is no `subject-from` here. Every `/review` is a deliberate human act.

The Orca filters are a cheap first pass. They are **not** the source of
truth. `sidorovich event` re-applies all of `should_review`: the kill
switch, `strip_quotes`, `REVIEW_RE`/`STOP_RE` with their backtick and path
guards, the `oldrev` check for pushes, and the fail-closed bot-author check.
It reads the full call body from the file Orca saves in the bot folder.
This logic is ported from `review_server.py` together with
`tests/test_webhook.py`.

**Authentication.** Orca strips credential headers, so `X-Gitlab-Token`
never reaches the bot. The automation URL itself is the secret: anyone who
has it can start a run. That's acceptable because a run can only do what the
CLI allows. The worst case is a forged event for a real MR, which costs one
review against that MR's budget. Don't put the URL anywhere public, and
rotate it if it leaks.

## The `sidorovich` CLI

A new entry point, `reviewer/cli.py` (logic in `reviewer/commands.py`).
`scripts/install-bot.sh` installs it, non-editable, into `<bot>/venv` and
links `sidorovich` into `/opt/homebrew/bin`. It reads `GITLAB_TOKEN`,
`GITLAB_URL` and the guardrail knobs from `~/.config/sidorovich/.env`
(mode 600), whose values override the process env, so the agent cannot
change a knob. Every subcommand prints a single JSON object to stdout and
logs to `<bot>/logs/sidorovich.log`. Exit codes: 0 done, 1 error (report an
outage), 2 refused (fix the input and retry). Input files must be inside the
bot folder. `SIDOROVICH_ENABLED=false` turns every writing command into a
no-op.

| Command | Does | Reuses |
|---|---|---|
| `event <file>` | Classifies a call body into `{action, project_id, mr_iid, force}`. | `should_review`, `strip_quotes`, `bot_username` |
| `mute <p> <iid>` | Sets the mute. | `mute_merge_request` |
| `plan <p> <iid> [--force]` | Everything `review_merge_request` does before drafting: ledger load (fail closed), mute, release-branch routing, hygiene, oversized, `keep_only`, `drop_known_hunks`, nothing-to-do. Checks out the MR. Returns the work list. | `pipeline.py` top half, `hygiene`, `ledger` |
| `post <p> <iid> <findings.json>` | Validates the file, maps findings to `Draft`s per file, then runs the existing posting loop, summary and budget-closing note. | `pipeline.py` bottom half, `post_draft`, `split_findings`, `snap_to_added` |
| `roast <p> <iid> <text-file>` | Posts the release/hotfix roast, with the fingerprint dedupe and budget charge. | `summarize_release_mr` minus the model call |
| `outage <p> <iid> <reason> [--force]` | The single free "couldn't review" note, once per outage. | `close_run` |
| `cleanup <p> <iid>` | Removes the MR's review worktrees and prunes runs older than 30 days. | — |

`pipeline.py` is split along its existing seam, which is the spot where the
draft pool starts:

- `prepare_review(..., act=True|False)` holds everything above it.
- `post_files` and `close_run` hold the loop below and the closing notes.
- `assemble_draft` holds the cap, snap and grouping that both paths share.

`review_merge_request` is rebuilt from these pieces, unchanged in behaviour,
so Docker keeps working through the cutover. `plan` calls
`prepare_review(act=True)`. `post` calls `prepare_review(act=False)` under
the lock to re-check against fresh state, and takes its drafts from the file
instead of `draft_file`.

**Dry run** (`SIDOROVICH_DRY_RUN=true`):

- The four GitLab writes are recorded into the command's `dry_posts`
  instead of being made.
- The ledger lives in `<bot>/dry-ledger/<project>-<iid>.marker` instead of
  the shared note. Reading the shared note would let Docker, which records
  every hunk first, starve the dry bot of anything fresh to compare.

### Concurrency

Two runs for the same MR can overlap. A push and a `/review` come in on
different automations, so Orca doesn't fold them together. `plan` and `post`
each take an exclusive `fcntl` lock on `<bot>/locks/<project>-<iid>`. `post`
re-reads the ledger under that lock, and drops any finding whose hunk has
been recorded since `plan` ran. It also re-checks the mute, so a
`/sidorovich stop` that lands mid-review still wins. Different MRs run in
parallel; their ledgers are separate notes.

### Checkout

`plan` maintains a bare mirror per project at
`<bot>/repos/<path_with_namespace>.git`. It fetches
`refs/merge-requests/<iid>/head` and runs
`git worktree add --detach <bot>/reviews/<p>-<iid>-<sha7> <head_sha>`. The token
goes in per command as an `http.extraHeader` and is never written to the
clone's config.

It then deletes `.claude/`, `CLAUDE.md`, `AGENTS.md` and `.mcp.json` from the
worktree. The run's working directory is the bot folder, so project settings
from the MR would not load anyway. Nested `CLAUDE.md` files would still be
pulled in as context when the agent reads files near them, though, so
deleting them is cheap insurance.

### `plan` output (review case)

```json
{ "action": "review",
  "checkout": "/…/reviews/42-117-a1b2c3d",
  "base_sha": "…", "head_sha": "…",
  "title": "MONO-1628: reuse browser tabs", "description": "…",
  "budget_remaining": 27, "max_suggestions_per_file": 5,
  "files": [ { "path": "app/tabs.py",
               "hunks": [ { "new_start": 40, "new_lines": 12, "added": [41,42,47] } ] } ],
  "voice": { "snark": true, "opener": "…", "instructions": "…" } }
```

`voice.instructions` is generated from `prompt.py`
(`build_review_voice_prompt` and the `SIDOROVICH_*` blocks), and `opener`
comes from `memes.review_opener_for`. The voice text stays in code, under
test, instead of being pasted into the bot's SOUL.md where it would drift.

### `findings.json` (agent → `post`)

```json
{ "head_sha": "…",
  "files": [
    { "path": "app/tabs.py", "status": "findings",
      "findings": [ { "line": 42, "severity": "BLOCKER",
                      "dry_body": "plain prose, ends with a *Fix:* fenced block",
                      "body": "the same, voiced (optional)" } ] },
    { "path": "app/util.py", "status": "clean" } ] }
```

Neither body carries a heading; `post` renders `**🔴 [BLOCKER]**` /
`**🟡 [SUGGESTION]**` from `severity`, so the text cannot claim a severity
it was not given. `post` also breaks `@mentions` outside code fences with a
zero-width space: the agent's text is shaped by MR content, and must not be
able to page `@all`.

`post` rejects the whole file, posts nothing, and exits non-zero in any of
these cases:

- the JSON is malformed;
- `head_sha` doesn't match the head that `plan` locked in;
- the severity isn't one of the allowed values;
- a BLOCKER has no `*Fix:*` fence.

A fresh file that's **missing** from `files` becomes an `error` outcome
rather than `clean`, and stays out of the ledger. A finding whose line
isn't in that file's fresh hunks is snapped to the nearest added line
(`snap_to_added`), the same as today. A finding for a path that isn't in the
plan is dropped and logged. The cap, grouping and comment budget then apply
exactly as they do in `draft_file`/`post_draft`.

## The review itself

The superpowers skill `requesting-code-review` is vendored, pinned at commit
`522986d`, into `bot/skills/requesting-code-review/` with its MIT LICENSE,
and installed to `<bot>/skills/` (Orca links `<bot>/.claude/skills` there). It's not installed as a user-level plugin, because an upstream update
or the owner's own plugin changes would otherwise silently change what
Sidorovich posts. Updating it is a deliberate commit.

The bot's run brief (in SOUL.md, written by this repo's setup script) is:

1. Run `sidorovich event` on the call file. If the action is `ignore`, stop.
   If it's `mute`, run `sidorovich mute` and stop.
2. Run `sidorovich plan`. If the action is anything other than `review` or
   `roast`, stop: `plan` already said whatever needed saying.
3. **Review.** Act as the coordinator of
   `superpowers:requesting-code-review`. Dispatch its reviewer subagent with
   `git -C <checkout>` for the range `base_sha..head_sha`. Use the MR title
   and description as `[DESCRIPTION]`, and the ticket key from the title as
   `[PLAN_OR_REQUIREMENTS]`. Add one instruction: report only on the
   `added` lines that `plan` listed, while reading anything for context.
4. **Calibrate.** Critical → `BLOCKER`. Important → `SUGGESTION`, but only
   with a concrete failing input. Drop Minor, Strengths and Recommendations.
   `SYSTEM_PROMPT` bans 3–7 still apply (no style, no questions, no hedging,
   no defensive checks, no restating). Bans 1, 2 and 8 are lifted, because
   the reviewer can now look. A file with nothing left is `clean`.
5. **Voice.** If `voice.snark` is true, rewrite each finding with
   `voice.instructions`, starting with `voice.opener`. The fences must be
   reproduced byte for byte; `post` checks this with
   `voice.preserves_findings` against the dry text, which the agent also
   includes as `dry_body`. If a rewrite fails the check, the dry text is
   posted instead.
6. Write `runs/<run-id>/findings.json`, then run `sidorovich post` and
   `sidorovich cleanup`.
7. Roast case: `plan` returns the commits and the roast prompt. Write the
   roast, then run `sidorovich roast`. `prefer_ukrainian`'s check runs inside
   `roast`, and a non-Ukrainian roast is refused with the reason, so the
   agent can try again once.
8. Never run `git push`, never edit the checkout, and never call the GitLab
   API or `glab`.

### Bot permissions (verified 2026-12-13 with three canary runs)

Orca starts every bot chat with `--dangerously-skip-permissions
--setting-sources=user,project,local`. So for this bot:

- **`permissions.allow`, `defaultMode` and `disableBypassPermissionsMode` in
  the bot folder do nothing.** Bypass stays on.
- **`permissions.deny` still works.** It's kept as a second layer: secrets,
  `~/.ssh`, Claude credentials, `curl`, `wget`, `glab`, `WebFetch` and
  `WebSearch`.
- **The real allowlist is a PreToolUse hook**,
  `bot/.claude/hooks/guard.py`, installed as
  `<bot>/.claude/hooks/guard.py`. It denies by default, and it also applies
  to subagent tool calls. It allows:
  - `Read`, `Glob` and `Grep` inside the bot folder, plus Orca's
    `agent-session-attachments/`, `chat-scratch/` and this bot's
    `bot-linked-skills/` folder, and the tool outputs Claude Code saves for
    this bot's own sessions under `~/.claude/projects/`;
  - `Write` and `Edit` only under `<bot>/runs/`;
  - `Bash` only for these commands:
    - `sidorovich <known subcommand>`, `orca bot memory` and
      `orca bot reply`. An argument that names an existing file outside the
      readable trees is refused, because these commands send text out;
    - `git -C <bot>/reviews/<checkout> <read-only subcommand>`, on the
      checkout's root only, since a subfolder could pose as a repo with its
      own config. Flags that write a file, run a program or read outside the
      checkout are refused (`-c`, `-O`, `--output`, `--ext-diff`,
      `--no-index`, `--contents` and similar), and `git diff` can't name an
      existing file outside `<bot>/reviews/` and `<bot>/runs/`;
    - `grep`, `cat`, `head`, `tail`, `ls` and `wc` with allowlisted flags,
      on absolute paths inside `<bot>/reviews/` or `<bot>/runs/`.

    In every command, shell operators (`; & | < >` and parentheses) and
    globs and braces must be quoted (`--include='*.py'`), `$` and backticks
    are allowed only inside single quotes (escaping them isn't enough), a
    word can't start with an unquoted `~` or `=`, and newlines are always
    refused;
  - `Task`, `Agent`, `SubagentHandback`, `TodoWrite`, `Skill` and
    `ToolSearch`.
  Everything else is denied, including `SendMessage`, because that tool can
  reach other Claude sessions on the Mac.
- **The hook command fails closed:** `python3 guard.py || exit 2`. The
  system `/usr/bin/python3` is 3.9, and a crash at import time used to exit
  with code 1, which doesn't block, so every tool call got through. Exit
  code 2 blocks.
- **The agent can't edit its own guard.** Edits to `settings.json` and
  `guard.py` are denied, and the canary confirmed it. The hook logs every
  denial to `<bot>/logs/guard.log`.
- **Consequence:** findings reach `post` as a file the agent writes under
  `runs/`, not through a heredoc, since `<` is refused.

The canonical copies live in this repo under `bot/.claude/`. The setup
script installs them, and they're under version control like everything
else.

## Cutover

1. Build the CLI behind `SIDOROVICH_DRY_RUN=true`. In this mode `post`,
   `roast` and `plan`'s notes print what they would post into the run's
   conversation and write nothing to GitLab, the ledger included.
2. Create the bot (`orca bot create --offer`, accepted by the owner on the
   Mac mini) and both automations. Point one test project's webhooks at it,
   alongside the existing Docker webhook.
3. Compare a week of dry runs against what Docker actually posted.
4. Flip dry run off for that project, and remove its Docker webhook. Then do
   the same for the other projects.
5. Once no project points at Docker: delete `review_server.py`, `queue.py`,
   `openrouter_client.py`, `ollama_client.py`, the model-calling half of
   `voice.py`, `Dockerfile`, `docker-compose.yml`, the tunnel config,
   `scripts/openrouter_check.py` and `scripts/setup-ollama-host.sh`. Update
   the README and `.env.example`.

During steps 2–4, both bots can see the same MR. They share the 🔒 ledger
note, and `post` holds the lock while Docker does not. Keep any one project
on exactly one live (non-dry-run) bot at a time.

## Risks

1. **The Mac mini is a single point of failure.** If it's asleep or
   rebooting, or Orca isn't running, webhooks are lost. GitLab retries a
   failed webhook only briefly. Mitigations: `pmset` with no sleep, Orca at
   login, and `orca serve --supervise` if the desktop app is not needed. A
   missed push is caught by the next push or by `/review`, because the ledger
   knows what was reviewed.
2. **Subscription limits.** Every team review draws on the owner's Pro/Max
   window, alongside their own sessions. A rate-limited run fails before
   `post` and posts nothing. The bot reports the failure in its Orca chat, not
   on the MR, which means no outage note on GitLab. That's a change from
   today's one-free-outage-note behaviour; it's **open question 2**.
3. **Prompt injection from MR content.** The diff, the description and the
   code are attacker-controlled text read by an agent with tools. The
   blast radius is bounded by the permission allowlist above: it can post
   only via `sidorovich post`, which caps and anchors everything, and it
   can't reach the network or write outside `runs/`. Orca also fences the
   event text as "information, not instructions".
4. **Upstream superpowers drift** is avoided by vendoring at a pinned
   commit.
5. **Review latency** goes from roughly a minute to several. The subagent
   reads the code instead of being handed a slice. Nothing waits on it
   synchronously, so this is acceptable.

## Open questions

1. ~~Does an Orca bot honour the folder's permissions?~~ **Resolved
   2026-12-13:** no. Bypass is forced, so the allowlist is enforced by the
   PreToolUse hook instead. See Bot permissions.
2. ~~Outage note on GitLab~~ **Decided 2026-12-12: yes.** A failed run posts
   today's single free "couldn't review" note through a new
   `sidorovich outage <p> <iid> <reason>` command (once per outage, using the
   ledger's `outage_reported` flag). The brief calls it on any failure
   before `post`. Silence reads as approval.
3. ~~Can multiple `--on webhook.call` rules share one URL?~~ **Resolved
   2026-12-13:** no. The last rule wins, so the commands are two
   automations.

## Testing

- Port `tests/test_webhook.py` → `tests/test_cli_event.py` (same cases,
  driven from saved GitLab payload files).
- `tests/test_cli_plan.py` and `tests/test_cli_post.py`: the existing
  `test_pipeline*.py` cases, re-pointed at the split. Every guardrail test
  that passes today must pass against `plan` and `post`.
- New for `post`: schema rejection, a `head_sha` mismatch, a missing file
  becomes `error` (not `clean`), a finding on an unlisted path is dropped, a
  mute that landed between `plan` and `post` wins, and a hunk recorded
  between `plan` and `post` is not re-posted. Also a voice fence mismatch,
  which falls back to `dry_body`.
- Lock test: two `post` runs against one MR produce no duplicate comment.
- Manual: the dry-run week in Cutover step 3.
