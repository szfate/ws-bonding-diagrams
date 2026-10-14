"""Board knowledgebase: which kicad_pcb (at which commit) renders which dies.

boards.json is the single source of truth for board facts the diagrams
need and cannot safely derive each run: the source repo + pinned git rev,
the bond-ring size, the mechanical (non-bond) pad numbers, and the
QR-alignment convention. Geometry that can be re-derived from the kicad
file (pad positions, cavity shape) is *not* stored here — instead the
pinned expectations (ring_count, die_site_mm) are asserted against the
parsed result so a drifted board file fails loudly at parse time.

A board serves either a whole die slot ("slot") or specific dies
("designs"); die-specific boards win over slot boards at resolve time,
and two boards claiming the same die or slot is a hard error.

Retrieval is per-file: a repo is cloned once into tmp/repos/ with
--filter=blob:none (history and trees, no file contents), and each
board's .kicad_pcb is checked out at its pinned rev on demand — the
.kicad_pcb format embeds its footprints, so one file is all a render
needs. Its .kicad_pro is checked out beside it: the design rules in it
decide how KiCad refills the zones. A "git" field naming an existing local directory is used in
place of a clone, with HEAD required to match the pinned rev and the
board file required to be clean (override: --allow-dirty, which flags
the render outputs as untraceable).

Usage:
    from boards import load_boards, resolve_board, fetch_pcb
    boards = load_boards()
    board_id, entry = resolve_board(boards, slot="0.5x0.5")
    pcb_path, meta = fetch_pcb(entry)
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parent
BOARDS_JSON = REPO / "boards.json"
REPO_CACHE = REPO / "tmp" / "repos"
REFILL_DIR = REPO / "tmp" / "refill"
KICAD_CLI_MACOS = Path("/Applications/KiCad/KiCad.app/Contents/MacOS/kicad-cli")

REQUIRED_FIELDS = ("git", "rev", "pcb", "ring_count", "extra_nums",
                   "qr_alignment", "die_site_mm")
QR_KINDS = ("rocket", "copper-circle", "silk-circle")


def find_pads(explicit: Path | None = None) -> Path:
    """Resolve the pads file: tmp/<reticle>/pads.json for the single
    extracted reticle, or an explicit --pads path.

    Extraction writes per-reticle intermediates so die names can never
    clash across reticles; with several extracted at once the caller
    must disambiguate.
    """
    if explicit is not None:
        return explicit
    candidates = sorted((REPO / "tmp").glob("*/pads.json"))
    if len(candidates) == 1:
        return candidates[0]
    if not candidates:
        raise SystemExit("no tmp/<reticle>/pads.json — run extract_dies.py first")
    raise SystemExit("multiple reticles extracted: "
                     + ", ".join(c.parent.name for c in candidates)
                     + " — pass --pads tmp/<reticle>/pads.json")


def load_boards(path: Path = BOARDS_JSON) -> dict:
    """Load and validate boards.json."""
    data = json.loads(path.read_text())
    boards = data.get("boards")
    if not isinstance(boards, dict) or not boards:
        raise SystemExit(f"{path}: no \"boards\" object")
    for board_id, entry in boards.items():
        missing = [f for f in REQUIRED_FIELDS if f not in entry]
        if missing:
            raise SystemExit(f"{path}: board {board_id!r} missing {missing}")
        if "slot" not in entry and not entry.get("designs"):
            raise SystemExit(f"{path}: board {board_id!r} serves nothing — "
                             f"set \"slot\" and/or \"designs\"")
        if entry["qr_alignment"] not in QR_KINDS:
            raise SystemExit(f"{path}: board {board_id!r}: qr_alignment must "
                             f"be one of {QR_KINDS}")
        reticles = entry.get("reticles")
        if reticles is not None and (
                not isinstance(reticles, list) or not reticles
                or not all(isinstance(r, str) for r in reticles)):
            raise SystemExit(f"{path}: board {board_id!r}: \"reticles\" must "
                             f"be a non-empty list of reticle names")
    return boards


def resolve_board(boards: dict, *, board: str | None = None,
                  design: str | None = None, slot: str | None = None,
                  reticle: str | None = None) -> tuple[str, dict]:
    """Pick the board entry for a board id, a die, or a die slot.

    Precedence: explicit board id > die name in entry "designs" > slot
    match. Ambiguity at any level is a hard error — a wrong guess here
    prints as a wrong factory diagram.

    reticle ("ws-run1"/"ws-run2") scopes the claim search to boards
    serving that wafer run: each run re-spins every slot board, so a
    slot like "1x1" is claimed once per run. Entries without a
    "reticles" list serve every run.
    """
    def serves(e: dict) -> bool:
        declared = e.get("reticles")
        return reticle is None or not declared or reticle in declared

    if board is not None:
        if board not in boards:
            raise SystemExit(f"unknown board {board!r} — "
                             f"known: {sorted(boards)}")
        return board, boards[board]

    if design is not None:
        claims = [bid for bid, e in boards.items() if serves(e)
                  and design in e.get("designs", ())]
        if len(claims) > 1:
            raise SystemExit(f"die {design!r} claimed by boards {claims} — "
                             f"disambiguate boards.json")
        if claims:
            return claims[0], boards[claims[0]]

    if slot is not None:
        claims = [bid for bid, e in boards.items()
                  if serves(e) and e.get("slot") == slot]
        if len(claims) > 1:
            raise SystemExit(f"slot {slot!r} served by boards {claims} — "
                             f"give one of them an explicit \"designs\" list")
        if claims:
            return claims[0], boards[claims[0]]

    raise SystemExit(f"no board for design={design!r} slot={slot!r} "
                     f"reticle={reticle!r} — add one to boards.json")


def _git(args: list[str], cwd: Path | None = None) -> str:
    """Run git, returning stdout; SystemExit with stderr on failure."""
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True,
                          text=True)
    if proc.returncode != 0:
        where = f" in {cwd}" if cwd else ""
        raise SystemExit(f"git {' '.join(args)}{where} failed: "
                         f"{proc.stderr.strip()}")
    return proc.stdout.strip()


def _slug(url: str) -> str:
    name = Path(url.rstrip("/")).name
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", name.removesuffix(".git"))


def fetch_pcb(entry: dict, *, allow_dirty: bool = False
              ) -> tuple[Path, dict]:
    """Materialize entry["pcb"] at entry["rev"]; return (path, meta).

    Local-directory "git": use the checkout in place after verifying
    HEAD == rev and the board file is clean. URL "git": per-repo
    blob:none clone cache in tmp/repos/, path-limited checkout at rev.

    meta carries {"rev", "dirty"} for the render outputs' traceability.
    """
    src = entry["git"]
    rev = entry["rev"]
    meta = {"rev": rev, "dirty": False}

    if Path(src).expanduser().is_dir():
        repo = Path(src).expanduser()
        head = _git(["rev-parse", "HEAD"], cwd=repo)
        if head != rev:
            raise SystemExit(
                f"{repo} is at {head[:10]}, boards.json pins {rev[:10]} — "
                f"checkout the pinned rev (or bump boards.json)")
        dirty = _git(["status", "--porcelain", "--", entry["pcb"]],
                     cwd=repo)
        if dirty:
            if not allow_dirty:
                raise SystemExit(
                    f"{entry['pcb']} has uncommitted changes in {repo} — "
                    f"the render would not match the pinned rev; commit "
                    f"(or pass --allow-dirty to render untraced)")
            meta["dirty"] = True
            print(f"WARN: {entry['pcb']} dirty in local checkout — "
                  f"render is untraced against rev {rev[:10]}")
        return repo / entry["pcb"], meta

    cache = REPO_CACHE / _slug(src)
    if not (cache / ".git").exists():
        cache.parent.mkdir(parents=True, exist_ok=True)
        print(f"cloning {src} (blob:none) into {cache}")
        _git(["clone", "--filter=blob:none", "--no-checkout", src,
              str(cache)])
    if subprocess.run(["git", "rev-parse", "--verify", "--quiet", rev],
                      cwd=cache).returncode != 0:
        print(f"fetching pinned rev {rev[:10]} from origin")
        _git(["fetch", "origin", rev], cwd=cache)
    # Path-limited checkout: pulls only this board's blobs from the
    # promisor remote. Idempotent for repeat runs at the same rev.
    # The .kicad_pro comes along because it holds the board's design
    # rules: opened or refilled without it, KiCad pours the zones with
    # its default clearances, not the ones the board is fabricated with.
    paths = [entry["pcb"]]
    pro = str(Path(entry["pcb"]).with_suffix(".kicad_pro"))
    if _git(["ls-tree", "--name-only", rev, "--", pro], cwd=cache):
        paths.append(pro)
    _git(["checkout", "--quiet", rev, "--", *paths], cwd=cache)
    return cache / entry["pcb"], meta


def refill_pcb(pcb_path: Path, name: str) -> Path:
    """Refill the board's zones with KiCad; return the refilled copy.

    A board saved without refilling carries stale pour polygons (the
    pour no longer follows the tracks it was filled around). The copy
    lives in tmp/refill/<name>/ — the source file is never touched —
    next to a copy of the .kicad_pro beside pcb_path, which holds the
    clearance rules the fill depends on.
    """
    cli = shutil.which("kicad-cli") or (
        str(KICAD_CLI_MACOS) if KICAD_CLI_MACOS.exists() else None)
    if not cli:
        raise SystemExit("--refill needs KiCad's kicad-cli on PATH")
    out_dir = REFILL_DIR / name
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / pcb_path.name
    shutil.copyfile(pcb_path, out)

    pro = pcb_path.with_suffix(".kicad_pro")
    pro_out = out.with_suffix(".kicad_pro")
    pro_out.unlink(missing_ok=True)
    if pro.exists():
        shutil.copyfile(pro, pro_out)
    else:
        print(f"WARN: no {pro.name} for {name} — refilling with KiCad's "
              f"default design rules")

    proc = subprocess.run(
        [cli, "pcb", "drc", "--refill-zones", "--save-board",
         "-o", str(out_dir / "drc.rpt"), str(out)],
        capture_output=True, text=True)
    if proc.returncode != 0:
        raise SystemExit(f"kicad-cli zone refill failed for {name}: "
                         f"{(proc.stderr or proc.stdout).strip()}")
    return out
