"""Monotonic publication check and asset retention for the dev prerelease (dev-builds.yml):

    python3 tools/installers/dev_release.py check-monotonic 0.91.2-dev.510 \
        --manifest current_dev/latest.json --assets-file current_dev/assets.txt \
        --github-output "$GITHUB_OUTPUT"

    python3 tools/installers/dev_release.py prune-list --current-dir out --assets-file there.txt

The dev channel keeps recent builds' versioned installers on the `dev` GitHub prerelease
(strictly under GitHub REST API's 30-asset default single-page response) so downstream pins
such as Homebrew Cask (`the-harness@dev`) and in-flight downloads do not 404 between syncs,
while `latest.json` always points to the newest build for the desktop updater.
"""

from __future__ import annotations

import argparse
from collections.abc import Iterable
import json
from pathlib import Path
import re
import sys

DEV_VERSION_RE = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)-dev\.(0|[1-9][0-9]*)$")
ASSET_DEV_VERSION_RE = re.compile(
    r"(?<![0-9.])((?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)-dev\.(?:0|[1-9][0-9]*))(?![0-9.])"
)
DEFAULT_KEEP_BUILDS = 6
DEFAULT_MAX_ASSETS = 29


def parse_dev_version(version: str) -> tuple[int, int, int, int]:
    """Parse `<major>.<minor>.<patch>-dev.<build>` into `(major, minor, patch, build)`."""
    match = DEV_VERSION_RE.fullmatch(version) if isinstance(version, str) else None
    if not match:
        raise ValueError(f"invalid dev version: {version!r}")
    return tuple(int(part) for part in match.groups())  # type: ignore[return-value]


def extract_asset_dev_version(asset_name: str) -> str | None:
    """Return the embedded dev version string from a release asset name, or None if unversioned."""
    if not isinstance(asset_name, str) or not asset_name:
        return None
    match = ASSET_DEV_VERSION_RE.search(Path(asset_name).name)
    if not match:
        return None
    candidate = match.group(1)
    parse_dev_version(candidate)
    return candidate


def check_monotonic(
    candidate_version: str,
    manifest: dict | None = None,
    existing_assets: Iterable[str] = (),
) -> tuple[str, str]:
    """Decide whether `candidate_version` may publish onto the rolling `dev` prerelease.

    Returns `(status, reason)` where `status` is:
      - "publish": strictly newer build number and SemVer than all published dev versions.
      - "skip": out-of-order slower CI run (`candidate_build <= highest_existing_build`).
      - "downgrade": higher build number but older/equal core SemVer (e.g., un-rebased branch).
    """
    candidate_key = parse_dev_version(candidate_version)
    candidate_build = candidate_key[3]

    existing: list[tuple[tuple[int, int, int, int], str]] = []
    if isinstance(manifest, dict):
        manifest_version = manifest.get("version")
        if isinstance(manifest_version, str):
            try:
                existing.append((parse_dev_version(manifest_version), manifest_version))
            except ValueError:
                pass
    for name in existing_assets:
        version = extract_asset_dev_version(name)
        if version is not None:
            existing.append((parse_dev_version(version), version))

    if not existing:
        return ("publish", "")

    highest_build_key, highest_build_ver = max(existing, key=lambda item: (item[0][3], item[0]))
    newest_key, newest_ver = max(existing, key=lambda item: item[0])

    if candidate_build <= highest_build_key[3]:
        return ("skip", f"{candidate_version} is not newer than already-published build {highest_build_ver}")
    if candidate_key <= newest_key:
        return (
            "downgrade",
            f"{candidate_version} would downgrade core version below published {newest_ver}; rebase onto main first",
        )
    return ("publish", "")


def assets_to_delete(
    existing_assets: Iterable[str],
    current_files: Iterable[str],
    *,
    keep_builds: int = DEFAULT_KEEP_BUILDS,
    max_assets: int = DEFAULT_MAX_ASSETS,
) -> list[str]:
    """Return existing release asset names to delete after uploading `current_files`.

    Always retains every file in `current_files` (normalizing spaces to dots as GitHub Releases
    does). Retains non-`.sig` installers of the newest prior builds up to `keep_builds` total
    builds while keeping the total retained release asset count `<= max_assets` (default 29,
    fitting inside GitHub REST API's 30-asset single-page response).
    """
    current_set = {Path(str(name)).name.replace(" ", ".") for name in current_files if str(name).strip()}
    existing = [str(name).strip() for name in existing_assets if name and str(name).strip()]
    current_keys = {
        parse_dev_version(version)
        for name in current_set
        if (version := extract_asset_dev_version(name)) is not None
    }

    by_build: dict[tuple[int, int, int, int], list[str]] = {}
    for name in existing:
        if name in current_set:
            continue
        version = extract_asset_dev_version(name)
        if version is None or name.endswith(".sig"):
            continue
        key = parse_dev_version(version)
        if key not in current_keys:
            by_build.setdefault(key, []).append(name)

    kept = set(current_set)
    for key in sorted(by_build, reverse=True)[: max(0, keep_builds - 1)]:
        group = set(by_build[key])
        if len(kept | group) <= max_assets:
            kept.update(group)
        else:
            break

    return sorted(name for name in set(existing) if name not in kept)


def _write_output(line: str, github_output: Path | None) -> None:
    if github_output is not None:
        with github_output.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    else:
        print(line)


def _read_lines(path: Path | None) -> list[str]:
    if path is None or not path.is_file():
        return []
    return [line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)

    check_cmd = commands.add_parser("check-monotonic", help="check whether a dev version may publish")
    check_cmd.add_argument("version", help="candidate dev version, e.g. 0.91.2-dev.510")
    check_cmd.add_argument("--manifest", type=Path, help="path to currently published latest.json")
    check_cmd.add_argument("--assets-file", type=Path, help="newline-separated existing release asset names")
    check_cmd.add_argument("--github-output", type=Path, help="append should_publish=... to this file")

    prune_cmd = commands.add_parser("prune-list", help="print obsolete dev release asset names to delete")
    prune_cmd.add_argument("--current-dir", type=Path, required=True, help="directory of newly uploaded files")
    prune_cmd.add_argument("--assets-file", type=Path, required=True, help="newline-separated release asset names")
    prune_cmd.add_argument("--keep-builds", type=int, default=DEFAULT_KEEP_BUILDS)
    prune_cmd.add_argument("--max-assets", type=int, default=DEFAULT_MAX_ASSETS)

    args = parser.parse_args(argv)

    if args.command == "check-monotonic":
        manifest = None
        if args.manifest is not None and args.manifest.is_file():
            raw = args.manifest.read_text(encoding="utf-8").strip()
            if raw:
                manifest = json.loads(raw)
        existing_assets = _read_lines(args.assets_file)
        status, reason = check_monotonic(args.version, manifest=manifest, existing_assets=existing_assets)
        if status == "publish":
            _write_output("should_publish=true", args.github_output)
            return 0
        if status == "skip":
            print(f"::notice::Skipping dev publish: {reason}", file=sys.stderr)
            _write_output("should_publish=false", args.github_output)
            return 0
        print(f"::error::Refusing dev publish: {reason}", file=sys.stderr)
        _write_output("should_publish=false", args.github_output)
        return 1

    current_files = [path.name for path in sorted(args.current_dir.iterdir()) if path.is_file()]
    existing_assets = _read_lines(args.assets_file)
    for asset in assets_to_delete(
        existing_assets,
        current_files,
        keep_builds=args.keep_builds,
        max_assets=args.max_assets,
    ):
        print(asset)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
