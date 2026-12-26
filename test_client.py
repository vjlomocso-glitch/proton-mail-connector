#!/usr/bin/env python3
"""End-to-end test: starts server.py over stdio with the MCP client and calls every tool.

Prints counts and a few sender/subject lines only. Never prints credentials.

Phases:
  1. default (no capability flags): the original checks, plus the opt-in tools must be absent.
  2. each flag alone: only that flag's tool appears.
  3. all flags on: delete_draft and move_message are exercised on fresh "[test]" drafts only;
     delete_message is exercised only on a fresh test draft moved to Archive; send_message is
     never called with confirm=true, so no email is ever sent.
  4. cleanup: leftover "[test] connector draft" drafts are removed through delete_draft.

Usage:
  uv run python test_client.py            # all phases
  uv run python test_client.py --no-draft # no writes at all
"""
import asyncio
import json
import os
import sys
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

HERE = Path(__file__).resolve().parent
# Recipient written into test drafts. Drafts are never sent. Override with PROTON_MAIL_TEST_TO.
DRAFT_TO = os.environ.get("PROTON_MAIL_TEST_TO", "test@example.com")
DRAFT_SUBJECT = "[test] connector draft"
FLAGS = {
    "delete_draft": "PROTON_MAIL_ALLOW_DELETE_DRAFTS",
    "move_message": "PROTON_MAIL_ALLOW_MOVE",
    "delete_message": "PROTON_MAIL_ALLOW_DELETE",
    "send_message": "PROTON_MAIL_ALLOW_SEND",
}
BASE_TOOLS = ["list_folders", "list_receipts", "list_recent", "read_message", "save_draft", "search"]
ALL_ON = {flag: "1" for flag in FLAGS.values()}
results: list[tuple[str, bool, str]] = []


def record(name, ok, info=""):
    results.append((name, ok, info))
    print(f"{'PASS' if ok else 'FAIL'}  {name}  {info}")


def payload(res):
    if getattr(res, "is_error", False) or getattr(res, "isError", False):
        raise RuntimeError("; ".join(getattr(c, "text", "") for c in res.content))
    sc = getattr(res, "structured_content", None) or getattr(res, "structuredContent", None)
    if sc is not None:
        return sc
    return json.loads(res.content[0].text)


def is_error(res):
    return bool(getattr(res, "is_error", None) or getattr(res, "isError", None))


def error_text(res):
    return getattr(res.content[0], "text", "")[:160] if res.content else ""


def line(m):
    return f"uid={m['uid']} | {m['from']} | {m['subject'][:70]}"


@asynccontextmanager
async def server(env: dict[str, str] | None = None):
    # Flags are always set explicitly so the parent environment cannot leak them in.
    full_env = {flag: "0" for flag in FLAGS.values()}
    full_env.update(env or {})
    params = StdioServerParameters(command=sys.executable, args=[str(HERE / "server.py")], cwd=str(HERE), env=full_env)
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as s:
            await s.initialize()
            yield s


async def tool_names(s):
    return sorted(t.name for t in (await s.list_tools()).tools)


async def drafts_with_subject(s, subject, folder="Drafts"):
    # list_recent rather than search: right after a move, Bridge's TEXT search index can lag behind.
    dd = payload(await s.call_tool("list_recent", {"folder": folder, "limit": 200}))
    return [x for x in dd["messages"] if x["subject"] == subject]


async def make_test_draft(s, subject):
    d = payload(await s.call_tool("save_draft", {
        "to": DRAFT_TO, "subject": subject,
        "body": "Test draft created by the Proton Mail MCP connector test. Not sent."}))
    assert d["saved"] and d["subject"].startswith("[test]"), d
    return d


async def default_phase(do_draft):
    print("\n== Phase 1: default (no capability flags) ==")
    async with server() as s:
        names = await tool_names(s)
        record("list tools (default)", names == BASE_TOOLS, ", ".join(names))
        gated = [n for n in FLAGS if n in names]
        record("opt-in tools absent by default", not gated, f"present: {gated or 'none'}")
        for n in FLAGS:
            res = await s.call_tool(n, {"uid": 1, "confirm": True} if n != "send_message"
                                    else {"to": DRAFT_TO, "subject": "[test] never", "body": "x", "confirm": False})
            record(f"calling {n} by default fails (unknown tool)", is_error(res), error_text(res))

        f = payload(await s.call_tool("list_folders", {}))
        fl = f["folders"]
        record("list_folders", len(fl) > 0,
               f"{len(fl)} folders: " + ", ".join(f"{x['name']}({x.get('messages')})" for x in fl))

        r = payload(await s.call_tool("list_recent", {"folder": "INBOX", "limit": 5}))
        msgs = r["messages"]
        record("list_recent", len(msgs) > 0, f"{len(msgs)} of {r['total']} in INBOX; newest: {line(msgs[0])}")
        unseen_before = {m["uid"]: m["seen"] for m in msgs}

        q = payload(await s.call_tool("search", {"query": "receipt", "folder": "INBOX", "limit": 10}))
        record("search query='receipt'", q["matched"] >= 1, f"{q['matched']} matched")
        q2 = payload(await s.call_tool("search", {"from_": "grab.com", "folder": "INBOX", "since": "2026-12-01"}))
        record("search from_=grab.com since=2026-12-01", q2["matched"] >= 1, f"{q2['matched']} matched")
        q3 = payload(await s.call_tool("search", {"query": "receipt", "folder": "All Mail"}))
        record("search in 'All Mail' (folder with space)", q3["matched"] >= 1, f"{q3['matched']} matched")

        target = q2["messages"][0] if q2["messages"] else msgs[0]
        m = payload(await s.call_tool("read_message", {"uid": target["uid"], "folder": "INBOX"}))
        record("read_message", bool(m["body"]),
               f"{line(m)} | body_source={m['body_source']} | body_chars={len(m['body'])} | attachments={m['attachments']}")

        after = payload(await s.call_tool("list_recent", {"folder": "INBOX", "limit": 5}))
        same = all(x["seen"] == unseen_before.get(x["uid"], x["seen"]) for x in after["messages"])
        record("reading did not change Seen flags", same, f"seen flags unchanged={same}")

        rc = payload(await s.call_tool("list_receipts", {"limit": 50}))
        rl = rc["receipts"]
        by = {}
        for x in rl:
            by[x["merchant"]] = by.get(x["merchant"], 0) + 1
        fwd = sum(1 for x in rl if x["forwarded"])
        record("list_receipts", len(rl) >= 1, f"{len(rl)} receipts; by merchant {by}; forwarded {fwd}")
        for x in rl[:3]:
            print("      ", line(x), "| merchant:", x["merchant"], "| forwarded:", x["forwarded"])
        rc2 = payload(await s.call_tool("list_receipts", {"include_forwarded": False, "limit": 50}))
        record("list_receipts direct only", True, f"{len(rc2['receipts'])} direct receipts")

        if do_draft:
            d = payload(await s.call_tool("save_draft", {
                "to": DRAFT_TO, "subject": DRAFT_SUBJECT,
                "body": "Test draft created by the Proton Mail MCP connector test. Not sent."}))
            record("save_draft", d["saved"] and d["sent"] is False,
                   f"folder={d['folder']} uid={d['uid']} sent={d['sent']}")
            hits = await drafts_with_subject(s, DRAFT_SUBJECT)
            record("draft appears in Drafts", len(hits) >= 1,
                   f"{len(hits)} draft(s) with that subject: " + "; ".join(line(x) for x in hits))
            if hits:
                dm = payload(await s.call_tool("read_message", {"uid": hits[0]["uid"], "folder": "Drafts"}))
                record("draft has Draft flag", "\\Draft" in dm["flags"], f"flags={dm['flags']} to={dm['to']}")

        bad = await s.call_tool("read_message", {"uid": 999999, "folder": "INBOX"})
        record("error on missing uid is reported cleanly", is_error(bad), error_text(bad))


async def per_flag_phase():
    print("\n== Phase 2: each flag alone ==")
    for tool, flag in FLAGS.items():
        async with server({flag: "1"}) as s:
            names = await tool_names(s)
            record(f"{flag}=1 exposes only {tool}", names == sorted(BASE_TOOLS + [tool]), ", ".join(names))
    async with server({flag: "false" for flag in FLAGS.values()}) as s:
        names = await tool_names(s)
        record("flags set to 'false' stay off", names == BASE_TOOLS, ", ".join(names))


async def cleanup_test_drafts(s):
    """Remove every draft whose subject starts with "[test]" through delete_draft (moved to Trash)."""
    drafts = payload(await s.call_tool("list_recent", {"folder": "Drafts", "limit": 200}))["messages"]
    tests = [x for x in drafts if x["subject"].startswith("[test]")]
    old = [x for x in tests if x["subject"] == DRAFT_SUBJECT]
    removed = 0
    for x in tests:
        r = payload(await s.call_tool("delete_draft", {"uid": x["uid"], "confirm": True,
                                                       "expected_subject": x["subject"]}))
        removed += 1 if r["deleted"] else 0
    after = payload(await s.call_tool("list_recent", {"folder": "Drafts", "limit": 200}))
    left = [x for x in after["messages"] if x["subject"].startswith("[test]")]
    record("leftover '[test] connector draft' drafts removed via delete_draft",
           not [x for x in left if x["subject"] == DRAFT_SUBJECT],
           f"found {len(old)} old connector draft(s) (uids {[x['uid'] for x in old]}); "
           f"removed {removed} of {len(tests)} [test] draft(s) in total")
    record("no [test] drafts left in Drafts", not left,
           f"{len(left)} remaining; {after['total']} message(s) in Drafts")


async def enabled_phase():
    print("\n== Phase 3: all flags on (test drafts only, nothing sent) ==")
    tag = uuid.uuid4().hex[:8]
    async with server(ALL_ON) as s:
        try:
            await enabled_checks(s, tag)
        finally:
            # Always tidy up test drafts, even if a check above raised.
            await cleanup_test_drafts(s)


async def enabled_checks(s, tag):
        names = await tool_names(s)
        record("all flags on exposes all opt-in tools", names == sorted(BASE_TOOLS + list(FLAGS)), ", ".join(names))
        record("send_message present when flagged (not called)", "send_message" in names)

        # --- delete_draft on a fresh test draft
        subj = f"[test] delete_draft {tag}"
        d = await make_test_draft(s, subj)
        hits = await drafts_with_subject(s, subj)
        record("fresh test draft created for delete_draft", len(hits) == 1, f"uid={d['uid']}")
        uid = hits[0]["uid"]

        res = await s.call_tool("delete_draft", {"uid": uid, "expected_subject": subj})
        still = await drafts_with_subject(s, subj)
        record("delete_draft without confirm=true is refused", is_error(res) and len(still) == 1, error_text(res))

        res = await s.call_tool("delete_draft", {"uid": uid, "confirm": True, "expected_subject": subj + " wrong"})
        still = await drafts_with_subject(s, subj)
        record("delete_draft with wrong expected_subject is refused", is_error(res) and len(still) == 1, error_text(res))

        r = payload(await s.call_tool("delete_draft", {"uid": uid, "confirm": True, "expected_subject": subj}))
        still = await drafts_with_subject(s, subj)
        in_trash = await drafts_with_subject(s, subj, "Trash")
        record("delete_draft moves the test draft to Trash", r["deleted"] and not still and len(in_trash) == 1,
               f"moved_to={r['moved_to']} trash_uid={r['trash_uid']} permanently_deleted={r['permanently_deleted']}")

        # delete_draft only touches Drafts: an Inbox UID must not be found/affected there.
        drafts_all = payload(await s.call_tool("list_recent", {"folder": "Drafts", "limit": 200}))
        draft_uids = {x["uid"] for x in drafts_all["messages"]}
        missing = next((u for u in range(1, 100000) if u not in draft_uids), None)
        res = await s.call_tool("delete_draft", {"uid": missing, "confirm": True})
        record("delete_draft refuses a UID that is not in Drafts", is_error(res), error_text(res))

        # --- move_message with a fresh test draft: Drafts -> Archive -> Drafts
        subj = f"[test] move_message {tag}"
        await make_test_draft(s, subj)
        hits = await drafts_with_subject(s, subj)
        uid = hits[0]["uid"]
        res = await s.call_tool("move_message", {"uid": uid, "folder": "Drafts", "destination": "Archive",
                                                 "expected_subject": subj})
        record("move_message without confirm=true is refused",
               is_error(res) and len(await drafts_with_subject(s, subj)) == 1, error_text(res))
        res = await s.call_tool("move_message", {"uid": uid, "folder": "Drafts", "destination": "Trash",
                                                 "confirm": True, "expected_subject": subj})
        record("move_message refuses Trash as destination",
               is_error(res) and len(await drafts_with_subject(s, subj)) == 1, error_text(res))

        mv = payload(await s.call_tool("move_message", {"uid": uid, "folder": "Drafts", "destination": "Archive",
                                                        "confirm": True, "expected_subject": subj}))
        in_arch = await drafts_with_subject(s, subj, "Archive")
        record("move_message Drafts -> Archive", mv["moved"] and len(in_arch) == 1
               and not await drafts_with_subject(s, subj), f"new_uid={mv['new_uid']}")
        arch_uid = in_arch[0]["uid"]
        if mv["new_uid"] is not None:
            record("move_message reports the new UID", mv["new_uid"] == arch_uid, f"{mv['new_uid']} vs {arch_uid}")

        mv2 = payload(await s.call_tool("move_message", {"uid": arch_uid, "folder": "Archive", "destination": "Drafts",
                                                         "confirm": True, "expected_subject": subj}))
        back = await drafts_with_subject(s, subj)
        record("move_message Archive -> Drafts", mv2["moved"] and len(back) == 1
               and not await drafts_with_subject(s, subj, "Archive"), f"new_uid={mv2['new_uid']}")

        # --- delete_message on that test draft only (it is in Drafts now; move it to Archive first so it is
        #     clearly a test message sitting outside Drafts)
        mv3 = payload(await s.call_tool("move_message", {"uid": back[0]["uid"], "folder": "Drafts",
                                                         "destination": "Archive", "confirm": True,
                                                         "expected_subject": subj}))
        in_arch = await drafts_with_subject(s, subj, "Archive")
        res = await s.call_tool("delete_message", {"uid": in_arch[0]["uid"], "folder": "Archive",
                                                   "expected_subject": subj})
        record("delete_message without confirm=true is refused",
               is_error(res) and len(await drafts_with_subject(s, subj, "Archive")) == 1, error_text(res))
        dm = payload(await s.call_tool("delete_message", {"uid": in_arch[0]["uid"], "folder": "Archive",
                                                          "confirm": True, "expected_subject": subj}))
        record("delete_message moves the test draft to Trash",
               dm["deleted"] and not await drafts_with_subject(s, subj, "Archive")
               and len(await drafts_with_subject(s, subj, "Trash")) == 1,
               f"deleted={dm['deleted']} moved_to={dm['moved_to']} trash_uid={dm['trash_uid']} "
               f"permanently_deleted={dm['permanently_deleted']}")

        # delete_message on something already in Trash must refuse (never permanent). Read-only check:
        trash_hits = await drafts_with_subject(s, subj, "Trash")
        res = await s.call_tool("delete_message", {"uid": trash_hits[0]["uid"], "folder": "Trash", "confirm": True,
                                                   "expected_subject": subj})
        record("delete_message refuses to permanently delete from Trash",
               is_error(res) and len(await drafts_with_subject(s, subj, "Trash")) == 1, error_text(res))

        # --- send_message: never actually send. Only check refusal without confirm, with an invalid recipient
        #     so that even a bug could not deliver anything.
        res = await s.call_tool("send_message", {"to": "invalid-recipient", "subject": "[test] never sent",
                                                 "body": "x"})
        record("send_message without confirm=true is refused (nothing sent)", is_error(res), error_text(res))



async def main():
    do_draft = "--no-draft" not in sys.argv
    await default_phase(do_draft)
    await per_flag_phase()
    if do_draft:
        await enabled_phase()

    failed = [n for n, ok, _ in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    if failed:
        print("failed: " + "; ".join(failed))
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    asyncio.run(main())
