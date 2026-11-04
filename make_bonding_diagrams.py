"""Render multi-page factory bonding diagrams.

Per design, one three-page PDF in bonding-diagrams/, every page on the shared
document template (page title + wafer.space logo in the header, page
number in the footer):
  1. die pad diagram — the sibling repo's per-design pinout PDF
     (wafer-space-die-pad-diagrams/diagrams/) with its title header and
     info-panel footer cropped away (the crop is located by measuring
     content bands in the committed 180-dpi PNG, which shares the PDF's
     figure geometry), merged into the template page via pypdf;
  2. die placement — the COB breakout rendered from tmp/cob/<variant>.json
      with the two-tone die render placed in the cavity, plus the
      orientation indicator: the die's QR cell highlighted with a
      magnified inset, the board's alignment marker ringed (rocket logo,
      copper circle, or silk circle — per board), and the bilingual
      (EN/中文) align note. The die render and the view orientation are
      config-driven per run (runs.json): run-1 stores display-frame data
      (die 180° from GDS, QR top-right — the boards are authored pad-1
      top-right), while ws-run2 stores GDS-frame data; the run-2 boards
      are authored in their final orientation (pad 1, die QR and the
      orientation through-hole bottom-left; the top-right silk triangle
      is decorative and ignored), so ws-run2 draws them unrotated with
      the die in the GDS frame (QR bottom-left);
  3. bonding — page 2 plus the bond wires, one black wire per pad.
     COB pads are numbered 0-based on the drawing to match the die
     (physical PCB pads are +1).

All pages are A4 portrait.

Coordinates: padring frame in mm, plotted math-up — die centered on the
padring origin, KiCad y-down negated on y (see verify_mapping.py).

With --previews, per-page PNG previews land in tmp/<reticle>/pages/
for eyeballing. Designs render in parallel (--jobs, default 4).

Usage:
    uv run make_bonding_diagrams.py [--designs WSLG_chip_top_10_2 ...]
                                    [--previews] [--jobs N]
"""

from __future__ import annotations

import argparse
import copy
import json
import math
import shutil
import subprocess
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

import klayout.db as kdb
import matplotlib.font_manager as font_manager
import matplotlib.image as mpimg
import matplotlib.pyplot as plt
import numpy as np
from matplotlib.backends.backend_pdf import PdfPages
from matplotlib.collections import LineCollection
from matplotlib.lines import Line2D
from matplotlib.patches import Circle, Patch, PathPatch, Polygon, Rectangle
from matplotlib.path import Path as MplPath
from PIL import Image
from pypdf import PdfReader, PdfWriter, PageObject, Transformation
from pypdf.generic import RectangleObject

REPO = Path(__file__).resolve().parent

from make_diagrams import (  # noqa: E402  (vendored, see its module header)
    PAD_COLORS,
    WSIP_CELL_UM,
    _wsip_corners,
    classify_net,
    crop_image,
    load_background,
)
from plot_pcb import CLASS_COLORS, centered_rect, net_class  # noqa: E402
from verify_mapping import extra_pads  # noqa: E402
from boards import find_pads, load_boards  # noqa: E402
from runs import run_config  # noqa: E402

DEFAULT_COB = REPO / "tmp" / "cob" / "1x1.json"
OUT_DIR = REPO / "bonding-diagrams"
TMP_ROOT = REPO / "tmp"
SIBLING_DIAGRAMS = REPO.parent / "wafer-space-die-pad-diagrams" / "diagrams"
LOGO_PNG = REPO / "logo-raw.webp"

DEFAULT_DESIGNS = ["WSLG_chip_top_10_2"]

# Every page is A4 portrait (210×297 mm).
A4_W_IN, A4_H_IN = 210 / 25.4, 297 / 25.4
A4_W_PT, A4_H_PT = A4_W_IN * 72, A4_H_IN * 72

# Document template geometry (figure fractions): title + logo in the
# header above a hairline rule, note + page number in the footer.
HEADER_TITLE_Y = 0.968
HEADER_SUB_Y = 0.944
HEADER_RULE_Y = 0.930
LOGO_W_FRAC = 0.125
# Right edge for logo / page counter — mirrors the 0.035 left margin
# (7.4 mm in from the paper edge; the footer counter right-aligns here too).
LOGO_RIGHT_FRAC = 0.965
FOOTER_Y = 0.012
PAGE_TOTAL = 3
# Generation stamp for the footer — one value per run so every page of a
# batch carries the same timestamp.
GENERATED_STAMP = datetime.now().strftime("%Y-%m-%d %H:%M")
# Shared axes rect for the mm frame on pages 2–3 (top edge = 0.900).
# The 0.030 band between the axes top and the header rule carries the
# orientation note — tall enough that the note floats clear of the rule
# instead of hugging it.
AXES_RECT = (0.03, 0.15, 0.94, 0.75)
# Content area below the header rule where page 1's cropped pinout is
# placed (PDF pt, origin bottom-left).
CONTENT_BOX_PT = (30.0, 45.0, A4_W_PT - 30.0, 0.915 * A4_H_PT)

DIE_CLASS_LABELS = {
    "gnd_digital": "DVSS",
    "gnd_analog": "AVSS",
    "gnd": "GND / VSS",
    "pwr_digital": "DVDD",
    "pwr_analog": "AVDD",
    "pwr": "VDD",
    "signal": "signal",
}

PCB_CLASS_LABELS = {
    "GND": "GND",
    "VDD_IO": "VDD_IO",
    "VDD_CORE": "VDD_CORE",
    "PWR_AUX": "PWR_AUX",
    "signal": "signal",
}

# Photoreal board look, front-layer view, in pastels: the board is
# background context, so everything PCB is light and desaturated and the
# saturated colors are reserved for what matters (pads, wires, die).
# Copper under the soldermask is muted; the F.Mask opening (the padring
# area) is drawn as exposed board with the same copper re-drawn on top,
# clipped to the opening.
PCB_STYLE = {
    "mask": "#cfe0d8",    # soldermask substrate (pastel mint)
    "pour": "#bdd6ca",    # GND pour under mask
    "trace": "#a5c3b5",   # front traces under mask
    "bare": "#e9e2d4",    # exposed laminate in the mask opening
    "cu": "#d9b38c",      # bare copper in the mask opening
    "via": "#c6cdcf",     # plated via barrel
    "drill": "#8b938f",   # via drill hole
    "pad": "#d4a94a",     # ENIG bond pad (kept saturated — focal)
    "pad_num": "#1a1a1a",
    "silk": "#faf9f4",
}

# Bond wire diameter (25 µm gold) — drawn true to page scale. One color
# for all wires: class-colored wires blended into the die/PCB palette.
WIRE_DIAMETER_MM = 0.025
WIRE_COLOR = "#111111"

# Raster resample target for savefig to PDF. matplotlib embeds resampled
# imshow images at (displayed inches × savefig dpi) — the figure dpi
# default (100) would crush the header logo. Vector content is
# unaffected; only resampled raster artists use this grid.
# The die imshows bypass it with interpolation="none": the PDF backend
# then embeds the render's own pixels and the viewer scales them, so
# matplotlib never resamples the 8000 px array (several GB and most of
# the render time per page). Any smoothing filter would also invent gray
# values in the two-tone dithered render, which flate cannot compress
# (GD03's die stream alone was 10.9 MB).
PDF_RASTER_DPI = 2400

# Placement-page orientation indicator: dark red fiducial marks — a
# highlight box + magnified inset on the die's QR cell, a ring on the
# board's rocket logo (the red pad rims are brighter orange-red, so the
# maroon still reads as a callout, not a class).
FIDUCIAL_COLOR = "#9b1b1b"
# Factory-facing callouts in English and Chinese (matplotlib falls back
# per glyph to the first installed CJK family — see cjk_families()).
# What the die QR aligns to, per board family: the board's rocket logo
# (run-1 1x1/1x0.5), the padring's copper circle next to pad 0 (run-1
# 0.5x0.5/0.5x1, every run-2 board except the 1x0.5), or the 1x0.5
# padring's silkscreen circle next to pad 0. Pads are labelled 0-based
# on the drawing (physical pad N = die pad N-1 = label N-1).
FIDUCIAL_NOTE_ROCKET = "ALIGN DIE QR CODE WITH BOARD ROCKET"
FIDUCIAL_NOTE_ROCKET_ZH = "将芯片二维码与板上火箭对齐"
FIDUCIAL_NOTE_CIRCLE = "ALIGN DIE QR CODE WITH COPPER CIRCLE NEXT TO PAD 0"
FIDUCIAL_NOTE_CIRCLE_ZH = "将芯片二维码与焊盘0旁的铜圆点对齐"
FIDUCIAL_NOTE_SILK = "ALIGN DIE QR CODE WITH SILK CIRCLE NEXT TO PAD 0"
FIDUCIAL_NOTE_SILK_ZH = "将芯片二维码与焊盘0旁的丝印圆点对齐"
QR_LABEL = "die QR"
QR_LABEL_ZH = "芯片二维码"
ROCKET_LABEL = "board rocket"
ROCKET_LABEL_ZH = "板上火箭"
CIRCLE_LABEL = "copper circle"
CIRCLE_LABEL_ZH = "铜圆点"
SILK_LABEL = "silk circle"
SILK_LABEL_ZH = "丝印圆点"
QR_ZOOM_VIEW_MM = 0.28   # inset view width (plot mm), centred on the QR cell
QR_ZOOM_W_FRAC = 0.088   # inset width as figure fraction (square on paper)


def cjk_families() -> list[str]:
    """Installed font families that cover Chinese, for per-glyph fallback.

    Matplotlib ≥3.6 walks a fontfamily list per glyph, so Latin text
    keeps the document font while the Chinese picks the first available
    family here (macOS system faces first, then Noto).
    """
    installed = {f.name for f in font_manager.fontManager.ttflist}
    return [n for n in ("Hiragino Sans GB", "PingFang SC", "Noto Sans SC",
                        "Arial Unicode MS", "Heiti TC", "Songti SC")
            if n in installed]


CJK_FAMILIES = cjk_families()

def board_extras(cob: dict) -> set[str]:
    """Mechanical/non-bond pads on this board (paddle + thru-holes).

    Board-specific: the run-1 boards number the extras 75..81, TQVA 57..63.
    Stored per-board in the JSON as "extra_nums"; legacy exports (1x1)
    without the field fall back to the run-1 set.
    """
    return set(cob.get("extra_nums") or {"75", "76", "77", "78", "79", "80", "81"})


# Wires land on the die-side edge of the PCB pad (real bonds land near
# the inner edge, and the center-set pad number stays legible), pushed
# this fraction of the pad's long-axis length further inside (min 0.03
# mm so the round wire cap sits fully on the gold).
LANDING_INSET_FRACTION = 0.10
LANDING_INSET_MIN_MM = 0.03


def die_pad_mm(pad: dict, die_bb: list[float]) -> tuple[float, float, float, float]:
    """Die display-frame pad → plot-frame mm (cx, cy, w, h).

    The die display frame (GDS rotated 180°, QR top-right) maps 1:1
    onto the board frame: the die is placed 180°-rotated relative to
    GDS in the cavity, which cancels the y flip into the y-up plot
    frame (see PAD_MAPPING.md §4 in the sibling repo). GDS-frame data
    (ws-run2, page1_die_rotation_deg == 0) also draws 1:1 — the run-2
    boards seat the die GDS-oriented in the board frame (the padring
    footprint's own 180° placement absorbs the rotation), so pages 2-3
    draw the stored data as-is (render_design checks the combination).
    """
    cx0 = 0.5 * (die_bb[0] + die_bb[2])
    cy0 = 0.5 * (die_bb[1] + die_bb[3])
    cx = (pad["cx_um"] - cx0) / 1000.0
    cy = (pad["cy_um"] - cy0) / 1000.0
    w = (pad["x1_um"] - pad["x0_um"]) / 1000.0
    h = (pad["y1_um"] - pad["y0_um"]) / 1000.0
    return cx, cy, w, h


def min_pad_pitch_mm(design: dict) -> float:
    """Smallest centre-to-centre pitch between adjacent same-edge pads, mm.

    Drives the die pad-label font: labels sit one per pad along each die
    edge, so the pitch — not the page size — is the hard width budget.
    """
    die_bb = design["die_bb_um"]
    by_edge: dict[str, list[float]] = {}
    for pad in design["pads"]:
        cx, cy, _, _ = die_pad_mm(pad, die_bb)
        along = cx if pad.get("edge") in ("T", "B") else cy
        by_edge.setdefault(pad.get("edge") or "T", []).append(along)
    pitch = min((b - a for pts in by_edge.values() for a, b in zip(sorted(pts), sorted(pts)[1:])), default=0.1)
    return max(pitch, 1e-3)


def pinout_pdf_for(design: dict) -> Path:
    """Locate the page-1 pinout PDF for this design.

    Generated per reticle in tmp/<reticle>/pinouts/ (see make_pinouts.py)
    takes precedence; the sibling repo's committed run-1 PDFs are the
    fallback. Only matches carrying the design's exact slot suffix count:
    design names repeat across reticles with different padframes (run-1
    CAFE is 1x1, run-2 CAFE is 0.5x0.5), so a bare name match could
    silently embed the other die's pinout. The sibling folder holds run-1
    dies only, so other reticles never fall back to it: dies are unique
    per run even when name and slot repeat (WSLG_chip_top_10_2 is 1x1 in
    both runs).
    """
    reticle = design.get("reticle", "ws-run1")
    suffix = f"_{design['slot_size']}.pdf"
    folders = [TMP_ROOT / reticle / "pinouts"]
    if reticle == "ws-run1":
        folders.append(SIBLING_DIAGRAMS)
    for folder in folders:
        matches = sorted(p for p in folder.glob(f"{design['name']}*{suffix}"))
        if matches:
            return matches[0]
    raise SystemExit(
        f"no pinout PDF for {design['name']} (slot {design['slot_size']}) — "
        f"run: uv run make_pinouts.py --reticle {reticle}")


_logo_arr = None


def _logo_img() -> np.ndarray:
    """wafer.space logo, cropped to its alpha bbox (loaded once)."""
    global _logo_arr
    if _logo_arr is None:
        if not LOGO_PNG.exists():
            raise SystemExit(f"missing {LOGO_PNG} — needed for the page header")
        img = mpimg.imread(LOGO_PNG)
        ys, xs = np.where(img[..., 3] > 2)
        _logo_arr = img[ys.min():ys.max() + 1, xs.min():xs.max() + 1]
    return _logo_arr


def add_header(fig: plt.Figure, title: str, subtitle: str) -> None:
    """Document template header: page title left, wafer.space logo right."""
    fig.text(0.035, HEADER_TITLE_Y, title, fontsize=13, fontweight="bold",
             ha="left", va="center")
    if subtitle:
        fig.text(0.035, HEADER_SUB_Y, subtitle, fontsize=7.5, color="#666666",
                 ha="left", va="center")
    fig.add_artist(Line2D([0.035, LOGO_RIGHT_FRAC], [HEADER_RULE_Y] * 2,
                          transform=fig.transFigure, color="#d8d8d8", lw=0.7))
    img = _logo_img()
    h_frac = LOGO_W_FRAC * (img.shape[0] / img.shape[1]) * (A4_W_IN / A4_H_IN)
    ax = fig.add_axes((LOGO_RIGHT_FRAC - LOGO_W_FRAC, HEADER_TITLE_Y - h_frac / 2,
                       LOGO_W_FRAC, h_frac))
    ax.imshow(img, aspect="auto", interpolation="bilinear")
    ax.set_axis_off()


def add_footer(fig: plt.Figure, page_num: int) -> None:
    """Document template footer: generation stamp left, page number right."""
    fig.text(0.035, FOOTER_Y, f"generated on {GENERATED_STAMP}",
             fontsize=6.5, color="#888888", ha="left", va="bottom")
    fig.text(LOGO_RIGHT_FRAC, FOOTER_Y, f"page {page_num} / {PAGE_TOTAL}",
             fontsize=6.5, color="#888888", ha="right", va="bottom")


def pinout_crop_pt(design: dict) -> tuple[float, float, float, float]:
    """(left, bottom, right, top) crop rect in PDF pt, isolating the die shot.

    The sibling diagram carries a title header and an info-panel footer
    that this document replaces with its own template. Rather than
    duplicating the sibling's layout constants, measure content bands
    from the committed 180-dpi PNG (same figure geometry as the PDF) and
    cut midway through the first and last whitespace gaps. Falls back to
    the full page (with a warning) if the bands don't read as
    header / plot / footer.
    """
    pdf_path = pinout_pdf_for(design)
    png = pdf_path.with_suffix(".png")
    if not png.exists():
        raise SystemExit(f"missing {png.name} next to the pinout PDF — "
                         f"the crop locates the header/footer bands in it")
    box = PdfReader(str(pdf_path)).pages[0].mediabox
    im = np.asarray(Image.open(png).convert("L"))
    dpi = im.shape[0] / (float(box.height) / 72.0)

    dark_rows = (im < 128).sum(axis=1) >= 2
    gap = int(0.07 * dpi)  # blank run long enough to split content bands
    bands, start, blank = [], None, 0
    for i, has in enumerate(dark_rows):
        if has:
            if start is None:
                start = i
            blank = 0
        elif start is not None:
            blank += 1
            if blank >= gap:
                bands.append((start, i - blank + 1))
                start = None
    if start is not None:
        bands.append((start, im.shape[0]))

    if (len(bands) < 2
            or bands[0][1] - bands[0][0] > 1.5 * dpi   # title, ≤ a few lines
            or bands[-1][1] - bands[-1][0] > 3.3 * dpi):  # info panel
        print(f"WARN: {png.name}: unexpected content bands — embedding full page")
        return 0.0, 0.0, float(box.width), float(box.height)

    top_row = (bands[0][1] + bands[1][0]) // 2 if len(bands) >= 3 else bands[0][1]
    bottom_row = (bands[-2][1] + bands[-1][0]) // 2 if len(bands) >= 3 else bands[-1][0]
    pt_per_px = float(box.height) / im.shape[0]
    top = float(box.height) - top_row * pt_per_px
    bottom = float(box.height) - bottom_row * pt_per_px
    return float(box.left), bottom, float(box.right), top


def build_pinout_page(design: dict) -> PageObject:
    """Page 1: template page with the cropped pinout PDF merged into it.

    pypdf clips the merged page to its cropbox (page_merge_box defaults
    to cropbox), so setting the crop rect is the whole crop.
    """
    fig = plt.figure(figsize=(A4_W_IN, A4_H_IN))
    code = design["name"].split("_")[0]
    add_header(fig, f"{code} · die pad diagram",
               f"{design['name']} · slot {design['slot_size']}")
    add_footer(fig, 1)
    _, page_dir = out_dirs(design)
    template = page_dir / f"{design['name']}_{design['slot_size']}_p1_template.pdf"
    with PdfPages(template) as pdf:
        # Same raster resample target as the other pages — the default
        # figure dpi (100) crushes the header logo to ~100 dpi.
        pdf.savefig(fig, dpi=PDF_RASTER_DPI)
    plt.close(fig)

    page = PageObject.create_blank_page(width=A4_W_PT, height=A4_H_PT)
    page.merge_page(PdfReader(str(template)).pages[0])

    src = PdfReader(str(pinout_pdf_for(design))).pages[0]
    left, bottom, right, top = pinout_crop_pt(design)
    src.cropbox = RectangleObject([left, bottom, right, top])
    w, h = right - left, top - bottom
    cx0, cy0, cx1, cy1 = CONTENT_BOX_PT
    s = min((cx1 - cx0) / w, (cy1 - cy0) / h)
    tx = cx0 + ((cx1 - cx0) - w * s) / 2 - left * s
    ty = cy0 + ((cy1 - cy0) - h * s) / 2 - bottom * s
    page.merge_transformed_page(src, Transformation().scale(s, s).translate(tx, ty))
    return page


def to_plot(cob: dict, gx: float, gy: float) -> tuple[float, float]:
    """KiCad board-global mm → plot-frame mm (padring-centred, y up).

    The plot frame is pcbnew's front view: file millimetres translated
    to the padring origin, y negated to math-up (small file y = board
    top = plot top). With cob["view_rot"] (ws-run2), the whole drawn
    view is rotated 180° about the padring origin — a point reflection,
    so every line's direction (and thus rectangle angles) is preserved.
    Everything global — edge cuts, pours, traces, vias, silks, the
    rocket, and the bond pads' gx/gy — goes through here; the padring
    footprint's own local shapes go through local_to_plot instead.
    """
    ox, oy = cob["padring"]["at_mm"]
    x, y = gx - ox, -(gy - oy)
    return (-x, -y) if cob.get("view_rot") else (x, y)


def local_to_plot(cob: dict, lx: float, ly: float) -> tuple[float, float]:
    """Padring-footprint-local mm → plot frame.

    Forward placement rotation (same matrix as parse_pcb.py's global
    placement) followed by to_plot — the footprint-local shapes (mask
    opening) sit in the padring's own frame, which is rotated by
    rot_deg on the board; the optional view reflection applies last.
    """
    ox, oy = cob["padring"]["at_mm"]
    r = math.radians(cob["padring"]["rot_deg"])
    gx = ox + lx * math.cos(r) - ly * math.sin(r)
    gy = oy + lx * math.sin(r) + ly * math.cos(r)
    x, y = gx - ox, -(gy - oy)
    return (-x, -y) if cob.get("view_rot") else (x, y)


def board_bounds(cob: dict) -> tuple[float, float, float, float]:
    """Board outline extents in plot-frame mm (padring origin, y up)."""
    xs, ys = [], []
    for shape in cob["edge_cuts"]:
        if "start" in shape and "end" in shape:
            pts = [shape["start"], shape["end"]]
        elif "pts" in shape:
            pts = shape["pts"]
        else:
            continue
        for px, py in pts:
            xs.append(to_plot(cob, px, py)[0])
            ys.append(to_plot(cob, px, py)[1])
    return min(xs), min(ys), max(xs), max(ys)


def data_pt_per_mm(ax: plt.Axes) -> float:
    """Page points per data mm, after aspect-equal box adjustment.

    Callers must have set the final limits first; apply_aspect lets
    the equal-aspect machinery shrink the axes box so the extent is the
    true applied scale — without a full canvas draw, which would
    rasterize the die render each time.
    """
    fig = ax.figure
    ax.apply_aspect()
    bb = ax.get_window_extent()
    x0, x1 = ax.get_xlim()
    return bb.width / (x1 - x0) * 72.0 / fig.dpi


def _arc_points(start: tuple, mid: tuple, end: tuple, n: int = 33) -> list:
    """Sample an arc through three plot-frame points, sweeping the way the
    mid point lies (KiCad arcs are defined by start/mid/end with no explicit
    direction). Returned as n (x, y) points."""

    def circumcenter(p1, p2, p3):
        d = 2 * (p1[0] * (p2[1] - p3[1]) + p2[0] * (p3[1] - p1[1])
                 + p3[0] * (p1[1] - p2[1]))
        ux = ((p1[0]**2 + p1[1]**2) * (p2[1] - p3[1])
              + (p2[0]**2 + p2[1]**2) * (p3[1] - p1[1])
              + (p3[0]**2 + p3[1]**2) * (p1[1] - p2[1])) / d
        uy = ((p1[0]**2 + p1[1]**2) * (p3[0] - p2[0])
              + (p2[0]**2 + p2[1]**2) * (p1[0] - p3[0])
              + (p3[0]**2 + p3[1]**2) * (p2[0] - p1[0])) / d
        return ux, uy

    ux, uy = circumcenter(start, mid, end)
    r = math.hypot(start[0] - ux, start[1] - uy)
    a1 = math.atan2(start[1] - uy, start[0] - ux)
    a_mid = (math.atan2(mid[1] - uy, mid[0] - ux) - a1) % (2 * math.pi)
    a_end = (math.atan2(end[1] - uy, end[0] - ux) - a1) % (2 * math.pi)
    # Sweep CCW to end only if mid lies on the CCW half of that path —
    # otherwise the arc goes clockwise past mid the other way around.
    sweep = a_end if a_mid <= a_end else a_end - 2 * math.pi
    return [(ux + r * math.cos(a1 + sweep * i / (n - 1)),
             uy + r * math.sin(a1 + sweep * i / (n - 1)))
            for i in range(n)]


# Integer grid for the board-layer booleans: 10 nm per klayout unit.
REGION_DBU = 1e-5


def _capsule(p0: tuple, p1: tuple, width: float, n: int = 12) -> list:
    """Outline of a round-capped stroke from p0 to p1 (a KiCad track or
    graphic line), as a polygon; a zero-length stroke is a circle."""
    (x0, y0), (x1, y1) = p0, p1
    r = width / 2
    a = math.atan2(y1 - y0, x1 - x0)
    return ([(x1 + r * math.cos(a - math.pi / 2 + math.pi * i / n),
              y1 + r * math.sin(a - math.pi / 2 + math.pi * i / n))
             for i in range(n + 1)]
            + [(x0 + r * math.cos(a + math.pi / 2 + math.pi * i / n),
                y0 + r * math.sin(a + math.pi / 2 + math.pi * i / n))
               for i in range(n + 1)])


def _shape_polys(shape: dict, pt, min_stroke_mm: float = 0.0,
                 outline_only: tuple = ()) -> list:
    """One KiCad graphic (line/rect/poly/circle/arc) as plot-frame polygons.

    `pt` maps the shape's own coordinates to the plot frame. Shapes KiCad
    marks fill=yes (e.g. the logo's silk artwork) become their own
    outline polygon — except `outline_only` types, which always come out
    as strokes (the fab's serial-number marking box is fill=yes in KiCad
    but is a placeholder frame, not painted silk). Everything else is
    stroked at its KiCad width (at least min_stroke_mm, so hairlines
    survive the page scale), one round-capped polygon per segment.
    """
    stype = shape["type"]
    if stype == "line" and "start" in shape:
        ring, closed = [pt(shape["start"]), pt(shape["end"])], False
    elif stype == "rect" and "start" in shape:
        (sx, sy), (ex, ey) = shape["start"], shape["end"]
        ring, closed = [pt(c) for c in ((sx, sy), (ex, sy), (ex, ey), (sx, ey))], True
    elif stype == "poly" and shape.get("pts"):
        ring, closed = [pt(c) for c in shape["pts"]], True
        if len(ring) == 4:
            # KiCad exports rects as 4-point polys too (run-2's marking
            # box) — treat axis-aligned quads as rects so outline_only
            # still catches them. nm-level coordinate jitter (…949434 vs
            # …949433): round to 0.1 µm before the distinctness test.
            xs = {round(c[0], 4) for c in shape["pts"]}
            ys = {round(c[1], 4) for c in shape["pts"]}
            if len(xs) == 2 and len(ys) == 2:
                stype = "rect"
    elif stype == "circle" and "center" in shape:
        (cx, cy), (ex, ey) = pt(shape["center"]), pt(shape["end"])
        r = math.hypot(ex - cx, ey - cy)
        ring, closed = [(cx + r * math.cos(2 * math.pi * i / 72),
                         cy + r * math.sin(2 * math.pi * i / 72))
                        for i in range(72)], True
    elif stype == "arc" and "mid" in shape:
        ring, closed = _arc_points(pt(shape["start"]), pt(shape["mid"]),
                                   pt(shape["end"])), False
    else:
        return []
    if closed and shape.get("fill") and stype not in outline_only:
        return [ring]
    width = max(shape.get("stroke_mm") or 0.1, min_stroke_mm)
    if closed:
        ring = ring + ring[:1]
    return [_capsule(p0, p1, width) for p0, p1 in zip(ring, ring[1:])]


def _region(polys: list) -> kdb.Region:
    """Union of plot-frame polygons (mm) as a merged klayout region."""
    region = kdb.Region()
    for pts in polys:
        if len(pts) >= 3:
            region.insert(kdb.DPolygon([kdb.DPoint(x, y) for x, y in pts])
                          .to_itype(REGION_DBU))
    return region.merged()


def _draw_region(ax: plt.Axes, region: kdb.Region, zorder: float,
                 **style) -> None:
    """Add a region to the axes as one compound patch (holes included:
    klayout orients hulls and holes oppositely, so the default nonzero
    fill leaves the holes open)."""
    verts, codes = [], []
    for poly in region.each():
        dpoly = poly.to_dtype(REGION_DBU)
        rings = [dpoly.each_point_hull()]
        rings += [dpoly.each_point_hole(i) for i in range(dpoly.holes())]
        for ring in rings:
            pts = [(p.x, p.y) for p in ring]
            verts.extend(pts + pts[:1])
            codes.extend([MplPath.MOVETO] + [MplPath.LINETO] * (len(pts) - 1)
                         + [MplPath.CLOSEPOLY])
    if verts:
        ax.add_patch(PathPatch(MplPath(verts, codes), zorder=zorder, **style))


def draw_board(ax: plt.Axes, cob: dict, fs: float, show_numbers: bool = True,
               extras: set[str] = frozenset(),
               bond_labels: dict[str, str] | None = None) -> None:
    """COB furniture: substrate, front copper, mask opening, bond pads.

    Front-layer view: soldermask substrate, muted F.Cu traces/pour/vias
    under the mask, and the padring's F.Mask opening rendered as exposed
    board with the copper beneath re-drawn bright, clipped to the opening.

    Linewidths that carry geometry (traces) must be in data scale, so
    callers set the axes limits first and pass pt_per_mm().
    """
    pt_per_mm = data_pt_per_mm(ax)

    # Substrate from Edge.Cuts (fill + outline).
    for shape in cob["edge_cuts"]:
        if shape["type"] == "rect" and "start" in shape:
            (x0, y0) = to_plot(cob, *shape["start"])
            (x1, y1) = to_plot(cob, *shape["end"])
            ax.add_patch(Rectangle(
                (min(x0, x1), min(y0, y1)),
                abs(x1 - x0), abs(y1 - y0),
                facecolor=PCB_STYLE["mask"], edgecolor="#6f7a75",
                lw=1.2 * fs, zorder=0.5))
        elif "pts" in shape:
            ax.add_patch(Polygon([to_plot(cob, px, py) for px, py in shape["pts"]],
                                 closed=True, facecolor=PCB_STYLE["mask"],
                                 edgecolor="#6f7a75", lw=1.2 * fs, zorder=0.5))

    # The board layers are composed with polygon booleans rather than
    # per-primitive z-order: what a spot looks like depends on which
    # layers overlap there (copper inside vs outside a mask opening, silk
    # except over an opening), which draw order alone cannot express.
    def g_pt(p: tuple) -> tuple:   # board-global coords
        return to_plot(cob, *p)

    def l_pt(p: tuple) -> tuple:   # padring-footprint-local coords
        return local_to_plot(cob, *p)

    # Front copper, in two tones under the mask: the pour, and everything
    # routed — tracks at their KiCad widths, the teardrops that widen
    # them (zones in the file, but part of the trace), and footprint
    # copper artwork (the logo's rocket, the padring's QR-alignment
    # circle and corner fiducial squares).
    zones = [z for z in cob.get("zone_polygons", []) if z["layer"] == "F.Cu"]
    pour = _region([[g_pt(p) for p in z["pts"]]
                    for z in zones if not z.get("teardrop")])
    trace_polys = [[g_pt(p) for p in z["pts"]]
                   for z in zones if z.get("teardrop")]
    trace_polys += [_capsule(g_pt(s["start"]), g_pt(s["end"]),
                             s.get("width", 0.1))
                    for s in cob.get("segments", []) if s["layer"] == "F.Cu"]
    # Mask openings: the padring's F.Mask shapes (boards open the cavity
    # in several — 1x0.5: inner die rect + beveled cavity poly), plus
    # copper artwork that opens the mask over itself (KiCad 8 puts
    # `(layers "F.Cu" "F.Mask")` on one poly = exposed copper).
    opening_polys = [poly for shape in cob["graphics"].get("F.Mask", [])
                     for poly in _shape_polys(dict(shape, fill=True), l_pt)]
    for shapes, pt in ((cob["board_graphics"].get("F.Cu", []), g_pt),
                       (cob["graphics"].get("F.Cu", []), l_pt)):
        for shape in shapes:
            polys = _shape_polys(dict(shape, fill=True), pt)
            trace_polys += polys
            if "F.Mask" in shape.get("layers", ()):
                opening_polys += polys
    trace = _region(trace_polys)
    opening = _region(opening_polys)

    # Silkscreen: the padring footprint's (filled corner dot, edge marks)
    # and the board's (pin-1 marker, logo, marking box — the box reserves
    # space for the fab's serial number, so it reads as a frame, not
    # painted silk). Manufacturers suppress silk over mask openings. Eco
    # layers are assembly planning, not bonding info — skipped.
    min_stroke_mm = 0.3 / pt_per_mm
    silk = _region(
        [poly for shapes, pt in ((cob["graphics"].get("F.SilkS", []), l_pt),
                                 (cob["board_graphics"].get("F.SilkS", []), g_pt))
         for shape in shapes
         for poly in _shape_polys(shape, pt, min_stroke_mm,
                                  outline_only=("rect",))]) - opening

    # Bottom to top: copper under the mask (muted), the openings as
    # exposed laminate, the copper inside them (bright), holes, silk.
    # The die render (zorder 2, draw_die) covers the cavity copper.
    _draw_region(ax, pour, 1.0, facecolor=PCB_STYLE["pour"], edgecolor="none")
    _draw_region(ax, trace, 1.1, facecolor=PCB_STYLE["trace"], edgecolor="none")
    _draw_region(ax, opening, 1.2, facecolor=PCB_STYLE["bare"],
                 edgecolor=PCB_STYLE["cu"], lw=0.5 * fs)
    _draw_region(ax, (pour + trace) & opening, 1.3,
                 facecolor=PCB_STYLE["cu"], edgecolor="none")

    # Plated holes above the copper (a via sits on the trace it lands
    # on) but under the silk, which prints across them: vias,
    # plus the padring's GND stitch "pads" (76-81) — KiCad models them as
    # circle pads, but they render as holes: barrel + drill. The loop
    # takes board-global coords; parse_pcb already resolved the padring
    # pads' global placement into gx/gy.
    stitch_vias = [{"x_mm": p["gx_mm"], "y_mm": p["gy_mm"],
                    "size_mm": p["size_mm"][0], "drill_mm": p.get("drill_mm")}
                   for p in cob["pads"]
                   if p["num"] in extras and p["type"] == "thru_hole"]
    # Non-padring thru-hole pads render the same way: run-2 boards carry
    # a 1.4 mm pin1_fiducial hole (J1) in the bottom-left corner — the
    # board-orientation landmark, so the page must show it.
    stitch_vias += cob.get("thru_holes", [])
    for v in [*cob.get("vias", []), *stitch_vias]:
        (vx, vy) = to_plot(cob, v["x_mm"], v["y_mm"])
        ax.add_patch(Circle((vx, vy), v["size_mm"] / 2,
                            facecolor=PCB_STYLE["via"], edgecolor="none",
                            zorder=1.6))
        if v.get("drill_mm"):
            ax.add_patch(Circle((vx, vy), v["drill_mm"] / 2,
                                facecolor=PCB_STYLE["drill"], edgecolor="none",
                                zorder=1.65))

    _draw_region(ax, silk, 1.7, facecolor=PCB_STYLE["silk"], edgecolor="none")

    # Bond pads: gold ENIG ring with a class-colored rim; the mechanical
    # extras (paddle + mounting thru-holes) are drawn dashed / as holes.
    frot = cob["padring"]["rot_deg"]
    for pad in cob["pads"]:
        x, y = to_plot(cob, pad["gx_mm"], pad["gy_mm"])
        w, h = pad["size_mm"]
        cls = CLASS_COLORS[net_class(pad)]
        if pad["num"] in extras and pad["type"] == "thru_hole":
            continue  # drawn with the vias above
        # Drawn rotation: KiCad pad rot is CCW on screen (relative to the
        # footprint), so the plot-frame angle is footprint + pad rot.
        poly = centered_rect(x, y, w, h, (frot + pad["rot_deg"]) % 360)
        if pad["num"] in extras:
            poly.set_facecolor("none")
            poly.set_edgecolor(PCB_STYLE["pad"])
            poly.set_linestyle("--")
            poly.set_linewidth(0.8 * fs)
        else:
            poly.set_facecolor(PCB_STYLE["pad"])
            poly.set_edgecolor(cls)
            poly.set_linewidth(1.0 * fs)
        poly.set_zorder(4)
        ax.add_patch(poly)
        if show_numbers and pad["num"] not in extras:
            # Diagram numbering matches the die: the wafer-space boards
            # label physical pad N with die pad N-1; boards with a pinned
            # ring_map label each pad with the die pad it actually bonds.
            ax.annotate(bond_labels[pad["num"]] if bond_labels else
                        str(int(pad["num"]) - 1), (x, y), fontsize=4.2 * fs,
                        ha="center", va="center", color=PCB_STYLE["pad_num"],
                        zorder=7)


def load_die_img(design: dict) -> np.ndarray:
    """The die render as uint8 RGBA (see make_diagrams.load_background)."""
    return load_background(REPO / design["bg_png"])


def draw_die(ax: plt.Axes, design: dict, fs: float, show_numbers: bool = True,
             img: np.ndarray | None = None) -> None:
    """Die render in the cavity + pad rectangles colored by die net class."""
    die_bb = design["die_bb_um"]
    w_mm, h_mm = design["die_w_um"] / 1000.0, design["die_h_um"] / 1000.0

    if img is None:
        img = load_die_img(design)
    # origin="upper": PNG top row = display-frame top = plot-frame top.
    # interpolation="none": the PDF embeds the two-tone dithered render
    # pixel-for-pixel, unresampled (see PDF_RASTER_DPI); the PNG
    # previews fall back to nearest.
    ax.imshow(img, extent=(-w_mm / 2, w_mm / 2, -h_mm / 2, h_mm / 2),
              origin="upper", zorder=2, interpolation="none")
    ax.add_patch(Rectangle((-w_mm / 2, -h_mm / 2), w_mm, h_mm, fill=False,
                           edgecolor="black", lw=0.8 * fs, zorder=2.5))

    if show_numbers:
        # Labels are sized to the pad pitch, not the page: fs is ~constant
        # across boards, but the dense TQVA padframe (14 pads per 0.5 mm
        # edge, ~33 um pitch) turns a 3 pt font into an overlapping blob.
        # Two digits are ~1.27 em wide, so 0.7 x pitch keeps a margin;
        # the 1x1 board's pitch still allows the full 3.2 * fs.
        pitch = min_pad_pitch_mm(design)
        nfs = min(3.2 * fs, 0.7 * pitch * data_pt_per_mm(ax))
        gap = min(0.08, 1.2 * pitch)
        for pad in design["pads"]:
            cx, cy, w, h = die_pad_mm(pad, die_bb)
            # Number just inside the pad, straight in from the pad's edge
            # (perpendicular to the die edge — pushing toward the die
            # center would drag corner numbers diagonally off their pads),
            # aligned away from the pad so the gap stays clear.
            # _classify_edge returns single letters T/L/B/R.
            e = pad.get("edge")
            if e == "B":
                lx, ly, ha, va = cx, cy + h / 2 + gap, "center", "bottom"
            elif e == "L":
                lx, ly, ha, va = cx + w / 2 + gap, cy, "left", "center"
            elif e == "R":
                lx, ly, ha, va = cx - w / 2 - gap, cy, "right", "center"
            else:  # "T"
                lx, ly, ha, va = cx, cy - h / 2 - gap, "center", "top"
            ax.annotate(str(pad["n"]), (lx, ly), fontsize=nfs,
                        ha=ha, va=va, color="#111111", zorder=7)

    for pad in design["pads"]:
        cx, cy, w, h = die_pad_mm(pad, die_bb)
        fill = PAD_COLORS[classify_net(pad["net"])][0]
        ax.add_patch(Rectangle((cx - w / 2, cy - h / 2), w, h,
                               facecolor=fill, edgecolor="black", lw=0.25 * fs,
                               zorder=4))


def die_qr_mm(design: dict, gds_frame: bool = False
              ) -> tuple[float, float, float]:
    """Die QR cell centre + half-size in plot-frame mm.

    _wsip_corners returns the QR bbox in the die's display frame (QR
    top-right); the same centring as die_pad_mm maps it to plot mm.
    When pages 2-3 draw the die in the GDS frame (ws-run2, same
    orientation as page 1), the QR sits bottom-left: reflect the bbox
    through the die centre.
    """
    bb = design["die_bb_um"]
    qx0, qy0, qx1, qy1 = _wsip_corners(tuple(bb))[0]
    if gds_frame:
        cx2, cy2 = bb[0] + bb[2], bb[1] + bb[3]
        qx0, qx1 = cx2 - qx1, cx2 - qx0
        qy0, qy1 = cy2 - qy1, cy2 - qy0
    return ((qx0 + qx1) / 2 - (bb[0] + bb[2]) / 2) / 1000.0, \
           ((qy0 + qy1) / 2 - (bb[1] + bb[3]) / 2) / 1000.0, \
           WSIP_CELL_UM / 2000.0


def board_rocket_mm(cob: dict) -> tuple[float, float, float] | None:
    """Board rocket artwork (wafer.space logo) centre + ring radius, plot mm.

    The logo is board-level artwork: every poly in board F.SilkS/F.Cu
    (the F.SilkS rect is the fab's serial-number marking box, excluded
    the same way draw_board's outline_only excludes it).
    """
    xs, ys = [], []
    for lay in ("F.SilkS", "F.Cu"):
        for s in cob["board_graphics"].get(lay, []):
            if s.get("type") != "poly" or "pts" not in s:
                continue
            for px, py in s["pts"]:
                X, Y = to_plot(cob, px, py)
                xs.append(X)
                ys.append(Y)
    if not xs:
        return None
    cx, cy = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2
    r = math.hypot(max(xs) - min(xs), max(ys) - min(ys)) / 2 + 0.08
    return cx, cy, r


def qr_fiducial_target(cob: dict) -> dict | None:
    """What the die QR aligns to on this board, plot-frame mm + callout text.

    boards.json declares the convention (qr_alignment on the parsed JSON:
    "copper-circle" = the padring footprint's F.Cu circle next to pad 0,
    "silk-circle" = the same marker on F.SilkS (1x0.5 padrings), "rocket"
    = the board's rocket logo). Candidates are derived in that priority
    order; a declared kind picks its own candidate, and a declaration
    with no matching geometry — or a derived kind that contradicts the
    declaration — means the kicad file or boards.json drifted, and the
    factory-facing callout must not silently change.
    """
    declared = cob.get("qr_alignment")
    candidates: list[dict] = []
    for layer, kind in (("F.Cu", "copper-circle"), ("F.SilkS", "silk-circle")):
        for s in cob["graphics"].get(layer, []):
            if s.get("type") == "circle" and "center" in s:
                silk = kind == "silk-circle"
                cx, cy = local_to_plot(cob, *s["center"])
                ex, ey = local_to_plot(cob, *s["end"])
                candidates.append({
                    "kind": kind, "cx": cx, "cy": cy,
                    "r": math.hypot(ex - cx, ey - cy) + 0.25,
                    "note": FIDUCIAL_NOTE_SILK if silk else FIDUCIAL_NOTE_CIRCLE,
                    "note_zh": FIDUCIAL_NOTE_SILK_ZH if silk else FIDUCIAL_NOTE_CIRCLE_ZH,
                    "label": SILK_LABEL if silk else CIRCLE_LABEL,
                    "label_zh": SILK_LABEL_ZH if silk else CIRCLE_LABEL_ZH,
                    "anchor": "left"})
                break  # one fiducial circle per padring layer
    rocket = board_rocket_mm(cob)
    if rocket is not None:
        rx, ry, rr = rocket
        candidates.append({"kind": "rocket", "cx": rx, "cy": ry, "r": rr,
                           "note": FIDUCIAL_NOTE_ROCKET,
                           "note_zh": FIDUCIAL_NOTE_ROCKET_ZH,
                           "label": ROCKET_LABEL, "label_zh": ROCKET_LABEL_ZH})
    if not candidates:
        return None
    for target in candidates:
        if not declared or target["kind"] == declared:
            return target
    raise SystemExit(
        f"board {cob.get('board', cob['source'])}: boards.json declares "
        f"qr_alignment={declared!r} but the geometry only offers "
        f"{[c['kind'] for c in candidates]} — the kicad file or the "
        f"knowledgebase drifted")


def draw_fiducials(ax: plt.Axes, cob: dict, fs: float, y_top: float,
                   y_bot: float, target: dict | None = None) -> None:
    """Placement-page fiducials: ring the board's QR-alignment marker and
    label it outside the board (the die's QR cell gets the circle + zoom
    inset of draw_qr_zoom, so the header note reads as QR circle ↔
    marker ring). The label goes above the board top, or below the
    board bottom when the marker sits in the lower half (rotated views).
    The circle marker sits beside the die QR (and the QR inset), so its
    label anchors right of the leader to stay clear of the inset box.
    """
    if target is None:
        print("WARN: no board rocket artwork found — fiducial ring skipped")
        return
    cx, cy, rr = target["cx"], target["cy"], target["r"]
    below = cy < 0.5 * (y_top + y_bot)
    if below:
        lab_y, va = y_bot - 1.45, "top"
        leader = [cy - rr - 0.06, lab_y + 0.05]
    else:
        lab_y, va = y_top + 1.45, "bottom"
        leader = [cy + rr + 0.06, lab_y - 0.05]
    ax.add_patch(Circle((cx, cy), rr, fill=False, edgecolor=FIDUCIAL_COLOR,
                        lw=1.5 * fs, zorder=8))
    ax.plot([cx, cx], leader, color=FIDUCIAL_COLOR, lw=0.7 * fs, zorder=8)
    if below:
        # Below the board the label shares the band with the die-QR zoom
        # inset — anchor it left of the leader line to keep clear.
        lx, ha_l = cx - 0.12, "right"
    else:
        lx = cx + 0.12 if target.get("anchor") == "left" else cx
        ha_l = target.get("anchor", "center")
    ax.annotate(f"{target['label']} / {target['label_zh']}",
                (lx, lab_y), ha=ha_l, va=va,
                fontsize=6.5 * fs, fontweight="bold", color=FIDUCIAL_COLOR,
                zorder=8, fontfamily=["DejaVu Sans", *CJK_FAMILIES])


def draw_qr_zoom(fig: plt.Figure, ax: plt.Axes, design: dict, fs: float,
                 img: np.ndarray, y_top: float, y_bot: float,
                 gds_frame: bool = False) -> None:
    """Placement-page QR callout: maroon circle on the die's QR cell, leader
    to a magnified inset of that cell in the band outside the board —
    the fiducial the assembler aligns the board rocket to. The inset is
    positioned in figure space (centred on the QR's figure-fraction x),
    so the QR's data position is mapped through the settled
    equal-aspect transform. With the die drawn GDS-frame (QR
    bottom-left), the inset hangs below the board instead of above it.
    """
    qx, qy, qh = die_qr_mm(design, gds_frame)
    # Circle highlight on the die end of the leader line (the inset box
    # is the other end) — the same simple ring as the board fiducial,
    # no fill, so it stays crisp in print.
    qr_r = 1.65 * (qh + 0.05)
    ax.add_patch(Circle((qx, qy), qr_r, fill=False,
                        edgecolor=FIDUCIAL_COLOR, lw=1.5 * fs, zorder=8))

    ax.apply_aspect()  # settle the equal-aspect box before fig-space mapping

    def to_fig(x: float, y: float) -> tuple[float, float]:
        px, py = ax.transData.transform((x, y))
        return (px / (fig.get_figwidth() * fig.dpi),
                py / (fig.get_figheight() * fig.dpi))

    inset_h = QR_ZOOM_W_FRAC * A4_W_IN / A4_H_IN  # square on paper
    below = qy < 0  # GDS-frame die: QR bottom-left, inset below the board
    if below:
        _, board_f = to_fig(0.0, y_bot)
        y0f = board_f - 0.006 - inset_h
        _, lead_end_f = to_fig(qx, qy - qr_r - 0.05)
        lead_y = (lead_end_f, y0f + inset_h)
        label_y, label_va = y0f - 0.002, "top"
    else:
        _, board_f = to_fig(0.0, y_top)
        y0f = board_f + 0.006
        _, lead_end_f = to_fig(qx, qy + qr_r + 0.05)
        lead_y = (lead_end_f, y0f)
        label_y, label_va = y0f + inset_h + 0.002, "bottom"
    cx_f, _ = to_fig(qx, qy)
    axz = fig.add_axes((cx_f - QR_ZOOM_W_FRAC / 2, y0f,
                        QR_ZOOM_W_FRAC, inset_h))
    w_mm = design["die_w_um"] / 1000.0
    h_mm = design["die_h_um"] / 1000.0
    half = QR_ZOOM_VIEW_MM / 2
    # Only the viewed window: handed the whole die, the PDF would embed
    # a second full-size copy of the render behind the inset's clip.
    zimg, zextent = crop_image(
        img, (-w_mm / 2, w_mm / 2, -h_mm / 2, h_mm / 2),
        (qx - half, qx + half, qy - half, qy + half))
    axz.imshow(zimg, extent=zextent, origin="upper", interpolation="none")
    axz.set_xlim(qx - half, qx + half)
    axz.set_ylim(qy - half, qy + half)
    axz.set_xticks(())
    axz.set_yticks(())
    axz.set_facecolor("white")
    for sp in axz.spines.values():
        sp.set_visible(True)
        sp.set_edgecolor(FIDUCIAL_COLOR)
        sp.set_linewidth(1.6 * fs)

    fig.add_artist(Line2D([cx_f, cx_f], [lead_y[0], lead_y[1]],
                          transform=fig.transFigure, color=FIDUCIAL_COLOR,
                          lw=0.9 * fs, zorder=8))
    fig.text(cx_f, label_y, f"{QR_LABEL} / {QR_LABEL_ZH}",
             ha="center", va=label_va, fontsize=5.5 * fs,
             fontweight="bold", color="white",
             fontfamily=["DejaVu Sans", *CJK_FAMILIES],
             bbox=dict(facecolor=FIDUCIAL_COLOR, edgecolor="none", pad=1.6))


def wire_segments(design: dict, cob: dict):
    """Wire fan: die pad n → COB pad n (physical pad n+1), die-pad-edge start.

    Boards with a pinned ring_map (stamped by parse_pcb) bond a different
    die pad per COB pad — the map wins over the +1 convention.

    Returns (segments, lengths) in plot-frame mm. Wires are drawn in a
    single color — class-colored wires blended into the die/PCB palette.
    """
    die_bb = design["die_bb_um"]
    frot = cob["padring"]["rot_deg"]
    die_pads = {p["n"]: p for p in design["pads"]}
    ring = sorted((p for p in cob["pads"] if p["num"] not in board_extras(cob)),
                  key=lambda p: int(p["num"]))
    ring_map = cob.get("ring_map")

    segments, lengths = [], []
    for i, pcb in enumerate(ring):
        dp = die_pads.get(ring_map[i] if ring_map else int(pcb["num"]) - 1)
        if dp is None:
            continue
        cx, cy, w, h = die_pad_mm(dp, die_bb)
        px, py = to_plot(cob, pcb["gx_mm"], pcb["gy_mm"])

        # Start where the center-to-center ray exits the die pad rectangle.
        dx, dy = px - cx, py - cy
        ts = [abs(half / d) for half, d in ((w / 2, dx), (h / 2, dy)) if d]
        sx, sy = (cx, cy) if not ts else (cx + dx * min(ts), cy + dy * min(ts))

        # End at the center of the PCB pad's die-facing edge, pulled
        # LANDING_INSET_MM inside so the tip sits on the gold. Padring
        # pads point radially — the long axis faces the die — so the
        # die-facing edge is the inner end of the long axis, signed by
        # the toward-die-center direction. (A ray-exit test picks the
        # side edge for corner pads, where the toward-die direction is
        # diagonal, scattering the landings mid-pad.)
        # Pads are drawn at (frot + pad rot) CCW in the plot frame; the
        # landing math wants rr = −(drawn rot): stage 1 rotates the
        # toward-die direction into the pad's local frame with R(rr),
        # stage 2 rotates the landing point back with R(−rr). Invariant
        # under rr → rr + 180 (pad-frame half-turn cancels), so the sign
        # convention of the stored KiCad rot only shifts phase by 180°.
        rr = math.radians(-(frot + pcb["rot_deg"]))
        dist_c = math.hypot(px, py)
        if dist_c:
            nx, ny = -px / dist_c, -py / dist_c
            # Express the toward-die direction in the pad's local frame.
            lx = nx * math.cos(rr) - ny * math.sin(rr)
            ly = nx * math.sin(rr) + ny * math.cos(rr)
            pw, ph = pcb["size_mm"]
            long_len = max(pw, ph)
            inset = max(LANDING_INSET_FRACTION * long_len, LANDING_INSET_MIN_MM)
            if pw >= ph:
                lpt = (math.copysign(pw / 2 - inset, lx), 0.0)
            else:
                lpt = (0.0, math.copysign(ph / 2 - inset, ly))
            # Local edge center → plot frame (rotation by -rr).
            ca, sa = math.cos(rr), -math.sin(rr)
            px += lpt[0] * ca - lpt[1] * sa
            py += lpt[0] * sa + lpt[1] * ca

        segments.append([(sx, sy), (px, py)])
        # Report the drawn wire's length (die pad edge → landing point),
        # not the center-to-center distance.
        lengths.append(math.hypot(px - sx, py - sy))
    return segments, lengths


def two_legends(ax: plt.Axes, die_classes: list[str], pcb_classes: list[str],
                fs: float = 1.0) -> None:
    """Die-net legend and COB-pin legend, stacked below the axes."""
    die = [Patch(facecolor=PAD_COLORS[c][0], edgecolor="black", lw=0.3,
                 label=DIE_CLASS_LABELS[c]) for c in die_classes]
    # COB pins: gold pads rimmed by class, plus the board furniture.
    pcb = [Patch(facecolor=PCB_STYLE["pad"], edgecolor=CLASS_COLORS[c], lw=1.2,
                 label=PCB_CLASS_LABELS[c]) for c in pcb_classes]
    pcb += [
        Patch(facecolor=PCB_STYLE["cu"], edgecolor="none", label="front Cu"),
        Line2D([], [], marker="o", ms=4, mfc=PCB_STYLE["via"], mec="none",
               ls="none", label="via"),
    ]
    # Two legends: add_artist pins the first one before the second call,
    # which would otherwise replace it.
    leg_pcb = ax.legend(handles=pcb, title="COB pin class / board",
                        loc="upper left", bbox_to_anchor=(0, -0.062), ncol=7,
                        fontsize=6 * fs, title_fontsize=6.5 * fs, frameon=False)
    ax.add_artist(leg_pcb)
    ax.legend(handles=die, title="die net class (pads)",
              loc="upper left", bbox_to_anchor=(0, -0.006), ncol=7,
              fontsize=6 * fs, title_fontsize=6.5 * fs, frameon=False)


def build_page(design: dict, cob: dict, bonding: bool,
               img: np.ndarray) -> plt.Figure:
    """Page 2 (placement) or page 3 (bonding) on the shared A4 template.

    fs scales fonts and line widths so the 8.5×10 in reference layout
    shrinks proportionally onto A4. The die data is the frame page 1
    drew it in (GDS-frame designs pass through as-is; display-frame
    ones were converted by render_design), and cob["view_rot"] reflects
    a whole drawn board 180° rotation about the padring origin — used
    when a board is authored opposite to the wanted page view (the
    run-1 boards drawn for ws-run2; the run-2 boards need no rotation).
    img is the die render from load_die_img, shared by both pages.
    """
    die_classes = sorted({classify_net(p["net"]) for p in design["pads"]},
                         key=list(DIE_CLASS_LABELS).index)
    pcb_classes = sorted({net_class(p) for p in cob["pads"]
                          if p["num"] not in board_extras(cob)},
                         key=list(CLASS_COLORS).index)

    pw, ph = A4_W_IN, A4_H_IN
    fs = min(pw / 8.5, ph / 10.0)

    fig = plt.figure(figsize=(pw, ph))
    ax = fig.add_axes(AXES_RECT)
    ax.set_aspect("equal")

    # Final limits first: data-scale linewidths (traces, bond wires)
    # need the applied axes transform, and the draw inside draw_board
    # must see the limits the page is rendered with.
    x0, y0, x1, y1 = board_bounds(cob)
    ax.set_xlim(x0 - 1.2, x1 + 1.2)
    # Callouts hang below the board when the die is drawn GDS-frame (QR
    # bottom-left, so the zoom inset + fiducial label sit low) or the
    # view is rotated; otherwise they sit above.
    if cob.get("view_rot") or design.get("draw_gds_frame"):
        ax.set_ylim(y0 - 2.2, y1 + 1.2)  # callouts hang below the board
    else:
        ax.set_ylim(y0 - 1.2, y1 + 2.2)

    if design.get("img_rot"):
        # GDS-frame render: pages 2-3 draw the die display-frame.
        img = np.rot90(img, 2)
    # Bond labels: ring_map boards get the die pad each COB pad bonds to;
    # the convention boards label physical pad N with die pad N-1.
    ring_map = cob.get("ring_map")
    bond_labels = None
    if ring_map:
        ring = sorted((p for p in cob["pads"] if p["num"] not in board_extras(cob)),
                      key=lambda p: int(p["num"]))
        bond_labels = {p["num"]: str(ring_map[i]) for i, p in enumerate(ring)}
    draw_board(ax, cob, fs, extras=board_extras(cob), bond_labels=bond_labels)
    draw_die(ax, design, fs, img=img)
    lengths = []
    if bonding:
        segments, lengths = wire_segments(design, cob)
        ax.add_collection(LineCollection(
            segments, colors=WIRE_COLOR,
            linewidths=WIRE_DIAMETER_MM * data_pt_per_mm(ax), zorder=4.5))

    # Scale bar outside the top-left board corner.
    sb_x, sb_y = x0, y1 + 0.9
    ax.plot([sb_x, sb_x + 2], [sb_y, sb_y], color="black", lw=1.5 * fs)
    ax.annotate("2 mm", (sb_x + 1, sb_y), textcoords="offset points",
                xytext=(0, 4), ha="center", fontsize=6.5 * fs)

    ax.set_axis_off()

    name, slot = design["name"], design["slot_size"]
    code = name.split("_")[0]
    # Source PCB, for traceability — page 1 comes from the GDS, pages 2-3
    # from this board file.
    pcb_file = Path(cob["source"]).name
    if bonding:
        add_header(fig, f"{code} · bonding diagram",
                   f"{name} · slot {slot} · {pcb_file} · "
                   f"{len(segments)} wires, "
                   f"length {min(lengths):.2f}–{max(lengths):.2f} mm")
        page_num = 3
    else:
        add_header(fig, f"{code} · die placement on PCB",
                   f"{name} · slot {slot} · {pcb_file} · "
                   f"die {design['die_w_um']:.0f}×{design['die_h_um']:.0f} µm")
        # Orientation note in the band between the header rule and the
        # diagram, echoing the fiducial rings drawn below.
        target = qr_fiducial_target(cob)
        note, note_zh = (target["note"], target["note_zh"]) if target \
            else (FIDUCIAL_NOTE_ROCKET, FIDUCIAL_NOTE_ROCKET_ZH)
        fig.text(0.5, (HEADER_RULE_Y + (AXES_RECT[1] + AXES_RECT[3])) / 2,
                 f"{note} / {note_zh}", ha="center",
                 va="center", fontsize=8.5, fontweight="bold",
                 color=FIDUCIAL_COLOR, fontfamily=["DejaVu Sans", *CJK_FAMILIES])
        draw_fiducials(ax, cob, fs, y1, y0, target)
        draw_qr_zoom(fig, ax, design, fs, img, y1, y0,
                     gds_frame=design.get("draw_gds_frame", False))
        page_num = 2
    add_footer(fig, page_num)
    two_legends(ax, die_classes, pcb_classes, fs)
    return fig


def out_dirs(design: dict) -> tuple[Path, Path]:
    """Per-reticle outputs: bonding-diagrams/<reticle>/ PDFs, tmp/<reticle>/pages/ previews.

    Designs extracted before the reticle was stamped default to ws-run1.
    """
    reticle = design.get("reticle", "ws-run1")
    return OUT_DIR / reticle, TMP_ROOT / reticle / "pages"


def to_display_frame(design: dict) -> dict:
    """180°-rotate a GDS-frame design dict into the display frame.

    Pages 2-3 always draw the die display-frame: with the board view
    also rotated 180° (view_rot), the drawn page is a rigid 180° view
    of the physically placed board. Coordinates, x/y extents, and the
    edge classification all rotate; pad numbers and nets are
    frame-independent.
    """
    bb = design["die_bb_um"]
    cx2, cy2 = bb[0] + bb[2], bb[1] + bb[3]
    d = copy.deepcopy(design)
    for p in d["pads"]:
        for k in ("x0_um", "x1_um", "cx_um"):
            p[k] = cx2 - p[k]
        for k in ("y0_um", "y1_um", "cy_um"):
            p[k] = cy2 - p[k]
        p["edge"] = {"T": "B", "B": "T", "L": "R", "R": "L"}.get(
            p.get("edge"), p.get("edge"))
    d["img_rot"] = True  # bg_png stays GDS-frame: flip it at draw time
    return d


def render_design(design: dict, cob: dict, cfg: dict,
                  previews: bool = False) -> Path:
    """Write bonding-diagrams/<reticle>/<name>_<slot>.pdf (3 pages); with
    `previews`, also a 600 dpi PNG of each page."""
    cob["view_rot"] = cfg["view_rotation_deg"] == 180
    # The die's drawn orientation is its seat in the padring footprint
    # (placement, GDS→footprint-local) ⊕ the footprint's own rotation on
    # the board ⊕ the view rotation. When that lands 180° away from the
    # stored (page-1) frame, pages 2-3 need the display-frame conversion;
    # equal frames draw the stored data as-is.
    drawn = (cob.get("die_placement_rotation_deg", 180)
             + cob["padring"]["rot_deg"]
             + cfg["view_rotation_deg"]) % 360
    page1 = cfg["page1_die_rotation_deg"] % 360
    if drawn == 180 and page1 != 180:
        design = to_display_frame(design)
    elif drawn != page1:
        raise SystemExit(
            f"{design['name']}: unsupported orientation combination "
            f"(placement {cob.get('die_placement_rotation_deg')}° + "
            f"footprint {cob['padring']['rot_deg']:.0f}° + view "
            f"{cfg['view_rotation_deg']}° vs page-1 frame "
            f"{cfg['page1_die_rotation_deg']}°)")
    elif drawn == 0:
        # Pages 2-3 draw the die exactly as page 1 (GDS frame): the QR
        # callout must target the bottom-left corner, not top-right.
        design["draw_gds_frame"] = True
    out_dir, page_dir = out_dirs(design)
    out_dir.mkdir(parents=True, exist_ok=True)
    page_dir.mkdir(parents=True, exist_ok=True)
    stem = f"{design['name']}_{design['slot_size']}"

    pages_pdf = page_dir / f"{stem}_pages23.pdf"
    img = load_die_img(design)
    with PdfPages(pages_pdf) as pdf:
        for bonding in (False, True):
            fig = build_page(design, cob, bonding, img)
            pdf.savefig(fig, dpi=PDF_RASTER_DPI)
            if previews:
                tag = "p3" if bonding else "p2"
                fig.savefig(page_dir / f"{stem}_{tag}.png", dpi=600)
            plt.close(fig)

    page1 = build_pinout_page(design)

    out = out_dir / f"{stem}.pdf"
    writer = PdfWriter()
    writer.add_page(page1)
    writer.append(str(pages_pdf))
    with open(out, "wb") as f:
        writer.write(f)

    # p1 preview; p2/p3 save PNGs directly above
    if previews and shutil.which("pdftoppm"):
        subprocess.run(
            ["pdftoppm", "-png", "-r", "600", "-f", "1", "-l", "1", "-singlefile",
             str(out), str(page_dir / f"{stem}_p1")], check=True)
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--designs", nargs="*", default=None,
                    help="design cell names (default: WSLG; with --smoke, "
                         "one of each slot size per reticle)")
    ap.add_argument("--board", help="board id in boards.json — shorthand "
                                    "for --cob tmp/cob/<board>.json")
    ap.add_argument("--pads", type=Path, default=None,
                    help="pads.json (default: the single tmp/<reticle>/"
                         "pads.json; required when several exist)")
    ap.add_argument("--cob", type=Path, default=None,
                    help="COB JSON (default: tmp/cob/<board>.json for "
                         "--board, 1x1 otherwise)")
    ap.add_argument("--smoke", action="store_true",
                    help="render one die of each slot size per reticle on "
                         "every board instead of the full batch — fast "
                         "end-to-end check")
    ap.add_argument("--previews", action="store_true",
                    help="also write a 600 dpi PNG of every page to "
                         "tmp/<reticle>/pages/ (slow — nearly doubles the "
                         "render time)")
    ap.add_argument("--jobs", type=int, default=4,
                    help="designs rendered in parallel (default 4; each "
                         "worker holds a full-size die render in memory)")
    args = ap.parse_args()

    if args.board:
        args.cob = REPO / "tmp" / "cob" / f"{args.board}.json"
    pads_path = find_pads(args.pads or (
        max((REPO / "tmp").glob("*/pads.json"),
            key=lambda p: p.stat().st_mtime)
        if args.smoke and args.pads is None else None))
    designs = json.loads(pads_path.read_text())
    if args.designs is None:
        args.designs = [] if args.smoke else DEFAULT_DESIGNS
    if args.designs:
        designs = [d for d in designs if d["name"] in args.designs]
    elif args.smoke:
        picked: set[tuple[str, str]] = set()
        smoke: list[dict] = []
        for d in designs:
            key = (d.get("reticle", "ws-run1"), d["slot_size"])
            if key not in picked:
                picked.add(key)
                smoke.append(d)
        designs = smoke
        print(f"smoke test: {[d['name'] for d in designs]}")
    if not designs:
        raise SystemExit(f"no matching designs in {pads_path} "
                         "— run extract_dies.py first")

    cob_paths = [args.cob or DEFAULT_COB]
    if args.smoke and not (args.board or args.cob):
        cob_paths = [REPO / "tmp" / "cob" / f"{bid}.json"
                     for bid in load_boards()]
    jobs = []
    for cob_path in cob_paths:
        cob = json.loads(cob_path.read_text())
        jobs += board_jobs(cob, designs)
    if args.jobs <= 1 or len(jobs) <= 1:
        for job in jobs:
            print(f"wrote {render_design(*job, previews=args.previews)}")
    else:
        # Workers re-import this module, so hand them this run's stamp —
        # every page of a batch must carry the same timestamp.
        with ProcessPoolExecutor(max_workers=min(args.jobs, len(jobs)),
                                 initializer=_set_stamp,
                                 initargs=(GENERATED_STAMP,)) as pool:
            futures = [pool.submit(render_design, *job, previews=args.previews)
                       for job in jobs]
            for future in as_completed(futures):
                print(f"wrote {future.result()}", flush=True)
    print(f"{len(jobs)} PDF(s) written")


def _set_stamp(stamp: str) -> None:
    global GENERATED_STAMP
    GENERATED_STAMP = stamp


def board_jobs(cob: dict, designs: list[dict]) -> list[tuple]:
    """The designs that belong on this board, as render_design
    (design, cob, cfg) argument tuples; the rest are SKIPped with the
    reason."""
    ring = [p for p in cob["pads"] if p["num"] not in board_extras(cob)]
    # Die must physically fit the board's die site: parse stamps the
    # asserted boards.json site; fall back to the smallest F.Mask opening
    # rect (the cavity the die drops into) for un-stamped COB JSONs. Pad
    # count alone can't catch the wrong board — the 1x0.5 and 0.5x1 rings
    # both have 72 pads; only the cavity shape differs (wide vs tall).
    site = cob.get("die_site_mm")
    if site:
        cavity = (site[0], site[1])
    else:
        cavity = None
        for s in cob["graphics"].get("F.Mask", []):
            if s["type"] == "rect" and "start" in s:
                w = abs(s["end"][0] - s["start"][0])
                h = abs(s["end"][1] - s["start"][1])
                if cavity is None or w * h < cavity[0] * cavity[1]:
                    cavity = (w, h)
    # Knowledgebase routing: a die claimed by name in another board's
    # "designs" renders only there; otherwise only the board serving its
    # slot may take it. Claims are scoped to the die's wafer run — every
    # run re-spins each slot board (run-1 "1x1" vs run-2 "run2-1x1") —
    # and geometry alone can't disambiguate them (MOSB's 74-pad die
    # fits the 1x1 site too).
    boards_kb = load_boards()
    this_board = cob.get("board")

    def serves_run(e: dict, reticle: str) -> bool:
        declared = e.get("reticles")
        return not declared or reticle in declared

    jobs = []
    for design in designs:
        reticle = design.get("reticle", "ws-run1")
        claims = [bid for bid, e in boards_kb.items()
                  if serves_run(e, reticle)
                  and design["name"] in e.get("designs", ())]
        if claims and this_board not in claims:
            print(f"SKIP {design['name']}: claimed by board {claims[0]}")
            continue
        if not claims:
            slot_claims = [bid for bid, e in boards_kb.items()
                           if serves_run(e, reticle)
                           and e.get("slot") == design["slot_size"]]
            if slot_claims and this_board not in slot_claims:
                print(f"SKIP {design['name']}: slot {design['slot_size']} "
                      f"served by board {slot_claims[0]}")
                continue
        if len(design["pads"]) != len(ring):
            print(f"SKIP {design['name']}: pad count mismatch "
                  f"(die {len(design['pads'])} vs COB {len(ring)})")
            continue
        try:
            pinout_pdf_for(design)
        except SystemExit as e:
            print(f"SKIP {design['name']}: {e}")
            continue
        dw, dh = design["die_w_um"] / 1000.0, design["die_h_um"] / 1000.0
        if cavity and (dw > cavity[0] + 0.2 or dh > cavity[1] + 0.2):
            print(f"SKIP {design['name']}: slot {design['slot_size']} die "
                  f"{dw:.2f}×{dh:.2f} mm does not fit die site "
                  f"{cavity[0]:.2f}×{cavity[1]:.2f} mm — wrong board")
            continue
        jobs.append((design, cob, run_config(
            design.get("reticle", "ws-run1"), design["name"])))
    return jobs


if __name__ == "__main__":
    main()
