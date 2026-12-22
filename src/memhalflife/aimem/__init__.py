"""AI-process memory forensics: recover an LLM conversation from its KV cache.

The attention cache keeps two numeric vectors ("shards") per token per layer. Deleting the
prompt text does not delete them, so they work as redundant evidence of what a model was told.
See docs/AI_FORENSICS.md for the method, results and limits.
"""
