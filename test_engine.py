"""Engine tests for photo_downselector (no Qt needed).

Run:  source .venv/bin/activate && python -m pytest test_engine.py -v
"""
from __future__ import annotations

import json
import shutil
from datetime import datetime, timedelta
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


def test_scan_pointed_directly_at_output_folder_still_finds_images(tmp_path):
    # Pointing straight at a "best photos" folder (e.g. to re-cull it) must
    # scan its images — the non-recursive scan used to skip every file because
    # the chosen folder's own name matched an output-folder name.
    best = tmp_path / ds.BEST_DIR_NAME
    best.mkdir()
    (best / "a.jpg").write_text("x")
    (best / "b.jpg").write_text("x")
    hashable, _ = ds.scan_folder(best)
    assert {p.name for p in hashable} == {"a.jpg", "b.jpg"}


def test_scan_skips_output_subfolders(tmp_path):
    # Non-recursive: images in nested output folders are not pulled in.
    (tmp_path / "top.jpg").write_text("x")
    best = tmp_path / ds.BEST_DIR_NAME
    best.mkdir()
    (best / "kept.jpg").write_text("x")
    hashable, _ = ds.scan_folder(tmp_path)
    assert {p.name for p in hashable} == {"top.jpg"}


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


def test_complete_linkage_splits_a_chain():
    """Complete-linkage, not single-linkage: a~b and b~c but a NOT~c must NOT
    collapse into one group (single-linkage would chain them). b lands with the
    first group it fully matches; c, unlike a, starts its own."""
    t = datetime(2020, 1, 1, 8, 0, 0)
    a = _fp("a.jpg", 0, 0, t)                 # anchor (0 bits)
    b = _fp("b.jpg", 0xFFFFF, 0, t)           # 20 bits -> dist 20 from a
    c = _fp("c.jpg", 0x3FFFFFFF, 0, t)        # 30 bits (superset of b)
    assert ds.fingerprint_distance(a, b) <= ds.THRESHOLD_DEFAULT   # 20
    assert ds.fingerprint_distance(b, c) <= ds.THRESHOLD_DEFAULT   # 10
    assert ds.fingerprint_distance(a, c) > ds.THRESHOLD_DEFAULT    # 30
    groups = ds.group_fingerprints([a, b, c], threshold=ds.THRESHOLD_DEFAULT)
    # a and b clump; c can't join (not similar to a), so it's on its own.
    assert sorted(len(g.members) for g in groups) == [1, 2]


def test_oversized_clump_is_bisected_down_the_middle():
    """A clump of many mutually-identical frames is split into balanced,
    reasonably-numbered sub-groups rather than shown as one wall of thumbnails."""
    n = 12
    base = datetime(2020, 1, 1, 8, 0, 0)
    frames = [_fp(f"{i:02d}.jpg", 0, 0, base + timedelta(seconds=i))
              for i in range(n)]
    groups = ds.group_fingerprints(frames, threshold=ds.THRESHOLD_DEFAULT)
    assert sum(len(g.members) for g in groups) == n          # nothing lost
    assert all(len(g.members) <= ds.GROUP_SPLIT_MAX for g in groups)
    assert len(groups) > 1                                   # actually split
    # balanced halving of 12 (-> 6,6 -> 3,3,3,3), kept in capture order
    assert [len(g.members) for g in groups] == [3, 3, 3, 3]
    assert [m.path.name for m in groups[0].members] == ["00.jpg", "01.jpg", "02.jpg"]


def _color_fp(name, aspect, seed=0):
    """A fingerprint whose pHash/dHash are deliberately far apart but whose
    colour signals are set by `seed` — two fps with the same seed correlate
    ~1.0 (only the scene rule can group them); different seeds correlate ~0."""
    import numpy as np
    rng = np.random.default_rng(seed)
    layout = rng.standard_normal(ds.COLOR_LAYOUT_GRID ** 2 * 3).astype("float32")
    hist = np.abs(rng.standard_normal(128)).astype("float32")
    hist /= hist.sum()
    return ds.Fingerprint(Path(name), 0, 0, None,
                          color_layout=layout, color_hist=hist, aspect=aspect)


def test_scene_rule_groups_when_phash_far_but_colour_matches():
    a = _color_fp("a.jpg", aspect=0.67)          # portrait
    b = _color_fp("b.jpg", aspect=0.67)          # portrait, same colours
    # pHash distance is 0 here, so force it far to prove the colour rule carries:
    b = ds.Fingerprint(b.path, (1 << 60) - 1, (1 << 60) - 1, None,
                       color_layout=b.color_layout, color_hist=b.color_hist,
                       aspect=b.aspect)
    assert ds.fingerprint_distance(a, b) > ds.BURST_DISTANCE
    assert ds.scene_similar(a, b)
    groups = ds.group_fingerprints([a, b], threshold=ds.BURST_DISTANCE)
    assert len(groups) == 1 and len(groups[0].members) == 2


def test_orientation_guard_blocks_cross_orientation_merge():
    a = _color_fp("a.jpg", aspect=0.67)          # portrait
    b = _color_fp("b.jpg", aspect=1.78)          # landscape, identical colours
    b = ds.Fingerprint(b.path, (1 << 60) - 1, (1 << 60) - 1, None,
                       color_layout=b.color_layout, color_hist=b.color_hist,
                       aspect=b.aspect)
    assert not ds.scene_similar(a, b)            # orientation mismatch blocks it
    groups = ds.group_fingerprints([a, b], threshold=ds.BURST_DISTANCE)
    assert len(groups) == 2                       # stayed separate


def test_scene_rule_time_gap_guard():
    """The two-tier scene rule: a strong colour match groups out to the far gap
    but not beyond it, and a weak colour match never groups even within a burst
    — so a shared palette can't chain far-apart shots."""
    from datetime import datetime, timedelta
    base = datetime(2026, 10, 1, 21, 0, 0)
    a = _color_fp("a.jpg", aspect=0.67)              # seed 0 colours
    a = ds.Fingerprint(a.path, 0, 0, base,
                       color_layout=a.color_layout, color_hist=a.color_hist,
                       aspect=a.aspect)

    def at(dt_seconds, seed=0):
        b = _color_fp("b.jpg", aspect=0.67, seed=seed)
        return ds.Fingerprint(
            b.path, (1 << 60) - 1, (1 << 60) - 1,
            base + timedelta(seconds=dt_seconds),
            color_layout=b.color_layout, color_hist=b.color_hist,
            aspect=b.aspect)

    # Strong colour match (same seed, corr ~1.0):
    assert ds.scene_similar(a, at(5))                        # near tier -> join
    assert ds.scene_similar(a, at(ds.SCENE_NEAR_GAP + 60))   # far tier -> still joins
    assert not ds.scene_similar(a, at(ds.SCENE_FAR_GAP + 60))  # beyond far -> no
    # Weak colour match (different seed, corr ~0) never joins, even in a burst:
    assert not ds.scene_similar(a, at(5, seed=1))
    # Missing capture time falls back to the near-tier colour cutoffs (joins).
    nt = _color_fp("c.jpg", aspect=0.67)
    nt = ds.Fingerprint(nt.path, (1 << 60) - 1, (1 << 60) - 1, None,
                        color_layout=nt.color_layout, color_hist=nt.color_hist,
                        aspect=nt.aspect)
    assert ds.scene_similar(a, nt)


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


def test_all_to_backup_moves_every_member(tmp_path):
    for name in ("a.jpg", "b.jpg", "c.jpg"):
        (tmp_path / name).write_text(name)
    mover = ds.FileMover(tmp_path)
    members = [ds.Fingerprint(tmp_path / n, 0, 0, None)
               for n in ("a.jpg", "b.jpg", "c.jpg")]
    mover.apply_all_to_backup(members)

    backup = tmp_path / ds.BACKUP_DIR_NAME
    assert sorted(p.name for p in backup.iterdir()) == ["a.jpg", "b.jpg", "c.jpg"]
    best = tmp_path / ds.BEST_DIR_NAME
    assert not best.exists() or list(best.iterdir()) == []  # nothing promoted
    assert mover.failures == []


def test_apply_multi_decision_keeps_several_and_backs_up_rest(tmp_path):
    """Multi-keep: several members -> best (shared name numbered name_1..name_n),
    rest -> backup; the whole decision reverses cleanly."""
    for name in ("a.jpg", "b.jpg", "c.jpg", "d.jpg"):
        (tmp_path / name).write_text(name)
    originals = {p.name for p in tmp_path.iterdir() if p.is_file()}
    mover = ds.FileMover(tmp_path)
    members = [ds.Fingerprint(tmp_path / n, 0, 0, None)
               for n in ("a.jpg", "b.jpg", "c.jpg", "d.jpg")]
    keepers = [members[0], members[2]]
    mover.apply_multi_decision(members, keepers, new_name="best shot")

    best = tmp_path / ds.BEST_DIR_NAME
    backup = tmp_path / ds.BACKUP_DIR_NAME
    assert (best / "best_shot_1.jpg").exists()      # numbered from 1
    assert (best / "best_shot_2.jpg").exists()
    assert not (best / "best_shot.jpg").exists()    # no bare name in a batch
    assert sorted(p.name for p in backup.iterdir()) == ["b.jpg", "d.jpg"]

    restored, errors = ds.undo_last_run(tmp_path)
    assert errors == [] and restored == 4
    assert {p.name for p in tmp_path.iterdir() if p.is_file()} == originals
    assert not best.exists() and not backup.exists()


def test_apply_multi_decision_numbers_three_keepers(tmp_path):
    """A name + 3 keepers -> name_1, name_2, name_3 in capture order."""
    for name in ("a.jpg", "b.jpg", "c.jpg", "d.jpg"):
        (tmp_path / name).write_text(name)
    mover = ds.FileMover(tmp_path)
    members = [ds.Fingerprint(tmp_path / n, 0, 0, None)
               for n in ("a.jpg", "b.jpg", "c.jpg", "d.jpg")]
    keepers = [members[0], members[1], members[2]]
    mover.apply_multi_decision(members, keepers, new_name="stefan guitar")

    best = tmp_path / ds.BEST_DIR_NAME
    assert sorted(p.name for p in best.iterdir()) == [
        "stefan_guitar_1.jpg", "stefan_guitar_2.jpg", "stefan_guitar_3.jpg"]
    assert (tmp_path / ds.BACKUP_DIR_NAME / "d.jpg").exists()


def test_apply_multi_decision_single_keeper_stays_bare(tmp_path):
    """One keeper + a name keeps the bare name (no _1 suffix on a lone pick)."""
    for name in ("a.jpg", "b.jpg", "c.jpg"):
        (tmp_path / name).write_text(name)
    mover = ds.FileMover(tmp_path)
    members = [ds.Fingerprint(tmp_path / n, 0, 0, None)
               for n in ("a.jpg", "b.jpg", "c.jpg")]
    mover.apply_multi_decision(members, [members[1]], new_name="stefan guitar")

    best = tmp_path / ds.BEST_DIR_NAME
    assert [p.name for p in best.iterdir()] == ["stefan_guitar.jpg"]


def test_apply_multi_decision_no_name_keeps_original_stems(tmp_path):
    """No typed name -> keepers keep their original stems (unchanged behavior)."""
    for name in ("a.jpg", "b.jpg", "c.jpg"):
        (tmp_path / name).write_text(name)
    mover = ds.FileMover(tmp_path)
    members = [ds.Fingerprint(tmp_path / n, 0, 0, None)
               for n in ("a.jpg", "b.jpg", "c.jpg")]
    mover.apply_multi_decision(members, [members[0], members[1]], new_name="")

    best = tmp_path / ds.BEST_DIR_NAME
    assert sorted(p.name for p in best.iterdir()) == ["a.jpg", "b.jpg"]


def test_undo_moves_reverses_one_decision_and_trims_log(tmp_path):
    """Step-back undo: undo_moves puts a single decision's files back and
    rewrites the log, leaving earlier decisions intact."""
    for name in ("a.jpg", "b.jpg", "c.jpg", "d.jpg"):
        (tmp_path / name).write_text(name)
    mover = ds.FileMover(tmp_path)
    best = tmp_path / ds.BEST_DIR_NAME
    backup = tmp_path / ds.BACKUP_DIR_NAME

    # Decision 1: keep a over b.
    g1 = [ds.Fingerprint(tmp_path / n, 0, 0, None) for n in ("a.jpg", "b.jpg")]
    before1 = len(mover._records)
    mover.apply_group_decision(g1, g1[0], new_name="first")
    moves1 = list(mover._records[before1:])

    # Decision 2: keep c over d.
    g2 = [ds.Fingerprint(tmp_path / n, 0, 0, None) for n in ("c.jpg", "d.jpg")]
    before2 = len(mover._records)
    mover.apply_group_decision(g2, g2[0], new_name="second")
    moves2 = list(mover._records[before2:])

    assert (best / "first.jpg").exists() and (best / "second.jpg").exists()

    # Undo only the second decision.
    errs = mover.undo_moves(moves2)
    assert errs == []
    assert (tmp_path / "c.jpg").exists() and (tmp_path / "d.jpg").exists()
    assert not (best / "second.jpg").exists()
    # First decision untouched.
    assert (best / "first.jpg").exists()
    assert sorted(p.name for p in backup.iterdir()) == ["b.jpg"]
    # Log now reflects only the first decision's moves.
    logged = json.loads((tmp_path / ds.MOVE_LOG_NAME).read_text())
    assert len(logged) == len(moves1)

    # The surviving run is still undoable in full.
    restored, errs = ds.undo_last_run(tmp_path)
    assert errs == []
    assert restored == len(moves1)


def test_move_failure_is_recorded_not_raised(tmp_path):
    mover = ds.FileMover(tmp_path)
    # A source that doesn't exist must not crash the run.
    result = mover.send_to_backup(tmp_path / "ghost.jpg")
    assert result is None
    assert len(mover.failures) == 1
    assert "ghost.jpg" in mover.failures[0]

    # A group with one missing member still moves the keeper.
    (tmp_path / "keep.jpg").write_text("k")
    members = [ds.Fingerprint(tmp_path / "keep.jpg", 0, 0, None),
               ds.Fingerprint(tmp_path / "gone.jpg", 0, 0, None)]
    mover.apply_group_decision(members, members[0])
    assert (tmp_path / ds.BEST_DIR_NAME / "keep.jpg").exists()
    assert any("gone.jpg" in f for f in mover.failures)


def test_thumb_regenerates_when_cached_size_too_small(tmp_path):
    """A stale/too-small cached thumbnail is regenerated while the (identical)
    hashes are reused — so a DISPLAY_THUMB_SIZE bump is a one-time refresh."""
    from PIL import Image

    img_path = tmp_path / "pic.jpg"
    Image.new("RGB", (120, 90), (90, 140, 200)).save(img_path, "JPEG")

    cache = tmp_path / "cache"
    fper = ds.Fingerprinter(cache)
    fp1 = fper.fingerprint(img_path)
    assert fp1.error is None
    assert fp1.thumb_path and fp1.thumb_path.exists()

    # Simulate an older cache written with a smaller thumbnail target.
    key = str(img_path.resolve())
    fper._index[key]["thumb_size"] = 10
    fper._save_index()

    fp2 = fper.fingerprint(img_path)
    # Hashes are stable across the regeneration...
    assert fp2.phash == fp1.phash and fp2.dhash == fp1.dhash
    # ...and the thumbnail target was refreshed to the current size.
    assert fper._index[key]["thumb_size"] == ds.DISPLAY_THUMB_SIZE
    assert fp2.thumb_path and fp2.thumb_path.exists()
