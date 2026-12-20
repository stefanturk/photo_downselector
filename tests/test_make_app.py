"""make_app.sh must bundle every local file the window imports, and nothing it doesn't."""
import re
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def test_sources_listed_in_make_app_exist():
    text = (REPO / "make_app.sh").read_text()
    block = re.search(r"SOURCES=\((.*?)\)", text, re.S).group(1).split()
    assert block == ["photo_downselector.py"]
    for name in block:
        assert (REPO / name).is_file()


def test_icon_source_and_launcher_exist():
    assert (REPO / "ui" / "logo.svg").is_file()
    assert (REPO / "app" / "launcher.c").is_file()


def test_app_does_not_import_other_local_modules():
    # The bundle only carries photo_downselector.py; a local import would crash the built app.
    text = (REPO / "photo_downselector.py").read_text()
    local = [p.stem for p in REPO.glob("*.py") if p.name not in ("photo_downselector.py", "render_logo.py", "test_engine.py")]
    for mod in local:
        assert not re.search(rf"^\s*(import|from)\s+{mod}\b", text, re.M), mod
