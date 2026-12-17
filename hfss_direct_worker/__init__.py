"""Direct-worker HTTP transport and deployment helpers."""
from pathlib import Path

PROTOCOL = "hfss-worker/1"


def package_version(root=None):
    base = Path(root) if root else Path(__file__).resolve().parents[1]
    version_file = base / "VERSION"
    try:
        for line in version_file.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if line:
                return line
    except OSError:
        pass
    return "unknown"

