"""Tests of the release workflows (`release.yml` and `scan.yml`).

They check what actionlint can't: the names of the jobs, that the jobs with
credentials need approval in the `release` environment, that the image is
pushed by digest, scanned, and only then attested, signed and tagged, that
the chart is packaged, checked and released as described in "Versioning and
releases" (`docs/development.md`), that the shared actions of the
organization do the checks and create the GitHub release, and they run the
shell scripts of the checks with stand-ins for `gh`, `docker` and `helm`. As
in the other repositories of the org (e.g., tes-authz and proTES), from which
the workflows are taken.
"""

import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
# Job IDs and names of `release.yml` and `scan.yml`, as in the other
# repositories of the org
RELEASE_JOBS = {
    "prepare": "Prepare release",
    "push": "Push release image",
    "scan": "Scan release image",
    "release-image": "Release image",
    "release-chart": "Release chart",
    "notify": "Notify Pubgrade",
    "publish": "Publish release",
}
SCAN_JOBS = {"scan": "Scheduled scan"}
SHARED = "elixir-cloud-aai/.github/actions"
SCAN_ACTION = f"{SHARED}/scan-image"
# The release of the shared actions that the release workflows pin
SHARED_SHA = "dcd7fa1486ed33b3d7f680d00510de71bfbfb82e"
SHARED_PIN = f"{SHARED_SHA} # v1.3.0"
# A chart file name as the release workflow packages it
CHART = "prowes-1.2.3.tgz"
# The digest of a release run's image, and another one
DIGEST = "sha256:" + "a" * 64
OTHER_DIGEST = "sha256:" + "b" * 64
# The jobs that check the downloaded chart, with the same script
CHART_CHECKS = ("release-chart", "publish")


def _load(path: Path) -> dict[str, Any]:
    """Load a workflow file.

    Args:
        path: The path of the workflow file.

    Returns:
        The workflow.
    """
    workflow: dict[str, Any] = yaml.safe_load(path.read_text())
    return workflow


def _release() -> dict[str, Any]:
    """Load `release.yml`.

    Returns:
        The workflow.
    """
    return _load(WORKFLOWS / "release.yml")


def _uses(job: dict[str, Any], action: str) -> list[dict[str, Any]]:
    """Get the steps of a job that use an action.

    Args:
        job: The job.
        action: The action, without its ref (e.g., `actions/checkout`).

    Returns:
        The steps that use the action.
    """
    return [
        step
        for step in job.get("steps", [])
        if step.get("uses", "").startswith(f"{action}@")
    ]


def _steps(job: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Get the steps of a job by name, checking that the names are unique.

    Args:
        job: The job.

    Returns:
        The steps, by name, in their order.
    """
    names = [step["name"] for step in job["steps"]]
    assert len(names) == len(set(names))
    return {step["name"]: step for step in job["steps"]}


def _script(workflow: str, job: str, step: str) -> str:
    """Get the script of a step.

    Args:
        workflow: The workflow file name.
        job: The job ID.
        step: The step name.

    Returns:
        The script (`run`).
    """
    script: str = _steps(_load(WORKFLOWS / workflow)["jobs"][job])[step]["run"]
    return script


def _run(
    script: str,
    cwd: Path,
    env: dict[str, str],
    stubs: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a step's script as GitHub runs steps without `shell:`.

    That is `bash -e` (no `pipefail`), with stand-ins for commands placed
    first in `PATH` and `GITHUB_OUTPUT` pointing to `cwd/output`. As in a
    checkout, `cwd/scripts` is the repository's `scripts/`, and `python`
    is the interpreter of the tests (as `actions/setup-python` provides
    it). Needs `bash`, GNU coreutils and `jq`, as on the GitHub runners.

    Args:
        script: The script.
        cwd: The working directory (also for the stand-ins and the output).
        env: Environment variables for the step.
        stubs: Bodies of Bash scripts that stand in for commands, by name.

    Returns:
        The completed process.
    """
    bash = shutil.which("bash")
    assert bash
    bin_dir = cwd / "bin"
    bin_dir.mkdir(exist_ok=True)
    if not (cwd / "scripts").exists():
        (cwd / "scripts").symlink_to(ROOT / "scripts", target_is_directory=True)
    stubs = {"python": f'exec "{sys.executable}" "$@"', **(stubs or {})}
    for name, body in stubs.items():
        stub = bin_dir / name
        stub.write_text(f"#!{bash}\n{body}\n")
        stub.chmod(0o755)
    (cwd / "output").touch()
    return subprocess.run(  # noqa: S603 (fixed arguments, no shell)
        [bash, "--noprofile", "--norc", "-e", "-c", script],
        capture_output=True,
        text=True,
        cwd=cwd,
        env={
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "GITHUB_OUTPUT": str(cwd / "output"),
            **env,
        },
        check=False,
    )


def test_release_triggers() -> None:
    """Releases run for version tags only; the scan weekly and on demand."""
    release: dict[Any, Any] = _release()
    assert release[True] == {"push": {"tags": ["v*"]}}
    scan: dict[Any, Any] = _load(WORKFLOWS / "scan.yml")
    assert set(scan[True]) == {"schedule", "workflow_dispatch"}


def test_release_job_names() -> None:
    """The jobs of the release workflows have the org's IDs and names."""
    for name, expected in (("release.yml", RELEASE_JOBS), ("scan.yml", SCAN_JOBS)):
        jobs = _load(WORKFLOWS / name)["jobs"]
        assert {job_id: job["name"] for job_id, job in jobs.items()} == expected


def test_secrets_in_environments() -> None:
    """Only jobs in the `dev-images` or `release` environment use secrets.

    The Docker Hub secrets are kept in these environments (branch `dev` and
    required reviewers), not as repository secrets; Codecov's token is the
    only repository secret.
    """
    for path in sorted(WORKFLOWS.glob("*.yml")):
        for name, job in _load(path)["jobs"].items():
            text = yaml.safe_dump(job)
            used = set(re.findall(r"secrets\.([A-Z_]+)", text)) - {"CODECOV_TOKEN"}
            if used:
                environment = job.get("environment")
                if isinstance(environment, dict):
                    environment = environment["name"]
                expected = "release" if path.name == "release.yml" else "dev-images"
                assert environment == expected, f"{path.name}: {name}"


def test_release_environment() -> None:
    """The release jobs that publish need approval in `release`; no others."""
    jobs = _release()["jobs"]
    approved = {name for name, job in jobs.items() if "environment" in job}
    assert approved == {"push", "release-image", "release-chart", "notify"}
    assert {jobs[name]["environment"] for name in approved} == {"release"}


def test_release_job_order() -> None:
    """Image, chart and GitHub release follow each other as documented.

    The image is pushed, scanned and only then released; the chart (whose
    default image is the released one) after the image; Pubgrade is notified
    of the released image; the GitHub release comes last, after the chart.
    """
    jobs = _release()["jobs"]
    # `needs` is a job ID or a list of them
    needs = {
        name: {job["needs"]}
        if isinstance(job.get("needs"), str)
        else set(job.get("needs", []))
        for name, job in jobs.items()
    }
    assert needs == {
        "prepare": set(),
        "push": {"prepare"},
        "scan": {"prepare", "push"},
        "release-image": {"prepare", "push", "scan"},
        "release-chart": {"prepare", "release-image"},
        "notify": {"prepare", "release-image"},
        "publish": {"prepare", "release-chart"},
    }
    # No job runs after a failed or skipped one; conditions only on `prepare`
    # (see `test_release_upstream_or_own_organization`) and `notify`
    assert {name for name, job in jobs.items() if "if" in job} == {
        "prepare",
        "notify",
    }


def test_image_name() -> None:
    """The workflows publish and scan the same image, of `DOCKERHUB_ORG`."""
    expected = "docker.io/${{ vars.DOCKERHUB_ORG || 'elixircloud' }}/prowes"
    for name in ("ci.yml", "release.yml", "scan.yml"):
        assert _load(WORKFLOWS / name)["env"]["IMAGE_NAME"] == expected


def test_scan_jobs() -> None:
    """Images are scanned in jobs without credentials or signing identity.

    The Trivy action resolves the Trivy binary at run time, so the jobs that
    run it have no environment (and so no Docker Hub secrets), no secrets
    and no permissions beyond reading the repository and uploading to code
    scanning. Each workflow has exactly one such job, `scan`.
    """
    for path in sorted(WORKFLOWS.glob("*.yml")):
        jobs = _load(path)["jobs"]
        scanning = [name for name, job in jobs.items() if _uses(job, SCAN_ACTION)]
        assert scanning == ["scan"], path.name
        job = jobs["scan"]
        assert "environment" not in job, path.name
        assert "secrets." not in yaml.safe_dump(job), path.name
        assert set(job["permissions"].items()) <= {
            ("contents", "read"),
            ("security-events", "write"),
        }, path.name


def test_release_scan() -> None:
    """The release scans the pushed digest, fails on pip and uploads nothing."""
    (scan,) = _uses(_release()["jobs"]["scan"], SCAN_ACTION)
    assert scan["with"] == {
        "image": "${{ env.IMAGE_NAME }}@${{ needs.push.outputs.digest }}",
        "category": "release",
        "upload": "false",
        "fail-on-pip": "true",
    }


@pytest.mark.parametrize(
    ("workflow", "signer"), [("ci.yml", "publish"), ("release.yml", "release-image")]
)
def test_image_signed_after_scan(workflow: str, signer: str) -> None:
    """Images are attested, signed and tagged only after the scan passed.

    `push` pushes the image by digest with SBOM and provenance attestations;
    the signing job needs `scan` (which scans that digest), attests the
    digest's build provenance and signs it (keyless, with the job's OIDC
    token) before it tags it.

    Args:
        workflow: The workflow file name.
        signer: The job that attests, signs and tags the image.
    """
    jobs = _load(WORKFLOWS / workflow)["jobs"]
    assert "push" in jobs["scan"]["needs"]
    assert "scan" in jobs[signer]["needs"]
    (build,) = _uses(jobs["push"], "docker/build-push-action")
    assert build["with"]["sbom"] is True
    assert build["with"]["provenance"] == "mode=max"
    assert "push-by-digest=true" in build["with"]["outputs"]
    assert "tags" not in build["with"]
    job = jobs[signer]
    assert job["permissions"]["id-token"] == "write"
    assert job["permissions"]["attestations"] == "write"
    steps = _steps(job)
    attest = steps["Attest build provenance"]
    assert attest["uses"].startswith("actions/attest-build-provenance@")
    assert attest["with"]["subject-digest"] == "${{ env.DIGEST }}"
    assert attest["with"]["push-to-registry"] is True
    sign = steps["Sign image"]
    assert sign["run"] == 'cosign sign --yes "${IMAGE_NAME}@${DIGEST}"'
    # Steps of `ci.yml` run only for the head of the branch, as the tags
    assert attest.get("if") == sign.get("if") == steps["Tag image"].get("if")
    names = list(steps)
    assert names.index("Attest build provenance") < names.index("Tag image")
    assert names.index("Sign image") < names.index("Tag image")


def test_release_image_tags() -> None:
    """The release tags the image with its version, and `latest` if highest.

    Only `release-image` tags `latest`, after the check of whether this is
    the highest release; the build (`push`) tags nothing. What the tags
    are is covered by `test_image_tag_runs` and `test_image_latest_tag_runs`.
    """
    jobs = _release()["jobs"]
    steps = _steps(jobs["release-image"])
    names = list(steps)
    assert names.index("Check whether this is the highest release") == (
        names.index("Tag image") - 1
    )
    tag = steps["Tag image"]
    assert tag["env"] == {"LATEST": "${{ steps.latest.outputs.latest }}"}
    for job_id, job in jobs.items():
        if job_id != "release-image":
            assert ":latest" not in yaml.safe_dump(job), job_id
    assert "latest=false" in yaml.safe_dump(jobs["push"])
    # The image reports the release version, passed to the build
    (build,) = _uses(jobs["push"], "docker/build-push-action")
    assert build["with"]["build-args"] == (
        "SETUPTOOLS_SCM_PRETEND_VERSION=${{ needs.prepare.outputs.version }}"
    )
    check = _steps(jobs["push"])["Check app version of image"]["run"]
    assert "version('pro-wes')" in check
    assert '"${actual}" != "${VERSION}"' in check


def test_shared_release_actions() -> None:
    """The shared actions check the release and create the GitHub release.

    `prepare` runs `check-release` (tag, commit on `main`, CI, citation
    metadata) and `publish-release` with `check-only` (the curated notes,
    no published release yet) before anything else that reads the tagged
    commit; `publish` runs `publish-release` with the chart and its Sigstore
    bundle as assets. All pinned to the same release of the shared actions.
    """
    jobs = _release()["jobs"]
    prepare = list(_steps(jobs["prepare"]).values())
    assert [step["name"] for step in prepare[:3]] == [
        "Check out repository",
        "Check release tag and commit",
        "Check release notes",
    ]
    check, notes = prepare[1], prepare[2]
    assert check["uses"] == f"{SHARED}/check-release@{SHARED_SHA}"
    assert check["id"] == "release"
    # The defaults: tag of the run, branch `main`, CI of a push to `dev`,
    # `CITATION.cff`; the package version is the tag (setuptools-scm)
    assert "with" not in check
    assert notes["uses"].startswith(f"{SHARED}/publish-release@")
    assert notes["with"] == {
        "notes": "docs/releases/${{ steps.release.outputs.version }}.md",
        "commit": "${{ steps.release.outputs.sha }}",
        "check-only": "true",
    }
    assert jobs["prepare"]["outputs"]["version"] == (
        "${{ steps.release.outputs.version }}"
    )
    assert jobs["prepare"]["outputs"]["sha"] == "${{ steps.release.outputs.sha }}"
    (create,) = _uses(jobs["publish"], f"{SHARED}/publish-release")
    chart = "dist/${{ needs.prepare.outputs.chart_file }}"
    assert create["with"] == {
        "notes": "docs/releases/${{ needs.prepare.outputs.version }}.md",
        "commit": "${{ needs.prepare.outputs.sha }}",
        "assets": f"{chart}\n{chart}.sigstore.json\n",
    }
    assert jobs["publish"]["permissions"] == {"contents": "write"}
    for path in ("release.yml", "scan.yml"):
        text = (WORKFLOWS / path).read_text()
        pins = set(re.findall(rf"uses: {re.escape(SHARED)}/[a-z-]+@(.*)", text))
        assert pins == {SHARED_PIN}, path


def test_no_code_before_release_check() -> None:
    """No code of the tagged commit runs before the shared actions checked it.

    Python is set up (with a fixed version only: no `python-version-file` or
    cache, which read files of the commit) and the scripts run after the
    checks of the tag, the commit and the notes.
    """
    steps = _steps(_release()["jobs"]["prepare"])
    names = list(steps)
    for later in ("Set up Python", "Check that dependencies are releases"):
        assert names.index("Check release notes") < names.index(later)
    assert steps["Set up Python"]["with"] == {"python-version": "3.13"}
    for name in names[: names.index("Set up Python")]:
        assert "scripts/" not in steps[name].get("run", ""), name
    assert steps["Check that dependencies are releases"]["run"] == (
        "python scripts/check_release_pins.py"
    )


def test_release_chart_packaged() -> None:
    """The release packages the chart with the library and the published image.

    The package has the chart version (the SemVer form of the release
    version) as `version` and the release version as `appVersion` (the
    default tag of the image), the library chart in the version of
    `Chart.lock`, and the published image (`IMAGE_NAME` without the registry,
    as in `values.yaml`, also in forks with another `DOCKERHUB_ORG`) without
    a tag of its own; the packaged files are checked, not only the copy that
    is packaged.
    """
    prepare = _release()["jobs"]["prepare"]
    steps = _steps(prepare)
    step = steps["Package chart"]
    assert step["id"] == "chart"
    assert step["env"] == {
        "VERSION": "${{ steps.release.outputs.version }}",
        "CHART_VERSION": "${{ steps.version.outputs.chart_version }}",
    }
    script = " ".join(step["run"].replace("\\\n", " ").split())
    assert "helm dependency build deployment" in script
    assert "(cd deployment && sha256sum -c charts.sha256)" in script
    assert '--version "${CHART_VERSION}" --app-version "${VERSION}"' in script
    assert 'image="${IMAGE_NAME#docker.io/}"' in script
    assert (
        "IMAGE=\"${image}\" yq -i '.prowes.image = strenv(IMAGE)'"
        ' "${chart}/values.yaml"'
    ) in script
    assert 'python scripts/chart_readme.py "${chart}/README.md" "v${VERSION}"' in script
    assert 'helm lint "${chart}" --strict -f deployment/ci/test-values.yaml' in script
    packaged = 'tar -xzOf "${package}" prowes/'
    assert f'{packaged}README.md | cmp - "${{chart}}/README.md"' in script
    assert (
        f'{packaged}charts/foca-common/Chart.yaml | yq .version)"' in script
        and "\"$(yq '.dependencies[0].version' deployment/Chart.lock)\"" in script
    )
    assert f'{packaged}values.yaml | yq .prowes.image)" == "${{image}}" ]]' in script
    assert f'{packaged}values.yaml | yq .prowes.tag)" == "" ]]' in script
    assert f'{packaged}Chart.yaml | yq .appVersion)" == "${{VERSION}}" ]]' in script
    assert prepare["outputs"]["chart_file"] == "${{ steps.chart.outputs.file }}"
    assert prepare["outputs"]["chart_sha256"] == "${{ steps.chart.outputs.sha256 }}"
    # Re-runs of all jobs replace the chart, so its checksum is the new one
    assert steps["Upload chart"]["with"]["overwrite"] is True


def test_release_chart_image_value() -> None:
    """The values that the release checks are those of the chart's app image."""
    values = yaml.safe_load((ROOT / "deployment" / "values.yaml").read_text())
    assert values["prowes"]["image"] == "elixircloud/prowes"
    assert values["prowes"]["tag"] == ""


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
        ("", None),
    ],
)
def test_chart_version_runs(
    tmp_path: Path, version: str, chart_version: str | None
) -> None:
    """Only versions in their PEP 440 form are released, with a SemVer chart.

    `scripts/chart_readme.py` uses the same parser for the packaged README.

    Args:
        tmp_path: The working directory of the step.
        version: The release version (output of check-release).
        chart_version: The expected chart version; `None` if rejected.
    """
    script = _script("release.yml", "prepare", "Derive chart version")
    result = _run(script, tmp_path, {"VERSION": version})
    output = (tmp_path / "output").read_text()
    if chart_version is None:
        assert result.returncode != 0
        assert "tag a new version" in result.stderr
        assert output == ""
        return
    assert result.returncode == 0, result.stdout + result.stderr
    assert output == f"chart_version={chart_version}\n"


CHART_CHECK = "bash scripts/check_chart_artifact.sh"
"""The chart check that `release-chart` and `publish` run."""


@pytest.mark.parametrize(
    ("workflow", "job", "step", "call", "forbidden"),
    [
        pytest.param(
            "release.yml",
            "prepare",
            "Derive chart version",
            "python scripts/release_version.py chart-version ",
            "BASH_REMATCH",
            id="chart-version",
        ),
        pytest.param(
            "release.yml",
            "release-image",
            "Check whether this is the highest release",
            "python scripts/release_version.py latest ",
            "BASH_REMATCH",
            id="latest",
        ),
        pytest.param(
            "scan.yml",
            "scan",
            "Find the highest release",
            "python scripts/release_version.py highest ",
            "BASH_REMATCH",
            id="highest",
        ),
        pytest.param(
            "release.yml",
            "push",
            "Check that the version isn't released yet",
            "bash scripts/image_digest.sh lookup ",
            "imagetools inspect",
            id="push-lookup",
        ),
        pytest.param(
            "release.yml",
            "release-image",
            "Check the version tag",
            "bash scripts/image_digest.sh lookup ",
            "imagetools inspect",
            id="version-tag-lookup",
        ),
        pytest.param(
            "release.yml",
            "release-image",
            "Tag image",
            "bash scripts/image_digest.sh lookup ",
            "imagetools inspect",
            id="tag-lookup",
        ),
    ],
)
def test_steps_use_scripts(
    workflow: str, job: str, step: str, call: str, forbidden: str
) -> None:
    """Version parsing and digest lookups run in the shared scripts.

    `scripts/release_version.py` parses and orders versions, and
    `scripts/image_digest.sh` looks up the digests of tags, so that no step
    has a version pattern or a lookup of its own (their logic is tested
    with the scripts and with runs of the steps).

    Args:
        workflow: The workflow file name.
        job: The job ID.
        step: The step name.
        call: The call of the script, once in the step.
        forbidden: Text of the inline variant, not in the step.
    """
    script = _script(workflow, job, step)
    assert script.count(call) == 1, script
    assert forbidden not in script, script


@pytest.mark.parametrize("job", CHART_CHECKS)
def test_chart_check_step(job: str) -> None:
    """`release-chart` and `publish` check the chart with one script.

    Both check out the release commit first, for the script.

    Args:
        job: The job.
    """
    steps = _steps(_release()["jobs"][job])
    assert steps["Check chart"]["run"].strip() == CHART_CHECK
    (checkout,) = _uses(_release()["jobs"][job], "actions/checkout")
    assert checkout["with"]["ref"] == "${{ needs.prepare.outputs.sha }}"
    names = list(steps)
    assert names.index(checkout["name"]) < names.index("Check chart")


@pytest.mark.parametrize(
    ("extra", "rename", "tamper", "empty", "file", "sha256", "passes"),
    [
        pytest.param(None, None, False, False, CHART, None, True, id="good"),
        pytest.param(None, None, True, False, CHART, None, False, id="wrong-hash"),
        # Sorts before the chart
        pytest.param("other.tgz", None, False, False, CHART, None, False, id="extra"),
        # Sorts after the chart, so only the count rejects it
        pytest.param("zzz", None, False, False, CHART, None, False, id="extra-after"),
        pytest.param(".hidden", None, False, False, CHART, None, False, id="hidden"),
        pytest.param(
            None, "prowes-9.9.9.tgz", False, False, CHART, None, False, id="renamed"
        ),
        pytest.param(None, None, False, True, CHART, None, False, id="empty"),
        pytest.param(None, None, False, False, "../x.tgz", None, False, id="bad-name"),
        pytest.param(
            None,
            "prowes-1.tar",
            False,
            False,
            "prowes-1.tar",
            None,
            False,
            id="not-tgz",
        ),
        pytest.param(None, None, False, False, CHART, "abc", False, id="bad-hash"),
        pytest.param(None, None, False, False, CHART, "", False, id="no-hash"),
        pytest.param(None, None, False, False, CHART, "A" * 64, False, id="upper-hash"),
    ],
)
def test_chart_check_runs(
    tmp_path: Path,
    extra: str | None,
    rename: str | None,
    tamper: bool,
    empty: bool,
    file: str,
    sha256: str | None,
    passes: bool,
) -> None:
    """The chart checks pass only for the chart that `prepare` packaged.

    Any job of the run can replace the artifact, so `release-chart` and
    `publish` check that `dist/` holds exactly the file of `prepare` (its
    name and SHA-256, as outputs of `prepare`).

    Args:
        tmp_path: The working directory of the step.
        extra: A file added to the artifact, if any.
        rename: The name the chart is renamed to in the artifact, if any.
        tamper: Whether the chart's content is changed after packaging.
        empty: Whether the artifact holds no file at all.
        file: The chart file name output by `prepare`.
        sha256: The checksum output by `prepare` (that of the chart if None).
        passes: Whether the check passes.
    """
    script = CHART_CHECK
    dist = tmp_path / "dist"
    dist.mkdir()
    chart = dist / CHART
    chart.write_bytes(b"chart")
    digest = hashlib.sha256(chart.read_bytes()).hexdigest()
    if tamper:
        chart.write_bytes(b"other chart")
    if rename:
        chart.rename(dist / rename)
    if extra:
        (dist / extra).write_bytes(b"extra")
    if empty:
        chart.unlink()
    env = {"FILE": file, "SHA256": digest if sha256 is None else sha256}
    result = _run(script, tmp_path, env)
    assert (result.returncode == 0) == passes, result.stdout + result.stderr


def test_chart_checked_before_release() -> None:
    """The chart is checked before it is pushed, signed or attached.

    `release-chart` pushes, attests and signs only the checked file (by the
    digest of the push, and as a file with a Sigstore bundle, uploaded as
    the artifact `chart-signature`); `publish` downloads the signature only
    after its own check, which allows nothing but the chart in `dist/`.
    """
    jobs = _release()["jobs"]
    job = jobs["release-chart"]
    assert job["permissions"] == {
        "contents": "read",
        "packages": "write",
        "id-token": "write",
        "attestations": "write",
    }
    assert job["env"] == {
        "VERSION": "${{ needs.prepare.outputs.chart_version }}",
        "FILE": "${{ needs.prepare.outputs.chart_file }}",
        "SHA256": "${{ needs.prepare.outputs.chart_sha256 }}",
    }
    steps = _steps(job)
    names = list(steps)
    assert steps["Download chart"]["with"] == {"name": "chart", "path": "dist/"}
    check = steps["Check chart"]
    assert "continue-on-error" not in check
    assert "if" not in check
    for later in (
        "Check whether the chart version is released",
        "Push chart",
        "Attest chart provenance",
        "Attest chart file provenance",
        "Sign chart",
        "Sign chart file",
    ):
        assert names.index("Check chart") < names.index(later), later
    assert names.index("Check whether the chart version is released") < (
        names.index("Push chart")
    )
    assert steps["Push chart"]["env"]["PUBLISHED"] == (
        "${{ steps.published.outputs.published }}"
    )
    assert steps["Check whether the chart version is released"]["id"] == "published"
    attest = steps["Attest chart provenance"]["with"]
    assert attest["subject-name"] == "${{ steps.repository.outputs.name }}/prowes"
    assert attest["subject-digest"] == "${{ steps.push.outputs.digest }}"
    assert attest["push-to-registry"] is True
    assert steps["Attest chart file provenance"]["with"]["subject-path"] == (
        "dist/${{ needs.prepare.outputs.chart_file }}"
    )
    assert steps["Sign chart"]["run"] == (
        'cosign sign --yes "${REPOSITORY}/prowes@${DIGEST}"'
    )
    assert (
        'cosign sign-blob --yes --bundle "signature/${FILE}.sigstore.json"'
        ' "dist/${FILE}"'
    ) in steps["Sign chart file"]["run"]
    assert steps["Upload chart signature"]["with"]["name"] == "chart-signature"
    assert steps["Upload chart signature"]["with"]["path"] == "signature/"
    publish = list(_steps(jobs["publish"]))
    assert publish.index("Download chart") < publish.index("Check chart")
    assert publish.index("Check chart") < publish.index("Download chart signature")
    assert publish.index("Download chart signature") < publish.index("Create release")


@pytest.mark.parametrize(
    ("owner", "repository"),
    [
        ("elixir-cloud-aai", "ghcr.io/elixir-cloud-aai/charts"),
        ("Some-User", "ghcr.io/some-user/charts"),
    ],
)
def test_chart_repository_runs(tmp_path: Path, owner: str, repository: str) -> None:
    """The chart goes to the owner's GHCR namespace, in lowercase.

    Args:
        tmp_path: The working directory of the step.
        owner: The owner of the repository.
        repository: The expected OCI repository of the chart.
    """
    script = _script("release.yml", "release-chart", "Determine chart repository")
    result = _run(script, tmp_path, {"OWNER": owner})
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "output").read_text() == f"name={repository}\n"


@pytest.mark.parametrize(
    ("show", "releases", "published", "message"),
    [
        pytest.param("exit 0", "0", "true", "published already", id="published"),
        pytest.param(
            "echo 'Error: ghcr.io/x/charts/prowes:1.2.3: not found' >&2; exit 1",
            "3",
            "false",
            None,
            id="not-found",
        ),
        pytest.param(
            "echo 'Error: denied: denied' >&2; exit 1",
            "0",
            "false",
            "First release",
            id="first-release",
        ),
        pytest.param(
            "echo 'Error: denied: denied' >&2; exit 1",
            "1",
            None,
            "Cannot check",
            id="denied-after-release",
        ),
        pytest.param(
            "echo 'Error: connection refused' >&2; exit 1",
            "0",
            None,
            "Cannot check",
            id="other-error",
        ),
    ],
)
def test_chart_version_check_runs(
    tmp_path: Path,
    show: str,
    releases: str,
    published: str | None,
    message: str | None,
) -> None:
    """Whether GHCR has the chart version decides between push and check.

    Args:
        tmp_path: The working directory of the step.
        show: The body of the `helm` stand-in (`helm show chart`).
        releases: The number of published GitHub releases (`gh`).
        published: The expected output `published`; `None` if the step
            fails.
        message: Text expected in the output, if any.
    """
    script = _script(
        "release.yml",
        "release-chart",
        "Check whether the chart version is released",
    )
    stubs = {
        "helm": (
            '[[ "$*" == "show chart oci://ghcr.io/x/charts/prowes --version 1.2.3" ]]'
            f" || exit 99\n{show}"
        ),
        "gh": (
            '[[ "$*" == "release list --exclude-drafts --limit 1 --json tagName'
            ' --jq length" ]] || exit 99\n'
            f"echo {releases}"
        ),
    }
    env = {"REPOSITORY": "ghcr.io/x/charts", "VERSION": "1.2.3"}
    result = _run(script, tmp_path, env, stubs)
    assert (result.returncode == 0) == (published is not None), result.stdout
    expected = "" if published is None else f"published={published}\n"
    assert (tmp_path / "output").read_text() == expected
    if message:
        assert message in result.stdout + result.stderr


@pytest.mark.parametrize(
    ("step", "inspect", "passes"),
    [
        pytest.param("push", "missing", True, id="push-new"),
        pytest.param("push", DIGEST, False, id="push-released"),
        pytest.param("push", "error", False, id="push-error"),
        pytest.param("release-image", "missing", True, id="tag-new"),
        pytest.param("release-image", DIGEST, True, id="tag-same-digest"),
        pytest.param("release-image", OTHER_DIGEST, False, id="tag-other-digest"),
        pytest.param("release-image", "error", False, id="tag-error"),
    ],
)
def test_image_version_check_runs(
    tmp_path: Path, step: str, inspect: str, passes: bool
) -> None:
    """Released image tags are never replaced.

    `push` stops if the version tag exists; `release-image` only if it
    points to another digest than the run's (re-runs of failed jobs pass).
    Lookups that fail for another reason than a missing tag fail the step.

    Args:
        tmp_path: The working directory of the step.
        step: The job whose check runs.
        inspect: What the registry reports for the version tag: `missing`,
            `error` or the digest it points to.
        passes: Whether the check passes.
    """
    name = {
        "push": "Check that the version isn't released yet",
        "release-image": "Check the version tag",
    }[step]
    script = _script("release.yml", step, name)
    body = {
        "missing": "echo 'ERROR: docker.io/x/prowes:1.2.3: not found'; exit 1",
        "error": "echo 'ERROR: toomanyrequests'; exit 1",
    }.get(inspect, f'echo \'{{"digest": "{inspect}"}}\'')
    stubs = {
        "docker": (
            '[[ "$*" == "buildx imagetools inspect docker.io/x/prowes:1.2.3'
            ' --format {{ json .Manifest }}" ]] || exit 99\n'
            f"{body}"
        )
    }
    env = {"IMAGE_NAME": "docker.io/x/prowes", "VERSION": "1.2.3", "DIGEST": DIGEST}
    result = _run(script, tmp_path, env, stubs)
    assert (result.returncode == 0) == passes, result.stdout + result.stderr


def test_notify() -> None:
    """Pubgrade is notified of the version tag, once the repository is registered.

    Both variables must be set (`PUBGRADE_URL` alone is an organization
    variable); the image is named without the registry, as Pubgrade expects.
    """
    job = _release()["jobs"]["notify"]
    assert job["if"] == "vars.PUBGRADE_URL != '' && vars.PUBGRADE_REPOSITORY_ID != ''"
    assert job["permissions"] == {}
    (step,) = _uses(job, "elixir-cloud-aai/Pubgrade/actions/notify")
    assert step["with"] == {
        "url": "${{ vars.PUBGRADE_URL }}",
        "repository-id": "${{ vars.PUBGRADE_REPOSITORY_ID }}",
        "token": "${{ secrets.PUBGRADE_TOKEN }}",
        "image": (
            "${{ vars.DOCKERHUB_ORG || 'elixircloud' }}/prowes:"
            "${{ needs.prepare.outputs.version }}"
        ),
        "git-tag": "${{ github.ref_name }}",
    }


def test_scheduled_scan_waits_for_release() -> None:
    """The weekly scan scans the image of the highest release, if any."""
    steps = _steps(_load(WORKFLOWS / "scan.yml")["jobs"]["scan"])
    names = list(steps)
    find = steps["Find the highest release"]
    (scan,) = (
        step for step in steps.values() if step.get("uses", "").startswith(SCAN_ACTION)
    )
    assert names.index(find["name"]) < names.index(scan["name"])
    assert scan["if"] == f"steps.{find['id']}.outputs.version != ''"
    assert scan["with"]["image"] == (
        f"${{{{ env.IMAGE_NAME }}}}:${{{{ steps.{find['id']}.outputs.version }}}}"
    )
    # Code scanning only in this repository, not in forks
    assert scan["with"]["upload"] == (
        "${{ github.repository_owner == 'elixir-cloud-aai' }}"
    )


def test_scheduled_scan_checks_out_default_branch() -> None:
    """The weekly scan uses the default branch's code, also when run by hand.

    Manual runs (`workflow_dispatch`) run only on the default branch, so
    that their findings are filed under it, and the checkout names the
    default branch, so that the script and accepted findings of another
    branch aren't used by accident (no security boundary: a branch can
    change the workflow itself). Should an event carry no repository, the
    empty ref checks out the run's own ref, which for scheduled runs is the
    default branch as well.
    """
    workflow: dict[Any, Any] = _load(WORKFLOWS / "scan.yml")
    job = workflow["jobs"]["scan"]
    (checkout,) = _uses(job, "actions/checkout")
    assert checkout["with"] == {
        "persist-credentials": False,
        "ref": "${{ github.event.repository.default_branch }}",
    }
    assert next(iter(_steps(job))) == checkout["name"]
    # `on:` is parsed as `True` by YAML 1.1
    assert set(workflow[True]) == {"schedule", "workflow_dispatch"}
    assert job["if"] == (
        "(github.repository_owner == 'elixir-cloud-aai' || vars.DOCKERHUB_ORG != '')"
        " && (github.event_name != 'workflow_dispatch'"
        " || github.ref_name == github.event.repository.default_branch)"
    )


def test_release_upstream_or_own_organization() -> None:
    """Releases run only upstream or in forks with their own `DOCKERHUB_ORG`.

    A fork without it would push to `elixircloud`; every other job needs
    `prepare` (see `test_release_job_order`), so all of them are skipped.
    """
    assert _release()["jobs"]["prepare"]["if"] == (
        "github.repository_owner == 'elixir-cloud-aai' || vars.DOCKERHUB_ORG != ''"
    )


@pytest.mark.parametrize(
    ("tags", "status", "version"),
    [
        pytest.param("", 0, None, id="no-release"),
        pytest.param("v0.20.0rc1\nv0.19.0b1", 0, "0.20.0rc1", id="pre-releases"),
        pytest.param("v1.2.3rc1\nv1.2.3\nv1.2.3b2", 0, "1.2.3", id="final-last"),
        pytest.param("v0.9.0\nv0.10.0\nv0.10.0a1", 0, "0.10.0", id="numeric"),
        pytest.param("v1.2.3rc2\nv1.2.3rc10\nv1.2.3a11", 0, "1.2.3rc10", id="pre-num"),
        pytest.param("v2.0.0a1\nv1.9.9", 0, "2.0.0a1", id="alpha-of-major"),
        pytest.param("xv1.2.3\nv1.2.3.4\nv1.2\nv1.0.0-rc1", 0, None, id="not-versions"),
        pytest.param("v1.2.3", 1, None, id="lookup-fails"),
    ],
)
def test_scheduled_scan_release_check_runs(
    tmp_path: Path, tags: str, status: int, version: str | None
) -> None:
    """The release lookup finds the highest release and fails if `gh` does.

    Args:
        tmp_path: The working directory of the step.
        tags: Tags that the `gh` stand-in prints, one per line.
        status: Exit status of the stand-in.
        version: The version expected to be scanned; `None` for none.
    """
    script = _script("scan.yml", "scan", "Find the highest release")
    (tmp_path / "tags").write_text(tags)
    stubs = {"gh": f'cat "{tmp_path / "tags"}"\nexit {status}'}
    result = _run(script, tmp_path, {}, stubs)
    assert (result.returncode == 0) == (status == 0), result.stderr
    expected = "" if version is None else f"version={version}\n"
    assert (tmp_path / "output").read_text() == expected


def test_verification_commands() -> None:
    """The verification commands name the workflows that sign the artifacts.

    `docs/operations.md` verifies release images and charts with the
    identity of `release.yml` at the release tag (`gh attestation verify`
    and `cosign verify` of the image, of the chart in GHCR and of the chart
    file), and `dev` images with that of `ci.yml` at `refs/heads/dev`, so
    renaming a workflow must update them.
    """
    text = " ".join((ROOT / "docs" / "operations.md").read_text().split())
    workflows = re.findall(r"prowes/\.github/workflows/([a-z-]+\.yml)", text)
    assert sorted(set(workflows)) == ["ci.yml", "release.yml"]
    assert all((WORKFLOWS / workflow).is_file() for workflow in workflows)
    release = "prowes/.github/workflows/release.yml"
    assert text.count(f"{release}@refs/tags/vX.Y.Z") == 3
    assert text.count(f"--signer-workflow elixir-cloud-aai/{release}") == 3
    assert text.count("--source-ref refs/tags/vX.Y.Z") == 3
    assert "prowes/.github/workflows/ci.yml@refs/heads/dev" in text
    assert "--source-ref refs/heads/dev" in text
    # Pre-releases: the tag is the PEP 440 form, the chart the SemVer form
    assert (
        "gh release download vX.Y.ZrcN --repo elixir-cloud-aai/prowes "
        "--pattern 'prowes-X.Y.Z-rcN.tgz*'"
    ) in text.replace(" \\ ", " ")


def test_python_of_image() -> None:
    """All jobs use the Python version of the base image."""
    dockerfile = (ROOT / "Dockerfile").read_text()
    match = re.search(r"-py(\d+\.\d+)@", dockerfile)
    assert match
    versions = [
        step["with"]["python-version"]
        for path in WORKFLOWS.glob("*.yml")
        for job in _load(path)["jobs"].values()
        for step in job.get("steps", [])
        if step.get("uses", "").startswith("actions/setup-python@")
    ]
    assert versions
    assert set(versions) == {match[1]}


DIGEST_CHECK = 'bash scripts/image_digest.sh check "${DIGEST}"'
"""The digest check that `scan` and `release-image` run."""


@pytest.mark.parametrize("job", ["scan", "release-image"])
def test_image_digest_check_step(job: str) -> None:
    """`scan` and `release-image` check the digest with one script.

    Args:
        job: The job.
    """
    assert _script("release.yml", job, "Check image digest").strip() == DIGEST_CHECK


@pytest.mark.parametrize(
    ("output", "status", "printed", "passes"),
    [
        pytest.param(f'{{"digest": "{DIGEST}"}}', 0, DIGEST, True, id="exists"),
        pytest.param(
            "ERROR: docker.io/x/prowes:1.2.3: not found", 1, "", True, id="not-found"
        ),
        pytest.param(
            "ERROR: MANIFEST_UNKNOWN: manifest unknown", 1, "", True, id="unknown"
        ),
        pytest.param("ERROR: toomanyrequests", 1, "", False, id="error"),
        pytest.param("x: docker: command not found", 127, "", False, id="no-docker"),
        pytest.param("ERROR: other:1: not found", 1, "", False, id="other-ref"),
        pytest.param('{"digest": "sha256:x"}', 0, "", False, id="bad-digest"),
        pytest.param("not json", 0, "", False, id="bad-output"),
    ],
)
def test_image_digest_lookup_runs(
    tmp_path: Path, output: str, status: int, printed: str, passes: bool
) -> None:
    """A tag's digest, nothing for a missing tag, and failures otherwise.

    Args:
        tmp_path: The working directory.
        output: What `docker buildx imagetools inspect` prints.
        status: Its exit status.
        printed: The expected standard output (the digest, if any).
        passes: Whether the lookup succeeds.
    """
    (tmp_path / "inspect").write_text(output)
    stubs = {
        "docker": (
            '[[ "$*" == "buildx imagetools inspect docker.io/x/prowes:1.2.3'
            ' --format {{ json .Manifest }}" ]] || exit 99\n'
            f'cat "{tmp_path / "inspect"}"\nexit {status}'
        )
    }
    script = "bash scripts/image_digest.sh lookup docker.io/x/prowes:1.2.3"
    result = _run(script, tmp_path, {}, stubs)
    assert (result.returncode == 0) == passes, result.stdout + result.stderr
    assert result.stdout == (f"{printed}\n" if printed else "")


def test_image_digest_lookup_needs_docker(tmp_path: Path) -> None:
    """Without Docker, the lookup fails instead of reporting a missing tag.

    Args:
        tmp_path: The working directory.
    """
    bash = shutil.which("bash")
    assert bash
    tools = tmp_path / "tools"
    tools.mkdir()
    for tool in ("grep", "jq"):
        found = shutil.which(tool)
        assert found
        (tools / tool).symlink_to(found)
    script = f'"{bash}" scripts/image_digest.sh lookup docker.io/x/prowes:1.2.3'
    result = _run(script, tmp_path, {"PATH": str(tools)})
    assert result.returncode != 0
    assert "::error::docker is not installed" in result.stderr
    assert result.stdout == ""


@pytest.mark.parametrize(
    ("digest", "passes"),
    [
        (DIGEST, True),
        ("sha256:" + "a" * 63, False),
        ("sha256:" + "A" * 64, False),
        ("sha512:" + "a" * 64, False),
        ("", False),
        (f"{DIGEST}\nx", False),
    ],
)
def test_image_digest_check_runs(tmp_path: Path, digest: str, passes: bool) -> None:
    """Only a SHA-256 digest of the pushed image is scanned and signed.

    Args:
        tmp_path: The working directory of the step.
        digest: The digest output by `push`.
        passes: Whether the check passes.
    """
    script = DIGEST_CHECK
    result = _run(script, tmp_path, {"DIGEST": digest})
    assert (result.returncode == 0) == passes, result.stdout + result.stderr


@pytest.mark.parametrize(
    ("output", "status", "digest"),
    [
        pytest.param(
            f"Pushed: ghcr.io/x/charts/prowes:1.2.3\nDigest: {DIGEST}",
            0,
            DIGEST,
            id="pushed",
        ),
        pytest.param("Pushed: ghcr.io/x/charts/prowes:1.2.3", 0, None, id="no-digest"),
        pytest.param(f"Digest: {DIGEST}x", 0, None, id="bad-digest"),
        pytest.param("Error: denied", 1, None, id="push-fails"),
    ],
)
def test_chart_push_runs(
    tmp_path: Path, output: str, status: int, digest: str | None
) -> None:
    """The chart's digest is read from `helm push`, or the step fails.

    Args:
        tmp_path: The working directory of the step.
        output: The output of the `helm` stand-in.
        status: The exit status of the stand-in.
        digest: The digest expected in the step's output; `None` to fail.
    """
    script = _script("release.yml", "release-chart", "Push chart")
    (tmp_path / "helm-output").write_text(output + "\n")
    stubs = {
        "helm": (
            '[[ "$*" == "push dist/prowes-1.2.3.tgz oci://ghcr.io/x/charts" ]]'
            f' || exit 99\ncat "{tmp_path / "helm-output"}"\nexit {status}'
        )
    }
    env = {"FILE": CHART, "REPOSITORY": "ghcr.io/x/charts", "PUBLISHED": "false"}
    result = _run(script, tmp_path, env, stubs)
    assert (result.returncode == 0) == (digest is not None), result.stdout
    expected = "" if digest is None else f"digest={digest}\n"
    assert (tmp_path / "output").read_text() == expected


@pytest.mark.parametrize(
    ("content", "status", "published", "digest", "message"),
    [
        pytest.param(b"chart", 0, "true", DIGEST, None, id="same-chart"),
        pytest.param(b"other", 0, "true", None, "not this run's chart", id="other"),
        pytest.param(None, 0, "true", None, "not this run's chart", id="no-file"),
        pytest.param(b"chart", 1, "true", None, "Error: denied", id="pull-fails"),
        pytest.param(b"chart", 0, "", None, "Unknown publication state", id="unknown"),
    ],
)
def test_published_chart_check_runs(
    tmp_path: Path,
    content: bytes | None,
    status: int,
    published: str,
    digest: str | None,
    message: str | None,
) -> None:
    """A published chart version passes only if it is this run's chart.

    Then the job attests and signs it again (e.g., when re-running the
    failed job after a later step failed), with the digest from `helm pull`;
    nothing is pushed.

    Args:
        tmp_path: The working directory of the step.
        content: The content of the chart that `helm pull` writes; `None`
            for none.
        status: The exit status of the `helm` stand-in.
        published: The output of the check of whether the version is
            released.
        digest: The digest expected in the step's output; `None` to fail.
        message: Text expected in the output, if any.
    """
    script = _script("release.yml", "release-chart", "Push chart")
    pulled = tmp_path / "pulled"
    pulled.write_bytes(content or b"")
    write = "" if content is None else f'cp "{pulled}" "$6/{CHART}"\n'
    reply = (
        f'echo "Pulled: ghcr.io/x/charts/prowes:1.2.3"\necho "Digest: {DIGEST}"'
        if status == 0
        else 'echo "Error: denied"; exit 1'
    )
    stubs = {
        "helm": (
            '[[ "$1 $2 $3 $4 $5" == "pull oci://ghcr.io/x/charts/prowes --version '
            f'1.2.3 -d" ]] || exit 99\n{write}{reply}'
        )
    }
    env = {
        "FILE": CHART,
        "VERSION": "1.2.3",
        "SHA256": hashlib.sha256(b"chart").hexdigest(),
        "REPOSITORY": "ghcr.io/x/charts",
        "PUBLISHED": published,
    }
    result = _run(script, tmp_path, env, stubs)
    output = result.stdout + result.stderr
    assert (result.returncode == 0) == (digest is not None), output
    expected = "" if digest is None else f"digest={digest}\n"
    assert (tmp_path / "output").read_text() == expected
    if message:
        assert message in output


@pytest.mark.parametrize(
    ("reported", "passes"), [("1.2.3rc1", True), ("0.0.0.dev0", False)]
)
def test_app_version_check_runs(tmp_path: Path, reported: str, passes: bool) -> None:
    """The release image must report the release version.

    Args:
        tmp_path: The working directory of the step.
        reported: The version the app in the image reports.
        passes: Whether the check passes.
    """
    script = _script("release.yml", "push", "Check app version of image")
    stubs = {
        "docker": (
            '[[ "$1 $2 $3 $4 $5" == "run --rm --entrypoint python '
            f'docker.io/x/prowes@{DIGEST}" ]] || exit 99\necho {reported}'
        )
    }
    env = {"IMAGE": f"docker.io/x/prowes@{DIGEST}", "VERSION": "1.2.3rc1"}
    result = _run(script, tmp_path, env, stubs)
    assert (result.returncode == 0) == passes, result.stdout + result.stderr


@pytest.mark.parametrize(("tagged", "passes"), [(DIGEST, True), (OTHER_DIGEST, False)])
def test_image_tag_runs(tmp_path: Path, tagged: str, passes: bool) -> None:
    """The version tag must point to the signed digest after tagging.

    Args:
        tmp_path: The working directory of the step.
        tagged: The digest the registry reports for the tag afterwards.
        passes: Whether the step passes.
    """
    script = _script("release.yml", "release-image", "Tag image")
    stubs = {
        "docker": (
            'case "$*" in\n'
            '  "buildx imagetools create --tag docker.io/x/prowes:1.2.3 '
            f'docker.io/x/prowes@{DIGEST}") exit 0 ;;\n'
            '  "buildx imagetools inspect docker.io/x/prowes:1.2.3 '
            '--format {{ json .Manifest }}") '
            f'echo \'{{"digest": "{tagged}"}}\' ;;\n'
            "  *) exit 99 ;;\n"
            "esac"
        )
    }
    env = {"IMAGE_NAME": "docker.io/x/prowes", "VERSION": "1.2.3", "DIGEST": DIGEST}
    result = _run(script, tmp_path, env, stubs)
    assert (result.returncode == 0) == passes, result.stdout + result.stderr


@pytest.mark.parametrize(
    ("version", "tags", "fetch", "latest"),
    [
        pytest.param("0.20.0", "v0.20.0", 0, "true", id="first-release"),
        pytest.param("0.20.0", "v0.19.0\nv0.20.0rc1\nv0.20.0", 0, "true", id="higher"),
        pytest.param("0.10.0", "v0.9.0\nv0.9.10\nv0.10.0", 0, "true", id="numeric"),
        pytest.param("0.19.1", "v0.19.1\nv0.20.0", 0, "false", id="older"),
        pytest.param("0.9.0", "v0.9.0\nv0.10.0", 0, "false", id="older-numeric"),
        pytest.param(
            "0.20.0",
            "v0.20.0\nv0.21.0rc1\nv1.0\nv01.0.0\nv2.0.0-x",
            0,
            "true",
            id="ignored",
        ),
        pytest.param("0.20.0", "v0.19.0", 0, "false", id="not-on-main"),
        pytest.param("0.21.0rc1", "v0.20.0\nv0.21.0rc1", 0, "false", id="pre-release"),
        pytest.param("0.20.0", "v0.20.0", 1, None, id="fetch-fails"),
    ],
)
def test_latest_check_runs(
    tmp_path: Path, version: str, tags: str, fetch: int, latest: str | None
) -> None:
    """`latest` moves only to the highest final release on `main`.

    As in proTES: from freshly fetched tags merged into `main`, so that
    stray tags are ignored and a re-run of an older release doesn't move
    `latest` back; the release's own tag must be among them.

    Args:
        tmp_path: The working directory of the step.
        version: The version of the release.
        tags: Tags on `main` that the `git` stand-in prints.
        fetch: Exit status of the stand-in's fetch.
        latest: The expected output `latest`; `None` if the step fails.
    """
    script = _script(
        "release.yml", "release-image", "Check whether this is the highest release"
    )
    (tmp_path / "tags").write_text(tags + "\n")
    stubs = {
        "git": (
            'if [[ "$1" == fetch ]]; then\n'
            '    [[ "$*" == "fetch --quiet --force --tags origin '
            '+refs/heads/main:refs/remotes/origin/main" ]] || exit 99\n'
            f"    exit {fetch}\n"
            "fi\n"
            '[[ "$*" == "tag -l v* --merged origin/main" ]] || exit 98\n'
            f'cat "{tmp_path / "tags"}"'
        )
    }
    result = _run(script, tmp_path, {"VERSION": version}, stubs)
    assert (result.returncode == 0) == (latest is not None), result.stderr
    expected = "" if latest is None else f"latest={latest}\n"
    assert (tmp_path / "output").read_text() == expected


def test_release_image_checkout() -> None:
    """`release-image` checks out the release commit with all tags."""
    jobs = _release()["jobs"]
    steps = _steps(jobs["release-image"])
    (checkout,) = _uses(jobs["release-image"], "actions/checkout")
    assert checkout["with"] == {
        "persist-credentials": False,
        "ref": "${{ needs.prepare.outputs.sha }}",
        "fetch-depth": 0,
    }
    assert next(iter(steps)) == checkout["name"]


@pytest.mark.parametrize("latest", ["true", "false"])
def test_image_latest_tag_runs(tmp_path: Path, latest: str) -> None:
    """`latest` is tagged, and checked, only for the highest release.

    Args:
        tmp_path: The working directory of the step.
        latest: The output of the check of whether this is the highest one.
    """
    script = _script("release.yml", "release-image", "Tag image")
    (tmp_path / "calls").touch()
    stubs = {
        "docker": (
            f'echo "$*" >> "{tmp_path / "calls"}"\n'
            'if [[ "$3" == inspect ]]; then '
            f'echo \'{{"digest": "{DIGEST}"}}\'; fi'
        )
    }
    env = {
        "IMAGE_NAME": "docker.io/x/prowes",
        "VERSION": "1.2.3",
        "DIGEST": DIGEST,
        "LATEST": latest,
    }
    result = _run(script, tmp_path, env, stubs)
    assert result.returncode == 0, result.stdout + result.stderr
    created = [
        line.split()[4]
        for line in (tmp_path / "calls").read_text().splitlines()
        if line.startswith("buildx imagetools create")
    ]
    expected = ["docker.io/x/prowes:1.2.3"]
    if latest == "true":
        expected.append("docker.io/x/prowes:latest")
    assert created == expected


# A commit of the job's run, and another one
HEAD = "c" * 40
OTHER = "d" * 40
TAG_OBJECT = "e" * 40


def _readiness_repo(tmp_path: Path, citation: str, release: str) -> None:
    """Write the files that "Find release in preparation" reads.

    Args:
        tmp_path: The checkout of the job.
        citation: The content of `CITATION.cff`.
        release: The content of `.github/workflows/release.yml`.
    """
    (tmp_path / "CITATION.cff").write_text(citation)
    workflows = tmp_path / ".github" / "workflows"
    workflows.mkdir(parents=True)
    (workflows / "release.yml").write_text(release)


PIN = f"        uses: elixir-cloud-aai/.github/actions/publish-release@{SHARED_SHA}"


@pytest.mark.parametrize(
    ("citation", "release", "refs", "event", "upstream", "status", "outputs"),
    [
        pytest.param("title: x\n", PIN, None, "push", "true", 0, {}, id="no-version"),
        pytest.param(
            'version: "1.2.3"\n',
            f"{PIN} # v1.3.0\n{PIN} # v1.3.0\n",
            "",
            "push",
            "true",
            0,
            {"version": "1.2.3", "level": "error", "checker": SHARED_SHA},
            id="untagged-push",
        ),
        pytest.param(
            "version: 1.2.3 # comment\n",
            PIN,
            "",
            "pull_request",
            "true",
            0,
            {"version": "1.2.3", "level": "warning", "checker": SHARED_SHA},
            id="pull-request",
        ),
        pytest.param(
            "version: 1.2.3\n",
            PIN,
            "",
            "push",
            "false",
            0,
            {"version": "1.2.3", "level": "warning", "checker": SHARED_SHA},
            id="fork",
        ),
        pytest.param(
            "version: 1.2.3\n",
            PIN,
            f"{OTHER}\trefs/tags/v1.2.3",
            "push",
            "true",
            0,
            {},
            id="tagged-elsewhere",
        ),
        pytest.param(
            "version: 1.2.3\n",
            PIN,
            f"{TAG_OBJECT}\trefs/tags/v1.2.3\n{HEAD}\trefs/tags/v1.2.3^{{}}",
            "push",
            "true",
            0,
            {"version": "1.2.3", "level": "error", "checker": SHARED_SHA},
            id="annotated-tag-on-head",
        ),
        pytest.param(
            "version: 1.2.3\n",
            PIN,
            f"{HEAD}\trefs/tags/v1.2.3\n{OTHER}\trefs/tags/v1.2.3^{{}}",
            "push",
            "true",
            0,
            {},
            id="annotated-tag-elsewhere",
        ),
        pytest.param(
            "version: 1.2.3\n", PIN, "FAIL", "push", "true", 1, {}, id="lookup-error"
        ),
        pytest.param(
            "version: 1.2.3\n",
            PIN,
            "FAIL",
            "pull_request",
            "true",
            0,
            {"version": "1.2.3", "level": "warning", "checker": SHARED_SHA},
            id="lookup-warning",
        ),
        pytest.param(
            "version: 1.2.3\n",
            f"{PIN}\n{PIN.replace(SHARED_SHA, OTHER)}",
            "",
            "push",
            "true",
            1,
            {},
            id="two-pins-error",
        ),
        pytest.param(
            "version: 1.2.3\n",
            "        uses: elixir-cloud-aai/.github/actions/publish-release@v1",
            "",
            "pull_request",
            "true",
            0,
            {"version": "1.2.3", "level": "warning", "checker": ""},
            id="no-pin-warning",
        ),
        pytest.param(
            "version: 1.2.3\n",
            "      - 'uses': \"elixir-cloud-aai/.github/actions/publish-release@"
            f'{SHARED_SHA}" # v1.3.0',
            "",
            "push",
            "true",
            0,
            {"version": "1.2.3", "level": "error", "checker": SHARED_SHA},
            id="quoted-pin",
        ),
    ],
)
def test_readiness_release_runs(
    tmp_path: Path,
    citation: str,
    release: str,
    refs: str | None,
    event: str,
    upstream: str,
    status: int,
    outputs: dict[str, str],
) -> None:
    """CI's "Release readiness" finds the release in preparation and its checker.

    A version in `CITATION.cff` without a tag, or with its tag (also an
    annotated one, by its peeled commit) on the job's commit, is a release in
    preparation; findings are errors on pushes upstream, warnings otherwise.
    The checker is the one commit of `publish-release` that `release.yml`
    pins, also under a quoted key (as `scripts/check_action_pins.py` reads
    pins).

    Args:
        tmp_path: The checkout of the job.
        citation: The content of `CITATION.cff`.
        release: The content of `release.yml`.
        refs: The output of `git ls-remote`; `FAIL` for a failing lookup,
            `None` if it must not run.
        event: The event of the run.
        upstream: Whether the run is upstream's (`true` or `false`).
        status: The expected exit status.
        outputs: The expected outputs of the step.
    """
    script = _script("ci.yml", "readiness", "Find release in preparation")
    _readiness_repo(tmp_path, citation, release)
    lookup = "exit 2" if refs == "FAIL" else f"printf '%s\\n' '{refs}'"
    if refs is None:
        lookup = "exit 98"
    stubs = {
        "git": (
            '[[ "$*" == "ls-remote --tags origin refs/tags/v1.2.3 '
            'refs/tags/v1.2.3^{}" ]] || exit 99\n'
            f"{lookup}"
        )
    }
    env = {"EVENT": event, "SHA": HEAD, "UPSTREAM": upstream}
    result = _run(script, tmp_path, env, stubs)
    assert result.returncode == status, result.stdout + result.stderr
    lines = (tmp_path / "output").read_text().splitlines()
    assert dict(line.split("=", 1) for line in lines) == outputs


@pytest.mark.parametrize(
    ("level", "notes", "failing", "checker", "status", "annotations"),
    [
        pytest.param("error", "Intro.\n", (), "success", 0, [], id="ready"),
        pytest.param(
            "error",
            None,
            (),
            "success",
            1,
            ["::error::docs/releases/1.2.3.md is missing"],
            id="missing-notes",
        ),
        pytest.param(
            "error",
            "Intro. TODO\n",
            (),
            "success",
            1,
            ["::error::docs/releases/1.2.3.md contains TODO"],
            id="todo",
        ),
        pytest.param(
            "error",
            "Intro.\n",
            ("check_action_pins", "check_release_pins", "publish"),
            "success",
            1,
            [
                "::error file=a::check_action_pins",
                "::error file=a::check_release_pins",
                "::error file=a::publish",
            ],
            id="findings",
        ),
        pytest.param(
            "warning",
            "Intro.\n",
            ("check_action_pins", "publish"),
            "success",
            0,
            ["::warning file=a::check_action_pins", "::warning file=a::publish"],
            id="findings-as-warnings",
        ),
        pytest.param(
            "error",
            "Intro.\n",
            (),
            "failure",
            1,
            ["::error::The format of docs/releases/1.2.3.md was not checked"],
            id="no-checker",
        ),
    ],
)
def test_readiness_checks_run(
    tmp_path: Path,
    level: str,
    notes: str | None,
    failing: tuple[str, ...],
    checker: str,
    status: int,
    annotations: list[str],
) -> None:
    """CI's "Release readiness" reports the release checks at its level.

    `python` is a stand-in that fails (with an error annotation on standard
    error) for the scripts named in `failing`.

    Args:
        tmp_path: The checkout of the job.
        level: The level of findings (`error` or `warning`).
        notes: The curated notes; `None` if missing.
        failing: The checks that report a finding.
        checker: The outcome of the checkout of the notes checker.
        status: The expected exit status.
        annotations: The annotations expected in the output, in order.
    """
    script = _script("ci.yml", "readiness", "Check pins and release notes")
    if notes is not None:
        (tmp_path / "docs" / "releases").mkdir(parents=True)
        (tmp_path / "docs" / "releases" / "1.2.3.md").write_text(notes)
    failures = " ".join(failing)
    stubs = {
        "python": (
            '[[ "$1" == "-I" ]] || exit 99\n'
            'name="$(basename "$2" .py)"\n'
            f'if [[ " {failures} " == *" ${{name}} "* ]]; then\n'
            '    echo "::error file=a::${name}" >&2\n'
            "    exit 1\n"
            "fi"
        )
    }
    env = {"VERSION": "1.2.3", "LEVEL": level, "CHECKER": checker}
    result = _run(script, tmp_path, env, stubs)
    assert result.returncode == status, result.stdout + result.stderr
    found = [line for line in result.stdout.splitlines() if line.startswith("::")]
    assert len(found) == len(annotations), found
    for line, expected in zip(found, annotations, strict=True):
        assert line.startswith(expected), (line, expected)


def test_helm_versions_equal() -> None:
    """Every job sets up the same Helm version, with the same action pin.

    The release packages and pushes the chart with the Helm version that CI
    lints, tests and installs it with; Dependabot bumps the action, but not
    the `version` input, which is bumped by hand in all jobs.
    """
    setups = [
        step
        for workflow in sorted(WORKFLOWS.glob("*.yml"))
        for job in _load(workflow)["jobs"].values()
        for step in _uses(job, "azure/setup-helm")
    ]
    assert len(setups) >= 2
    assert len({step["uses"] for step in setups}) == 1
    versions = {step["with"]["version"] for step in setups}
    assert len(versions) == 1, versions
    assert re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", versions.pop())
