"""Expose the bundled JetMax adapter through the existing plugin lifecycle."""
import tempfile
from pathlib import Path

from . import jetmax


def discover(plugins):
    plugins.discover()
    if "worldstate" in plugins.records:
        return
    parent = plugins.plugins_root / "perception"
    target = parent / "worldstate"
    with tempfile.TemporaryDirectory(dir=plugins.plugins_root.parent) as staging:
        folder = Path(staging) / "worldstate"
        folder.mkdir()
        manifest = (Path(jetmax.__file__).parent / "plugin.json").read_bytes()
        (folder / "plugin.json").write_bytes(manifest)
        (folder / "main.py").write_text("from astrbot_ex.worldstate.jetmax.main import Plugin\n")
        try:
            folder.rename(target)
        except FileExistsError:
            if not (target / "plugin.json").is_file():
                raise
    plugins.discover()
