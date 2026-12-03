"""Copy the files this app borrows from ORRERY into third_party/orrery/.

    python tools/sync_upstream.py [PATH_TO_ORRERY_CLONE] [--ref REF]

The page loads the original cockpit's graph (bridge/orrery_view.js and .css)
unchanged, with its provider logos, its pinned xterm and the portraits
(each under the license CREDITS.md records). They are copied from a commit of an ORRERY clone, at the same
relative paths, so the host can serve them as if it sat inside ORRERY. The
commit is recorded in third_party/orrery/UPSTREAM.txt.

The clone defaults to ../orrery next to this repository and REF to
upstream/master (falling back to HEAD). Files are read from the commit, not
the working tree, so local edits in the clone never leak in.
"""
from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEST = ROOT / "third_party" / "orrery"

# Paths in ORRERY: a file, or a folder taken whole.
BORROWED = (
    "LICENSE",
    "CREDITS.md",
    "bridge/orrery_view.js",
    "bridge/orrery_view.css",
    "bridge/orbit.svg",
    "bridge/assets",
    "bridge/vendor",
    "assets/portraits_64",
)


def git(clone: Path, *args: str) -> bytes:
    return subprocess.run(["git", "-C", str(clone), *args], check=True,
                          capture_output=True).stdout


def resolve(clone: Path, ref: str | None) -> str:
    for candidate in ([ref] if ref else ["upstream/master", "HEAD"]):
        try:
            return git(clone, "rev-parse", "--verify", f"{candidate}^{{commit}}").decode().strip()
        except subprocess.CalledProcessError:
            continue
    sys.exit(f"{ref or 'upstream/master or HEAD'} is not a commit in {clone}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("clone", nargs="?", type=Path, default=ROOT.parent / "orrery")
    parser.add_argument("--ref", help="commit, branch or tag (default upstream/master, else HEAD)")
    args = parser.parse_args()
    clone = args.clone.resolve()
    commit = resolve(clone, args.ref)

    names = git(clone, "ls-tree", "-r", "-z", "--name-only", commit, "--", *BORROWED)
    files = [n for n in names.decode("utf-8").split("\0") if n]
    missing = [b for b in BORROWED if not any(f == b or f.startswith(b + "/") for f in files)]
    if missing:
        sys.exit(f"not in {commit[:12]}: {', '.join(missing)}")

    if DEST.exists():
        shutil.rmtree(DEST)  # Files ORRERY removed must go too.
    for name in files:
        target = DEST / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(git(clone, "show", f"{commit}:{name}"))
    subject = git(clone, "log", "-1", "--format=%cs %s", commit).decode().strip()
    (DEST / "UPSTREAM.txt").write_text(
        "Copied from https://github.com/gyroid-eth/orrery by tools/sync_upstream.py.\n"
        "Do not edit these files here; change them in ORRERY and sync again.\n\n"
        f"commit: {commit}\n"
        f"        {subject}\n",
        encoding="utf-8", newline="\n")
    print(f"{len(files)} files from {commit[:12]} ({subject}) -> {DEST.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
