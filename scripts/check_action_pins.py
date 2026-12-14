"""Check that the workflows pin the organisation's shared actions to releases.

The release workflow and CI use actions and reusable workflows of
`elixir-cloud-aai/.github`. Each must be pinned to the commit of one of its
releases, with that release in a comment (`uses: elixir-cloud-aai/.github/
actions/<name>@<commit SHA> # vX.Y.Z`), as Dependabot writes them, so that a
release never runs an unreleased version of them. Run by the CI job "Release
readiness" (`.github/workflows/ci.yml`) while a release is in preparation.
Findings are GitHub annotations on standard error.

Usage: `python scripts/check_action_pins.py [<repository root>]`. The tags
of `elixir-cloud-aai/.github` are read with `git ls-remote`.

Only the standard library is used, so CI runs it without installing anything.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
import re
import subprocess
import sys

SHARED = "elixir-cloud-aai/.github"
SHARED_URL = f"https://github.com/{SHARED}"
SHA = re.compile(r"[0-9a-f]{40}")
"""A full commit SHA, as pins have."""
# The `uses` key, also quoted, as YAML allows
KEY = r"""(?:uses|'uses'|"uses")"""
# A `uses:` of the shared repository (step or job), with its ref and comment;
# the owner in any case, as GitHub accepts it
USES = re.compile(
    r"^\s*(?:-\s+)?" + KEY + r":\s*['\"]?" + re.escape(SHARED) + r"(?:/[^@\s'\"#]+)?"
    r"(?:@(?P<ref>[^\s'\"#]+))?['\"]?\s*(?:#\s*(?P<comment>.*))?$",
    re.IGNORECASE,
)
# Any other `uses:` key of the shared repository (at the start of a line or
# after `{` or `,`, e.g. in flow style), which is reported rather than left
# unchecked; text in scripts (e.g. `echo 'uses: ...'`) is no key
MENTION = re.compile(
    r"(?:^\s*(?:-\s*)?|[{,]\s*)"
    + KEY
    + r":\s*['\"]?"
    + re.escape(SHARED)
    + r"(?![\w.-])",
    re.IGNORECASE,
)
VERSION = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+")
"""A release tag of the shared repository, the first word of a pin's comment."""


@dataclass(frozen=True)
class Pin:
    """One use of a shared action or reusable workflow.

    Attributes:
        path: The workflow file, relative to the repository root.
        line: The line number (from 1).
        ref: The ref after `@` (empty if there is none).
        version: The release named in the comment (empty if there is none).
        parsed: Whether the line is a `uses:` of its own; other mentions
            (e.g. in flow style) can't be checked.
    """

    path: str
    line: int
    ref: str
    version: str
    parsed: bool = True


def find_pins(root: Path) -> list[Pin]:
    """Find the uses of shared actions and reusable workflows in the workflows.

    Args:
        root: The repository root.

    Returns:
        The pins, by file and line.
    """
    found = []
    for path in sorted((root / ".github" / "workflows").glob("*.y*ml")):
        for number, line in enumerate(path.read_text().splitlines(), start=1):
            match = USES.match(line)
            if match:
                words = (match["comment"] or "").split()
                version = VERSION.fullmatch(words[0]) if words else None
                ref, release = match["ref"] or "", version.group(0) if version else ""
            elif MENTION.search(line) and not line.lstrip().startswith("#"):
                found.append(
                    Pin(path.relative_to(root).as_posix(), number, "", "", parsed=False)
                )
                continue
            else:
                continue
            found.append(
                Pin(
                    path=path.relative_to(root).as_posix(),
                    line=number,
                    ref=ref,
                    version=release,
                )
            )
    return found


def parse_tags(output: str) -> dict[str, str]:
    """Map the tags in the output of `git ls-remote --tags` to their commits.

    Args:
        output: The output: `<object>`, a tab and `refs/tags/<tag>` per
            line, plus `<tag>^{}` lines with the commit of annotated tags.

    Returns:
        The commit of each tag.
    """
    tags: dict[str, str] = {}
    peeled: dict[str, str] = {}
    for line in output.splitlines():
        sha, _, ref = line.partition("\t")
        if not ref.startswith("refs/tags/"):
            continue
        name = ref.removeprefix("refs/tags/")
        if name.endswith("^{}"):
            peeled[name.removesuffix("^{}")] = sha
        else:
            tags[name] = sha
    return tags | peeled


def check(found: Sequence[Pin], tags: dict[str, str]) -> list[str]:
    """Check the pins against the releases of the shared repository.

    Args:
        found: The pins.
        tags: The commit of each tag of the shared repository.

    Returns:
        One GitHub error annotation per pin that is not a release commit.
    """
    findings = []
    for pin in found:
        if not pin.parsed:
            problem = (
                f"can't check this use of {SHARED}: write it as "
                "`uses: <action>@<commit SHA> # vX.Y.Z` on a line of its own"
            )
        elif not SHA.fullmatch(pin.ref):
            problem = f"{SHARED} is not pinned to a commit SHA ('{pin.ref}')"
        elif not pin.version:
            problem = f"the pin of {SHARED} has no release comment ('# vX.Y.Z')"
        elif pin.version not in tags:
            problem = f"{SHARED} has no tag {pin.version}"
        elif tags[pin.version] != pin.ref:
            problem = (
                f"{pin.ref} is not the commit of {pin.version} of {SHARED} "
                f"({tags[pin.version]})"
            )
        else:
            continue
        findings.append(f"::error file={pin.path},line={pin.line}::{problem}")
    return findings


def remote_tags() -> dict[str, str]:
    """Read the tags of the shared repository.

    Returns:
        The commit of each tag.
    """
    output = subprocess.run(  # noqa: S603 (a fixed command)
        ["git", "ls-remote", "--tags", SHARED_URL],  # noqa: S607
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    ).stdout
    return parse_tags(output)


def main(
    argv: Sequence[str] | None = None, tags: Callable[[], dict[str, str]] = remote_tags
) -> int:
    """Check the pins of a repository.

    Args:
        argv: The arguments (the repository root, default: the current
            directory); those of the process if `None`.
        tags: Reads the tags of the shared repository (`remote_tags`;
            tests pass a stand-in).

    Returns:
        0 if every pin is a release commit, 1 otherwise.
    """
    args = sys.argv[1:] if argv is None else list(argv)
    root = Path(args[0]) if args else Path()
    found = find_pins(root)
    if not found:
        print(
            f"::error::no pins of {SHARED} in {root / '.github' / 'workflows'}",
            file=sys.stderr,
        )
        return 1
    try:
        known = tags()
    except (OSError, subprocess.SubprocessError) as error:
        print(f"::error::cannot read the tags of {SHARED}: {error}", file=sys.stderr)
        return 1
    findings = check(found, known)
    for finding in findings:
        print(finding, file=sys.stderr)
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
