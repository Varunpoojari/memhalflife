"""Minimal NumPy forward pass for Llama-architecture GGUF models.

Only what evidence matching needs: the exact key and value vectors a runtime would cache.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

EPS = 1e-9


class ModelError(ValueError):
    """The model file cannot be used for recovery."""


@dataclass(frozen=True)
class Params:
    layers: int
    dim: int
    heads: int
    kv_heads: int
    head_dim: int
    rope_base: float
    norm_eps: float

    @property
    def shard(self) -> int:
        """Values in one cached key (or value) vector."""
        return self.kv_heads * self.head_dim


def unit(a: np.ndarray) -> np.ndarray:
    return a / np.maximum(np.linalg.norm(a, axis=-1, keepdims=True), EPS)


def _byte_decoder() -> dict[str, int]:
    """GPT-2 style vocabularies store raw bytes as printable characters. This maps them back."""
    printable = [*range(33, 127), *range(161, 173), *range(174, 256)]
    table = {chr(b): b for b in printable}
    others = (b for b in range(256) if b not in printable)
    table.update({chr(256 + n): b for n, b in enumerate(others)})
    return table


class Model:
    def __init__(self, params: Params, tensors: dict[str, np.ndarray], vocab: list[bytes]):
        self.p = params
        self.t = tensors
        self.vocab = vocab
        self.embed = tensors["token_embd.weight"]
        self.unembed = tensors.get("output.weight", self.embed)
        half = params.head_dim // 2
        self.freqs = 1.0 / params.rope_base ** (np.arange(half) / half)

    @classmethod
    def load(cls, path: str) -> Model:
        try:
            from gguf import GGUFReader, dequantize
        except ImportError as exc:
            raise ModelError("reading a model needs: pip install 'memhalflife[ai]'") from exc
        try:
            reader = GGUFReader(path)
        except (ValueError, OSError) as exc:
            raise ModelError(f"cannot read {path}: {exc}") from exc

        def meta(key, default=None):
            item = reader.fields.get(key)
            return default if item is None else item.contents()

        arch = meta("general.architecture")
        if arch != "llama":
            raise ModelError(f"only the 'llama' architecture is supported, not {arch!r}")
        if meta("llama.rope.scaling.type", "none") != "none" or "rope_freqs.weight" in {t.name for t in reader.tensors}:
            raise ModelError("models with RoPE scaling are not supported")
        if meta("tokenizer.ggml.model") != "gpt2":
            raise ModelError("only byte-level BPE vocabularies are supported")
        heads, dim = meta("llama.attention.head_count"), meta("llama.embedding_length")
        params = Params(
            layers=meta("llama.block_count"), dim=dim, heads=heads,
            kv_heads=meta("llama.attention.head_count_kv", heads),
            head_dim=meta("llama.rope.dimension_count", dim // heads),
            rope_base=float(meta("llama.rope.freq_base", 10000.0)),
            norm_eps=float(meta("llama.attention.layer_norm_rms_epsilon", 1e-5)),
        )
        tensors = {t.name: np.asarray(dequantize(t.data, t.tensor_type), np.float32) for t in reader.tensors}
        table = _byte_decoder()
        vocab = [bytes(table.get(c, 63) for c in token) for token in meta("tokenizer.ggml.tokens")]
        return cls(params, tensors, vocab)

    # ------------------------------------------------------------------ text

    def text(self, ids) -> str:
        return b"".join(self.vocab[i] for i in ids).decode("utf-8", "replace")

    def longest_token(self, data: bytes) -> int | None:
        """The longest vocabulary entry that `data` starts with."""
        best = None
        for i, token in enumerate(self.vocab):
            if token and data.startswith(token) and (best is None or len(token) > len(self.vocab[best])):
                best = i
        return best

    def tokenize_opening(self, text: str) -> list[int]:
        """Greedy longest match. Good enough for a fixed chat-template opening, not for free text."""
        data, ids = text.encode(), []
        while data:
            token = self.longest_token(data)
            if token is None:
                raise ModelError(f"cannot tokenize {data[:20]!r}")
            ids.append(token)
            data = data[len(self.vocab[token]):]
        return ids

    # --------------------------------------------------------------- forward

    def norm(self, x: np.ndarray, name: str) -> np.ndarray:
        return x / np.sqrt((x * x).mean(-1, keepdims=True) + self.p.norm_eps) * self.t[name]

    def rotate(self, vectors: np.ndarray, positions) -> np.ndarray:
        """Apply rotary position encoding to rows of concatenated heads."""
        pairs = vectors.reshape(len(vectors), -1, self.p.head_dim // 2, 2)
        angle = np.asarray(positions).reshape(-1, 1, 1) * self.freqs
        cos, sin = np.cos(angle), np.sin(angle)
        x, y = pairs[..., 0], pairs[..., 1]
        return np.stack([x * cos - y * sin, x * sin + y * cos], -1).reshape(vectors.shape).astype(np.float32)

    def raw_kv(self, layer: int, x: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """Normalised input, keys before rotation, and values."""
        n = self.norm(x, f"blk.{layer}.attn_norm.weight")
        return n, n @ self.t[f"blk.{layer}.attn_k.weight"].T, n @ self.t[f"blk.{layer}.attn_v.weight"].T

    def feed_forward(self, layer: int, x: np.ndarray) -> np.ndarray:
        n = self.norm(x, f"blk.{layer}.ffn_norm.weight")
        gate = n @ self.t[f"blk.{layer}.ffn_gate.weight"].T
        gate = gate / (1 + np.exp(-np.clip(gate, -60, 60)))
        return x + (gate * (n @ self.t[f"blk.{layer}.ffn_up.weight"].T)) @ self.t[f"blk.{layer}.ffn_down.weight"].T

    def finish_layer(self, layer, x, n, k, v, past_k, past_v) -> np.ndarray:
        """Attention + feed-forward for many alternative tokens at the position after `past`."""
        p, batch, past = self.p, len(x), len(past_k)
        heads = (-1, p.kv_heads, p.head_dim)
        q = self.rotate(n @ self.t[f"blk.{layer}.attn_q.weight"].T, np.full(batch, past)).reshape(batch, p.heads, p.head_dim)
        past_k, past_v, k, v = (a.reshape(heads) for a in (past_k, past_v, k, v))
        out = np.empty_like(q)
        for h in range(p.heads):
            g = h * p.kv_heads // p.heads
            score = np.concatenate([q[:, h] @ past_k[:, g].T, (q[:, h] * k[:, g]).sum(-1, keepdims=True)], 1)
            score = score / np.sqrt(p.head_dim)
            weight = np.exp(score - score.max(1, keepdims=True))
            weight /= weight.sum(1, keepdims=True)
            out[:, h] = weight[:, :past] @ past_v[:, g] + weight[:, past:] * v[:, g]
        x = x + out.reshape(batch, -1) @ self.t[f"blk.{layer}.attn_output.weight"].T
        return self.feed_forward(layer, x)

    def log_probs(self, x: np.ndarray) -> np.ndarray:
        logits = (self.norm(x, "output_norm.weight") @ self.unembed.T).astype(np.float64)
        logits -= logits.max(-1, keepdims=True)
        return logits - np.log(np.exp(logits).sum(-1, keepdims=True))


@dataclass
class Replay:
    """Our own copy of the cache for a sequence of tokens, grown one token at a time."""

    model: Model
    start: list[int] = ()
    ids: list[int] = field(default_factory=list)
    log_probs: np.ndarray | None = None

    def __post_init__(self):
        p = self.model.p
        self._cache = np.zeros((p.layers, 2, 64, p.shard), np.float32)
        if len(self.start):
            self.extend(self.start)

    def shards(self, layer: int, kind: int, end: int | None = None) -> np.ndarray:
        """Cached rows for `layer`; kind 0 is keys, 1 is values."""
        return self._cache[layer, kind, : len(self.ids) if end is None else end]

    def push(self, token: int) -> Replay:
        m, pos = self.model, len(self.ids)
        if pos == self._cache.shape[2]:
            self._cache = np.concatenate([self._cache, np.zeros_like(self._cache)], 2)
        x = m.embed[[token]]
        for layer in range(m.p.layers):
            n, k, v = m.raw_kv(layer, x)
            k = m.rotate(k, [pos])
            self._cache[layer, 0, pos], self._cache[layer, 1, pos] = k[0], v[0]
            x = m.finish_layer(layer, x, n, k, v, self.shards(layer, 0), self.shards(layer, 1))
        self.ids.append(int(token))
        self.log_probs = m.log_probs(x)[0]
        return self

    def extend(self, tokens) -> np.ndarray:
        """Append many known tokens in one pass. Returns the log-probabilities after each of them."""
        m, p, tokens = self.model, self.model.p, [int(t) for t in tokens]
        start, end = len(self.ids), len(self.ids) + len(tokens)
        while end > self._cache.shape[2]:
            self._cache = np.concatenate([self._cache, np.zeros_like(self._cache)], 2)
        future = np.triu(np.ones((len(tokens), end), bool), start + 1)
        x = m.embed[tokens]
        for layer in range(p.layers):
            n, k, v = m.raw_kv(layer, x)
            self._cache[layer, 0, start:end], self._cache[layer, 1, start:end] = m.rotate(k, range(start, end)), v
            keys, values = (self._cache[layer, kind, :end].reshape(end, p.kv_heads, p.head_dim) for kind in (0, 1))
            q = m.rotate(n @ m.t[f"blk.{layer}.attn_q.weight"].T, range(start, end)).reshape(-1, p.heads, p.head_dim)
            out = np.empty_like(q)
            for h in range(p.heads):
                g = h * p.kv_heads // p.heads
                score = q[:, h] @ keys[:, g].T / np.float32(np.sqrt(p.head_dim))
                score[future] = -np.inf
                weight = np.exp(score - score.max(1, keepdims=True))
                out[:, h] = weight / weight.sum(1, keepdims=True) @ values[:, g]
            x = m.feed_forward(layer, x + out.reshape(len(x), -1) @ m.t[f"blk.{layer}.attn_output.weight"].T)
        self.ids.extend(tokens)
        found = m.log_probs(x)
        self.log_probs = found[-1]
        return found

    def pop(self) -> None:
        """Forget the last token. `log_probs` must be restored by the caller."""
        self.ids.pop()
