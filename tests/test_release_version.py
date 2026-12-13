"""Tests of the release version script (`scripts/release_version.py`)."""

import importlib.util
import io
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/release_version.py"

# `scripts/` is not a package, so the script is loaded from its file
_spec = importlib.util.spec_from_file_location("release_version", SCRIPT)
assert _spec and _spec.loader
release_version = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(release_version)


@pytest.mark.parametrize(
    ("version", "chart_version"),
    [
        ("1.2.3", "1.2.3"),
        ("0.20.0", "0.20.0"),
        ("1.2.3a1", "1.2.3-a1"),
        ("1.2.3b2", "1.2.3-b2"),
        ("1.2.3rc10", "1.2.3-rc10"),
        ("1.0.0-rc1", None),
        ("2.0.0-alpha.50", None),
        ("1.2.3rc", None),
        ("01.2.3", None),
        ("1.2.3rc01", None),
        ("1.2", None),
        ("v1.2.3", None),
        ("1.2.3\n", None),
        ("", None),
    ],
)
def test_chart_version(version: str, chart_version: str | None) -> None:
    """Only PEP 440 release versions are valid; the chart gets SemVer.

    Args:
        version: The release version.
        chart_version: The expected chart version; `None` if invalid.
    """
    if chart_version is None:
        with pytest.raises(ValueError, match="tag a new version"):
            release_version.parse(version)
        return
    assert release_version.parse(version).chart_version == chart_version


@pytest.mark.parametrize(
    ("version", "tags", "latest"),
    [
        pytest.param("0.20.0", ["v0.20.0"], True, id="first-release"),
        pytest.param("0.20.0", ["v0.19.0", "v0.20.0rc1", "v0.20.0"], True, id="higher"),
        pytest.param("0.10.0", ["v0.9.0", "v0.9.10", "v0.10.0"], True, id="numeric"),
        pytest.param("0.19.1", ["v0.19.1", "v0.20.0"], False, id="older"),
        pytest.param("0.9.0", ["v0.9.0", "v0.10.0"], False, id="older-numeric"),
        pytest.param(
            "0.20.0",
            ["v0.20.0", "v0.21.0rc1", "v1.0", "v01.0.0", "v2.0.0-x", "x3.0.0", ""],
            True,
            id="ignored",
        ),
        pytest.param("0.20.0", ["v0.19.0"], False, id="not-on-main"),
        pytest.param("0.21.0rc1", ["v0.20.0", "v0.21.0rc1"], False, id="pre-release"),
    ],
)
def test_is_latest(version: str, tags: list[str], latest: bool) -> None:
    """`latest` is the highest final release among the tags, if it's this one.

    Args:
        version: The version of the release.
        tags: The version tags on `main`.
        latest: Whether the release becomes `latest`.
    """
    assert release_version.is_latest(version, tags) is latest


@pytest.mark.parametrize(
    ("version", "tags", "decision"),
    [
        ("0.20.0", ["v0.20.0", "v0.19.0"], (True, "")),
        ("0.20.0rc1", ["v0.20.0rc1"], (False, "0.20.0rc1 is a pre-release")),
        ("0.20.0", ["v0.19.0"], (False, "v0.20.0 is not on main")),
        ("0.19.1", ["v0.19.1", "v0.20.0"], (False, "0.20.0 is a higher release")),
    ],
)
def test_latest_decision(
    version: str, tags: list[str], decision: tuple[bool, str]
) -> None:
    """The `latest` decision comes with the reason when it's no.

    Args:
        version: The version of the release.
        tags: The version tags on `main`.
        decision: The expected decision and reason.
    """
    assert release_version.latest_decision(version, tags) == decision


@pytest.mark.parametrize(
    ("tags", "highest"),
    [
        pytest.param([], None, id="none"),
        pytest.param(["", "x", "v1.0"], None, id="no-release"),
        pytest.param(["v0.20.0rc1", "v0.20.0"], "0.20.0", id="final-after-rc"),
        pytest.param(["v0.20.0a1", "v0.20.0rc1", "v0.20.0b2"], "0.20.0rc1", id="pre"),
        pytest.param(["v0.9.0", "v0.10.0rc1"], "0.10.0rc1", id="numeric"),
        pytest.param(["v0.20.0rc2", "v0.20.0rc10"], "0.20.0rc10", id="pre-numeric"),
        pytest.param(["v1.0.0", "v01.2.0"], "1.0.0", id="non-canonical"),
    ],
)
def test_highest(tags: list[str], highest: str | None) -> None:
    """The highest release in PEP 440 order, pre-releases included.

    Args:
        tags: The tags of the published releases.
        highest: The expected version; `None` if there is no release.
    """
    assert release_version.highest(tags) == highest


def _main(args: list[str], stdin: str = "") -> subprocess.CompletedProcess[str]:
    """Run the script as the workflows do.

    Args:
        args: The arguments.
        stdin: Standard input.

    Returns:
        The completed process.
    """
    return subprocess.run(  # noqa: S603 (fixed arguments, no shell)
        [sys.executable, "-I", str(SCRIPT), *args],
        input=stdin,
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize(
    ("args", "stdin", "status", "stdout", "stderr"),
    [
        (["chart-version", "1.2.3rc1"], "", 0, "chart_version=1.2.3-rc1\n", ""),
        (["chart-version", "1.2"], "", 1, "", "::error::Version '1.2' is not"),
        (["latest", "0.20.0"], "v0.20.0\nv0.19.0\n", 0, "latest=true\n", ""),
        (
            ["latest", "0.19.1"],
            "v0.20.0\nv0.19.1\n",
            0,
            "latest=false\n",
            "::notice::0.20.0 is a higher release",
        ),
        (
            ["latest", "0.20.0rc1"],
            "v0.20.0rc1\n",
            0,
            "latest=false\n",
            "::notice::0.20.0rc1 is a pre-release",
        ),
        (
            ["latest", "0.20.0"],
            "v0.19.0\n",
            0,
            "latest=false\n",
            "::notice::v0.20.0 is not on main",
        ),
        (["latest", "1.2"], "v1.2\n", 1, "", "::error::Version '1.2' is not"),
        (["highest"], "v0.1.0\nv0.2.0rc1\n", 0, "version=0.2.0rc1\n", ""),
        (["highest"], "", 0, "", "::notice::No release yet"),
    ],
)
def test_main(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    args: list[str],
    stdin: str,
    status: int,
    stdout: str,
    stderr: str,
) -> None:
    """The commands print `GITHUB_OUTPUT` lines, annotations on stderr.

    Args:
        monkeypatch: Replaces standard input.
        capsys: Captures standard output and error.
        args: The arguments.
        stdin: The tags on standard input.
        status: The expected exit status.
        stdout: The expected standard output.
        stderr: Text expected on standard error.
    """
    monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
    assert release_version.main(args) == status
    captured = capsys.readouterr()
    assert captured.out == stdout
    assert stderr in captured.err


def test_script_runs() -> None:
    """The script runs as the workflows run it; unknown commands fail."""
    result = _main(["latest", "1.0.0"], "v1.0.0\n")
    assert (result.returncode, result.stdout) == (0, "latest=true\n")
    assert _main(["other"]).returncode == 2
