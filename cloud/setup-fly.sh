#!/usr/bin/env bash
# First deploy of the cloud version to Fly.io. Run it once, on your own computer, from anywhere:
#   flyctl auth login && cloud/setup-fly.sh [app-name]
# It creates the app, a 1 GB volume and two random passwords, deploys the code of this checkout, and prints what
# to enter in Anki and Claude. Region: REGION=lax cloud/setup-fly.sh (default sjc, San Jose).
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

echo "App $APP in $REGION, version $(git rev-parse --short HEAD)"
"$FLY" apps create "$APP"
sed -e "s/CHANGE-ME/$APP/g" -e "s/^primary_region = .*/primary_region = \"$REGION\"/" cloud/fly.toml.example > fly.toml
# Shown before the deploy, so that they are not lost if a later step fails.
cat <<TEXT

Save these two in your password manager now; they are not stored anywhere on this computer:
  Claude connector passphrase:  $PASSPHRASE
  Anki sync password:           $SYNC_PASSWORD   (user name: anki)

TEXT
"$FLY" volumes create anki_data --app "$APP" --region "$REGION" --size 1 --yes
printf 'CONNECTOR_PASSPHRASE=%s\nSYNC_USER=anki:%s\n' "$PASSPHRASE" "$SYNC_PASSWORD" |
  "$FLY" secrets import --app "$APP" --stage
"$FLY" deploy --remote-only --ha=false

cat <<TEXT

Deployed. Next, in this order:
  1. Anki on your computer: Preferences > Syncing > Self-hosted sync server: https://$APP.fly.dev/
     Sync, log in as anki with the sync password, choose Upload. For a trial, do this in a separate Anki profile.
  2. Claude: Settings > Connectors > Add custom connector: https://$APP.fly.dev/mcp
     Connect, and enter the connector passphrase.
TEXT
