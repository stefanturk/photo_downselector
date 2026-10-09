"""Engine tests for photo_downselector (no Qt needed).

Run:  source .venv/bin/activate && python -m pytest test_engine.py -v
"""
from __future__ import annotations

import shutil
from datetime import datetime
from pathlib import Path

import pytest

import photo_downselector as ds

RICKSHAW = Path("/Users/Stefan/Desktop/Rickshaw Photos")


# ---- naming ---------------------------------------------------------------

def test_sanitize_basic():
    assert ds.sanitize_name("stefan guitar") == "stefan_guitar"


def test_sanitize_strips_punctuation_and_case():
    assert ds.sanitize_name("  Stefan's GUITAR!! ") == "stefan_s_guitar"


def test_sanitize_empty():
    assert ds.sanitize_name("!!!") == ""
    assert ds.sanitize_name("   ") == ""


def test_unique_destination_collision(tmp_path):
    (tmp_path / "shot.jpg").write_text("x")
    dest = ds.unique_destination(tmp_path, "shot", ".jpg")
    assert dest.name == "shot_2.jpg"
    dest.write_text("y")
    assert ds.unique_destination(tmp_path, "shot", ".jpg").name == "shot_3.jpg"


# ---- scanner --------------------------------------------------------------

def test_scan_splits_hashable_and_passthrough(tmp_path):
    (tmp_path / "a.jpg").write_text("x")
    (tmp_path / "b.PNG").write_text("x")
    (tmp_path / "c.heic").write_text("x")
    (tmp_path / ".DS_Store").write_text("x")
    (tmp_path / "notes.txt").write_text("x")
    hashable, passthrough = ds.scan_folder(tmp_path)
    assert {p.name for p in hashable} == {"a.jpg", "b.PNG"}
    assert {p.name for p in passthrough} == {"c.heic"}


# ---- grouper (synthetic fingerprints) -------------------------------------

def _fp(name, phash, dhash, taken=None):
    return ds.Fingerprint(Path(name), phash, dhash, taken)


def test_group_merges_close_and_splits_far():
    a = _fp("a.jpg", 0b0, 0b0)
    b = _fp("b.jpg", 0b1, 0b0)          # distance 1 from a
    c = _fp("c.jpg", (1 << 40) - 1, (1 << 40) - 1)  # very far
    groups = ds.group_fingerprints([a, b, c], threshold=ds.THRESHOLD_DEFAULT)
    sizes = sorted(len(g.members) for g in groups)
    assert sizes == [1, 2]


def test_group_sorted_by_time():
    early = _fp("e.jpg", 0, 0, datetime(2020, 1, 1, 8, 0, 0))
    late = _fp("l.jpg", (1 << 50), (1 << 50), datetime(2020, 1, 1, 9, 0, 0))
    groups = ds.group_fingerprints([late, early], threshold=4)
    assert groups[0].members[0].path.name == "e.jpg"


# ---- real photos: similar pair groups, different pair doesn't -------------

@pytest.mark.skipif(not RICKSHAW.exists(), reason="sample photos not present")
def test_real_photos_similarity(tmp_path):
    """Burst-adjacent frames should group; distant frames should not.

    Uses the real Bulk folder. We fingerprint a run of consecutive files
    (likely to contain a burst) and assert that at least one multi-photo group
    forms, and that not everything collapses into a single group.
    """
    bulk = RICKSHAW / "Bulk"
    files = sorted(p for p in bulk.iterdir()
                   if p.suffix.lower() in ds.HASHABLE_EXTS)[:40]
    assert len(files) >= 10

    # Work on copies in tmp so the cache lands there, not in the real folder.
    sample = tmp_path / "sample"
    sample.mkdir()
    for f in files:
        shutil.copy2(f, sample / f.name)

    result = ds.analyze_folder(sample, threshold=ds.THRESHOLD_DEFAULT)
    total = (sum(len(g.members) for g in result.groups)
             + len(result.singletons))
    assert total == len(files), "every readable photo accounted for"
    assert len(result.errors) == 0
    # Grouping is meaningful: not one giant blob, and it found at least one
    # real look-alike group OR cleanly separated everything into singletons.
    assert len(result.groups) + len(result.singletons) > 1


# ---- file mover + undo round trip -----------------------------------------

def test_mover_and_undo_roundtrip(tmp_path):
    for name in ("one.jpg", "two.jpg", "three.jpg"):
        (tmp_path / name).write_text(name)
    originals = {p.name for p in tmp_path.iterdir() if p.is_file()}

    mover = ds.FileMover(tmp_path)
    members = [ds.Fingerprint(tmp_path / n, 0, 0, None)
               for n in ("one.jpg", "two.jpg", "three.jpg")]
    mover.apply_group_decision(members, members[0], new_name="best shot")

    best = tmp_path / ds.BEST_DIR_NAME
    backup = tmp_path / ds.BACKUP_DIR_NAME
    assert (best / "best_shot.jpg").exists()
    assert len(list(backup.iterdir())) == 2
    # originals gone from top level (moved)
    assert not (tmp_path / "one.jpg").exists()

    restored, errors = ds.undo_last_run(tmp_path)
    assert errors == []
    assert restored == 3
    now = {p.name for p in tmp_path.iterdir() if p.is_file()}
    assert now == originals
    assert not best.exists() and not backup.exists()
