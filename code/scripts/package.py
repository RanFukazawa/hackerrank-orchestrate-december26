"""Stage and zip ``code.zip`` (SUBMISSION.md, architecture §5).

    python3 code/scripts/package.py            # -> submission-stage/ and code.zip at the repo root
    python3 code/scripts/package.py --list     # print the file list only

The solution files sit at the root of ``code.zip`` (SUBMISSION.md: "Put the
solution files directly in code.zip"), without a ``code/`` prefix. The README
says to extract them into a ``code/`` folder next to the kickoff ``dataset/``,
which keeps the documented run command (``python3 code/main.py``) working.

Included: ``code/traces/`` (one trace per scored case; SUBMISSION.md asks for
the scored agent traces). ``tests/test_packaging.py`` scans every staged text
file for absolute paths, the home-directory username and key-like strings.

Excluded:

- ``code/runs/``: model caches, the daily quota counter, the usage ledger,
  the re-queue file, measured media tokens, sample outputs and sample traces;
- caches and editor/OS files (``__pycache__``, ``*.pyc``, ``.DS_Store``),
  virtual environments, and any ``.env`` file or key file.

The rules live in :func:`excluded`; ``tests/test_packaging.py`` lists the
archive and checks them.
"""
from __future__ import annotations

import argparse
import shutil
import sys
import zipfile
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = CODE_DIR.parent

EXCLUDED_DIRS: tuple[str, ...] = ("runs",)          # top level of code/; traces/ is kept
EXCLUDED_ANY_DIR: tuple[str, ...] = ("__pycache__", ".pytest_cache", ".venv", "venv",
                                     "node_modules", ".git", ".idea", ".vscode")
EXCLUDED_NAMES: tuple[str, ...] = (".env", ".DS_Store")
EXCLUDED_SUFFIXES: tuple[str, ...] = (".pyc", ".pyo", ".pem", ".key", ".zip")


def excluded(rel: Path) -> bool:
    """``rel`` is relative to ``code/``."""
    parts = rel.parts
    if parts and parts[0] in EXCLUDED_DIRS:
        return True
    if any(p in EXCLUDED_ANY_DIR for p in parts[:-1]):
        return True
    name = parts[-1]
    if name in EXCLUDED_NAMES or (name.startswith(".env") and name != ".env.example"):
        return True
    return name.endswith(EXCLUDED_SUFFIXES)


def staged_files(code_dir: Path = CODE_DIR) -> list[str]:
    """Archive names (paths relative to ``code/``, no prefix) of every file that
    goes into code.zip."""
    out = []
    for p in sorted(code_dir.rglob("*")):
        if p.is_file() and not excluded(p.relative_to(code_dir)):
            out.append(p.relative_to(code_dir).as_posix())
    return out


def build_zip(out_zip: Path, code_dir: Path = CODE_DIR,
              stage_dir: Path | None = None) -> list[str]:
    """Copy the staged files into a fresh ``stage_dir`` (if given) and write a
    fresh ``out_zip``. Returns the archive's name list."""
    names = staged_files(code_dir)
    if stage_dir is not None:
        if stage_dir.exists():
            shutil.rmtree(stage_dir)
        for n in names:
            dst = stage_dir / n
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(code_dir / n, dst)
    if out_zip.exists():
        out_zip.unlink()
    with zipfile.ZipFile(out_zip, "w", zipfile.ZIP_DEFLATED) as z:
        for n in names:
            z.write(code_dir / n, n)
    with zipfile.ZipFile(out_zip) as z:
        return z.namelist()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--list", action="store_true", help="print the file list and exit")
    ap.add_argument("--out", type=Path, default=REPO_ROOT / "code.zip")
    args = ap.parse_args(argv)
    if args.list:
        print("\n".join(staged_files()))
        return 0
    names = build_zip(args.out, stage_dir=REPO_ROOT / "submission-stage")
    print(f"{args.out}: {len(names)} files")
    return 0


if __name__ == "__main__":
    sys.exit(main())
