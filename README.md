# gmail-cleaner

[![CI](https://github.com/humorouswarrior/gmail-cleaner/actions/workflows/ci.yml/badge.svg)](https://github.com/humorouswarrior/gmail-cleaner/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

**Clean up and organise Gmail in bulk, safely.** Gmail Cleaner groups your mail by sender and shows where the clutter is. You archive it, move it to Trash, unsubscribe, sort it into folders, and set up rules that keep it organised, always from a preview and always undoable. It runs on your own computer as a web app and a command line, with optional AI help from a local model (or a cloud one, if you choose). A hosted version offers a public demo and private use for allowed accounts.

```bash
pip install git+https://github.com/humorouswarrior/gmail-cleaner
gmail-cleaner demo          # try it on a made-up mailbox: no Google account needed
```

**Start here:** [Start and use Gmail Cleaner](docs/START-AND-USE.md) covers running it on your computer, on the hosted site, and the public demo, then a tour of every page.

![Quick wins: the biggest clean-ups in the mailbox, largest first, with where the space goes](docs/screenshot-quickwins.png)

## What it does

**Find the clutter**
- **Quick wins:** the biggest clean-ups, largest first: lists you never open, lists gone quiet, old promotions, notifications and old read mail in the inbox, finance mail to file, folders to tidy. **Details** shows every sender involved, with opened %, dates, size and unsubscribe links, and lets you leave senders out.
- **Triage:** your biggest inbox senders one at a time, decided with a key: keep, archive, unsubscribe, move, **new folder**, trash or skip.
- **Senders and domains:** counts, size, how many you opened, and a suggestion with its reason ("you've opened 4% of 160 emails"), with a one-click **Suggested: …** button on each row.
- **Filter:** any combination of sender, domain, subject, age, size, category and folder, or **describe it** in plain English.
- **Largest emails**, with "likely safe to trash" and "keep" hints, and **where the space goes** by year, category and domain. CSV export.

**Clean up and organise**
- **Archive, mark read or unread, star, label, move or trash** (recoverable for 30 days): one sender, many, a whole domain, or any Gmail search.
- **Unsubscribe** in one click where the sender supports it; otherwise you get the link.
- **Folders:** a suggested structure from how you already handle your mail; create, rename, merge and delete; and a **panel per folder** with its numbers, top senders, age breakdown and one-click suggestions (split into sub-folders, mark read, clean up old mail, merge).
- **Rules:** "mail from this sender, domain or search goes to this folder", filing existing mail now and new mail through a Gmail filter, with optional clean-up after N days. **Suggested rules** come from your activity (or the AI) and set up in one click.
- **Command bar** (press `/`): "make a Shopping folder and move Amazon, Flipkart there", "trash promotions older than 6 months". Every step is previewed, then one **Do it**, and it can be undone. A built-in reader works without any AI model.
- **Keep it tidy** (optional, off by default): a daily background job that syncs and runs your clean-up rules.

![Organize: folders, moves from any folder, and a suggested structure you can edit](docs/screenshot-organize.png)

**Safely**
- **Nothing is deleted permanently.** The app's Google permission can't do it.
- **Preview first, undo after.** Every change shows what it will touch and what it leaves alone, and History undoes it, or everything from today.
- **Starred, important, protected and your own sent mail are left alone** unless you include them.
- **Your mail stays with you.** Only headers and Gmail's short previews are read, into a private local cache; bodies and attachments never are. AI is local by default; cloud is opt-in and asks first.
- **Hardened:** the local app listens on 127.0.0.1 only, with a per-run token and a strict Content-Security-Policy. Email text is treated as untrusted data everywhere: it can't run in the page or instruct the AI, and the AI can only propose changes you confirm. The hosted site adds an allowlist, encrypted sign-ins and per-visitor sandboxes. See [Privacy and safety](docs/PRIVACY-AND-SAFETY.md).

## Get started

1. **Install** (Python 3.11+): `pip install git+https://github.com/humorouswarrior/gmail-cleaner`
2. **Try it without Google:** `gmail-cleaner demo` opens the web app on a synthetic mailbox of about 1,700 emails.
3. **Connect your Gmail:** create your own free Google OAuth client ([5-minute guide](docs/SETUP-GOOGLE.md)), save it as `~/.config/gmail-cleaner/credentials.json`, then:
   ```bash
   gmail-cleaner auth       # sign in once in the browser
   gmail-cleaner serve      # the web app at http://127.0.0.1:8770; press Sync now
   ```
   The first sync reads headers at about 45 minutes per 10,000 emails (Gmail's speed limit); later syncs take seconds.

Or open the hosted site, https://gmail.130-210-42-157.sslip.io, for the public demo (no sign-in) or, if your account is allowed, your own mailbox.

## Documentation

| | |
|---|---|
| [Start and use](docs/START-AND-USE.md) | **the main guide:** on your computer, on the hosted site, the public demo; a tour of every page; AI; the command bar; troubleshooting |
| [Getting started](docs/GETTING-STARTED.md) | a step-by-step first clean-up in the web app, with screenshots |
| [How to use it](docs/HOW-TO-USE.md) | the full reference: every feature and every command, with examples |
| [Connecting Gmail](docs/SETUP-GOOGLE.md) | creating your own Google OAuth client, signing in, staying signed in |
| [Privacy and safety](docs/PRIVACY-AND-SAFETY.md) | what's read, where it goes, the guardrails, AI and hosted-site protections |
| [Hosting](docs/HOSTING.md) | for operators: deploying the hosted site, Google set-up, threat model |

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
- **Hosted mode** (`gmail_cleaner/hosted.py`, `deploy/`) runs the same app behind Caddy on a small VM: a sandboxed demo mailbox per visitor, and Google sign-in for allowlisted accounts. See [Hosting](docs/HOSTING.md).

## Development

```bash
git clone https://github.com/humorouswarrior/gmail-cleaner && cd gmail-cleaner
python -m venv .venv && .venv/bin/pip install -e ".[dev,hosted]"
.venv/bin/pytest -q          # no Google account or network needed
```

## License

MIT
