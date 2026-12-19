# How to use gmail-cleaner

This guide covers everything the tool does, in the **web app** and on the **command line**. They share one engine, so they behave the same way and have the same guardrails.

For starting the app (on your computer, on the hosted site, or as the public demo) and a page-by-page tour, see [Start and use](START-AND-USE.md).

Contents:

1. [Install and try it](#1-install-and-try-it)
2. [Connect your Gmail and sync](#2-connect-your-gmail-and-sync)
3. [Find the clutter](#3-find-the-clutter) (quick wins, triage, senders, domains, storage)
4. [Clean up](#4-clean-up)
5. [Organise into folders](#5-organise-into-folders)
6. [Rules and retention](#6-rules-and-retention)
7. [AI suggestions and plain-English commands](#7-ai-suggestions)
8. [History and undo](#8-history-and-undo)
9. [Command reference](#9-command-reference)
10. [Tips and troubleshooting](#10-tips-and-troubleshooting)

---

## 1. Install and try it

```bash
pip install git+https://github.com/humorouswarrior/gmail-cleaner     # Python 3.11 or newer
gmail-cleaner demo
```

`demo` opens the web app on a **synthetic mailbox** of about 1,700 emails, on a fake Gmail server inside the program. It includes newsletters, shops, notifications, receipts, a bank and two friends. Nothing touches a real account, so try anything you like. Add `--demo` to any command to try the command line the same way:

```bash
gmail-cleaner --demo senders
```

## 2. Connect your Gmail and sync

1. Create your own Google OAuth client and save it as `~/.config/gmail-cleaner/credentials.json`: [Connecting Gmail](SETUP-GOOGLE.md) (one time, about 5 minutes).
2. Sign in, then read your mailbox's headers into the local cache:

```bash
gmail-cleaner auth
gmail-cleaner sync
```

The first sync reads every message's headers (not the bodies). Google limits each user to 6,000 quota units a minute by default, and each header read costs 5, so the tool reads about 4 a second (what a real account sustained): roughly 45 minutes per 10,000 emails. You can stop and restart it; emails already read are kept. If your Google Cloud project has a higher quota, go faster with `GMAIL_CLEANER_RATE=15 gmail-cleaner sync`. If Gmail refuses anyway, the tool pauses and slows down by itself. Later syncs only fetch what changed since the last one, usually in seconds. To start with part of the mailbox:

```bash
gmail-cleaner sync --limit 5000                 # the newest 5,000 messages
gmail-cleaner sync --query "newer_than:2y"      # any Gmail search
```

Then open the web app with `gmail-cleaner serve` (it opens <http://127.0.0.1:8770>), or keep using the command line. The **Sync now** button in the web app's sidebar does the same as `sync`.

**Several accounts:** run `gmail-cleaner auth` for each. `gmail-cleaner accounts` lists them, `gmail-cleaner use EMAIL` switches, and `--account EMAIL` works on any command. In the web app, switch from the account menu at the top of the sidebar. Mail you change in Gmail itself is picked up on the next sync.

## 3. Find the clutter

New here? [Getting started](GETTING-STARTED.md) walks through a first session with screenshots.

### Quick wins

The **Quick wins** tab, the first thing the web app shows (`gmail-cleaner wins` on the command line), lists the biggest clean-ups in your mailbox, largest first:

| Quick win | Proposed action |
|---|---|
| mailing lists you open less than a quarter of | unsubscribe, then trash what they sent |
| mailing lists silent for over a year | trash their mail |
| promotions older than a year | trash (starred ones kept) |
| notifications in the inbox | archive |
| read emails older than 6 months in the inbox | archive |
| finance and regulatory mail in the inbox (banks, brokers, statements) | file it in a Finance folder; never trashed |
| near-duplicate or tiny folders | merge them |
| large emails older than a year | review them in Largest; never bulk-trashed, since they may be photos |

**Details** on a card (or its title) opens a side panel first: the totals, every sender involved (emails, unread, opened %, size, first and last dates, AI summary, folders, and an **Unsubscribe** link or "one-click" badge), the newest emails it would touch, and what's left alone. Untick senders to leave them out. **AI picks** links to Triage and the suggested rules.

Each opens the usual preview, so nothing happens until you confirm, and each is undoable from History. For the first one, the preview names the lists, and a ticked box unsubscribes from them before trashing. Unsubscribing can't be undone; untick the box to only trash.

```bash
gmail-cleaner wins                         # the list, with numbers and ids
gmail-cleaner wins --apply old-promotions  # preview, confirm, apply
gmail-cleaner wins --apply ignored-lists --no-unsubscribe
```

### Triage: one sender at a time

The **Triage** page (`gmail-cleaner triage`) goes through your biggest inbox senders one card at a time: inbox count, unread, recent subjects, the AI summary, and a highlighted suggestion.

| Key | Does |
|---|---|
| K | keep: not asked again |
| A | archive their inbox mail |
| U | unsubscribe (opens their link, or one-click) |
| M | move to the suggested folder; **change folder** picks any existing one |
| N | **New folder…**: create a folder (a name is suggested; nest it with `/`) and move their inbox mail there; **Also file future mail from them here** (ticked by default) adds a rule |
| T | trash |
| S | skip for now |

Archive, move and trash confirm inside the card (Enter or Esc), showing what's left alone. **Undo last** reverses the last decision; **Start over** (`triage --reset`) forgets the decisions. **More about this sender** opens the sender's detail.

### Where the space goes

Below the quick wins (`gmail-cleaner storage`): space by year, by Gmail category (Primary, Promotions, Social, Updates, Forums), and the ten sending domains that use the most.

### By sender

The **Senders** tab (`gmail-cleaner senders`) lists everyone who has emailed you, one row per sender:

```
SENDER                     EMAILS  UNREAD  INBOX     SIZE  LATEST      UNSUB  SUGGEST      CATEGORY
notifications@github.com      300     150    300   3.6 MB  2026-12-18         archive      notifications
deals@megastore.com           260     243     95  29.5 MB  2026-12-13  yes    unsubscribe  newsletter
digest@medium-like.com        220     205    138  16.2 MB  2026-12-17  yes    unsubscribe  newsletter
statements@securebank.com      60       0     60   5.1 MB  2026-12-17         archive      receipts
```

| Column | Meaning |
|---|---|
| Emails, Unread, Inbox, Size | how many, how many you never opened, how many are still in the inbox, how much space they take |
| Latest | their most recent email |
| Unsub | the sender offers an unsubscribe link |
| Suggest | what the tool suggests (keep, archive, unsubscribe, trash), with the reason in the web app: "you've opened 7% of 260 emails", "a mailing list that hasn't sent anything in over a year", "you have written to this address" |

**Filters:** search a name, address or subject; sort by count, size, unread or oldest; minimum number of emails; mailing lists only; quiet for N days.

```bash
gmail-cleaner senders --sort size --min 10
gmail-cleaner senders --subscriptions --older-than 180     # mailing lists silent for 6 months
gmail-cleaner show deals@megastore.com                     # one sender: numbers and recent subjects
```

In the web app, click a sender to see their recent subjects, and to **Protect** them. Every row has an **Open in Gmail** link that opens Gmail on that sender's emails, so you can look before acting, and an expander with their full detail. A **Suggested: …** button on a row does the suggestion in one click: an action (through the preview) or a rule.

### By domain

Switch **Group by** to **Domain** (`gmail-cleaner domains`) to see companies rather than addresses: `mail.shop.com`, `news.shop.com` and `shop.com` count as one. Archive, move, trash or unsubscribe from a whole domain at once.

### Export

**Export CSV** (`gmail-cleaner export -o senders.csv`) saves every sender with their numbers, the suggestion and its reason, and the AI labels if you made them: for a spreadsheet, or to keep a record.

### The largest emails

The **Largest** tab (`gmail-cleaner largest`) lists the biggest messages. It's where storage goes: photos, PDFs, old file transfers. In the web app, each gets a hint with its reason: **likely safe to trash** (old, unread promotions or notifications) or **keep** (starred, finance, people you write to). **Trash all likely-safe** trashes the first kind, through the preview.

### Filter

The **Filter** page builds any filter: from, domain, subject, older or newer than, larger or smaller than, Gmail category, folder, the suggestion and the AI category. Act on the results, or save the filter as a view in the sidebar. **Describe it** fills the filter from plain English: "big emails from LinkedIn older than a year".

### Overview

The cards at the top of the web app (`gmail-cleaner overview`) show the totals: messages, space, unread, in the inbox, senders, and how many emails came from mailing lists.

## 4. Clean up

### The actions

| Action | What happens | Undo |
|---|---|---|
| **Archive** | out of the inbox; still in All Mail and searchable | yes |
| **Mark read** / **mark unread** | marked as read or unread | yes |
| **Star** / **unstar** | adds or removes the star | yes |
| **Label** | adds a label (folder) and leaves the inbox alone | yes |
| **Move** | into a folder: see [section 5](#5-organise-into-folders) | yes |
| **Trash** | into Gmail's Trash, where Gmail keeps it for 30 days | yes, or restore it in Gmail |
| **Unsubscribe** | asks the sender to stop sending | no |
| **Filter** | future mail from the sender skips the inbox | yes |

**Nothing is ever deleted permanently.** The tool's Gmail permission doesn't allow it.

### What an action applies to

- **Senders:** one, or several at once. In the web app, tick them and use the bar that appears.
- **A whole domain:** every sender at `megastore.com`, including subdomains.
- **Any Gmail search:** anything Gmail's search box understands, such as `older_than:2y category:promotions` or `larger:10M`.
- **Narrower:** only mail older than N days (`--older-than`).

### Preview first, always

Every action shows its plan before anything changes:

```
$ gmail-cleaner archive deals@megastore.com
Plan: 95 message(s) from 1 sender(s): remove from the inbox (kept in All Mail)
Apply to 95 message(s)? [y/N]
```

The plan also says what it **skipped** and why:
- **Starred:** never touched.
- **Marked important by Gmail:** skipped unless you include it.
- **Protected senders:** refused unless you force it. (Mail from people you've written to is treated like any other; to hold it back too, set `GMAIL_CLEANER_PROTECT_PEOPLE=1`.)
- **Your own sent mail,** if a search matched it.

In the web app, each skipped group has an **Include these too** switch. The preview opens in a dialog with a confirm button. On the command line, add `--dry-run` to only see the plan, or `--yes` to skip the question (for scripts).

```bash
gmail-cleaner archive deals@megastore.com promo@fashionhub.com
gmail-cleaner read --domain github.com
gmail-cleaner trash --query "category:promotions older_than:1y" --dry-run
gmail-cleaner trash offers@travelnow.com --older-than 365
gmail-cleaner archive statements@securebank.com --include-important
```

### Unsubscribe

```bash
gmail-cleaner unsubscribe news@techweekly.io
```

- If the sender supports **one-click** unsubscribe (as most large mailing lists do), it's done straight away, the same way Gmail's own Unsubscribe button does it.
- Otherwise you get the sender's unsubscribe page, or the address to email.

Past mail isn't touched: archive or trash it as well if you like.

### Protect a sender

```bash
gmail-cleaner protect boss@company.com      # its mail is never cleaned (unless forced)
gmail-cleaner unprotect boss@company.com
```

Mail from people you've written to isn't held back automatically: protect the ones that matter.

## 5. Organise into folders

In Gmail, a **folder is a label**, and folders nest with `/`: `Shopping/Amazon` sits inside `Shopping`. Mail can be in several folders at once, and archiving takes it out of the inbox without taking it out of its folders.

### Move mail to a folder

A move takes mail **from** somewhere **to** a folder (created if needed, with its parents):

| From | What happens |
|---|---|
| **the inbox** (default) | into the folder and out of the inbox, like Gmail's "Move to" |
| **another folder** | out of that folder and into the new one; the inbox is left as it was |
| **all mail** | wherever it is now, it ends up in exactly the target folder: out of the inbox and out of every other folder |

Undo puts every message back exactly where it was, including, for a move from all mail, each message's previous folders.

```bash
gmail-cleaner move deals@megastore.com --folder Shopping/MegaStore
gmail-cleaner move --domain github.com --folder Notifications/GitHub
gmail-cleaner move --query "from:bank.com" --folder Finance --from all
gmail-cleaner move orders@shopfast.com --folder Receipts --from "Old receipts"
```

In the web app: **Organize → Move mail**: choose what (senders, a domain or a search), from where, and the target folder.

### Let it suggest a structure

```bash
gmail-cleaner organize
```

```
Newsletters  4 sender(s), 450 emails
  digest@medium-like.com                     220  a mailing list
  news@techweekly.io                         160  a mailing list
Shopping  2 sender(s), 440 emails
  deals@megastore.com                        260  a mailing list
Notifications/GitHub  1 sender(s), 300 emails
Receipts  2 sender(s), 75 emails
Finance  1 sender(s), 60 emails
...
```

The suggestion comes from each sender's address, name, subjects and Gmail's own categories. With AI suggestions on ([section 7](#7-ai-suggestions)), it also uses the model's reading of each sender. People you write to and protected senders are left out: they stay in the inbox.

In the web app (**Organize → Suggested structure**) you can rename any folder and untick senders before applying. Then apply:

```bash
gmail-cleaner organize --apply                # move the mail, and create a rule (Gmail filter) per sender
gmail-cleaner organize --apply --no-filters   # move the existing mail only
```

### Manage folders

| Task | Web app | Command |
|---|---|---|
| see the tree with message counts | Folders | `gmail-cleaner folders` |
| create (parents too) | Create | `gmail-cleaner folder create Projects/2026` |
| rename (sub-folders follow) | Rename | `gmail-cleaner folder rename Projects Work` |
| merge one into another | Merge | `gmail-cleaner folder merge "Old receipts" Receipts` |
| delete | Delete | `gmail-cleaner folder delete Temp` (`--force` if it isn't empty) |

Deleting a folder **keeps its messages**: they only lose that label. Merging and deleting can't be undone, and both ask first.

### The folder panel

On the **Folders** page, click a folder (or choose **Organize this folder** in its menu) to open its panel:

- its numbers: emails, unread, size, oldest and newest;
- sub-folders, the top senders (each with **Move out** and **Move to sub-folder**), an age breakdown, and the rules filing into it;
- **Suggestions**, each one click (mail changes are previewed first): split it into sub-folders by sender, mark everything read, archive what's still in the inbox, a clean-up period for old mail, merge it with a similar folder, or a rule for senders that only land here.

## 6. Rules and retention

### Rules: file mail automatically

A rule says "mail that matches this goes to that folder". Matches can be a sender, a domain or any Gmail search. Adding a rule does two things:

1. It **files the mail that's already there** (a move, logged and undoable).
2. It **creates a Gmail filter**, so new mail is filed by Gmail itself as it arrives, even when the tool isn't running.

```bash
gmail-cleaner rule add --domain megastore.com --folder Shopping
gmail-cleaner rule add --sender notifications@github.com --folder Notifications/GitHub --mark-read
gmail-cleaner rule add --query "subject:(invoice OR receipt)" --folder Receipts --keep-inbox
gmail-cleaner rules
gmail-cleaner rule delete 3        # stops the rule (removes the filter); filed mail stays where it is
```

`--keep-inbox` labels the mail but leaves it in the inbox; `--mark-read` marks it read; `--no-apply` creates the filter only. In the web app: the **Rules** tab.

### Suggested rules

At the top of the **Rules** tab, **Suggested rules** are worked out from how you already handle your mail:

- senders whose mail you already file or archive: keep doing it automatically;
- busy senders you almost never open: skip the inbox and mark read, sometimes with a clean-up period;
- notifications, receipts, finance and newsletters you read: the usual folders (finance and security mail never gets a trash period);
- several addresses at one company: one domain rule.

Each card says why, where it comes from (**From your activity**, **AI** or **Rule of thumb**), how confident it is, and how many existing emails it affects. **Set up** creates the rule in one click (and files the existing mail, undoably); **Dismiss** hides it. **Ask AI for more** adds the model's ideas: it sees sender statistics and folder names only, and every proposal is checked before it's shown.

### Retention: tidy old mail on a schedule

A rule can also say how long its folder's mail is kept:

```bash
gmail-cleaner rule add --sender notifications@github.com --folder Notifications/GitHub \
    --retention 90 --retention-action trash        # trash notifications older than 90 days
gmail-cleaner rule add --domain shopfast.com --folder Receipts \
    --retention 30 --retention-action archive      # receipts leave the inbox after 30 days

gmail-cleaner retention --dry-run      # what would happen
gmail-cleaner retention                # do it
```

Retention follows the same guardrails (starred and important mail are skipped) and is logged and undoable. It runs without asking, since you set the rules yourself, so it can run unattended.

### Keep it tidy automatically

**Keep it tidy** in the web app's sidebar (or `gmail-cleaner automation`) turns on a background job that syncs and runs retention. On Linux it installs a systemd user timer; it's off until you turn it on.

```bash
gmail-cleaner automation on --time 07:30        # daily; --schedule weekly or hourly
gmail-cleaner automation status
gmail-cleaner automation off
gmail-cleaner autopilot                         # one pass now (sync, then retention)
```

Each pass is logged in History. Elsewhere, use cron (`0 7 * * *  gmail-cleaner sync && gmail-cleaner retention`).

## 7. AI suggestions

AI is optional: everything above works without it. With it, a model reads, for each sender:
- the name and address;
- how many emails they sent and how many you opened;
- whether they offer an unsubscribe link;
- up to 6 recent subjects with Gmail's short previews.

It never sees full emails. For each sender it returns a **category** (newsletter, marketing, notifications, receipts, social, personal, work, other), a **suggested action** and a **one-line summary**. These show as badges in the Senders tab and feed the suggested folder structure.

### Local (default): nothing leaves your computer

Run any OpenAI-compatible server on your machine: llama.cpp's `llama-server`, Ollama, vLLM or LM Studio.

```bash
gmail-cleaner classify                         # the top senders, with the model the server has loaded
LLM_BASE_URL=http://127.0.0.1:11434/v1 LLM_MODEL=llama3.2:3b gmail-cleaner classify    # Ollama
```

| Setting | Default |
|---|---|
| `LLM_BASE_URL` | `http://127.0.0.1:8080/v1` (llama.cpp) |
| `LLM_MODEL` | the server's loaded model |

Measured on the demo mailbox: a Qwen3.6-35B model on a 12 GB GPU classified 15 senders in about 22 seconds, with every category right.

### Cloud: faster, but the subjects and previews leave your computer

```bash
LLM_CLOUD_KEY_FILE=~/.config/groq_key gmail-cleaner classify --backend cloud
```

| Setting | Default |
|---|---|
| `LLM_CLOUD_KEY_FILE` | a file holding the API key (Groq's free tier works) |
| `LLM_CLOUD_URL` | Groq |
| `LLM_CLOUD_MODEL` | `openai/gpt-oss-20b` |
| `LLM_CLOUD_PROVIDER` | `groq` (a preset for the URL and model) |
| `LLM_DEFAULT_BACKEND` | `local`; set `cloud` to make cloud the default |

Environment variables win over the saved settings; the web app shows them read-only, marked "set by the server".

The tool shows what will be sent and asks before sending. In the web app, open **AI settings**, choose **Cloud**, pick the provider, paste the API key and press **Test**. A working test offers **Make cloud the default**; press **Save** to keep it. Saving a key never makes cloud the default by itself. The **Local / Cloud** switch in the Senders page's AI panel applies to the current tab only.

### What the model is trusted with

Sender names, subjects and previews are written by whoever sent the email, so they're treated as untrusted data: they're passed to the model as clearly separated data fields, shortened, and the model is told to ignore any instructions in them. The model can only **propose**: every proposal is checked against your mailbox (known senders and folders only, no widened searches, starred and important mail never included unless your own words ask for it), and nothing runs until you confirm the preview.

### Plain-English commands (the command bar)

Press **/** or **Ctrl+K** in the web app, or use `gmail-cleaner ask`:

```bash
gmail-cleaner ask "archive LinkedIn emails older than 3 months"
gmail-cleaner ask "make a Shopping folder and move Amazon, Flipkart there" --dry-run
gmail-cleaner ask "always move bank statements to Finance"      # "always" creates a rule
gmail-cleaner ask "merge Travel and Trips" --backend offline     # the built-in reader, no model
```

It can archive, trash, mark read or unread, star or unstar, label and move; create, rename, merge and delete folders; add rules and clean-up periods; protect senders; show unsubscribe links; and run several steps in one command. It shows what it understood (and anything it's unsure about), then a preview of every step with counts, sample subjects and what's left alone. One **Do it** (or `y`) runs it; **Undo all** reverses it.

- "Delete" means Trash; nothing is deleted permanently.
- It never sends mail: unsubscribe steps only show the links.
- More than 5,000 emails in one command needs an extra confirmation (`--big`).
- With no model answering, a built-in reader handles common phrasings ("archive all from X", "trash promotions older than 1 year", "move X to Y", "mark X as read", "make a folder and move … there", "merge A and B").

## 8. History and undo

Every change is logged: what, when, how many messages, and whether it can be undone.

```bash
gmail-cleaner history
gmail-cleaner undo 12
```

In the web app: the **History** tab, with an **Undo** button on each undoable row, and **Undo all from today**, which undoes today's changes newest first (it asks first).

- **Archive, mark read, label:** the labels are put back.
- **Trash:** the mail comes back from Trash.
- **Move:** each message gets back exactly the folders, and the inbox, it had before.
- **Filter:** the filter is removed.

Unsubscribing, merging folders and deleting folders can't be undone.

## 9. Command reference

Run `gmail-cleaner COMMAND --help` for every option. All commands accept `--demo`.

| Command | Does |
|---|---|
| `auth`, `logout` | sign in (browser) / sign out and revoke |
| `accounts`, `use EMAIL` | the signed-in accounts / switch the current one |
| `sync [--full] [--query Q] [--limit N]` | update the local cache |
| `overview` | totals |
| `senders [--search] [--sort] [--min] [--subscriptions] [--older-than] [--limit] [--json]` | senders with suggestions |
| `show SENDER` | one sender in detail |
| `largest` | the biggest emails |
| `wins [--apply ID] [--no-unsubscribe]` | the quick wins, or apply one |
| `storage` | where the space goes |
| `domains [--sort]` | senders grouped by domain |
| `export [-o FILE]` | every sender as CSV |
| `archive`, `read`, `unread`, `star`, `unstar`, `trash`, `label`, `move` | actions on senders / `--domain` / `--query`; `--folder`, `--from`, `--older-than`, `--include-important`, `--force`, `--dry-run`, `--yes` |
| `unsubscribe SENDER` | unsubscribe |
| `filter SENDER [--folder F] [--mark-read]` | future mail skips the inbox |
| `protect`, `unprotect SENDER` | the protected list |
| `folders` | the folder tree |
| `folder create / rename / merge / delete` | manage folders |
| `organize [--apply] [--no-filters]` | the suggested structure |
| `rules`, `rule add`, `rule delete ID` | rules |
| `retention [--dry-run]` | run retention |
| `history`, `undo ID` | the log and undo |
| `classify [--backend local / cloud] [--limit N]` | AI suggestions |
| `ask "…" [--backend local / cloud / offline] [--dry-run] [--big] [-y]` | a plain-English command |
| `triage [--limit N] [--reset]` | one sender at a time |
| `automation on / off / status [--schedule] [--time]` | the Keep it tidy background job |
| `autopilot` | one pass now: sync, then retention |
| `serve [--port] [--no-browser]` | the web app |
| `demo` | the web app on the synthetic mailbox |

List commands take `--json` for scripting.

## 10. Tips and troubleshooting

- **A good first session:**
  1. `senders --subscriptions --sort count`: unsubscribe from what you never read, then trash their old mail.
  2. `organize`: review, adjust, apply.
  3. Add retention to the noisy folders.
- **Mail changed in Gmail meanwhile?** Sync first. The tool also re-checks Gmail when a search target is used.
- **"Not signed in" / `invalid_grant`:** run `gmail-cleaner auth` again (see [staying signed in](SETUP-GOOGLE.md#staying-signed-in)).
- **The first sync is slow:** that's Gmail's per-user limit. Start with `--limit` or `--query`; later syncs are incremental.
- **A sender isn't suggested anything:** the rules only suggest when they're confident. Use AI suggestions, or act on the sender directly.
- **Cloud AI doesn't work:** open **AI settings**, choose **Cloud**, paste the key and press **Test**. "The API key was refused" means a wrong key; "rate limit or quota used up" means the provider's free allowance is spent for now.
- **Where's my data?** The cache is in `~/.local/share/gmail-cleaner/`, and the sign-in in `~/.config/gmail-cleaner/`. Both are private to your user; see [Privacy and safety](PRIVACY-AND-SAFETY.md).
