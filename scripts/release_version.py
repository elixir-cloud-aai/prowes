"""Parse and order release versions, for the release and scan workflows.

One parser for every workflow that reads release versions (and for
`scripts/chart_readme.py`), so that they agree on what a release is:

- `chart-version <version>` (job `prepare` of `release.yml`): checks that
  the version is a release version in its PEP 440 form (`X.Y.Z`, or
  `X.Y.ZaN`, `X.Y.ZbN`, `X.Y.ZrcN` for pre-releases, without leading
  zeros, as setuptools-scm reports it) and prints its SemVer form, the
  chart version (`X.Y.Z-rcN`), as `chart_version=<version>`.
- `latest <version>` (job `release-image` of `release.yml`): prints
  `latest=true` if the release is final (`X.Y.Z`) and the highest final
  release among the version tags on standard input (those on `main`,
  where its own tag must be), else `latest=false`.
- `highest` (`scan.yml`): prints `version=<version>` for the highest
  release (pre-releases included, in PEP 440 order) among the tags on
  standard input (those of the published releases), or nothing if there
  is none.

Tags are `v<version>`, one per line; others are ignored. Output lines are
for `GITHUB_OUTPUT`; annotations go to standard error. Only the standard
library is used, so the workflows run it without installing anything.
"""

import argparse
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
import re
import sys

VERSION = re.compile(
    r"(?P<major>0|[1-9][0-9]*)\.(?P<minor>0|[1-9][0-9]*)\.(?P<patch>0|[1-9][0-9]*)"
    r"(?:(?P<kind>a|b|rc)(?P<number>0|[1-9][0-9]*))?",
    re.ASCII,
)
"""A release version in its PEP 440 form, without leading zeros."""
PRE_RELEASES = ("a", "b", "rc")
"""Kinds of pre-releases, in their order (final releases come after them)."""


@dataclass(frozen=True)
class Release:
    """A release version.

    Attributes:
        version: The version, e.g., `1.2.3rc1`.
        chart_version: Its SemVer form, e.g., `1.2.3-rc1`.
        final: Whether it is no pre-release.
        order: Key in PEP 440 order: the release number, then the kind of
            pre-release (final releases last) and its number.
    """

    version: str
    chart_version: str
    final: bool
    order: tuple[int, int, int, int, int]


def parse(version: str) -> Release:
    """Parse a release version.

    Args:
        version: The version, without `v`.

    Returns:
        The release.

    Raises:
        ValueError: If the version is not a release version in its PEP 440
            form.
    """
    match = VERSION.fullmatch(version)
    if match is None:
        raise ValueError(
            f"Version '{version}' is not X.Y.Z, X.Y.ZaN, X.Y.ZbN or X.Y.ZrcN:"
            " tag a new version in this form"
        )
    number = (int(match["major"]), int(match["minor"]), int(match["patch"]))
    base = ".".join(map(str, number))
    kind = match["kind"]
    pre = f"{kind}{match['number']}" if kind else ""
    rank = PRE_RELEASES.index(kind) if kind else len(PRE_RELEASES)
    return Release(
        version=version,
        chart_version=f"{base}-{pre}" if pre else base,
        final=not kind,
        order=(*number, rank, int(match["number"] or 0)),
    )


def releases(tags: Iterable[str]) -> list[Release]:
    """Parse the release versions of tags, ignoring other tags.

    Args:
        tags: Tags, e.g., `v1.2.3`.

    Returns:
        The releases of the tags that are `v<release version>`.
    """
    found = []
    for tag in tags:
        if not tag.startswith("v"):
            continue
        try:
            found.append(parse(tag[1:]))
        except ValueError:
            continue
    return found


def latest_decision(version: str, tags: Iterable[str]) -> tuple[bool, str]:
    """Decide whether a release becomes `latest`, and why not.

    Args:
        version: The version of the release.
        tags: The version tags on `main`.

    Returns:
        Whether the release is final, its tag is among `tags` and it is the
        highest final release among them; if not, the reason (else empty).

    Raises:
        ValueError: If `version` is not a release version.
    """
    release = parse(version)
    if not release.final:
        return False, f"{release.version} is a pre-release"
    finals = [other for other in releases(tags) if other.final]
    if release not in finals:
        return False, f"v{release.version} is not on main"
    top = max(finals, key=lambda other: other.order)
    if top.order != release.order:
        return False, f"{top.version} is a higher release"
    return True, ""


def is_latest(version: str, tags: Iterable[str]) -> bool:
    """Return whether a release becomes `latest` (see `latest_decision`).

    Args:
        version: The version of the release.
        tags: The version tags on `main`.

    Returns:
        Whether the release becomes `latest`.

    Raises:
        ValueError: If `version` is not a release version.
    """
    return latest_decision(version, tags)[0]


def highest(tags: Iterable[str]) -> str | None:
    """Return the highest release among tags.

    Args:
        tags: Tags of published releases.

    Returns:
        The highest version in PEP 440 order, pre-releases included; `None`
        if no tag is a release.
    """
    found = releases(tags)
    if not found:
        return None
    return max(found, key=lambda release: release.order).version


def main(argv: Sequence[str] | None = None) -> int:
    """Run a command (see the module's docstring).

    Args:
        argv: The arguments; those of the process if `None`.

    Returns:
        0 on success, 1 if the version is not a release version.
    """
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("chart-version").add_argument("version")
    commands.add_parser("latest").add_argument("version")
    commands.add_parser("highest")
    args = parser.parse_args(argv)
    try:
        if args.command == "chart-version":
            print(f"chart_version={parse(args.version).chart_version}")
            return 0
        tags = sys.stdin.read().split("\n")
        if args.command == "highest":
            version = highest(tags)
            if version is None:
                print("::notice::No release yet: skipping the scan", file=sys.stderr)
            else:
                print(f"Highest release: {version}", file=sys.stderr)
                print(f"version={version}")
            return 0
        latest, reason = latest_decision(args.version, tags)
    except ValueError as error:
        print(f"::error::{error}", file=sys.stderr)
        return 1
    if not latest:
        print(f"::notice::{reason}: latest stays where it is", file=sys.stderr)
    print(f"latest={str(latest).lower()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
