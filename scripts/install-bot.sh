#!/usr/bin/env bash
# Installs or updates the Sidorovych Orca bot from this checkout.
#
# Safe to rerun: it rebuilds the CLI from the current code (not an editable
# install, so editing the repo does not change the live bot until you rerun
# this), and copies the guard, settings, skill and SOUL.md into the bot folder.
# Secrets are not touched: they live in ~/.config/sidorovich/.env.
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
BOT="${SIDOROVICH_BOT_DIR:-$HOME/.orca/bots/sidorovych}"
PY="${PYTHON:-/opt/homebrew/bin/python3.12}"
LINK="${SIDOROVICH_LINK:-/opt/homebrew/bin/sidorovich}"
ENV_FILE="$HOME/.config/sidorovich/.env"

[ -d "$BOT" ] || { echo "No bot folder at $BOT. Create the bot in Orca first." >&2; exit 1; }
[ -f "$ENV_FILE" ] || echo "warning: $ENV_FILE is missing; the CLI cannot reach GitLab" >&2

"$PY" -m venv "$BOT/venv"
"$BOT/venv/bin/pip" install --quiet --disable-pip-version-check "$REPO"
# The wheel build leaves these behind in the repo.
rm -rf "$REPO/build" "$REPO"/*.egg-info
ln -sf "$BOT/venv/bin/sidorovich" "$LINK"

install -d -m 755 "$BOT/.claude/hooks" "$BOT/runs" "$BOT/logs" "$BOT/reviews" \
    "$BOT/repos" "$BOT/locks" "$BOT/skills"
install -m 644 "$REPO/bot/.claude/settings.json" "$BOT/.claude/settings.json"
install -m 755 "$REPO/bot/.claude/hooks/guard.py" "$BOT/.claude/hooks/guard.py"
rm -rf "$BOT/skills/requesting-code-review"
cp -R "$REPO/bot/skills/requesting-code-review" "$BOT/skills/"
install -m 644 "$REPO/bot/SOUL.md" "$BOT/SOUL.md"

"$LINK" --help >/dev/null
echo "Installed: $LINK -> $BOT/venv/bin/sidorovich"
echo "Dry run: $(grep -c '^SIDOROVICH_DRY_RUN=true' "$ENV_FILE" 2>/dev/null || true) (1 = on)"
