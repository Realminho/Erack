"""Relocatable defaults for the Windows E-Rack distribution."""
from pathlib import Path
import shutil
import sys


def default_cli(base: Path, platform: str | None = None) -> str:
    platform = sys.platform if platform is None else platform
    base = Path(base).resolve()
    name = 'arduino-cli.exe' if platform == 'win32' else 'arduino-cli'
    bundled = base / 'arduino-cli' / name
    if bundled.is_file():
        return str(bundled)
    return shutil.which(name) or shutil.which('arduino-cli') or 'arduino-cli'


def default_headers(source: str, bundled_firmware: Path) -> str:
    """Prefer the selected sketch's own files; support legacy stand-alone INOs.

    Do not automatically combine a partially populated external header set
    with the packaged release. Missing files can be selected explicitly.
    """
    source = source.strip()
    if not source:
        return ''
    sketch = Path(source).resolve()
    if sketch.suffix.lower() != '.ino' or not sketch.is_file():
        return ''
    folder = sketch.parent
    has_local = any(p.is_file() and p.suffix.lower() in {'.h', '.hpp', '.c', '.cc', '.cpp'}
                    for p in folder.iterdir()) or (folder / 'src').is_dir()
    fallback = Path(bundled_firmware).resolve()
    if not has_local and fallback.is_dir():
        return str(fallback)
    return str(folder)
