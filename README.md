# Photo Downselector

Cull near-duplicate shots fast. Point it at a folder of photos; it finds the
groups of look-alikes (bursts / re-tries of the same shot), lets you click the
keeper from each group, and sorts everything into **`best photos`** and
**`backup photos`**. Clearly distinct one-off shots are auto-promoted to
**`best photos`** without asking. Nothing is ever deleted, and every run is
**undoable**.

## Get it

**Easiest:** install it from [Steezy Studio](https://github.com/stefanturk/steezy_studio), which builds the app
and puts it in your Applications folder. Mac only for now.

**From source:**


```bash
cd photo_downselector
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## Run

```bash
python3 photo_downselector.py
```

1. **Choose photo folder** and set the grouping slider
   (stricter = only near-identical; looser = merge more). Default is balanced.
2. It fingerprints every photo (cached, so re-runs are fast), then shows each
   group of look-alikes.
3. **Click the best shot** (double-click to zoom in and judge sharpness).
   Optionally type a name like `stefan guitar` → the keeper becomes
   `stefan_guitar.jpg`. Blank keeps the original name.
4. **Confirm & Next.** The keeper goes to `best photos`, the rest to
   `backup photos`. Use **Skip group** to leave a group untouched.
5. On the summary screen you can open `best photos` in Finder or **Undo this
   run**.

### Undo from the command line

```bash
python3 photo_downselector.py --undo "/path/to/your/photo/folder"
```

## How it decides "same shot"

Each image gets two perceptual hashes — pHash (overall structure/outline) and
dHash (edge/gradient layout) — computed on a grayscale, normalized downscale so
lighting and small pose changes (arms, angle) don't break a match. Images whose
combined hash distance is within the slider's threshold are grouped
(union-find). Groups and their frames are ordered by EXIF capture time.

## Notes

- Handles `.jpg` / `.jpeg` / `.png`. `.heic` / `.heif` files are auto-promoted
  straight to `best photos` for now (full HEIC grouping is a future add).
- **Move**, not copy: your originals are relocated into the two output folders.
  Nothing is deleted — every photo lands in one of them — and the move log
  (`.downselector_moves.json`) powers undo.

## Build the Mac app

```bash
./make_signing_identity.sh   # once; skip it if another Steezy Studio app already made one
./make_app.sh                # builds "Photo Downselector.app" into /Applications
```

## Tests

```bash
source .venv/bin/activate
python -m pytest test_engine.py -v
```

## License

MIT, see `LICENSE`.
