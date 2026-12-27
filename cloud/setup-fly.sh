#!/usr/bin/env bash
# First deploy of the cloud version to Fly.io. Run it once, on your own computer, from anywhere:
#   flyctl auth login && cloud/setup-fly.sh [app-name]
# It creates the app, a 1 GB volume and two random passwords, deploys the code of this checkout, and prints what
# to enter in Anki and Claude. Region: REGION=lax cloud/setup-fly.sh (default sjc, San Jose).
# CLAUDE_ONLY=1 cloud/setup-fly.sh leaves out the sync server: the server then holds the only copy of the cards, and
# they get in and out as files at https://<app>.fly.dev/transfer.
set -euo pipefail
cd "$(dirname "$0")/.."

FLY=$(command -v flyctl || command -v fly || echo "$HOME/.fly/bin/flyctl")
[ -x "$FLY" ] || { echo "flyctl is missing. Install it: brew install flyctl"; exit 1; }
[ ! -e fly.toml ] || { echo "fly.toml already exists: this checkout is set up. To update: $FLY deploy --remote-only --ha=false"; exit 1; }
"$FLY" auth whoami >/dev/null || { echo "Sign in first: $FLY auth login"; exit 1; }
if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
  echo "There are uncommitted changes. Commit or undo them, so that you know which version is deployed."; exit 1
fi

random() { LC_ALL=C tr -dc 'a-km-z2-9' < <(openssl rand 4096) | cut -c "1-$1"; }
APP=${1:-anki-$(random 10)}
REGION=${REGION:-sjc}
PASSPHRASE=$(random 32)
SYNC_PASSWORD=$(random 32)
BACKUP_TOKEN=$(random 32)
CLAUDE_ONLY=${CLAUDE_ONLY:-}

echo "App $APP in $REGION, version $(git rev-parse --short HEAD)"
"$FLY" apps create "$APP"
sed -e "s/CHANGE-ME/$APP/g" -e "s/^primary_region = .*/primary_region = \"$REGION\"/" cloud/fly.toml.example > fly.toml
# Shown before the deploy, so that they are not lost if a later step fails.
cat <<TEXT

Save these in your password manager now; they are not stored anywhere on this computer:
  Claude connector passphrase:  $PASSPHRASE
  Backup token (can only read): $BACKUP_TOKEN
TEXT
[ -n "$CLAUDE_ONLY" ] || echo "  Anki sync password:           $SYNC_PASSWORD   (user name: anki)"
echo
"$FLY" volumes create anki_data --app "$APP" --region "$REGION" --size 1 --yes
{
  printf 'CONNECTOR_PASSPHRASE=%s\nBACKUP_TOKEN=%s\n' "$PASSPHRASE" "$BACKUP_TOKEN"
  [ -n "$CLAUDE_ONLY" ] || printf 'SYNC_USER=anki:%s\n' "$SYNC_PASSWORD"
} | "$FLY" secrets import --app "$APP" --stage
"$FLY" deploy --remote-only --ha=false

echo
echo "Deployed. Next, in this order:"
if [ -n "$CLAUDE_ONLY" ]; then
  cat <<TEXT
  1. Anki on your computer: File > Export, "Anki Collection Package (.colpkg)". Open https://$APP.fly.dev/transfer,
     enter the connector passphrase, and import the file.
TEXT
else
  cat <<TEXT
  1. Anki on your computer: Preferences > Syncing > Self-hosted sync server: https://$APP.fly.dev/
     Sync, log in as anki with the sync password, choose Upload. For a trial, do this in a separate Anki profile.
TEXT
fi
cat <<TEXT
  2. Claude: Settings > Connectors > Add custom connector: https://$APP.fly.dev/mcp
     Connect, and enter the connector passphrase.
TEXT
