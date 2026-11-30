# Store privacy answers and public-launch checklist

Draft answers for Apple's **App Privacy** questions and Google Play's **Data safety** form, based on what the
app does as of 30 Nov 2026 (login, shared household data, per-member Gmail connect). Re-check before each
submission. Phase 4 (slip photos) and Phase 7 (iPhone features) add rows, marked *(later)* below.

Public pages (served by the app):

| Page | URL | Used for |
|---|---|---|
| Privacy Policy | https://cardnotespay.com/privacy.html | App Store, Google Play, Google OAuth consent screen |
| Terms of Service | https://cardnotespay.com/terms.html | Google OAuth consent screen (optional), store listings |
| Account deletion | https://cardnotespay.com/delete-account.html | Google Play "Delete account URL" (required when accounts can be created) |

## Google Play: Data safety

- Does your app collect or share any of the required user data types? **Yes**
- Is all user data encrypted in transit? **Yes** (HTTPS only)
- Do you provide a way for users to request that their data is deleted? **Yes**: in-app *(Phase 7: Settings → Delete my account)* and the web URL above.
- Shared with third parties: **No** (Oracle hosting and Google's API are service providers / the data source, not "sharing").

| Data type (Play category) | Collected | Optional? | Purpose | Notes |
|---|---|---|---|---|
| Personal info → Name | Yes | Required | Account management, App functionality | Display name |
| Personal info → Email address | Yes | Optional | App functionality | Gmail address, only if Gmail is connected |
| Personal info → User IDs | Yes | Required | Account management | Username |
| Personal info → Other info | Yes | Optional | App functionality | Date of birth, only to open statement PDFs (encrypted) |
| Financial info → Other financial info | Yes | Required | App functionality | Card nicknames + last 4 digits, statement amounts, transactions, installments, income |
| Messages → Emails | Yes | Optional | App functionality | Card-issuer statement emails (read-only Gmail) |
| Photos and videos → Photos | Yes | Optional | App functionality | Card QR images the user adds; slip photos *(later, Phase 4)* |
| App activity, Location, Contacts, Device IDs, Web history | **No** | | | No analytics or ads SDKs |

Processed ephemerally? No (stored on the server). Used for ads/marketing/analytics? **No.**

## Apple: App Privacy (nutrition label)

"Data Used to Track You": **None.** No tracking, no third-party ads or analytics.

"Data Linked to You", all for purpose **App Functionality** (plus *Account*-related purposes where shown):

| Apple category → type | Notes |
|---|---|
| Contact Info → Name | Display name |
| Contact Info → Email Address | Gmail address, if connected |
| Financial Info → Other Financial Info | Statements, transactions, installments, income |
| User Content → Emails or Text Messages | Statement emails read from Gmail |
| User Content → Photos or Videos | Card QR images; slip photos *(later)* |
| User Content → Other User Content | Notes |
| Identifiers → User ID | Username |
| Sensitive Info | Date of birth isn't listed by Apple as "sensitive"; declare it under **Other Data** with an explanation |

"Data Not Linked to You": none.

## Public-launch checklist

Before the pages go live (next push):
- [ ] Replace `[OPERATOR NAME]` in `privacy.html`, `terms.html`, `delete-account.html` with the operator's legal name.
- [ ] Make `privacy@cardnotespay.com` receive mail (email forwarding for the domain), and test it.

Before App Store / Google Play submission:
- [ ] **In-app account deletion** (Apple guideline 5.1.1(v); Google Play account-deletion policy): Phase 7 builds it. Until then the web form is the only path.
- [ ] A way to **export your data** (supports the PDPA portability right; Settings already has Excel/JSON export of the device's data, so confirm it covers everything).
- [ ] **Google OAuth verification for the restricted Gmail scope** (`gmail.readonly`): required beyond 100 users. Includes Google's review of the privacy policy, a demo video, and a yearly third-party security assessment (CASA). Until verified, sign-in shows the "unverified app" screen and is capped at 100 users.
- [ ] Reviewer demo account with sample data (no real Gmail) for Apple and Google review.
- [ ] Add the Terms URL to Google Auth Platform → Branding ("Application terms of service link").
- [ ] Re-check these answers if new features add data types (slip photos, notifications, widgets).
- [ ] Consider a lawyer review for the Thai PDPA notice (e.g. lawful-basis wording, cross-border transfer) before a large public launch.
