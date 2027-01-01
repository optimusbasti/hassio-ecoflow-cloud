"""Run the shell steps of upstream-check.yml against a stubbed gh.

The steps are taken from the workflow file itself. The stub answers from
fixtures and records every call, nothing reaches GitHub.
"""
from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = yaml.safe_load((ROOT / ".github/workflows/upstream-check.yml").read_text(encoding="utf-8"))
STEPS = {step.get("id", step["name"]): step for step in WORKFLOW["jobs"]["check"]["steps"]}
WATCHED = "custom_components/ecoflow_cloud/api/__init__.py"
FORK = "example/fork"

pytestmark = pytest.mark.skipif(not (shutil.which("bash") and shutil.which("jq")), reason="bash and jq required")

GH_STUB = r"""#!/usr/bin/env bash
printf '%s\n' "$*" >> "$STUB/calls"
query=""; args=("$@")
for ((i = 0; i < ${#args[@]}; i++)); do [ "${args[i]}" = "--jq" ] && query="${args[i+1]}"; done
answer() { [ -f "$STUB/$1" ] || exit 1; if [ -n "$query" ]; then jq -r "$query" "$STUB/$1"; else cat "$STUB/$1"; fi; }
case "$1 $2" in
  "release view") if [ "$4" = "$GITHUB_REPOSITORY" ]; then answer release_fork; else answer release_upstream; fi ;;
  "api "*compare*) answer compare ;;
  "api "*manifest.json*) answer manifest ;;
  "issue list") answer issues ;;
  "issue create") ;;
  *) echo "unexpected gh call: $*" >&2; exit 97 ;;
esac
"""


class Runner:
    def __init__(self, tmp_path: Path) -> None:
        self.dir = tmp_path
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        (self.bin / "gh").write_text(GH_STUB, encoding="utf-8")
        (self.bin / "gh").chmod(0o755)
        self.fixture("issues", [])
        self.release("v1.7.2-bts909", "1.7.2-bts909")

    def fixture(self, name: str, data: object) -> None:
        (self.dir / name).write_text(json.dumps(data), encoding="utf-8")

    def release(self, tag: str, version: str) -> None:
        content = base64.b64encode(json.dumps({"version": version}).encode()).decode()
        self.fixture("release_fork", {"tagName": tag})
        self.fixture("manifest", {"content": content})

    def run(self, step: str, **env: str) -> subprocess.CompletedProcess[str]:
        output = self.dir / "output"
        output.write_text("", encoding="utf-8")
        script = self.dir / "step.sh"
        script.write_text(STEPS[step]["run"], encoding="utf-8")
        static = {key: str(value) for key, value in WORKFLOW["env"].items() if "${{" not in str(value)}
        return subprocess.run(
            ["bash", "--noprofile", "--norc", "-eo", "pipefail", str(script)],
            env={
                "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
                "STUB": str(self.dir),
                "GITHUB_OUTPUT": str(output),
                "GITHUB_REPOSITORY": FORK,
                "DRY_RUN": "false",
                **static,
                **env,
            },
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    @property
    def output(self) -> str:
        return (self.dir / "output").read_text(encoding="utf-8")

    @property
    def calls(self) -> list[str]:
        path = self.dir / "calls"
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


@pytest.fixture
def runner(tmp_path: Path) -> Runner:
    return Runner(tmp_path)


def test_dry_run_is_only_off_outside_manual_runs() -> None:
    assert WORKFLOW["env"]["DRY_RUN"] == "${{ github.event_name == 'workflow_dispatch' && inputs.dry_run || false }}"
    assert STEPS["local"]["env"]["OVERRIDE"] == "${{ inputs.local_version_override }}"


def test_permissions_and_manual_default_stay_minimal() -> None:
    assert WORKFLOW["permissions"] == {"contents": "read", "issues": "write"}
    assert all("permissions" not in job for job in WORKFLOW["jobs"].values())
    # PyYAML reads the bare key "on" as True.
    assert WORKFLOW[True]["workflow_dispatch"]["inputs"]["dry_run"]["default"] is True


# --- productive release and test override ---------------------------------


def test_scheduled_run_reads_release(runner: Runner) -> None:
    result = runner.run("local", OVERRIDE="")
    assert result.returncode == 0, result.stdout + result.stderr
    assert runner.output == "tag=v1.7.2-bts909\nversion=1.7.2-bts909\n"


@pytest.mark.parametrize("tag", ["v1.7.2-bts909", "v1.7.2+bts.1"])
def test_release_tag_survives_the_query_string(runner: Runner, tag: str) -> None:
    runner.release(tag, tag[1:])
    result = runner.run("local", OVERRIDE="")
    assert result.returncode == 0, result.stdout + result.stderr
    (call,) = [call for call in runner.calls if "manifest.json" in call]
    assert parse_qs(urlsplit(call.split()[1]).query) == {"ref": [tag]}
    assert runner.output == f"tag={tag}\nversion={tag[1:]}\n"


@pytest.mark.parametrize("dry_run", ["false", ""])
def test_override_without_dry_run_stops_before_any_call(runner: Runner, dry_run: str) -> None:
    assert runner.run("local", OVERRIDE="1.5.3", DRY_RUN=dry_run).returncode != 0
    assert runner.calls == []
    assert runner.output == ""


def test_override_with_dry_run_is_used(runner: Runner) -> None:
    assert runner.run("local", OVERRIDE="1.5.3", DRY_RUN="true").returncode == 0
    assert "version=1.5.3\n" in runner.output


@pytest.mark.parametrize("override", ["1.5", "v1.5.3", "1.5.3\ntag=evil", "1.5.3;id", " 1.5.3", "../main"])
def test_malformed_override_is_rejected(runner: Runner, override: str) -> None:
    assert runner.run("local", OVERRIDE=override, DRY_RUN="true").returncode != 0
    assert runner.calls == []
    assert runner.output == ""


@pytest.mark.parametrize("tag", ["", "latest", "v1.7", "v1.7.2\nx", "v1.7.2&ref=main"])
def test_malformed_release_tag_is_not_used_as_ref(runner: Runner, tag: str) -> None:
    runner.release(tag, "1.7.2")
    assert runner.run("local", OVERRIDE="").returncode != 0
    assert not any("manifest.json" in call for call in runner.calls)
    assert runner.output == ""


@pytest.mark.parametrize("version", ["", "null", "1.7", "1.7.2\nversion=9.9.9"])
def test_malformed_manifest_version_is_rejected(runner: Runner, version: str) -> None:
    runner.release("v1.7.2", version)
    assert runner.run("local", OVERRIDE="").returncode != 0
    assert runner.output == ""


@pytest.mark.parametrize(("tag", "expected"), [("v1.8.1", "1.8.1"), ("1.8.1", "1.8.1"), ("v1.9.0-beta.1", "1.9.0-beta.1")])
def test_upstream_tag_is_normalised(runner: Runner, tag: str, expected: str) -> None:
    runner.fixture("release_upstream", {"tagName": tag})
    assert runner.run("upstream").returncode == 0
    assert runner.output == f"tag={expected}\n"


@pytest.mark.parametrize("tag", ["", "nightly", "v1.8.1\ndrift=true"])
def test_malformed_upstream_tag_is_rejected(runner: Runner, tag: str) -> None:
    runner.fixture("release_upstream", {"tagName": tag})
    assert runner.run("upstream").returncode != 0
    assert runner.output == ""


# --- watched upstream files -----------------------------------------------


def _paths(runner: Runner, compare: object) -> subprocess.CompletedProcess[str]:
    runner.fixture("compare", compare)
    return runner.run("paths", LOCAL_BASE="1.7.2")


def _file(name: str, status: str = "modified", **extra: object) -> dict[str, object]:
    return {"filename": name, "status": status, **extra}


@pytest.mark.parametrize(
    "entry",
    [
        _file(WATCHED),
        _file(WATCHED, "removed"),
        _file("custom_components/ecoflow_cloud/api/client.py", "renamed", previous_filename=WATCHED),
        _file(WATCHED, "renamed", previous_filename="old/place.py"),
    ],
    ids=["modified", "removed", "renamed-away", "renamed-into"],
)
def test_watched_file_is_reported(runner: Runner, entry: dict[str, object]) -> None:
    result = _paths(runner, {"files": [_file("README.md"), entry]})
    assert result.returncode == 0, result.stdout + result.stderr
    assert runner.output == f"changed=true\nfiles<<EOF\n{WATCHED}\nEOF\n"


@pytest.mark.parametrize(
    "files", [[], [_file("README.md")], [_file("b.py", "renamed", previous_filename="a.py")]], ids=["none", "other", "rename"]
)
def test_unwatched_changes_are_quiet(runner: Runner, files: list[dict[str, object]]) -> None:
    assert _paths(runner, {"files": files}).returncode == 0
    assert runner.output == "changed=false\n"


@pytest.mark.parametrize(
    "compare",
    [
        {},
        {"files": None},
        {"files": "x"},
        {"files": [{"status": "modified"}]},
        {"files": [{"filename": "a.py"}]},
        {"files": [_file("")]},
        {"files": [_file("a.py\nb.py")]},
        {"files": [_file("b.py", "renamed")]},
        {"files": [_file(f"f{i}.py") for i in range(300)]},
    ],
    ids=["missing", "null", "string", "no-name", "no-status", "empty", "newline", "rename-without-source", "cap"],
)
def test_unusable_compare_answer_fails(runner: Runner, compare: object) -> None:
    assert _paths(runner, compare).returncode != 0
    assert runner.output == ""


def test_renames_do_not_count_twice_towards_the_cap(runner: Runner) -> None:
    files = [_file(f"n{i}.py", "renamed", previous_filename=f"o{i}.py") for i in range(299)]
    assert _paths(runner, {"files": files}).returncode == 0
    assert runner.output == "changed=false\n"


def test_path_is_listed_once(runner: Runner) -> None:
    files = [_file("new/place.py", "renamed", previous_filename=WATCHED), _file(WATCHED, "added")]
    assert _paths(runner, {"files": files}).returncode == 0
    assert runner.output.count(WATCHED) == 1


def test_failed_compare_call_fails(runner: Runner) -> None:
    assert runner.run("paths", LOCAL_BASE="1.7.2").returncode != 0
    assert runner.output == ""


# --- reporting ------------------------------------------------------------


def _report(runner: Runner, dry_run: str) -> list[str]:
    result = runner.run(
        "Report findings",
        DRY_RUN=dry_run,
        LOCAL="1.7.2-bts909",
        LOCAL_TAG="v1.7.2-bts909",
        LOCAL_BASE="1.7.2",
        UPSTREAM="1.8.1",
        DRIFT="true",
        PR_CHANGED="false",
        PR_STATE="CLOSED",
        PATHS_CHANGED="true",
        PATHS=WATCHED,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return [call for call in runner.calls if call.startswith("issue create")]


def test_scheduled_report_creates_issues(runner: Runner) -> None:
    assert len(_report(runner, "false")) == 2


def test_dry_run_creates_nothing(runner: Runner) -> None:
    assert _report(runner, "true") == []


def test_existing_issue_is_not_duplicated(runner: Runner) -> None:
    runner.fixture("issues", [{"number": 5}])
    assert _report(runner, "false") == []


def test_upstream_pr_is_not_linked(runner: Runner) -> None:
    # A live link to a pull request leaves a visible backlink upstream.
    result = runner.run(
        "Report findings",
        LOCAL="1.7.2",
        LOCAL_TAG="v1.7.2-bts909",
        LOCAL_BASE="1.7.2",
        UPSTREAM="1.7.2",
        DRIFT="false",
        PR_CHANGED="true",
        PR_STATE="MERGED",
        PATHS_CHANGED="false",
        PATHS="",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    text = "\n".join(runner.calls)
    url = "https://github.com/tolwi/hassio-ecoflow-cloud/pull/909"
    assert text.count("issue create") == 1
    assert f"issue create --repo {FORK} " in text
    assert text.count(url) == 1
    assert f"`{url}`" in text
