# Connecting your Gmail (one-time, about 5 minutes)

gmail-cleaner talks to Gmail through Google's official Gmail API. Google only lets an app use that API with an **OAuth client**, an ID Google issues for the app. Because this is a tool you run yourself, you create your own client in your own Google Cloud project. It's free, and it means no one else (including the author of this tool) ever has access to your mail.

**It costs nothing.** The Gmail API is free at any volume: Google only limits how fast an app may call it (the tool slows down to stay within that), and never bills for it. No billing account or payment card is needed. If Google Cloud offers a free trial or asks you to "activate a full account", you can skip it. If your project already has a billing account linked, you can disable billing for it (**Billing → My projects → ⋮ → Disable billing**) and the tool keeps working. gmail-cleaner uses nothing else from Google Cloud: no servers, storage or databases.

You only do this once. You don't need to try the tool: `gmail-cleaner demo` runs everything against a made-up mailbox.

> Google renames its console pages from time to time. If a name below doesn't match exactly, look for the closest one; the steps stay the same.

## 1. Create a project

1. Open <https://console.cloud.google.com/> and sign in with any Google account (it doesn't have to be the Gmail account you'll clean).
2. In the project picker at the top, choose **New project**, give it a name such as `gmail-cleaner`, and create it. Make sure it's selected.

## 2. Turn on the Gmail API

1. Go to **APIs & Services → Library**.
2. Search for **Gmail API**, open it, and click **Enable**.

## 3. Describe the app (the consent screen)

1. Go to **Google Auth Platform** (in older consoles: **APIs & Services → OAuth consent screen**) and click **Get started**.
2. **App name:** `gmail-cleaner`. **User support email:** your address.
3. **Audience:** choose **External**. (Internal is only for Google Workspace organisations.)
4. **Contact information:** your address. Agree to the policy and create.
5. Under **Audience → Test users**, click **Add users** and add the Gmail address you want to clean.

## 4. Create the client

1. Go to **Clients** (older consoles: **Credentials → Create credentials → OAuth client ID**).
2. **Application type: Desktop app**. Name it anything, and create it.
3. Click **Download JSON**.
4. Save the file as `~/.config/gmail-cleaner/credentials.json` and make it private:

```bash
mkdir -p ~/.config/gmail-cleaner
mv ~/Downloads/client_secret_*.json ~/.config/gmail-cleaner/credentials.json
chmod 600 ~/.config/gmail-cleaner/credentials.json
```

(Set `GMAIL_CLEANER_CONFIG` to keep it somewhere else.)

## 5. Sign in

```bash
gmail-cleaner auth
```

Your browser opens Google's sign-in page.

1. Choose the account you added as a test user.
2. Google shows **"Google hasn't verified this app"**. That's expected: it's your own app, which Google hasn't reviewed. Click **Continue**.
3. Allow the two permissions it asks for (below).

The browser then says you can close the tab. The sign-in is saved in `~/.config/gmail-cleaner/accounts/<email>.json` (mode 600), so you won't be asked again on this computer. Run `gmail-cleaner auth` again to add another Gmail account; `gmail-cleaner use EMAIL` switches between them.

This client (type **Desktop app**) is for the app on your computer. The hosted site needs a separate **Web application** client: see [Hosting](HOSTING.md#one-time-google-cloud-set-up-for-using-your-real-mailbox-on-the-site).

## What the tool is allowed to do

It asks for exactly two permissions:

| Permission | What it allows | What it doesn't allow |
|---|---|---|
| `gmail.modify` | read messages' headers and previews, change labels (archive, mark read, folders), move to Trash and back | **delete mail permanently**, send mail, change your account |
| `gmail.settings.basic` | create and remove filters (so a sender's future mail is filed automatically) | forwarding, delegation, or other account settings |

## Staying signed in

While the app's publishing status is **Testing**, Google expires the sign-in after **7 days**, so you'll run `gmail-cleaner auth` again about once a week. To avoid that:

1. In **Google Auth Platform → Audience**, click **Publish app** and confirm.
2. You don't need to submit it for verification. An app for your own use, with fewer than 100 users, keeps working unverified; you'll just keep seeing the "hasn't verified" screen when you sign in.

## Signing out

```bash
gmail-cleaner logout
```

This deletes the saved sign-in and revokes it at Google. You can also remove access at any time at <https://myaccount.google.com/permissions>.

## Troubleshooting

| Message | Fix |
|---|---|
| `no OAuth client file at …` | step 4: save the JSON file at that path |
| `access_denied` / "app is blocked" in the browser | step 3.5: add your address as a test user (or publish the app) |
| "Gmail API has not been used in project … or it is disabled" | step 2: enable the Gmail API in the same project |
| `invalid_grant` after a week | the Testing-mode sign-in expired: run `gmail-cleaner auth` again, or publish the app |
| the browser can't reach `127.0.0.1` | the sign-in page redirects to a temporary local address; run `auth` on the same computer as the browser |
