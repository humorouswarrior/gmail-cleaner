# gmail-cleaner

[![CI](https://github.com/humorouswarrior/gmail-cleaner/actions/workflows/ci.yml/badge.svg)](https://github.com/humorouswarrior/gmail-cleaner/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

**Clean up and organise Gmail in bulk, safely.** gmail-cleaner groups your mail by sender and shows where the clutter is. You can then archive it, move it to Trash or unsubscribe. It also sorts mail into folders and sets up rules that keep it organised. Everything runs on your computer: a web app or a command line, with optional AI help from a local model (or a cloud one, if you choose).

```bash
pip install git+https://github.com/humorouswarrior/gmail-cleaner
gmail-cleaner demo          # try it on a made-up mailbox: no Google account needed
```

**New to it?** Start with the [step-by-step walkthrough](docs/GETTING-STARTED.md).

![Quick wins: the biggest clean-ups in the mailbox, largest first, with where the space goes](docs/screenshot-quickwins.png)

## What it does

**Find the clutter**
- **Quick wins:** the biggest clean-ups in your mailbox, largest first, each one click from a preview:
  - unsubscribe from the lists you never open;
  - clear lists that went quiet;
  - trash promotions older than a year;
  - archive notifications and old read mail from the inbox.
- **Where the space goes:** by year, by Gmail category and by sending company.
- Groups every email by sender, with counts, size, how many you opened, how old they are, and whether the sender offers an unsubscribe link.
- Suggests what to do with each sender: keep, archive, unsubscribe or trash, with the reason (for example, "you've opened 4% of 160 emails").
- Groups senders **by domain** (everything from `amazon.com` at once), with an **Open in Gmail** link on every row to check before acting.
- Lists the largest emails, and exports the sender list to **CSV**.
- Optional AI: a local model (your own llama.cpp, Ollama or LM Studio) labels each sender as a newsletter, a receipt, a notification, social, personal or work, summarises what they send, and suggests an action. A cloud model is available if you choose it.

**Clean up**
- **Archive, mark read, label, or move to Trash** (recoverable for 30 days): one sender, many senders, a whole domain, or any Gmail search (`older_than:2y category:promotions`).
- **Unsubscribe** in one click where the sender supports it (RFC 8058); otherwise you get the link.
- **Filters** so a sender's future mail skips the inbox.

**Organise**
- **Move to folders** from the inbox, from any other folder, or from all mail. Folders nest: `Shopping/Amazon`.
- **A suggested folder structure** (Finance, Travel, Receipts, Shopping, Newsletters, Notifications/…, Social, Work), which you edit before applying.
- **Rules:** "mail from this sender, domain or search goes to this folder". A rule files the existing mail now and creates a Gmail filter for new mail.
- **Retention:** "trash Notifications after 90 days", "archive Receipts after 30 days", run whenever you like or on a schedule.
- **Folder management:** create, rename (sub-folders follow), merge, delete; with message counts.

![Organize: folders, moves from any folder, and a suggested structure you can edit](docs/screenshot-organize.png)

**Safely**
- **Nothing is deleted permanently.** The tool's Google permission can't do it.
- **Starred mail is never touched.** Important mail, the people you write to, your own sent mail and senders you protect are skipped unless you say otherwise.
- **Every change is previewed first and can be undone** from the history, message by message.
- **Your mail stays on your computer.** Only headers and Gmail's short previews are read, into a private local cache; bodies and attachments never are. See [Privacy and safety](docs/PRIVACY-AND-SAFETY.md).

## Get started

1. **Install** (Python 3.11+):
   ```bash
   pip install git+https://github.com/humorouswarrior/gmail-cleaner
   ```
2. **Try it without Google:** `gmail-cleaner demo` opens the web app on a synthetic mailbox of about 1,700 emails.
3. **Connect your Gmail:** create your own free Google OAuth client ([5-minute guide](docs/SETUP-GOOGLE.md)), save it as `~/.config/gmail-cleaner/credentials.json`, then:
   ```bash
   gmail-cleaner auth       # sign in once in the browser
   gmail-cleaner sync       # read message headers into the local cache (first time: ~30 min per 10,000 emails)
   gmail-cleaner serve      # the web app at http://127.0.0.1:8770
   ```

The [walkthrough](docs/GETTING-STARTED.md) takes you through a first clean-up step by step; the [user guide](docs/HOW-TO-USE.md) covers every feature, in the web app and on the command line.

## Documentation

| | |
|---|---|
| [Getting started](docs/GETTING-STARTED.md) | a step-by-step first clean-up in the web app, with screenshots: no experience needed |
| [How to use it](docs/HOW-TO-USE.md) | the full reference: the web app and every command, with examples: cleaning, organising, rules, retention, AI, undo |
| [Connecting Gmail](docs/SETUP-GOOGLE.md) | creating your own Google OAuth client, signing in, staying signed in |
| [Privacy and safety](docs/PRIVACY-AND-SAFETY.md) | what's read, where it goes, the guardrails, security notes |

## How it works

```
Gmail API ──► sync ──► local SQLite cache ──► analysis and suggestions ──► web app / command line
 (official,   (headers   (metadata only,        (rules; optional AI:          plan ► preview ► apply ► log ► undo
  OAuth)       only;      mode 600)              local or cloud model)
               history
               API for
               changes)
```

- **Sync** lists your messages and fetches only their headers, in parallel within Gmail's quota. Later syncs use Gmail's history API to fetch only what changed.
- **The engine** (`gmail_cleaner/`) holds every rule and guardrail, so the web app and the command line behave identically.
- **A fake Gmail server** (`gmail_cleaner/fake.py`) implements the parts of the Gmail REST API the tool uses. The tests and the demo run against it, so everything is checked without touching a real mailbox.

## Development

```bash
git clone https://github.com/humorouswarrior/gmail-cleaner && cd gmail-cleaner
python -m venv .venv && .venv/bin/pip install -e ".[dev]"
.venv/bin/pytest -q          # no Google account or network needed
```

## License

MIT
