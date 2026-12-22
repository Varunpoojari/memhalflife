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

SmolLM2-135M-Instruct (Q4_1) on llama.cpp, CPU, float16 cache. A lab process answered one prompt,
then every copy of the text and token ids in its writable memory was zeroed before the dump.
40 conversations: 28 in which a prompt injection changed the reply, and 12 clean controls.

| Test | Result |
|---|---|
| Cache intact: tokens recovered | 40/40 conversations exact, 4,276 tokens, 0 wrong |
| Honest transcript accepted | 40/40 (12 with one final token unverified) |
| Transcript with one detail changed | 40/40 caught |
| Transcript with the injection removed | 28/28 caught |
| Shards backing the altered / true version at the first difference | 0 / 60 every time |
| Injection ranked most influential | 25/28 |
| 90% of 4 KB pages overwritten | 25/28 conversations complete, 2,903 of 3,086 tokens recovered, 0 wrong |

Raw per-conversation results are in [data/ai_forensics_validation.json](data/ai_forensics_validation.json).

At 95% of pages overwritten recovery mostly collapses. An earlier prototype of the same method
recovered about a third of the tokens there, over 10 damage patterns of one conversation.

## Limits

- **One small model and one runtime.** Larger models, other architectures, GPU memory and quantised
  caches are untested. Anything but the `llama` GGUF architecture without RoPE scaling is refused.
- **The dumps are real; the page loss is simulated**, by overwriting random pages with other pages
  from the same dump. Real reuse is not uniform, so treat 90% as a stress test, not a half-life.
- **A narrow test set:** 3 system prompts, 4 short texts, 4 injection styles and 3 target phrases.
  Matching thresholds were tuned on one of these conversations.
- It needs the exact model file, a known template opening, and contiguous process memory. A
  physical RAM image has to be reduced to the process first.
- Influence is not intent. When a reply mostly repeats its input, an ordinary sentence can rank first.
- Recovered chats are personal data. Examine only systems you are authorised to examine.

## Defence

**Zero the KV cache when a session ends**, not only the text. That defeats this method completely.

## Related work

- [Shadow in the Cache](https://arxiv.org/abs/2508.09442) shows that intact KV caches can be inverted to prompts.
- [ORISA](https://cyfi.ece.gatech.edu/publications/xu2026recovering.pdf) recovers local LLM chats from
  memory images using the runtime's own structures and token buffer.

What this adds is using the layers as redundant copies to survive heavy page loss, and testing a
transcript against the result. No earlier work doing this was found in a brief search, which is
not a systematic review.
