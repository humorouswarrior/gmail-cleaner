# Privacy and safety

An email account holds more private information than almost anything else people own. This page says exactly what gmail-cleaner reads, where that goes, and what stops it from doing damage.

## Where your data goes

| Data | Where it goes |
|---|---|
| Message **metadata**: sender, subject, date, size, labels, unsubscribe headers, and Gmail's ~200-character preview ("snippet") | a SQLite file on your computer, `~/.local/share/gmail-cleaner/<account>.sqlite3`, mode 600 |
| Message **bodies and attachments** | **never read or downloaded** |
| Your Google sign-in | `~/.config/gmail-cleaner/token.json`, mode 600 |
| Anything, to the tool's author or a server of theirs | **nothing**: there is no server; it all runs on your computer |
| AI classification, **local** model (the default) | stays on your computer (your llama.cpp, Ollama, vLLM or LM Studio server) |
| AI classification, **cloud** model (only if you choose it) | for each sender classified: the name and address, how many emails and how many you opened, and up to 6 recent subjects with their previews go to that provider (Groq by default). The tool asks before sending. |
| Unsubscribe | a one-click unsubscribe sends a request to the sender's own unsubscribe address, as Gmail's own Unsubscribe button does |

To remove everything the tool stored: `gmail-cleaner logout`, then delete `~/.local/share/gmail-cleaner/`.

## What can't happen

- **Permanent deletion.** The tool's Google permission (`gmail.modify`) doesn't allow it. "Trash" moves mail to Gmail's Trash, where Gmail keeps it for 30 days.
- **Sending mail** as you, or changing account settings beyond filters. Not in the permissions it asks for.
- **Someone else using it to read your mail.** The web app listens on `127.0.0.1` only. Every API call needs a secret token, generated at each start and embedded only in the page it serves. Requests with another `Host` header are refused, which stops DNS-rebinding attacks from websites you visit.

## Guardrails on every action

These hold for the command line and the web app alike, because they're enforced in the engine both use:

| Guardrail | Default |
|---|---|
| **Starred** mail is never archived, moved, trashed or marked read | always |
| Mail Gmail marked **Important** is skipped | unless you include it |
| Senders **you've written to** are refused | only if you turn on the "protect people I write to" preference (`GMAIL_CLEANER_PROTECT_PEOPLE=1`); off by default |
| **Protected** senders (your own allowlist) are refused | unless you force it |
| **Your own sent mail**, if a search matches it, is skipped | unless you force it |
| Every change is **previewed** first: how many messages, from whom, what was skipped and why | always |
| Every change is **logged** with what's needed to undo it | always |

**Undo** restores each message exactly. A move from "all mail" gives every message back the folders it had. Three things can't be undone: merging folders, deleting a folder, and unsubscribing. The web app asks before each and says so. The command line asks before a merge, refuses to delete a folder that still holds mail unless you add `--force`, and unsubscribes when you run `unsubscribe`. (A deleted folder's messages are kept; they only lose that label.)

## Security notes

- **Unsubscribe links come from emails, and anyone can write an email.** One-click unsubscribe therefore only posts to `https` addresses on the public internet. A link pointing at your router, your network or this computer (`192.168.…`, `10.…`, `localhost`, link-local addresses and so on) is refused. Links without one-click support are shown for you to open yourself; plain-`http` ones aren't offered at all.
- **The Google client file and token** are written with mode 600 in a mode-700 folder. `.gitignore` excludes them, and the local caches, so they can't be committed by accident.
- **Dependencies** are Google's own `google-auth` and `google-auth-oauthlib` libraries and `requests`; the web app uses only the Python standard library and has no external scripts, fonts or CDNs. Its pages send a strict Content-Security-Policy.

## Reporting a problem

Please email **khandelwalv971@gmail.com** rather than opening a public issue for anything security-related.
