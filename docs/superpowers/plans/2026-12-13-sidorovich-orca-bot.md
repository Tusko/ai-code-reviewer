# Sidorovich as an Orca bot — implementation plan

Spec: `docs/superpowers/specs/2026-12-12-sidorovich-orca-bot-design.md`
Branch: `tusko/Sidorovych`. Docker keeps running off `main` until cutover, so
`review_merge_request` must behave exactly as before at every step.

## Ground rules

- Every step ends with the full suite green (`.venv/bin/python -m pytest`).
- No behaviour change to the Docker path. The refactor is pure extraction;
  the existing 401 tests are the proof.
- Nothing here talks to GitLab for real except the manual dry-run check in
  step 9, which reads only.

## Steps

1. **Split `pipeline.py` at the draft seam.**
   - `prepare_review(project_id, mr_iid, force, act=True) -> Prepared`
     holds everything above the draft pool. With `act=False` it posts and
     saves nothing (used by `post` and `outage` to re-check under the lock).
   - `post_files(prep, mr_iid, produce, gate=None) -> list[FileOutcome]`
     holds the charge / post / refund / settle loop and the closing notes.
     `produce(i, file_diff, charge)` returns a `FileOutcome`.
   - `review_merge_request` becomes prepare → thread pool → `post_files`,
     still calling `review_file` so existing patches keep working.
   - `draft_findings(file_diff, findings)` builds a `Draft` from
     agent findings with the same BLOCKER-first cap, snap and per-hunk
     grouping as `draft_file`.

2. **Dry run.** `config.DRY_RUN` (`SIDOROVICH_DRY_RUN`). In dry run:
   - the four GitLab writes in `gitlab_client` record into `DRY_POSTS`
     instead of calling the API;
   - `LedgerStore.load` returns a `LocalLedgerStore` that keeps the ledger
     in `<state>/ledger/<project>-<iid>.json`. A dry bot then behaves
     incrementally, like the live one, without reading the shared note
     that Docker writes (otherwise Docker would always look first and the
     dry bot would never see a fresh hunk).

3. **`reviewer/events.py`.** Move `REVIEW_RE`, `STOP_RE`, `strip_quotes`,
   `ReviewJob` and `should_review` out of `review_server.py`, which
   re-exports them. `classify(headers, body)` wraps it for the CLI.

4. **`reviewer/findings.py`.** Parse and validate `findings.json`; render
   headings; voice check (`preserves_findings` + `unusable_language`), with
   fallback to `dry_body`.

5. **`reviewer/checkout.py`.** Bare mirror per project, fetch of the MR head
   and target branch with the token passed through `GIT_CONFIG_*` env (never
   argv, never config), detached worktree, deletion of agent config files,
   cleanup.

6. **`reviewer/cli.py`.** `event`, `mute`, `plan`, `post`, `roast`,
   `outage` and `cleanup`. It loads `~/.config/sidorovich/.env` (overriding
   the process env) before importing `reviewer.config`. A `fcntl` lock is
   held per MR. Output is one JSON object on stdout; the exit code is
   non-zero on refusal.

7. **Packaging.** `pyproject.toml` with a `sidorovich` console script.

8. **Bot assets.**
   - `bot/SOUL.md` holds the run brief.
   - The vendored `requesting-code-review` skill is pinned to a commit and
     ships with its LICENSE.
   - `scripts/install-bot.sh` builds the venv in `<bot>/venv` from a
     non-editable install, links `sidorovich` onto PATH, and installs
     `.claude/` and SOUL.md.

9. **Live checks.**
   - Canary run: the bot can run `sidorovich` and nothing else new.
   - `sidorovich plan` in dry run against a real `mono-checker` MR. This
     only reads GitLab.

10. **Automations.**
    - Create "MR events" and "MR commands", and answer open question 3.
    - The owner then copies the URLs into the `mono-checker` webhooks.

## Tests

- `tests/test_events.py` covers the `should_review` cases through
  `classify`. `tests/test_webhook.py` stays as it is, since Docker still
  uses it.
- `tests/test_cli_post.py` covers schema rejection, `head_sha` mismatch,
  a missing file → `error`, an unlisted path dropped, mute between plan and
  post, a hunk recorded between plan and post, voice fallback, and the
  double-`post` lock.
- `tests/test_cli_plan.py` covers the guardrail paths through
  `prepare_review` (oversized, nothing to do, mute, hygiene, release).
- `tests/test_findings.py` and `tests/test_checkout.py` cover their
  modules. `test_checkout.py` uses a local git repo as the remote.
