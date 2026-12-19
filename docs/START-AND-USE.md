# Start and use Gmail Cleaner

This is the main guide. It covers the three ways to run Gmail Cleaner, then a tour of the app, then AI, the command bar and troubleshooting.

| | **A. On your computer** | **B. Hosted site, signed in** | **C. Hosted site, public demo** |
|---|---|---|---|
| Who it's for | you, on your own mailbox (the main way) | accounts the site's owner has allowed | anyone who wants to try it |
| Address | http://127.0.0.1:8770 | https://gmail.130-210-42-157.sslip.io | https://gmail.130-210-42-157.sslip.io |
| Mailbox | your Gmail | your Gmail | a synthetic mailbox, just for you |
| AI | local model by default; cloud if you choose it | cloud model, set by the server | cloud model, set by the server |
| Sign-in | once, then until you sign out | up to 24 hours on the site; Google asks again every 7 days | none |
| Keep it tidy (daily job) | available, off until you turn it on | not available | not available |
| Command line | yes | no | no |

Contents:

1. [A. Private use on your computer](#a-private-use-on-your-computer)
2. [B. Private use on the hosted site](#b-private-use-on-the-hosted-site)
3. [C. The public demo](#c-the-public-demo)
4. [The safety model](#the-safety-model)
5. [A tour of the app](#a-tour-of-the-app)
6. [AI: local or cloud](#ai-local-or-cloud)
7. [The command bar](#the-command-bar)
8. [Troubleshooting](#troubleshooting)

---

## A. Private use on your computer

Everything runs on your machine. Gmail Cleaner talks to Google directly; there is no server in between.

### Start it (first time)

1. **Install** it. You need Python 3.11 or newer:
   ```bash
   pipx install git+https://github.com/humorouswarrior/gmail-cleaner
   # or: pip install git+https://github.com/humorouswarrior/gmail-cleaner
   gmail-cleaner --version
   ```
2. **Try the demo first** (optional, no Google account needed):
   ```bash
   gmail-cleaner demo
   ```
   It opens the web app on a made-up mailbox of about 1,700 emails. Press Ctrl+C in the terminal to stop it.
3. **Create your Google sign-in client.** Google only lets apps reach Gmail through an OAuth client, and since this app runs on your computer you make your own. It's free, takes about 5 minutes, and needs no billing account. Follow [Connecting Gmail](SETUP-GOOGLE.md). You end up with `~/.config/gmail-cleaner/credentials.json`.
4. **Sign in:**
   ```bash
   gmail-cleaner auth
   ```
   A browser window asks you to pick your account and allow access. Google says **"Google hasn't verified this app"**: that's expected for an app you made yourself, so choose **Continue**.
5. **Open the app and sync:**
   ```bash
   gmail-cleaner serve        # opens http://127.0.0.1:8770
   ```
   Press **Sync now** in the sidebar (or run `gmail-cleaner sync`). The first sync reads the headers of every email: sender, subject, date, size, labels. It never reads the full emails or attachments. Google limits the speed, so it reads about 4 emails a second: **roughly 45 minutes per 10,000 emails**. It shows progress, and you can stop and restart it; emails already read are kept. Later syncs fetch only what changed and take seconds.

### Use it day to day

- **Open the app:** `gmail-cleaner serve`, then use the web app (the [tour](#a-tour-of-the-app) below).
- **Or use the command line:** every feature is also a command, for example:
  ```bash
  gmail-cleaner wins                                 # the biggest clean-ups
  gmail-cleaner senders --sort size --min 10
  gmail-cleaner ask "archive LinkedIn emails older than 3 months"
  gmail-cleaner triage                               # one sender at a time
  gmail-cleaner history
  ```
  The web app and the command line share one engine, so they behave the same way. The full list is in [How to use it](HOW-TO-USE.md#9-command-reference).
- **Several Gmail accounts:** sign in to each with `gmail-cleaner auth`. Switch in the web app from the account menu at the top of the sidebar, or on the command line with `gmail-cleaner use EMAIL` (or `--account EMAIL` on any command). `gmail-cleaner accounts` lists them.

### Keep the web app running in the background

`gmail-cleaner serve` runs while its terminal is open. On Linux with systemd, you can run it as a background service for your user instead:

```bash
systemd-run --user --unit=gmail-cleaner-web -q --setenv=PYTHONUNBUFFERED=1 \
    ~/.local/bin/gmail-cleaner serve --no-browser
systemctl --user stop gmail-cleaner-web      # to stop it
```

(Adjust the path to wherever `gmail-cleaner` is installed: `command -v gmail-cleaner`.) A unit started this way stops at reboot; run the line again after a restart.

The web app only listens on `127.0.0.1`, so nothing else on your network can open it.

### Keep the mailbox tidy automatically (optional)

**Keep it tidy** in the sidebar turns on a daily background job that syncs and runs your rules' clean-up periods (for example, "trash Notifications/GitHub after 90 days"). It installs a systemd user timer on Linux, is off until you turn it on, and can be turned off at any time. **Run now** does one pass immediately. On the command line:

```bash
gmail-cleaner automation on --time 07:30     # daily (also --schedule weekly or hourly)
gmail-cleaner automation status
gmail-cleaner automation off
gmail-cleaner autopilot                      # one pass now: sync, then retention
```

Rules you create also become Gmail filters, so new mail is filed by Gmail itself even when Gmail Cleaner isn't running.

---

## B. Private use on the hosted site

For the Google accounts the site's owner has added to its allowlist. Running the site yourself is covered in [Hosting](HOSTING.md).

### Start it

1. Open https://gmail.130-210-42-157.sslip.io and choose **Sign in with Google**.
2. Pick your account. Google shows **"Google hasn't verified this app"**: choose **Advanced → Go to Gmail Cleaner**. This is normal for a private app in Google's free "Testing" status, and only allowed accounts get this far.
3. Tick the Gmail permission and choose **Continue**. Back on the site, press **Sync now**. The first sync takes as long as on your computer (about 45 minutes per 10,000 emails).

An account that isn't on the allowlist gets a "not on this server's list" page, and nothing of it is stored.

### Use it day to day

It's the same app as on your computer, with these differences:

- **AI is the cloud model**, set by the server: up to 200 AI requests a day. It sees sender names, subjects and Gmail's short previews, never full emails. The AI settings are shown read-only, marked "set by the server", and the key is never shown.
- **Not available here:** the Keep it tidy daily job, switching accounts in the page, and the command line.
- **Sign-in length:** you stay signed in for up to 24 hours, or 2 hours without activity. Separately, **Google ends the sign-in every 7 days** because the app stays in Testing status (avoiding that needs Google's paid verification). Then you choose **Sign in with Google** again.
- **Signing out:** **Sign out** ends the session. **Sign out and forget me** also deletes your saved sign-in and cached mail list from the server and asks Google to revoke the access.

---

## C. The public demo

Open https://gmail.130-210-42-157.sslip.io. No sign-in and no Google account.

- **What you get:** your own synthetic mailbox of about 1,700 emails (newsletters, shops, notifications, receipts, a bank, people), behind a fake Gmail server. No real account is involved, and no other visitor sees your mailbox.
- **What you can try:** everything in the [tour](#a-tour-of-the-app): Quick wins, Triage, Senders, Filter, Organize, Folders, Rules, Largest, Archive & Trash and History; archive, trash and undo; unsubscribe; folders and rules; suggested rules; the command bar (press `/`) and AI sorting.
- **Limits:**
  - 40 AI requests per visitor a day, and a shared daily allowance for all visitors. When it's used up, the AI features say so and everything else keeps working.
  - Your demo mailbox is thrown away after 2 hours without activity. Come back later and you get a fresh one. **Start over with a fresh demo mailbox** in the account menu resets it straight away.
  - When the demo is very busy, you may be asked to try again in a few minutes.
- **Privacy:** there's no real mail in the demo. The site sets one cookie to keep your demo mailbox yours, and nothing else: no analytics, no ads, no tracking. Only the cloud AI provider sees the synthetic sender names and subjects sent to it.

To use your own mailbox, install it on your computer ([path A](#a-private-use-on-your-computer)): it's free and open source.

---

## The safety model

These rules hold everywhere: the web app, the command line, the command bar, Triage, rules and the daily job. They're enforced in the engine all of them share.

- **Preview first.** Every change opens a preview: how many emails, from which senders, a sample of subjects, and what's left alone. Nothing happens until you confirm.
- **Nothing is deleted permanently.** The app's Google permission (`gmail.modify`) can't do it. "Trash" is Gmail's Trash, which keeps mail for 30 days, and the **Archive & Trash** page can restore from it. "Delete" in a plain-English command means Trash.
- **Left alone unless you say otherwise:** starred emails, emails Gmail marked important, senders you've protected, and your own sent mail. The preview lists each group with an **Include these too** switch if you do want them included.
- **It never sends email.** Unsubscribing either uses the sender's one-click link (the same way Gmail's own Unsubscribe button works) or shows you the link to open yourself.
- **Undo.** Every change is in **History** with an **Undo** button: archived mail returns to the inbox, trashed mail comes back, and moved mail goes back exactly where it was. **Undo all from today** reverses today's changes, newest first. Three things can't be undone, and the app warns before each: unsubscribing, merging folders and deleting folders. (Deleting a folder keeps its emails; they only lose that label.)

---

## A tour of the app

The sidebar holds the pages. The command bar sits at the top of every page.

### Quick wins

The biggest clean-ups in your mailbox, largest first: lists you don't open (unsubscribe, then trash), lists silent for over a year, old promotions, notifications and old read mail in the inbox, finance mail to file in a folder, folders to tidy, and large old emails to review.

- **Details** (or the card's title) opens a side panel before you act: totals, and every sender involved with how many emails, how many you opened, size, first and last dates, the AI summary, the folders they're in, and an **Unsubscribe** link or "one-click" badge. Expand a sender for their recent emails, or open **Preview in Gmail**. Untick a sender to leave them out, then apply.
- **AI picks** links to Triage and to the suggested rules.
- **Where the space goes** shows space by year, by Gmail category and by sending domain.

### Triage

Your biggest inbox senders, one card at a time, each with recent subjects, the AI summary, and a highlighted suggestion. Decide with a key:

| Key | Does |
|---|---|
| **K** | keep (not asked again) |
| **A** | archive their inbox mail |
| **U** | unsubscribe (opens their link, or one-click) |
| **M** | move to the suggested folder (**change folder** picks any other) |
| **N** | **New folder…**: create a folder (a name is suggested) and move their mail into it; ticked by default, **Also file future mail from them here** adds a rule |
| **T** | trash |
| **S** | skip for now |

Archive, move and trash show a small confirm inside the card, with what's left alone; Enter confirms, Esc cancels. **Undo last** reverses the last decision, and **Start over** clears the decisions. **More about this sender** shows the full detail panel. On the command line: `gmail-cleaner triage`.

### Senders

Everyone who emails you, with counts, size, unread, how many you opened, and a suggestion with its reason. Sort, search, filter to mailing lists, or group by **Domain** to act on a whole company. Each row has **Open in Gmail**, an expander with the sender's details, and a **Suggested: …** button: one click runs the suggestion (through the preview) or sets up the suggested rule. **AI suggestions** labels senders with the model (see [AI](#ai-local-or-cloud)).

### Filter

Build any filter (sender, domain, subject, older or newer than, larger or smaller than, Gmail category, folder, suggestion, AI category) and act on the results; save it as a view in the sidebar. **Describe it** fills the filter from plain English, for example "big emails from LinkedIn older than a year".

### Organize

A suggested folder structure (Finance, Travel, Receipts, Shopping, Newsletters, Notifications/…), built from your activity: where you already file mail and what you do with each sender. Rename folders and untick senders, then **Apply structure**: it moves the existing mail and creates a Gmail filter per sender. **Move mail** moves from the inbox, from another folder, or from all mail. **File future emails automatically** (on by default) creates the rules and Gmail filters; turn it off to move existing mail only.

### Folders

Every folder (label) as a tree, with counts. Create, rename (sub-folders follow), merge and delete, with **Suggested merges** for near-duplicates. Click a folder, or choose **Organize this folder** in its menu, to open its panel:

- numbers: emails, unread, size, oldest and newest;
- sub-folders, top senders (with **Move out** and **Move to sub-folder**), an age breakdown, and the rules filing into it;
- **Suggestions**, each one click: split into sub-folders, mark all read, archive what's still in the inbox, a clean-up period for old mail, merge with a similar folder, or a rule for senders that only land here.

### Rules

"Mail from this sender, domain or search goes to this folder", optionally skipping the inbox, marking read, and cleaning up after N days. Adding a rule files the existing mail now (undoable) and creates a Gmail filter for new mail. **Preview clean-up** shows what the clean-up periods would do now.

**Suggested rules** at the top come from your activity: senders you already file, senders you never open, notification senders, receipts and finance mail. Each card shows why, a source badge (from your activity, AI, or rule of thumb), its confidence, and how many existing emails it affects. **Set up** creates it in one click; **Dismiss** hides it. **Ask AI for more** asks the model for further ideas. Finance and security mail is never given a trash period.

### Largest

The biggest emails, with hints: **likely safe to trash** (old, unread promotions and notifications) or **keep** (starred, finance, people you write to), each with a reason. **Trash all likely-safe** goes through the preview.

### Archive & Trash

What's archived and what's in Trash, by sender, with **Restore** to bring mail back from Trash before Gmail empties it.

### History

Every change, newest first, with **Undo** on each, and **Undo all from today**.

---

## AI: local or cloud

AI is optional; everything works without it. It labels senders (newsletter, marketing, notifications, receipts, social, personal, work), writes a one-line summary, suggests rules and folders, and reads plain-English commands.

| | Local (the default) | Cloud (only if you choose it) |
|---|---|---|
| Where it runs | an OpenAI-compatible server on your computer: llama.cpp, Ollama, vLLM or LM Studio | a provider such as Groq (its free tier works) |
| What leaves your computer | nothing | for each sender: name and address, counts, and a few recent subjects with Gmail's short previews; for commands, the command text and folder and sender names |
| Never sent | full emails and attachments | full emails and attachments |

**Set up cloud** in **AI settings**: choose **Cloud**, pick the provider, paste the API key, press **Test**. A working test offers **Make cloud the default**; press **Save** to keep it. Saving a key never changes the default by itself. The **Local / Cloud** switch in the Senders page's AI panel applies to the current browser tab only, so you can use cloud once without making it the default. The app asks before the first cloud request in each tab. The key is stored in a private file (mode 600) and never shown again.

On the command line, `--backend local` or `--backend cloud` picks the model for one command (`classify`, `ask`).

---

## The command bar

Press **/** or **Ctrl+K** on any page and type what you want. It shows what it understood, with any doubts, then a preview of every step: counts, sample subjects and what's left alone. One **Do it** runs it, and **Undo all** reverses it.

Examples:

- `archive LinkedIn emails older than 3 months`
- `trash promotions older than 6 months`
- `mark everything from LinkedIn read`
- `make a Shopping folder and move Amazon, Flipkart there`
- `merge Travel and Trips`
- `always move bank statements to Finance` ("always" or "from now on" creates a rule)
- `unsubscribe from Tech Weekly` (shows the links; it never sends mail for you)

It can archive, trash, mark read or unread, star, move and label; create, rename, merge and delete folders; set up rules and clean-up periods; protect senders; and run several steps in one go. Big changes, folder deletions and anything over 5,000 emails ask for an extra confirmation.

When no AI model is answering, a built-in reader handles common phrasings like the examples above; the result says which one answered. On the command line: `gmail-cleaner ask "…"` (add `--dry-run` to only preview).

---

## Troubleshooting

| Problem | What to do |
|---|---|
| **The first sync is slow, or pauses** | That's Gmail's per-user limit. The app slows down and retries by itself. Start with part of the mailbox (`gmail-cleaner sync --limit 5000` or `--query "newer_than:2y"`); later syncs are quick. |
| **"Not signed in" or `invalid_grant`** (your computer) | Run `gmail-cleaner auth` again. Weekly sign-ins mean your Google project is in Testing: see [staying signed in](SETUP-GOOGLE.md#staying-signed-in). |
| **Signed out on the hosted site** | Expected after 24 hours (2 hours idle), and every 7 days by Google. Choose **Sign in with Google** again. |
| **Cloud AI says it needs a key, or doesn't work** | In **AI settings**, choose **Cloud**, paste the key, press **Test**, then **Save**. "the API key was refused" means a wrong key; "rate limit or quota used up" means the provider's free allowance is used for now. |
| **Local AI says no model server** | Start your model server (for llama.cpp: `llama-server` on port 8080), or use the command bar's built-in reader, or cloud. |
| **The AI allowance is used up** (hosted site) | The daily AI allowance is spent. Everything else keeps working; it resets at midnight UTC. The account bar shows how many AI requests are left today. |
| **Something changed that shouldn't have** | **History → Undo**, or restore from Trash on **Archive & Trash** (Gmail keeps Trash for 30 days). |
| **Mail changed in Gmail meanwhile** | Press **Sync now**. |

More detail: [How to use it](HOW-TO-USE.md) (every feature and command), [Privacy and safety](PRIVACY-AND-SAFETY.md), [Hosting](HOSTING.md) (running the hosted site).
