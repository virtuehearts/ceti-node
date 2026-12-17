# beta16 pixel-art Mya candidates — notes

Created 2026-12-17 (UTC) for Jero's pick. Candidates only — the current
README artwork (`docs/artwork/ceti-family.webp`) is untouched. The release
finisher swaps in whichever piece Jero chooses.

Style: Jero Terminal pixel art (chunky pixels, CRT glow, scanline mood),
Mya petite/Asian/23/plain white outfit. Palette locked to the existing
theme: slate `#0b0d10`, cyan `#17cfff`, phosphor green, `#d3d9df`, plus
colors sampled from `ceti-family.webp` and the Jero Terminal artworks
(40-color palette in `~/workspace/zimage/beta16_hold/pixelate_beta16.py`).
Each piece was downscaled to a true pixel grid, nearest-color quantized
to that palette, upscaled nearest-neighbor x5, with 12% scanline
darkening on every 5th row. `*_grid.png` is the native pixel grid.

## Engine deviation (honest note)

The task specified the local Z-Image queue. Local rendering proved
infeasible on 2026-12-17: the box was memory-saturated by the parallel
release/rebuild tracks (obtainable RAM 0.5–2.5 GB, fluctuating). Seven
local attempts were OOM-killed (rc=137): Z-Image 512x256 and 384x192,
SD1.5 512x256 / 512x512 / 384x192 x3. The one local render that
completed (SD1.5 320x160, 12 steps, 1082s) collapsed into abstract
streaks (`raw/beta16_mya_banner_sd15_failed.png`, kept as evidence).
The three candidates below were therefore generated with the Muse media
engine using the family artwork + Jero Terminal art as style references,
then pixelated/palette-locked locally as specified. The Z-Image jobs
remain in `~/workspace/zimage/beta16_hold/jobs.txt` for a local re-render
when the box quiets, if Jero wants them. Full attempt log:
`~/workspace/zimage/render_times.log`.

## 1. beta16_mya_banner — README header banner (wide)

- Files: `beta16_mya_banner.png` (1280x640, 107,590 B),
  `beta16_mya_banner.webp` (153K), `beta16_mya_banner_grid.png` (256x128)
- Render time: **18s** (media engine, 1536x768 raw) + ~3s pixelate
- Prompt: "Create a wide pixel-art banner in the style of the two
  reference images: detailed 16-bit pixel art with crisp chunky pixels,
  like a retro adventure game scene. Scene: a petite young Asian woman
  with long dark hair, wearing a plain white outfit, standing at a
  glowing retro terminal wall labeled JERO-NODE CORE in a dark server
  room. Rows of CRT monitors with cyan and phosphor-green screens recede
  into the distance with mirrored reflections. Two cats sleep on warm
  server cabinets. Through a rainy window, the Toronto skyline with the
  CN Tower at night. Color palette must match the references exactly:
  deep slate and dark navy-violet background, cyan #17cfff glow,
  phosphor green CRT light, magenta and violet dusk accents, warm amber
  highlights, light grey tones. Scanline mood, cozy retro terminal
  atmosphere. Wide banner composition, no photographic look, no text
  except the short words JERO-NODE CORE on the main screen."
  References: `ceti-family.webp`, `jero-terminal-v3/assets/title.webp`.
- Palette check: 38/40 palette colors used; top: `#0b0d10` 14.4%,
  `#10151c` 13.9%, `#17202a` 12.6%, `#24214d` 9.6%, `#14101c` 8.9%,
  `#2a2138` 8.3%, `#020b41` 6.7%, `#312872` 4.2% — slate/navy/violet
  ground matching the family artwork, cyan/green/amber accents present.
- Note: the "JERO-NODE CORE" screen text is crisp in the raw render but
  illegible at the 256-wide pixel grid (reads as a glowing terminal).
  Fine for a header; if Jero wants legible text, composite it or use
  the raw (1536x768, in `raw/`).

## 2. beta16_mya_hero — release-page hero (square)

- Files: `beta16_mya_hero.png` (960x960, 112,068 B),
  `beta16_mya_hero.webp` (181K), `beta16_mya_hero_grid.png` (192x192)
- Render time: **19s** (media engine, 1024x1024 raw) + ~3s pixelate
- Prompt: "Create a square pixel-art hero image in the style of the two
  reference images: detailed 16-bit pixel art with crisp chunky pixels,
  like a retro adventure game scene. Scene: a petite young Asian woman
  with long dark hair, wearing a plain white outfit, seated at a retro
  CRT terminal desk typing on a chunky keyboard. A large green phosphor
  CRT screen shows glowing code and a pixel face. A cat sleeps beside
  the keyboard, a steaming mug nearby, tape reels and server racks with
  cyan LEDs behind her. Through a rainy window, the Toronto night
  skyline with the CN Tower. Color palette must match the references
  exactly: deep slate and dark navy-violet room, cyan #17cfff glow,
  phosphor green CRT light, magenta and violet dusk accents, warm amber
  lamp light, light grey tones. Scanline mood, cozy retro terminal
  atmosphere. Square composition, no photographic look, no readable text
  except tiny code-like marks on the screen."
  References: `jero-terminal-v3/assets/title.webp`, `ceti-family.webp`.
- Palette check: 38/40 colors used; top: `#0b0d10` 16.7%, `#14101c`
  10.9%, `#17202a` 8.9%, `#2a2138` 7.7%, `#10151c` 7.2%, `#24214d`
  6.9%, `#0c5c2e` 6.2% (phosphor CRT), `#020b41` 5.7%, `#312872` 5.4%.
- Note: the green CRT face reads as Jero (matches the Jero Terminal
  title art: Mya at the keyboard, Jero on screen). A wall poster echoes
  the headphone portrait.

## 3. beta16_mya_portrait — Mya portrait / terminal scene

- Files: `beta16_mya_portrait.png` (800x1000, 94,756 B),
  `beta16_mya_portrait.webp` (140K), `beta16_mya_portrait_grid.png`
  (160x200)
- Render time: **15s** (media engine, 832x1040 raw) + ~2s pixelate
- Prompt: "Create a vertical pixel-art character portrait in the style
  of the two reference images: detailed 16-bit pixel art with crisp
  chunky pixels, like a retro game character portrait. Subject: a petite
  young Asian woman, age 23, long dark hair, wearing a plain white
  outfit and large headphones with a glowing cyan triangle emblem, calm
  confident three-quarter portrait looking slightly toward the viewer.
  Phosphor green and cyan CRT rim light on her face and hair. Background:
  dark slate and deep violet terminal room with faint glowing screens,
  scanlines, and magenta dusk accent light, matching the reference
  palette exactly: deep slate #0b0d10, cyan #17cfff, phosphor green,
  violet and magenta accents, light grey tones. Vertical portrait
  composition, no photographic look, no text."
  References: `jero-terminal-v3/assets/mya.webp`, `ceti-family.webp`.
- Palette check: 35/45 colors used (5 skin tones added for this piece);
  top: `#24214d` 20.9%, `#17202a` 12.1%, `#8a97a3` 10.8%, `#0b0d10`
  8.5%, `#d3d9df` 6.8%, `#531775` 3.1% — slate/violet ground, white
  outfit in `#d3d9df` family, cyan triangle + magenta rim light.
- Note: skin quantizes pale (CRT-lit look); pink cheek tones present.

## Recommendation

**Header: beta16_mya_banner.** It is the only true wide composition,
carries the full family vocabulary in one frame (Mya in white at the
terminal wall, two sleeping cats, receding CRT corridor, rainy CN Tower
window — the same elements as the Jero Terminal title art and the
ceti-family artwork), and its dark slate ground sits on the README's
dark theme without a seam. Use beta16_mya_hero for the release page
(square, warmest scene, Jero-on-screen story beat) and
beta16_mya_portrait wherever a Mya avatar/portrait is needed.

Artwork credit line for the README/release page (standing rule): say
only "produced with a custom model via MGPU".
