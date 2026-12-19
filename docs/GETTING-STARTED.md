# Getting started with gmail-cleaner

A step-by-step walkthrough for your first clean-up, in the web app. No prior experience needed. It takes about 20 minutes, most of it the one-time Gmail connection.

Once you know your way around, [Start and use](START-AND-USE.md) tours every page (and covers the hosted site and the public demo), and [How to use it](HOW-TO-USE.md) is the full reference, including the command line.

**What you'll do:**

1. [Install it](#step-1-install-it) (2 minutes)
2. [Try it on a practice mailbox](#step-2-try-it-on-a-practice-mailbox) (5 minutes, optional)
3. [Connect your Gmail](#step-3-connect-your-gmail) (5 to 10 minutes, once)
4. [Take the quick wins](#step-4-take-the-quick-wins)
5. [Look through your senders](#step-5-look-through-your-senders)
6. [Organise what's left into folders](#step-6-organise-whats-left-into-folders)
7. [Keep it tidy automatically](#step-7-keep-it-tidy-automatically)

**Before you start: what it can and can't do.**
- It can archive, label, move to folders, move to **Trash** (Gmail keeps Trash for 30 days), unsubscribe, and create Gmail filters.
- It **can't delete anything permanently**, send email, or read attachments.
- **Starred** emails are never touched.
- Every change is **shown to you first** and can be **undone**.

---

## Step 1: Install it

You need **Python 3.11 or newer**. Check with `python3 --version` in a terminal; if you don't have it, get it from [python.org](https://www.python.org/downloads/).

Install with [pipx](https://pipx.pypa.io/), which keeps the tool in its own space:

```bash
pipx install git+https://github.com/humorouswarrior/gmail-cleaner
```

(Or `pip install git+https://github.com/humorouswarrior/gmail-cleaner` if you don't use pipx.)

Check it worked:

```bash
gmail-cleaner --version
```

## Step 2: Try it on a practice mailbox

```bash
gmail-cleaner demo
```

Your browser opens the app on a **made-up mailbox** of about 1,700 emails: newsletters, shops, notifications, receipts, a bank and two friends. A yellow bar at the top reminds you it's a demo. Nothing you do here reaches any real account, so click everything. Steps 4 to 7 work the same way in the demo, so you can rehearse them first.

Press **Ctrl+C** in the terminal to stop it.

## Step 3: Connect your Gmail

Google only lets apps reach Gmail through a sign-in ID called an **OAuth client**. Because this tool runs on your own computer, you create your own. It's free, takes about 5 minutes, and means no one else ever gets access to your mail. Follow **[Connecting Gmail](SETUP-GOOGLE.md)**: you'll end up with a file saved as `~/.config/gmail-cleaner/credentials.json`.

Then:

```bash
gmail-cleaner auth      # a browser window asks you to sign in and allow access
gmail-cleaner serve     # opens the app on your real mailbox
```

When you sign in, Google says **"Google hasn't verified this app"**. That's expected for an app you made yourself: click **Continue**.

In the app, press **Sync now** in the sidebar. The first sync reads the *headers* of every email (who it's from, the subject, the date, the size), never the contents. Google limits how fast this may go, so it reads about 4 emails a second: roughly 45 minutes for 10,000 emails. It shows its progress, and you can stop and restart it: emails already read are kept. Later syncs only pick up what changed and take seconds.

## Step 4: Take the quick wins

The **Quick wins** tab lists the biggest clean-ups in your mailbox, largest first, each with how many emails and how much space it covers:

![Quick wins: the biggest clean-ups first, each with its size](screenshot-quickwins.png)

| Quick win | What it does |
|---|---|
| **Unsubscribe from lists you don't open** | Mailing lists where you've opened less than a quarter of the emails. It unsubscribes you, then moves their emails to Trash. |
| **Clear lists silent for over a year** | Mailing lists that stopped sending; their old issues go to Trash |
| **Trash old promotions** | Sales and offers older than a year |
| **Archive notifications in the inbox** | Automated alerts move out of the inbox; they stay searchable in All Mail |
| **Archive read emails older than 6 months** | Clears the inbox of things you've already dealt with |
| **Review large old emails** | Opens the list of the biggest emails for you to check one by one: attachments may be photos you want, so this is never done in bulk |

Click **Details** on one to see, before doing anything, every sender it involves: how many emails, how many you opened, size, first and last dates, the folders they're in, and their **Unsubscribe** link. Untick any sender you want to leave out.

Click **Review** on one. A preview opens:

![The preview: what will change, and what's skipped and why](screenshot-preview.png)

It says exactly how many emails will change, which senders they're from, and what it **skipped** and why:
- starred emails;
- emails Gmail marked important;
- anything from senders you protect.

Each skipped group has an **Include these too** switch, if you do want it included.

Nothing happens until you click **Apply** (or **Move to Trash**). Afterwards, a message appears with an **Undo** button.

Below the quick wins, **Storage** shows where your space goes: by year, by Gmail category (Promotions, Social, Updates, Primary) and by the companies that send you the most.

**Prefer one at a time?** The **Triage** page shows your biggest inbox senders one card at a time, with a suggestion for each. Press a key: **K** keep, **A** archive, **U** unsubscribe, **M** move to the suggested folder, **N** create a new folder and move them there, **T** trash, **S** skip.

## Step 5: Look through your senders

The **Senders** tab lists everyone who emails you, with the most frequent first:

![Senders: who fills your mailbox, with a suggestion for each](screenshot-senders.png)

For each sender you see:
- how many emails and how much space;
- what share you've actually opened;
- how many are still in your inbox;
- a **suggestion** with its reason, such as "unsubscribe: you've opened 7% of 260 emails".

Useful things to try:

- **Sort by Size** to find what fills your storage.
- **Mailing lists only** to see just the newsletters and shops.
- Switch **Group by** to **Domain** to see whole companies at once (everything from `amazon.com`, for example), and act on them together.
- Click **Open in Gmail** on any row to look at that sender's emails in Gmail before deciding.
- Tick several senders to act on them all at once.

The buttons on each row: **Archive** (out of the inbox, kept in All Mail), **Move** (into a folder, see the next step), **Unsubscribe**, and **Trash**. Many rows also have a **Suggested: …** button that does the suggested thing in one click (after the usual preview).

If there's a sender you never want touched, a family member or your employer, click their name and choose **Protect**. Protect anyone whose mail should never be touched.

**Want smarter suggestions?** The **AI suggestions** panel can read each sender's recent subject lines and label it (newsletter, shop, receipts, notifications, personal, work) with a one-line summary:
- **Local model** (the default): uses an AI model running on your own computer, so nothing leaves it. This needs a local model server such as Ollama or llama.cpp.
- **Cloud:** faster, but sends subject lines and previews to the provider. Set it up in **AI settings** (choose **Cloud**, paste the API key, **Test**, **Save**). The app asks before sending anything.

AI is optional: everything works without it.

## Step 6: Organise what's left into folders

In Gmail, a **folder is a label**, and folders can be nested: `Shopping/Amazon` sits inside `Shopping`.

The **Organize** and **Folders** pages have three tools:

![Organize: folders, moving mail, and a suggested structure](screenshot-organize.png)

**1. Let it suggest a structure.** Click **Suggest folders**. It proposes folders such as Finance, Travel, Receipts, Shopping, Newsletters and Notifications/GitHub, and which senders go in each. Rename any folder, untick senders you'd rather keep in the inbox, then click **Apply structure**. For each sender it:
- moves the existing emails into the folder;
- creates a **Gmail filter**, so their future emails go straight into the folder.

People you write to are left out of the suggestion (you can still move their mail yourself).

**2. Move mail yourself.** In **Move mail**, choose what to move (some senders, a whole domain, or any Gmail search) and where to:

| From | Means |
|---|---|
| **The inbox** | the usual: into the folder, out of the inbox |
| **Another folder** | out of that folder, into the new one |
| **All mail** | wherever it is now, it ends up in exactly this folder |

**3. Tidy the folders.** The **Folders** page shows every folder with how many emails it holds. You can create, rename (sub-folders follow), merge two folders into one, or delete a folder. Deleting a folder never deletes its emails; they just lose that label. Click a folder to open its panel: its numbers, top senders, age breakdown, and one-click suggestions such as splitting it into sub-folders or cleaning up old mail.

## Step 7: Keep it tidy automatically

**Rules** (the **Rules** tab) keep new mail organised: "emails from this sender, domain or search go to this folder". A rule files the existing emails and creates a Gmail filter for new ones, so it keeps working even when gmail-cleaner isn't running.

A rule can also **clean up its folder over time**: for example, *trash GitHub notifications after 90 days* or *archive receipts after 30 days*. Click **Preview clean-up** to see what that would do now, then run it.

**Suggested rules**, at the top of the Rules page, are rules worked out from how you already handle your mail: senders you always file, senders you never open, notifications, receipts. Each says why and how many emails it affects; **Set up** creates it in one click.

To run the clean-up every day automatically, open **Keep it tidy** in the sidebar and turn it on (Linux; it installs a small background timer for your user, and is off until you turn it on). Elsewhere, add one line to your scheduler (`crontab -e` on macOS):

```
0 7 * * *  gmail-cleaner sync && gmail-cleaner retention
```

---

## If you change your mind

Open the **History** tab: every change is listed, newest first. Click **Undo** to reverse one: archived emails return to the inbox, trashed ones come back from Trash, and moved ones go back exactly where they were. **Undo all from today** reverses everything done today. Three things can't be undone, and the app warns you before each: unsubscribing, merging folders and deleting folders.

You can also always fix things in Gmail itself: Trash keeps emails for 30 days, and labels can be changed there as usual.

## Common questions

**Is my email sent anywhere?**
No. gmail-cleaner runs on your computer and talks to Google directly. It stores only email headers and Gmail's short previews, in a private file on your computer. It never reads full emails or attachments. The only exception is AI suggestions with the **Cloud** option, which sends subjects and previews to that provider, and the app asks first. Details: [Privacy and safety](PRIVACY-AND-SAFETY.md).

**Will it delete emails I need?**
- It can't delete anything permanently.
- Trash keeps emails for 30 days.
- Starred emails are never touched, and important ones and protected senders are skipped by default.
- Every change is previewed and can be undone.

**Does it keep running in the background?**
Only if you turn on **Keep it tidy**. Otherwise it runs while the app is open. The **rules** you create keep working anyway, because they become Gmail filters inside Gmail itself.

**Can I just tell it what to do?**
Yes: press **/** and type, for example, "trash promotions older than 6 months". It shows a preview of every step before anything happens. See [the command bar](START-AND-USE.md#the-command-bar).

**Google asks me to sign in again every week.**
Your Google project is in "Testing" mode, which limits sign-ins to 7 days. [Publish it](SETUP-GOOGLE.md#staying-signed-in) (no review needed for personal use).

**How do I remove it completely?**
1. Run `gmail-cleaner logout` (this also revokes its access at Google).
2. If you turned on Keep it tidy, run `gmail-cleaner automation off`.
3. Delete `~/.local/share/gmail-cleaner/` and `~/.config/gmail-cleaner/`.
4. Run `pipx uninstall gmail-cleaner`.
