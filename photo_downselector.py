#!/usr/bin/env python3
"""Photo Downselector — find near-duplicate shots, keep the best, back up the rest.

Point it at a folder of photos. It fingerprints every image (perceptual hashes +
capture time), then walks you through two review steps: first a window of the
distinct one-off shots (all pre-favorited — un-favorite any you don't want), then
each group of look-alikes side by side so you pick the keeper(s). Favorites move to
"best photos", the rest to "backup photos". Nothing is ever deleted, and every run
is undoable via a move log.

Run:  python3 photo_downselector.py

The module is split into a pure-logic engine (Scanner / Fingerprinter / Grouper /
FileMover — no Qt imports) and a Qt GUI layer, so the engine can be unit-tested
headlessly.
"""
from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

BEST_DIR_NAME = "best photos"
BACKUP_DIR_NAME = "backup photos"
MOVE_LOG_NAME = ".downselector_moves.json"
CACHE_DIR_NAME = ".downselector_cache"

# Extensions we hash and group.
HASHABLE_EXTS = {".jpg", ".jpeg", ".png"}
# Extensions we can't (yet) render/hash — reported and left untouched in the
# source folder (Qt can't draw HEIC, so they'd show as broken tiles).
PASSTHROUGH_EXTS = {".heic", ".heif"}
ALL_IMAGE_EXTS = HASHABLE_EXTS | PASSTHROUGH_EXTS

# Grouping, rule 1 — near-identical "burst" frames: combined pHash + dHash
# Hamming distance at or below this joins a group.
BURST_DISTANCE = 22
THRESHOLD_DEFAULT = BURST_DISTANCE  # kept as the name engine callers/tests use

# Grouping is complete-linkage (see group_fingerprints), so a group is already a
# tight clump of mutually-similar frames. A clump larger than this is then split
# "down the middle" by capture time, recursively, into balanced sub-clumps until
# every piece is this size or smaller — so a long burst of near-identical frames
# becomes several reasonably-numbered groups (mostly <= 4) instead of one wall of
# thumbnails. It's fine that two such sub-clumps look alike; they stay a sane size.
GROUP_SPLIT_MAX = 5

# Grouping, rule 2 — "same scene, subject moved/re-framed": perceptual hashes
# miss these (the luminance layout shifts when the subject moves), so we add a
# colour signal gated by matching orientation. The colour signal alone overlaps
# between "same subject moved" and "different shot, shared palette", so on its
# own it chains unrelated frames across a whole concert into one blob. Capture-
# time proximity is what tells the two apart, so the rule is TWO-TIER by the gap
# between the two frames:
#   • near tier (gap <= SCENE_NEAR_GAP): a reframing burst, so colour is loose.
#   • far tier (gap <= SCENE_FAR_GAP): only a STRONG colour match links, so a
#     same-framing shot taken a minute+ later still groups without a merely
#     shared palette chaining the whole set.
#   • beyond SCENE_FAR_GAP: never linked by colour.
# (If either photo lacks a capture time we fall back to the near-tier cutoffs on
# colour alone.) These cutoffs are deliberately loose because complete-linkage
# bounds a group's spread; tuned on the real Rickshaw sets so Bulk's blob breaks
# into mostly groups of <= 4 while genuinely-alike scenes stay together.
SCENE_NEAR_GAP = 40.0       # s: same-burst tier, looser colour cutoffs
SCENE_LAYOUT_MIN = 0.52     # near-tier coarse RGB layout corr (COLOR_LAYOUT_GRID²·3)
SCENE_HIST_MIN = 0.42       # near-tier HSV histogram correlation
SCENE_FAR_GAP = 150.0       # s: outer tier, strong colour only
SCENE_FAR_LAYOUT_MIN = 0.78 # far-tier coarse RGB layout correlation
SCENE_FAR_HIST_MIN = 0.78   # far-tier HSV histogram correlation
COLOR_LAYOUT_GRID = 12    # downscale edge for the coarse colour-layout vector

HASH_THUMB_SIZE = 256   # downscale target before hashing
DISPLAY_THUMB_SIZE = 1000  # cached thumbnail long edge for the grid


# ---------------------------------------------------------------------------
# Filename naming
# ---------------------------------------------------------------------------

def sanitize_name(raw: str) -> str:
    """Turn free text like 'Stefan Guitar!' into a safe stem like 'stefan_guitar'.

    Lowercases, collapses whitespace/punctuation to single underscores, strips
    anything that isn't a-z/0-9/_/-. Returns '' if nothing usable remains.
    """
    s = raw.strip().lower()
    s = re.sub(r"[^a-z0-9]+", "_", s)   # non-alnum runs -> single underscore
    s = re.sub(r"_+", "_", s).strip("_")
    return s


def unique_destination(dest_dir: Path, stem: str, ext: str) -> Path:
    """Return a path inside dest_dir for <stem><ext> that doesn't collide.

    Appends _2, _3, ... until free. ext includes the leading dot.
    """
    candidate = dest_dir / f"{stem}{ext}"
    if not candidate.exists():
        return candidate
    i = 2
    while True:
        candidate = dest_dir / f"{stem}_{i}{ext}"
        if not candidate.exists():
            return candidate
        i += 1


# ---------------------------------------------------------------------------
# Scanner
# ---------------------------------------------------------------------------

def scan_folder(folder: Path) -> tuple[list[Path], list[Path]]:
    """Scan a folder (non-recursive) for images.

    Returns (hashable, passthrough): hashable images to fingerprint/group, and
    passthrough images (HEIC) that bypass grouping. Sub-folders (including the
    app's own best/backup/cache output folders) and dotfiles are skipped — but
    if you point *directly* at an output folder, its images are still scanned.
    """
    folder = Path(folder)
    hashable: list[Path] = []
    passthrough: list[Path] = []
    try:
        entries = sorted(folder.iterdir())
    except OSError as exc:
        raise OSError(f"Can't read folder: {exc}") from exc
    for entry in entries:
        if not entry.is_file():
            continue
        if entry.name.startswith("."):
            continue
        ext = entry.suffix.lower()
        if ext in HASHABLE_EXTS:
            hashable.append(entry)
        elif ext in PASSTHROUGH_EXTS:
            passthrough.append(entry)
    return hashable, passthrough


# ---------------------------------------------------------------------------
# Fingerprinter
# ---------------------------------------------------------------------------

@dataclass
class Fingerprint:
    """Everything we know about one image, used for grouping and display."""
    path: Path
    phash: int           # 64-bit perceptual hash as int
    dhash: int           # 64-bit difference hash as int
    taken: Optional[datetime]  # EXIF capture time, if any
    thumb_path: Optional[Path] = None  # cached display thumbnail
    error: Optional[str] = None
    # Colour signals for the wider "same scene" rule. Optional so synthetic
    # fingerprints (tests) and legacy caches without them still work — when
    # absent, only the pHash burst rule applies.
    color_layout: Optional["object"] = None  # coarse RGB layout (np.float32[])
    color_hist: Optional["object"] = None    # HSV histogram (np.float32[])
    aspect: Optional[float] = None           # width / height


def _hamming(a: int, b: int) -> int:
    return bin(a ^ b).count("1")


def fingerprint_distance(a: Fingerprint, b: Fingerprint) -> int:
    """Combined pHash + dHash Hamming distance between two fingerprints."""
    return _hamming(a.phash, b.phash) + _hamming(a.dhash, b.dhash)


def _layout_corr(a, b) -> float:
    """Correlation of two coarse colour-layout vectors (already z-normalized,
    so a mean-of-products is their Pearson correlation)."""
    import numpy as np
    return float(np.dot(a, b) / len(a))


def _hist_corr(a, b) -> float:
    """Pearson correlation of two colour histograms."""
    import numpy as np
    am, bm = a - a.mean(), b - b.mean()
    denom = float(np.linalg.norm(am) * np.linalg.norm(bm)) + 1e-6
    return float(np.dot(am, bm) / denom)


def _orientation(aspect: Optional[float]) -> Optional[str]:
    if aspect is None:
        return None
    if 0.8 <= aspect <= 1.25:
        return "sq"            # square-ish; matches either portrait or landscape
    return "land" if aspect > 1.25 else "port"


def _same_orientation(a: Fingerprint, b: Fingerprint) -> bool:
    oa, ob = _orientation(a.aspect), _orientation(b.aspect)
    if oa is None or ob is None:
        return True            # unknown aspect: don't block on orientation
    return oa == "sq" or ob == "sq" or oa == ob


def scene_similar(a: Fingerprint, b: Fingerprint) -> bool:
    """Wider "same scene, subject moved" rule, two-tier by capture-time gap.

    Orientation must match and both colour signals must correlate above the
    tier's cutoffs. Within SCENE_NEAR_GAP the frames are treated as one burst,
    so the cutoffs are loose; out to SCENE_FAR_GAP only a STRONG colour match
    links them, so a same-framing shot taken a minute+ later still groups
    without a merely shared palette chaining the whole set. Beyond SCENE_FAR_GAP
    colour never links. When either capture time is unknown the near-tier
    cutoffs decide on colour alone. Returns False whenever either fingerprint
    lacks colour data (so the burst rule alone decides)."""
    if (a.color_layout is None or b.color_layout is None
            or a.color_hist is None or b.color_hist is None):
        return False
    if not _same_orientation(a, b):
        return False
    lay = _layout_corr(a.color_layout, b.color_layout)
    his = _hist_corr(a.color_hist, b.color_hist)
    if a.taken is not None and b.taken is not None:
        gap = abs((a.taken - b.taken).total_seconds())
        if gap > SCENE_FAR_GAP:
            return False
        if gap > SCENE_NEAR_GAP:
            return lay >= SCENE_FAR_LAYOUT_MIN and his >= SCENE_FAR_HIST_MIN
    return lay >= SCENE_LAYOUT_MIN and his >= SCENE_HIST_MIN


class Fingerprinter:
    """Computes perceptual hashes, capture time, and cached thumbnails.

    Results are cached to disk keyed by (path, mtime, size) so re-running on the
    same folder is fast. Heavy imports (PIL/imagehash) happen lazily so the pure
    naming/scan helpers can be imported without them.
    """

    def __init__(self, cache_dir: Path):
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._index_path = self.cache_dir / "hashes.json"
        self._index: dict[str, dict] = self._load_index()

    def _load_index(self) -> dict:
        try:
            return json.loads(self._index_path.read_text())
        except (OSError, ValueError):
            return {}

    def _save_index(self) -> None:
        try:
            self._index_path.write_text(json.dumps(self._index))
        except OSError:
            pass

    @staticmethod
    def _cache_key(path: Path) -> str:
        st = path.stat()
        return f"{path.resolve()}|{int(st.st_mtime)}|{st.st_size}"

    def fingerprint(self, path: Path) -> Fingerprint:
        path = Path(path)
        try:
            key = self._cache_key(path)
        except OSError as exc:
            return Fingerprint(path, 0, 0, None, error=str(exc))

        cached = self._index.get(str(path.resolve()))
        if cached and cached.get("key") == key:
            thumb = Path(cached["thumb"]) if cached.get("thumb") else None
            # Reuse the cache only if the thumbnail still exists and is at least
            # as large as the current display size. Otherwise fall through to
            # regenerate it (the hashes come out identical, so this only costs a
            # one-time decode after a DISPLAY_THUMB_SIZE bump).
            has_color = ("layout" in cached and "hist" in cached
                         and "aspect" in cached)
            thumb_ok = (thumb is not None and thumb.exists()
                        and cached.get("thumb_size", 0) >= DISPLAY_THUMB_SIZE
                        and has_color)
            if thumb_ok:
                import numpy as np
                taken = (datetime.fromisoformat(cached["taken"])
                         if cached.get("taken") else None)
                return Fingerprint(
                    path,
                    int(cached["phash"], 16),
                    int(cached["dhash"], 16),
                    taken,
                    thumb_path=thumb,
                    color_layout=np.asarray(cached["layout"], dtype=np.float32),
                    color_hist=np.asarray(cached["hist"], dtype=np.float32),
                    aspect=cached.get("aspect"),
                )

        return self._compute(path, key)

    def _compute(self, path: Path, key: str) -> Fingerprint:
        # Lazy heavy imports.
        import imagehash
        import numpy as np
        from PIL import Image, ImageOps

        try:
            with Image.open(path) as im:
                im = ImageOps.exif_transpose(im)
                taken = _read_exif_datetime(im)
                w, h = im.size
                aspect = (w / h) if h else 1.0

                # Hash off a grayscale, normalized downscale so exposure/color
                # shifts don't break matches.
                hash_src = im.convert("L")
                hash_src.thumbnail((HASH_THUMB_SIZE, HASH_THUMB_SIZE))
                phash = imagehash.phash(hash_src)
                dhash = imagehash.dhash(hash_src)

                # Colour signals for the wider "same scene" rule.
                rgb = im.convert("RGB")
                layout = _compute_color_layout(rgb, np)
                hist = _compute_color_hist(im, np)

                # Display thumbnail (color), cached to disk.
                thumb = rgb.copy()
                thumb.thumbnail((DISPLAY_THUMB_SIZE, DISPLAY_THUMB_SIZE))
                thumb_path = self.cache_dir / (
                    _safe_cache_filename(path) + ".jpg")
                thumb.save(thumb_path, "JPEG", quality=85)
        except Exception as exc:  # noqa: BLE001 - corrupt/unreadable are non-fatal
            return Fingerprint(path, 0, 0, None, error=str(exc))

        phash_int = int(str(phash), 16)
        dhash_int = int(str(dhash), 16)
        self._index[str(path.resolve())] = {
            "key": key,
            "phash": f"{phash_int:016x}",
            "dhash": f"{dhash_int:016x}",
            "taken": taken.isoformat() if taken else None,
            "thumb": str(thumb_path),
            "thumb_size": DISPLAY_THUMB_SIZE,
            "layout": layout.tolist(),
            "hist": hist.tolist(),
            "aspect": aspect,
        }
        self._save_index()
        return Fingerprint(path, phash_int, dhash_int, taken,
                           thumb_path=thumb_path, color_layout=layout,
                           color_hist=hist, aspect=aspect)


def _safe_cache_filename(path: Path) -> str:
    """A filesystem-safe, collision-resistant cache basename for a source path."""
    import hashlib
    digest = hashlib.sha1(str(path.resolve()).encode("utf-8")).hexdigest()[:16]
    return f"{path.stem}_{digest}"


def _compute_color_layout(rgb_image, np):
    """Coarse spatial colour signature: a tiny RGB grid, z-normalized so overall
    brightness/contrast cancel out. Robust to a subject moving within the frame
    while still separating different compositions."""
    small = rgb_image.resize((COLOR_LAYOUT_GRID, COLOR_LAYOUT_GRID))
    v = np.asarray(small, dtype=np.float32).reshape(-1)
    return (v - v.mean()) / (v.std() + 1e-6)


def _compute_color_hist(image, np):
    """Normalized HSV histogram (8×4×4 bins) — the scene's colour palette,
    independent of where things sit in the frame."""
    hsv = np.asarray(image.convert("HSV").resize((128, 128)),
                     dtype=np.float32).reshape(-1, 3)
    hist = np.histogramdd(
        hsv, bins=(8, 4, 4),
        range=((0, 255), (0, 255), (0, 255)))[0].reshape(-1)
    return (hist / (hist.sum() + 1e-6)).astype(np.float32)


def _read_exif_datetime(im) -> Optional[datetime]:
    """Pull DateTimeOriginal (or DateTime) from EXIF; None if absent/unparseable."""
    try:
        exif = im.getexif()
    except Exception:  # noqa: BLE001
        return None
    if not exif:
        return None
    # 36867 = DateTimeOriginal, 306 = DateTime.
    for tag in (36867, 306):
        value = exif.get(tag)
        if not value:
            # DateTimeOriginal lives in the Exif IFD on some files.
            try:
                value = exif.get_ifd(0x8769).get(tag)  # 0x8769 = Exif IFD
            except Exception:  # noqa: BLE001
                value = None
        if value:
            try:
                return datetime.strptime(str(value), "%Y:%m:%d %H:%M:%S")
            except ValueError:
                continue
    return None


# ---------------------------------------------------------------------------
# Grouper
# ---------------------------------------------------------------------------

@dataclass
class Group:
    """A set of fingerprints judged to be the same shot."""
    members: list[Fingerprint]

    @property
    def is_singleton(self) -> bool:
        return len(self.members) == 1

    @property
    def earliest(self) -> datetime:
        times = [m.taken for m in self.members if m.taken]
        return min(times) if times else datetime.max


def _grouping_linked(a: Fingerprint, b: Fingerprint, threshold: int) -> bool:
    """Two frames belong to the same shot when they are either near-identical
    burst frames (combined pHash+dHash distance <= threshold) or the wider
    colour-based scene_similar() rule links them (same scene, subject moved)."""
    return fingerprint_distance(a, b) <= threshold or scene_similar(a, b)


def _bisect_oversized(members: list[Fingerprint]) -> list[list[Fingerprint]]:
    """Recursively split a time-ordered clump down the middle until every piece
    is <= GROUP_SPLIT_MAX. The members are already sorted by capture time, so
    each half is a contiguous, temporally-tight sub-clump — the most-alike frames
    stay together. A clump of 12 becomes 6+6; a 29 becomes seven groups of 3-4."""
    if len(members) <= GROUP_SPLIT_MAX:
        return [members]
    mid = len(members) // 2
    return _bisect_oversized(members[:mid]) + _bisect_oversized(members[mid:])


def group_fingerprints(fps: list[Fingerprint], threshold: int) -> list[Group]:
    """Cluster fingerprints into groups of the same shot via greedy
    COMPLETE-LINKAGE, then split any oversized clump down the middle.

    A frame joins an existing group only when it is similar (_grouping_linked)
    to *every* frame already in that group, otherwise it starts its own group.
    This keeps a group a tight clump of mutually-alike frames, unlike single-
    linkage union-find where A→B→C…→Z chains the two ends into one group even
    when they look nothing alike (a whole 33-second concert burst collapsing into
    one blob of 29). The trade-off: a scene whose frames are not all mutually
    similar splits into the sub-clumps that are (e.g. a performer's left-facing
    shots vs their forward shots) — which is what "group only things that are
    actually alike" means. A clump that is still large (many near-identical
    frames) is then bisected by capture time into balanced, reasonably-numbered
    groups (see _bisect_oversized), so review never shows one huge group.

    Frames are processed in capture-time order (missing times last), so members
    accumulate already time-sorted; groups are returned sorted by capture time.
    Greedy and order-dependent, which is fine for time-ordered bursts and keeps
    the result deterministic.
    """
    def member_key(fp: Fingerprint):
        return (fp.taken or datetime.max, fp.path.name)

    ordered = sorted((fp for fp in fps if fp.error is None), key=member_key)
    group_members: list[list[Fingerprint]] = []
    for fp in ordered:
        for members in group_members:
            if all(_grouping_linked(fp, m, threshold) for m in members):
                members.append(fp)
                break
        else:
            group_members.append([fp])

    groups = [Group(piece)
              for members in group_members
              for piece in _bisect_oversized(members)]
    groups.sort(key=lambda g: (g.earliest, g.members[0].path.name))
    return groups


# ---------------------------------------------------------------------------
# FileMover
# ---------------------------------------------------------------------------

@dataclass
class MoveRecord:
    src: str
    dst: str


class FileMover:
    """Moves files into best/backup folders and records every move for undo.

    All photos end up in one of the two folders — nothing is deleted. The move
    log lives in the source folder so a run can be fully reversed later.
    """

    def __init__(self, source_folder: Path):
        self.source = Path(source_folder)
        self.best_dir = self.source / BEST_DIR_NAME
        self.backup_dir = self.source / BACKUP_DIR_NAME
        self.log_path = self.source / MOVE_LOG_NAME
        self._records: list[MoveRecord] = []
        self.failures: list[str] = []  # human-readable "name: reason" strings

    def _ensure_dirs(self) -> None:
        self.best_dir.mkdir(exist_ok=True)
        self.backup_dir.mkdir(exist_ok=True)

    def promote_to_best(self, src: Path, new_name: str = "") -> Optional[Path]:
        """Move one file into 'best photos', optionally renaming it."""
        self._ensure_dirs()
        src = Path(src)
        stem = sanitize_name(new_name) or src.stem
        dst = unique_destination(self.best_dir, stem, src.suffix)
        return self._move(src, dst)

    def send_to_backup(self, src: Path) -> Optional[Path]:
        """Move one file into 'backup photos', keeping its original name."""
        self._ensure_dirs()
        src = Path(src)
        dst = unique_destination(self.backup_dir, src.stem, src.suffix)
        return self._move(src, dst)

    def apply_group_decision(self, members: list[Fingerprint],
                             chosen: Fingerprint, new_name: str = "") -> None:
        """Keeper -> best (optional rename); all other members -> backup."""
        self.promote_to_best(chosen.path, new_name)
        for fp in members:
            if fp.path != chosen.path:
                self.send_to_backup(fp.path)

    def apply_multi_decision(self, members: list[Fingerprint],
                             keepers: list[Fingerprint],
                             new_name: str = "") -> None:
        """Each keeper -> best; all other members -> backup. When a name is
        given and more than one keeper is kept, the keepers are numbered
        name_1, name_2, … name_n (so a batch reads as an explicit sequence
        rather than name / name_2 / name_3). A single keeper, or no typed name,
        keeps the bare name (or the original stems). Promote keepers first so
        they claim the nicely-named slots."""
        keeper_paths = {k.path for k in keepers}
        base = sanitize_name(new_name)
        if base and len(keepers) > 1:
            for i, k in enumerate(keepers, start=1):
                self.promote_to_best(k.path, f"{base}_{i}")
        else:
            for k in keepers:
                self.promote_to_best(k.path, new_name)
        for fp in members:
            if fp.path not in keeper_paths:
                self.send_to_backup(fp.path)

    def apply_all_to_backup(self, members: list[Fingerprint]) -> None:
        """Send every member of a group to backup; none promoted to best."""
        for fp in members:
            self.send_to_backup(fp.path)

    def _move(self, src: Path, dst: Path) -> Optional[Path]:
        """Move one file, recording it for undo. A failure is captured in
        self.failures and returns None instead of raising, so one bad file
        never aborts a group (or the whole run)."""
        import shutil
        try:
            shutil.move(str(src), str(dst))
        except OSError as exc:
            self.failures.append(f"{Path(src).name}: {exc}")
            return None
        rec = MoveRecord(str(src), str(dst))
        self._records.append(rec)
        self._append_log(rec)
        return dst

    def _append_log(self, rec: MoveRecord) -> None:
        data = self._read_log()
        data.append({"src": rec.src, "dst": rec.dst})
        try:
            self.log_path.write_text(json.dumps(data, indent=2))
        except OSError:
            pass

    def _read_log(self) -> list[dict]:
        try:
            return json.loads(self.log_path.read_text())
        except (OSError, ValueError):
            return []

    def _rewrite_log(self) -> None:
        """Rewrite the on-disk log to match self._records (used after an undo
        so the later 'Undo this run' stays consistent)."""
        data = [{"src": r.src, "dst": r.dst} for r in self._records]
        try:
            if data:
                self.log_path.write_text(json.dumps(data, indent=2))
            elif self.log_path.exists():
                self.log_path.unlink()
        except OSError:
            pass

    def undo_moves(self, records: list[MoveRecord]) -> list[str]:
        """Reverse a specific set of moves (dst -> src, in reverse order),
        forget them, and rewrite the log. Returns human-readable errors.

        Used for step-back undo of a single prior decision. Files already
        gone (e.g. moved again by hand) are reported, not fatal.
        """
        import shutil
        errors: list[str] = []
        for rec in reversed(records):
            src, dst = Path(rec.src), Path(rec.dst)
            if not dst.exists():
                errors.append(f"Missing (already moved?): {dst.name}")
            else:
                try:
                    src.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(dst), str(src))
                except OSError as exc:
                    errors.append(f"{dst.name}: {exc}")
                    continue
            try:
                self._records.remove(rec)
            except ValueError:
                pass
        self._rewrite_log()
        # Drop now-empty output dirs so the folder looks untouched again.
        for d in (self.best_dir, self.backup_dir):
            try:
                if d.exists() and not any(d.iterdir()):
                    d.rmdir()
            except OSError:
                pass
        return errors


def undo_last_run(source_folder: Path) -> tuple[int, list[str]]:
    """Reverse every logged move for a folder, moving files back to their origin.

    Returns (restored_count, errors). Clears the log on success. Processes moves
    in reverse order so renames/collisions unwind cleanly.
    """
    import shutil

    source = Path(source_folder)
    log_path = source / MOVE_LOG_NAME
    try:
        data = json.loads(log_path.read_text())
    except (OSError, ValueError):
        return 0, ["No move log found."]

    restored = 0
    errors: list[str] = []
    for entry in reversed(data):
        src, dst = Path(entry["src"]), Path(entry["dst"])
        if not dst.exists():
            errors.append(f"Missing (already moved?): {dst.name}")
            continue
        try:
            src.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(dst), str(src))
            restored += 1
        except OSError as exc:
            errors.append(f"{dst.name}: {exc}")

    if not errors:
        try:
            log_path.unlink()
        except OSError:
            pass
    # Remove now-empty output dirs.
    for d in (source / BEST_DIR_NAME, source / BACKUP_DIR_NAME):
        try:
            if d.exists() and not any(d.iterdir()):
                d.rmdir()
        except OSError:
            pass
    return restored, errors


# ---------------------------------------------------------------------------
# Engine orchestration (headless-friendly)
# ---------------------------------------------------------------------------

@dataclass
class AnalyzeResult:
    groups: list[Group]            # multi-member groups needing a decision
    singletons: list[Fingerprint]  # distinct one-offs (reviewed, pre-favorited)
    passthrough: list[Path]        # HEIC etc. — reported, left in the folder
    errors: list[Fingerprint]      # failed to fingerprint


def analyze_folder(folder: Path, threshold: int,
                   progress: Optional[Callable[[int, int], None]] = None,
                   should_stop: Optional[Callable[[], bool]] = None
                   ) -> Optional[AnalyzeResult]:
    """Scan, fingerprint, and group a folder. Pure logic; no file moves.

    progress(done, total) is called as fingerprinting proceeds. If should_stop()
    returns True mid-scan, analysis is abandoned and None is returned so the
    caller can bail cleanly (e.g. the window was closed).
    """
    folder = Path(folder)
    hashable, passthrough = scan_folder(folder)
    fingerprinter = Fingerprinter(folder / CACHE_DIR_NAME)

    fps: list[Fingerprint] = []
    total = len(hashable)
    for i, path in enumerate(hashable, start=1):
        if should_stop and should_stop():
            return None
        fps.append(fingerprinter.fingerprint(path))
        if progress:
            progress(i, total)

    errors = [fp for fp in fps if fp.error is not None]
    good = [fp for fp in fps if fp.error is None]
    all_groups = group_fingerprints(good, threshold)

    groups = [g for g in all_groups if not g.is_singleton]
    singletons = [g.members[0] for g in all_groups if g.is_singleton]
    return AnalyzeResult(groups, singletons, passthrough, errors)


# ===========================================================================
# GUI  (Qt / PySide6)
#
# Kept below the engine so the logic above imports cleanly without Qt (handy
# for headless unit tests). Qt is imported lazily inside run_gui().
# ===========================================================================

def run_gui() -> int:  # noqa: C901 - cohesive GUI bootstrap
    import subprocess

    from PySide6.QtCore import Qt, QThread, Signal, QEvent
    from PySide6.QtGui import QPixmap
    from PySide6.QtWidgets import (
        QApplication, QMainWindow, QStackedWidget, QWidget, QVBoxLayout,
        QHBoxLayout, QLabel, QPushButton, QFileDialog, QProgressBar,
        QLineEdit, QScrollArea, QGridLayout, QFrame, QSizePolicy,
        QMessageBox,
    )

    # ---- styling ---------------------------------------------------------
    STYLE = """
    QWidget { background: #1e1f24; color: #e9e9ec;
              font-family: 'Helvetica Neue', 'Arial', sans-serif; }
    QLabel#title { font-size: 26px; font-weight: 600; }
    QLabel#subtitle { color: #a0a0a8; font-size: 14px; }
    QLabel#header { font-size: 18px; font-weight: 600; }
    QPushButton { background: #3a3b44; border: none; border-radius: 8px;
                  padding: 10px 18px; font-size: 14px; }
    QPushButton:hover { background: #474954; }
    QPushButton#primary { background: #8b5cf6; color: white; font-weight: 600; }
    QPushButton#primary:hover { background: #9d74f8; }
    QPushButton#primary:disabled { background: #3b3360; color: #9a92b8; }
    QLineEdit { background: #2a2b33; border: 1px solid #44454f;
                border-radius: 8px; padding: 10px; font-size: 15px; }
    QProgressBar { background: #2a2b33; border: none; border-radius: 6px;
                   height: 10px; text-align: center; }
    QProgressBar::chunk { background: #8b5cf6; border-radius: 6px; }
    QScrollArea { border: none; }
    """

    # ---- background worker ----------------------------------------------
    class AnalyzeWorker(QThread):
        progress = Signal(int, int)
        done = Signal(object)
        failed = Signal(str)

        def __init__(self, folder: Path, threshold: int):
            super().__init__()
            self.folder = folder
            self.threshold = threshold

        def run(self):
            try:
                result = analyze_folder(
                    self.folder, self.threshold,
                    progress=lambda d, t: self.progress.emit(d, t),
                    should_stop=self.isInterruptionRequested)
                if result is None:
                    return  # interrupted (window closed / cancelled)
                self.done.emit(result)
            except Exception as exc:  # noqa: BLE001
                self.failed.emit(str(exc))

    # ---- scaling image label --------------------------------------------
    class ScalingImage(QLabel):
        """A QLabel that keeps a source pixmap and rescales it to fill its
        current size (preserving aspect) whenever it's resized — so review
        photos stay as large as the space allows."""

        def __init__(self, source: QPixmap):
            super().__init__()
            self._source = source
            self.setAlignment(Qt.AlignCenter)
            self.setMinimumSize(1, 1)
            self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
            # transparent to the mouse so the parent gets every click/move
            self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
            self._rescale()

        def set_source(self, source: QPixmap):
            self._source = source
            self._rescale()

        def _rescale(self):
            if self._source.isNull():
                self.clear()
                return
            self.setPixmap(self._source.scaled(
                self.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation))

        def resizeEvent(self, event):
            self._rescale()
            super().resizeEvent(event)

    # ---- clickable thumbnail --------------------------------------------
    class ThumbTile(QFrame):
        """A numbered thumbnail. Hovering (or clicking) activates it — the big
        preview pane switches to this photo and the tile glows. Double-click
        commits it as the keeper."""

        def __init__(self, fp: Fingerprint, number: int, pixmap: QPixmap,
                     on_activate, on_toggle, on_commit):
            super().__init__()
            self.fp = fp
            self.number = number
            self.pixmap = pixmap          # cached thumbnail, shared with preview
            self.on_activate = on_activate
            self.on_toggle = on_toggle    # single-click: mark/unmark as a keeper
            self.on_commit = on_commit
            self.active = False           # preview target (violet glow)
            self.selected = False         # marked to keep (green ✓)
            self.setObjectName("tile")
            self.setFocusPolicy(Qt.NoFocus)       # don't steal name-box focus
            self.setMouseTracking(True)
            self.setMinimumSize(150, 130)
            self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
            self._update_style()

            lay = QVBoxLayout(self)
            lay.setContentsMargins(6, 4, 6, 4)
            lay.setSpacing(2)

            badge_row = QHBoxLayout()
            self.badge = QLabel(str(number))
            self.badge.setObjectName("badge")
            self.badge.setAlignment(Qt.AlignCenter)
            self.badge.setFixedSize(26, 26)
            self.badge.setAttribute(Qt.WA_TransparentForMouseEvents, True)
            badge_row.addWidget(self.badge)
            badge_row.addStretch()
            self.check = QLabel("✓")
            self.check.setObjectName("check")
            self.check.setAlignment(Qt.AlignCenter)
            self.check.setFixedSize(26, 26)
            self.check.setAttribute(Qt.WA_TransparentForMouseEvents, True)
            self.check.setVisible(False)
            badge_row.addWidget(self.check)
            lay.addLayout(badge_row)

            if pixmap.isNull():
                self.img = None
                broken = QLabel("⚠ " + fp.path.name)
                broken.setAlignment(Qt.AlignCenter)
                broken.setAttribute(Qt.WA_TransparentForMouseEvents, True)
                lay.addWidget(broken, 1)
            else:
                self.img = ScalingImage(pixmap)
                lay.addWidget(self.img, 1)

        def _update_style(self):
            # Violet border = preview target; green fill + ✓ = marked to keep.
            border = "#8b5cf6" if self.active else "transparent"
            if self.selected:
                bg = "#214a30"                       # green keep tint
            else:
                bg = "#2e2748" if self.active else "#2a2b33"
            self.setStyleSheet(
                f"#tile {{ background:{bg}; border:3px solid {border};"
                f" border-radius:10px; }}"
                " QLabel#badge { background:#8b5cf6; color:white;"
                " font-size:13px; font-weight:600; border-radius:13px; }"
                " QLabel#check { background:#2ecc71; color:white;"
                " font-size:15px; font-weight:700; border-radius:13px; }")

        def set_active(self, val: bool):
            self.active = val
            self._update_style()

        def set_selected(self, val: bool):
            self.selected = val
            self.check.setVisible(val)
            self._update_style()

        def enterEvent(self, event):
            # Mouse-switch: hovering activates this tile. The tile glows so the
            # source of the preview is always visible (no hidden switch).
            self.on_activate(self.fp)

        def mousePressEvent(self, event):
            # Single-click marks/unmarks this photo as a keeper.
            self.on_toggle(self.fp)

        def mouseDoubleClickEvent(self, event):
            self.on_commit(self.fp)

    # ---- main window -----------------------------------------------------
    class MainWindow(QMainWindow):
        def __init__(self):
            super().__init__()
            self.setWindowTitle("Photo Downselector")
            self.resize(1080, 820)
            self.stack = QStackedWidget()
            self.setCentralWidget(self.stack)

            self.folder: Optional[Path] = None
            self.threshold = BURST_DISTANCE
            self.mover: Optional[FileMover] = None
            self.result: Optional[AnalyzeResult] = None
            self.worker: Optional[AnalyzeWorker] = None
            self.queue: list[Group] = []
            self.deferred: list[Group] = []
            self.final_pass = False
            self.index = 0
            self.phase = "distinct"         # "distinct" one-offs, then "groups"
            self.best_count = 0
            self.backup_count = 0
            self.heic_left = 0              # HEIC left untouched in the folder
            self.undecided_count = 0
            self.active_index = 0
            self.tiles: list[ThumbTile] = []
            self.selected: set = set()      # paths marked to keep in this group
            self.keep_btn: Optional[QPushButton] = None
            self.history: list[dict] = []   # step-back undo stack
            self.name_edit: Optional[QLineEdit] = None
            self.preview_host: Optional[QWidget] = None  # big-preview container

            self.start_page = self._build_start_page()
            self.proc_page = self._build_processing_page()
            self.review_page = QWidget()
            self.done_page = QWidget()
            for p in (self.start_page, self.proc_page,
                      self.review_page, self.done_page):
                self.stack.addWidget(p)
            self.stack.setCurrentWidget(self.start_page)

        def closeEvent(self, event):
            # Don't let a running analysis thread outlive the window.
            if self.worker is not None and self.worker.isRunning():
                self.worker.requestInterruption()
                self.worker.wait(5000)
            event.accept()

        # -- start page --
        def _build_start_page(self) -> QWidget:
            page = QWidget()
            lay = QVBoxLayout(page)
            lay.setContentsMargins(60, 50, 60, 50)
            lay.setSpacing(14)
            lay.addStretch()
            title = QLabel("Photo Downselector")
            title.setObjectName("title")
            subtitle = QLabel("Keep the best shot from each group of look-alikes. "
                              "Nothing is deleted — every run is undoable.")
            subtitle.setObjectName("subtitle")
            subtitle.setWordWrap(True)

            self.folder_label = QLabel("No folder chosen")
            self.folder_label.setObjectName("subtitle")
            pick = QPushButton("Choose photo folder…")
            pick.setObjectName("primary")
            pick.clicked.connect(self._choose_folder)

            lay.addWidget(title)
            lay.addWidget(subtitle)
            lay.addSpacing(18)
            lay.addWidget(pick)
            lay.addWidget(self.folder_label)
            lay.addStretch()
            return page

        def _choose_folder(self):
            path = QFileDialog.getExistingDirectory(self, "Choose photo folder")
            if path:
                self.folder = Path(path)
                self.folder_label.setText(str(path))
                self._start()   # no Start button — pick a folder and go

        # -- processing page --
        def _build_processing_page(self) -> QWidget:
            page = QWidget()
            lay = QVBoxLayout(page)
            lay.setContentsMargins(60, 50, 60, 50)
            lay.addStretch()
            self.proc_label = QLabel("Analyzing photos…")
            self.proc_label.setObjectName("header")
            self.proc_label.setAlignment(Qt.AlignCenter)
            self.proc_bar = QProgressBar()
            self.proc_detail = QLabel("")
            self.proc_detail.setObjectName("subtitle")
            self.proc_detail.setAlignment(Qt.AlignCenter)
            cancel = QPushButton("Cancel")
            cancel.clicked.connect(self._cancel_analysis)
            cancel_row = QHBoxLayout()
            cancel_row.addStretch()
            cancel_row.addWidget(cancel)
            cancel_row.addStretch()
            lay.addWidget(self.proc_label)
            lay.addSpacing(14)
            lay.addWidget(self.proc_bar)
            lay.addWidget(self.proc_detail)
            lay.addSpacing(18)
            lay.addLayout(cancel_row)
            lay.addStretch()
            return page

        def _cancel_analysis(self):
            if self.worker is not None and self.worker.isRunning():
                self.worker.requestInterruption()
                self.worker.wait(5000)
            self.worker = None
            self.stack.setCurrentWidget(self.start_page)

        def _start(self):
            if not self.folder:
                return
            if self.worker is not None and self.worker.isRunning():
                return  # already analyzing; ignore extra clicks
            if self.folder.name in (BEST_DIR_NAME, BACKUP_DIR_NAME):
                resp = QMessageBox.question(
                    self, "Are you sure?",
                    f"“{self.folder.name}” looks like an output folder this app "
                    "created. Running on it will make nested best/backup "
                    "folders inside it.\n\nContinue anyway?")
                if resp != QMessageBox.Yes:
                    return
            self.mover = FileMover(self.folder)
            self.proc_bar.setValue(0)
            self.proc_detail.setText("")
            self.stack.setCurrentWidget(self.proc_page)
            self.worker = AnalyzeWorker(self.folder, self.threshold)
            self.worker.progress.connect(self._on_progress)
            self.worker.done.connect(self._on_analyzed)
            self.worker.failed.connect(self._on_failed)
            self.worker.start()

        def _on_progress(self, done: int, total: int):
            self.proc_bar.setMaximum(max(total, 1))
            self.proc_bar.setValue(done)
            self.proc_detail.setText(f"Fingerprinted {done} of {total} photos")

        def _on_failed(self, msg: str):
            QMessageBox.critical(self, "Error", f"Analysis failed:\n{msg}")
            self.stack.setCurrentWidget(self.start_page)

        def _on_analyzed(self, result: AnalyzeResult):
            self.worker = None
            self.result = result
            total_images = (len(result.singletons) + len(result.passthrough)
                            + len(result.errors)
                            + sum(len(g.members) for g in result.groups))
            if total_images == 0:
                QMessageBox.information(
                    self, "Nothing to do",
                    "No photos (.jpg / .jpeg / .png / .heic) found in this "
                    "folder.")
                self._restart()
                return

            # Nothing is auto-sorted anymore: the distinct one-offs get their
            # own approval window first, then the duplicate groups. HEIC files
            # (passthrough) can't be rendered here, so they're left untouched in
            # the source folder and just reported at the end.
            self.heic_left = len(result.passthrough)
            self.queue = result.groups
            self.deferred = []
            self.final_pass = False
            self.undecided_count = 0
            self.index = 0
            self.history = []
            if result.singletons:
                self.phase = "distinct"
                self._show_distinct()
            elif self.queue:
                self.phase = "groups"
                self._show_group()
            else:
                self._show_done()

        # -- review page --
        def _show_group(self):
            self.phase = "groups"
            group = self.queue[self.index]
            self.tiles = []
            self.active_index = 0
            self.selected = set()

            page = QWidget()
            lay = QVBoxLayout(page)
            lay.setContentsMargins(24, 14, 24, 14)
            lay.setSpacing(8)

            pass_note = " · last chance" if self.final_pass else ""
            header = QLabel(
                f"Group {self.index + 1} of {len(self.queue)}  ·  "
                f"{len(group.members)} photos{pass_note}")
            header.setObjectName("header")
            hint = QLabel(
                "Hover or ← → to preview · click (or Space) to ✓ the ones to "
                "keep, then Enter / “Keep selected” · double-click keeps just "
                "one · ↑ keeps all → best · ↓ (or Delete) sends all to backup · "
                "type a name first if you like.")
            hint.setObjectName("subtitle")
            hint.setWordWrap(True)
            lay.addWidget(header)
            lay.addWidget(hint)

            # big preview pane on top (reuses cached thumbnails — instant switch)
            preview_host = QWidget()
            preview_host.setObjectName("preview")
            self.preview_host = preview_host
            # 3px border always present (transparent when idle) so toggling the
            # green "this one's a keeper" glow never nudges the layout.
            preview_host.setStyleSheet(
                "#preview { background:#15161a; border-radius:12px;"
                " border:3px solid transparent; }")
            pv = QVBoxLayout(preview_host)
            pv.setContentsMargins(10, 10, 10, 6)
            pv.setSpacing(4)
            self.preview_img = ScalingImage(QPixmap())
            pv.addWidget(self.preview_img, 1)
            self.preview_caption = QLabel("")
            self.preview_caption.setAlignment(Qt.AlignCenter)
            self.preview_caption.setStyleSheet(
                "color:#c7c7cf; font-size:13px; font-weight:600;")
            pv.addWidget(self.preview_caption)
            lay.addWidget(preview_host, 3)

            # numbered thumbnail grid below, always visible
            grid_host = QWidget()
            grid = QGridLayout(grid_host)
            grid.setSpacing(10)
            grid.setContentsMargins(0, 0, 0, 0)
            cols = min(len(group.members), 4)
            cols = max(cols, 1)
            rows = (len(group.members) + cols - 1) // cols
            for i, fp in enumerate(group.members):
                pm = QPixmap(str(fp.thumb_path) if fp.thumb_path
                             else str(fp.path))
                tile = ThumbTile(fp, i + 1, pm, self._activate_fp,
                                 self._toggle_fp, self._commit_tile)
                self.tiles.append(tile)
                grid.addWidget(tile, i // cols, i % cols)
            for c in range(cols):
                grid.setColumnStretch(c, 1)
            for r in range(rows):
                grid.setRowStretch(r, 1)
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setWidget(grid_host)
            lay.addWidget(scroll, 1)

            # name + controls row
            controls = QHBoxLayout()
            self.name_edit = QLineEdit()
            self.name_edit.setPlaceholderText(
                "Optional name, e.g. 'stefan guitar' (blank = keep original)")
            self.name_edit.textChanged.connect(self._update_name_preview)
            self.name_edit.returnPressed.connect(self._commit_enter)
            self.name_preview = QLabel("")
            self.name_preview.setObjectName("subtitle")
            controls.addWidget(self.name_edit, 1)
            controls.addWidget(self.name_preview)
            lay.addLayout(controls)

            btn_row = QHBoxLayout()
            self.keep_btn = QPushButton("Keep selected → best")
            self.keep_btn.setObjectName("primary")
            self.keep_btn.clicked.connect(self._commit_selected)
            keep_all = QPushButton("Keep all → best")
            keep_all.clicked.connect(self._keep_all)
            backups = QPushButton("None — send all to backups")
            backups.clicked.connect(self._all_to_backup)
            later = QPushButton("Can't decide yet")
            later.clicked.connect(self._defer_group)
            self.undo_btn = QPushButton("Undo last pick")
            self.undo_btn.clicked.connect(self._undo_last)
            self.undo_btn.setEnabled(bool(self.history))
            btn_row.addWidget(self.keep_btn)
            btn_row.addWidget(keep_all)
            btn_row.addWidget(backups)
            btn_row.addWidget(later)
            btn_row.addStretch()
            btn_row.addWidget(self.undo_btn)
            lay.addLayout(btn_row)

            self._swap_review_page(page)
            self._refresh_keep_btn()
            self._set_active(0)
            # Focus the page (not the name box) so arrows/Enter work at once;
            # typing still routes to the name box via the event filter.
            page.setFocusPolicy(Qt.StrongFocus)
            page.setFocus()

        def _swap_review_page(self, page: QWidget):
            idx = self.stack.indexOf(self.review_page)
            self.stack.removeWidget(self.review_page)
            self.review_page.deleteLater()
            self.review_page = page
            self.stack.insertWidget(idx, page)
            self.stack.setCurrentWidget(page)

        def _show_current(self):
            """Rebuild whichever review window the current phase calls for
            (used after an undo, which restores the phase from history)."""
            if self.phase == "distinct":
                self._show_distinct()
            else:
                self._show_group()

        # -- distinct one-offs page (runs before the duplicate groups) --
        def _show_distinct(self):
            self.phase = "distinct"
            singletons = self.result.singletons if self.result else []
            self.tiles = []
            self.active_index = 0
            # Everything starts favorited; Space un-favorites.
            self.selected = {fp.path for fp in singletons}
            self.name_edit = None   # distinct photos keep their original names

            page = QWidget()
            lay = QVBoxLayout(page)
            lay.setContentsMargins(24, 14, 24, 14)
            lay.setSpacing(8)

            header = QLabel(
                f"Distinct photos — not part of any group  ·  "
                f"{len(singletons)} photos")
            header.setObjectName("header")
            hint = QLabel(
                "These are one-off shots. They're all set to favorite (→ best) "
                "by default. Hover or ← → to preview · Space to un-favorite the "
                "ones you don't want · Enter (or “Save favorites”) saves — "
                "un-favorited photos go to backup · ↑ saves all → best · "
                "↓ sends all to backup.")
            hint.setObjectName("subtitle")
            hint.setWordWrap(True)
            lay.addWidget(header)
            lay.addWidget(hint)

            preview_host = QWidget()
            preview_host.setObjectName("preview")
            self.preview_host = preview_host
            preview_host.setStyleSheet(
                "#preview { background:#15161a; border-radius:12px;"
                " border:3px solid transparent; }")
            pv = QVBoxLayout(preview_host)
            pv.setContentsMargins(10, 10, 10, 6)
            pv.setSpacing(4)
            self.preview_img = ScalingImage(QPixmap())
            pv.addWidget(self.preview_img, 1)
            self.preview_caption = QLabel("")
            self.preview_caption.setAlignment(Qt.AlignCenter)
            self.preview_caption.setStyleSheet(
                "color:#c7c7cf; font-size:13px; font-weight:600;")
            pv.addWidget(self.preview_caption)
            lay.addWidget(preview_host, 3)

            grid_host = QWidget()
            grid = QGridLayout(grid_host)
            grid.setSpacing(10)
            grid.setContentsMargins(0, 0, 0, 0)
            cols = max(min(len(singletons), 5), 1)
            rows = (len(singletons) + cols - 1) // cols
            for i, fp in enumerate(singletons):
                pm = QPixmap(str(fp.thumb_path) if fp.thumb_path
                             else str(fp.path))
                tile = ThumbTile(fp, i + 1, pm, self._activate_fp,
                                 self._toggle_fp, lambda fp: None)
                tile.set_selected(True)
                self.tiles.append(tile)
                grid.addWidget(tile, i // cols, i % cols)
            for c in range(cols):
                grid.setColumnStretch(c, 1)
            for r in range(rows):
                grid.setRowStretch(r, 1)
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setWidget(grid_host)
            lay.addWidget(scroll, 1)

            btn_row = QHBoxLayout()
            self.keep_btn = QPushButton("Save favorites → best")
            self.keep_btn.setObjectName("primary")
            self.keep_btn.clicked.connect(self._commit_distinct)
            fav_all = QPushButton("Favorite all")
            fav_all.clicked.connect(self._distinct_favorite_all)
            unfav_all = QPushButton("Unfavorite all")
            unfav_all.clicked.connect(self._distinct_unfavorite_all)
            self.undo_btn = QPushButton("Undo last pick")
            self.undo_btn.clicked.connect(self._undo_last)
            self.undo_btn.setEnabled(bool(self.history))
            btn_row.addWidget(self.keep_btn)
            btn_row.addWidget(fav_all)
            btn_row.addWidget(unfav_all)
            btn_row.addStretch()
            btn_row.addWidget(self.undo_btn)
            lay.addLayout(btn_row)

            self._swap_review_page(page)
            self._refresh_keep_btn()
            self._set_active(0)
            page.setFocusPolicy(Qt.StrongFocus)
            page.setFocus()

        def _distinct_favorite_all(self):
            self.selected = {t.fp.path for t in self.tiles}
            for t in self.tiles:
                t.set_selected(True)
            self._refresh_keep_btn()
            self._update_preview_glow()

        def _distinct_unfavorite_all(self):
            self.selected = set()
            for t in self.tiles:
                t.set_selected(False)
            self._refresh_keep_btn()
            self._update_preview_glow()

        def _commit_distinct(self):
            singletons = self.result.singletons if self.result else []
            keepers = [fp for fp in singletons if fp.path in self.selected]
            backups = [fp for fp in singletons if fp.path not in self.selected]

            def do():
                for fp in keepers:
                    self.mover.promote_to_best(fp.path)
                for fp in backups:
                    self.mover.send_to_backup(fp.path)
                self.best_count += len(keepers)
                self.backup_count += len(backups)
            self._record_decision("distinct", None, do)
            # On to the duplicate groups (or straight to done if there are none).
            self.phase = "groups"
            self.queue = self.result.groups if self.result else []
            self.deferred = []
            self.final_pass = False
            self.index = 0
            if self.queue:
                self._show_group()
            else:
                self._show_done()

        def _update_preview_glow(self):
            """Green glow on the big preview when the shown photo is a keeper."""
            if self.preview_host is None:
                return
            fp = self._active_fp()
            glow = fp is not None and fp.path in self.selected
            border = "#2ecc71" if glow else "transparent"
            self.preview_host.setStyleSheet(
                "#preview { background:#15161a; border-radius:12px;"
                f" border:3px solid {border}; }}")

        def _set_active(self, i: int):
            if not self.tiles:
                return
            self.active_index = i % len(self.tiles)
            active = self.tiles[self.active_index]
            for t in self.tiles:
                t.set_active(t is active)
            self.preview_img.set_source(active.pixmap)
            n = len(self.tiles)
            self.preview_caption.setText(
                f"#{self.active_index + 1} of {n}  ·  {active.fp.path.name}")
            if self.name_edit is not None:
                self._update_name_preview(self.name_edit.text())
            self._update_preview_glow()

        def _activate_fp(self, fp: Fingerprint):
            for i, t in enumerate(self.tiles):
                if t.fp.path == fp.path:
                    self._set_active(i)
                    return

        def _toggle_fp(self, fp: Fingerprint):
            # Mark/unmark a photo as a keeper; also preview it.
            self._activate_fp(fp)
            if fp.path in self.selected:
                self.selected.discard(fp.path)
            else:
                self.selected.add(fp.path)
            for t in self.tiles:
                t.set_selected(t.fp.path in self.selected)
            self._refresh_keep_btn()
            self._update_preview_glow()

        def _refresh_keep_btn(self):
            if self.keep_btn is None:
                return
            n = len(self.selected)
            if self.phase == "distinct":
                # Enter always saves here (even with nothing favorited — that
                # just sends them all to backup), so the button stays enabled.
                self.keep_btn.setText(f"Save favorites ({n}) → best")
                self.keep_btn.setEnabled(True)
                return
            self.keep_btn.setText(
                f"Keep selected ({n}) → best" if n else "Keep selected → best")
            self.keep_btn.setEnabled(n > 0)

        def _nav(self, step: int):
            if self.tiles:
                self._set_active(self.active_index + step)

        def _active_fp(self) -> Optional[Fingerprint]:
            if self.tiles:
                return self.tiles[self.active_index].fp
            return None

        def _update_name_preview(self, text: str):
            if self.name_edit is None:
                return              # no name box on the distinct page
            fp = self._active_fp()
            if not fp:
                self.name_preview.setText("")
                return
            stem = sanitize_name(text) or fp.path.stem
            self.name_preview.setText(f"→ {stem}{fp.path.suffix}")

        def _record_decision(self, kind: str, group, do_moves):
            """Snapshot state, run the move(s), and push an undo entry."""
            state = (self.phase, self.index, self.final_pass, list(self.queue),
                     list(self.deferred), self.best_count, self.backup_count,
                     self.undecided_count)
            before = len(self.mover._records)
            do_moves()
            moves = list(self.mover._records[before:])
            self.history.append({"kind": kind, "group": group,
                                  "moves": moves, "state": state})

        def _commit_enter(self):
            # Distinct page: Enter just saves the current favorites.
            if self.phase == "distinct":
                self._commit_distinct()
                return
            # Groups: Enter keeps the ✓'d set. If nothing is ✓'d, Enter does
            # nothing — hovering a photo does not make it a keeper (you must
            # click/Space to ✓ it, or double-click to keep just that one).
            if self.selected:
                self._commit_selected()

        def _commit_selected(self):
            if not self.selected:
                return
            group = self.queue[self.index]
            keepers = [m for m in group.members if m.path in self.selected]
            if not keepers:
                return
            name = self.name_edit.text()

            def do():
                self.mover.apply_multi_decision(group.members, keepers, name)
                self.best_count += len(keepers)
                self.backup_count += len(group.members) - len(keepers)
            self._record_decision("keep", group, do)
            self._advance()

        def _keep_all(self):
            group = self.queue[self.index]
            self.selected = {m.path for m in group.members}
            self._commit_selected()

        def _save_all(self):
            """Up key: save everything on this page to best."""
            if self.phase == "distinct":
                singletons = self.result.singletons if self.result else []
                self.selected = {fp.path for fp in singletons}
                self._commit_distinct()
            else:
                self._keep_all()

        def _backup_all(self):
            """Down key: send everything on this page to backup."""
            if self.phase == "distinct":
                self.selected = set()
                self._commit_distinct()
            else:
                self._all_to_backup()

        def _commit_tile(self, fp: Fingerprint):
            # Pick this as the keeper and save immediately (groups only).
            if self.phase != "groups":
                return
            group = self.queue[self.index]
            name = self.name_edit.text()

            def do():
                self.mover.apply_group_decision(group.members, fp, name)
                self.best_count += 1
                self.backup_count += len(group.members) - 1
            self._record_decision("keep", group, do)
            self._advance()

        def _all_to_backup(self):
            group = self.queue[self.index]

            def do():
                self.mover.apply_all_to_backup(group.members)
                self.backup_count += len(group.members)
            self._record_decision("backup", group, do)
            self._advance()

        def _defer_group(self):
            group = self.queue[self.index]

            def do():
                if self.final_pass:
                    # Already the second look — leave it in place for good.
                    self.undecided_count += len(group.members)
                else:
                    self.deferred.append(group)  # files stay; revisit at end
            self._record_decision("defer", group, do)
            self._advance()

        def _undo_last(self):
            if not self.history:
                return
            entry = self.history.pop()
            errs = self.mover.undo_moves(entry["moves"])
            (self.phase, self.index, self.final_pass, self.queue,
             self.deferred, self.best_count, self.backup_count,
             self.undecided_count) = entry["state"]
            if errs:
                QMessageBox.warning(
                    self, "Undo", "Some files couldn't be put back:\n"
                    + "\n".join(errs[:10]))
            self._show_current()

        def _advance(self):
            self.index += 1
            if self.index < len(self.queue):
                self._show_group()
                return
            if self.deferred and not self.final_pass:
                # Second look at the groups you couldn't decide on.
                self.queue = self.deferred
                self.deferred = []
                self.final_pass = True
                self.index = 0
                self._show_group()
                return
            self._show_done()

        # -- keyboard: arrows navigate, Enter keeps, type-to-name --
        def eventFilter(self, obj, event):
            if (event.type() == QEvent.KeyPress
                    and self.stack.currentWidget() is self.review_page
                    and self.tiles):
                key = event.key()
                name_focused = (self.name_edit is not None
                                and self.name_edit.hasFocus())
                if key in (Qt.Key_Left, Qt.Key_Right) and not name_focused:
                    self._nav(-1 if key == Qt.Key_Left else 1)
                    return True
                if key == Qt.Key_Up and not name_focused:
                    self._save_all()       # save everything here → best
                    return True
                if key == Qt.Key_Down and not name_focused:
                    self._backup_all()      # send everything here → backup
                    return True
                if key == Qt.Key_Space and not name_focused:
                    fp = self._active_fp()
                    if fp is not None:
                        self._toggle_fp(fp)
                    return True
                if (key in (Qt.Key_Delete, Qt.Key_Backspace)
                        and not name_focused and self.phase == "groups"):
                    # Dump the whole group to backup. Groups only — in the
                    # distinct window this would nuke every one-off photo.
                    self._all_to_backup()
                    return True
                if key in (Qt.Key_Return, Qt.Key_Enter):
                    self._commit_enter()
                    return True
                if key == Qt.Key_Escape:
                    self.review_page.setFocus()  # arrows resume; keep the text
                    return True
                if not name_focused and self.name_edit is not None:
                    text = event.text()
                    if text and text.isprintable() and text.strip():
                        # "Just start typing" to name the keeper.
                        self.name_edit.setFocus()
                        self.name_edit.setText(self.name_edit.text() + text)
                        return True
            return super().eventFilter(obj, event)

        # -- done page --
        def _show_done(self):
            page = QWidget()
            lay = QVBoxLayout(page)
            lay.setContentsMargins(60, 50, 60, 50)
            lay.addStretch()
            title = QLabel("All done 🎉")
            title.setObjectName("title")
            errors = self.result.errors if self.result else []
            failures = self.mover.failures if self.mover else []
            lines = [
                f"{self.best_count} in “best photos”",
                f"{self.backup_count} in “backup photos”",
            ]
            if self.heic_left:
                lines.append(f"{self.heic_left} HEIC left in the folder "
                             "(can't preview those here)")
            if self.undecided_count:
                lines.append(f"{self.undecided_count} left undecided "
                             "(still in the folder)")
            if errors:
                lines.append(f"{len(errors)} could not be read")
            if failures:
                lines.append(f"{len(failures)} couldn’t be moved")
            summary = QLabel("\n".join(lines))
            summary.setObjectName("subtitle")

            open_btn = QPushButton("Open “best photos” in Finder")
            open_btn.clicked.connect(self._open_best)
            step_back_btn = QPushButton("Undo last pick")
            step_back_btn.clicked.connect(self._undo_last)
            step_back_btn.setEnabled(bool(self.history))
            undo_btn = QPushButton("Undo this run")
            undo_btn.clicked.connect(self._undo)
            again_btn = QPushButton("Do another folder")
            again_btn.setObjectName("primary")
            again_btn.clicked.connect(self._restart)

            for w in (title, summary):
                lay.addWidget(w)
            lay.addSpacing(24)
            lay.addWidget(open_btn)
            lay.addWidget(step_back_btn)
            lay.addWidget(undo_btn)
            lay.addWidget(again_btn)
            lay.addStretch()

            idx = self.stack.indexOf(self.done_page)
            self.stack.removeWidget(self.done_page)
            self.done_page.deleteLater()
            self.done_page = page
            self.stack.insertWidget(idx, page)
            self.stack.setCurrentWidget(page)

        def _open_best(self):
            if self.folder:
                subprocess.run(["open", str(self.folder / BEST_DIR_NAME)],
                               check=False)

        def _undo(self):
            if not self.folder:
                return
            n, errs = undo_last_run(self.folder)
            msg = f"Restored {n} file(s)."
            if errs:
                msg += "\n\nIssues:\n" + "\n".join(errs[:10])
            QMessageBox.information(self, "Undo", msg)
            self._restart()

        def _restart(self):
            self.result = None
            self.queue = []
            self.deferred = []
            self.final_pass = False
            self.index = 0
            self.phase = "distinct"
            self.best_count = self.backup_count = 0
            self.heic_left = 0
            self.undecided_count = 0
            self.history = []
            self.mover = None
            self.stack.setCurrentWidget(self.start_page)

    app = QApplication.instance() or QApplication(sys.argv)
    app.setStyleSheet(STYLE)
    win = MainWindow()
    app.installEventFilter(win)   # arrows/Enter/type-to-name on the review page
    win.show()
    return app.exec()


def _reexec_in_venv_if_needed() -> None:
    """Make `python3 photo_downselector.py` work from any interpreter.

    The GUI needs PySide6. If it isn't importable (e.g. launched with the bare
    system python3 instead of the project's venv), relaunch this same script
    under `.venv/bin/python`, which has it installed. No-op once PySide6 is
    present, and guarded against looping if we're already the venv python.
    """
    import importlib.util
    if importlib.util.find_spec("PySide6") is not None:
        return  # already running somewhere PySide6 is importable (e.g. the venv)
    import os
    if os.environ.get("_PD_REEXECED"):
        return  # already relaunched once; the venv must be broken — don't loop
    here = Path(__file__).resolve()
    venv_py = here.parent / ".venv" / "bin" / "python"
    # NB: .venv/bin/python often symlinks to the same base interpreter, so a
    # path comparison can't tell us whether we're "in" the venv — PySide6's
    # importability (checked above) is the real signal. The sentinel guards the
    # one case left: a venv that exists but can't supply PySide6.
    if venv_py.exists():
        os.environ["_PD_REEXECED"] = "1"
        os.execv(str(venv_py), [str(venv_py), str(here), *sys.argv[1:]])
    # No venv to fall back on — let the normal import raise a clear error.


if __name__ == "__main__":
    # --undo <folder> as a convenience CLI; otherwise launch the GUI.
    if len(sys.argv) >= 2 and sys.argv[1] == "--undo":
        target = Path(sys.argv[2]) if len(sys.argv) >= 3 else Path.cwd()
        n, errs = undo_last_run(target)
        print(f"Restored {n} file(s).")
        for e in errs:
            print("  !", e)
        sys.exit(0 if not errs else 1)
    _reexec_in_venv_if_needed()
    sys.exit(run_gui())
