#!/bin/sh
# Starts the Card Notes & Pay server in the container. Everything that must survive
# redeploys (SQLite database, per-member statement folders, the generated key if
# CARDPAY_SECRET_KEY isn't set) lives on the /data volume — see CARDPAY_DATA_DIR.
#
# Secrets come from env vars set in the Coolify dashboard, never from git:
#   CARDPAY_SECRET_KEY       encrypts Gmail tokens + birthdates in the database (required in production)
#   GOOGLE_CREDENTIALS_JSON  Google OAuth client of type "Web application" (for Connect Gmail)
#   CARDPAY_PUBLIC_URL       e.g. https://cards.example.com (exact redirect-URI base)
#   CARDPAY_SETUP_CODE       optional fixed first-run code (otherwise printed to the log)
# Legacy, read once when the owner account is created and then no longer needed:
#   CARDPAY_DOB, GOOGLE_TOKEN_JSON
set -e
cd "$(dirname "$0")"

export CARDPAY_DATA_DIR="${CARDPAY_DATA_DIR:-/data}"
mkdir -p "$CARDPAY_DATA_DIR"

if [ -z "$CARDPAY_SECRET_KEY" ]; then
  echo "[entrypoint] WARNING: CARDPAY_SECRET_KEY is not set — a key will be generated on the /data volume." >&2
fi

# Non-secret settings only. (The birthdate and tokens are no longer written to disk.)
cat > config.json <<EOF
{
  "since": "${CARDPAY_SINCE:-2026/01/01}",
  "app_dir": "/app",
  "port": ${CARDPAY_PORT:-8787},
  "github_push": {
    "enabled": ${GITHUB_PUSH_ENABLED:-false},
    "token": "${GITHUB_PUSH_TOKEN}",
    "gist_id": "${GITHUB_GIST_ID}"
  }
}
EOF

# Old symlinks from the single-user layout point into /data; they're not used anymore.
rm -f statements annotations.json token.json state.json credentials.json

exec python3 sync_server.py
