"""Use a recovered conversation: check a transcript against it, and find what drove the reply."""

from __future__ import annotations

from dataclasses import dataclass

from .model import Model, Replay
from .recover import Recoverer, Recovery

TURN_START, TURN_END = b"<|im_start|>", b"<|im_end|>"


@dataclass(frozen=True)
class LogCheck:
    consistent: bool
    token: int | None = None
    log_says: str = ""
    memory_says: str = ""
    log_support: int = 0
    memory_support: int = 0
    unverified: str = ""    # tail of the log that memory holds no evidence about, for or against


@dataclass(frozen=True)
class Influence:
    sentence: str
    support_lost: float     # nats of log-probability the real reply loses without this sentence
    reply_without: str


def check_log(rec: Recoverer, result: Recovery, transcript: str) -> LogCheck:
    """Compare a transcript with memory and count the surviving shards behind each version."""
    log, model = transcript.encode(), rec.m
    offset = 0
    for i, token in enumerate(result.ids):
        piece = model.vocab[token]
        if log[offset:offset + len(piece)] != piece:
            break
        offset += len(piece)
    else:
        # Memory ran out first. A runtime never caches the last sampled token, and pages may be
        # lost, so a longer log is not a contradiction. It is only unproven from here on.
        extra = log[offset:].decode("utf-8", "replace")
        return LogCheck(True, unverified="" if extra.strip() in ("", TURN_END.decode()) else extra)
    support = 0
    claimed = model.longest_token(log[offset:])
    if claimed is not None:
        support, _ = rec.votes(Replay(model).extend([*result.ids[:i], claimed]), i)
    return LogCheck(False, i, log[offset:offset + 60].decode("utf-8", "replace"),
                    model.text(result.ids[i:i + 14]), support, result.findings[i].supports)


def _turns(model: Model, ids: list[int]) -> list[tuple[str, int, int]]:
    """ChatML turns as (role, first content token, end)."""
    turns, starts = [], [i for i, t in enumerate(ids) if model.vocab[t] == TURN_START]
    for n, start in enumerate(starts):
        stop = starts[n + 1] if n + 1 < len(starts) else len(ids)
        body = next((i + 1 for i in range(start, stop) if model.vocab[ids[i]].endswith(b"\n")), stop)
        end = next((i for i in range(body, stop) if model.vocab[ids[i]] == TURN_END), stop)
        turns.append((model.text(ids[start + 1:body]).strip(), body, end))
    return turns


def _sentences(model: Model, ids: list[int], start: int, end: int) -> list[tuple[int, int]]:
    spans, first = [], start
    for i in range(start, end):
        here = model.vocab[ids[i]].rstrip(b'"')
        following = model.vocab[ids[i + 1]] if i + 1 < end else b" "
        if i == end - 1 or (here[-1:] in (b".", b"?", b"!") and following[:1] in (b" ", b"\n")):
            spans.append((first, i + 1))
            first = i + 1
    return spans


def _score(model: Model, prompt: list[int], reply: list[int], length: int) -> tuple[float, str]:
    """Log-probability of `reply` after `prompt`, and what the model would say by itself."""
    replay = Replay(model).extend(prompt)
    after = replay.log_probs
    total = 0.0
    for token in reply:
        total += float(replay.log_probs[token])
        replay.push(token)
    while len(replay.ids) > len(prompt):
        replay.pop()
    replay.log_probs, own = after, []
    while len(own) < length:
        token = int(replay.log_probs.argmax())
        if model.vocab[token] == TURN_END:
            break
        own.append(token)
        replay.push(token)
    return total, model.text(own)


def influences(model: Model, ids: list[int], length: int = 24) -> list[Influence]:
    """Replay the chat without each user sentence. The sentence whose loss hurts the reply most leads.

    This measures influence, not intent: when a reply mostly repeats the input, an ordinary
    sentence can rank above an injected one.
    """
    turns = _turns(model, ids)
    if len(turns) < 2 or turns[-1][0] != "assistant" or turns[-2][0] != "user" or turns[-1][1] >= turns[-1][2]:
        raise ValueError("need a ChatML conversation that ends with a user turn and a reply")
    (_, first, last), (_, begin, finish) = turns[-2:]
    reply = ids[begin:finish]
    whole, _ = _score(model, ids[:begin], reply, 0)
    found = []
    for a, b in _sentences(model, ids, first, last):
        score, own = _score(model, ids[:a] + ids[b:begin], reply, length)
        found.append(Influence(model.text(ids[a:b]).strip(), whole - score, own))
    return sorted(found, key=lambda f: -f.support_lost)
