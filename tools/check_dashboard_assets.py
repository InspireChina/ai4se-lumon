"""Verify that a package build has included the compiled Dashboard frontend."""

from __future__ import annotations

from pathlib import Path


def main() -> int:
    """Return a failing status when the static Dashboard was not built."""

    root = Path(__file__).resolve().parents[1]
    static = root / "src" / "lumon" / "dashboard" / "static"
    index = static / "index.html"
    for asset in (
        index,
        static / "lumon-mark.png",
        static / "inspire-group-logo-white.png",
        static / "fonts/InterVariable.woff2",
        static / "fonts/Inter-LICENSE.txt",
    ):
        if not asset.is_file():
            print(f"Dashboard asset is missing: {asset}")
            return 1
    content = index.read_text(encoding="utf-8")
    if "/assets/" not in content:
        print(f"Dashboard index does not reference compiled assets: {index}")
        return 1
    print(f"Dashboard assets verified: {index}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
