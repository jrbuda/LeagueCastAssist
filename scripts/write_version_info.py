"""Generate PyInstaller version resources from the app's single version source.

``pyproject.toml`` and ``src/league_cast_assist/__init__.py`` are the version
sources of truth. This script reads the latter and writes the two Windows
version-resource files consumed by ``build.ps1``:

    build/version_info_main.txt
    build/version_info_updater.txt

Keeping the metadata generated prevents the executable's ProductVersion from
drifting away from the version the updater compares against.
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
VERSION_SOURCE = REPO_ROOT / "src" / "league_cast_assist" / "__init__.py"
TEMPLATE = REPO_ROOT / "packaging" / "windows" / "version_info.template.txt"
OUTPUT_DIR = REPO_ROOT / "build"

COMPANY_NAME = "LeagueCastAssist contributors"
LEGAL_COPYRIGHT = "Copyright (c) 2026 LeagueCastAssist contributors"


@dataclass(frozen=True)
class VersionResourceTarget:
    output_name: str
    internal_name: str
    file_description: str
    original_filename: str


TARGETS = (
    VersionResourceTarget(
        output_name="version_info_main.txt",
        internal_name="LeagueCastAssist",
        file_description="LeagueCastAssist",
        original_filename="LeagueCastAssist.exe",
    ),
    VersionResourceTarget(
        output_name="version_info_updater.txt",
        internal_name="LeagueCastAssistUpdater",
        file_description="LeagueCastAssist updater",
        original_filename="updater.exe",
    ),
)


def read_version() -> str:
    text = VERSION_SOURCE.read_text(encoding="utf-8")
    match = re.search(r'^__version__\s*=\s*["\']([^"\']+)["\']', text, re.MULTILINE)
    if not match:
        raise RuntimeError(f"Could not find __version__ in {VERSION_SOURCE}")
    version = match.group(1).strip()
    if not re.fullmatch(r"\d+(?:\.\d+){1,3}", version):
        raise RuntimeError(f"Version {version!r} is not a dotted numeric version")
    return version


def version_comma(version: str) -> str:
    parts = [int(part) for part in version.split(".")]
    if len(parts) > 4:
        raise RuntimeError(f"Version {version!r} has too many components for a Windows resource")
    parts.extend([0] * (4 - len(parts)))
    return ", ".join(str(part) for part in parts)


def render(version: str, target: VersionResourceTarget) -> str:
    text = TEMPLATE.read_text(encoding="utf-8")
    replacements = {
        "VERSION": version,
        "VERSION_COMMA": version_comma(version),
        "COMPANY_NAME": COMPANY_NAME,
        "FILE_DESCRIPTION": target.file_description,
        "INTERNAL_NAME": target.internal_name,
        "LEGAL_COPYRIGHT": LEGAL_COPYRIGHT,
        "ORIGINAL_FILENAME": target.original_filename,
    }
    for key, value in replacements.items():
        text = text.replace(f"@{key}@", value)
    unresolved = sorted(set(re.findall(r"@[A-Z_]+@", text)))
    if unresolved:
        raise RuntimeError(f"Unresolved template placeholders: {', '.join(unresolved)}")
    return text


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=OUTPUT_DIR,
        help="Directory for the generated version files (default: build/)",
    )
    args = parser.parse_args(argv)

    version = read_version()
    output_dir: Path = args.output_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    for target in TARGETS:
        destination = output_dir / target.output_name
        destination.write_text(render(version, target), encoding="utf-8", newline="\n")
        print(f"Wrote {destination} ({version})")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except RuntimeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
