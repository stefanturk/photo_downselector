#!/usr/bin/env python3
"""Photo Downselector — find near-duplicate shots, keep the best, back up the rest.

Point it at a folder of photos. It fingerprints every image (perceptual hashes +
capture time), auto-promotes clearly distinct one-off shots into a "best photos"
folder, and for each group of look-alikes shows them side by side so you click the
keeper. The rest move to "backup photos". Nothing is ever deleted, and every run is
undoable via a move log.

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
# Extensions we can't (yet) hash — auto-promoted straight to "best photos".
PASSTHROUGH_EXTS = {".heic", ".heif"}
ALL_IMAGE_EXTS = HASHABLE_EXTS | PASSTHROUGH_EXTS

# Similarity threshold bounds (combined pHash + dHash Hamming distance).
THRESHOLD_STRICT = 6
THRESHOLD_LOOSE = 20
THRESHOLD_DEFAULT = 14

HASH_THUMB_SIZE = 256   # downscale target before hashing
DISPLAY_THUMB_SIZE = 400  # cached thumbnail long edge for the grid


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
    passthrough images (HEIC) that bypass grouping. Output folders, the cache,
    and dotfiles are skipped.
    """
    folder = Path(folder)
    hashable: list[Path] = []
    passthrough: list[Path] = []
    skip_dirs = {BEST_DIR_NAME, BACKUP_DIR_NAME, CACHE_DIR_NAME}
    for entry in sorted(folder.iterdir()):
        if not entry.is_file():
            continue
        if entry.name.startswith("."):
            continue
        if entry.parent.name in skip_dirs:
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


def _hamming(a: int, b: int) -> int:
    return bin(a ^ b).count("1")


def fingerprint_distance(a: Fingerprint, b: Fingerprint) -> int:
    """Combined pHash + dHash Hamming distance between two fingerprints."""
    return _hamming(a.phash, b.phash) + _hamming(a.dhash, b.dhash)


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
            if thumb and not thumb.exists():
                thumb = None
            if thumb is not None:
                taken = (datetime.fromisoformat(cached["taken"])
                         if cached.get("taken") else None)
                return Fingerprint(
                    path,
                    int(cached["phash"], 16),
                    int(cached["dhash"], 16),
                    taken,
                    thumb_path=thumb,
                )

        return self._compute(path, key)

    def _compute(self, path: Path, key: str) -> Fingerprint:
        # Lazy heavy imports.
        import imagehash
        from PIL import Image, ImageOps

        try:
            with Image.open(path) as im:
                im = ImageOps.exif_transpose(im)
                taken = _read_exif_datetime(im)

                # Hash off a grayscale, normalized downscale so exposure/color
                # shifts don't break matches.
                hash_src = im.convert("L")
                hash_src.thumbnail((HASH_THUMB_SIZE, HASH_THUMB_SIZE))
                phash = imagehash.phash(hash_src)
                dhash = imagehash.dhash(hash_src)

                # Display thumbnail (color), cached to disk.
                thumb = im.convert("RGB")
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
        }
        self._save_index()
        return Fingerprint(path, phash_int, dhash_int, taken,
                           thumb_path=thumb_path)


def _safe_cache_filename(path: Path) -> str:
    """A filesystem-safe, collision-resistant cache basename for a source path."""
    import hashlib
    digest = hashlib.sha1(str(path.resolve()).encode("utf-8")).hexdigest()[:16]
    return f"{path.stem}_{digest}"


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


class _UnionFind:
    def __init__(self, n: int):
        self.parent = list(range(n))

    def find(self, x: int) -> int:
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[ra] = rb


def group_fingerprints(fps: list[Fingerprint], threshold: int) -> list[Group]:
    """Cluster fingerprints into groups of the same shot via union-find.

    Two images join the same group when their combined pHash+dHash distance is
    <= threshold. Groups are returned sorted by capture time; members within a
    group are likewise sorted (missing times sort last).
    """
    valid = [fp for fp in fps if fp.error is None]
    uf = _UnionFind(len(valid))
    for i in range(len(valid)):
        for j in range(i + 1, len(valid)):
            if fingerprint_distance(valid[i], valid[j]) <= threshold:
                uf.union(i, j)

    buckets: dict[int, list[Fingerprint]] = {}
    for idx, fp in enumerate(valid):
        buckets.setdefault(uf.find(idx), []).append(fp)

    def member_key(fp: Fingerprint):
        return (fp.taken or datetime.max, fp.path.name)

    groups = [Group(sorted(members, key=member_key))
              for members in buckets.values()]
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

    def _ensure_dirs(self) -> None:
        self.best_dir.mkdir(exist_ok=True)
        self.backup_dir.mkdir(exist_ok=True)

    def promote_to_best(self, src: Path, new_name: str = "") -> Path:
        """Move one file into 'best photos', optionally renaming it."""
        self._ensure_dirs()
        src = Path(src)
        stem = sanitize_name(new_name) or src.stem
        dst = unique_destination(self.best_dir, stem, src.suffix)
        return self._move(src, dst)

    def send_to_backup(self, src: Path) -> Path:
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

    def _move(self, src: Path, dst: Path) -> Path:
        import shutil
        shutil.move(str(src), str(dst))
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
    singletons: list[Fingerprint]  # auto-promote candidates
    passthrough: list[Path]        # HEIC etc., auto-promote
    errors: list[Fingerprint]      # failed to fingerprint


def analyze_folder(folder: Path, threshold: int,
                   progress: Optional[Callable[[int, int], None]] = None
                   ) -> AnalyzeResult:
    """Scan, fingerprint, and group a folder. Pure logic; no file moves.

    progress(done, total) is called as fingerprinting proceeds.
    """
    folder = Path(folder)
    hashable, passthrough = scan_folder(folder)
    fingerprinter = Fingerprinter(folder / CACHE_DIR_NAME)

    fps: list[Fingerprint] = []
    total = len(hashable)
    for i, path in enumerate(hashable, start=1):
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

    from PySide6.QtCore import Qt, QThread, Signal, QSize
    from PySide6.QtGui import QPixmap
    from PySide6.QtWidgets import (
        QApplication, QMainWindow, QStackedWidget, QWidget, QVBoxLayout,
        QHBoxLayout, QLabel, QPushButton, QFileDialog, QProgressBar, QSlider,
        QLineEdit, QScrollArea, QGridLayout, QFrame, QDialog,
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
    QPushButton#primary { background: #4c8bf5; color: white; font-weight: 600; }
    QPushButton#primary:hover { background: #5c97f7; }
    QPushButton#primary:disabled { background: #33415c; color: #8a97ad; }
    QLineEdit { background: #2a2b33; border: 1px solid #44454f;
                border-radius: 8px; padding: 10px; font-size: 15px; }
    QProgressBar { background: #2a2b33; border: none; border-radius: 6px;
                   height: 10px; text-align: center; }
    QProgressBar::chunk { background: #4c8bf5; border-radius: 6px; }
    QScrollArea { border: none; }
    QSlider::groove:horizontal { height: 6px; background: #3a3b44;
                                 border-radius: 3px; }
    QSlider::handle:horizontal { background: #4c8bf5; width: 18px;
                                 margin: -7px 0; border-radius: 9px; }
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
                    progress=lambda d, t: self.progress.emit(d, t))
                self.done.emit(result)
            except Exception as exc:  # noqa: BLE001
                self.failed.emit(str(exc))

    def load_pixmap(fp: Fingerprint, max_px: int) -> QPixmap:
        src = str(fp.thumb_path) if fp.thumb_path else str(fp.path)
        pm = QPixmap(src)
        if pm.isNull():
            return pm
        return pm.scaled(max_px, max_px, Qt.KeepAspectRatio,
                         Qt.SmoothTransformation)

    # ---- zoom dialog -----------------------------------------------------
    class ZoomDialog(QDialog):
        def __init__(self, path: Path, parent=None):
            super().__init__(parent)
            self.setWindowTitle(path.name)
            self.resize(1000, 750)
            lay = QVBoxLayout(self)
            label = QLabel("Loading full image…")
            label.setAlignment(Qt.AlignCenter)
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setWidget(label)
            lay.addWidget(scroll)
            pm = QPixmap(str(path))
            if pm.isNull():
                label.setText(f"Could not open {path.name}")
            else:
                label.setPixmap(pm.scaled(960, 700, Qt.KeepAspectRatio,
                                          Qt.SmoothTransformation))

    # ---- clickable thumbnail --------------------------------------------
    class ThumbTile(QFrame):
        def __init__(self, fp: Fingerprint, on_select, on_zoom):
            super().__init__()
            self.fp = fp
            self.on_select = on_select
            self.on_zoom = on_zoom
            self.selected = False
            self.setObjectName("tile")
            self.setFixedSize(QSize(250, 250))
            self._update_style()
            lay = QVBoxLayout(self)
            lay.setContentsMargins(6, 6, 6, 6)
            img = QLabel()
            img.setAlignment(Qt.AlignCenter)
            pm = load_pixmap(fp, 210)
            if pm.isNull():
                img.setText(fp.path.name)
            else:
                img.setPixmap(pm)
            cap = QLabel(fp.path.name)
            cap.setAlignment(Qt.AlignCenter)
            cap.setStyleSheet("color:#9a9aa2; font-size:11px;")
            lay.addWidget(img, 1)
            lay.addWidget(cap)

        def _update_style(self):
            border = "#4c8bf5" if self.selected else "transparent"
            bg = "#26324a" if self.selected else "#2a2b33"
            self.setStyleSheet(
                f"#tile {{ background:{bg}; border:3px solid {border};"
                f" border-radius:10px; }}")

        def set_selected(self, val: bool):
            self.selected = val
            self._update_style()

        def mousePressEvent(self, event):
            self.on_select(self.fp)

        def mouseDoubleClickEvent(self, event):
            self.on_zoom(self.fp)

    # ---- main window -----------------------------------------------------
    class MainWindow(QMainWindow):
        def __init__(self):
            super().__init__()
            self.setWindowTitle("Photo Downselector")
            self.resize(1080, 820)
            self.stack = QStackedWidget()
            self.setCentralWidget(self.stack)

            self.folder: Optional[Path] = None
            self.threshold = THRESHOLD_DEFAULT
            self.mover: Optional[FileMover] = None
            self.result: Optional[AnalyzeResult] = None
            self.queue: list[Group] = []
            self.index = 0
            self.auto_count = 0
            self.best_count = 0
            self.backup_count = 0
            self.selected_fp: Optional[Fingerprint] = None
            self.tiles: list[ThumbTile] = []

            self.start_page = self._build_start_page()
            self.proc_page = self._build_processing_page()
            self.review_page = QWidget()
            self.done_page = QWidget()
            for p in (self.start_page, self.proc_page,
                      self.review_page, self.done_page):
                self.stack.addWidget(p)
            self.stack.setCurrentWidget(self.start_page)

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
            pick.clicked.connect(self._choose_folder)

            slider_row = QHBoxLayout()
            slabel = QLabel("Grouping:")
            self.slider = QSlider(Qt.Horizontal)
            self.slider.setMinimum(THRESHOLD_STRICT)
            self.slider.setMaximum(THRESHOLD_LOOSE)
            self.slider.setValue(THRESHOLD_DEFAULT)
            self.slider_value = QLabel("balanced")
            self.slider_value.setObjectName("subtitle")
            self.slider.valueChanged.connect(self._slider_changed)
            slider_row.addWidget(slabel)
            slider_row.addWidget(self.slider, 1)
            slider_row.addWidget(self.slider_value)
            slider_hint = QLabel("← stricter (only near-identical)        "
                                 "looser (merge more) →")
            slider_hint.setObjectName("subtitle")
            slider_hint.setStyleSheet("color:#80808a; font-size:11px;")

            self.start_btn = QPushButton("Start")
            self.start_btn.setObjectName("primary")
            self.start_btn.setEnabled(False)
            self.start_btn.clicked.connect(self._start)

            lay.addWidget(title)
            lay.addWidget(subtitle)
            lay.addSpacing(18)
            lay.addWidget(pick)
            lay.addWidget(self.folder_label)
            lay.addSpacing(18)
            lay.addLayout(slider_row)
            lay.addWidget(slider_hint)
            lay.addSpacing(24)
            lay.addWidget(self.start_btn)
            lay.addStretch()
            return page

        def _slider_changed(self, val: int):
            self.threshold = val
            if val <= THRESHOLD_STRICT + 2:
                self.slider_value.setText("strict")
            elif val >= THRESHOLD_LOOSE - 2:
                self.slider_value.setText("loose")
            else:
                self.slider_value.setText("balanced")

        def _choose_folder(self):
            path = QFileDialog.getExistingDirectory(self, "Choose photo folder")
            if path:
                self.folder = Path(path)
                self.folder_label.setText(str(path))
                self.start_btn.setEnabled(True)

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
            lay.addWidget(self.proc_label)
            lay.addSpacing(14)
            lay.addWidget(self.proc_bar)
            lay.addWidget(self.proc_detail)
            lay.addStretch()
            return page

        def _start(self):
            if not self.folder:
                return
            self.mover = FileMover(self.folder)
            self.proc_bar.setValue(0)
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
            self.result = result
            # Auto-promote singletons + passthrough (HEIC) straight to best.
            for fp in result.singletons:
                self.mover.promote_to_best(fp.path)
                self.auto_count += 1
                self.best_count += 1
            for path in result.passthrough:
                self.mover.promote_to_best(path)
                self.auto_count += 1
                self.best_count += 1
            self.queue = result.groups
            self.index = 0
            if not self.queue:
                self._show_done()
            else:
                self._show_group()

        # -- review page --
        def _show_group(self):
            group = self.queue[self.index]
            self.selected_fp = None
            self.tiles = []

            page = QWidget()
            lay = QVBoxLayout(page)
            lay.setContentsMargins(30, 24, 30, 24)
            lay.setSpacing(14)

            header = QLabel(
                f"Group {self.index + 1} of {len(self.queue)}  ·  "
                f"{len(group.members)} photos")
            header.setObjectName("header")
            hint = QLabel("Click the best shot (double-click to zoom in). "
                          f"Auto-sorted so far: {self.auto_count}.")
            hint.setObjectName("subtitle")
            lay.addWidget(header)
            lay.addWidget(hint)

            # thumbnail grid in a scroll area
            grid_host = QWidget()
            grid = QGridLayout(grid_host)
            grid.setSpacing(12)
            cols = min(4, len(group.members)) or 1
            for i, fp in enumerate(group.members):
                tile = ThumbTile(fp, self._select_tile, self._zoom)
                self.tiles.append(tile)
                grid.addWidget(tile, i // cols, i % cols)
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
            self.name_preview = QLabel("")
            self.name_preview.setObjectName("subtitle")
            controls.addWidget(self.name_edit, 1)
            controls.addWidget(self.name_preview)
            lay.addLayout(controls)

            btn_row = QHBoxLayout()
            skip = QPushButton("Skip group (leave in place)")
            skip.clicked.connect(self._skip_group)
            self.confirm_btn = QPushButton("Confirm & Next")
            self.confirm_btn.setObjectName("primary")
            self.confirm_btn.setEnabled(False)
            self.confirm_btn.clicked.connect(self._confirm_group)
            btn_row.addWidget(skip)
            btn_row.addStretch()
            btn_row.addWidget(self.confirm_btn)
            lay.addLayout(btn_row)

            self._swap_review_page(page)

        def _swap_review_page(self, page: QWidget):
            idx = self.stack.indexOf(self.review_page)
            self.stack.removeWidget(self.review_page)
            self.review_page.deleteLater()
            self.review_page = page
            self.stack.insertWidget(idx, page)
            self.stack.setCurrentWidget(page)

        def _select_tile(self, fp: Fingerprint):
            self.selected_fp = fp
            for tile in self.tiles:
                tile.set_selected(tile.fp.path == fp.path)
            self.confirm_btn.setEnabled(True)
            self._update_name_preview(self.name_edit.text())

        def _zoom(self, fp: Fingerprint):
            ZoomDialog(fp.path, self).exec()

        def _update_name_preview(self, text: str):
            if not self.selected_fp:
                self.name_preview.setText("")
                return
            stem = sanitize_name(text) or self.selected_fp.path.stem
            self.name_preview.setText(f"→ {stem}{self.selected_fp.path.suffix}")

        def _confirm_group(self):
            if not self.selected_fp:
                return
            group = self.queue[self.index]
            self.mover.apply_group_decision(
                group.members, self.selected_fp, self.name_edit.text())
            self.best_count += 1
            self.backup_count += len(group.members) - 1
            self._advance()

        def _skip_group(self):
            self._advance()

        def _advance(self):
            self.index += 1
            if self.index >= len(self.queue):
                self._show_done()
            else:
                self._show_group()

        # -- done page --
        def _show_done(self):
            page = QWidget()
            lay = QVBoxLayout(page)
            lay.setContentsMargins(60, 50, 60, 50)
            lay.addStretch()
            title = QLabel("All done 🎉")
            title.setObjectName("title")
            errors = self.result.errors if self.result else []
            summary = QLabel(
                f"{self.best_count} in “best photos”  "
                f"({self.auto_count} auto-sorted)\n"
                f"{self.backup_count} in “backup photos”"
                + (f"\n{len(errors)} could not be read" if errors else ""))
            summary.setObjectName("subtitle")

            open_btn = QPushButton("Open “best photos” in Finder")
            open_btn.clicked.connect(self._open_best)
            undo_btn = QPushButton("Undo this run")
            undo_btn.clicked.connect(self._undo)
            again_btn = QPushButton("Do another folder")
            again_btn.setObjectName("primary")
            again_btn.clicked.connect(self._restart)

            for w in (title, summary):
                lay.addWidget(w)
            lay.addSpacing(24)
            lay.addWidget(open_btn)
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
            self.index = 0
            self.auto_count = self.best_count = self.backup_count = 0
            self.mover = None
            self.stack.setCurrentWidget(self.start_page)

    app = QApplication.instance() or QApplication(sys.argv)
    app.setStyleSheet(STYLE)
    win = MainWindow()
    win.show()
    return app.exec()


if __name__ == "__main__":
    # --undo <folder> as a convenience CLI; otherwise launch the GUI.
    if len(sys.argv) >= 2 and sys.argv[1] == "--undo":
        target = Path(sys.argv[2]) if len(sys.argv) >= 3 else Path.cwd()
        n, errs = undo_last_run(target)
        print(f"Restored {n} file(s).")
        for e in errs:
            print("  !", e)
        sys.exit(0 if not errs else 1)
    sys.exit(run_gui())
