# CETI family branding — shared template

The shared wording for all five family repos (ceti-node, jero-terminal,
StoryBlocks, ceti-homelab, Mya04). Jero's directive 2026-12-16: brand
the family consistently as "the CETI family of experiments," a
proof-of-work section in every family-branded repo, the same artwork
and interface screenshots throughout. The ceti-node finisher applies
this text to ceti-node; the sibling rollout applies it to the other
four. Per repo, only the "(this repo)" marker moves.

## Artwork header (top of every README)

```html
<p align="center">
  <img src="docs/artwork/beta16_mya_banner.webp" alt="Mya at the JERO-NODE CORE terminal wall — the CETI family of experiments" width="960">
</p>
```

Credit line (in the family section caption, exactly):
"Artwork produced with a custom model via MGPU." Nothing about how
artwork was made, anywhere.

## The family section (identical in all five)

```markdown
## The CETI family of experiments

<p align="center">
  <img src="docs/artwork/ceti-family.webp" alt="Mya before the infinite mirrors at the JERO-NODE CORE — the CETI family" width="720">
</p>

<p align="center"><em>The CETI family — Mya before the infinite mirrors at the JERO-NODE CORE. Artwork produced with a custom model via MGPU.</em></p>

CETI is built by **darknet.ca labs** — the lab behind darknet.ca, running since 2002. The lab's home is **[darknet.ca](https://darknet.ca)** (and **[labs.darknet.ca](https://labs.darknet.ca)**), and CETI lives at **[ceti.darknet.ca](https://ceti.darknet.ca)** — the CETI page, the [donate page](https://ceti.darknet.ca/donate.html), and the [infrastructure page](https://ceti.darknet.ca/infrastructure).

One substrate runs through the whole family: **regula_core** — a secp256k1 node identity (`identity.dat`) and a signed, hash-chained ledger with 64-block checkpoints. The same identity and ledger format carries across every chamber below, so a story sealed in one verifies in another.

- **[ceti-node](https://github.com/virtuehearts/ceti-node)** — the sovereign local-first agent node: Hub, Mya agent, Community chain, discovery network, and the CETI code engineering console.
- **[Jero Terminal](https://github.com/virtuehearts/jero-terminal)** · [play it](https://ceti.darknet.ca/jero-terminal/) — a 14-day-locked terminal story where Mya guides Jero through five endings; every run seals on regula_core.
- **[StoryBlocks](https://github.com/virtuehearts/StoryBlocks)** · [open it](https://ceti.darknet.ca/storyblocks/) — a self-hosted story engine that seals every story block on the same signed ledger, with a branch map of your choices.
- **[ceti-homelab / plantlab](https://github.com/virtuehearts/ceti-homelab)** · [visit the greenhouse](https://ceti.darknet.ca/plantlab/) — Mission CETI: Keeping Jero's Plants Alive — a living greenhouse simulation with a visual-novel custodian and a proof-of-work page.
- **[Mya04](https://github.com/virtuehearts/Mya04)** · [try the demo](https://ceti.darknet.ca/mya04/) — the SICHI browser agent: a 1,364-pattern AIML archive with local Qwen + LoRAs, running entirely in your browser.
- **[Labs](https://labs.darknet.ca)** — the CETI family showcase: the four chambers, the artwork, and a live regula_core terminal demo.
- **[Reiki](https://reiki.darknet.ca)** — a healing-room visual novel where Mya receives a five-chapter session, sealed on regula_core; the real Toronto practice is linked from its footer.
- **[ceti.darknet.ca](https://ceti.darknet.ca)** · [ceti-node page](https://ceti.darknet.ca/ceti-node/) · [donate](https://ceti.darknet.ca/donate.html) — the hub for the whole family, and how to support it (money, hardware, compute, time).

- **Web:** [darknet.ca](https://darknet.ca) · [labs.darknet.ca](https://labs.darknet.ca) · [ceti.darknet.ca](https://ceti.darknet.ca)
- **X:** the original handle is [@darknet_ca](https://x.com/darknet_ca) (since 2008); the new one is [@virtue_hearts](https://x.com/virtue_hearts)
- **Email:** admin@darknet.ca — for joining the team, sponsoring, donating hardware or cloud, beta testing, or anything else

Own the machine, own the data, own the mind. Sovereign AI, from Canada, on your own iron. Welcome to the network.
```

Links verified 2026-12-16: 17/17 live (donate.html answers 308 → /donate).

## Proof-of-work section (per repo, verified numbers only)

Heading: `## Proof of work`. Every number carries an evidence pointer
(test file, live page, or report in the repo). Never claim a number
that can't be pointed to. Per-repo content lives in each README; the
sibling rollout (2026-12-16) set:

- **Jero Terminal:** `node test_game.js` PASS (six arcs, 14-day lock,
  14 + 6 contracts, five endings, regula_core identity/chain/
  checkpoints, tamper rejection); standalone 8,841,183 B; live mirrors.
- **StoryBlocks:** `node test_turns.js` PASS (15-turn loop, 30 blocks
  sealed, streaming + stall watchdog); `node test_engine.js` PASS;
  release line v2.2.3.
- **ceti-homelab:** live proof page ceti.darknet.ca/plantlab/optimize;
  64-block window + signed checkpoint verify; signing 44.9 ms → 3.4 ms;
  marketplace payback ~two months (playtested); 7-mood sound engine;
  one-file 747,960 B / 458,535 B gzipped.
- **Mya04:** held-out 5,000-question eval 33.7% (bare Fact LoRA,
  adapter-alone framing); archive-first CETI coverage 5.5% → 91%;
  self-test 26/26; Fact 19/20, Handler 20/20; 1,364 patterns /
  1,956 facts.
- **ceti-node:** measured-results block (bare-model vs system scores,
  escapes 22/22, predictive calibration, suite 847) — finisher-owned.

## Screenshots

Fresh interface captures from the live sites (Playwright, phone
412×915 + desktop 1440×900), visually verified, stored under
`docs/screenshots/` (Mya04: `docs/images/`). Captured 2026-12-16:
Jero Terminal title + gameplay; StoryBlocks story (3 sealed chapters)
+ branch map; plantlab greenhouse + custodian dialogue + chain
terminal; Mya04 chat (CETI + Barbados answers) + About.
