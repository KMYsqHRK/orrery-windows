"""Check that VERSION is valid SemVer and strictly bumped against a base ref.

Usage:
    python tools/check_version.py --base-ref origin/master
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SEMVER_RE = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")


def parse_version(text: str) -> tuple[int, int, int]:
    """Parse a strict MAJOR.MINOR.PATCH SemVer string."""
    cleaned = text.strip()
    match = SEMVER_RE.match(cleaned)
    if not match:
        raise ValueError(
            f"Invalid version {cleaned!r}: expected MAJOR.MINOR.PATCH (e.g. 1.0.0)"
        )
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def check_bump(base_version: str | None, head_version: str) -> tuple[bool, str]:
    """Return (ok, message) verifying head_version is valid and > base_version."""
    head = parse_version(head_version)
    head_str = ".".join(map(str, head))

    if base_version is None:
        return True, f"VERSION initialized to {head_str}"

    base = parse_version(base_version)
    base_str = ".".join(map(str, base))

    if head > base:
        return True, f"VERSION bumped: {base_str} -> {head_str}"
    if head == base:
        return (
            False,
            f"VERSION was not bumped (still {head_str}). "
            f"Update VERSION to a higher SemVer (e.g. {base[0]}.{base[1]}.{base[2] + 1}) before merging.",
        )
    return (
        False,
        f"VERSION decreased ({base_str} -> {head_str}). "
        f"VERSION must be strictly greater than {base_str}.",
    )


def read_git_version(base_ref: str, rel_path: str, cwd: Path = ROOT) -> str | None:
    """Read rel_path from base_ref using git. Returns None if file did not exist in base_ref."""
    # First verify the ref itself exists so a bad ref fails loudly instead of passing.
    verify = subprocess.run(
        ["git", "rev-parse", "--verify", f"{base_ref}^{{commit}}"],
        cwd=cwd,
        capture_output=True,
        text=True,
    )
    if verify.returncode != 0:
        raise RuntimeError(f"Base ref {base_ref!r} not found: {verify.stderr.strip()}")

    show = subprocess.run(
        ["git", "show", f"{base_ref}:{rel_path}"],
        cwd=cwd,
        capture_output=True,
        text=True,
    )
    if show.returncode != 0:
        # Ref exists, so non-zero means the file does not exist in base_ref yet.
        return None
    return show.stdout


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base-ref",
        required=True,
        help="Git ref to compare against (e.g. origin/master)",
    )
    parser.add_argument(
        "--file",
        default="VERSION",
        help="Path to VERSION file relative to repo root (default: VERSION)",
    )
    args = parser.parse_args(argv)

    version_path = ROOT / args.file
    if not version_path.is_file():
        print(f"ERROR: {args.file} not found at {version_path}", file=sys.stderr)
        return 1

    head_text = version_path.read_text(encoding="utf-8")
    try:
        base_text = read_git_version(args.base_ref, args.file)
        ok, message = check_bump(base_text, head_text)
    except (RuntimeError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    stream = sys.stdout if ok else sys.stderr
    print(message, file=stream)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
