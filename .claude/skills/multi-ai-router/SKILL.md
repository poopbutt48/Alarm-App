---
name: multi-ai-router
description: Delegate self-contained subtasks (drafting code, tests, docs, reviews, second opinions) to the user's other AI providers, picking the cheapest model strong enough for the task and falling back automatically when one runs out of free credits or hits a rate limit. Use when the user wants to stretch credits across multiple AIs, or says "use the other AIs", "route this", or "save my Claude credits".
---

# multi-ai-router

`route.py` (next to this file) sends a prompt to one of the user's configured providers and
handles quota failures. **You (Claude) stay the orchestrator**: you judge difficulty, decide
what to delegate, write the prompt, and review what comes back before using it.

## Setup (once per machine)
1. `mkdir -p ~/.config/multi-ai-router && cp providers.example.json ~/.config/multi-ai-router/providers.json`
2. User fills in model IDs (look up current IDs in each provider's docs; do not guess), sets
   `quality` 1-5 per model from their own experience, sets `"enabled": true`, and exports each
   provider's API key as the env var named in `api_key_env`. Keys are never stored in the file.
3. Verify: `python3 route.py status` then `python3 route.py plan -d 3`.

If `providers.json` is missing, tell the user the setup steps above rather than guessing config.

## When to delegate
Good: boilerplate, unit tests, docstrings/docs, regex/SQL one-offs, code explanation,
format conversions, a second-opinion review of a pasted diff.
Keep for yourself: anything needing repo access, tools, multi-file edits, or running code.
External models see **only the text you send**; include the code they need, nothing more.

## Difficulty rubric (the `-d` flag)
- 1 trivial: rename, format, simple lookup
- 2 easy: small function, docstring, simple test
- 3 moderate: multi-function feature, non-trivial debugging of pasted code
- 4 hard: tricky algorithms, concurrency, subtle bugs, design review
- 5 hardest: anything where a wrong answer is costly and you cannot cheaply verify it

The router tries the **weakest model whose `quality` >= difficulty first**, saving strong models
for hard work, then stronger ones. If everything sufficient is exhausted it falls back to the
strongest weaker model and prints a WARNING (use `--strict` to refuse instead). Quality scores
are the user's judgement, not benchmark results.

## Usage
```
python3 route.py ask -d 2 "Write a pytest for this function: ..."
python3 route.py ask -d 4 --file task.md --system "You are a careful reviewer" --json
python3 route.py plan -d 3        # show try-order, no network call
python3 route.py status           # keys, cooldowns, today's usage
python3 route.py reset [provider/model]
```
Output goes to stdout; which model answered goes to stderr (`--json` includes it plus failed
attempts). On 429/quota/credit errors the model is put on cooldown (Retry-After if given,
else ~5 min for rate limits, ~6 h for quota/credit errors) and the next candidate is tried. Bad
keys or model IDs get a 24 h cooldown and show up in `failed_attempts`: tell the user.

## Rules
- **Privacy:** before the first delegation in a session, tell the user which provider(s) will
  receive their code. Free tiers can have different data-retention/training terms; the user
  should check each provider's current terms. Never send secrets, keys, or `.env` contents.
- **Verify outputs.** Treat returned code as untrusted: read it, and run/test it before
  applying. Be extra skeptical when meta shows `weaker_than_requested: true`.
- **Report honestly:** say which model answered, and if fallbacks happened or all providers
  failed. Do not claim a model's capability you have not observed.
- Don't loop on failure: if `ask` reports all candidates failed, do the task yourself or tell
  the user, rather than retrying repeatedly.

## Alternative: OmniRoute
If the user runs an OmniRoute gateway, it does quota-aware routing/fallback server-side
(strategies such as `fill-first`, `headroom`, `reset-aware`; see the `omniroute-skills`
plugin). Point a provider entry's `base_url` at its `/v1` endpoint to use it through this
script, or use OmniRoute directly instead of this skill.
