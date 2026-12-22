"""Find an LLM's KV cache in a process dump and rebuild the conversation from it.

Assumes the llama.cpp layout: an uncompressed float16 cache, one key block then one value
block per layer, with a constant stride between blocks.
"""

from __future__ import annotations

import struct
from collections import Counter
from dataclasses import dataclass, field

import numpy as np

from .model import Model, Replay, unit

PAGE = 4096
STEP = 16               # bytes between candidate shard addresses
MIN_DIMS = 32           # smallest piece of a torn shard that still counts as evidence
MAX_POSITIONS = 8192
CHUNK = 4 * 1024 * 1024
KINDS = ("K", "V")


class RecoveryError(RuntimeError):
    """No usable cache was found in the image."""


@dataclass(frozen=True)
class Shard:
    """A layer-0 key found by scanning. It identifies its own token and position."""

    offset: int
    token: int
    position: int
    score: float


@dataclass(frozen=True)
class Finding:
    """One recovered token, and which evidence supports it."""

    token: int
    source: str         # "K0" (read directly), "V7" (matched by replaying to layer 7) or "opening"
    supports: int
    contradicts: int


@dataclass
class Recovery:
    ids: list[int]
    findings: list[Finding]
    text: str
    stopped: str
    replay: Replay = field(repr=False)


def load_image(path: str) -> np.ndarray:
    """Read a dump. ELF cores become their memory segments back to back, so pages stay aligned."""
    raw = np.memmap(path, np.uint8, "r")
    if bytes(raw[:4]) != b"\x7fELF":
        return np.asarray(raw)
    if raw[4] != 2 or raw[5] != 1:
        raise RecoveryError("only 64-bit little-endian ELF cores are supported")
    table, = struct.unpack("<Q", raw[32:40].tobytes())
    entry, count = struct.unpack("<HH", raw[54:58].tobytes())
    if count == 0xFFFF:
        raise RecoveryError("ELF core has too many segments")
    parts = []
    for i in range(count):
        kind, _, offset, _, _, size = struct.unpack("<IIQQQQ", raw[table + i * entry:][:40].tobytes())
        if kind == 1 and size:
            parts.append(raw[offset:offset + size])
    if not parts:
        raise RecoveryError("ELF core has no memory segments")
    return np.concatenate(parts)


def _halves(buf: np.ndarray) -> np.ndarray:
    with np.errstate(all="ignore"):
        return np.nan_to_num(buf.view("<f2").astype(np.float32), nan=0.0, posinf=0.0, neginf=0.0)


class Recoverer:
    def __init__(self, image: np.ndarray, model: Model):
        self.image, self.m = image, model
        self.n = model.p.shard
        self.width = self.n * 2
        _, self.keys, self.values = model.raw_kv(0, model.embed)
        self.base = self.stride = self.anchors = 0
        self.opening: list[int] = []
        self._ranges: np.ndarray | None = None

    # ------------------------------------------------------------- scanning

    def _windows(self, low: float, high: float):
        """Yield (offsets, vectors) for every window whose length could belong to a shard."""
        block = STEP // 2
        blocks = self.n // block
        for start in range(0, len(self.image) - self.width + 1, CHUNK):
            buf = np.array(self.image[start:start + CHUNK + self.width - STEP])
            buf = buf[: len(buf) // STEP * STEP]
            with np.errstate(all="ignore"):
                half = buf.view("<f2").astype(np.float32).reshape(-1, block)
                energy = (half * half).sum(1)
            bad = ~(energy <= high * high)
            total = np.concatenate([[0.0], np.cumsum(np.where(bad, 0, energy), dtype=np.float64)])
            broken = np.concatenate([[0], np.cumsum(bad)])
            size = total[blocks:] - total[:-blocks]
            keep = np.where((broken[blocks:] == broken[:-blocks]) & (size >= low * low) & (size <= high * high))[0]
            for i in range(0, len(keep), 65536):
                rows = keep[i:i + 65536]
                yield start + rows * STEP, half[rows[:, None] + np.arange(blocks)].reshape(len(rows), self.n)

    def carve(self) -> list[Shard]:
        """Find layer-0 key shards anywhere, with no headers or symbols.

        Rotary encoding turns pairs of numbers but keeps their lengths, so the pattern of
        lengths names the token and the angles give its position.
        """
        def lengths(a):
            return np.sqrt((a.reshape(len(a), -1, 2) ** 2).sum(-1))

        norms = np.linalg.norm(self.keys, axis=1)
        signs = unit(lengths(self.keys))
        centre = unit(signs.mean(0))
        cutoff = (signs @ centre).min() - 0.01
        angle = np.arange(MAX_POSITIONS)[:, None] * self.m.freqs
        cos, sin = np.cos(angle), np.sin(angle)
        found = []
        for offsets, vectors in self._windows(norms.min() * 0.97, norms.max() * 1.03):
            sig = unit(lengths(vectors))
            keep = np.where(sig @ centre >= cutoff)[0]
            for i in range(0, len(keep), 1024):
                rows = keep[i:i + 1024]
                match = sig[rows] @ signs.T
                for r in np.where(match.max(1) > 0.995)[0]:
                    vector = vectors[rows[r]]
                    best = max(self._locate(vector, t, cos, sin) for t in np.argpartition(-match[r], 4)[:4])
                    if best[0] > 0.99:
                        found.append(Shard(int(offsets[rows[r]]), best[1], best[2], best[0]))
        return found

    def _locate(self, vector, token, cos, sin) -> tuple[float, int, int]:
        """The position whose rotation best turns this token's key into `vector`."""
        a = self.keys[token].reshape(self.m.p.kv_heads, -1, 2)
        b = vector.reshape(a.shape)
        dot = (a * b).sum(-1).sum(0)
        cross = (a[..., 0] * b[..., 1] - a[..., 1] * b[..., 0]).sum(0)
        score = (cos @ dot + sin @ cross) / (np.linalg.norm(a) * np.linalg.norm(b) + 1e-9)
        position = int(score.argmax())
        return float(score[position]), int(token), position

    def locate_cache(self, opening: list[int], shards: list[Shard] = ()) -> None:
        """Find base address and stride by vote.

        The chat template's opening tokens have shards that are known in advance. Any two
        survivors from different layers fix where the whole cache must be.
        """
        replay = Replay(self.m, opening)
        labels = [(la, ki, po) for la in range(self.m.p.layers) for ki in (0, 1) for po in range(len(opening))]
        target = np.stack([replay.shards(la, ki)[po] for la, ki, po in labels])
        norms = np.linalg.norm(target, axis=1)
        target = unit(target)
        clues = {(s.offset - self.width * s.position, 0) for s in shards}
        for offsets, vectors in self._windows(norms.min() * 0.95, norms.max() * 1.05):
            for row, which in np.argwhere(unit(vectors) @ target.T > 0.99):
                layer, kind, position = labels[which]
                clues.add((int(offsets[row]) - self.width * position, 2 * layer + kind))
        votes = Counter()
        ordered = sorted(clues)
        for i, (start, block) in enumerate(ordered):
            for later, other in ordered[i + 1:]:
                gap, blocks = later - start, other - block
                if blocks and gap % blocks == 0:
                    stride = gap // blocks
                    if stride >= self.width * 64 and stride % self.width == 0:
                        votes[(start - block * stride, stride)] += 1
        if not votes:
            raise RecoveryError("no KV cache found (wrong model, compressed cache, or it was overwritten)")
        (self.base, self.stride), _ = votes.most_common(1)[0]
        self.anchors = len(clues)
        self.opening = list(opening)

    # ------------------------------------------------------------- evidence

    def pieces(self, layer: int, position: int, kind: int):
        """Yield (slice, values) for a shard, split where a page ends, as one half may survive alone."""
        offset = self.base + (2 * layer + kind) * self.stride + self.width * position
        if offset < 0 or offset + self.width > len(self.image):
            return
        values = _halves(np.array(self.image[offset:offset + self.width]))
        cut = (-offset % PAGE) // 2
        for part in ([slice(0, cut), slice(cut, self.n)] if 0 < cut < self.n else [slice(0, self.n)]):
            piece = values[part]
            if len(piece) >= MIN_DIMS and 1e-2 < np.linalg.norm(piece) < 1e4 and (piece != 0).mean() > 0.9:
                yield part, piece

    def _evidence(self, position: int):
        for layer in range(self.m.p.layers):
            for kind in (0, 1):
                for part, piece in self.pieces(layer, position, kind):
                    yield layer, kind, part, piece

    def votes(self, replay: Replay, position: int) -> tuple[int, int]:
        """How many surviving shards support, and contradict, the replayed token at `position`.

        Each shard has one vote. Overwritten pages resemble nothing and abstain. A near miss is a
        contradiction: that is what a look-alike token such as "Euro" for "euro" produces.
        """
        supports = contradicts = 0
        for layer in range(self.m.p.layers):
            for kind in (0, 1):
                vote = self._vote(layer, kind, position, replay.shards(layer, kind)[position])
                supports += vote > 0
                contradicts += vote < 0
        return supports, contradicts

    def _vote(self, layer: int, kind: int, position: int, expected: np.ndarray) -> int:
        """1 if the shard matches `expected`, -1 if it is a near miss, 0 if it says nothing."""
        pieces = list(self.pieces(layer, position, kind))
        # Whole keys replay almost bit for bit; values and torn pieces are a little looser.
        high, low = (0.9988, 0.9985) if kind == 0 else (0.994, 0.985)
        if sum(len(piece) for _, piece in pieces) == self.n:
            whole = np.concatenate([piece for _, piece in pieces])
            score = float(unit(whole) @ unit(expected))
            if score > high:
                return 1
            if len(pieces) == 1:
                return -1 if 0.6 < score <= low else 0
        # A page edge crosses this shard and at most one side is intact. Small pieces are easy to
        # match by accident, so any near miss outweighs a match.
        scores = [float(unit(piece) @ unit(expected[part])) for part, piece in pieces]
        if any(0.6 < score <= 0.985 for score in scores):
            return -1
        return int(any(score > 0.994 for score in scores))

    def _plausible(self, position: int) -> bool:
        """Is there anything the size of a real shard at this position?"""
        if self._ranges is None:
            # Calibrate on tokens spread over the vocabulary. The first ids are control tokens, whose
            # shards have unusual sizes: using those discarded good evidence.
            size = len(self.m.vocab)
            sample = Replay(self.m, range(0, size, max(1, size // 32)))
            norms = np.linalg.norm(sample._cache[:, :, 1:len(sample.ids)], axis=-1)
            self._ranges = np.stack([norms.min(-1) * 0.4, norms.max(-1) * 2.5], -1)
        for layer, kind, _, piece in self._evidence(position):
            low, high = self._ranges[layer, kind]
            if low < np.linalg.norm(piece) * np.sqrt(self.n / len(piece)) < high:
                return True
        return False

    # ------------------------------------------------------------- recovery

    def _direct(self, position: int) -> tuple[int, str] | None:
        """Read the token straight from a surviving layer-0 shard."""
        for kind, table in enumerate((self.keys, self.values)):
            for part, piece in self.pieces(0, position, kind):
                if kind == 0:
                    whole = np.zeros((1, self.n), np.float32)
                    whole[0, part] = piece
                    piece = self.m.rotate(whole, [-position])[0, part]
                rows = table[:, part]
                score = rows @ piece / (np.linalg.norm(rows, axis=1) * np.linalg.norm(piece) + 1e-9)
                first, second = np.argsort(-score)[:2]
                if score[first] > 0.995 and score[first] - score[second] > 0.001:
                    return int(first), f"{KINDS[kind]}0"
        return None

    def _match(self, replay: Replay, candidates: np.ndarray) -> tuple[int, str] | None:
        """Run candidates forward until exactly one reproduces a surviving shard."""
        m, position = self.m, len(replay.ids)
        if len(candidates) < 2:
            return None
        x = m.embed[candidates]
        for layer in range(m.p.layers):
            n, k, v = m.raw_kv(layer, x)
            k = m.rotate(k, np.full(len(k), position))
            for kind, rows in enumerate((k, v)):
                for part, piece in self.pieces(layer, position, kind):
                    centre = rows[:, part].mean(0)
                    a, b = rows[:, part] - centre, piece - centre
                    score = a @ b / (np.linalg.norm(a, axis=1) * np.linalg.norm(b) + 1e-9)
                    first, second = np.argsort(-score)[:2]
                    if score[first] > (0.985 if layer < 16 else 0.95) and score[first] - score[second] > 0.005:
                        return int(candidates[first]), f"{KINDS[kind]}{layer}"
            x = m.finish_layer(layer, x, n, k, v, replay.shards(layer, 0), replay.shards(layer, 1))
        return None

    def _candidate_groups(self, replay: Replay):
        """Likeliest tokens first, then the whole vocabulary."""
        size = len(self.m.vocab)
        order = np.arange(size) if replay.log_probs is None else np.argsort(-replay.log_probs)
        if size > 384:
            yield order[:384]
        for i in range(0, size, 4096):
            yield order[i:i + 4096]

    def _next(self, replay: Replay) -> Finding | None:
        """Accept the next token only if the surviving shards do not contradict it."""
        position, before = len(replay.ids), replay.log_probs
        rejected: set[int] = set()

        def accept(match) -> Finding | None:
            token, source = match
            replay.push(token)
            supports, contradicts = self.votes(replay, position)
            if contradicts and contradicts >= supports:
                replay.pop()
                replay.log_probs = before
                rejected.add(token)
                return None
            return Finding(token, source, supports, contradicts)

        match = self._direct(position)
        if match and (finding := accept(match)):
            return finding
        # Deep shards of the first token are nearly the same for every token (an "attention sink"),
        # so they cannot name it. They can still confirm or refute the known template opening.
        if self.opening[:position] == replay.ids and position < len(self.opening) and self.opening[position] not in rejected:
            finding = accept((self.opening[position], "opening"))
            if finding and finding.supports:
                return finding
            if finding:
                replay.pop()
                replay.log_probs = before
        for group in self._candidate_groups(replay):
            while match := self._match(replay, group[~np.isin(group, list(rejected))]):
                if finding := accept(match):
                    return finding
        return None

    def recover(self, limit: int = 4096) -> Recovery:
        """Rebuild tokens in order. Stops at the first one the evidence cannot settle."""
        replay, findings, stopped = Replay(self.m), [], "reached the limit"
        for position in range(min(limit, self.stride // self.width)):
            # First-token shards have unusual sizes, so the known opening skips the size check.
            if position >= len(self.opening) and not self._plausible(position):
                stopped = f"no shard left at token {position} (end of conversation, or destroyed)"
                break
            finding = self._next(replay)
            if finding is None:
                stopped = f"surviving evidence cannot settle token {position}"
                break
            findings.append(finding)
        return Recovery(list(replay.ids), findings, self.m.text(replay.ids), stopped, replay)
