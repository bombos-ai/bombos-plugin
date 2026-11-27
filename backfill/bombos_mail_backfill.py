"""Your mail history, read from an Outlook export on this machine and sent to Bombos.

Reads an OLM (Outlook for Mac: a zip of XML, standard library) or a PST (classic Outlook: needs
``libpff-python``, imported only for a PST), keeps the mails sent from ``--since`` to the
export's newest, turns each into one mail payload, scrubs secret-shaped values out of it as the
session backfill does, and sends them in sent-time order in parts of at most ``PART_BYTES`` or
``PART_MAILS`` mails to ``<url>/claude-code/mail-history``. Bombos keys a mail by Message-ID
(none: a hash of sender, sent time and subject), so a mail sent twice, or read through Claude's
connector before, lands once.

Without ``--send`` nothing leaves the machine: the dry run prints the mails, characters,
attachments, the estimated extraction cost and the values it would scrub, by kind.

  python3 bombos_mail_backfill.py export.olm --since 2026-01-01
  python3 bombos_mail_backfill.py export.pst --since 2026-01-01 --send [--token-file FILE]

The request body of ``POST /claude-code/mail-history``, one per part::

  {
    "backfill_id": "<sha256 of the export's bytes and --since, hex>",
    "source": "olm" | "pst",
    "since": "2026-01-01T00:00:00Z",
    "part": 0,                 # 0-based, sent in order
    "parts": 3,
    "mails": [<mail>, ...]     # in sent-time order across parts
  }

  <mail> = {
    "message_id": "<abc@host>" | null,      # the Message-ID header, brackets kept
    "sender": {"name": str | null, "address": str | null},
    "to": [<person>], "cc": [<person>], "bcc": [<person>],
    "sent_at": "2026-10-01T09:00:00Z", "received_at": "..." | null,
    "subject": str, "body_html": str | null, "body_text": str | null,
    "in_reply_to": "<id>" | null, "references": ["<id>", ...],
    "conversation_id": null,                # a provider's thread key; exports carry none
    "exchange_conversation_id": hex | null, # PST's PidTagConversationId, when present
    "folder": str,
    "attachments": [{"name": str, "content_type": str | null, "size": int,
                     "is_inline": bool, "text": str | null}]
  }

An attachment's ``text`` is its content for txt, md, csv, html, json and xml (decoded as UTF-8)
and docx (its paragraphs); for any other format, pdf included, and for every inline attachment,
it is null. A 2xx lands the part; 409 means Bombos lost the run's order and the whole run is sent
again from part 0, once; any other answer stops the run with Bombos's words.
"""

from __future__ import annotations

import argparse
import email.utils
import hashlib
import io
import json
import re
import sys
import urllib.error
import urllib.request
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.parser import HeaderParser
from html.parser import HTMLParser
from pathlib import Path
from xml.etree import ElementTree

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "hooks")]

from bombos_backfill import (  # noqa: E402
    JUDGE_USD_PER_RUN,
    PART_BYTES,
    SEND_TIMEOUT,
    USD_PER_MILLION_CHARS,
    USD_RANGE,
    OutOfOrder,
    _kept,
    _ledger,
    _token,
    _url,
    state_dir,
)
from secret_patterns import scrub_payload  # noqa: E402

MAIL_HISTORY_PATH = "/claude-code/mail-history"
PART_MAILS = 500
JUDGE_WINDOW_CHARS = 12_000
"""The privacy judge's window (src/learning_loop/privacy/judge.py MAX_CHARS)."""
KEYS = ("message_id", "in_reply_to", "references", "exchange_conversation_id")
"""Ids Bombos keys and threads by; they are never scrubbed."""
TEXT_EXTENSIONS = {".txt", ".md", ".csv", ".html", ".htm", ".json", ".xml"}
TEXT_TYPES = ("text/", "application/json", "application/xml")
MESSAGES = "com.microsoft.__Messages/"
_ID = re.compile(r"<[^<>\s]+>")


# ---- the shape -------------------------------------------------------------------------------


def _iso(moment: datetime | None) -> str | None:
    if moment is None:
        return None
    moment = moment.replace(tzinfo=moment.tzinfo or UTC).astimezone(UTC)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _ids(value: str | None) -> list[str]:
    return _ID.findall(value or "")


def _one_id(value: str | None) -> str | None:
    found = _ids(value)
    return found[0] if found else (value or "").strip() or None


class _Text(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.out: list[str] = []

    def handle_data(self, data: str) -> None:
        self.out.append(data)


def _html_text(html: str) -> str:
    parser = _Text()
    parser.feed(html)
    return "".join(parser.out).strip()


def _docx_text(data: bytes) -> str:
    w = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    with zipfile.ZipFile(io.BytesIO(data)) as doc:
        root = ElementTree.fromstring(doc.read("word/document.xml"))
    return "\n".join(
        "".join(t.text or "" for t in p.iter(f"{w}t")) for p in root.iter(f"{w}p")
    ).strip()


def attachment_text(name: str, content_type: str | None, data: bytes) -> str | None:
    """The attachment's text for a text format or docx, else None (pdf included: reading it
    needs a library the plugin does not ship)."""
    suffix = Path(name).suffix.lower()
    ctype = (content_type or "").lower()
    if suffix == ".docx":
        return _docx_text(data)
    if suffix in TEXT_EXTENSIONS or ctype.startswith(TEXT_TYPES):
        text = data.decode("utf-8", errors="replace")
        return _html_text(text) if suffix in (".html", ".htm") or ctype == "text/html" else text
    return None


def _attachment(
    name: str, content_type: str | None, data: bytes, size: int | None, inline: bool
) -> dict:
    return {
        "name": name,
        "content_type": content_type or None,
        "size": size if size is not None else len(data),
        "is_inline": inline,
        "text": None if inline else attachment_text(name, content_type, data),
    }


def _mail(**fields: object) -> dict:
    base = {
        "message_id": None,
        "sender": {"name": None, "address": None},
        "to": [],
        "cc": [],
        "bcc": [],
        "sent_at": None,
        "received_at": None,
        "subject": "",
        "body_html": None,
        "body_text": None,
        "in_reply_to": None,
        "references": [],
        "conversation_id": None,
        "exchange_conversation_id": None,
        "folder": "",
        "attachments": [],
    }
    return base | fields


# ---- OLM -------------------------------------------------------------------------------------


def _olm_time(text: str | None) -> datetime | None:
    return datetime.fromisoformat(text.strip()) if text and text.strip() else None


def _olm_people(email_node: ElementTree.Element, tag: str) -> list[dict]:
    node = email_node.find(tag)
    if node is None:
        return []
    return [
        {
            "name": a.get("OPFContactEmailAddressName") or None,
            "address": a.get("OPFContactEmailAddressAddress") or None,
        }
        for a in node.iter("emailAddress")
    ]


def _olm_mail(olm: zipfile.ZipFile, member: str) -> dict:
    root = ElementTree.fromstring(olm.read(member))
    node = root[0]

    def text(tag: str) -> str | None:
        found = node.find(tag)
        return found.text if found is not None and found.text is not None else None

    html = text("OPFMessageCopyHTMLBody")
    attachments = []
    for a in node.iter("messageAttachment"):
        cid = a.get("OPFAttachmentContentID")
        url = a.get("OPFAttachmentURL")
        data = olm.read(url) if url else b""
        size = a.get("OPFAttachmentContentFileSize")
        inline = bool(cid) and f"cid:{cid}" in (html or "")
        attachments.append(
            _attachment(
                a.get("OPFAttachmentName") or "",
                a.get("OPFAttachmentContentType"),
                data,
                int(size) if size else None,
                inline,
            )
        )
    sender = _olm_people(node, "OPFMessageCopyFromAddresses") or _olm_people(
        node, "OPFMessageCopySenderAddress"
    )
    folder = member.split(MESSAGES, 1)[1].rsplit("/", 1)[0]
    return _mail(
        message_id=_one_id(text("OPFMessageCopyMessageID")),
        sender=sender[0] if sender else {"name": None, "address": None},
        to=_olm_people(node, "OPFMessageCopyToAddresses"),
        cc=_olm_people(node, "OPFMessageCopyCCAddresses"),
        bcc=_olm_people(node, "OPFMessageCopyBCCAddresses"),
        sent_at=_iso(_olm_time(text("OPFMessageCopySentTime"))),
        received_at=_iso(_olm_time(text("OPFMessageCopyReceivedTime"))),
        subject=text("OPFMessageCopySubject") or "",
        body_html=html,
        body_text=text("OPFMessageCopyBody"),
        in_reply_to=_one_id(text("OPFMessageCopyInReplyTo")),
        references=_ids(text("OPFMessageCopyReferences")),
        folder=folder,
        attachments=attachments,
    )


def read_olm(path: Path) -> list[dict]:
    with zipfile.ZipFile(path) as olm:
        members = [m for m in olm.namelist() if re.search(r"message_\d{5}\.xml$", m)]
        return [_olm_mail(olm, m) for m in members]


# ---- PST -------------------------------------------------------------------------------------

PR_MESSAGE_CLASS = 0x001A
PR_CONVERSATION_ID = 0x3013
PR_ATTACH_LONG_FILENAME = 0x3707
PR_ATTACH_FILENAME = 0x3704
PR_ATTACH_MIME_TAG = 0x370E
PR_ATTACH_CONTENT_ID = 0x3712
PR_ATTACH_FLAGS = 0x3714
ATT_MHTML_REF = 0x4
PR_SENDER_EMAIL = 0x0C1F


def _pypff():
    try:
        import pypff
    except ImportError as missing:
        raise SystemExit(
            "Reading a PST needs libpff-python: install it with `python3 -m pip install "
            "libpff-python` (the same python that runs this), or export to OLM on a Mac."
        ) from missing
    return pypff


def _props(item) -> dict[int, bytes]:
    found: dict[int, bytes] = {}
    for r in range(item.number_of_record_sets):
        record = item.get_record_set(r)
        for e in range(record.number_of_entries):
            entry = record.get_entry(e)
            if entry.data is not None:
                found.setdefault(entry.entry_type, entry.data)
    return found


def _unicode(data: bytes | None) -> str | None:
    if not data:
        return None
    return data.decode("utf-16-le", errors="replace").rstrip("\x00") or None


def _decoded(data: bytes | str | None) -> str | None:
    if data is None:
        return None
    return data.decode("utf-8", errors="replace") if isinstance(data, bytes) else data


def _people(header: str | None) -> list[dict]:
    return [
        {"name": n or None, "address": a or None}
        for n, a in email.utils.getaddresses([header] if header else [])
    ]


def _pst_mail(message, folder: str) -> dict:
    props = _props(message)
    headers = HeaderParser().parsestr(message.transport_headers or "")
    html = _decoded(message.html_body)
    attachments = []
    for i in range(message.number_of_attachments):
        att = message.get_attachment(i)
        aprops = _props(att)
        name = _unicode(aprops.get(PR_ATTACH_LONG_FILENAME)) or _unicode(
            aprops.get(PR_ATTACH_FILENAME)
        )
        cid = _unicode(aprops.get(PR_ATTACH_CONTENT_ID))
        flags = int.from_bytes(aprops.get(PR_ATTACH_FLAGS) or b"\0", "little")
        inline = bool(flags & ATT_MHTML_REF) or bool(cid and f"cid:{cid}" in (html or ""))
        size = att.get_size()
        data = att.read_buffer(size) if size else b""
        attachments.append(
            _attachment(name or "", _unicode(aprops.get(PR_ATTACH_MIME_TAG)), data, size, inline)
        )
    sender = _people(headers.get("From"))
    conversation = props.get(PR_CONVERSATION_ID)
    return _mail(
        message_id=_one_id(headers.get("Message-ID")),
        sender=sender[0]
        if sender
        else {
            "name": message.sender_name or None,
            "address": _unicode(props.get(PR_SENDER_EMAIL)),
        },
        to=_people(headers.get("To")),
        cc=_people(headers.get("Cc")),
        bcc=_people(headers.get("Bcc")),
        sent_at=_iso(message.client_submit_time),
        received_at=_iso(message.delivery_time),
        subject=message.subject or "",
        body_html=html,
        body_text=_decoded(message.plain_text_body),
        in_reply_to=_one_id(headers.get("In-Reply-To")),
        references=_ids(headers.get("References")),
        exchange_conversation_id=conversation.hex() if conversation else None,
        folder=folder,
        attachments=attachments,
    )


def read_pst(path: Path) -> tuple[list[dict], int]:
    """The PST's mails (message class IPM.Note*) and how many other items it passed over."""
    pypff = _pypff()
    pst = pypff.file()
    pst.open(str(path))
    mails: list[dict] = []
    skipped = 0

    def walk(folder, name: str) -> None:
        nonlocal skipped
        for i in range(folder.number_of_sub_messages):
            item = folder.get_sub_message(i)
            kind = _unicode(_props(item).get(PR_MESSAGE_CLASS)) or ""
            if isinstance(item, pypff.message) and kind.upper().startswith("IPM.NOTE"):
                mails.append(_pst_mail(item, name))
            else:
                skipped += 1
        for i in range(folder.number_of_sub_folders):
            sub = folder.get_sub_folder(i)
            walk(sub, sub.name or "")

    try:
        walk(pst.root_folder, "")
    finally:
        pst.close()
    return mails, skipped


# ---- selection, scrub, parts -----------------------------------------------------------------


@dataclass
class Export:
    source: str
    mails: list[dict]
    skipped_items: int = 0


def read_export(path: Path) -> Export:
    suffix = path.suffix.lower()
    if suffix == ".olm":
        return Export("olm", read_olm(path))
    if suffix == ".pst":
        return Export("pst", *read_pst(path))
    raise SystemExit(f"{path}: not an export this reads (a .olm or .pst file)")


def parse_since(text: str) -> datetime:
    moment = datetime.fromisoformat(text)
    return moment.replace(tzinfo=moment.tzinfo or UTC)


@dataclass
class Prepared:
    source: str
    since: datetime
    backfill_id: str
    mails: list[dict]
    scrubbed: Counter
    passed_over: dict[str, int] = field(default_factory=dict)
    skipped_items: int = 0


def _scrub(mail: dict) -> tuple[dict, Counter]:
    kept = {k: mail[k] for k in KEYS}
    clean, found = scrub_payload({k: v for k, v in mail.items() if k not in KEYS})
    return {**kept, **clean}, found


def prepare(path: Path, *, since: datetime) -> Prepared:
    export = read_export(path)
    passed: Counter = Counter()
    kept = []
    for m in export.mails:
        when = m["sent_at"] or m["received_at"]
        if when is None:
            passed["no sent time"] += 1
        elif when < _iso(since):
            passed["before --since"] += 1
        else:
            kept.append(m)
    kept.sort(key=lambda m: m["sent_at"] or m["received_at"])
    counts: Counter = Counter()
    clean = []
    for m in kept:
        scrubbed, found = _scrub(m)
        counts.update(found)
        clean.append(scrubbed)
    digest = hashlib.sha256(path.read_bytes())
    digest.update(_iso(since).encode())
    return Prepared(
        export.source,
        since,
        digest.hexdigest(),
        clean,
        counts,
        dict(passed),
        export.skipped_items,
    )


def parts(mails: list[dict]) -> list[list[dict]]:
    """The mails in sent order, cut where a part would pass ``PART_BYTES`` or ``PART_MAILS``."""
    out: list[list[dict]] = [[]]
    size = 0
    for m in mails:
        n = len(json.dumps(m).encode())
        if out[-1] and (size + n > PART_BYTES or len(out[-1]) >= PART_MAILS):
            out.append([])
            size = 0
        out[-1].append(m)
        size += n
    return out if out[0] else []


def _chars(mail: dict) -> int:
    body = mail["body_text"] or _html_text(mail["body_html"] or "")
    return len(mail["subject"]) + len(body) + sum(len(a["text"] or "") for a in mail["attachments"])


# ---- report and send -------------------------------------------------------------------------


def report(prepared: Prepared, requests: int) -> dict:
    chars = sum(_chars(m) for m in prepared.mails)
    attachments = [a for m in prepared.mails for a in m["attachments"]]
    return {
        "kind": "mail",
        "source": prepared.source,
        "since": _iso(prepared.since),
        "mails": len(prepared.mails),
        "requests": requests,
        "attachments": len(attachments),
        "attachments_with_text": sum(1 for a in attachments if a["text"] is not None),
        "chars": chars,
        "source_tokens": chars // 4,
        "estimate_usd": round(chars / 1e6 * USD_PER_MILLION_CHARS, 2),
        "estimate_range_usd": [round(chars / 1e6 * x, 2) for x in USD_RANGE],
        # A mail thread is judged for privacy like a session, one question per window of
        # JUDGE_WINDOW_CHARS; counted per mail, an upper bound, since a thread joins its mails.
        "judge_estimate_usd": round(
            sum(-(-max(_chars(m), 1) // JUDGE_WINDOW_CHARS) for m in prepared.mails)
            * JUDGE_USD_PER_RUN,
            2,
        ),
        "scrubbed": dict(prepared.scrubbed),
        "passed_over": prepared.passed_over,
        "other_items": prepared.skipped_items,
    }


def print_report(numbers: dict, sending: bool) -> None:
    print(f"Mails to send: {numbers['mails']} (in {numbers['requests']} requests)")
    for reason, n in sorted(numbers["passed_over"].items()):
        print(f"  passed over, {reason}: {n}")
    if numbers["other_items"]:
        print(f"  not mail (appointments, contacts, ...): {numbers['other_items']}")
    print(
        f"Attachments: {numbers['attachments']} ({numbers['attachments_with_text']} with text)\n"
        "  (inline images, and formats other than text and docx, pdf included, carry no text)"
    )
    print(
        f"Text Bombos extracts: {numbers['chars']:,} characters "
        f"(about {numbers['source_tokens']:,} tokens)"
    )
    low, high = numbers["estimate_range_usd"]
    print(f"Estimated extraction cost: ${numbers['estimate_usd']} (between ${low} and ${high})")
    print(f"Estimated privacy judging cost: at most ${numbers['judge_estimate_usd']}")
    if numbers["scrubbed"]:
        kinds = ", ".join(f"{kind} {n}" for kind, n in sorted(numbers["scrubbed"].items()))
        print(f"Secret-shaped values replaced by a marker before sending: {kinds}")
    else:
        print("Secret-shaped values replaced before sending: none found")
    print("  (pattern-based: a password pasted as plain prose is not caught)")
    if not sending:
        print("Nothing was sent. Run again with --send to send these mails.")


def _post(url: str, token: str, body: dict) -> dict:
    request = urllib.request.Request(
        f"{url}{MAIL_HISTORY_PATH}",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=SEND_TIMEOUT) as answer:
            return json.loads(answer.read() or b"{}")
    except urllib.error.HTTPError as error:
        detail = error.read().decode(errors="replace")
        if error.code == 409:
            raise OutOfOrder(detail) from error
        raise SystemExit(
            f"Bombos refused part {body['part'] + 1} of {body['parts']} ({error.code}): {detail}"
        ) from error


def send(url: str, token: str, prepared: Prepared, cut: list[list[dict]]) -> int:
    """Send every part in order; a refused order sends the run again from part 0, once."""
    for attempt in (1, 2):
        try:
            for i, mails in enumerate(cut):
                _post(
                    url,
                    token,
                    {
                        "backfill_id": prepared.backfill_id,
                        "source": prepared.source,
                        "since": _iso(prepared.since),
                        "part": i,
                        "parts": len(cut),
                        "mails": mails,
                    },
                )
            return len(cut)
        except OutOfOrder as refused:
            if attempt == 2:
                raise SystemExit(
                    f"Bombos refused the mails out of order twice: {refused}"
                ) from refused
    raise AssertionError("unreachable")


def main(argv: list[str] | None = None) -> int:
    args = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    args.add_argument("export", help="the .olm or .pst file")
    args.add_argument("--since", required=True, type=parse_since, help="first day, ISO date")
    args.add_argument("--send", action="store_true", help="send; without it nothing leaves")
    args.add_argument("--url", help="Bombos URL (else the plugin's setting or BOMBOS_URL)")
    args.add_argument("--token-file", help="a file holding your personal token")
    args.add_argument("--state-dir", help="where the ledger lives")
    args.add_argument("--plugin-data", help="the plugin's data folder (the command passes it)")
    opts = args.parse_args(argv)

    if opts.state_dir:
        state = Path(opts.state_dir)
    elif opts.plugin_data:
        state = Path(opts.plugin_data) / "backfill"
    else:
        state = state_dir()
    prepared = prepare(Path(opts.export).expanduser(), since=opts.since)
    cut = parts(prepared.mails)
    numbers = report(prepared, len(cut))
    print_report(numbers, opts.send)
    line = {"at": datetime.now(UTC).isoformat(), "sent": opts.send, **numbers}
    if not opts.send:
        _ledger(state, line)
        return 0

    kept = _kept(opts.plugin_data)
    url, token = _url(opts.url, kept), _token(opts.token_file, kept)
    landed = 0
    try:
        landed = send(url, token, prepared, cut)
    finally:
        _ledger(state, {**line, "landed_parts": landed})
    print(f"Done: {numbers['mails']} mails sent in {landed} parts.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
