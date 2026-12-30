# Gmail API setup (optional)

This Settings-only integration previews headers for at most 10 messages from
the connected Gmail inbox. It does not read bodies or attachments, send
messages, create a task source, import correspondence, or run a scheduled
sync. Existing Gmail IMAP/app-password connections remain separate. Each
workspace member can link one personal Google mailbox per workspace with
the same source permissions used by personal connections.

## Enable deliberately

1. In a dedicated Google Cloud project, enable the **Gmail API**, configure your Google
   OAuth consent screen, and create a dedicated **Web application** OAuth
   client for this integration. Do not reuse the Google Calendar client.
2. Declare only
   `https://www.googleapis.com/auth/gmail.metadata`. Google classifies it as
   restricted. Complete Google's verification/assessment requirements for
   your audience and handling of restricted data before public use. For a
   controlled test, configure the test audience and test accounts in Google
   Cloud; do not use real mailbox data in automated tests.
3. For local development register `http://localhost/settings/oauth/gmail/callback`
   and set `PUBLIC_BASE_URL=http://localhost`. For deployment register the exact HTTPS callback
   `https://<your-app-domain>/settings/oauth/gmail/callback`. Set
   `PUBLIC_BASE_URL` to the corresponding origin (no path), and
   `GMAIL_API_CLIENT_ID`, `GMAIL_API_CLIENT_SECRET` via deployment secrets.
   The normal encrypted vault also requires the configured `CREDENTIALS_KEY`. Only then set `GMAIL_API_ENABLED=true`. Default: **off**. No migration is
   required. If using multiple web processes, route both Gmail start and
   callback to the same process for the 10-minute pending OAuth attempt;
   state lives in a bounded process-local store. A restart or callback on
   another process fails closed: restart the sign-in from Settings.
4. Open **Settings → My connections → Gmail → Connect through Google**.
   Authentication/registration happens only on Google's site. The callback
   validates the exact permission, confirms the Gmail profile, then returns
   to the Gmail dialog. The UI only shows success after the scoped server
   state confirms it. Repeat sign-in reconnects the same mailbox; to change
   accounts, disconnect first.

The server performs only the provider requests needed for the flow: OAuth
exchange/refresh to Google's fixed token service, the Gmail profile,
and on explicit request one Inbox listing plus bounded message metadata.
Header previews are transient, not written to task context, correspondence
storage, or logs. The profile address is stored as the account binding;
secrets stay encrypted in the workspace connection vault. Do not enable
request/response-body tracing for the OAuth endpoints. Before enabling, strip
query strings on both callback paths (`/settings/oauth/gmail/callback` and the
`/web/settings/oauth/gmail/callback` alias) from Uvicorn, reverse-proxy, CDN and
tracing logs, because Google includes temporary authorization data. These
deployment defaults are not changed by this feature. Use Uvicorn
`--no-access-log` or equivalent path-specific filtering and, in the proxy,
log only the path (Nginx `$uri`, not `$request` or `$request_uri`) or disable
logging for those callback paths. Verify redaction with fictional query values
before testing against Google.

Disabling the flag blocks sign-in and reads, and does not erase already
stored grants. Disconnect erases the local encrypted grant in this workspace. To also
revoke it at Google, use your
[Google Account connections](https://myaccount.google.com/connections).
Google-side revocation can affect the same account's other workspaces and
clients in this Google Cloud project. Use a separate project from unrelated
integrations.

Official references: [Gmail scopes](https://developers.google.com/workspace/gmail/api/auth/scopes),
[Google web server OAuth](https://developers.google.com/identity/protocols/oauth2/web-server),
[Gmail profile](https://developers.google.com/workspace/gmail/api/reference/rest/v1/users/getProfile)
and [message metadata](https://developers.google.com/workspace/gmail/api/reference/rest/v1/users.messages/get).
