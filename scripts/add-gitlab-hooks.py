#!/usr/bin/env python3
"""Add the Sidorovych Orca webhooks to GitLab projects.

Run it yourself in a terminal. It asks for a GitLab token with Maintainer
rights and the three Orca webhook URLs ("Copy URL" on each automation card)
at hidden prompts, and never prints them. Hooks that already exist with the
same URL are left alone, so running it twice is safe.

    python3 scripts/add-gitlab-hooks.py [project/path ...]
"""
import getpass
import json
import os
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

GITLAB_URL = os.environ.get("GITLAB_URL", "https://gitlab.traff.band").rstrip("/")
PROJECTS = [
    "monocms-core/monobrands",
    "monocms-core/monobrands_front",
    "dms-core/dms",
    "cfinder-core/cfinder",
    "monocms-core/mono-checker",
]
HOOKS = [  # (Orca card, event flag GitLab fires it on)
    ("MR events", "merge_requests_events"),
    ("MR /review", "note_events"),
    ("MR /sidorovich stop", "note_events"),
]
EVENT_FLAGS = (
    "push_events", "merge_requests_events", "note_events", "issues_events",
    "tag_push_events", "pipeline_events", "job_events", "wiki_page_events",
    "deployment_events", "releases_events", "confidential_issues_events",
    "confidential_note_events",
)


def api(token, method, path, data=None):
    body = urllib.parse.urlencode(data).encode() if data is not None else None
    req = urllib.request.Request(
        f"{GITLAB_URL}/api/v4{path}", data=body, method=method,
        headers={"PRIVATE-TOKEN": token},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read() or "null")


def glab_token():
    host = urllib.parse.urlparse(GITLAB_URL).hostname
    try:
        out = subprocess.run(
            ["glab", "config", "get", "token", "--host", host],
            capture_output=True, text=True, timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return out.stdout.strip() if out.returncode == 0 else ""


def main():
    projects = sys.argv[1:] or PROJECTS
    token = getpass.getpass(
        f"GitLab token (Maintainer on these projects) for {GITLAB_URL}, or Enter to use glab's login: "
    ).strip() or glab_token()
    if not token:
        sys.exit(f"No token: run `glab auth login --hostname {urllib.parse.urlparse(GITLAB_URL).hostname}` first.")
    urls = []
    for name, _ in HOOKS:
        url = getpass.getpass(f'URL from the Orca card "{name}": ').strip()
        if not url.startswith("https://"):
            sys.exit(f'"{name}": that does not look like an https URL; nothing was changed.')
        urls.append(url)
    if len(set(urls)) != len(urls):
        sys.exit("Two of the URLs are the same; copy each from its own card. Nothing was changed.")

    failed = False
    for project in projects:
        pid = urllib.parse.quote(project, safe="")
        try:
            existing = {h.get("url") for h in api(token, "GET", f"/projects/{pid}/hooks")}
        except urllib.error.HTTPError as e:
            print(f"{project}: cannot read hooks (HTTP {e.code}); skipped")
            failed = True
            continue
        for (name, flag), url in zip(HOOKS, urls):
            if url in existing:
                print(f"{project}: {name}: already there")
                continue
            data = {f: "false" for f in EVENT_FLAGS}
            data.update({
                "url": url, "name": f"Sidorovych: {name}", flag: "true",
                "enable_ssl_verification": "true",
            })
            try:
                api(token, "POST", f"/projects/{pid}/hooks", data)
                print(f"{project}: {name}: added")
            except urllib.error.HTTPError as e:
                print(f"{project}: {name}: failed (HTTP {e.code})")
                failed = True
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
