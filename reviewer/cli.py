"""Entry point for `sidorovich`, the Orca bot's CLI.

The env file is loaded before anything imports reviewer.config, which reads
the environment once at import. Its values override the process env, so the
agent that runs this command cannot change a guardrail knob by itself.
"""

import argparse
import json
import logging
import os
import sys

ENV_FILE = "~/.config/sidorovich/.env"
WRITING = {"mute", "plan", "post", "roast", "outage"}


def load_env_file(path: str) -> bool:
    try:
        with open(os.path.expanduser(path), encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return False
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip().removeprefix("export ").strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ[key] = value
    return True


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sidorovich")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("event", help="classify a saved webhook call")
    p.add_argument("file")

    for name in ("mute", "cleanup"):
        p = sub.add_parser(name)
        p.add_argument("project_id", type=int)
        p.add_argument("mr_iid", type=int)

    p = sub.add_parser("plan", help="gates, checkout and the work list")
    p.add_argument("project_id", type=int)
    p.add_argument("mr_iid", type=int)
    p.add_argument("--force", action="store_true", help="a human typed /review")

    p = sub.add_parser("post", help="post findings.json")
    p.add_argument("project_id", type=int)
    p.add_argument("mr_iid", type=int)
    p.add_argument("file")

    p = sub.add_parser("roast", help="post the release/hotfix roast")
    p.add_argument("project_id", type=int)
    p.add_argument("mr_iid", type=int)
    p.add_argument("file", nargs="?")
    p.add_argument("--force", action="store_true")
    p.add_argument("--digest", action="store_true",
                   help="post the plain commit list instead")

    p = sub.add_parser("outage", help="the one free couldn't-review note")
    p.add_argument("project_id", type=int)
    p.add_argument("mr_iid", type=int)
    p.add_argument("reason")
    p.add_argument("--force", action="store_true")
    return parser


def configure_logging(state_dir: str) -> None:
    handlers: list[logging.Handler] = []
    try:
        folder = os.path.join(state_dir, "logs")
        os.makedirs(folder, exist_ok=True)
        handlers.append(logging.FileHandler(os.path.join(folder, "sidorovich.log")))
    except OSError:
        pass
    stderr = logging.StreamHandler(sys.stderr)
    stderr.setLevel(logging.WARNING)
    handlers.append(stderr)
    logging.basicConfig(
        level=logging.INFO, handlers=handlers, force=True,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )


def main(argv: "list[str] | None" = None) -> int:
    args = build_parser().parse_args(argv)
    load_env_file(os.environ.get("SIDOROVICH_ENV_FILE", ENV_FILE))

    from reviewer import commands, config  # after the env file, on purpose
    configure_logging(config.STATE_DIR)
    if getattr(args, "project_id", None) in config.LIVE_PROJECTS:
        config.DRY_RUN = False  # this project is cut over; one process, one project
    logging.info("sidorovich %s dry_run=%s", " ".join(sys.argv[1:] if argv is None else argv),
                 config.DRY_RUN)

    try:
        if args.command in WRITING and not config.SIDOROVICH_ENABLED:
            code, result = 0, {"action": "stop", "reason": "SIDOROVICH_ENABLED is false"}
        elif args.command == "event":
            code, result = commands.cmd_event(args.file)
        elif args.command == "mute":
            code, result = commands.cmd_mute(args.project_id, args.mr_iid)
        elif args.command == "plan":
            code, result = commands.cmd_plan(args.project_id, args.mr_iid, args.force)
        elif args.command == "post":
            code, result = commands.cmd_post(args.project_id, args.mr_iid, args.file)
        elif args.command == "roast":
            code, result = commands.cmd_roast(
                args.project_id, args.mr_iid, args.file, args.force, args.digest,
            )
        elif args.command == "outage":
            code, result = commands.cmd_outage(
                args.project_id, args.mr_iid, args.reason, args.force,
            )
        else:
            code, result = commands.cmd_cleanup(args.project_id, args.mr_iid)
    except commands.Refused as exc:
        code, result = commands.REFUSED, {"action": "refused", "reason": str(exc)}
    except Exception as exc:  # the agent reads the reason and reports an outage
        logging.exception("sidorovich %s failed", args.command)
        code, result = commands.ERROR, {
            "action": "error", "reason": f"{type(exc).__name__}: {str(exc)[:300]}",
        }
    logging.info("-> %s %s", code, result.get("action"))
    json.dump(result, sys.stdout, ensure_ascii=False, indent=1)
    sys.stdout.write("\n")
    return code


if __name__ == "__main__":
    sys.exit(main())
