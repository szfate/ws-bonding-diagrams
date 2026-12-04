# bonding-diagrams

Generates chip-on-board (COB) wire-bonding diagram packets for every
design on the wafer.space reticles (run-1 and run-2): one 3-page A4
PDF per design —

1. **die pinout** — the design's pad diagram (page-1 pinout PDF, scaled
   to A4; the sibling repo's committed run-1 PDFs, or generated per
   reticle via `make_pinouts.py`),
2. **placement** — the COB breakout board with the die render seated in
   its cavity, PCB pad numbers, die-site scale bar, and a zoomed inset of
   the die's QR cell against the board's alignment fiducial (rocket
   logo, copper circle, or silk circle, per board),
3. **bonding** — placement page plus one wire per bond finger, drawn
   true to scale (25 µm), with per-wire length/angle validation.

Rendered output lands in `bonding-diagrams/<reticle>/<design>_<slot>.pdf`
(plus `bonding-diagrams/<reticle>/index.md`), where `<reticle>` is the checkout
name passed to `extract_dies.py --reticle` (default `ws-run1`).

## Credits

This repo stands on three sibling wafer.space repos (all Apache-2.0;
see [LICENSE](LICENSE) — `make_diagrams.py` is vendored under that
license with its modifications marked in the file header):

- **[wafer-space-die-pad-diagrams]** — the die pad extraction and pinout
  diagram pipeline. `make_diagrams.py` is **vendored verbatim** from it
  (the only delta here is the `max_px`
  parameter on `render_gds_background`, see
  `extract_dies.DIE_RENDER_MAX_PX`). Page 1 embeds that repo's committed
  run-1 pinout PDFs (`diagrams/`); other reticles get theirs generated
  with the same vendored code (`make_pinouts.py`). Die↔PCB coordinate
  conventions follow its `PAD_MAPPING.md`.
- **[ws-run1]** — the reticle layout (`layout/reticle.oas`); source of
  all die geometry, net labels, and the two-tone die renders.
- **[chip-on-board-wire-bonded-pcbs]** — the KiCad COB breakout boards.
  Not checked out by hand: `boards.json` pins each board to a git URL +
  commit, and `parse_pcb.py`/`boards.py` retrieve just the board's
  `.kicad_pcb` file (KiCad ≥6 embeds footprints, so one file suffices
  for a render) and its `.kicad_pro` (the design rules KiCad refills
  the zones with) via a blob-filtered partial clone cached in
  `tmp/repos/`.

[wafer-space-die-pad-diagrams]: https://github.com/wafer-space/wafer-space-die-pad-diagrams
[ws-run1]: https://github.com/wafer-space/ws-run1
[chip-on-board-wire-bonded-pcbs]: https://github.com/wafer-space/chip-on-board-wire-bonded-pcbs

## Required repo layout

Two sibling checkouts must sit next to this repo (paths are hard-coded
relative to it):

```
<workspace>/
├── bonding-diagrams/              this repo
├── ws-run1/                       reticle layout — needs layout/reticle.oas
└── wafer-space-die-pad-diagrams/  optional — ws-run1 falls back to its
                                   diagrams/*.pdf when a pinout isn't
                                   generated locally (see make_pinouts.py)
```

The KiCad board repo is **not** a required sibling — it is fetched
automatically at the pinned revision (see above). Alternatively a
board's `"git"` field in `boards.json` may name a local directory, in
which case HEAD must match the pinned `"rev"` and the board file must be
clean (or pass `--allow-dirty`).

A board file saved without refilling its zones carries stale pour
polygons. `parse_pcb.py --refill` refills them with `kicad-cli` (KiCad
must be installed) on a copy in `tmp/refill/` before parsing, under the
design rules in the board's `.kicad_pro`; the copper then differs from
the pinned file, so the index marks that board "zones refilled". The
committed diagrams are rendered from refilled boards.

## Pipeline

Four stages, each with a file intermediate so they re-run independently:

| stage | reads | writes |
|---|---|---|
| `extract_dies.py` | `<reticle>/layout/reticle.oas` (via vendored `make_diagrams.py`; `--reticle` picks the checkout) | `tmp/<reticle>/pads.json`, `tmp/<reticle>/gds_renders/<cell>.png` |
| `make_pinouts.py --reticle <r>` | `tmp/<reticle>/pads.json` + cached GDS renders | `tmp/<reticle>/pinouts/<name>_<slot>.pdf` (page 1) |
| `parse_pcb.py --board <id>` | `boards.json` + the pinned `.kicad_pcb` | `tmp/cob/<id>.json` |
| `verify_mapping.py` | `tmp/<reticle>/pads.json` + `tmp/cob/<id>.json` | geometry check only (fails loudly) |
| `make_bonding_diagrams.py --board <id>` | the above | `bonding-diagrams/<reticle>/<name>_<slot>.pdf` (+ page previews in `tmp/<reticle>/pages/` with `--previews`) |
| `make_index.py` | the above | `bonding-diagrams/<reticle>/index.md` |
| `export_die_maps.py` | `tmp/<reticle>/pads.json` + `<reticle>/layout/reticle.oas` (KLayout render at 2048 px) | `tmp/<reticle>/die_exports/<code>.png` + `<code>.json` (4-char project code; one per design, deduped across slots) for the test-result viewer |

`boards.json` is the knowledgebase of per-board facts that can't be
derived each run: git URL + pinned rev, PCB path, slot/die designs
served, wafer runs served (`reticles` — every run re-spins each slot
board, so e.g. slot `1x1` is claimed once per run: `1x1` for ws-run1,
`run2-1x1` for ws-run2), bond-ring pad count, mechanical extra pads
(paddle, mounting holes), QR-alignment fiducial kind, and die-site
size. `parse_pcb.py` asserts ring count and die site against the
parsed geometry, so a drifted board file fails loudly; pad-count and
cavity guards in `make_bonding_diagrams.py` route each die to its only
compatible board (claims scoped to the die's reticle).

The QR-alignment fiducial (`qr_alignment`) is per board family: the
board's rocket logo (`rocket`, run-1 1x1/1x0.5), the padring's exposed
copper circle next to pad 1 (`copper-circle` — run-1 0.5x0.5/0.5x1 and
every run-2 board except the 1x0.5), or the padring's silkscreen
circle next to pad 1 (`silk-circle`, the 1x0.5 padrings — drawn as a
circle but not copper). The renderer rings whichever marker the board
declares and fails loudly if the geometry disagrees.

Run-2 boards add two corner landmarks, both rendered but neither used
for die alignment: a 1.4 mm plated through-hole (the `pin1_fiducial`
footprint, J1) in the bottom-left corner — the PCB orientation hole —
and a silk triangle top-right (decorative). The die QR sits
bottom-left, next to pad 1 and the alignment circle, so the run-2
pages draw the boards unrotated with the die in the GDS frame.

Further per-board pins (mostly third-party boards, whose `git` isn't
the wafer-space board repo):

- `padring_fp` — the padring footprint's exact lib id, since the
  `*padring*` name heuristic doesn't apply.
- `edge_cuts_layer` — outline fallback when the file draws the board
  shape on a user layer instead of Edge.Cuts.
- `ring_map` — a bond-map correction for rings whose numbering doesn't
  follow `pcb_pad = die_pad + 1`: `{"offset": N}` bonds pcb pad `i` to
  die pad `(i-1+N) mod ring`. Both MOSB boards (round and rectangular)
  use offset 17 — confirmed against the author's Cmts.User wire guides
  (median endpoint error ~0.15 mm, zero wire crossings).
- `wire_max_mm` / `wire_max_angle_deg` — per-board wire-bond limits
  stamped onto the parse; verify_mapping checks against them instead of
  the rectangular-board defaults (1–3 mm, 45°). The 0.5x1 padrings fan
  to 3.4 mm, the 0.5x0.5 to 3.2 mm, and the 1x0.5 lands up to 90° off
  the pad axis on its long rows — all confirmed against the board
  authors' own Cmts.User wire guides (zero crossings).
- `die_placement_rotation_deg` — how the die sits in the padring
  footprint relative to GDS (default 180). The 1x0.5 padrings seat the
  die GDS-oriented (0): their pad 1 + fiducial circle sit at the
  footprint's bottom-left, not top-right like the other padrings.

## Pad correspondence

`pcb_pad = die_pad + 1`: both rings number counter-clockwise from their
QR / pin-1 corners. Orientations are config-driven: runs.json sets how
page 1 draws the die relative to GDS (`page1_die_rotation_deg`: 180 for
run-1, 0/GDS for ws-run2) and how pages 2–3 rotate the drawn board
(`view_rotation_deg`, for boards authored opposite to the wanted page
view — the run-1 boards drawn for ws-run2; the run-2 boards are
authored in final orientation and draw unrotated); boards.json pins
how the die physically sits in each padring footprint
(`die_placement_rotation_deg`, GDS→footprint-local; the 1x0.5 padrings
are authored rotated relative to the others). The renderer combines
placement ⊕ the footprint's own rotation on the board ⊕ the view
rotation and fails loudly on any combination that doesn't land in the
page-1 frame. The full chain, worked example, and rotation warnings
live in `wafer-space-die-pad-diagrams/PAD_MAPPING.md` — read it before
debugging any off-by-one or flipped wire.
`verify_mapping.py` re-checks the mapping geometrically per board (pad
counts, per-pad distances, wire angles) and fails loudly on mismatch.
Boards with a pinned `ring_map` (see above) deviate from the `+1`
convention on purpose — their pairing is `ring_map`-ordered.

## How to run

Requires [uv] (Python ≥3.12; deps in `pyproject.toml`: klayout,
matplotlib, pypdf, segno), `git` with access to the board repo, and
optionally `pdftoppm` (poppler) for the page-1 preview PNGs.

```sh
uv sync

# 1. Die data + two-tone renders for every design on the reticle.
#    Slow the first time (KLayout render, ~8000 px/die); cached in tmp/.
#    --reticle names a sibling checkout dir (or a path) holding
#    layout/reticle.oas — rerun with ws-run2 when that reticle lands.
uv run extract_dies.py --all
uv run extract_dies.py --all --reticle ws-run2   # when available

# 1b. Page-1 pinout PDFs. The sibling repo commits these only for run-1;
#     other reticles need them generated (also regenerates any design the
#     sibling is missing). Cached per design; for ws-run1 only, the
#     renderer falls back to the sibling's diagrams/*.pdf automatically —
#     dies are unique per run, so other reticles never borrow a run-1 PDF.
uv run make_pinouts.py --reticle ws-run2

# 2. One COB JSON per board — fetches the pinned .kicad_pcb (and its
#    .kicad_pro) on first use (~2.5 MB partial clone into tmp/repos/),
#    then reuses the cache. --refill refills the board's zones first
#    (needs KiCad installed); drop it to parse the fill as committed.
#    Run-1 boards:
uv run parse_pcb.py --board 1x1 --refill
uv run parse_pcb.py --board 1x0p5 --refill
uv run parse_pcb.py --board 0p5x1 --refill
uv run parse_pcb.py --board tqva --refill
uv run parse_pcb.py --board mosb --refill
#    Run-2 boards (pinned to the run-2/ tree of the same repo):
uv run parse_pcb.py --board run2-1x1 --refill
uv run parse_pcb.py --board run2-1x0p5 --refill
uv run parse_pcb.py --board run2-0p5x1 --refill
uv run parse_pcb.py --board run2-0p5x0p5 --refill
#    Run-2 TQVA bonds on the run-1 TQVA board (same pinout as run-1 TQVA):
uv run parse_pcb.py --board run2-tqva --refill

# 3. Optional: verify die↔PCB pad mapping geometry for a board.
uv run verify_mapping.py --cob tmp/cob/1x1.json
uv run verify_mapping.py --cob tmp/cob/run2-1x1.json --pads tmp/ws-run2/pads.json

# 4. Render. Smoke subset by default; --designs takes cell names from
#    tmp/<reticle>/pads.json (the single extracted reticle; pass --pads
#    when several exist). Wrong-board dies are SKIPped with the reason.
uv run make_bonding_diagrams.py --board 1x1 --designs GD03_chip_top_6_6
uv run make_bonding_diagrams.py --board tqva --designs TQVA_chip_top_14_8
uv run make_bonding_diagrams.py --board run2-1x1 --pads tmp/ws-run2/pads.json \
    --designs AS04_chip_top_10_0

#    Designs render 4 at a time (--jobs N); add --previews for a PNG of
#    every page.

# 5. Regenerate the index table.
uv run make_index.py

# 6. Optional: die exports for the die-test result viewer (separate repo,
#    which consumes these files). Per design: a 2048 px die render PNG and
#    a pad-map JSON (pad centers/boxes in both µm — the pads.json die
#    frame — and px in image space, origin top-left, plus image
#    dimensions and px-per-µm). Named by the 4-char project code; a
#    design in several slots is exported once. Reads
#    tmp/<reticle>/pads.json; run extract_dies.py first. Run once per
#    wafer run; copy the die_exports/ folder to the results repo manually.
uv run export_die_maps.py --all
```

Designs whose pad count matches no board are custom one-off pad rings
with no COB breakout; they are listed under "No PCB" in
`bonding-diagrams/<reticle>/index.md` and skipped by the renderer.

[uv]: https://docs.astral.sh/uv/
