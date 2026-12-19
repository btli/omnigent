"""Ring tags select independent channels and native checks gate promotion."""

import os
import subprocess
import tempfile
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parents[2] / "workflows/personal-staging-images.yml"


@pytest.mark.parametrize(
    ("tag", "channel"),
    [
        ("nightly-20260905", "staging-nightly"),
        ("production-20260905-rerun1", "production-nightly"),
    ],
)
def test_ring_channel(tag: str, channel: str) -> None:
    workflow = yaml.safe_load(WORKFLOW.read_text())
    steps = workflow["jobs"]["build-and-push"]["steps"]
    script = next(step["run"] for step in steps if step.get("id") == "source")
    with tempfile.NamedTemporaryFile() as output:
        subprocess.run(
            ["bash", "-c", script],
            env={**os.environ, "INPUT_REF": tag, "GITHUB_OUTPUT": output.name},
            check=True,
            capture_output=True,
        )
        values = Path(output.name).read_text()
    assert f"channel={channel}\n" in values
    assert f"omnigent-host:{tag}" in values


@pytest.mark.parametrize("tag", ["main", "production-latest", "nightly-../../main"])
def test_reject_noncanonical_source_tag(tag: str) -> None:
    workflow = yaml.safe_load(WORKFLOW.read_text())
    steps = workflow["jobs"]["build-and-push"]["steps"]
    script = next(step["run"] for step in steps if step.get("id") == "source")
    result = subprocess.run(
        ["bash", "-c", script],
        env={**os.environ, "INPUT_REF": tag},
        capture_output=True,
    )
    assert result.returncode != 0


def test_promotion_requires_native_host_checks() -> None:
    jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
    assert "native-host-check" in jobs["promote-channel"]["needs"]
    machines = jobs["native-host-check"]["strategy"]["matrix"]["include"]
    assert {entry["machine"] for entry in machines} == {"x86_64", "aarch64"}


def test_all_publisher_shell_steps_parse() -> None:
    jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
    for job in jobs.values():
        for step in job.get("steps", []):
            if "run" not in step:
                continue
            result = subprocess.run(
                ["bash", "-n"], input=step["run"], text=True, capture_output=True
            )
            assert result.returncode == 0, f"{step['name']}: {result.stderr}"


_DOCKERFILE = """\
FROM node:22-slim AS web-builder
ARG VITE_OMNIGENT_HOST_ROUTING=false
RUN pnpm --filter web run build
FROM python:3.12-slim AS builder
COPY sdks/ ./sdks/
RUN uv export --frozen
FROM python:3.12-slim AS host
RUN pip install --no-cache-dir /build /build/sdks/python-client /build/sdks/ui \\
 && ! grep -R --include='*.pth' -nE '/build(/|$)' /opt/venv
"""


def _run_a2ui_step(tmp_path: Path) -> tuple[subprocess.CompletedProcess[str], dict[str, str]]:
    steps = yaml.safe_load(WORKFLOW.read_text())["jobs"]["build-and-push"]["steps"]
    script = next(step["run"] for step in steps if step.get("id") == "a2ui")
    output = tmp_path / "github_output"
    output.touch()
    result = subprocess.run(
        ["bash", "-c", script],
        cwd=tmp_path,
        env={**os.environ, "GITHUB_OUTPUT": str(output)},
        text=True,
        capture_output=True,
    )
    values = dict(line.split("=", 1) for line in output.read_text().splitlines())
    return result, values


def _source(tmp_path: Path, *, a2ui: bool, dockerfile: str = _DOCKERFILE) -> Path:
    (tmp_path / "deploy/docker").mkdir(parents=True)
    path = tmp_path / "deploy/docker/Dockerfile"
    path.write_text(dockerfile)
    extra = 'a2ui = [\n    "omnigent-a2ui==0.0.0",\n]\n' if a2ui else ""
    (tmp_path / "pyproject.toml").write_text(f"[project.optional-dependencies]\n{extra}")
    if a2ui:
        (tmp_path / "integrations/a2ui").mkdir(parents=True)
        (tmp_path / "integrations/a2ui/pyproject.toml").write_text("[project]\n")
    return path


def test_a2ui_pin_adds_the_extra_and_renderer(tmp_path: Path) -> None:
    dockerfile = _source(tmp_path, a2ui=True)
    result, values = _run_a2ui_step(tmp_path)
    assert result.returncode == 0, result.stderr
    assert values["enabled"] == "true"
    assert values["server_extras"].split(",")[-1] == "a2ui"
    assert values["host_extras"] == "all,antigravity,hindsight,a2ui"
    text = dockerfile.read_text()
    assert "ARG VITE_OMNIGENT_HOST_ROUTING=false\nARG VITE_OMNIGENT_A2UI=false\nRUN pnpm" in text
    assert "COPY sdks/ ./sdks/\nCOPY integrations/a2ui/ ./integrations/a2ui/\n" in text
    # The host's non-editable re-install (Landlock) must cover the package too.
    assert "/build/sdks/ui /build/integrations/a2ui \\\n" in text
    # A second pass (or a Dockerfile that already has both) changes nothing.
    _run_a2ui_step(tmp_path)
    assert dockerfile.read_text() == text


def test_pin_without_a2ui_builds_unchanged(tmp_path: Path) -> None:
    dockerfile = _source(tmp_path, a2ui=False)
    result, values = _run_a2ui_step(tmp_path)
    assert result.returncode == 0, result.stderr
    assert values == {
        "enabled": "false",
        "server_extras": (
            "all,kubernetes,openshell,microsandbox,postgres,tracing,databricks,vault,hindsight"
        ),
        "host_extras": "all,antigravity,hindsight",
    }
    assert dockerfile.read_text() == _DOCKERFILE


def test_a2ui_recipe_fails_loudly_without_its_anchor(tmp_path: Path) -> None:
    _source(tmp_path, a2ui=True, dockerfile=_DOCKERFILE.replace("COPY sdks/ ./sdks/\n", ""))
    result, _ = _run_a2ui_step(tmp_path)
    assert result.returncode != 0
    assert "COPY sdks/ ./sdks/" in result.stdout + result.stderr


def test_build_args_follow_the_a2ui_recipe() -> None:
    steps = yaml.safe_load(WORKFLOW.read_text())["jobs"]["build-and-push"]["steps"]
    by_id = {step.get("id"): step for step in steps}
    server_args = by_id["build-server"]["with"]["build-args"]
    host_args = by_id["build-host"]["with"]["build-args"]
    assert "OMNIGENT_EXTRAS=${{ steps.a2ui.outputs.server_extras }}" in server_args
    assert "VITE_OMNIGENT_A2UI=${{ steps.a2ui.outputs.enabled }}" in server_args
    assert "OMNIGENT_HOST_EXTRAS=${{ steps.a2ui.outputs.host_extras }}" in host_args


def test_a2ui_recipe_fails_loudly_without_the_host_reinstall(tmp_path: Path) -> None:
    _source(tmp_path, a2ui=True, dockerfile=_DOCKERFILE.split("FROM python:3.12-slim AS host")[0])
    result, _ = _run_a2ui_step(tmp_path)
    assert result.returncode != 0
    assert "pip install --no-cache-dir /build" in result.stdout + result.stderr
