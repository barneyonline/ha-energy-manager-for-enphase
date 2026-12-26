"""Identify manifest edits that do not require integration runtime tests."""

from __future__ import annotations

import argparse
import json
import subprocess

MANIFEST = "custom_components/enphase_ev/manifest.json"
# Keep this list narrow: new and runtime-affecting keys require the full suite.
METADATA_KEYS = frozenset(
    {"categories", "codeowners", "documentation", "issue_tracker", "version"}
)


def metadata_only(base_ref: str, *, release_bump: bool = False) -> bool:
    """Compare committed manifests at the PR merge base and checked-out head."""

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], check=True, capture_output=True, text=True
        ).stdout

    try:
        base = git("merge-base", base_ref, "HEAD").strip()
        if release_bump:
            paths = git("diff", "--name-only", "--no-renames", "-z", base, "HEAD")
            if set(paths.split("\0")) - {"", MANIFEST, "CHANGELOG.md"}:
                return False
        before = json.loads(git("show", f"{base}:{MANIFEST}"))
        after = json.loads(git("show", f"HEAD:{MANIFEST}"))
    except (subprocess.CalledProcessError, ValueError):
        # Missing, invalid, added, or deleted manifests keep runtime validation.
        return False
    if not isinstance(before, dict) or not isinstance(after, dict):
        return False
    # Release bumps can skip runtime tests; missing or malformed versions cannot.
    for manifest in (before, after):
        version = manifest.get("version")
        if not isinstance(version, str) or not version.strip():
            return False
    if release_bump and before["version"] == after["version"]:
        return False
    ignored = {"version"} if release_bump else METADATA_KEYS
    # JSON comparison preserves types (Python otherwise considers True == 1).
    return json.dumps(
        {key: value for key, value in before.items() if key not in ignored},
        sort_keys=True,
    ) == json.dumps(
        {key: value for key, value in after.items() if key not in ignored},
        sort_keys=True,
    )


def main() -> int:
    """Return success only when the manifest is safe to exclude from pytest."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-ref", required=True)
    parser.add_argument("--release-bump", action="store_true")
    args = parser.parse_args()
    return 0 if metadata_only(args.base_ref, release_bump=args.release_bump) else 1


if __name__ == "__main__":
    raise SystemExit(main())
