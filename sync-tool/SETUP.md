# Setup — logins and "Connect Gmail" on the cloud server

Everything runs in the Coolify container. Nobody needs to run anything on a Mac anymore:
each household member signs in to the app and connects their own Gmail with a button.

## 1. HTTPS (required)

Logins and Google's sign-in only work over `https://`. In Coolify, give the app a domain
(ideally one you own) with HTTPS enabled, and check that `https://<your-domain>` opens the app.

## 2. Environment variables in Coolify

| Variable | Value |
|---|---|
| `CARDPAY_SECRET_KEY` | A long random string (e.g. 40+ characters from a password manager). Encrypts Gmail tokens and birthdates in the database. **Keep it**: if it's lost or changed, everyone must reconnect Gmail and re-enter their birthdate. |
| `CARDPAY_PUBLIC_URL` | `https://<your-domain>` (no trailing slash) |
| `GOOGLE_CREDENTIALS_JSON` | The JSON of the **Web application** OAuth client from step 3 |
| `CARDPAY_SETUP_CODE` | Optional. Otherwise a one-time code is printed in the Logs on first start. |

Keep the persistent storage mount at `/data` (database, statements and per-member folders live there).

**Remove** these old variables once the owner account exists (they're read once, then unused):
`GOOGLE_TOKEN_JSON`, `CARDPAY_DOB`.

Not recommended: `CARDPAY_ALLOW_INSECURE_LOGIN=1` allows logins over plain http as a temporary
stopgap. Passwords would then travel unencrypted. Remove it as soon as HTTPS works.

## 3. Google Cloud: a Web application OAuth client

In https://console.cloud.google.com/ (same project as before, Gmail API already enabled):

1. **Google Auth Platform → Clients → Create client**
   - Application type: **Web application**
   - **Authorized redirect URIs → Add URI**: `https://<your-domain>/api/gmail/callback`
     (must match exactly: https, no trailing slash)
   - Create, then **Download JSON**, and paste its contents into `GOOGLE_CREDENTIALS_JSON` in Coolify.
2. **Google Auth Platform → Audience**
   - Publishing status: **In production** (click *Publish app*). In *Testing* mode Google's
     refresh tokens expire after 7 days and Sync would keep breaking.
   - Because the app isn't verified by Google, each person sees *"Google hasn't verified this app"*
     when connecting. Click **Advanced → Go to … (unsafe) → Continue**. This is expected for a
     private family app.
3. The old **Desktop app** client can be deleted after everyone has reconnected.

(Google renames these console menus from time to time; if a name differs, look for
"OAuth consent screen" / "Credentials".)

## 4. First start

1. Redeploy. Open **Coolify → Logs** and find the line
   `First run: open the app and create the owner account with setup code: …`
2. Open `https://<your-domain>`. The app shows **First-time setup**: enter that code and create
   the owner account.
   - On this first owner creation the server imports the old single-user data from `/data`
     (`state.json`, `annotations.json`, downloaded statements, and the old Gmail token/birthdate
     if those env vars were still set). Originals are kept as `*.pre-sqlite`.
3. **Settings → Gmail for statements**: enter your birthdate (it opens the statement PDFs;
   stored encrypted, never shown again), then **Connect Gmail**.
4. Tap **🔄 Sync**.

## 5. Add family members

Owner: **Settings → Household members → Invite someone** → choose **Member** (edits data and
connects their own Gmail) or **Viewer** (read-only) → send them the link (single use, 72 hours).
They open it, create a username and password, then do step 4.3–4.4 for their own Gmail.

The owner's Sync fetches every connected mailbox; a member's Sync fetches only their own.

## Local development

```
pip3 install -r requirements.txt
CARDPAY_SECRET_KEY=dev python3 sync_server.py
```
Open http://localhost:8787. Data goes to `sync-tool/data/` (gitignored). Plain http is allowed
on localhost, and Google accepts `http://localhost:8787/api/gmail/callback` as a redirect URI
if you add it to the client.
