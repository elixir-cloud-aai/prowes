"""Tests of `scripts/check_action_pins.py` (pins of the shared actions)."""

import importlib.util
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/check_action_pins.py"

# `scripts/` is not a package, so the script is loaded from its file
_spec = importlib.util.spec_from_file_location("check_action_pins", SCRIPT)
assert _spec and _spec.loader
pins = importlib.util.module_from_spec(_spec)
# Registered first, as its dataclasses look their module up
sys.modules["check_action_pins"] = pins
_spec.loader.exec_module(pins)

SHA = "dcd7fa1486ed33b3d7f680d00510de71bfbfb82e"
OTHER = "31f22fccc1f3c597ed7c1d1f75b2f85522155348"
TAGS = {"v1.3.0": SHA, "v1.1.0": OTHER}


def _workflow(tmp_path: Path, text: str) -> Path:
    """Write a workflow file into a repository root of its own.

    Args:
        tmp_path: The temporary directory of the test.
        text: The content of the workflow.

    Returns:
        The repository root.
    """
    workflows = tmp_path / ".github" / "workflows"
    workflows.mkdir(parents=True)
    (workflows / "ci.yml").write_text(text)
    return tmp_path


def test_finds_pins_of_actions_and_workflows(tmp_path: Path) -> None:
    """Shared actions and reusable workflows are found with their line and comment."""
    root = _workflow(
        tmp_path,
        "jobs:\n"
        "  a:\n"
        "    steps:\n"
        f"      - uses: elixir-cloud-aai/.github/actions/gate@{SHA} # v1.3.0\n"
        "      - uses: actions/checkout@abc # v1\n"
        "  b:\n"
        "    uses: elixir-cloud-aai/.github/.github/workflows/x.yml"
        f"@{OTHER}  # v1.1.0\n"
        "  # uses: elixir-cloud-aai/.github/actions/gate@dev\n"
        "      - run: echo 'uses: elixir-cloud-aai/.github/actions/gate@dev'\n",
    )
    found = pins.find_pins(root)
    assert [(p.line, p.ref, p.version) for p in found] == [
        (4, SHA, "v1.3.0"),
        (7, OTHER, "v1.1.0"),
    ]
    assert found[0].path == ".github/workflows/ci.yml"


def test_accepts_pins_to_release_commits(tmp_path: Path) -> None:
    """A pin to the commit of the release its comment names passes."""
    root = _workflow(
        tmp_path,
        f"      - uses: elixir-cloud-aai/.github/actions/gate@{SHA} # v1.3.0\n",
    )
    assert pins.check(pins.find_pins(root), TAGS) == []


@pytest.mark.parametrize(
    ("line", "message"),
    [
        (
            "uses: elixir-cloud-aai/.github/actions/gate@dev",
            "not pinned to a commit SHA",
        ),
        (f"uses: elixir-cloud-aai/.github/actions/gate@{SHA}", "no release comment"),
        (
            f"uses: elixir-cloud-aai/.github/actions/gate@{SHA} # v9.9.9",
            "no tag v9.9.9",
        ),
        (
            f"uses: elixir-cloud-aai/.github/actions/gate@{OTHER} # v1.3.0",
            "not the commit of v1.3.0",
        ),
        ("uses: elixir-cloud-aai/.github/actions/gate", "not pinned to a commit SHA"),
    ],
)
def test_reports_pins_that_are_no_release(
    tmp_path: Path, line: str, message: str
) -> None:
    """Branches, missing comments, unknown tags and other commits are reported."""
    root = _workflow(tmp_path, f"      - {line}\n")
    findings = pins.check(pins.find_pins(root), TAGS)
    assert len(findings) == 1
    assert message in findings[0]
    assert findings[0].startswith("::error file=.github/workflows/ci.yml,line=1::")


def test_parses_tags_of_ls_remote() -> None:
    """Annotated tags resolve to their commit (`^{}`), lightweight ones to theirs."""
    output = (
        f"{'1' * 40}\trefs/tags/v1.3.0\n"
        f"{SHA}\trefs/tags/v1.3.0^{{}}\n"
        f"{OTHER}\trefs/tags/v1.1.0\n"
        f"{'2' * 40}\trefs/heads/main\n"
    )
    assert pins.parse_tags(output) == TAGS


def test_main_reports_and_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`main` prints each finding and returns 1 if there is one, 0 otherwise."""
    root = _workflow(
        tmp_path, "      - uses: elixir-cloud-aai/.github/actions/gate@dev\n"
    )
    assert pins.main([str(root)], lambda: TAGS) == 1
    assert "not pinned to a commit SHA" in capsys.readouterr().err
    (root / ".github" / "workflows" / "ci.yml").write_text(
        f"      - uses: elixir-cloud-aai/.github/actions/gate@{SHA} # v1.3.0\n"
    )
    assert pins.main([str(root)], lambda: TAGS) == 0


def test_main_fails_without_pins(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A repository without pins of shared actions is an error (e.g., wrong root)."""
    root = _workflow(tmp_path, "      - uses: actions/checkout@abc # v1\n")
    assert pins.main([str(root)], lambda: TAGS) == 1
    assert "no pins" in capsys.readouterr().err


def test_this_repository_pins_only_releases() -> None:
    """This repository's workflows pin shared actions with a release comment each."""
    found = pins.find_pins(ROOT)
    assert found
    assert all(pins.SHA.fullmatch(p.ref) and p.version for p in found)


def test_release_comment_is_exactly_a_version(tmp_path: Path) -> None:
    """A comment such as `# v1.3.0-rc1` names no release, so the pin is reported."""
    root = _workflow(
        tmp_path,
        f"      - uses: elixir-cloud-aai/.github/actions/gate@{SHA} # v1.3.0-rc1\n",
    )
    findings = pins.check(pins.find_pins(root), TAGS)
    assert len(findings) == 1
    assert "no release comment" in findings[0]


def test_remote_tags_reads_ls_remote(monkeypatch: pytest.MonkeyPatch) -> None:
    """`remote_tags` runs `git ls-remote --tags` on the shared repository."""
    calls: list[list[str]] = []

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(command)
        return subprocess.CompletedProcess(
            command, 0, stdout=f"{SHA}\trefs/tags/v1.3.0\n", stderr=""
        )

    monkeypatch.setattr(pins.subprocess, "run", run)
    assert pins.remote_tags() == {"v1.3.0": SHA}
    assert calls == [["git", "ls-remote", "--tags", pins.SHARED_URL]]


def test_main_reports_unreadable_tags(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A failing `git ls-remote` is an error annotation, not a traceback."""
    root = _workflow(
        tmp_path,
        f"      - uses: elixir-cloud-aai/.github/actions/gate@{SHA} # v1.3.0\n",
    )

    def fail() -> dict[str, str]:
        raise subprocess.CalledProcessError(128, ["git", "ls-remote"])

    assert pins.main([str(root)], fail) == 1
    assert capsys.readouterr().err.startswith("::error::cannot read the tags")


def test_main_defaults_to_the_arguments_and_current_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without arguments, `main` reads `sys.argv` and checks the current directory."""
    root = _workflow(
        tmp_path,
        f"      - uses: elixir-cloud-aai/.github/actions/gate@{SHA} # v1.3.0\n",
    )
    monkeypatch.chdir(root)
    monkeypatch.setattr(pins.sys, "argv", ["check_action_pins.py"])
    assert pins.main(tags=lambda: TAGS) == 0


@pytest.mark.parametrize(
    ("line", "message"),
    [
        (
            "- uses: Elixir-Cloud-AAI/.github/actions/gate@dev",
            "not pinned to a commit SHA",
        ),
        ("- uses: elixir-cloud-aai/.github@dev", "not pinned to a commit SHA"),
        (
            "- {name: a, uses: elixir-cloud-aai/.github/actions/gate@"
            f"{SHA}}} # v1.3.0",
            "can't check",
        ),
        (
            "- 'uses': elixir-cloud-aai/.github/actions/gate@dev",
            "not pinned to a commit SHA",
        ),
        (
            '- "uses": elixir-cloud-aai/.github/actions/gate@dev',
            "not pinned to a commit SHA",
        ),
        (
            "- {name: a, 'uses': elixir-cloud-aai/.github/actions/gate@"
            f"{SHA}}} # v1.3.0",
            "can't check",
        ),
    ],
)
def test_reports_uses_in_other_forms(tmp_path: Path, line: str, message: str) -> None:
    """Other spellings of the owner and the `uses` key are checked.

    So is the bare repository; flow style is reported.
    """
    root = _workflow(tmp_path, f"      {line}\n")
    findings = pins.check(pins.find_pins(root), TAGS)
    assert len(findings) == 1
    assert message in findings[0]


@pytest.mark.parametrize("key", ["'uses'", '"uses"'])
def test_accepts_quoted_uses_keys(tmp_path: Path, key: str) -> None:
    """A release pin under a quoted `uses` key is parsed like an unquoted one."""
    root = _workflow(
        tmp_path,
        f"      - {key}: elixir-cloud-aai/.github/actions/gate@{SHA} # v1.3.0\n",
    )
    assert pins.find_pins(root) == [
        pins.Pin(".github/workflows/ci.yml", 1, SHA, "v1.3.0")
    ]
    assert pins.check(pins.find_pins(root), TAGS) == []
