"""Turn a model's raw answer into text that can be inserted at the cursor.

FIM answers are usually clean; chat answers are not — they fence, they repeat
the line the cursor is on, they run past the hole into code the suffix already
has, they keep writing the next function. Every rule here removes text, never
adds it, so a wrong cut costs a shorter suggestion, not a broken one.
"""
from __future__ import annotations

import re

_FENCE_OPEN = re.compile(r"^\s*```[\w+#.-]*[^\n]*\n")
_FENCE_CLOSE = re.compile(r"\n?```\s*$")
_THINK = re.compile(r"<think>.*?(</think>|$)", re.S)
_CURSOR_MARK = re.compile(r"<CURSOR>|<cursor>|<\|cursor\|>")
#: A line that only closes something: allowed to sit at the block's own indent.
_CLOSER = re.compile(r"^\s*(\}|\)|\]|end\b|fi\b|done\b|esac\b|</)")


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" \t"))


def strip_wrappers(text: str) -> str:
    """Reasoning blocks, markdown fences and cursor markers out."""
    t = _THINK.sub("", text or "")
    t = _CURSOR_MARK.sub("", t)
    if "```" in t:
        m = _FENCE_OPEN.search(t)
        if m:
            t = t[m.end():]
            close = t.find("```")
            if close >= 0:
                t = t[:close]
        else:
            t = _FENCE_CLOSE.sub("", t)
    return t


def strip_prefix_echo(text: str, prefix: str) -> str:
    """A chat model often starts by repeating the line the cursor is on (or
    several lines before it). Drop the longest echoed tail of ``prefix``."""
    if not text or not prefix:
        return text
    # The model re-wrote the last lines of the prefix, verbatim or with the
    # first line's indentation dropped.
    lines = prefix.split("\n")
    for k in range(min(len(lines), 8), 0, -1):
        tail = "\n".join(lines[-k:])
        st = tail.lstrip()
        if len(st.strip()) < 3:
            continue
        if text.startswith(tail):
            return text[len(tail):]
        if text.lstrip().startswith(st):
            return text.lstrip()[len(st):]
    return text


def cut_at_suffix(text: str, suffix: str) -> str:
    """Stop where the completion runs into code the suffix already has."""
    if not text or not suffix:
        return text
    # 1) the suffix's first meaningful line reproduced as a line of the answer
    first = next((ln.strip() for ln in suffix.split("\n") if ln.strip()), "")
    if len(first) >= 4:
        out_lines = text.split("\n")
        for i, ln in enumerate(out_lines):
            if i == 0 and not text.startswith("\n"):
                continue
            if ln.strip() == first:
                text = "\n".join(out_lines[:i]).rstrip()
                break
    # 2) the end of the answer overlaps the start of the suffix: ``foo(x)``
    #    typed before ``)`` already sitting right after the cursor.
    head = suffix.split("\n", 1)[0]
    for k in range(min(len(head), len(text)), 0, -1):
        if text.endswith(head[:k]) and head[:k].strip():
            return text[:-k]
    return text


def limit_block(text: str, prefix: str, suffix: str, max_lines: int) -> str:
    """Keep a multi-line answer inside the block the cursor is in.

    Stops at the first blank line after some content, at a line indented less
    than the cursor's block (a closer at exactly the block's indent is kept
    once, unless the suffix already closes it), and at ``max_lines``.
    """
    if "\n" not in text:
        return text
    cur = prefix.rsplit("\n", 1)[-1]
    code_before = bool(cur.strip())
    # Cursor on a blank (indent-only) line: the block is the one at that
    # indent. Cursor after code: the block is that line's own level, and
    # the answer may open a deeper one under it.
    base = _indent(cur) if code_before else len(cur)
    lines = text.split("\n")
    out = [lines[0]]
    seen_content = bool(lines[0].strip())
    suffix_head = suffix.lstrip()
    for ln in lines[1:]:
        if len(out) >= max(1, max_lines):
            break
        if not ln.strip():
            if seen_content:
                break
            out.append(ln)
            continue
        ind = _indent(ln)
        leaving = ind < base or (code_before and ind == base)
        if leaving:
            # One closing line for the block the answer opened is part of
            # it — unless the suffix already closes it.
            closer = ln.strip()
            if (_CLOSER.match(ln) and seen_content and ind >= base - 4
                    and not suffix_head.startswith(closer[:1])):
                out.append(ln)
            break
        out.append(ln)
        seen_content = True
    return "\n".join(out)


def drop_partial_line(text: str) -> str:
    """An answer cut off by ``max_tokens`` ends mid-line (``for (int i = 1; i <``).
    Keep only its complete lines; a one-line answer is kept as it is."""
    body = (text or "").rstrip()
    i = body.rfind("\n")
    return body[:i] if i > 0 and body[:i].strip() else text


def clean(raw: str, prefix: str, suffix: str, *, chat: bool,
          max_lines: int = 12) -> str:
    """The whole pipeline. ``chat`` answers also get the echo strip."""
    text = strip_wrappers(raw)
    if chat:
        text = strip_prefix_echo(text, prefix)
    # Mid-line cursor: an answer that opens with a newline the line did not
    # ask for is the model starting the NEXT line — fine; but leading spaces
    # before the first token when the cursor already sits after spaces double
    # the indent.
    cur = prefix.rsplit("\n", 1)[-1]
    if cur and not cur.strip() and text.startswith(cur) and not text.startswith("\n"):
        text = text[len(cur):]
    text = cut_at_suffix(text, suffix)
    text = limit_block(text, prefix, suffix, max_lines)
    text = text.rstrip()
    if not text.strip():
        return ""
    return text


__all__ = ["clean", "cut_at_suffix", "drop_partial_line", "limit_block", "strip_prefix_echo", "strip_wrappers"]
