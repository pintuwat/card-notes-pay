# Cardpay Gmail Sync

Reads your credit-card e-statement emails from Gmail, unlocks the password-protected
PDFs, extracts each card's **Total Payment Due** per month, and feeds it to the
**Card Notes & Pay** app.

## Runs 24/7 in the cloud, with logins

The server runs in the same Coolify container that serves the app (repo-root `Dockerfile`).
**Setup steps: see [SETUP.md](SETUP.md).**

- `sync_server.py` serves only the app shell (index, js, css, icons) plus a JSON API.
  Every API call needs a login; roles are owner / member / viewer.
- `store.py` keeps everything in SQLite at `/data/app.db`: accounts, sessions, invites,
  the shared household data, and each member's Gmail token + birthdate (encrypted with
  `CARDPAY_SECRET_KEY`).
- `gmail_web.py` is the in-app **Connect Gmail** flow (Google OAuth for web apps, read-only).
- Sync runs `fetch_statements.py` + `parse_statements.py` once per connected member, in
  `/data/users/<id>/statements`, with the token passed by env (never written to disk), then
  merges everyone's statements into one household view.

## Running/debugging locally (optional)

```
CARDPAY_SECRET_KEY=dev python3 sync_server.py
```
Then open `http://localhost:8787`; data goes to `sync-tool/data/` (gitignored). See the
"Local development" part of SETUP.md.

### Or: one-off command line (produces a file to import)
```
./sync.sh
```
It will:
1. fetch statement emails from the card issuers (KBANK, CardX/SCB, ttb, KTC, Krungsri, Central The 1),
2. ask your birthdate (used only in memory to derive the PDF passwords — never stored),
3. write **`~/Downloads/cardpay-mydata.json`**.

Then in the app: **⚙ Settings → Import (.json)** → pick that file.

Run the steps manually if you prefer:
```
python3 fetch_statements.py                 # downloads PDFs to ./statements/
CARDPAY_DOB=DD/MM/YYYY python3 parse_statements.py   # -> ~/Downloads/cardpay-mydata.json
```

## How passwords work
Every issuer locks the PDF with your birthdate in its own format. They are all derived
from one date (`CARDPAY_DOB`):

| Issuer | Format | Example (23 May 1996) |
|---|---|---|
| KTC | ddMmmyy | `23May96` |
| KBANK, CardX/SCB | DDMMYYYY | `23051996` |
| ttb, Krungsri, Central The 1 | ddMmmyyyy | `23May1996` |

## Notes / limits
- Syncs stay fast as statements pile up: `parse_statements.py` caches each PDF's parsed
  result in `statements/_parse_cache.json` (keyed by file contents, email metadata and the
  parser/library versions) and `fetch_statements.py` skips emails it already stored. Only
  new statements are parsed/downloaded; delete the cache file to force a full re-parse.
- The app stores **Total Payment Due** per card per month (what you owe that statement).
- Krungsri / Central The 1 may only appear when you request a statement copy (they don't
  always email monthly e-statements to this address).
- Non-card mail (mutual funds, savings accounts, brokerage, installment receipts, NCB
  letters) is automatically skipped.
- `import` **replaces** the app's data with this file. Edits you make in the app
  (notes, QR images) are not preserved across a re-import — re-import is for refreshing
  the statement numbers.

## Security
- `.gitignore` blocks `credentials.json`, `token.json`, `statements/`, and `*.json`
  from being committed. This folder is **not** part of the public app repo.
- In the cloud deployment, the same secrets live as environment variables in the
  Coolify dashboard instead of as local files — they still never go into git or the
  Docker image.
- Gmail scope is **read-only**. Token can be revoked anytime at
  https://myaccount.google.com/permissions
