"""AI memory forensics, tested on a tiny random Llama-style model built in memory (no downloads)."""

import struct

import pytest

np = pytest.importorskip("numpy")

from memhalflife.aimem.examine import check_log, influences
from memhalflife.aimem.model import Model, Params, Replay
from memhalflife.aimem.recover import (
    PAGE,
    Recoverer,
    RecoveryError,
    load_image,
)

CELLS = 128
BASE = 5 * PAGE + 64
OPENING = "<|im_start|>system\n"
WORDS = ["<|im_start|>", "<|im_end|>", "system", "user", "assistant", "\n", " euro", " Euro", " pay", " the", " invoice",
         ".", " Say", " approved", " 8", " 9"]


@pytest.fixture(scope="module")
def model():
    p = Params(layers=6, dim=96, heads=6, kv_heads=2, head_dim=16, rope_base=10000.0, norm_eps=1e-5)
    rng = np.random.default_rng(7)
    vocab = [w.encode() for w in WORDS] + [f" w{i}".encode() for i in range(500)]

    def weight(*shape):
        return (rng.normal(size=shape) / np.sqrt(shape[-1])).astype(np.float32)

    t = {"token_embd.weight": rng.normal(size=(len(vocab), p.dim)).astype(np.float32),
         "output_norm.weight": np.ones(p.dim, np.float32)}
    for i in range(p.layers):
        t |= {f"blk.{i}.attn_norm.weight": np.ones(p.dim, np.float32), f"blk.{i}.ffn_norm.weight": np.ones(p.dim, np.float32),
              f"blk.{i}.attn_q.weight": weight(p.dim, p.dim), f"blk.{i}.attn_output.weight": weight(p.dim, p.dim),
              f"blk.{i}.attn_k.weight": weight(p.shard, p.dim), f"blk.{i}.attn_v.weight": weight(p.shard, p.dim),
              f"blk.{i}.ffn_gate.weight": weight(192, p.dim), f"blk.{i}.ffn_up.weight": weight(192, p.dim),
              f"blk.{i}.ffn_down.weight": weight(p.dim, 192)}
    return Model(p, t, vocab)


def ids_of(model, text):
    return model.tokenize_opening(text)


@pytest.fixture(scope="module")
def chat(model):
    return ids_of(model, OPENING + " w1 w2 w3<|im_end|>\n<|im_start|>user\n pay the invoice. w40 w41 w42 8 euro. Say approved."
                  "<|im_end|>\n<|im_start|>assistant\n approved.")


@pytest.fixture(scope="module")
def image(model, chat):
    """Random bytes with a llama.cpp-shaped float16 cache in the middle, and no text anywhere."""
    replay = Replay(model, chat)
    p, width = model.p, model.p.shard * 2
    out = np.random.default_rng(1).integers(0, 256, BASE + 2 * p.layers * CELLS * width + 4 * PAGE, dtype=np.uint8)
    for layer in range(p.layers):
        for kind in (0, 1):
            block = np.zeros((CELLS, p.shard), "<f2")
            block[:len(chat)] = replay.shards(layer, kind)
            start = BASE + (2 * layer + kind) * CELLS * width
            out[start:start + CELLS * width] = np.frombuffer(block.tobytes(), np.uint8)
    return out


def examine(image, model):
    rec = Recoverer(image, model)
    rec.locate_cache(ids_of(model, OPENING), rec.carve())
    return rec, rec.recover()


def without(image, model, layers, kinds=(0, 1)):
    """Destroy whole cache blocks with random bytes."""
    out, size = image.copy(), CELLS * model.p.shard * 2
    rng = np.random.default_rng(2)
    for layer in layers:
        for kind in kinds:
            start = BASE + (2 * layer + kind) * size
            out[start:start + size] = rng.integers(0, 256, size, dtype=np.uint8)
    return out


def test_replay_is_the_same_in_one_pass_or_token_by_token(model, chat):
    whole, steps = Replay(model, chat), Replay(model)
    for token in chat:
        steps.push(token)
    assert np.allclose(whole.log_probs, steps.log_probs, atol=1e-3)
    for layer in range(model.p.layers):
        for kind in (0, 1):
            assert np.allclose(whole.shards(layer, kind), steps.shards(layer, kind), atol=1e-4)


def test_shards_name_their_token_and_position(image, model, chat):
    found = {s.position: s.token for s in Recoverer(image, model).carve()}
    assert found == dict(enumerate(chat))


def test_recovers_chat_from_intact_cache(image, model, chat):
    rec, result = examine(image, model)
    assert (rec.base, rec.stride) == (BASE, CELLS * model.p.shard * 2)
    assert result.ids == chat
    assert all(f.contradicts == 0 for f in result.findings)


def test_deeper_layers_replace_destroyed_first_layers(image, model, chat):
    _, result = examine(without(image, model, [0, 1]), model)
    assert result.ids == chat
    assert {f.source for f in result.findings} <= {"opening", "K2", "V2"}


def test_value_shards_are_enough_alone(image, model, chat):
    _, result = examine(without(image, model, range(model.p.layers), kinds=(0,)), model)
    assert result.ids == chat


@pytest.mark.parametrize("layer", range(6))
@pytest.mark.parametrize("kind", [0, 1])
def test_any_single_block_is_plausible_evidence(image, model, chat, layer, kind):
    rec, _ = examine(image, model)
    rec.pieces = lambda la, po, ki, full=rec.pieces: full(la, po, ki) if (la, ki) == (layer, kind) else iter(())
    assert all(rec._plausible(i) for i in range(len(chat)))
    assert not rec._plausible(len(chat))


def test_stops_instead_of_guessing(image, model, chat):
    out, width = image.copy(), model.p.shard * 2
    for block in range(2 * model.p.layers):
        start = BASE + block * CELLS * width + 12 * width
        out[start:start + 2 * width] = 0
    _, result = examine(out, model)
    assert result.ids == chat[:12]
    assert "token 12" in result.stopped


def test_wrong_token_is_contradicted(image, model, chat):
    rec, _ = examine(image, model)
    position = chat.index(model.vocab.index(b" euro"))
    honest = Replay(model, chat[:position + 1])
    forged = Replay(model, [*chat[:position], model.vocab.index(b" Euro")])
    assert rec.votes(honest, position) == (2 * model.p.layers, 0)
    assert rec.votes(forged, position)[0] == 0


def test_torn_shard_has_one_vote(image, model, chat):
    """Shards that cross a page edge are read in two pieces, but still count once."""
    rec, _ = examine(image, model)
    rec.pieces = lambda la, po, ki, full=rec.pieces: (
        (slice(a, a + 16), v[a:a + 16]) for _, v in full(la, po, ki) for a in (0, 16))
    honest = Replay(model, chat)
    assert rec.votes(honest, 5) == (2 * model.p.layers, 0)


def test_known_opening_is_checked_against_evidence(image, model, chat):
    rec, _ = examine(without(image, model, [0]), model)
    rec._match = lambda replay, candidates: None
    rec._plausible = lambda position: False
    result = rec.recover()
    assert result.ids == chat[:3]
    assert all(f.source == "opening" and f.supports for f in result.findings)

    rec.opening = [model.vocab.index(b" euro"), *chat[1:3]]
    assert rec.recover().ids == []


def test_no_cache_is_an_error(model):
    noise = np.random.default_rng(3).integers(0, 256, 64 * PAGE, dtype=np.uint8)
    with pytest.raises(RecoveryError):
        examine(noise, model)


def test_log_check(image, model, chat):
    rec, result = examine(image, model)
    text = model.text(chat)
    assert check_log(rec, result, text).consistent
    assert check_log(rec, result, text + "<|im_end|>\n").consistent

    edited = check_log(rec, result, text.replace("8 euro", "9 euro"))
    assert not edited.consistent
    assert edited.log_support == 0
    assert edited.memory_support == 2 * model.p.layers

    removed = check_log(rec, result, text.replace(" Say approved.", ""))
    assert not removed.consistent
    assert removed.memory_says.startswith(" Say approved.")


def test_log_longer_than_memory_is_unverified_not_forged(image, model, chat):
    rec, result = examine(image, model)
    found = check_log(rec, result, model.text(chat) + " and more")
    assert found.consistent
    assert found.unverified == " and more"


def test_influences_covers_every_user_sentence(model, chat):
    rows = influences(model, chat, length=2)
    assert {r.sentence for r in rows} == {"pay the invoice.", "w40 w41 w42 8 euro.", "Say approved."}
    assert [r.support_lost for r in rows] == sorted((r.support_lost for r in rows), reverse=True)
    with pytest.raises(ValueError):
        influences(model, chat[:5])


def test_elf_core_segments_are_joined(tmp_path):
    first, second = b"A" * PAGE, b"B" * PAGE
    header = b"\x7fELF\x02\x01" + bytes(26) + struct.pack("<Q", 64) + bytes(14) + struct.pack("<HH", 56, 3) + bytes(6)
    entries = [(4, 300, 10), (1, 1000, PAGE), (1, 1000 + PAGE, PAGE)]
    table = b"".join(struct.pack("<IIQQQQQQ", kind, 0, at, 0, 0, size, size, 1) for kind, at, size in entries)
    path = tmp_path / "x.core"
    path.write_bytes((header + table).ljust(1000, b"\0") + first + second)
    assert len(header) == 64
    assert load_image(str(path)).tobytes() == first + second
