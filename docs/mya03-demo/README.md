# CETI / Mya-03 — AIML & multi-layer memory demo

**Live demo:** https://ceti.darknet.ca/mya03/
**Project:** https://github.com/virtuehearts/ceti-node

An interactive terminal that shows how CETI answers — not with a single model
call, but by walking a ladder of memory layers. Instant pattern matches first,
then facts, then a near match, then session memory, then a local model running
in your browser. No account, no server, nothing leaves your device until you
choose the cloud.

Open `index.html` and type. That is the whole install.

Booting loads the local model (Qwen3.5-0.8B, ~545 MB on first use) in the
background and opens Chat first, with Mya's introduction. The AIML tab holds
the node memory — the AIML archive. Every archive entry has a
**Try in chat** button that asks it in the terminal, and a **Graph** button
that opens the memory graph centred on it. Once the model loads, the
MYA // ROUTING panel updates too: KNOWLEDGE reads "100 AIML files +
Qwen3.5-0.8B". If the model cannot load (WebGPU/WASM unavailable, or offline),
the demo keeps working on AIML alone and says so.

![The node memory interface: the AIML cassette archive](demo-memory.png)

## Memory graph

Every AIML pattern and fact is a node. Lines join memories that share words,
a file, or a subject — including the exchanges you just had in Chat, which
join the graph as session nodes. Click any node to walk the graph, or open it
from a chat answer's **Graph** button and from any archive entry. The focus
line names the memory, its cassette, and how many memories it links to.

![The memory graph, centred on HELLO](demo-graph.png)

**3D view.** The graph has a 3D toggle: the same memories in depth, drag to
spin, scroll to zoom, click a node to centre it. Purple nodes are simulated
remote peers — PEER-7 and PEER-12 — holding copies of the three shareable
blocks (usenet, countries, seed). Clicking a remote copy centres the graph on
the local memory it mirrors.

![The memory graph in 3D, with simulated remote peers](demo-graph-3d.png)

![Mya Terminal answering "Capital of Canada" from the AIML fact layer](demo-answer.png)

## Try it

| Type this | What answers | Layer |
|---|---|---|
| `Capital of Canada` | Ottawa — from the countries fact module | AIML fact |
| `What is Usenet` | From the archive, with its source cassette named | AIML pattern |
| `Hello` / `What can you do` | Hand-written seed replies | AIML pattern |
| `Who is Khan` | The persona, in Khan's own register | AIML pattern |
| `Tell me about the Loebner Prize` | Loebner Prize history, matched on shared words | AIML near match |
| `Capitol of USA?` | Washington, D.C. — "capitol" reads as "capital", USA as United States | AIML fact |
| Anything with no match | "No AIML match. Select Load 0.8B…" | Falls through to the local model |

Every archive answer names the cassette file it came from, so you can open
`brain/cassettes/` and read the exact XML that produced it. There is no hidden
prompt and no hidden retrieval — the memory is the file. It also shows a
confidence factor: 1.00 for an exact pattern or a fact, the word-overlap score
for a near match. Answers from the local model carry no score — they are
labelled with the model instead, so you can tell at a glance what came from
memory and what the model made up.

## The ladder, in order

1. **AIML exact pattern** — `retrieveCassette()` normalises the question and
   looks it up. A hit answers instantly, with zero model tokens.
2. **AIML fact** — "capital of X" / "X capital" phrasing hits the
   195-country fact module: capital, currency, region, languages, ISO codes.
3. **AIML near match** — token-overlap (Dice) score of 0.88 or better, with a
   0.09 margin over the runner-up. Below that it is a miss, not a guess.
4. **Project guide** — questions about CETI itself get a short guide reply
   with a link into the repo README.
5. **Session memory** — the last two exchanges are kept as context, so a
   follow-up question is answered in light of the one before it.
6. **Local model** — `Load 0.8B` runs Qwen3.5-0.8B in the browser
   (WebGPU preferred, WASM CPU fallback, ~545 MB on first use). The model only
   wakes when every layer above it missed.
7. **Signed receipts** — boot, retrieval and node jobs write browser-local
   receipts (SHA-256 + ECDSA P-256) you can verify and export. The demo's
   ledger is the browser stand-in for CETI's `regula_core`, which signs with
   secp256k1.

The point of the ladder: the cheap, inspectable layers answer first. The model
is the last resort, not the first. See [MEMORY-LADDER.md](MEMORY-LADDER.md)
for the full picture, including the layers that only run in the Hub.

## What is inside

- `index.html` — the whole demo, self-contained (1.8 MB: fonts, model/TTS
  workers and the archive embedded). Works from `file://` or any static host.
- `brain/seed.aiml` — 15 hand-curated starter categories. Read-only; the
  classifier never writes here.
- `brain/learned.aiml` — starts empty. In the real brain this is where the
  relevance classifier promotes good answers, so next time is instant.
- `brain/cassettes/` — 32 topic cassettes: BBS history, modems, FidoNet,
  phreaking, the demoscene, Commodore, Usenet, gopher, 2600, Phrack…
- `brain/cassettes/geography/countries.aiml` — 195 countries (193 UN members +
  2 observers), 1,695 facts. 30 entries individually verified; the rest
  dataset-derived with population omitted rather than invented.

- `brain/demo/` — 65 AI-history demo cassettes: early AI and chatbots
  (ELIZA, ALICE and AIML, the Loebner Prize), neural nets and deep learning,
  transformers and the GPT era, how AI is shaping the world, and virtual
  worlds and Bitcoin economics (Second Life, Eve Online, virtual currencies,
  Bitcoin).

Totals, counted from the files: **100 files, 464 patterns, 1,695 facts.**
Archive snapshot `770bc618` (CETI beta15) for the 35 original files, plus
the 65 demo cassettes in `brain/demo/`.

## Voice and peers

- **Voice Lab** — Mya-03 speaks through PocketTTS in the browser, or through
  the local CETI bridge at `127.0.0.1:8000` if you run the node. "Play CETI
  intro" uses a bundled recording; "Generate speech" synthesises new audio
  on your device.
- **Node simulator** — run a request through discovery, peer policy, local
  retrieval, signing and return, against a simulated peer. Peer traffic never
  leaves the browser.
- **Share a block, peer to peer** — pick one AIML file (three choices) and
  send it to the simulated peer as a signed REGULA_CORE block: package, hash
  (SHA-256 of the real file bytes), sign, send, then the peer re-hashes the
  bytes, checks the signature and the chain link, and stores it. Unknown
  peers are refused at the send step, an offline link holds the block, and
  every delivered block lands as a signed receipt in the Ledger, where
  Verify re-checks the whole chain. The browser signs with its own session
  key (ECDSA P-256); the real `regula_core` signs with secp256k1.

![A block shared peer to peer: usenet.aiml hashed, signed, sent, and verified by the peer](demo-block-share.png)

## Run it locally

```sh
python3 -m http.server 8001
# open http://127.0.0.1:8001/
```

Or just double-click `index.html`.

## How learning works (the real brain)

In the full CETI node the same ladder runs with more layers — Python for math,
WordNet/Moby for words, vector memory for past answers — and a relevance
classifier promotes answers worth keeping into `learned.aiml`, Alice-style.
Promotion is gated: a real similarity match (floor 0.5), never a failed or
volatile answer, never builder/tool traffic, and a poisoned row is deleted
together with its learned pattern. See
[MEMORY-LADDER.md](MEMORY-LADDER.md).

CETI keeps personality and persona in local memory. Someone else's model
influencing your personality is the problem; a node that remembers on your own
iron is the answer.

— Darknet.ca Labs · email admin@darknet.ca to join
