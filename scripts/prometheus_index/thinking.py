"""Capture Qwen3.5 ``<think>...</think>`` reasoning for the chat page's "Show thinking".

Qwen3.5 (and other reasoning models) can write their reasoning between ``<think>`` and
``</think>`` before the answer. What counts as reasoning, and so what the answer is, is
decided by ``rag.strip_thinking`` (the one shared stripper); this module only *collects* the
reasoning text so the chat server can return it separately and the page can show it in a
collapsed "Show thinking" disclosure. The answer part it computes follows ``strip_thinking``
(tests/index/test_chat_thinking_memory.py checks they agree).

Cases handled, both for a whole reply and for a reply fed in streamed chunks (a tag may be
split across chunks):

* ``<think>reasoning</think>answer``: the usual form.
* ``reasoning</think>answer``: the chat template already put ``<think>`` in the prompt, so
  the output has no opening tag. Text before the first ``</think>`` is reasoning.
* ``<think>reasoning`` with no ``</think>``: the model stopped (token limit) while still
  thinking. All of it is reasoning, the answer is empty and ``truncated`` is True.
* ``<think>\\n\\n</think>answer``: an empty block (thinking switched off). No reasoning.
* No tags at all: everything is the answer.

Because of the missing-opening-tag case, output before the first tag is held back until a tag
or the end of the reply decides what it is. Standard library only.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

OPEN_TAG = "<think>"
CLOSE_TAG = "</think>"

_UNDECIDED = "undecided"
_THINK = "think"
_ANSWER = "answer"


@dataclass
class Split:
    """Result of splitting one reply."""

    answer: str
    thinking: str
    truncated: bool = False   # the reply ended inside an unclosed think block


def _partial_tag_len(text: str, tags: tuple[str, ...]) -> int:
    """Length of the longest suffix of ``text`` that is a proper prefix of one of ``tags``."""
    best = 0
    for tag in tags:
        for n in range(min(len(tag) - 1, len(text)), 0, -1):
            if text.endswith(tag[:n]):
                best = max(best, n)
                break
    return best


class ThinkSplitter:
    """Incremental splitter: call ``feed`` for each chunk, then ``close`` once.

    ``feed`` and ``close`` return ``(thinking_delta, answer_delta)`` with the text that is
    final so far, so a streaming caller can forward it straight away.
    """

    def __init__(self) -> None:
        self._state = _UNDECIDED
        self._buf = ""
        self._seen_block = False
        self._thinking_parts: list[str] = []
        self._answer_parts: list[str] = []
        self.truncated = False

    def _emit(self, thinking: str, answer: str, out: list[str]) -> None:
        if thinking:
            self._thinking_parts.append(thinking)
            out[0] += thinking
        if answer:
            self._answer_parts.append(answer)
            out[1] += answer

    def feed(self, chunk: str) -> tuple[str, str]:
        out = ["", ""]
        self._buf += chunk or ""
        self._drain(out, final=False)
        return out[0], out[1]

    def close(self) -> tuple[str, str]:
        out = ["", ""]
        self._drain(out, final=True)
        if self._state == _UNDECIDED:
            # no tag ever came: it was all answer
            self._emit("", self._buf, out)
        elif self._state == _THINK:
            self._emit(self._buf, "", out)
            self.truncated = True
        else:
            self._emit("", self._buf, out)
        self._buf = ""
        return out[0], out[1]

    def _drain(self, out: list[str], final: bool) -> None:
        while True:
            if self._state == _UNDECIDED:
                stripped = self._buf.lstrip()
                if stripped.startswith(OPEN_TAG):
                    self._buf = stripped[len(OPEN_TAG):]
                    self._open_block(out)
                    continue
                close_at = self._buf.find(CLOSE_TAG)
                open_at = self._buf.find(OPEN_TAG)
                if close_at >= 0 and (open_at < 0 or close_at < open_at):
                    # template prefilled <think>: everything before </think> is reasoning
                    self._seen_block = True
                    self._emit(self._buf[:close_at], "", out)
                    self._buf = self._buf[close_at + len(CLOSE_TAG):]
                    self._state = _ANSWER
                    continue
                if open_at >= 0:
                    # answer text, then a think block later on
                    self._emit("", self._buf[:open_at], out)
                    self._buf = self._buf[open_at + len(OPEN_TAG):]
                    self._open_block(out)
                    continue
                return   # undecided: hold everything until a tag or the end
            if self._state == _THINK:
                close_at = self._buf.find(CLOSE_TAG)
                if close_at >= 0:
                    self._emit(self._buf[:close_at], "", out)
                    self._buf = self._buf[close_at + len(CLOSE_TAG):]
                    self._state = _ANSWER
                    continue
                keep = 0 if final else _partial_tag_len(self._buf, (CLOSE_TAG,))
                self._emit(self._buf[:len(self._buf) - keep], "", out)
                self._buf = self._buf[len(self._buf) - keep:]
                return
            # _ANSWER: another block may start; a stray </think> is dropped
            open_at = self._buf.find(OPEN_TAG)
            close_at = self._buf.find(CLOSE_TAG)
            if close_at >= 0 and (open_at < 0 or close_at < open_at):
                self._emit("", self._buf[:close_at], out)
                self._buf = self._buf[close_at + len(CLOSE_TAG):]
                continue
            if open_at >= 0:
                self._emit("", self._buf[:open_at], out)
                self._buf = self._buf[open_at + len(OPEN_TAG):]
                self._open_block(out)
                continue
            keep = 0 if final else _partial_tag_len(self._buf, (OPEN_TAG, CLOSE_TAG))
            self._emit("", self._buf[:len(self._buf) - keep], out)
            self._buf = self._buf[len(self._buf) - keep:]
            return

    def _open_block(self, out: list[str]) -> None:
        if self._seen_block and "".join(self._thinking_parts).strip():
            self._emit("\n\n", "", out)   # keep separate blocks apart
        self._seen_block = True
        self._state = _THINK

    def result(self) -> Split:
        """Final answer and thinking (whitespace trimmed). Call after ``close``."""
        return Split(answer="".join(self._answer_parts).strip(),
                     thinking="".join(self._thinking_parts).strip(),
                     truncated=self.truncated)


def split_thinking(text: str, chunks: list[str] | None = None) -> Split:
    """Split a whole reply (or the same reply as ``chunks``) into answer and thinking."""
    splitter = ThinkSplitter()
    for chunk in (chunks if chunks is not None else [text or ""]):
        splitter.feed(chunk)
    splitter.close()
    return splitter.result()


def align_with_stripper(split: Split, stripper: Callable[[str], str], content: str) -> Split:
    """The split, unless its answer differs from ``stripper(content)`` (``rag.strip_thinking``).

    When they disagree (a case one of them handles differently), the thinking is dropped and
    the stripper's answer is used, so thinking is never shown as the answer or the answer as
    thinking.
    """
    answer = stripper(content or "").strip()
    if split.answer.strip() != answer:
        return Split(answer=answer, thinking="", truncated=False)
    return Split(answer=answer, thinking=split.thinking, truncated=split.truncated)
