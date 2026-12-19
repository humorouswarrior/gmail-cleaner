# Hosting Gmail Cleaner

Gmail Cleaner runs on your own computer by default (`gmail-cleaner serve`, at http://127.0.0.1:8770). This page
covers the **hosted** version: one server on the internet, next to the other demos on the free Oracle VM, at
`https://gmail.130-210-42-157.sslip.io/`. Everything stays on free tiers: the Oracle Always Free VM, Groq's free
API tier, and Google's free Gmail API. No billing account is needed anywhere.

This page is for whoever runs the server. For using the hosted site (signing in, the public demo), see [Start and use](START-AND-USE.md#b-private-use-on-the-hosted-site).

The hosted site has two modes, both on the same server:

| | Public demo | Your real mailbox |
|---|---|---|
| Who | anyone with the link | only the Google accounts you list in `ALLOWED_EMAILS` |
| Mailbox | a private synthetic mailbox per visitor (fake Gmail, in the server's memory) | your Gmail, through Google sign-in |
| Lifetime | thrown away after 2 hours idle | sign-in lasts 24 hours on the site; Google asks you again every 7 days |
| AI | the cloud model, 40 requests a day per visitor, 400 a day in total | the cloud model, 200 requests a day |

## AI default: local on your computer, cloud only on the server

The app's own default is the **local model** (llama.cpp on your machine), and the hosted server doesn't change
that. Only the deployment's environment (`deploy/compose.yaml`) sets `LLM_DEFAULT_BACKEND=cloud`, because the
1 GB VM can't run a local model. On the hosted site the AI settings are fixed (the form shows them read-only, as
"set by the server"); nobody can change the model or see the key.

## One-time Google Cloud set-up (for using your real mailbox on the site)

Skip this section if you only want the public demo: without it the server starts in demo-only mode.

You already have a Google Cloud project with the Gmail API enabled (from [SETUP-GOOGLE.md](SETUP-GOOGLE.md)). The
desktop client you made there only works for the app on your computer. The website needs a **Web application**
client:

1. Open https://console.cloud.google.com/ and pick the same project.
2. **APIs & Services → OAuth consent screen** (now called **Google Auth Platform**):
   - **Audience**: keep the publishing status at **Testing**. Under **Test users**, add your Gmail address (and
     anyone else who should be able to sign in; up to 100).
   - **Branding → Authorized domains**: add `sslip.io` (see [About the sslip.io address](#about-the-sslipio-address)
     below if Google refuses it).
   - **Data access**: the scopes are `.../auth/gmail.modify` and `.../auth/gmail.settings.basic`, plus `openid` and
     `email`. They are the same as the desktop app's, plus the two that say which account signed in.
3. **APIs & Services → Credentials → Create credentials → OAuth client ID**:
   - Application type: **Web application**. Name: `Gmail Cleaner (hosted)`.
   - **Authorized redirect URIs**: add exactly `https://gmail.130-210-42-157.sslip.io/oauth/callback`. Leave
     **Authorized JavaScript origins** empty.
   - Create, then **Download JSON**. Save it as `~/.config/gmail-cleaner/web_client.json`, then run
     `chmod 600 ~/.config/gmail-cleaner/web_client.json`.

What to expect when you sign in:

- Google shows **"Google hasn't verified this app"**. That's expected for an app in Testing status: choose
  **Advanced → Go to Gmail Cleaner (unsafe)**. Only accounts on the Test users list get this far.
- Google ends a Testing app's sign-in after **7 days**, so once a week you click "Sign in with Google" again.
- Getting rid of both would need Google's verification of the Gmail scopes, which includes a paid security
  assessment. That's why the site stays in Testing with an allowlist.

### About the sslip.io address

`sslip.io` turns `130-210-42-157` into the VM's address, so no domain purchase is needed. Two things to know:

- **Google may refuse it as an authorized domain or redirect URI.** sslip.io isn't on the Public Suffix List, so
  Google treats `sslip.io` itself as the domain, and you don't own it. In Testing status this usually goes
  through. If the console rejects it, use a free DuckDNS name instead:
  1. Sign in at https://www.duckdns.org, create e.g. `yourname.duckdns.org`, and point it at `130.210.42.157`.
     DuckDNS answers for its sub-names too, so `gmail.yourname.duckdns.org` works.
  2. Authorized domain: `yourname.duckdns.org` (duckdns.org *is* on the Public Suffix List, so this name is yours).
     Redirect URI: `https://gmail.yourname.duckdns.org/oauth/callback`.
  3. Deploy with `SITE_BASE=yourname.duckdns.org` in front of the deploy command. Caddy gets a certificate for the
     new name by itself; the other demos keep their sslip.io names.
- **For your real mailbox, DuckDNS is the safer address anyway.** Every `*.sslip.io` site, including other people's,
  counts as the "same site" to a browser, so the SameSite cookie setting can't keep them apart. The app doesn't
  rely on it (see the threat model), but a name on the Public Suffix List gives that extra layer back.

## Deploying

From the repository on your computer (the same VM and ssh key as the other demos):

```sh
CLOUD_KEY_FILE=~/.config/cred-demo/groq_key \
ALLOWED_EMAILS=you@gmail.com \
deploy/deploy.sh ubuntu@130.210.42.157
```

What the script does:

- **Builds the image** on your computer and streams it to the VM over ssh.
- **Writes the secrets on the VM** as files only the container's user can read (uid 10001, mode 400):
  - the Groq key and the Web client's JSON are sent over ssh's input, never on a command line;
  - a fresh encryption key for stored sign-ins is made on the VM the first time, and never leaves it.
- **Adds the `gmail.` site to Caddy** and waits until `https://gmail.…/` answers.

Re-run the same command to update. Leaving out `ALLOWED_EMAILS`, or having no `web_client.json`, gives a demo-only
site. Before writing anything, the script checks that the client JSON lists this server's redirect URI.

Useful on the VM (`ssh -i ~/.ssh/oracle_cred ubuntu@130.210.42.157`):

```sh
cd ~/gmail-cleaner
sudo docker compose logs --tail 50     # JSON lines; addresses are hashed
sudo docker compose restart            # every demo sandbox starts over
```

To change who may sign in, re-run the deploy command with the new `ALLOWED_EMAILS` (comma-separated). Removing an
address takes effect on that person's very next click.

### Dependencies

The image's base is pinned by digest, and each Python dependency by version and SHA-256
(`deploy/requirements.lock`, installed with `pip --require-hashes`). To update them, edit the versions in
`deploy/lock.sh`, run it, test, and deploy.

## Threat model

The hosted app is a public internet service that can hold access to real Gmail accounts. The design assumes any
visitor, and any other website a signed-in user has open, may be hostile.

**What's worth protecting:**

- Google refresh tokens for the allowlisted accounts. They give `gmail.modify` access: read metadata, label,
  archive and trash, but never permanent deletion, sending or reading full bodies through the app.
- The cached metadata of those mailboxes (senders, subjects, sizes).
- The Groq API key, and the free-tier quotas shared with the other demos.
- The VM itself and the other services on it.

| Threat | Defence |
|---|---|
| A stranger signs in and uses the site on their own Gmail, or on someone else's | Only addresses in `ALLOWED_EMAILS` are accepted. The address must come from Google's verified `id_token`, with the audience, issuer, expiry and `email_verified` checked. Refused sign-ins are revoked at Google and never stored. The allowlist is checked on **every request**, so removing an address ends that session at once. Google's own Test users list is a second gate. |
| Forged or replayed sign-in (CSRF on the callback, code injection, mix-up) | Authorization code flow with **PKCE S256**. `state` is 256-bit, **single-use**, bound to the browser session that started it, and expires in 10 minutes. The redirect URI is fixed in the config and checked against the client file at start. After sign-in the browser is only ever sent to `/`, so the site can't be used as an open redirect. |
| Session theft or fixation | The session id is 256-bit random and sent only in a `__Host-gc` cookie: HttpOnly (no script can read it), Secure, SameSite=Lax, Path=/, no Domain, so sibling sites can't plant one. The server keeps only its SHA-256 hash. A **new id at sign-in**. Signed-in sessions end after 2 h idle or 24 h at most; sign-out removes the session on the server. |
| Cross-site requests from other sites, including other `*.sslip.io` sites | Every API call needs the session's CSRF token in the `X-GC-Token` header, which only our own page can read. Every POST also needs an `Origin` equal to the site's, or `Sec-Fetch-Site: same-origin` when the browser sends `Origin: null`. |
| Script injection (XSS) stealing data or acting as the user | Strict Content-Security-Policy: scripts only from the site itself, no inline script, `frame-ancestors 'none'`, `form-action 'none'`, `base-uri 'none'`. The page builds everything with text nodes, never HTML from mail. Also: `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, and a restrictive Permissions-Policy. HSTS is sent by Caddy and the app. |
| DNS rebinding or Host header tricks | Requests are answered only for the configured host name (`GMAIL_CLEANER_HOSTS`). |
| Server-side request forgery through unsubscribe links (an email's `List-Unsubscribe` pointing at the VM's other services or cloud metadata) | One-click unsubscribe from real mail goes only to `https://` addresses that resolve entirely to public IPs, with redirects off. Plain-http unsubscribe is allowed only to a demo sandbox's **own** in-process fake server. The process-wide test switch for it is refused at start. Endpoints that fetch a URL named in the request (the local-model list) are switched off. |
| A visitor changing the server itself | Hosted mode refuses: AI settings and the key, the background-timer endpoints, the desktop sign-in flow, and account switching. |
| One visitor seeing another's data | Each demo session gets its own fake Gmail server and its own cache file in its own folder (mode 700). Signed-in accounts each have a folder named by the address's SHA-256, holding that account's cache and encrypted token. A request can only reach the session its cookie names, and the CSRF token is per session. |
| Demo users touching real Gmail | A demo sandbox's Gmail client talks only to its fake server on 127.0.0.1, through a plain HTTP session with no Google credentials at all. |
| Stolen disk or backup | Refresh tokens are encrypted with Fernet (AES-128-CBC with HMAC-SHA256). The key is in a separate file, readable only by the container's user and never copied off the VM. Token files are mode 600 and their folders 700. Caches hold metadata only, never message bodies. |
| Secrets in logs | The log is JSON lines of events (start, sandbox, signin, signout, error) with addresses and ids **hashed**. No tokens, codes, mail or full addresses are logged. |
| Error messages leaking internals | Unexpected errors reach the visitor as "something went wrong (reference abc123)"; the details stay on the server, logged by type and reference. Sign-in problems show a plain page, with no stack traces and no debug pages. |
| Abuse and cost (the AI quota, CPU, memory) | Rate limits per client address: 600 API calls a minute, 30 AI calls per 10 minutes, 6 new sandboxes an hour, 10 sign-in steps per 10 minutes. Daily AI caps per demo session (40), per account (200) and for all demo visitors together (400); these survive restarts. At most 20 sandboxes (about 6 MB each); the least recently used idle one is dropped first. Requests over 1 MB are refused. The client address is taken only from the last `X-Forwarded-For` hop, which our Caddy writes. |
| A compromised dependency or container escape | The image is pinned by digest and the dependencies by hash. The container runs as a non-root user with a read-only filesystem, all Linux capabilities dropped and `no-new-privileges`, under memory (300 MB) and process limits. Only Caddy can reach it, over the internal Docker network. |
| Missing or broken secrets | **Fail closed**: if the allowlist, the Web client file (or its redirect URI) or the token key is missing or invalid, Google sign-in is switched off and only the demo runs. |

**Known limits:**

- An app in Testing status shows Google's "unverified app" screen, and sign-ins expire after 7 days.
- Sessions live in the server's memory, so a restart signs everyone out. Stored tokens remain, so signing in
  again is quick.
- Anyone who controls the VM can read the token key and the tokens. The VM's ssh key is the most important
  secret here.
- Rate limits are per process and per address. A determined attacker with many addresses can still use up the
  demo's AI allowance for the day; the cap keeps that from becoming a bill.
