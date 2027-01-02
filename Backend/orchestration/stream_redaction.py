"""Redact a reply while it is still being written (#217b-2).

Redacting each piece on its own would show a secret that arrives split across
pieces. This holds text back until no later text can change how it is
redacted, so the pieces add up to what ``hide`` makes of the whole reply. One
exception: when a private key block has another secret glued to its END line, the
whole-text redaction hides everything after the block too, and this shows what
follows it. A plain word shown by ``pause`` also stays shown if
later text glued to it makes an address or a link with a password of them: the
rest is hidden, the word is not.
"""
from __future__ import annotations

import os
import re
from bisect import bisect_left
from typing import Callable

from orchestration.secret_fields import NAMES, SAID_NAMES, with_real_line_breaks
from orchestration.security_policy import redact_sensitive_text

_GAP = r"[-.\s]?"
_PEM_END = r"-----END [A-Z ]*PRIVATE KEY-----"

# Every secret or PII pattern matches inside one word, except these. Each regex
# finds text that could be part of a match with a space in it, finished or
# still open at the end (``\Z``). They are looser than the real patterns, never
# tighter: holding a word too long is harmless, releasing it early is not. The
# lookahead reports overlapping matches too, because what an earlier pattern
# redacts decides which of them a later one gets to see.
# A value is one ``\S`` here and ``_settled`` adds the rest of its word, so a long
# word full of names is not read again for each of them.
# A new pattern that can contain a space needs an entry here; the split tests
# fail until every pattern has a sample.
_SPANS = tuple(re.compile(f"(?=({body}))") for body in (
    rf"(?i:{NAMES}|token|pass)(?:\\*[\"'])?[ \t]*(?:\Z|(?:=>|:=|[:=])[ \t]*(?:\Z|\S))",
    r"(?<![\w-])(?:-u|--user)[ \t=]*(?:\Z|\S)",
    # "The password for ... is ...": at most seven words after "for", the last one is the value.
    rf"(?i:{SAID_NAMES})(?:[ \t]+(?:(?i:for|to|on|of)(?:[ \t]+\S+){{0,7}}|(?i:is|was):?(?:[ \t]+\S+){{0,2}}))?[ \t]*",
    # "api key" is two words.
    r"(?i:api|private|secret|access|encryption|signing)[ \t]*\Z",
    rf"(?i:{NAMES}|pass)[:*]{{2,3}}[ \t]*(?:\Z|\S)",
    # "User: kim, pass: ...": the name before it decides what the word after it is.
    r"(?i:user(?:[ _-]?name)?|login)\*{0,2}[ \t]*(?:\Z|[:=]\*{0,2}[ \t]*(?:\Z|[^\s,;]{1,100}[\s,;/|*-]{0,8}(?i:and[ \t]*)?"
    r"(?:\Z|(?i:pass)\*{0,2}[ \t]*(?:\Z|:\*{0,2}[ \t]*(?:\Z|\S)))))",
    r"(?i:bearer)[ \t]+(?:\Z|\S+)",
    rf"\+\d{{1,3}}(?:{_GAP}\d{{2,4}}(?:{_GAP}\d{{3,4}})?)?\s\Z",
    rf"\+\d{{1,3}}{_GAP}\d{{2,4}}{_GAP}\d{{3,4}}{_GAP}\d+",
    rf"0\d{{2,3}}(?:{_GAP}\d{{3}})?\s\Z",
    rf"0\d{{2,3}}{_GAP}\d{{3}}{_GAP}\d{{3,}}",
    r"\(\d{2,4}\)(?:\s?\d{3})?\s\Z",
    rf"\(\d{{2,4}}\)\s?\d{{3}}{_GAP}\d{{3,}}",
    r"-----BEGIN [A-Z ]*\Z",
)) + (
    # No lookahead: a block inside a block ends where the outer one does.
    re.compile(rf"(-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:{_PEM_END}|\Z))"),
    # Values that can run to the end of their line. The first one on a line holds all of it.
    re.compile(rf"((?i:{NAMES}|token|pass)(?:\\*[\"'])?[ \t]*(?:=>|:=|[:=])[ \t]*(?i:[bfru]{{1,2}})?\\*[\"'][^\n]*)"),
    re.compile(r"((?<![\w-])(?:-u|--user)[ \t=]*\\*[\"'][^\n]*)"),
    # The flag decides where a cookie without quotes ends, so it is held with it.
    re.compile(r"((?<![\w-])(?i:-H|--header)[ \t=]*(?:\Z|(?i:cookie)[^\n]*))"),
    re.compile(r"((?i:cookie|authorization)\\*[\"']?[ \t]*(?:\Z|[:=][^\n]*))"),
    re.compile(rf"(<(?i:{NAMES}|token|pass)>[^\n]*)"),
    re.compile(rf"((?<![\w-])--[\w-]*(?i:{NAMES}|token|pass)[ \t]+[^\n]*)"),
)
# Longer held text is looked at again only once it has grown by a tenth, so a
# reply that keeps everything open cannot cost a full scan for every piece.
_LONG_HOLD = 1000
# A finished word of a sentence. None of these can hold any part of a secret
# (``eyJ`` opens a JWT).
_PLAIN_WORD_RE = re.compile(r"[(\"'*`]*(?!eyJ)[A-Za-z]+(?:['\u2019][A-Za-z]+)?[.!?:;,\u2026]+[)\"'*`]*\Z")


def _word_start(text: str, index: int) -> int:
    """The start of the run of non-space characters that reaches ``index``."""
    before = text[:index]
    if not before or before[-1].isspace():
        return index
    return index - len(before.rsplit(None, 1)[-1])


def _safe_cut(text: str) -> int:
    """How much of ``text`` no later text can change the redaction of."""
    # The last word may still grow into anything, and half a word can look like
    # something it is not, so only the complete words before it are judged.
    words = text[:_word_start(text, len(text))]
    return _settled(words)


def _settled(words: str) -> int:
    cut = end = len(words)
    word_ends = [match.end() for match in re.finditer(r"\S+", words)]
    # A line break that is written out ends a word for the redaction, but not here.
    flat = with_real_line_breaks(words)
    spans = [match.span(1) for pattern in _SPANS for match in pattern.finditer(words)]
    if flat != words:
        # The value itself can go on after it, so hold to the end of the real line.
        ends = [match.span(1) for pattern in _SPANS for match in pattern.finditer(flat)]
        spans += [(start, len(words) if (stop := words.find("\n", end)) < 0 else stop) for start, end in ends]
    # Latest first: the cut only moves back, so one pass settles it.
    for start, stop in sorted(spans, reverse=True):
        if not words[stop - 1].isspace():
            stop = word_ends[bisect_left(word_ends, stop)]
        if start < cut and (cut < stop or stop == end):
            cut = _word_start(words, start)
    return cut


class StreamRedactor:
    """Feed raw text in; take redacted text out once it is settled."""

    def __init__(self, hide: Callable[[str], str] = redact_sensitive_text) -> None:
        self._hide = hide
        self._held = ""
        # The start of ``_held`` that ``pause`` has shown already.
        self._shown = ""
        self._look_again_at = 0

    def feed(self, text: str) -> None:
        self._held += text

    def take(self) -> str:
        """The redacted text that is settled now, or an empty string."""
        if len(self._held) < self._look_again_at:
            return ""
        cut = _safe_cut(self._held)
        left = len(self._held) - cut
        self._look_again_at = left * 11 // 10 if left > _LONG_HOLD else 0
        if not cut:
            return ""
        return self._release(cut)

    def pause(self) -> str:
        """What can be shown while the model writes a tool call.

        Text can still follow in the same step, joined to this text. So the last
        word is shown only when it is a plain one, and it is kept to judge what
        comes after it.
        """
        held = self._held
        self._look_again_at = 0
        last = _word_start(held, len(held))
        # Letters can still be a key: show the word only if redaction keeps it.
        plain = self._hide(held[last:]) == held[last:]
        if plain and held != self._shown and _PLAIN_WORD_RE.match(held, last) and _settled(held) == len(held):
            piece = self._release(len(held))
            self._held = self._shown = held[last:]
            return piece
        piece = self.take()
        self._look_again_at = 0
        return piece

    def finish(self) -> str:
        """The rest, redacted: nothing more is coming."""
        self._look_again_at = 0
        return self._release(len(self._held))

    def _release(self, cut: int) -> str:
        settled, self._held = self._held[:cut], self._held[cut:]
        piece = self._hide(settled)
        shown, self._shown = self._shown, ""
        return piece[len(os.path.commonprefix((shown, piece))):]
