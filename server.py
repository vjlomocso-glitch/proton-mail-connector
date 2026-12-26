#!/usr/bin/env python3
"""Proton Mail MCP server (stdio) for a Proton Mail account via Proton Mail Bridge.

Read-mostly by default: every mailbox is opened read-only (EXAMINE) and bodies are
fetched with BODY.PEEK, so reading never marks messages as seen. The only write enabled
by default is save_draft, which APPENDs a message to the Drafts folder.

Extra capabilities are opt-in and off by default. Each is enabled by its own environment
variable (1/true/yes/on), and its tool is registered only when enabled, so disabled tools
do not appear in the tool list at all:

  PROTON_MAIL_ALLOW_DELETE_DRAFTS  delete_draft    move one draft from Drafts to Trash
  PROTON_MAIL_ALLOW_MOVE           move_message    move one message between folders
  PROTON_MAIL_ALLOW_DELETE         delete_message  move one message to Trash
  PROTON_MAIL_ALLOW_SEND           send_message    send one message over SMTP via Bridge

Nothing is ever permanently expunged: "delete" always means "move to Trash", where the
user can still recover it.

Credentials are loaded at runtime from the Bridge credentials file (never hardcoded).
Override the path with the PROTON_BRIDGE_CREDS environment variable.
"""
from __future__ import annotations

import imaplib
import json
import logging
import os
import re
import smtplib
import socket
import ssl
import sys
import threading
from contextlib import contextmanager
from datetime import date, datetime, timezone
from email import message_from_bytes, policy
from email.header import decode_header, make_header
from email.message import EmailMessage
from email.utils import formatdate, getaddresses, make_msgid, parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

DEFAULT_CREDS_PATH = "~/.config/protonmail/bridge-creds.json"
HERE = Path(__file__).resolve().parent
RECEIPT_SENDERS_PATH = HERE / "receipt_senders.json"
LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}
SNIPPET_CHARS = 200
MAX_BODY_CHARS = 50_000
MAX_LIMIT = 200

# stdout is the MCP transport; keep logs on stderr.
logging.basicConfig(stream=sys.stderr, level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
log = logging.getLogger("proton-mail-mcp")

imaplib._MAXLINE = 10_000_000  # allow long FETCH responses


class MailError(Exception):
    """An error that is safe to show to the caller (never contains credentials)."""


# --------------------------------------------------------------------------- creds

def _creds_path() -> Path:
    return Path(os.environ.get("PROTON_BRIDGE_CREDS", DEFAULT_CREDS_PATH)).expanduser()


def load_creds() -> dict[str, Any]:
    path = _creds_path()
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        raise MailError(f"Bridge credentials file not found: {path}") from None
    except (OSError, json.JSONDecodeError):
        raise MailError(f"Bridge credentials file unreadable or invalid JSON: {path}") from None
    missing = [k for k in ("username", "password") if not data.get(k)]
    if missing:
        raise MailError(f"Bridge credentials file is missing keys: {', '.join(missing)}")
    return {
        "username": data["username"],
        "password": data["password"],
        "imap_host": data.get("imap_host", "127.0.0.1"),
        "imap_port": int(data.get("imap_port", 1143)),
        "smtp_host": data.get("smtp_host", "127.0.0.1"),
        "smtp_port": int(data.get("smtp_port", 1025)),
    }


# ---------------------------------------------------------------------- connection

_lock = threading.Lock()


def _tls_context(host: str) -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    if host in LOOPBACK_HOSTS:
        # Bridge uses a self-signed certificate; accept it only on loopback.
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


@contextmanager
def imap_session():
    creds = load_creds()
    host, port = creds["imap_host"], creds["imap_port"]
    try:
        conn = imaplib.IMAP4(host, port, timeout=30)
    except (OSError, socket.timeout):
        raise MailError(
            f"Cannot reach Proton Mail Bridge IMAP at {host}:{port}. "
            "Is Bridge running? (proton-bridge --no-window)"
        ) from None
    try:
        try:
            conn.starttls(ssl_context=_tls_context(host))
        except (imaplib.IMAP4.error, ssl.SSLError):
            raise MailError("STARTTLS with Bridge failed") from None
        try:
            conn.login(creds["username"], creds["password"])
        except imaplib.IMAP4.error:
            raise MailError("Bridge login failed (check the Bridge credentials)") from None
        yield conn
    finally:
        try:
            conn.logout()
        except Exception:
            pass


def _check(typ: str, data: Any, what: str) -> Any:
    if typ != "OK":
        detail = ""
        if isinstance(data, list) and data and isinstance(data[0], (bytes, str)):
            detail = data[0].decode(errors="replace") if isinstance(data[0], bytes) else data[0]
        raise MailError(f"IMAP {what} failed: {detail}".strip())
    return data


# ------------------------------------------------------------------- folder helpers

_LIST_RE = re.compile(rb'\((?P<flags>[^)]*)\)\s+(?P<delim>"[^"]*"|NIL)\s+(?P<name>.+)$')


def _unquote(raw: bytes) -> str:
    s = raw.strip()
    if s.startswith(b'"') and s.endswith(b'"'):
        s = s[1:-1].replace(b'\\"', b'"').replace(b'\\\\', b'\\')
    return s.decode("utf-8", errors="replace")


def _quote_mailbox(name: str) -> str:
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _list_folders(conn) -> list[dict[str, Any]]:
    data = _check(*conn.list(), "LIST")
    folders = []
    for item in data:
        if isinstance(item, tuple):  # literal name
            item = item[0] + b'"' + item[1] + b'"'
        if not item:
            continue
        m = _LIST_RE.match(item)
        if not m:
            continue
        flags = [f.decode() for f in m.group("flags").split()]
        folders.append({
            "name": _unquote(m.group("name")),
            "flags": flags,
            "selectable": "\\Noselect" not in flags,
        })
    return folders


def _drafts_folder(conn) -> str:
    folders = _list_folders(conn)
    for f in folders:
        if "\\Drafts" in f["flags"]:
            return f["name"]
    for f in folders:
        if f["name"].lower() in ("drafts", "draft"):
            return f["name"]
    raise MailError("No Drafts folder found")


def _select(conn, folder: str, readonly: bool = True) -> int:
    typ, data = conn.select(_quote_mailbox(folder), readonly=readonly)
    if typ != "OK":
        raise MailError(f"Folder not found or not selectable: {folder}")
    try:
        return int(data[0])
    except (TypeError, ValueError):
        return 0


# ------------------------------------------------------------------ message parsing

def _decode_header(value: str | None) -> str:
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value))).strip()
    except Exception:
        return str(value).strip()


class _HTMLToText(HTMLParser):
    _BLOCK = {"p", "div", "br", "tr", "li", "h1", "h2", "h3", "h4", "h5", "h6", "table", "section",
              "article", "header", "footer", "blockquote", "hr", "ul", "ol"}
    _SKIP = {"script", "style", "head", "title", "noscript"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in self._SKIP:
            self._skip += 1
        elif tag in self._BLOCK:
            self.parts.append("\n")
        elif tag in ("td", "th"):
            self.parts.append("  ")

    def handle_endtag(self, tag):
        if tag in self._SKIP and self._skip:
            self._skip -= 1
        elif tag in self._BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def html_to_text(html: str) -> str:
    p = _HTMLToText()
    try:
        p.feed(html)
        p.close()
    except Exception:
        return re.sub(r"<[^>]+>", " ", html)
    text = "".join(p.parts).replace("\xa0", " ")
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _part_text(part) -> str:
    try:
        return part.get_content()
    except Exception:
        payload = part.get_payload(decode=True) or b""
        return payload.decode(part.get_content_charset() or "utf-8", errors="replace")


def _extract_body(msg) -> tuple[str, str, list[str]]:
    """Return (body_text, body_source, attachment_names)."""
    plain, html, attachments = [], [], []
    for part in msg.walk():
        if part.is_multipart():
            continue
        filename = part.get_filename()
        disposition = (part.get_content_disposition() or "").lower()
        if filename or disposition == "attachment":
            attachments.append(_decode_header(filename) if filename else "(unnamed attachment)")
            continue
        ctype = part.get_content_type()
        if ctype == "text/plain":
            plain.append(_part_text(part))
        elif ctype == "text/html":
            html.append(_part_text(part))
    if any(p.strip() for p in plain):
        return "\n".join(plain).strip(), "text/plain", attachments
    if html:
        return html_to_text("\n".join(html)), "text/html (converted)", attachments
    return "", "none", attachments


def _parse_date(value: str | None) -> str | None:
    if not value:
        return None
    try:
        dt = parsedate_to_datetime(value)
        return dt.isoformat()
    except Exception:
        return value


def _addresses(msg, header: str) -> list[str]:
    values = [_decode_header(v) for v in msg.get_all(header, [])]
    out = []
    for name, addr in getaddresses(values):
        if name and addr:
            out.append(f"{name} <{addr}>")
        elif addr or name:
            out.append(addr or name)
    return out


_FETCH_META_RE = re.compile(rb"UID (\d+)")
_FLAGS_RE = re.compile(rb"FLAGS \(([^)]*)\)")


def _iter_fetch(data) -> list[tuple[bytes, bytes]]:
    return [(item[0], item[1]) for item in data if isinstance(item, tuple)]


def _fetch_summaries(conn, uids: list[str], with_snippet: bool = True) -> list[dict[str, Any]]:
    if not uids:
        return []
    spec = "(UID FLAGS BODY.PEEK[])" if with_snippet else "(UID FLAGS BODY.PEEK[HEADER])"
    data = _check(*conn.uid("FETCH", ",".join(uids), spec), "FETCH")
    out = []
    for meta, raw in _iter_fetch(data):
        m = _FETCH_META_RE.search(meta)
        if not m:
            continue
        fm = _FLAGS_RE.search(meta)
        flags = fm.group(1).decode().split() if fm else []
        msg = message_from_bytes(raw, policy=policy.default)
        item = {
            "uid": int(m.group(1)),
            "date": _parse_date(msg.get("Date")),
            "from": ", ".join(_addresses(msg, "From")),
            "subject": _decode_header(msg.get("Subject")),
            "seen": "\\Seen" in flags,
        }
        if with_snippet:
            body, _, atts = _extract_body(msg)
            snippet = re.sub(r"\s+", " ", body).strip()
            item["snippet"] = snippet[:SNIPPET_CHARS] + ("…" if len(snippet) > SNIPPET_CHARS else "")
            item["attachments"] = atts
        out.append(item)
    order = {int(u): i for i, u in enumerate(uids)}
    out.sort(key=lambda x: order.get(x["uid"], 0))
    return out


def _uid_search(conn, *criteria: str) -> list[str]:
    args: list[Any] = list(criteria) or ["ALL"]
    charset = None
    if any(not a.isascii() for a in args if isinstance(a, str)):
        charset = "UTF-8"
        args = [a.encode("utf-8") if isinstance(a, str) else a for a in args]
    typ, data = conn.uid("SEARCH", charset, *args)
    _check(typ, data, "SEARCH")
    return [u.decode() for u in (data[0] or b"").split()]


def _q(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _imap_date(value: str) -> str:
    value = value.strip()
    for fmt in ("%Y-%m-%d", "%d-%b-%Y"):
        try:
            return datetime.strptime(value, fmt).strftime("%d-%b-%Y")
        except ValueError:
            pass
    raise MailError(f"Invalid date '{value}': use YYYY-MM-DD")


def _clamp(limit: int) -> int:
    return max(1, min(int(limit), MAX_LIMIT))


def _newest_first(uids: list[str], limit: int) -> list[str]:
    return list(reversed(sorted(uids, key=int)))[:limit]


# ------------------------------------------------------------------------- tools impl

def list_folders_impl() -> dict[str, Any]:
    with imap_session() as conn:
        folders = _list_folders(conn)
        for f in folders:
            if f["selectable"]:
                try:
                    f["messages"] = _select(conn, f["name"], readonly=True)
                except MailError:
                    f["messages"] = None
        return {"folders": folders}


def list_recent_impl(folder: str = "INBOX", limit: int = 20) -> dict[str, Any]:
    with imap_session() as conn:
        total = _select(conn, folder, readonly=True)
        uids = _newest_first(_uid_search(conn, "ALL"), _clamp(limit))
        return {"folder": folder, "total": total, "messages": _fetch_summaries(conn, uids)}


def search_impl(query: str | None = None, folder: str = "INBOX", since: str | None = None,
                from_: str | None = None, limit: int = 20) -> dict[str, Any]:
    criteria: list[str] = []
    if query:
        criteria += ["TEXT", _q(query)]
    if since:
        criteria += ["SINCE", _imap_date(since)]
    if from_:
        criteria += ["FROM", _q(from_)]
    if not criteria:
        criteria = ["ALL"]
    with imap_session() as conn:
        _select(conn, folder, readonly=True)
        matched = _uid_search(conn, *criteria)
        uids = _newest_first(matched, _clamp(limit))
        return {"folder": folder, "matched": len(matched), "messages": _fetch_summaries(conn, uids)}


def read_message_impl(uid: int, folder: str = "INBOX") -> dict[str, Any]:
    with imap_session() as conn:
        _select(conn, folder, readonly=True)
        data = _check(*conn.uid("FETCH", str(int(uid)), "(UID FLAGS BODY.PEEK[])"), "FETCH")
        items = _iter_fetch(data)
        if not items:
            raise MailError(f"No message with UID {uid} in {folder}")
        meta, raw = items[0]
        fm = _FLAGS_RE.search(meta)
        flags = fm.group(1).decode().split() if fm else []
        msg = message_from_bytes(raw, policy=policy.default)
        body, source, attachments = _extract_body(msg)
        truncated = len(body) > MAX_BODY_CHARS
        return {
            "folder": folder,
            "uid": int(uid),
            "message_id": msg.get("Message-ID"),
            "date": _parse_date(msg.get("Date")),
            "from": _addresses(msg, "From"),
            "to": _addresses(msg, "To"),
            "cc": _addresses(msg, "Cc"),
            "reply_to": _addresses(msg, "Reply-To"),
            "subject": _decode_header(msg.get("Subject")),
            "flags": flags,
            "body_source": source,
            "body": body[:MAX_BODY_CHARS],
            "body_truncated": truncated,
            "attachments": attachments,
        }


def load_receipt_senders() -> list[dict[str, Any]]:
    path = Path(os.environ.get("PROTON_RECEIPT_SENDERS", RECEIPT_SENDERS_PATH))
    data = json.loads(path.read_text())
    return data["senders"] if isinstance(data, dict) else data


def _match_sender(patterns: list[str], haystack: str) -> bool:
    h = haystack.lower()
    return any(p.lower() in h for p in patterns)


def list_receipts_impl(since: str | None = None, limit: int = 20, folder: str = "All Mail",
                       include_forwarded: bool = True) -> dict[str, Any]:
    senders = load_receipt_senders()
    base = ["SINCE", _imap_date(since)] if since else []
    found: dict[str, dict[str, Any]] = {}
    with imap_session() as conn:
        _select(conn, folder, readonly=True)
        # 1) Direct mail: From header matches a known sender.
        for s in senders:
            for pattern in s["match"]:
                for uid in _uid_search(conn, *base, "FROM", _q(pattern)):
                    found.setdefault(uid, {"merchant": s["name"], "forwarded": False})
        # 2) Forwarded receipts: the From header is the forwarder, but the original
        #    sender's address usually survives in the forwarded body.
        if include_forwarded:
            for s in senders:
                for pattern in s["match"]:
                    for uid in _uid_search(conn, *base, "TEXT", _q(pattern)):
                        found.setdefault(uid, {"merchant": s["name"], "forwarded": True})
        uids = _newest_first(list(found), _clamp(limit))
        msgs = _fetch_summaries(conn, uids)
    for m in msgs:
        info = found[str(m["uid"])]
        m["merchant"] = info["merchant"]
        # A direct match is confirmed by the From header; otherwise it was found in the body.
        m["forwarded"] = info["forwarded"] and not _match_sender(
            [p for s in senders if s["name"] == info["merchant"] for p in s["match"]], m["from"])
    return {"folder": folder, "receipts": msgs}


def save_draft_impl(to: str, subject: str, body: str, in_reply_to_uid: int | None = None,
                    in_reply_to_folder: str = "INBOX") -> dict[str, Any]:
    creds = load_creds()
    msg = EmailMessage()
    msg["From"] = creds["username"]
    msg["To"] = to
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain="localhost")
    msg.set_content(body)

    with imap_session() as conn:
        if in_reply_to_uid is not None:
            _select(conn, in_reply_to_folder, readonly=True)
            data = _check(*conn.uid("FETCH", str(int(in_reply_to_uid)),
                                    "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID REFERENCES)])"), "FETCH")
            items = _iter_fetch(data)
            if not items:
                raise MailError(f"No message with UID {in_reply_to_uid} in {in_reply_to_folder}")
            orig = message_from_bytes(items[0][1])
            mid = (orig.get("Message-ID") or "").strip()
            if mid:
                msg["In-Reply-To"] = mid
                refs = (orig.get("References") or "").strip()
                msg["References"] = f"{refs} {mid}".strip()

        drafts = _drafts_folder(conn)
        typ, resp = conn.append(_quote_mailbox(drafts), "(\\Draft \\Seen)",
                                imaplib.Time2Internaldate(datetime.now(timezone.utc)), msg.as_bytes())
        _check(typ, resp, "APPEND")
        appended_uid = None
        for r in resp or []:
            m = re.search(rb"APPENDUID \d+ (\d+)", r if isinstance(r, bytes) else b"")
            if m:
                appended_uid = int(m.group(1))
        # Confirm it is there.
        _select(conn, drafts, readonly=True)
        uids = _uid_search(conn, "HEADER", "Message-ID", _q(msg["Message-ID"]))
        if uids and appended_uid is None:
            appended_uid = int(uids[-1])
        return {
            "saved": bool(uids),
            "folder": drafts,
            "uid": appended_uid,
            "message_id": msg["Message-ID"],
            "to": to,
            "subject": subject,
            "sent": False,
            "note": "Saved as a draft only. Not sent.",
        }


# ------------------------------------------------------- opt-in capabilities (off by default)

CAPABILITY_FLAGS = {
    "delete_draft": "PROTON_MAIL_ALLOW_DELETE_DRAFTS",
    "move_message": "PROTON_MAIL_ALLOW_MOVE",
    "delete_message": "PROTON_MAIL_ALLOW_DELETE",
    "send_message": "PROTON_MAIL_ALLOW_SEND",
}
_TRUE_VALUES = {"1", "true", "yes", "on"}


def capability_enabled(tool_name: str) -> bool:
    """A capability is on only if its env flag is an explicit true value. Anything else is off."""
    return os.environ.get(CAPABILITY_FLAGS[tool_name], "").strip().lower() in _TRUE_VALUES


def enabled_capabilities() -> dict[str, bool]:
    return {name: capability_enabled(name) for name in CAPABILITY_FLAGS}


def _special_folder(conn, flag: str, fallback_names: tuple[str, ...], label: str) -> str:
    folders = _list_folders(conn)
    for f in folders:
        if flag in f["flags"]:
            return f["name"]
    for f in folders:
        if f["name"].lower() in fallback_names:
            return f["name"]
    raise MailError(f"No {label} folder found")


def _trash_folder(conn) -> str:
    return _special_folder(conn, "\\Trash", ("trash",), "Trash")


def _folder_info(conn, folder: str) -> dict[str, Any]:
    for f in _list_folders(conn):
        if f["name"] == folder:
            if not f["selectable"]:
                raise MailError(f"Folder is not selectable: {folder}")
            return f
    raise MailError(f"Folder not found: {folder}")


def _peek_message(conn, uid: int, folder: str) -> dict[str, Any]:
    """Fetch flags and identifying headers of one message in the selected folder (BODY.PEEK)."""
    data = _check(*conn.uid("FETCH", str(int(uid)),
                            "(UID FLAGS BODY.PEEK[HEADER.FIELDS (SUBJECT FROM TO MESSAGE-ID)])"), "FETCH")
    items = _iter_fetch(data)
    if not items:
        raise MailError(f"No message with UID {uid} in {folder}")
    meta, raw = items[0]
    fm = _FLAGS_RE.search(meta)
    flags = fm.group(1).decode().split() if fm else []
    msg = message_from_bytes(raw, policy=policy.default)
    return {
        "uid": int(uid),
        "flags": flags,
        "subject": _decode_header(msg.get("Subject")),
        "from": ", ".join(_addresses(msg, "From")),
        "to": _addresses(msg, "To"),
        "message_id": (msg.get("Message-ID") or "").strip() or None,
    }


def _check_subject(info: dict[str, Any], expected_subject: str | None) -> None:
    if expected_subject is not None and info["subject"] != expected_subject:
        raise MailError(
            f"Subject mismatch for UID {info['uid']}: expected {expected_subject!r}, "
            f"found {info['subject']!r}. Nothing was changed."
        )


_COPYUID_RE = re.compile(rb"COPYUID \d+ [\d,:]+ (\d+)")


def _move_uid(conn, uid: int, dest: str) -> int | None:
    """Move one UID from the selected folder to dest. Returns the new UID in dest if known.

    Uses IMAP MOVE (supported by Bridge). Falls back to COPY + \\Deleted + UID EXPUNGE of
    that single UID only; plain EXPUNGE is never used, so other messages are never removed.
    """
    caps = {c.upper() for c in conn.capabilities}
    try:
        typ, data = conn.capability()
        if typ == "OK" and data and data[0]:
            caps |= {c.decode().upper() if isinstance(data[0], bytes) else str(data[0]).upper()
                     for c in b" ".join(d for d in data if isinstance(d, bytes)).split()}
    except imaplib.IMAP4.error:
        pass
    responses: list[bytes] = []
    if "MOVE" in caps:
        typ, data = conn.uid("MOVE", str(int(uid)), _quote_mailbox(dest))
        _check(typ, data, "MOVE")
        responses += [d for d in (data or []) if isinstance(d, bytes)]
        responses += [d for d in conn.untagged_responses.pop("OK", []) if isinstance(d, bytes)]
    else:
        if "UIDPLUS" not in caps:
            raise MailError("Server supports neither MOVE nor UIDPLUS; refusing to move")
        typ, data = conn.uid("COPY", str(int(uid)), _quote_mailbox(dest))
        _check(typ, data, "COPY")
        responses += [d for d in (data or []) if isinstance(d, bytes)]
        _check(*conn.uid("STORE", str(int(uid)), "+FLAGS.SILENT", "(\\Deleted)"), "STORE")
        _check(*conn.uid("EXPUNGE", str(int(uid))), "UID EXPUNGE")
    for r in responses:
        m = _COPYUID_RE.search(r)
        if m:
            return int(m.group(1))
    return None


def _uid_exists(conn, uid: int) -> bool:
    """True if uid is still in the selected folder. Uses UID FETCH: Bridge answers
    'NO no such message' to UID SEARCH for a UID that is gone, while FETCH returns nothing."""
    typ, data = conn.uid("FETCH", str(int(uid)), "(UID)")
    if typ != "OK":
        return False
    return any(isinstance(item, (tuple, bytes)) and str(int(uid)).encode() in
               (item[0] if isinstance(item, tuple) else item) for item in (data or []))


def _find_uid_by_message_id(conn, folder: str, message_id: str | None) -> int | None:
    if not message_id:
        return None
    _select(conn, folder, readonly=True)
    uids = _uid_search(conn, "HEADER", "Message-ID", _q(message_id))
    return int(uids[-1]) if uids else None


def _require_confirm(confirm: bool, action: str) -> None:
    if confirm is not True:
        raise MailError(f"Refusing to {action}: pass confirm=true to do it. Nothing was changed.")


def delete_draft_impl(uid: int, confirm: bool = False, expected_subject: str | None = None) -> dict[str, Any]:
    """Move one draft (in Drafts, with the \\Draft flag) to Trash."""
    _require_confirm(confirm, "delete this draft")
    with imap_session() as conn:
        drafts = _drafts_folder(conn)
        trash = _trash_folder(conn)
        _select(conn, drafts, readonly=False)
        info = _peek_message(conn, uid, drafts)
        if "\\Draft" not in info["flags"]:
            raise MailError(f"UID {uid} in {drafts} is not flagged as a draft; refusing. Nothing was changed.")
        _check_subject(info, expected_subject)
        new_uid = _move_uid(conn, uid, trash)
        if new_uid is None:
            new_uid = _find_uid_by_message_id(conn, trash, info["message_id"])
        _select(conn, drafts, readonly=True)
        still_there = _uid_exists(conn, uid)
        return {
            "deleted": not still_there,
            "uid": int(uid),
            "from_folder": drafts,
            "moved_to": trash,
            "trash_uid": new_uid,
            "subject": info["subject"],
            "permanently_deleted": False,
            "note": "The draft was moved to Trash, not permanently deleted. It can be restored from Trash.",
        }


def move_message_impl(uid: int, folder: str, destination: str, confirm: bool = False,
                      expected_subject: str | None = None) -> dict[str, Any]:
    """Move one message from folder to destination. Never moves to Trash (that is delete_message)."""
    _require_confirm(confirm, "move this message")
    with imap_session() as conn:
        src = _folder_info(conn, folder)
        dst = _folder_info(conn, destination)
        if src["name"] == dst["name"]:
            raise MailError("Source and destination are the same folder. Nothing was changed.")
        trash = _trash_folder(conn)
        if dst["name"] == trash:
            raise MailError("move_message does not move to Trash; use delete_message for that. Nothing was changed.")
        _select(conn, folder, readonly=False)
        info = _peek_message(conn, uid, folder)
        _check_subject(info, expected_subject)
        new_uid = _move_uid(conn, uid, destination)
        if new_uid is None:
            new_uid = _find_uid_by_message_id(conn, destination, info["message_id"])
        _select(conn, folder, readonly=True)
        still_there = _uid_exists(conn, uid)
        return {
            "moved": not still_there,
            "uid": int(uid),
            "from_folder": folder,
            "to_folder": destination,
            "new_uid": new_uid,
            "subject": info["subject"],
        }


def delete_message_impl(uid: int, folder: str = "INBOX", confirm: bool = False,
                        expected_subject: str | None = None) -> dict[str, Any]:
    """Move one message to Trash. Never permanently expunges."""
    _require_confirm(confirm, "delete this message")
    with imap_session() as conn:
        src = _folder_info(conn, folder)
        trash = _trash_folder(conn)
        if src["name"] == trash:
            raise MailError(
                "This message is already in Trash. This connector never permanently deletes; "
                "empty Trash yourself in Proton Mail. Nothing was changed."
            )
        _select(conn, folder, readonly=False)
        info = _peek_message(conn, uid, folder)
        _check_subject(info, expected_subject)
        new_uid = _move_uid(conn, uid, trash)
        if new_uid is None:
            new_uid = _find_uid_by_message_id(conn, trash, info["message_id"])
        _select(conn, folder, readonly=True)
        still_there = _uid_exists(conn, uid)
        return {
            "deleted": not still_there,
            "uid": int(uid),
            "from_folder": folder,
            "moved_to": trash,
            "trash_uid": new_uid,
            "subject": info["subject"],
            "permanently_deleted": False,
            "note": "Moved to Trash, not permanently deleted. It can be restored from Trash.",
        }


def _parse_recipients(value: str | None, field: str) -> list[str]:
    if not value or not value.strip():
        return []
    out = []
    for name, addr in getaddresses([value]):
        addr = addr.strip()
        if not addr or "@" not in addr or any(c in addr for c in " \r\n<>"):
            raise MailError(f"Invalid address in {field}: {addr or name!r}. Nothing was sent.")
        out.append(addr)
    return out


def send_message_impl(to: str, subject: str, body: str, cc: str | None = None, bcc: str | None = None,
                      confirm: bool = False) -> dict[str, Any]:
    """Send one plain-text message over SMTP through Bridge. Requires confirm=true."""
    _require_confirm(confirm, "send this message")
    to_addrs = _parse_recipients(to, "to")
    cc_addrs = _parse_recipients(cc, "cc")
    bcc_addrs = _parse_recipients(bcc, "bcc")
    if not (to_addrs or cc_addrs or bcc_addrs):
        raise MailError("No recipients. Nothing was sent.")
    creds = load_creds()
    msg = EmailMessage()
    msg["From"] = creds["username"]
    if to_addrs:
        msg["To"] = ", ".join(to_addrs)
    if cc_addrs:
        msg["Cc"] = ", ".join(cc_addrs)
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain="localhost")
    msg.set_content(body)
    host, port = creds["smtp_host"], creds["smtp_port"]
    try:
        smtp = smtplib.SMTP(host, port, timeout=60)
    except (OSError, socket.timeout):
        raise MailError(f"Cannot reach Proton Mail Bridge SMTP at {host}:{port}. Is Bridge running?") from None
    try:
        smtp.ehlo()
        try:
            smtp.starttls(context=_tls_context(host))
            smtp.ehlo()
        except (smtplib.SMTPException, ssl.SSLError):
            raise MailError("STARTTLS with Bridge SMTP failed. Nothing was sent.") from None
        try:
            smtp.login(creds["username"], creds["password"])
        except smtplib.SMTPException:
            raise MailError("Bridge SMTP login failed. Nothing was sent.") from None
        try:
            refused = smtp.send_message(msg, to_addrs=to_addrs + cc_addrs + bcc_addrs)
        except smtplib.SMTPRecipientsRefused:
            raise MailError("Bridge refused all recipients. Nothing was sent.") from None
        except smtplib.SMTPException as e:
            raise MailError(f"SMTP send failed ({type(e).__name__}).") from None
    finally:
        try:
            smtp.quit()
        except Exception:
            pass
    return {
        "sent": len(refused) < len(to_addrs + cc_addrs + bcc_addrs),
        "to": to_addrs,
        "cc": cc_addrs,
        "bcc_count": len(bcc_addrs),
        "subject": subject,
        "message_id": msg["Message-ID"],
        "refused": sorted(refused) if refused else [],
    }



# ------------------------------------------------------------------------ MCP server

mcp = MCPServer(
    name="proton-mail",
    version="0.2.0",
    instructions=(
        "Read-mostly access to a Proton Mail account through Proton Mail Bridge. "
        "Reading never marks messages as seen. save_draft only stores a draft. "
        "Extra capabilities (delete_draft, move_message, delete_message, send_message) are opt-in "
        "and appear only if enabled by the user through environment flags. "
        "Enabled extra capabilities: "
        + (", ".join(n for n, on in enabled_capabilities().items() if on) or "none")
        + "."
    ),
)

READ = ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False)
WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False)
DESTRUCTIVE = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=False)
SEND = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True)


def _run(fn, *args, **kwargs):
    with _lock:  # one IMAP session at a time keeps Bridge happy
        try:
            return fn(*args, **kwargs)
        except MailError as e:
            raise ToolError(str(e)) from None
        except imaplib.IMAP4.error as e:
            raise MailError(f"IMAP error: {e}") from None
        except Exception as e:  # never leak creds through unexpected errors
            log.exception("unexpected error in %s", fn.__name__)
            raise ToolError(f"Unexpected {type(e).__name__} in {fn.__name__}") from None


@mcp.tool(annotations=READ)
def list_folders() -> dict[str, Any]:
    """List all mail folders/labels with their flags and message counts."""
    return _run(list_folders_impl)


@mcp.tool(annotations=READ)
def list_recent(folder: str = "INBOX", limit: int = 20) -> dict[str, Any]:
    """List the most recent messages in a folder (newest first): uid, date, from, subject, snippet, attachments. Does not mark as read."""
    return _run(list_recent_impl, folder, limit)


@mcp.tool(annotations=READ)
def search(query: str | None = None, folder: str = "INBOX", since: str | None = None,
           from_: str | None = None, limit: int = 20) -> dict[str, Any]:
    """Search a folder with IMAP SEARCH. query matches text in headers and body; since is YYYY-MM-DD; from_ matches the From header. Newest first."""
    return _run(search_impl, query, folder, since, from_, limit)


@mcp.tool(annotations=READ)
def read_message(uid: int, folder: str = "INBOX") -> dict[str, Any]:
    """Read one message by UID: headers, plain-text body (HTML converted to text if needed) and attachment names. Does not mark as read."""
    return _run(read_message_impl, uid, folder)


@mcp.tool(annotations=READ)
def list_receipts(since: str | None = None, limit: int = 20, folder: str = "All Mail",
                  include_forwarded: bool = True) -> dict[str, Any]:
    """List receipts from known receipt senders (Grab, BPI, Philippine Airlines, ...; see receipt_senders.json). Also finds forwarded receipts whose body contains the original sender. since is YYYY-MM-DD."""
    return _run(list_receipts_impl, since, limit, folder, include_forwarded)


@mcp.tool(annotations=WRITE)
def save_draft(to: str, subject: str, body: str, in_reply_to_uid: int | None = None,
               in_reply_to_folder: str = "INBOX") -> dict[str, Any]:
    """Save a draft to the Drafts folder (IMAP APPEND with the \\Draft flag). Never sends. Optionally thread it as a reply to a message UID."""
    return _run(save_draft_impl, to, subject, body, in_reply_to_uid, in_reply_to_folder)


# Opt-in tools: registered only when their flag is on, so disabled tools are not listed at all.

def delete_draft(uid: int, confirm: bool = False, expected_subject: str | None = None) -> dict[str, Any]:
    """Delete one draft: moves the message with this UID from Drafts to Trash (recoverable). Only works on messages in Drafts flagged \\Draft. Requires confirm=true. Optional expected_subject must match the draft's subject."""
    return _run(delete_draft_impl, uid, confirm, expected_subject)


def move_message(uid: int, folder: str, destination: str, confirm: bool = False,
                 expected_subject: str | None = None) -> dict[str, Any]:
    """Move one message (UID in folder) to another folder. Cannot move to Trash. Requires confirm=true. Optional expected_subject must match. Returns the new UID in the destination."""
    return _run(move_message_impl, uid, folder, destination, confirm, expected_subject)


def delete_message(uid: int, folder: str = "INBOX", confirm: bool = False,
                   expected_subject: str | None = None) -> dict[str, Any]:
    """Delete one message by moving it to Trash (recoverable). Never permanently deletes; refuses messages already in Trash. Requires confirm=true. Optional expected_subject must match."""
    return _run(delete_message_impl, uid, folder, confirm, expected_subject)


def send_message(to: str, subject: str, body: str, cc: str | None = None, bcc: str | None = None,
                 confirm: bool = False) -> dict[str, Any]:
    """Send one plain-text email through Proton Mail Bridge. to/cc/bcc are comma-separated addresses. Really sends: requires confirm=true."""
    return _run(send_message_impl, to, subject, body, cc, bcc, confirm)


_OPTIONAL_TOOLS = [
    ("delete_draft", delete_draft, DESTRUCTIVE),
    ("move_message", move_message, WRITE),
    ("delete_message", delete_message, DESTRUCTIVE),
    ("send_message", send_message, SEND),
]
for _name, _fn, _ann in _OPTIONAL_TOOLS:
    if capability_enabled(_name):
        mcp.add_tool(_fn, name=_name, annotations=_ann)


if __name__ == "__main__":
    mcp.run(transport="stdio")
