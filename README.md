# Proton Mail connector

> Small AI experiment, released into the public domain (Unlicense). Made by one person working with AI assistants. Anyone may reuse, fork or adapt it. No guarantee of usability, correctness, stability or maintenance. Archived: not accepting changes.
> **Status: Partial**, reading, searching, listing receipts and saving drafts worked through Proton Mail Bridge on one Linux machine; the opt-in tools (send, move, delete, delete drafts) are off by default and have not been verified for this release.

An [MCP](https://modelcontextprotocol.io) server (stdio) that lets an AI assistant read a Proton Mail account through [Proton Mail Bridge](https://proton.me/mail/bridge) running on the same machine. It talks to Bridge over IMAP (`127.0.0.1:1143`, STARTTLS). Bridge's self-signed certificate is accepted only when the host is loopback.

This is an unofficial project. It isn't made, checked or supported by Proton.

## Before you start

- Proton Mail Bridge, installed and signed in. Bridge needs a paid Proton Mail plan.
- [uv](https://docs.astral.sh/uv/) and Python 3.13 or newer.
- The Bridge credentials file (see below). Bridge gives each account its own Bridge password, which is not the Proton account password.

## Setup

```bash
git clone <this repository> proton-mail-connector && cd proton-mail-connector
uv sync
```

Credentials are loaded at runtime from `~/.config/protonmail/bridge-creds.json`
(keys: `username`, `password`, `imap_host`, `imap_port`, and for sending `smtp_host`, `smtp_port`).
Use the Bridge username and the Bridge password, and keep the file readable only by you (`chmod 600`).
To keep it somewhere else, set the `PROTON_BRIDGE_CREDS` environment variable to its path.
The password is never logged or returned.

Bridge must be running, with ports 1143 (IMAP) and 1025 (SMTP) listening.

## Run / register as a stdio connector

```bash
uv run --directory /path/to/proton-mail-connector server.py
```

Equivalent fixed interpreter: `/path/to/proton-mail-connector/.venv/bin/python /path/to/proton-mail-connector/server.py`

## Tools

| Tool | Arguments | Notes |
| --- | --- | --- |
| `list_folders` | – | folders/labels with flags and message counts |
| `list_recent` | `folder="INBOX"`, `limit=20` | newest first: uid, date, from, subject, snippet, attachment names |
| `search` | `query`, `folder="INBOX"`, `since` (YYYY-MM-DD), `from_`, `limit=20` | IMAP SEARCH (TEXT / SINCE / FROM) |
| `read_message` | `uid`, `folder="INBOX"` | headers, plain-text body (HTML converted if needed), attachment names |
| `list_receipts` | `since`, `limit=20`, `folder="All Mail"`, `include_forwarded=true` | senders from `receipt_senders.json` (Grab, BPI, Philippine Airlines by default; edit the file or point `PROTON_RECEIPT_SENDERS` at your own) |
| `save_draft` | `to`, `subject`, `body`, `in_reply_to_uid`, `in_reply_to_folder="INBOX"` | IMAP APPEND to Drafts with `\Draft`; never sends |

Message UIDs are per folder. All reads open folders read-only (EXAMINE) and use BODY.PEEK,
so reading does not mark messages as seen. By default there is no send, delete, move or flag tool.

## Optional capabilities (opt-in, off by default)

Extra tools appear only when their environment variable is set to `1`, `true`, `yes` or `on`
when the server starts. Any other value, or unset, means off. A disabled tool is not registered,
so it does not show up in the tool list at all. Restart/reconnect the connector after changing flags.

| Capability | Environment flag | Default | Tool | What it does |
| --- | --- | --- | --- | --- |
| Delete drafts | `PROTON_MAIL_ALLOW_DELETE_DRAFTS` | off | `delete_draft` | `uid`, `confirm`, `expected_subject` (optional). Moves one draft from Drafts to Trash. Only works on messages in Drafts flagged `\Draft`. |
| Move | `PROTON_MAIL_ALLOW_MOVE` | off | `move_message` | `uid`, `folder`, `destination`, `confirm`, `expected_subject` (optional). Moves one message. Refuses Trash as destination. Returns the new UID. |
| Delete | `PROTON_MAIL_ALLOW_DELETE` | off | `delete_message` | `uid`, `folder="INBOX"`, `confirm`, `expected_subject` (optional). Moves one message to Trash. Never permanently deletes; refuses messages already in Trash. |
| Send | `PROTON_MAIL_ALLOW_SEND` | off | `send_message` | `to`, `subject`, `body`, `cc`, `bcc`, `confirm`. Sends one plain-text email over SMTP through Bridge (`127.0.0.1:1025`, STARTTLS). |

Every opt-in tool changes the mailbox or sends mail, so each one refuses unless `confirm=true`
is passed. "Delete" always means "move to Trash", where the message can still be recovered;
nothing is ever permanently expunged.

Enable one flag, for example:

```bash
PROTON_MAIL_ALLOW_DELETE_DRAFTS=1 uv run --directory /path/to/proton-mail-connector server.py
```

Or several at once: `PROTON_MAIL_ALLOW_MOVE=1 PROTON_MAIL_ALLOW_DELETE=1 uv run ... server.py`.
For a registered connector, add the flags to its environment configuration. With no flags,
the connector stays read + draft only.

`list_receipts` also finds forwarded receipts: forwarded mail keeps the forwarder as the
From header, but the original sender address (e.g. `onlinebanking@bpi.com.ph`) usually
remains in the body, so a TEXT search finds it. Such hits are marked `forwarded: true`.

## Environment variables

| Variable | Default | What it does |
| --- | --- | --- |
| `PROTON_BRIDGE_CREDS` | `~/.config/protonmail/bridge-creds.json` | path of the Bridge credentials file |
| `PROTON_RECEIPT_SENDERS` | `receipt_senders.json` next to `server.py` | path of the receipt sender list |
| `PROTON_MAIL_ALLOW_DELETE_DRAFTS`, `PROTON_MAIL_ALLOW_MOVE`, `PROTON_MAIL_ALLOW_DELETE`, `PROTON_MAIL_ALLOW_SEND` | off | turn on the opt-in tools above |
| `PROTON_MAIL_TEST_TO` | `test@example.com` | recipient written into the test drafts made by `test_client.py` (drafts are never sent) |

## Not tested

- The opt-in tools for this published copy. Leave them off unless you have tried them on mail you can afford to lose.
- Anything other than Linux with Proton Mail Bridge.
- macOS and Windows paths. The default credentials path uses `~`, so it should resolve, but this wasn't tried.

## Test

```bash
uv run python test_client.py            # all phases, uses test drafts only
uv run python test_client.py --no-draft # tool listing only, no writes
```

The tests run against your real account through Bridge. The full run checks that the opt-in tools are absent by default and that each flag exposes only
its own tool. With all flags on, it tests `delete_draft` and `move_message` on fresh `[test]`
drafts (moved between Drafts and Archive), tests `delete_message` on a test draft in Archive, and
checks that `send_message` refuses without `confirm=true`. It never sends email and never touches
non-test messages. At the end it removes every `[test]` draft, including old
`[test] connector draft` leftovers, through `delete_draft` (they go to Trash).

## Licence

Public domain, under [the Unlicense](UNLICENSE).
