# Multi-layer memory: how CETI answers

CETI does not ask a model a question and hope. It walks a ladder of memory
layers, cheapest and most inspectable first, and only wakes a model when every
layer above it missed. This file describes the ladder — what the browser demo
shows, and what the full Hub adds.

## The demo ladder (runs in `index.html`)

These are the layers in the code of this demo (`routeChat` /
`retrieveCassette`), in the order they are tried:

| # | Layer | How it works | Cost |
|---|---|---|---|
| 1 | AIML exact pattern | Question normalised, exact lookup in 464 patterns across 100 files | 0 model tokens, instant |
| 2 | AIML fact | "capital of X" phrasing → 195-country fact module (1,695 facts) | 0 model tokens, instant |
| 3 | AIML near match | Token-overlap Dice score ≥ 0.88, with ≥ 0.09 margin over second-best; below that, a miss | 0 model tokens |
| 4 | Project guide | Questions about CETI itself → short guide reply + README link | 0 model tokens |
| 5 | Session memory | Last two exchanges kept as context (`remember()`); a follow-up is read in light of the one before | 0 model tokens |
| 6 | Local model | Qwen3.5-0.8B in-browser (WebGPU / WASM, ~545 MB first load), only on a full miss | One local call |
| 7 | Signed receipts | Boot / retrieval / node jobs write SHA-256 + ECDSA P-256 receipts, verifiable and exportable in the browser | — |

Every archive answer names the cassette file it came from. Open
`brain/cassettes/<file>.aiml` and you are reading the memory that answered —
plain XML, git-versionable, human-editable. Nothing about the answer is
hidden in weights.

**Memory graph.** The AIML tab draws all 464 patterns and 1,695 facts as
nodes, linked by shared words, shared files, and shared subjects, with the
last two chat exchanges joined in as session nodes. It is a picture of the
same ladder: the memories are not a flat list, they are a web, and a click
walks it.

## The full CETI ladder (runs in the Hub)

The node on your own machine runs the same ladder with more layers, in this
order:

| Tier | Layer | Notes |
|---|---|---|
| 0 | Math | Always Python, never the LLM. Catches math queries; it does not police numbers a model freelances inside prose. |
| 1 | Facts | Exact fact store, checked before fuzzy memory. |
| 2 | AIML | Exact pattern match — the layer this demo showcases. |
| 3 | Lexicon | Open English WordNet 2025 primary, Moby thesaurus fallback. |
| 4 | Vector memory | Past answers stored as two nodes (question + answer), deduplicated on the exact question, with provenance (source, model, tier). Cloud-suggested misses are never stored. |
| 5 | Local model, all-layers-reason | Every tier's hits become context and the local model constructs the answer from all of them. No bare fact verbatim. Model down → best direct hit. |
| 5b | Grounded "I don't know" | When the grounded call refuses, the model may answer from its own knowledge — labelled `local-model-ungrounded`, never written to vector memory. |

The demo is the AIML / fact / session / local-model slice of that ladder,
running entirely in the browser so anyone can try it without installing the
node.

## Learning: how answers get promoted

A good answer should be instant next time. In the real brain a relevance
classifier decides whether an answer is worth keeping and promotes it into
`learned.aiml` — the Alice-style loop:

- **Seed is read-only.** `brain/seed.aiml` is hand-curated; the classifier
  writes to `learned.aiml`, never to seed.
- **Gate on a real match.** Promotion requires a similarity score of at
  least 0.5. Below the floor it is no match, and the question falls through
  to the next tier instead of serving the nearest row.
- **Never promote failure.** A permission refusal, an error message, or any
  answer built on a failed tool call is never promoted. Volatile results
  (listings, transient state) stay in the session only.
- **Builder traffic stays out.** The brain is called with learning off for
  code builds and tool-driven work. Only a durable fact the user taught, or
  a verified answer the user confirmed, gets promoted.
- **Poison is removed in pairs.** A poisoned memory row is deleted together
  with its learned pattern — deleting one leaves the other serving the same
  bad answer. The fix is proven by re-asking the poisoned question (correct
  answer or honest refusal) and an unrelated question (no leak).

`learned.aiml` ships empty in this demo. That is the point: it is the file
that fills up as the node learns.

## Why layers instead of one big model

- **Inspectable.** A wrong answer can be traced to a file, a line, a pattern
  — and fixed by editing that file. A wrong weight cannot.
- **Cheap.** Most questions are answered before any model runs. Serving is
  retrieval; the model is a background compiler.
- **Yours.** The memory lives on your iron, in files you own, signed by your
  node's key. Personality lives in local memory, not in someone else's model.
- **Honest about misses.** A miss becomes a curiosity task or a local-model
  call — never a confabulated answer presented as a fact. And when the model
  does answer from its own knowledge, the answer says so.

## Files

- `brain/seed.aiml` — 15 starter categories, read-only.
- `brain/learned.aiml` — promotion target, ships empty.
- `brain/cassettes/*.aiml` — 32 topic cassettes, 293 patterns.
- `brain/cassettes/geography/countries.aiml` — 195 countries, 1,695 facts
  (capital, currency, currency code, region, languages, ISO alpha-2/3;
  population on the 30 individually verified entries only).
