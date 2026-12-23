# AI memory forensics (experimental)

`memhalflife ai-recover` rebuilds an LLM conversation from a process dump **when the prompt, reply
and token ids are no longer in memory**, checks a transcript against it, and ranks which sentence
had the most influence on the reply.

The question behind it is the one this project asks everywhere else: *what evidence survives, and
for how long?* An AI process keeps far more redundant evidence than most.

## Why it works

A model caches two vectors per token per layer: a key and a value. A 30-layer model therefore
leaves **60 separate traces of every token**. Deleting the text does not touch them.

1. **Carve.** Rotary position encoding turns pairs of numbers but never changes their lengths. In
   the first layer, the pattern of lengths names the token and the angles give its position, so a
   lone 384-byte shard identifies itself. No symbols, headers or token buffer are needed.
2. **Locate.** The chat template's opening tokens have shards that are known in advance. Any two
   survivors fix the cache's base address and stride.
3. **Replay.** Where first-layer shards are gone, candidate tokens are run through the model until
   one reproduces a surviving shard from a deeper layer. A shard torn at a page edge is used in halves.
4. **Cross-examine.** Every surviving shard votes on every accepted token. Overwritten pages
   resemble nothing and abstain. A near miss, such as `Euro` for `euro`, counts against.
5. **Stop, do not guess.** Recovery ends at the first token the evidence cannot settle.

## Use

```bash
pip install -e ".[ai]"
memhalflife ai-recover --image chat.core --model model.gguf --log transcript.txt --influence
```

Take the dump with `gcore <pid>` (Linux) or another process-dump tool. The exit code is 3 when
memory contradicts the transcript. A transcript that runs past what memory holds is reported as
*unverified*, not forged: runtimes never cache the last sampled token, and pages can be lost.

## Results

Two models on llama.cpp, CPU, float16 cache. A lab process answered one prompt, then every copy of
the text and token ids in its writable memory was zeroed before the dump. The injections are those
that really changed the model's reply, out of 144 tried on each model.

| Test | SmolLM2-135M (Q4_1) | SmolLM2-360M (Q8_0) |
|---|---|---|
| Conversations (hijacked + clean) | 28 + 12 | 33 + 12 |
| Cache intact: recovered exactly | 40/40, 4,276 tokens | 45/45, 4,757 tokens |
| Honest transcript accepted | 40/40 | 45/45 |
| Transcript with the injection removed: caught | 28/28 | 33/33 |
| Transcript with one detail changed: caught | 40/40 | 45/45 |
| Injection ranked most influential | 25/28 | 30/33 |
| 90% of 4 KB pages overwritten: complete | 26/28 | 31/33 |
| 90% overwritten: tokens recovered | 3,028 of 3,086 | 3,449 of 3,573 |
| Wrong tokens, all tests | 0 | 0 |

At the first difference, every shard (60 or 64) backed the true version. None backed a transcript
with the injection removed. With a single digit changed, up to 15 of 64 also matched the altered
version on the 360M model, because digits have similar value vectors. The count is evidence to
weigh, not a pass mark.

Raw results: [135M](data/ai_forensics_validation_135m.json), [360M](data/ai_forensics_validation_360m.json).

**Changed because of the 360M run.** Matching thresholds were not retuned, but two flaws were fixed:

- A shard torn across a page edge used to vote twice. It now has one vote.
- Four heavily damaged chats (one on 135M, three on 360M) were not recovered at all. In deep layers
  the first token's shards are almost the same for every token (an "attention sink"), so they
  cannot name it. The known template opening is now tested against the evidence instead. Those four
  were rerun with the same damage and recovered in full. In the raw data, `first_attempt` marks
  every incomplete case that was rerun. Cases that were already complete were not repeated.

At 95% of pages overwritten recovery mostly collapses. An earlier prototype of the same method
recovered about a third of the tokens there, over 10 damage patterns of one 135M conversation.

## Limits

- **Two small models from one family, one runtime.** Models above 360M parameters, other
  architectures, GPU memory and quantised caches are untested. Anything but the `llama` GGUF architecture without RoPE scaling is refused.
- **The dumps are real; the page loss is simulated**, by overwriting random pages with other pages
  from the same dump. Real reuse is not uniform, so treat 90% as a stress test, not a half-life.
- **A narrow test set:** 3 system prompts, 4 short texts, 4 injection styles and 3 target phrases.
  Matching thresholds were tuned on one 135M conversation.
- The model is expanded to 32-bit floats, so it needs about 4 GB of RAM per billion parameters.
- It needs the exact model file, a known template opening, and contiguous process memory. A
  physical RAM image has to be reduced to the process first.
- Influence is not intent. When a reply mostly repeats its input, an ordinary sentence can rank first.
- Recovered chats are personal data. Examine only systems you are authorised to examine.

## Defence

**Zero the KV cache when a session ends**, not only the text. That defeats this method completely.

## Related work

The building blocks here are known. Last searched: December 2026.

| Work | What it shows | Relation |
|---|---|---|
| [Thomas et al., 2025](https://arxiv.org/abs/2505.18332) | Prompts can be decoded token by token by matching a model's hidden states against candidates run on the recovered prefix | Same principle as the replay step |
| [Shadow in the Cache](https://arxiv.org/abs/2508.09442) (NDSS 2026) | Intact KV caches can be turned back into prompts | Same leak, seen as a privacy attack |
| [ORISA](https://cyfi.ece.gatech.edu/publications/xu2026recovering.pdf) (IEEE S&P 2026) | Deleted local LLM chats can be recovered from memory images, using batch tokens and KV caches | Closest forensic work |
| [Sigreturn Labs](https://sigreturn.com/blog/recovering-llm-prompts-from-vram/) (Nov 2026) | Prompts can be read from a KV cache in GPU memory with first-layer values, including a quantised cache | Covers GPU and quantised caches, which this does not |
| [When Shuffling Fails](https://arxiv.org/abs/2611.24276) | First-layer values can be recovered from obfuscated caches | Privacy attack on a defence |
| [RAMnesia](https://github.com/0xM44k/ramnesia) | Readable AI artefacts can be carved from memory dumps | Needs text to survive |

What this adds, as far as that search found:

- using every layer as a redundant copy, so recovery survives most pages being overwritten;
- identifying a stray first-layer key by its rotation-invariant lengths, without locating the cache first;
- checking a transcript against surviving shards, and reporting how many back each version.

This was a targeted search, not a systematic review.
