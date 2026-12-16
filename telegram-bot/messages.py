"""The text of every message the bot sends: one layout, no I/O.

The layout, the node label rules and the golden examples are written in the autonomy repository,
design/telegram-messages.md (ADR-020). A wording change is made there first, then here; the
golden examples are copied into tests/golden/ and tests/test_messages.py checks them byte for byte.

    <icon> <Title> [<node>] (reminder)
    <summary: what happened and what it means, plain words>

    <details: key/value lines or short sections, optional>

    <next step: one line, optional>

This module builds text. It never reads a file, never calls the network and never writes markup;
escape() and pre() are the only places that know about Telegram's HTML parse mode.
"""

from __future__ import annotations

import html
import re
from collections.abc import Iterable, Sequence

ICONS = {"ok": "✅", "attention": "⚠️", "failed": "❌", "info": "ℹ️"}
UNNAMED = "unnamed"
LABEL_MAX = 24
TEST_LINE = "TEST - not a real alert"
BACK_TO_NORMAL = "Back to normal."
# The Bot API allows 4096 characters. The monospace block adds 11 and escaping can add more,
# so a chunk is cut well below it.
CHUNK_LIMIT = 3500


def node_label(raw: str | None) -> str:
    """The label as shown: lower case letters, digits and '-', at most 24 characters.
    Anything else is dropped; nothing left means 'unnamed'. It is only a label, never a path."""
    cleaned = re.sub(r"[^a-z0-9-]", "", (raw or "").strip().lower().replace("_", "-"))
    cleaned = cleaned[:LABEL_MAX].strip("-")
    return cleaned or UNNAMED


def pairs(*items: tuple[str, str]) -> str:
    """One details line of 'Key: value' pairs, three spaces apart."""
    return "   ".join(f"{key}: {value}" for key, value in items)


def render(
    kind: str,
    node: str | None,
    title: str,
    summary: str,
    details: Iterable[str] = (),
    next_step: str | None = None,
    reminder: bool = False,
    test: bool = False,
) -> str:
    """One message. kind is 'ok', 'attention', 'failed' or 'info' (the icon)."""
    if kind not in ICONS:
        raise ValueError(f"unknown message kind {kind!r}")
    head = f"{ICONS[kind]} {title} [{node_label(node)}]" + (" (reminder)" if reminder else "")
    blocks = [f"{head}\n{summary}".rstrip()]
    lines = [line for line in details if line]
    if lines:
        blocks.append("\n".join(lines))
    if next_step:
        blocks.append(next_step)
    text = "\n\n".join(blocks)
    return f"{TEST_LINE}\n{text}" if test else text


def feature_off(
    node: str | None,
    what: str,
    why: str,
    still_works: str,
    next_step: str,
    kept: str | None = None,
    plural: bool = False,
) -> str:
    """'Feature off' (telegram-messages.md): a feature cannot start, sent once per boot.
    ``kept`` is the base name of a set-aside file (never a path)."""
    summary = f"{what[:1].upper()}{what[1:]} {'are' if plural else 'is'} off: {why}."
    details = [f"Off: {what}", f"Still works: {still_works}"]
    if kept:
        details.append(f"Kept: {kept}")
    return render("attention", node, "Feature off", summary, details, next_step)


def feature_off_line(what: str, why: str) -> str:
    """The /status Attention entry for the same condition (the layout adds the ' - ')."""
    return f"Feature off: {what} ({why})"


def recovery(node: str | None, title: str, details: Iterable[str] = ()) -> str:
    """The message that ends an alert: the same title, with a tick."""
    return render("ok", node, title, BACK_TO_NORMAL, details)


def section(name: str, lines: Iterable[str]) -> str:
    """A named block of a /status: the name, then one indented line each. '' if nothing to say."""
    body = [f" {line}" for line in lines if line]
    return "\n".join([name, *body]) if body else ""


def count_summary(problems: int) -> str:
    return (
        "All OK"
        if problems == 0
        else f"{problems} {'needs' if problems == 1 else 'need'} attention"
    )


def status(
    node: str | None,
    attention: Sequence[str],
    host: Sequence[str],
    sections: Iterable[tuple[str, Iterable[str]]] = (),
    peers: Sequence[str] = (),
    cannot: str | None = None,
) -> str:
    """The /status layout. 'cannot' is why the bot could not read its own sources (a failed /status)."""
    if cannot:
        return render("failed", node, "Status", f"Cannot evaluate: {cannot}")
    kind = "ok" if not attention else "attention"
    head = render(kind, node, "Status", count_summary(len(attention)))
    blocks = [head]
    if attention:
        blocks.append("\n".join(["Attention:", *[f" - {p}" for p in attention]]))
    blocks.append(section("Host", host))
    blocks += [section(name, lines) for name, lines in sections]
    if peers:
        blocks.append(section("Peers", peers))
    return "\n\n".join(b for b in blocks if b)


def escape(text: str) -> str:
    """The one place text is escaped for Telegram's HTML parse mode."""
    return html.escape(text, quote=False)


def pre(text: str) -> str:
    """Columnar text as a monospace block (the only markup the bot uses)."""
    return f"<pre>{escape(text)}</pre>"


def split(text: str, limit: int = CHUNK_LIMIT) -> list[str]:
    """Chunks of at most `limit` characters, cut at line boundaries (a longer line is cut)."""
    chunks: list[str] = []
    current = ""
    for line in text.splitlines(keepends=True):
        while len(line) > limit:  # one line longer than a message
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:limit])
            line = line[limit:]
        if len(current) + len(line) > limit:
            chunks.append(current)
            current = ""
        current += line
    chunks.append(current)
    return [c for c in chunks if c.strip()]
