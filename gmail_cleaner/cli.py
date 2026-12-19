"""gmail-cleaner: clean up and organise Gmail from the command line.

gmail-cleaner auth                      sign in (once; see docs/SETUP-GOOGLE.md)
gmail-cleaner sync                      fetch message metadata (first run: everything; later: changes)
gmail-cleaner wins                      the biggest clean-ups available (`--apply ID` to do one)
gmail-cleaner senders --subscriptions   who sends you the most, with suggestions
gmail-cleaner archive news@shop.com     preview, confirm, apply (undo with `gmail-cleaner undo ID`)
gmail-cleaner move --domain shop.com --folder Shopping --from all
gmail-cleaner organize                  a suggested folder structure (`--apply` to use it)
gmail-cleaner serve                     the web app on http://127.0.0.1:8770
gmail-cleaner --demo senders            try any command on a synthetic mailbox, no Google account needed
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time

from . import __version__, actions, analyze, auth, core, insights, organize, sync
from .gmail import GmailError

DEMO_DIR = os.path.expanduser(os.environ.get("GMAIL_CLEANER_DEMO_DIR", "~/.cache/gmail-cleaner/demo"))
_DEMO: dict = {}  # the demo account for this process: {"account": Account, "server": ...}


class CLIError(Exception):
    pass


# ---------- output ----------


def _colour() -> bool:
    return sys.stdout.isatty() and not os.environ.get("NO_COLOR")


def style(text: str, code: str) -> str:
    return f"\033[{code}m{text}\033[0m" if _colour() else text


def bold(t: str) -> str:
    return style(t, "1")


def dim(t: str) -> str:
    return style(t, "2")


def human_size(n: int | None) -> str:
    return insights.human_size(float(n or 0))  # decimal units, the same as the web app


def day(ts: int | float | None) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(ts)) if ts else "-"


def table(rows: list[list], headers: list[str], right: set[int] = frozenset()) -> None:
    """Print an aligned table. `right` holds indexes of right-aligned columns."""
    cells = [[str(c) for c in r] for r in rows]
    widths = [max([len(h)] + [len(r[i]) for r in cells]) for i, h in enumerate(headers)]

    def line(vals):
        return "  ".join(v.rjust(widths[i]) if i in right else v.ljust(widths[i]) for i, v in enumerate(vals)).rstrip()

    print(bold(line(headers)))
    for r in cells:
        print(line(r))


def emit_json(obj) -> None:
    print(json.dumps(obj, indent=2, default=str))


def say(msg: str) -> None:
    print(msg, flush=True)


def progress(msg: str) -> None:
    print(dim(f"  {msg}"), file=sys.stderr, flush=True)


def confirm(question: str, yes: bool) -> bool:
    if yes:
        return True
    if not sys.stdin.isatty():
        raise CLIError("not confirmed: run it again with --yes to apply (or --dry-run to only preview)")
    try:
        return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


# ---------- the account ----------


def demo_account():
    """One synthetic mailbox per process (behind the fake Gmail server), synced on first use."""
    if "account" not in _DEMO:
        os.makedirs(DEMO_DIR, exist_ok=True)
        for suffix in ("", "-wal", "-shm"):  # a fresh mailbox each run: start the cache from scratch too
            try:
                os.remove(os.path.join(DEMO_DIR, "demo.sqlite3" + suffix))
            except FileNotFoundError:
                pass
        acct, srv = core.demo_account(DEMO_DIR)
        sync.sync(acct.gmail, acct.store)
        _DEMO.update(account=acct, server=srv)
    return _DEMO["account"]


def account(args):
    if args.demo:
        return demo_account()
    return core.open_account(getattr(args, "account", None), interactive=args.command == "auth")


# ---------- commands: account and sync ----------


def cmd_auth(args):
    email = auth.add_account(open_browser=not args.no_browser)
    say(f"Signed in as {bold(email)} (now the current account). Next: gmail-cleaner sync")


def cmd_accounts(args):
    accts = auth.accounts()
    if args.json:
        return emit_json(accts)
    if not accts:
        return say("No accounts yet. Add one with: gmail-cleaner auth")
    for a in accts:
        say(("* " if a["current"] else "  ") + a["email"] + (dim("  (current)") if a["current"] else ""))
    say(dim("Switch with: gmail-cleaner use EMAIL    Add another: gmail-cleaner auth"))


def cmd_use(args):
    auth.set_current(args.email)
    say(f"Now working on {bold(args.email.lower())}.")


def cmd_logout(args):
    email = args.email or auth.current_email()
    if not email:
        return say("Not signed in.") if not auth.sign_out() else say("Signed out.")
    if not auth.remove_account(email, delete_data=args.delete_data):
        return say(f"No saved sign-in for {email}.")
    nxt = auth.current_email()
    say(f"Signed out of {email}" + (" and deleted its local cache" if args.delete_data else "") + "." + (f" Current account: {nxt}." if nxt else ""))


def cmd_sync(args):
    acct = account(args)
    r = sync.sync(acct.gmail, acct.store, full=args.full, query=args.query or "", limit=args.limit, progress=progress)
    say("Synced: " + ", ".join(f"{k} {v}" for k, v in r.items()) + f". {acct.store.count()} messages in the cache.")


def cmd_overview(args):
    acct = account(args)
    o = analyze.overview(acct.store, acct.me)
    if args.json:
        return emit_json(o)
    say(f"{bold(acct.me)}" + (dim("  (demo mailbox)") if acct.demo else ""))
    table(
        [
            ["messages", o["n"]],
            ["total size", human_size(o["size"])],
            ["unread", o["unread"]],
            ["in the inbox", o["inbox"]],
            ["senders", o["senders"]],
            ["from mailing lists", o["subscriptions"]],
        ],
        ["", ""],
        right={1},
    )


# ---------- commands: looking ----------


def cmd_senders(args):
    acct = account(args)
    rows = analyze.senders(
        acct.store,
        acct.me,
        search=args.search or "",
        min_count=args.min,
        subscriptions_only=args.subscriptions,
        older_than_days=args.older_than or 0,
        sort=args.sort,
        limit=args.limit,
    )
    if args.json:
        return emit_json(rows)
    if not rows:
        return say("No senders match.")
    table(
        [
            [
                r["from_addr"][:40],
                r["n"],
                r["unread"],
                r["inbox"],
                human_size(r["size"]),
                day(r["newest"]),
                "yes" if r["has_unsubscribe"] else "",
                (r.get("ai") or {}).get("suggestion") or r["suggestion"],
                r["category"],
            ]
            for r in rows
        ],
        ["SENDER", "EMAILS", "UNREAD", "INBOX", "SIZE", "LATEST", "UNSUB", "SUGGEST", "CATEGORY"],
        right={1, 2, 3, 4},
    )


def cmd_show(args):
    acct = account(args)
    sender = args.sender.lower()
    rows = [r for r in analyze.senders(acct.store, acct.me, search=sender, limit=2000) if r["from_addr"] == sender]
    if not rows:
        raise CLIError(f"no mail from {sender} in the cache (try `gmail-cleaner sync`)")
    r = rows[0]
    if args.json:
        return emit_json({**r, "messages": acct.store.messages_of(sender, limit=args.limit)})
    say(bold(f"{r.get('name') or ''} <{sender}>".strip()))
    say(f"  {r['n']} emails, {human_size(r['size'])}, {r['unread']} unread, {r['inbox']} in the inbox; {day(r['oldest'])} to {day(r['newest'])}")
    flags = [f for f, on in (("you write to them", r["you_wrote_to"]), ("protected", r["protected"])) if on]
    if r["has_unsubscribe"]:
        flags.append("one-click unsubscribe" if r["one_click"] else "has an unsubscribe link")
    if flags:
        say("  " + ", ".join(flags))
    say(f"  suggestion: {bold(r['suggestion'])}" + (f" ({r['why']})" if r["why"] else ""))
    say(f"  in Gmail: {insights.gmail_link(acct.me, 'from:' + sender)}")
    if r.get("ai"):
        say(f"  AI ({r['ai']['model']}): {r['ai']['suggestion']}: {r['ai']['summary']}")
    say("")
    table(
        [[day(m["date"]), human_size(m["size"]), (m["subject"] or "(no subject)")[:70]] for m in acct.store.messages_of(sender, args.limit)],
        ["DATE", "SIZE", "SUBJECT"],
        right={1},
    )


def cmd_largest(args):
    acct = account(args)
    rows = analyze.largest(acct.store, acct.me, args.limit)
    if args.json:
        return emit_json(rows)
    table(
        [[human_size(m["size"]), day(m["date"]), m["from_addr"][:35], (m["subject"] or "")[:55]] for m in rows],
        ["SIZE", "DATE", "FROM", "SUBJECT"],
        right={0},
    )


# ---------- commands: cleaning ----------


def build_plan(acct, args) -> actions.Plan:
    source = organize.resolve_folder(acct.gmail, args.source) if args.kind == "move" else "INBOX"
    common = dict(include_important=args.include_important, force=args.force, label=args.folder, source=source)
    if args.query:
        q = args.query + (f" older_than:{args.older_than}d" if args.older_than else "")
        return actions.plan_query(acct.gmail, acct.store, args.kind, q, **common)
    senders = list(args.senders)
    if args.domain:
        senders += actions.senders_in_domain(acct.store, args.domain)
        if not senders:
            raise CLIError(f"no mail from the domain {args.domain} in the cache")
    if not senders:
        raise CLIError("say which mail: one or more senders, --domain D, or --query 'gmail search'")
    return actions.plan(acct.store, args.kind, senders, older_than_days=args.older_than or 0, **common)


def show_plan(p: actions.Plan) -> None:
    say(bold("Plan: ") + p.describe())
    for sender, why in p.refused.items():
        say(dim(f"  refused {sender}: {why}"))


def cmd_action(args):
    if args.kind in ("label", "move") and not args.folder:
        raise CLIError(f"{args.kind} needs --folder NAME")
    acct = account(args)
    p = build_plan(acct, args)
    if args.json and args.dry_run:
        return emit_json(p.as_dict())
    show_plan(p)
    if not p.ids:
        return say("Nothing to do.")
    if args.dry_run:
        return say(dim("Dry run: nothing changed."))
    if not confirm(f"Apply to {insights._n(len(p.ids), 'message')}?", args.yes):
        return say("Cancelled.")
    r = actions.apply(acct.gmail, acct.store, p)
    say(f"Done: {insights._n(r['changed'], 'message')}. Undo with: gmail-cleaner undo {r['action_id']}")


# ---------- commands: insights ----------


def cmd_wins(args):
    acct = account(args)
    wins = insights.quick_wins(acct.store, acct.me)
    if args.apply:
        return apply_win(acct, wins, args)
    if args.json:
        return emit_json(wins)
    if not wins:
        return say("Nothing obvious to clean up (sync first if you haven't).")
    for w in wins:
        size = f", {human_size(w['bytes'])}" if w["bytes"] else ""
        say(f"{bold(w['id']):<{24 if not _colour() else 32}} {w['title']}  ({w['messages']:,} emails{size})")
        say(dim(f"{'':24} {w['detail']}"))
    say(dim("\nPreview and apply one with: gmail-cleaner wins --apply ID"))


def apply_win(acct, wins, args):
    w = next((x for x in wins if x["id"] == args.apply), None)
    if not w:
        raise CLIError(f"no quick win {args.apply!r} (see `gmail-cleaner wins`)")
    if not w["action"]:
        say(w["title"] + ". " + w["detail"])
        return cmd_largest(argparse.Namespace(**{**vars(args), "limit": 25, "json": False}))
    a = w["action"]
    p = (
        actions.plan_query(acct.gmail, acct.store, a["kind"], a["query"], label=a.get("label"))
        if a.get("query")
        else actions.plan(acct.store, a["kind"], a["senders"], label=a.get("label"))
    )
    unsub = w.get("unsubscribe") and args.unsubscribe
    show_plan(p)
    if unsub:
        say(f"First: unsubscribe from {insights._n(len(w['senders']), 'list')}: " + ", ".join(w["senders"]))
    if not p.ids and not unsub:
        return say("Nothing to do.")
    if args.dry_run:
        return say(dim("Dry run: nothing changed."))
    if not confirm("Go ahead?", args.yes):
        return say("Cancelled.")
    if unsub:
        manual = []
        for s in w["senders"]:
            try:
                r = actions.unsubscribe(acct.store, s)
            except actions.ActionError as e:
                manual.append(f"{s}: {e}")
                continue
            if r["method"] != "one-click" or not r["ok"]:
                manual.append(f"{s}: " + (r.get("url") or (r.get("mailto") or "").removeprefix("mailto:") or "no link"))
        say(f"Unsubscribed from {insights._n(len(w['senders']) - len(manual), 'list')} in one click.")
        for m in manual:
            say(dim(f"  finish yourself: {m}"))
    if p.ids:
        r = actions.apply(acct.gmail, acct.store, p)
        say(f"Done: {insights._n(r['changed'], 'message')}. Undo with: gmail-cleaner undo {r['action_id']}")


def cmd_storage(args):
    acct = account(args)
    s = insights.storage(acct.store, acct.me)
    if args.json:
        return emit_json(s)
    say(bold(f"{human_size(s['total_bytes'])} in the local cache"))
    for title, rows, label, value in (
        ("By year", s["by_year"], "year", "bytes"),
        ("By Gmail category", s["by_category"], "category", "bytes"),
        ("Top domains", s["by_domain"], "domain", "size"),
    ):
        say("")
        top = max([r[value] for r in rows] or [1]) or 1
        say(bold(title))
        for r in rows:
            bar = "█" * max(1, round(24 * r[value] / top))
            say(f"  {str(r[label] or '?'):<24} {human_size(r[value]):>9}  {bar}")


def cmd_domains(args):
    acct = account(args)
    rows = insights.domains(acct.store, acct.me, sort=args.sort, limit=args.limit)
    if args.json:
        return emit_json(rows)
    table(
        [[d["domain"], d["senders"], d["n"], d["unread"], d["inbox"], human_size(d["size"]), day(d["newest"])] for d in rows],
        ["DOMAIN", "SENDERS", "EMAILS", "UNREAD", "INBOX", "SIZE", "LATEST"],
        right={1, 2, 3, 4, 5},
    )


def cmd_export(args):
    acct = account(args)
    data = insights.export_csv(acct.store, acct.me)
    if args.output and args.output != "-":
        with open(args.output, "w", encoding="utf-8", newline="") as f:
            f.write(data)
        say(f"Wrote {data.count(chr(10)) - 1} senders to {args.output}")
    else:
        sys.stdout.write(data)


def cmd_unsubscribe(args):
    acct = account(args)
    r = actions.unsubscribe(acct.store, args.sender)
    if r["method"] == "one-click":
        say(r["description"] if r["ok"] else f"{r['description']}. Open {r['url']} to finish.")
    elif r.get("url"):
        say(f"{args.sender} has no one-click unsubscribe. Open this page to unsubscribe:\n  {r['url']}")
    else:
        say(f"{args.sender} unsubscribes by email. Send an email to:\n  {r['mailto'].removeprefix('mailto:')}")
    say(dim(f"Tip: gmail-cleaner filter {args.sender}  keeps anything they still send out of the inbox."))


def cmd_filter(args):
    acct = account(args)
    r = actions.make_filter(acct.gmail, acct.store, args.sender.lower(), label=args.folder, mark_read=args.mark_read)
    say(f"Filter created: {r['description']}. Undo with: gmail-cleaner undo {r['action_id']}")


def cmd_protect(args):
    acct = account(args)
    on = args.command == "protect"
    acct.store.protect(args.sender, on)
    say(f"{args.sender} is {'protected: cleaning actions skip it' if on else 'no longer protected'}.")


# ---------- commands: organising ----------


def cmd_folders(args):
    acct = account(args)
    rows = organize.folders(acct.gmail, acct.store)
    if args.json:
        return emit_json(rows)
    if not rows:
        return say("No folders yet. Create one with: gmail-cleaner folder create NAME")
    table(
        [["  " * f["depth"] + f["name"].rsplit("/", 1)[-1], f["total"], f["unread"]] for f in rows],
        ["FOLDER", "EMAILS", "UNREAD"],
        right={1, 2},
    )


def folder_id(acct, name: str) -> str:
    lid = organize.resolve_folder(acct.gmail, name)
    if lid in ("INBOX", "ALL"):
        raise CLIError(f"{name!r} is not a folder you can change")
    return lid


def cmd_folder(args):
    acct = account(args)
    g, st = acct.gmail, acct.store
    if args.folder_cmd == "create":
        organize.create_folder(g, args.name)
        say(f"Created {organize.valid_folder(args.name)}.")
    elif args.folder_cmd == "rename":
        r = organize.rename_folder(g, st, folder_id(acct, args.name), args.new_name)
        say("Renamed: " + "; ".join(f"{a} -> {b}" for a, b in r["renamed"]))
    elif args.folder_cmd == "merge":
        src, dst = folder_id(acct, args.source), folder_id(acct, args.target)
        if not confirm(f"Move every message from {args.source} into {args.target} and delete {args.source}?", args.yes):
            return say("Cancelled.")
        say(organize.merge_folders(g, st, src, dst)["description"] + ".")
    elif args.folder_cmd == "delete":
        r = organize.delete_folder(g, st, folder_id(acct, args.name), force=args.force)
        say(f"Deleted {r['deleted']}; its {insights._n(r['messages_kept'], 'message')} are kept.")


def cmd_organize(args):
    acct = account(args)
    structure = organize.suggest_structure(acct.store, acct.me, min_count=args.min)
    if args.json and not args.apply:
        return emit_json(structure)
    if not structure:
        return say("No suggestions: nothing obvious to file. Run `gmail-cleaner classify` for AI suggestions.")
    for f in structure:
        say(bold(f"{f['folder']}") + dim(f"  {insights._n(len(f['senders']), 'sender')}, {insights._n(f['count'], 'email')}"))
        for s in f["senders"][: args.show]:
            say(f"  {s['address']:<40} {s['count']:>5}  " + dim(s["reason"]))
        if len(f["senders"]) > args.show:
            say(dim(f"  … and {len(f['senders']) - args.show} more"))
    if not args.apply:
        return say(dim("\nApply it with: gmail-cleaner organize --apply   (or file senders one by one with `move`)"))
    how = "move their mail there and add Gmail filters for new mail" if not args.no_filters else "move their mail there"
    if not confirm(f"Create these {len(structure)} folders and {how}?", args.yes):
        return say("Cancelled.")
    mapping = {f["folder"]: [s["address"] for s in f["senders"]] for f in structure}
    r = organize.apply_structure(acct.gmail, acct.store, mapping, create_filters=not args.no_filters)
    say(f"Done: {r['folders']} folders, {r['senders']} senders, {r['messages']} messages moved, {r['rules']} rules.")


def cmd_rules(args):
    acct = account(args)
    rows = acct.store.rules()
    if args.json:
        return emit_json(rows)
    if not rows:
        return say("No rules yet. Add one with: gmail-cleaner rule add --sender X --folder F")
    table(
        [
            [
                r["id"],
                f"{r['match']}: {r['pattern']}",
                r["folder"] or "-",
                "skip" if r["skip_inbox"] else "keep",
                "yes" if r["mark_read"] else "",
                f"{r['retention_action']} after {r['retention_days']}d" if r["retention_days"] else "",
            ]
            for r in rows
        ],
        ["ID", "MATCH", "FOLDER", "INBOX", "READ", "RETENTION"],
        right={0},
    )


def cmd_rule(args):
    acct = account(args)
    if args.rule_cmd == "delete":
        organize.delete_rule(acct.gmail, acct.store, args.id)
        return say(f"Rule {args.id} stopped (its Gmail filter is removed; filed mail stays where it is).")
    match, pattern = next((m, v) for m, v in (("sender", args.sender), ("domain", args.domain), ("query", args.query)) if v)
    if args.retention and not args.retention_action:
        raise CLIError("--retention needs --retention-action archive|trash")
    r = organize.add_rule(
        acct.gmail,
        acct.store,
        match,
        pattern,
        args.folder,
        skip_inbox=not args.keep_inbox,
        mark_read=args.mark_read,
        retention_days=args.retention,
        retention_action=args.retention_action,
        apply_now=not args.no_apply,
        include_important=args.include_important,
    )
    applied = (r["applied"] or {}).get("changed", 0)
    say(f"Rule {r['rule_id']} added: {r['description']}. {insights._n(applied, 'existing message')} filed now.")


def cmd_retention(args):
    acct = account(args)
    res = organize.run_retention(acct.gmail, acct.store, dry_run=args.dry_run)
    if args.json:
        return emit_json(res)
    if not res:
        return say("No rules with a retention period. Add one with --retention DAYS --retention-action archive|trash.")
    for r in res:
        verb = "would" if args.dry_run else "did"
        line = f"{r['folder']}: {verb} {r['action']} {insights._n(r['count'], 'message')} older than {r['older_than_days']} days"
        if r.get("action_id"):
            line += f" (undo: gmail-cleaner undo {r['action_id']})"
        say(line)


# ---------- commands: history ----------


def cmd_history(args):
    acct = account(args)
    rows = acct.store.actions(args.limit)
    if args.json:
        return emit_json(rows)
    if not rows:
        return say("Nothing done yet.")
    table(
        [
            [
                r["id"],
                time.strftime("%Y-%m-%d %H:%M", time.localtime(r["at"])),
                r["kind"],
                r["count"],
                "undone" if r["undone_at"] else ("yes" if r["undoable"] else ""),
                r["detail"][:70],
            ]
            for r in rows
        ],
        ["ID", "WHEN", "ACTION", "EMAILS", "UNDO", "DETAIL"],
        right={0, 3},
    )


def cmd_undo(args):
    acct = account(args)
    r = actions.undo(acct.gmail, acct.store, args.id)
    say(f"Undone: action {r['undone']} ({insights._n(r['messages'], 'message')}).")


# ---------- commands: AI ----------


def cmd_classify(args):
    from . import llm

    acct = account(args)
    rows = analyze.senders(acct.store, acct.me, min_count=args.min, limit=args.limit)
    if args.backend == "cloud":
        cfg = llm.config("cloud")
        say(
            f"Privacy: for {len(rows)} senders, their addresses, subject lines and short previews will be sent to "
            f"{cfg['url']} ({cfg['model']}). Use --backend local to keep everything on this machine."
        )
        if not confirm("Send them?", args.yes):
            return say("Cancelled.")
    r = llm.classify(acct.store, rows, backend=args.backend, progress=progress)
    say(f"Classified {insights._n(r['classified'], 'sender')} with {r['model']}" + (f"; {len(r['failed'])} failed" if r["failed"] else "") + ".")
    say(dim("See the suggestions with: gmail-cleaner senders   (or gmail-cleaner organize)"))


# ---------- commands: plain-English commands, triage, autopilot ----------


def _label_names(acct) -> dict[str, str]:
    return {lab["id"]: lab["name"] for lab in acct.gmail.labels()}


def cmd_ask(args):
    from . import filters, nl

    acct = account(args)
    labels = _label_names(acct)
    text = " ".join(args.text)
    try:
        c = nl.parse_command(text, labels, args.backend, store=acct.store, me=acct.me)
    except nl.NLError as e:
        raise CLIError(str(e)) from e
    if args.json and args.dry_run:
        return emit_json(c)
    say(bold("Understood: ") + c["explanation"] + dim(f"  ({c['via']})"))
    for u in c["unsure"]:
        say(dim(f"  unsure: {u}"))
    if c["kind"] == "filter":
        res = filters.run(acct.store, acct.me, c["target"]["filter"], limit=args.limit)
        say(f"{insights._n(res['total'], 'email')} match.")
        for m in res["rows"]:
            say(f"  {day(m['date'])}  {m['from_addr'][:40]:40}  {(m['subject'] or '')[:70]}")
        return None
    if c["kind"] == "rule":
        r = c["rule"]
        say(bold("Rule: ") + f"{r['match']} {r['pattern']} -> {r['folder'] or '(no folder)'}" + (" (skips the inbox)" if r["skip_inbox"] else ""))
        if args.dry_run:
            return say(dim("Dry run: nothing changed."))
        if not confirm("Add this rule (it also files the matching mail already there)?", args.yes):
            return say("Cancelled.")
        res = organize.add_rule(acct.gmail, acct.store, **r)
        return say(f"Rule {res['rule_id']} added: {res['description']}.")
    if c["kind"] not in ("archive", "read", "trash", "label", "move", "mark_unread", "star", "unstar"):
        return _ask_steps(acct, c, labels, args)
    p = nl.to_plan(acct.gmail, acct.store, acct.me, c, labels)
    show_plan(p)
    if not p.ids:
        return say("Nothing to do.")
    if args.dry_run:
        return say(dim("Dry run: nothing changed."))
    if not confirm(f"Apply to {insights._n(len(p.ids), 'message')}?", args.yes):
        return say("Cancelled.")
    r = actions.apply(acct.gmail, acct.store, p)
    say(f"Done: {insights._n(r['changed'], 'message')}. Undo with: gmail-cleaner undo {r['action_id']}")


def _ask_steps(acct, c: dict, labels, args):
    """Folder changes, unsubscribe links, protection, retention and multi-step plans: preview, confirm, execute."""
    from . import nl

    try:
        pv = nl.preview(acct.gmail, acct.store, acct.me, c["id"], labels)
    except nl.NLError as e:
        raise CLIError(str(e)) from e
    for i, st in enumerate(pv["steps"], 1):
        say(f"  {i}. {st['summary']}")
        for subj in st["samples"][:3]:
            say(dim(f"       {subj}"))
        for key, n in st["left_alone"].items():
            say(dim(f"       left alone: {n} {key}"))
        for u in st.get("unsubscribe") or []:
            say(f"       {u['sender']}: {u['url'] or u['mailto'] or 'no unsubscribe link'}")
    if pv["over_cap"] and not args.big:
        say(f"That changes {insights._n(pv['total']['count'], 'email')}: more than {nl.CAP:,} needs --big.")
        return None
    if args.dry_run:
        return say(dim("Dry run: nothing changed."))
    if not confirm("Do it?", args.yes):
        return say("Cancelled.")
    try:
        res = nl.execute(acct.gmail, acct.store, acct.me, c["id"], labels, confirm=True, confirm_big=args.big)
    except nl.NLError as e:
        raise CLIError(str(e)) from e
    for r in res["results"]:
        say(("  done: " if r["ok"] else "  failed: ") + r["summary"])
    if res["undo_ids"]:
        say(dim("Undo with: " + "; ".join(f"gmail-cleaner undo {a}" for a in res["undo_ids"])))
    return None


def _triage_apply(acct, opt: dict, folder: str | None) -> str:
    a = opt.get("action")
    if not a:
        return "kept"
    sender = a["target"]["senders"][0]
    if a["kind"] == "unsubscribe":
        r = actions.unsubscribe(acct.store, sender)
        extra = "" if r.get("ok") else f" (finish at {r.get('url') or r.get('mailto')})"
        p = actions.plan(acct.store, "archive", [sender])
        n = actions.apply(acct.gmail, acct.store, p)["changed"] if p.ids else 0
        return f"unsubscribed{extra}; archived {n}"
    p = actions.plan(acct.store, a["kind"], [sender], label=folder if a["kind"] == "move" else None)
    if not p.ids:
        return "nothing to change"
    r = actions.apply(acct.gmail, acct.store, p)
    return f"{a['kind']}: {insights._n(r['changed'], 'message')} (undo: gmail-cleaner undo {r['action_id']})"


def cmd_triage(args):
    from . import triage

    acct = account(args)
    if args.reset:
        n = triage.reset(acct.store)
        return say(f"Forgot {insights._n(n, 'decision')}: every inbox sender is back in the queue.")
    q = triage.queue(acct.store, acct.me, _label_names(acct), limit=args.limit)
    if args.json or not sys.stdin.isatty():
        if args.json:
            return emit_json(q)
        for e in q:
            say(f"{e['count_in_inbox']:5}  {e['sender'][:45]:45}  {e['suggestion']['title']}")
        return None
    if not q:
        return say("Inbox triage: nothing left. (gmail-cleaner triage --reset to start over)")
    for i, e in enumerate(q, 1):
        say("")
        say(bold(f"[{i}/{len(q)}] {e['name'] or e['sender']}") + dim(f"  {e['sender']}"))
        say(f"  {insights._n(e['count_in_inbox'], 'email')} in the inbox, {e['unread']} unread; newest {day(e['newest'])}")
        for s in e["subjects"]:
            say(dim(f"    {s[:90]}"))
        if e["ai"]:
            say(dim(f"  AI: {e['ai']['summary']}"))
        say(f"  Suggested: {e['suggestion']['title']}" + (dim(f" ({e['suggestion']['why']})") if e["suggestion"].get("why") else ""))
        keys = {o["key"]: o for o in e["options"]}
        menu = "  ".join(f"[{o['key']}] {o['label']}" for o in e["options"]) + "  [s] Skip  [q] Quit"
        while True:
            try:
                k = input(f"  {menu}: ").strip().lower()[:1]
            except EOFError:
                k = "q"
            if k == "q":
                return say("Stopped. Decisions so far are remembered.")
            if k == "s":
                break
            if k in keys:
                opt, folder = keys[k], keys[k].get("folder")
                if k == "m" and not folder:
                    folder = input("  Folder: ").strip()
                    if not folder:
                        continue
                    organize.valid_folder(folder)
                say("  " + _triage_apply(acct, opt, folder))
                triage.decide(acct.store, e["sender"], opt["decision"])
                break
    say("")
    say("Done with this batch. Run gmail-cleaner triage again for the next senders.")


def cmd_autopilot(args):
    from . import automation

    acct = account(args)
    tasks = tuple(t.strip() for t in args.tasks.split(",") if t.strip())
    if set(tasks) - set(automation.TASKS):
        raise CLIError(f"--tasks takes: {', '.join(automation.TASKS)}")
    r = automation.run(acct=acct, tasks=tasks)
    if args.json:
        emit_json(r)
    else:
        say(("Autopilot: " if r["ok"] else "Autopilot (with errors): ") + r["summary"])
    if not r["ok"]:
        raise CLIError("; ".join(r["errors"]))


def cmd_automation(args):
    from . import automation

    try:
        if args.state == "on":
            email = args.account
            if args.demo:
                raise CLIError("the autopilot works on a signed-in account, not the demo")
            st = automation.enable(args.schedule, args.time, email)
            return say(
                f"Autopilot on: {st['schedule']} for {st['account']} (sync, then your retention rules). Turn off: gmail-cleaner automation off"
            )
        if args.state == "off":
            automation.disable()
            return say("Autopilot off: the timer is stopped and removed.")
        store = None
        email = args.account or auth.current_email()
        if email and not args.demo:
            from .store import Store

            store = Store.for_account(email)
        st = automation.status(store)
    except automation.AutomationError as e:
        raise CLIError(str(e)) from e
    if args.json:
        return emit_json(st)
    if not st["supported"]:
        return say(f"Autopilot unavailable: {st['reason']}")
    say(f"Autopilot: {'on, ' + st['schedule'] + ' for ' + str(st['account']) if st['enabled'] else 'off'}")
    if st["last_result"]:
        say(f"Last run {day(st['last_run'])}: {st['last_result'].get('summary', '')}")


# ---------- commands: web ----------


def cmd_serve(args):
    from . import web

    acct = account(args)
    web.serve(acct, args.port, not args.no_browser)


def cmd_demo(args):
    from . import web

    acct = demo_account()
    say(f"Demo mailbox: {acct.store.count()} synthetic messages; nothing touches a real account.")
    web.serve(acct, args.port, not args.no_browser)


# ---------- the parser ----------


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="gmail-cleaner",
        description=__doc__.split("\n\n")[0],
        epilog=__doc__.split("\n\n", 1)[1],
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--version", action="version", version=f"gmail-cleaner {__version__}")
    ap.add_argument("--demo", action="store_true", help="use a synthetic mailbox (no Google account needed)")
    ap.add_argument("--account", metavar="EMAIL", help="work on this signed-in account (default: the current one)")
    sub = ap.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def cmd(name, fn, help_, **kw):
        p = sub.add_parser(name, help=help_, **kw)
        p.set_defaults(fn=fn)
        return p

    def listing(p):
        p.add_argument("--json", action="store_true", help="machine-readable output")
        return p

    p = cmd("auth", cmd_auth, "sign in to Gmail (opens the browser)")
    p.add_argument("--no-browser", action="store_true", help="print the sign-in link instead of opening it")
    p = cmd("logout", cmd_logout, "sign out of an account (the current one by default) and revoke its access")
    p.add_argument("email", nargs="?", help="the account to sign out of")
    p.add_argument("--delete-data", action="store_true", help="also delete that account's local cache")
    listing(cmd("accounts", cmd_accounts, "the Gmail accounts you've signed in to"))
    p = cmd("use", cmd_use, "switch the current account")
    p.add_argument("email")
    p = cmd("sync", cmd_sync, "fetch message metadata into the local cache")
    p.add_argument("--full", action="store_true", help="re-list everything instead of fetching changes")
    p.add_argument("--query", help="only mail matching a Gmail search (first sync), e.g. 'older_than:1y'")
    p.add_argument("--limit", type=int, help="at most this many messages (newest first)")
    listing(cmd("overview", cmd_overview, "totals: messages, size, unread, inbox, senders"))

    p = listing(cmd("senders", cmd_senders, "senders with counts, sizes and suggestions"))
    p.add_argument("--search", help="match address, name or subject")
    p.add_argument("--sort", choices=["count", "size", "unread", "oldest", "name"], default="count")
    p.add_argument("--min", type=int, default=1, help="only senders with at least this many emails")
    p.add_argument("--subscriptions", action="store_true", help="only mailing lists (with an unsubscribe link)")
    p.add_argument("--older-than", type=int, metavar="DAYS", help="only senders silent for this many days")
    p.add_argument("--limit", type=int, default=50)
    p = listing(cmd("show", cmd_show, "one sender: numbers, suggestion and recent subjects"))
    p.add_argument("sender")
    p.add_argument("--limit", type=int, default=15)
    p = listing(cmd("largest", cmd_largest, "the biggest emails"))
    p.add_argument("--limit", type=int, default=25)
    p = listing(cmd("wins", cmd_wins, "the biggest clean-ups available; --apply ID to do one"))
    p.add_argument("--apply", metavar="ID", help="preview and apply this quick win")
    p.add_argument(
        "--unsubscribe", action=argparse.BooleanOptionalAction, default=True, help="for mailing-list wins, unsubscribe first (default: yes)"
    )
    p.add_argument("--dry-run", action="store_true", help="only show the plan")
    p.add_argument("-y", "--yes", action="store_true", help="don't ask for confirmation")
    listing(cmd("storage", cmd_storage, "where the space goes: by year, category and domain"))
    p = listing(cmd("domains", cmd_domains, "senders grouped by domain"))
    p.add_argument("--sort", choices=["count", "size", "unread", "name"], default="count")
    p.add_argument("--limit", type=int, default=50)
    p = cmd("export", cmd_export, "every sender with numbers and suggestions, as CSV")
    p.add_argument("-o", "--output", help="file to write (default: standard output)")

    for kind, help_ in actions.KINDS.items():
        p = cmd(kind, cmd_action, help_)
        p.set_defaults(kind=kind)
        p.add_argument("senders", nargs="*", help="sender addresses")
        p.add_argument("--domain", help="every sender at this domain")
        p.add_argument("--query", help="every message a Gmail search finds, e.g. 'category:promotions older_than:1y'")
        p.add_argument("--folder", help="the folder (label) for label / move; 'A/B' is a sub-folder")
        if kind == "move":
            p.add_argument("--from", dest="source", default="inbox", help="inbox (default), all (all mail), or a folder name")
        else:
            p.set_defaults(source="inbox")
        p.add_argument("--older-than", type=int, metavar="DAYS", help="only mail older than this")
        p.add_argument("--include-important", action="store_true", help="also mail Gmail marked important")
        p.add_argument("--force", action="store_true", help="also protected senders and people you write to")
        p.add_argument("--dry-run", action="store_true", help="preview only")
        p.add_argument("--json", action="store_true", help="with --dry-run: the plan as JSON")
        p.add_argument("-y", "--yes", action="store_true", help="don't ask for confirmation")

    p = cmd("unsubscribe", cmd_unsubscribe, "unsubscribe from a mailing list")
    p.add_argument("sender")
    p = cmd("filter", cmd_filter, "a Gmail filter: future mail from SENDER skips the inbox")
    p.add_argument("sender")
    p.add_argument("--folder", help="also file it in this folder")
    p.add_argument("--mark-read", action="store_true")
    for name, help_ in (("protect", "never clean this sender's mail"), ("unprotect", "allow cleaning this sender again")):
        cmd(name, cmd_protect, help_).add_argument("sender")

    listing(cmd("folders", cmd_folders, "your folders (labels) as a tree, with counts"))
    p = cmd("folder", cmd_folder, "create, rename, merge or delete a folder")
    fs = p.add_subparsers(dest="folder_cmd", required=True, metavar="ACTION")
    fs.add_parser("create", help="create a folder (and its parents)").add_argument("name")
    q = fs.add_parser("rename", help="rename a folder and its sub-folders")
    q.add_argument("name")
    q.add_argument("new_name")
    q = fs.add_parser("merge", help="move everything from SOURCE into TARGET, then delete SOURCE")
    q.add_argument("source")
    q.add_argument("target")
    q.add_argument("-y", "--yes", action="store_true")
    q = fs.add_parser("delete", help="delete a folder (its messages are kept)")
    q.add_argument("name")
    q.add_argument("--force", action="store_true", help="even if it holds messages")

    p = listing(cmd("organize", cmd_organize, "a suggested folder structure; --apply to use it"))
    p.add_argument("--apply", action="store_true")
    p.add_argument("--no-filters", action="store_true", help="with --apply: move existing mail only, no Gmail filters")
    p.add_argument("--min", type=int, default=3, help="only senders with at least this many emails")
    p.add_argument("--show", type=int, default=8, help="senders to list per folder")
    p.add_argument("-y", "--yes", action="store_true")

    listing(cmd("rules", cmd_rules, "your rules: what gets filed where"))
    p = cmd("rule", cmd_rule, "add or delete a rule (files existing mail, and new mail through a Gmail filter)")
    rs = p.add_subparsers(dest="rule_cmd", required=True, metavar="ACTION")
    q = rs.add_parser("add", help="add a rule")
    target = q.add_mutually_exclusive_group(required=True)
    target.add_argument("--sender")
    target.add_argument("--domain")
    target.add_argument("--query", help="a Gmail search")
    q.add_argument("--folder")
    q.add_argument("--keep-inbox", action="store_true", help="label only: leave the mail in the inbox")
    q.add_argument("--mark-read", action="store_true")
    q.add_argument("--retention", type=int, metavar="DAYS", help="clean the folder's mail older than this")
    q.add_argument("--retention-action", choices=["archive", "trash"])
    q.add_argument("--no-apply", action="store_true", help="only new mail: leave existing mail where it is")
    q.add_argument("--include-important", action="store_true")
    rs.add_parser("delete", help="stop a rule").add_argument("id", type=int)

    p = listing(cmd("retention", cmd_retention, "run the retention rules (archive or trash old mail in folders)"))
    p.add_argument("--dry-run", action="store_true")

    p = listing(cmd("history", cmd_history, "what was done, newest first"))
    p.add_argument("--limit", type=int, default=30)
    cmd("undo", cmd_undo, "undo an action (see history)").add_argument("id", type=int)

    p = cmd("classify", cmd_classify, "AI suggestions for each sender (local model by default)")
    p.add_argument("--backend", choices=["local", "cloud"], default="local")
    p.add_argument("--limit", type=int, default=100, help="the biggest senders first")
    p.add_argument("--min", type=int, default=2)
    p.add_argument("-y", "--yes", action="store_true")

    p = cmd("ask", cmd_ask, "say it in plain English: 'archive all from news@shop.com older than a year'")
    p.add_argument("text", nargs="+")
    p.add_argument("--backend", choices=["local", "cloud", "offline"], help="the model (default: your AI settings; offline = built-in reader)")
    p.add_argument("--limit", type=int, default=20, help="for 'show ...': emails to list")
    p.add_argument("--dry-run", action="store_true", help="preview only")
    p.add_argument("--json", action="store_true", help="with --dry-run: what was understood, as JSON")
    p.add_argument("-y", "--yes", action="store_true", help="don't ask for confirmation")
    p.add_argument("--big", action="store_true", help=f"allow changing more than {5000:,} emails in one go")
    p = listing(cmd("triage", cmd_triage, "go through the inbox one sender at a time: keep, archive, unsubscribe, move, trash"))
    p.add_argument("--limit", type=int, default=20)
    p.add_argument("--reset", action="store_true", help="forget earlier decisions")
    p = listing(cmd("autopilot", cmd_autopilot, "one autopilot pass now: sync, then the retention rules"))
    p.add_argument("--tasks", default="sync,retention", help="comma-separated: sync, retention")
    p = listing(cmd("automation", cmd_automation, "turn the daily autopilot on or off (Linux, systemd user timer)"))
    p.add_argument("state", choices=["on", "off", "status"], nargs="?", default="status")
    p.add_argument("--schedule", choices=["daily", "weekly", "hourly"], default="daily")
    p.add_argument("--time", default="07:30", help="HH:MM (daily and weekly)")

    for name, fn, help_ in (("serve", cmd_serve, "the web app (on 127.0.0.1)"), ("demo", cmd_demo, "the web app on a synthetic mailbox")):
        p = cmd(name, fn, help_)
        p.add_argument("--port", type=int, default=8770)
        p.add_argument("--no-browser", action="store_true")
    return ap


def main(argv: list[str] | None = None) -> int:
    from . import automation, llm, nl, triage

    args = parser().parse_args(argv)
    try:
        args.fn(args)
        return 0
    except auth.AuthError as e:
        print(f"gmail-cleaner: {e}\nSee docs/SETUP-GOOGLE.md to connect your Gmail account.", file=sys.stderr)
    except (CLIError, actions.ActionError, organize.OrganizeError, llm.LLMError, nl.NLError, automation.AutomationError, triage.TriageError) as e:
        print(f"gmail-cleaner: {e}", file=sys.stderr)
    except GmailError as e:
        print(f"gmail-cleaner: {e}", file=sys.stderr)
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        return 130
    return 1


if __name__ == "__main__":
    sys.exit(main())
