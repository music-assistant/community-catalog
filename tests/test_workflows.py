"""Tests for the rules every workflow of the registry follows, read from the parsed workflows."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from typing import TYPE_CHECKING, Any

import pytest
import yaml

from tests.conftest import DOMAIN, ROOT

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

WORKFLOWS = sorted((ROOT / ".github" / "workflows").glob("*.yml"))
# the scopes of the token of a job
SCOPES = frozenset(
    {
        "actions",
        "attestations",
        "checks",
        "contents",
        "deployments",
        "discussions",
        "id-token",
        "issues",
        "models",
        "packages",
        "pages",
        "pull-requests",
        "security-events",
        "statuses",
    }
)
# the events that run a workflow for a pull request, which may come from a fork; a reusable
# workflow runs in the pull requests of the repositories that call it
PULL_REQUEST_EVENTS = frozenset(
    {"pull_request", "pull_request_target", "pull_request_review", "workflow_call"}
)
APP_TOKEN = "actions/create-github-app-token@"  # noqa: S105 - an action, not a token
# the ids of the workload identity federation the reading authenticates with
FEDERATION_VARIABLES = (
    "ANTHROPIC_ORGANIZATION_ID",
    "ANTHROPIC_FEDERATION_RULE_ID",
    "ANTHROPIC_SERVICE_ACCOUNT_ID",
    "ANTHROPIC_WORKSPACE_ID",
)


def _load(path: Path) -> dict[Any, Any]:
    """Return a workflow as GitHub reads it."""
    workflow = yaml.safe_load(path.read_text())
    assert isinstance(workflow, dict)
    return workflow


CLOSE_ISSUES: dict[str, Any] = _load(ROOT / ".github" / "workflows" / "close-issues.yml")
ADMISSION: dict[str, Any] = _load(ROOT / ".github" / "workflows" / "admission.yml")
RELEASES: dict[str, Any] = _load(ROOT / ".github" / "workflows" / "releases.yml")
MERGE_ADMISSIONS: dict[str, Any] = _load(ROOT / ".github" / "workflows" / "merge-admissions.yml")
TELL_MAKERS: dict[str, Any] = _load(ROOT / ".github" / "workflows" / "tell-makers.yml")
JOBS = [
    pytest.param(_load(path), job, id=f"{path.name}:{job}")
    for path in WORKFLOWS
    for job in _load(path)["jobs"]
]


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda path: path.name)
def test_permissions_are_explicit(path: Path) -> None:
    """Every workflow sets its permissions, each {} or a mapping of known scopes."""
    workflow = _load(path)

    assert "permissions" in workflow
    for value in [
        workflow["permissions"],
        *(job.get("permissions", {}) for job in _jobs(workflow)),
    ]:
        assert isinstance(value, dict), value
        for scope, access in value.items():
            assert scope in SCOPES, scope
            assert access in {"read", "write", "none"}, access


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda path: path.name)
def test_nothing_writes_on_a_pull_request(path: Path) -> None:
    """A pull request, also from a fork, never runs a job that can write."""
    workflow = _load(path)
    events = _events(workflow)

    assert "pull_request_target" not in events
    if events & PULL_REQUEST_EVENTS:
        for job in workflow["jobs"]:
            assert _writes(workflow, job) == set(), job
            assert not _app_tokens(workflow["jobs"][job]), job


@pytest.mark.parametrize(("workflow", "job"), JOBS)
def test_every_job_has_a_time_limit(workflow: dict[str, Any], job: str) -> None:
    """A job that hangs ends."""
    assert isinstance(workflow["jobs"][job].get("timeout-minutes"), int)


@pytest.mark.parametrize(("workflow", "job"), JOBS)
def test_no_job_uses_a_cache(workflow: dict[str, Any], job: str) -> None:
    """A cache is shared with other runs, so no job restores one."""
    for step in _steps(workflow["jobs"][job]):
        uses = step.get("uses", "")
        assert not uses.startswith("actions/cache"), job
        if uses.startswith("astral-sh/setup-uv@"):
            assert step["with"]["enable-cache"] is False, job


@pytest.mark.parametrize(("workflow", "job"), JOBS)
def test_only_main_holds_a_token_or_pushes(workflow: dict[str, Any], job: str) -> None:
    """A job with a secret, the app token or a push runs only on main, in its environment."""
    definition = workflow["jobs"][job]
    text = json.dumps(definition)
    if "secrets." in text or _app_tokens(definition) or "git push" in text:
        assert "github.ref == 'refs/heads/main'" in definition["if"], job
        assert definition["environment"] == "releases", job


@pytest.mark.parametrize(("workflow", "job"), JOBS)
def test_no_expression_in_a_script(workflow: dict[str, Any], job: str) -> None:
    """Values reach a script through its environment, so no value can become shell code."""
    for step in _steps(workflow["jobs"][job]):
        assert "${{" not in step.get("run", ""), step


@pytest.mark.parametrize(("workflow", "job"), JOBS)
def test_a_piped_step_fails_with_its_command(workflow: dict[str, Any], job: str) -> None:
    """A step that pipes through tee runs in bash, whose pipefail keeps the command's failure."""
    for step in _steps(workflow["jobs"][job]):
        if "| tee" in step.get("run", ""):
            assert step.get("shell") == "bash", step


@pytest.mark.parametrize(("workflow", "job"), JOBS)
def test_provider_code_runs_in_a_job_without_permissions(
    workflow: dict[str, Any], job: str
) -> None:
    """The job that runs provider code has no token, no checkout and no secret."""
    definition = workflow["jobs"][job]
    if "scripts/check-channel.sh" in json.dumps(definition):
        assert definition["permissions"] == {}, job
        assert not any(
            step.get("uses", "").startswith("actions/checkout@") for step in _steps(definition)
        )
        assert "secrets." not in json.dumps(definition)


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda path: path.name)
def test_no_workflow_reads_the_text_of_an_issue(path: Path) -> None:
    """The title and body of an issue are written by anyone, so no workflow takes them."""
    text = path.read_text()

    assert "github.event.issue.title" not in text
    assert "github.event.issue.body" not in text


def test_close_issues_runs_on_new_issues_only() -> None:
    """Only opening or reopening an issue starts it, and one run per issue at a time."""
    assert _on(CLOSE_ISSUES) == {"issues": {"types": ["opened", "reopened"]}}
    assert CLOSE_ISSUES["concurrency"] == {
        "group": "${{ github.workflow }}-${{ github.event.issue.number }}",
        "cancel-in-progress": False,
    }


def test_close_issues_can_only_write_issues() -> None:
    """It holds the issues scope and nothing else, checks nothing out and uses no action."""
    [job] = CLOSE_ISSUES["jobs"]

    assert CLOSE_ISSUES["permissions"] == {}
    assert _effective(CLOSE_ISSUES, job) == {"issues": "write"}
    assert all("uses" not in step for step in _steps(CLOSE_ISSUES["jobs"][job]))
    # pipefail: a listing of the comments that fails stops the step before a second comment
    assert all(step["shell"] == "bash" for step in _steps(CLOSE_ISSUES["jobs"][job]))


def test_close_issues_leaves_forms_and_trusted_authors_alone() -> None:
    """The forms, people with write access, bots and the issues of the pipeline are exempt."""
    condition = CLOSE_ISSUES["jobs"]["close"]["if"]

    for exemption in (
        "!contains(github.event.issue.labels.*.name, 'submission')",
        "!contains(github.event.issue.labels.*.name, 'report')",
        "!contains(github.event.issue.labels.*.name, 'release-check')",
        (
            '!contains(fromJSON(\'["OWNER", "MEMBER", "COLLABORATOR"]\'),'
            " github.event.issue.author_association)"
        ),
        "github.event.issue.user.type != 'Bot'",
    ):
        assert exemption in condition, exemption
    assert "||" not in condition


def test_the_report_job_writes_only_issues() -> None:
    """The report job writes issues with the workflow's own token, only on main, nothing else."""
    job = RELEASES["jobs"]["report"]

    assert _effective(RELEASES, "report") == {"contents": "read", "issues": "write"}
    assert "github.ref == 'refs/heads/main'" in job["if"]
    assert "environment" not in job
    assert "secrets." not in json.dumps(job)
    assert not _app_tokens(job)
    [post] = [step for step in _steps(job) if "post-issues" in step.get("run", "")]
    assert post["env"]["GITHUB_TOKEN"] == "${{ github.token }}"  # noqa: S105 - an expression
    assert "if" not in post


def test_every_secret_and_variable_is_one_that_is_set() -> None:
    """The workflows read the key and client id of the app and the ids of the reading, no more."""
    used = {
        found
        for path in WORKFLOWS
        for found in re.findall(r"\b(?:secrets|vars)\.[A-Za-z_]+", path.read_text())
    }

    assert used == {
        "secrets.MUSIC_ASSISTANT_BOT_PRIVATE_KEY",
        "vars.MUSIC_ASSISTANT_BOT_CLIENT_ID",
        *(f"vars.{name}" for name in FEDERATION_VARIABLES),
    }


def test_no_workflow_holds_a_key_of_the_api() -> None:
    """The reading authenticates by federation alone: no workflow holds a key of the API."""
    for path in WORKFLOWS:
        text = path.read_text()
        assert "ANTHROPIC_API_KEY" not in text, path.name
        assert "ANTHROPIC_AUTH_TOKEN" not in text, path.name


def test_only_the_jobs_that_read_get_an_identity_token_for_the_reading() -> None:
    """
    Of the jobs that run registry code, only apply and the read job of the admission may get one.

    The federation rule of the reading accepts only a token of the environment releases. The
    other job with the permission publishes to GitHub Pages, which needs it, and runs nothing but
    deploy-pages, in the environment github-pages.
    """
    grants = {
        f"{path.name}:{job}": _effective(workflow, job).get("id-token")
        for path in WORKFLOWS
        for workflow in [_load(path)]
        for job in workflow["jobs"]
    }

    assert {job: access for job, access in grants.items() if access} == {
        "admission.yml:read": "write",
        "publish.yml:deploy": "write",
        "releases.yml:apply": "write",
    }
    assert _effective(RELEASES, "apply") == {"contents": "read", "id-token": "write"}
    assert RELEASES["jobs"]["apply"]["environment"] == "releases"
    assert ADMISSION["jobs"]["read"]["environment"] == "releases"
    deploy = _load(ROOT / ".github" / "workflows" / "publish.yml")["jobs"]["deploy"]
    assert deploy["environment"]["name"] == "github-pages"
    assert [step["uses"].split("@")[0] for step in _steps(deploy)] == ["actions/deploy-pages"]


def test_the_apply_job_reads_before_it_makes_the_token_of_the_app() -> None:
    """The reading runs between apply-results and validate, then the app token is made and used."""
    job = RELEASES["jobs"]["apply"]
    steps = _steps(job)
    order = [
        _step(steps, run="registry apply-results"),
        read := _step(steps, run="registry read"),
        # the step that pushes builds and validates again, after its rebase onto main
        build := next(
            step for step in steps if step.get("run") == "uv run --no-dev python -m registry build"
        ),
        next(
            step
            for step in steps
            if step.get("run") == "uv run --no-dev python -m registry validate"
        ),
        token := _step(steps, uses=APP_TOKEN),
        push := _step(steps, run="git push"),
        _step(steps, uses="actions/upload-artifact@"),
        fail := next(
            step for step in steps if step.get("name") == "Fail when the reading did not finish"
        ),
    ]

    assert [steps.index(step) for step in order] == sorted(steps.index(step) for step in order)
    assert read["env"] == {name: f"${{{{ vars.{name} }}}}" for name in FEDERATION_VARIABLES}
    # the reading has no token of the app, and nothing else gets the ids of the reading
    assert "steps.token" not in json.dumps(read)
    assert all("ANTHROPIC" not in json.dumps(step) for step in steps if step is not read)
    assert token["id"] == "token"
    assert push["env"]["GH_TOKEN"] == "${{ steps.token.outputs.token }}"  # noqa: S105
    # a reading that does not finish fails the run once the results are pushed
    assert read["continue-on-error"] is True
    assert read["timeout-minutes"] < job["timeout-minutes"]
    assert fail["if"] == "steps.read.outcome != 'success'"
    # the index follows the verdicts, also when the read step was stopped before it wrote them
    assert "if" not in build


def test_releases_run_when_a_provider_changes_on_main() -> None:
    """A merged admission, clearance or block starts the pipeline, as the night does."""
    triggers = _on(RELEASES)

    assert set(triggers) == {"schedule", "push", "workflow_dispatch"}
    assert triggers["push"] == {"branches": ["main"], "paths": ["providers/*/provider.json"]}


def test_release_runs_wait_for_each_other_in_turn() -> None:
    """One run at a time, and a waiting run is never replaced, so no full run is skipped."""
    assert RELEASES["concurrency"] == {
        "group": "releases",
        "cancel-in-progress": False,
        "queue": "max",
    }


def test_the_hourly_run_is_light() -> None:
    """The hourly schedule starts a light run; the night, a push and a request start a full one."""
    nightly, hourly = _on(RELEASES)["schedule"]
    fetch = _step(_steps(RELEASES["jobs"]["fetch"]), run="registry fetch")

    assert nightly == {"cron": "17 6 * * *", "timezone": "Europe/Amsterdam"}
    assert set(hourly) == {"cron"}
    assert fetch["env"]["LIGHT"] == f"${{{{ github.event.schedule == '{hourly['cron']}' }}}}"


@pytest.mark.parametrize(
    ("light", "options"), [("true", "--light --output out"), ("false", "--output out")]
)
def test_only_the_light_run_fetches_light(tmp_path: Path, light: str, options: str) -> None:
    """The fetch step passes --light in a light run only, and adds its output to the job's."""
    fetch = _step(_steps(RELEASES["jobs"]["fetch"]), run="registry fetch")
    log = tmp_path / "ran"
    uv = tmp_path / "bin" / "uv"
    uv.parent.mkdir()
    uv.write_text(f'#!/bin/sh\necho "$*" >> {log}\n')
    uv.chmod(0o755)
    bash = shutil.which("bash")
    assert bash is not None
    environment = {
        **os.environ,
        "LIGHT": light,
        "GITHUB_OUTPUT": "out",
        "PATH": f"{uv.parent}{os.pathsep}{os.environ['PATH']}",
    }

    subprocess.run([bash, "-e", "-c", fetch["run"]], cwd=tmp_path, env=environment, check=True)

    assert log.read_text() == f"run --no-dev python -m registry fetch {options}\n"


def test_a_run_that_records_nothing_ends_after_the_fetch() -> None:
    """Without the output record of the fetch job, nothing is uploaded, checked or recorded."""
    jobs = RELEASES["jobs"]
    fetch = _step(_steps(jobs["fetch"]), run="registry fetch")
    upload = _step(_steps(jobs["fetch"]), uses="actions/upload-artifact@")

    assert fetch["id"] == "fetch"
    assert jobs["fetch"]["outputs"]["record"] == "${{ steps.fetch.outputs.record }}"
    assert upload["if"] == "steps.fetch.outputs.record == 'true'"
    # such a run plans nothing, so no channel is checked
    assert jobs["check"]["if"] == "needs.fetch.outputs.channels != '[]'"
    assert "needs.fetch.outputs.record == 'true'" in jobs["apply"]["if"]
    # the report runs only after the push of apply
    assert "needs.apply.outputs.recorded == 'true'" in jobs["report"]["if"]


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_every_job_works_on_the_commit_the_fetch_job_checked_out(tmp_path: Path) -> None:
    """
    Fetch checks out the head of the branch, and apply and report check out the same commit.

    So a run that waited for another works on what that one pushed.
    """
    jobs = RELEASES["jobs"]
    steps = _steps(jobs["fetch"])
    checkout = _step(steps, uses="actions/checkout@")
    note = next(step for step in steps if step.get("id") == "commit")
    run = _git(tmp_path)
    run("init", "--quiet")
    run("commit", "--quiet", "--allow-empty", "-m", "main")
    output = tmp_path / "output"
    bash = shutil.which("bash")
    assert bash is not None

    subprocess.run(
        [bash, "-e", "-c", note["run"]],
        cwd=tmp_path,
        env={**os.environ, "GITHUB_OUTPUT": str(output)},
        check=True,
    )

    assert checkout["with"]["ref"] == "${{ github.ref }}"
    assert steps.index(note) == steps.index(checkout) + 1
    assert output.read_text() == f"commit={run('rev-parse', 'HEAD')}"
    assert jobs["fetch"]["outputs"]["commit"] == "${{ steps.commit.outputs.commit }}"
    for job in ("apply", "report"):
        assert "fetch" in jobs[job]["needs"]
        checkout = _step(_steps(jobs[job]), uses="actions/checkout@")
        assert checkout["with"]["ref"] == "${{ needs.fetch.outputs.commit }}", job


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
@pytest.mark.parametrize(
    ("written", "fails"),
    [
        ({}, False),
        ({f"providers/{DOMAIN}/provider.json": '{"changed": true}'}, True),
        ({"providers/other_music/provider.json": "{}"}, True),
    ],
    ids=["no provider.json", "a changed provider.json", "a new provider.json"],
)
def test_the_pipeline_fails_when_it_changed_a_provider_json(
    tmp_path: Path, written: dict[str, str], fails: bool
) -> None:
    """The pipeline never writes a provider.json, so its push never starts another run."""
    run = _git(tmp_path)
    run("init", "--quiet")
    _write(tmp_path, {f"providers/{DOMAIN}/provider.json": "{}"})
    run("add", "-A")
    run("commit", "--quiet", "-m", "main")
    _write(
        tmp_path,
        {
            f"providers/{DOMAIN}/versions/1.0.0.json": "{}",
            "site/v1/nightly.json": "{}",
            **written,
        },
    )

    done = _push_script(tmp_path, "for path in", "if git diff --cached --quiet; then")

    assert (done.returncode != 0) == fails
    assert ("::error::The pipeline changed a provider.json" in done.stdout) == fails
    if not fails:
        assert run("diff", "--cached", "--name-only").split() == [
            f"providers/{DOMAIN}/versions/1.0.0.json",
            "site/v1/nightly.json",
        ]


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
@pytest.mark.parametrize(
    ("merged", "valid", "pushed"),
    [
        ({"providers/other_music/provider.json": "{}"}, True, True),
        ({"site/v1/nightly.json": '{"merged": true}'}, True, True),
        ({f"providers/{DOMAIN}/versions/1.0.0.json": '{"merged": true}'}, True, False),
        ({"providers/other_music/provider.json": "{}"}, False, False),
    ],
    ids=["moved main", "index files changed", "conflict", "not valid after the rebase"],
)
def test_the_pipeline_pushes_on_top_of_a_moved_main(
    tmp_path: Path, merged: dict[str, str], valid: bool, pushed: bool
) -> None:
    """
    A merge during the run is fetched, the commit rebased onto it and validated, then pushed.

    Index files a merge changed as well are taken from main and made again; any other conflict
    fails the run.
    """
    origin, seed, checkout = tmp_path / "origin.git", tmp_path / "seed", tmp_path / "checkout"
    _git(tmp_path)("init", "--quiet", "--bare", "--initial-branch=main", str(origin))
    _git(tmp_path)("clone", "--quiet", str(origin), str(seed))
    _write(seed, {f"providers/{DOMAIN}/provider.json": "{}", "site/v1/nightly.json": "{}"})
    _git(seed)("add", "-A")
    _git(seed)("commit", "--quiet", "-m", "main")
    _git(seed)("push", "--quiet", "origin", "HEAD:main")
    # the checkout of the run is shallow and detached, as actions/checkout makes it of a commit
    _git(tmp_path)("clone", "--quiet", "--depth", "1", origin.as_uri(), str(checkout))
    _git(checkout)("checkout", "--quiet", "--detach")
    _write(seed, merged)
    _git(seed)("add", "-A")
    _git(seed)("commit", "--quiet", "-m", "merged")
    _git(seed)("push", "--quiet", "origin", "HEAD:main")
    _write(
        checkout,
        {f"providers/{DOMAIN}/versions/1.0.0.json": "{}", "site/v1/nightly.json": '{"run": 1}'},
    )
    run = _git(checkout)
    run("add", "-A")
    remote = "https://x-access-token:a-token@github.com/music-assistant/community-catalog.git"
    run("config", f"url.{origin.as_uri()}.insteadOf", remote)
    run("config", "user.name", "x")
    run("config", "user.email", "x@x")
    # build and validate, which run on the rebased commit: its parent is what main was then
    log = tmp_path / "ran"
    uv = tmp_path / "bin" / "uv"
    uv.parent.mkdir()
    uv.write_text(
        f'#!/bin/sh\necho "$* on $(git log --format=%s -1 HEAD~1)" >> {log}\n'
        f'case "$*" in *validate) exit {0 if valid else 1};; esac\n'
    )
    uv.chmod(0o755)

    done = _push_script(checkout, "git commit", "fi", path=uv.parent)

    assert (done.returncode == 0) == pushed
    assert _git(origin)("log", "--format=%s", "main").split("\n")[:-1] == (
        ["Record new releases and check results", "merged", "main"]
        if pushed
        else ["merged", "main"]
    )
    conflict = f"providers/{DOMAIN}/versions/1.0.0.json" in merged
    assert log.exists() != conflict
    if not conflict:
        assert log.read_text() == (
            "run --no-dev python -m registry build on merged\n"
            "run --no-dev python -m registry validate on merged\n"
        )
    if pushed:
        index = _git(origin)("show", "main:site/v1/nightly.json")
        assert index == merged.get("site/v1/nightly.json", '{"run": 1}')


def _git(folder: Path) -> Callable[..., str]:
    """Return what runs git in a folder and returns its output, failing when git fails."""
    git = shutil.which("git")
    assert git is not None

    def run(*args: str) -> str:
        return subprocess.run(
            [git, "-c", "user.name=x", "-c", "user.email=x@x", *args],
            cwd=folder, check=True, capture_output=True, text=True,
        ).stdout  # fmt: skip

    return run


def _write(folder: Path, files: dict[str, str]) -> None:
    """Write files below a folder."""
    for name, content in files.items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(content)


def _push_script(
    folder: Path, first: str, stop: str, path: Path | None = None
) -> subprocess.CompletedProcess[str]:
    """
    Run lines of the script of the step of the apply job that pushes, as GitHub runs a step.

    :param folder: Where the lines run.
    :param first: What the first line starts with.
    :param stop: What the line after the last starts with.
    :param path: A folder of commands that go before the others.
    """
    push = _step(_steps(RELEASES["jobs"]["apply"]), run="git push")
    lines = [line.strip() for line in push["run"].splitlines()]
    start = next(index for index, line in enumerate(lines) if line.startswith(first))
    end = next(index for index, line in enumerate(lines) if index > start and line.startswith(stop))
    bash = shutil.which("bash")
    assert bash is not None
    environment = {
        **os.environ,
        "GH_TOKEN": "a-token",
        "REPOSITORY": "music-assistant/community-catalog",
    }
    if path is not None:
        environment["PATH"] = f"{path}{os.pathsep}{environment['PATH']}"
    script = "\n".join(lines[start:end])
    return subprocess.run(
        [bash, "-e", "-o", "pipefail", "-c", script],
        cwd=folder, env=environment, capture_output=True, text=True, check=False,
    )  # fmt: skip


def test_the_report_runs_once_the_results_are_on_main() -> None:
    """The report follows the push, also when the reading failed, and gets the readings."""
    apply, report = RELEASES["jobs"]["apply"], RELEASES["jobs"]["report"]
    push = _step(_steps(apply), run="git push")

    assert apply["outputs"] == {"recorded": "${{ steps.push.outputs.recorded }}"}
    assert push["id"] == "push"
    assert push["run"].rstrip().endswith('echo "recorded=true" >> "$GITHUB_OUTPUT"')
    assert "exit 0" not in push["run"]
    assert "needs.apply.outputs.recorded == 'true'" in report["if"]
    assert "needs.apply.result" not in report["if"]
    upload = _step(_steps(apply), uses="actions/upload-artifact@")
    download = _step(_steps(report), uses="actions/download-artifact@", pattern="readings")
    assert (upload["with"]["name"], upload["with"]["path"]) == ("readings", "work/readings.json")
    assert (download["with"]["merge-multiple"], download["with"]["path"]) == (True, "work")


def test_admission_ignores_every_issue_but_a_submission() -> None:
    """A report, or any issue without the label submission, starts no admission job."""
    jobs = ADMISSION["jobs"]

    assert jobs["prepare"]["if"] == (
        "github.event_name == 'workflow_dispatch' || (github.event.issue.state == 'open' "
        "&& contains(github.event.issue.labels.*.name, 'submission'))"
    )
    # the other jobs follow prepare, except the withdrawal of a closed submission
    assert jobs["check"]["needs"] == "prepare"
    assert "needs.prepare.result != 'skipped'" in jobs["result"]["if"]
    assert (
        "(github.event.issue.state == 'closed' && contains(github.event.issue.labels.*.name, "
        "'submission'))"
    ) in jobs["propose"]["if"]
    assert "report" not in json.dumps(ADMISSION)


def test_admission_runs_on_submissions() -> None:
    """The admission starts from an issue, or by hand for one, never from a pull request."""
    triggers = _on(ADMISSION)

    assert set(triggers) == {"issues", "workflow_dispatch"}
    assert triggers["issues"] == {"types": ["opened", "edited", "reopened", "closed"]}
    prepare = ADMISSION["jobs"]["prepare"]["if"]
    assert "github.event.issue.state == 'open'" in prepare
    assert "contains(github.event.issue.labels.*.name, 'submission')" in prepare
    # every event of a closed submission closes its pull request: a later event of it takes the
    # place of a run of its closing that waits
    propose = ADMISSION["jobs"]["propose"]["if"]
    assert "github.event.issue.state == 'closed'" in propose
    assert "github.event.action" not in propose


def test_admission_checks_out_the_commit_of_the_run() -> None:
    """Every checkout takes the commit the workflow runs at, never one the event names."""
    checkouts = [
        step
        for job in ADMISSION["jobs"].values()
        for step in _steps(job)
        if step.get("uses", "").startswith("actions/checkout@")
    ]

    assert checkouts
    for step in checkouts:
        assert step["with"] == {"persist-credentials": False}


def test_admission_writes_only_its_comment_and_pull_request() -> None:
    """The result writes to issues; only propose holds the app token, and only for its work."""
    grants = {job: _effective(ADMISSION, job) for job in ADMISSION["jobs"]}

    assert ADMISSION["permissions"] == {}
    assert grants == {
        "prepare": {"contents": "read", "issues": "read"},
        "check": {},
        "read": {"contents": "read", "pull-requests": "read", "id-token": "write"},
        "propose": {"contents": "read"},
        "result": {"contents": "read", "issues": "write"},
    }
    tokens = {job: _app_tokens(definition) for job, definition in ADMISSION["jobs"].items()}
    assert {job for job, steps in tokens.items() if steps} == {"propose"}
    [token] = tokens["propose"]
    assert {key: value for key, value in token["with"].items() if key.startswith("permission")} == {
        "permission-contents": "write",
        "permission-issues": "read",
        "permission-pull-requests": "write",
    }


def test_the_admission_reads_without_the_token_of_the_app() -> None:
    """
    The read job has the ids of the reading and no token of the app, propose the reverse.

    It reads only on main, from the files of the providers and the work folder of the prepare
    step, and a reading that cannot run fails the job but neither the run nor the pull request.
    """
    jobs = ADMISSION["jobs"]
    read, propose = jobs["read"], jobs["propose"]
    steps = _steps(read)
    command = _step(steps, run="registry read-admission")

    assert read["needs"] == ["prepare", "check"]
    assert "github.ref == 'refs/heads/main'" in read["if"]
    assert "needs.prepare.outputs.channels != '[]'" in read["if"]
    assert "!cancelled()" in read["if"]
    assert read["continue-on-error"] is True
    assert not _app_tokens(read)
    assert "secrets." not in json.dumps(read)
    assert {
        name: value for name, value in command["env"].items() if name.startswith("ANTHROPIC")
    } == {name: f"${{{{ vars.{name} }}}}" for name in FEDERATION_VARIABLES}
    assert command["env"]["GITHUB_TOKEN"] == "${{ github.token }}"  # noqa: S105 - an expression
    assert all("ANTHROPIC" not in json.dumps(step) for step in steps if step is not command)
    # the code that runs is the checkout's; the artifact gives only data, with the reserved
    # domains, which hold a move as its pull request does
    take = _step(steps, run="cp -R")
    assert take["run"].split("\n")[1:4] == [
        'cp -R "$RUNNER_TEMP/admission/providers" providers',
        'cp -R "$RUNNER_TEMP/admission/work" work',
        'cp "$RUNNER_TEMP/admission/reserved_domains.json" reserved_domains.json',
    ]
    upload = _step(steps, uses="actions/upload-artifact@")
    assert (upload["with"]["name"], upload["with"]["path"]) == ("reading", "work/reading.json")
    # propose takes the reading as data, whatever became of the read job
    assert propose["needs"] == ["prepare", "check", "read"]
    assert "needs.read" not in propose["if"]
    assert "ANTHROPIC" not in json.dumps(propose)
    download = _step(_steps(propose), uses="actions/download-artifact@", pattern="reading")
    assert (download["with"]["merge-multiple"], download["with"]["path"]) == (True, "work")
    assert propose["outputs"]["reading"] == "${{ steps.propose.outputs.reading }}"
    result = _step(_steps(jobs["result"]), run="registry check-admission")
    assert result["env"]["READING"] == "${{ needs.propose.outputs.reading }}"
    assert '--reading "$READING"' in result["run"]


def test_no_admission_run_is_cancelled_for_a_newer_one() -> None:
    """A reading that started ends and counts, so an edit waits for the run before it."""
    assert ADMISSION["concurrency"] == {
        "group": "${{ github.workflow }}-${{ github.event.issue.number || inputs.issue }}",
        "cancel-in-progress": False,
    }


def test_one_propose_job_runs_per_issue() -> None:
    """A cancelled propose job may still write, so the next one of the issue waits for it."""
    jobs = ADMISSION["jobs"]

    assert jobs["propose"]["concurrency"] == {
        "group": "admission-propose-${{ github.event.issue.number || inputs.issue }}",
        "cancel-in-progress": False,
    }
    assert [job for job, definition in jobs.items() if "concurrency" in definition] == ["propose"]


def test_the_result_says_whether_the_admission_is_merged_by_itself() -> None:
    """Propose tells the result job whether its pull request is merged by itself."""
    jobs = ADMISSION["jobs"]
    result = _step(_steps(jobs["result"]), run="registry check-admission")

    assert jobs["propose"]["outputs"]["automatic"] == "${{ steps.propose.outputs.automatic }}"
    assert result["env"]["AUTOMATIC"] == "${{ needs.propose.outputs.automatic }}"
    assert '--automatic "$AUTOMATIC"' in result["run"]


def test_admissions_are_merged_every_hour_apart_from_the_release_pipeline() -> None:
    """The merge runs hourly and by hand, at a minute no run of the release pipeline starts at."""
    triggers = _on(MERGE_ADMISSIONS)
    pipeline = {entry["cron"].split()[0] for entry in _on(RELEASES)["schedule"]}

    assert set(triggers) == {"schedule", "workflow_dispatch"}
    [schedule] = triggers["schedule"]
    minute, *rest = schedule["cron"].split()
    assert rest == ["*", "*", "*", "*"]
    assert minute.isdigit()
    assert minute not in pipeline
    assert MERGE_ADMISSIONS["concurrency"] == {
        "group": "${{ github.workflow }}",
        "cancel-in-progress": False,
    }


def test_merging_admissions_holds_only_what_the_merge_needs() -> None:
    """Only main runs it, from its checkout; the token of the app merges, comments and reads."""
    job = MERGE_ADMISSIONS["jobs"]["merge"]
    steps = _steps(job)
    [token] = _app_tokens(job)
    command = _step(steps, run="registry merge-admissions")

    assert MERGE_ADMISSIONS["permissions"] == {}
    assert _effective(MERGE_ADMISSIONS, "merge") == {"contents": "read"}
    assert job["if"] == "github.ref == 'refs/heads/main'"
    assert job["environment"] == "releases"
    assert {key: value for key, value in token["with"].items() if key.startswith("permission")} == {
        "permission-checks": "read",
        "permission-contents": "write",
        "permission-issues": "read",
        "permission-pull-requests": "write",
    }
    assert token["id"] == "token"
    assert command["env"]["GITHUB_TOKEN"] == "${{ steps.token.outputs.token }}"  # noqa: S105
    assert '--author "${APP_SLUG}[bot]"' in command["run"]
    checkout = _step(steps, uses="actions/checkout@")
    assert checkout["with"] == {"persist-credentials": False}


def test_makers_are_told_of_every_push_that_changes_a_provider() -> None:
    """A changed provider.json on main starts it, and a waiting run is never replaced."""
    assert _on(TELL_MAKERS) == {
        "push": {"branches": ["main"], "paths": ["providers/*/provider.json"]}
    }
    assert TELL_MAKERS["concurrency"] == {
        "group": "tell-makers",
        "cancel-in-progress": False,
        "queue": "max",
    }


def test_telling_makers_can_only_write_issues() -> None:
    """It writes issues with the workflow's own token, and holds no other."""
    [job] = TELL_MAKERS["jobs"]

    assert TELL_MAKERS["permissions"] == {}
    assert _effective(TELL_MAKERS, job) == {"contents": "read", "issues": "write"}
    assert "secrets." not in json.dumps(TELL_MAKERS)
    assert not _app_tokens(TELL_MAKERS["jobs"][job])


def test_makers_are_told_what_changed_since_the_commit_before_the_push() -> None:
    """The checkout of the push holds that commit too, and the command gets it by environment."""
    steps = _steps(TELL_MAKERS["jobs"]["tell"])
    tell = _step(steps, run="registry tell-makers")

    assert _step(steps, uses="actions/checkout@")["with"] == {
        "fetch-depth": 0,
        "persist-credentials": False,
    }
    assert tell["env"] == {
        "BEFORE": "${{ github.event.before }}",
        "GITHUB_TOKEN": "${{ github.token }}",
        "REPOSITORY": "${{ github.repository }}",
    }
    assert tell["run"].endswith(' --before "$BEFORE" --repository "$REPOSITORY"')


def test_admission_reports_also_after_a_failure() -> None:
    """The jobs that report run when an earlier job failed, but not when the run was cancelled."""
    jobs = ADMISSION["jobs"]

    for job in ("propose", "result"):
        assert "!cancelled()" in jobs[job]["if"], job
        assert "always()" not in json.dumps(jobs[job]), job
    assert jobs["result"]["needs"] == ["prepare", "check", "propose"]


@pytest.mark.skipif(shutil.which("jq") is None, reason="needs jq")
@pytest.mark.parametrize(
    ("workflow", "job"),
    [(ADMISSION, "prepare"), (RELEASES, "fetch")],
    ids=["admission.yml", "releases.yml"],
)
@pytest.mark.parametrize(
    ("plan", "channels"),
    [
        ({"channels": {}}, []),
        ({"channels": {"nightly": [], "beta": []}}, []),
        (
            {"channels": {"nightly": [{"domain": "x", "version": "1.0.0"}], "beta": []}},
            [{"channel": "nightly", "image": "ghcr.io/music-assistant/server:nightly"}],
        ),
    ],
    ids=["no plan", "nothing planned", "one channel"],
)
def test_only_the_channels_of_the_plan_are_checked(
    tmp_path: Path,
    workflow: dict[str, Any],
    job: str,
    plan: dict[str, Any],
    channels: list[dict[str, str]],
) -> None:
    """
    A plan with nothing to check starts no check job.

    So the code of a submission that failed never runs, and a light run without a new version
    pulls no server image.
    """
    [step] = [step for step in _steps(workflow["jobs"][job]) if step.get("id") == "channels"]
    (tmp_path / "work").mkdir()
    (tmp_path / "work" / "plan.json").write_text(json.dumps(plan))
    shutil.copy(ROOT / "channels.json", tmp_path)
    output = tmp_path / "output"
    bash = shutil.which("bash")
    assert bash is not None

    subprocess.run(
        [bash, "-e", "-c", step["run"]],
        cwd=tmp_path,
        env={**os.environ, "GITHUB_OUTPUT": str(output)},
        check=True,
    )

    assert json.loads(output.read_text().removeprefix("channels=")) == channels
    assert workflow["jobs"]["check"]["if"] == f"needs.{job}.outputs.channels != '[]'"


def _on(workflow: dict[Any, Any]) -> dict[str, Any]:
    """Return the triggers of a workflow, by event; YAML 1.1 reads the key on as true."""
    triggers = workflow.get("on", workflow.get(True))
    if isinstance(triggers, str):
        return {triggers: None}
    if isinstance(triggers, list):
        return dict.fromkeys(triggers)
    assert isinstance(triggers, dict)
    return triggers


def _events(workflow: dict[str, Any]) -> set[str]:
    """Return the events that run a workflow."""
    return set(_on(workflow))


def _jobs(workflow: dict[str, Any]) -> list[dict[str, Any]]:
    """Return the jobs of a workflow."""
    return list(workflow["jobs"].values())


def _steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    """Return the steps of a job; none for a job that calls a workflow."""
    return list(job.get("steps", []))


def _effective(workflow: dict[str, Any], job: str) -> dict[str, str]:
    """Return the permissions the token of a job has, as test_permissions_are_explicit allows."""
    permissions = workflow["jobs"][job].get("permissions", workflow["permissions"])
    assert isinstance(permissions, dict)
    return {scope: access for scope, access in permissions.items() if access != "none"}


def _writes(workflow: dict[str, Any], job: str) -> set[str]:
    """Return the scopes the token of a job can write."""
    return {scope for scope, access in _effective(workflow, job).items() if access == "write"}


def _app_tokens(job: dict[str, Any]) -> list[dict[str, Any]]:
    """Return the steps of a job that make a token of an app."""
    return [step for step in _steps(job) if step.get("uses", "").startswith(APP_TOKEN)]


def _step(
    steps: list[dict[str, Any]], *, run: str = "", uses: str = "", pattern: str = ""
) -> dict[str, Any]:
    """
    Return the one step that runs a command, or uses an action, and downloads a pattern.

    :param steps: The steps of a job.
    :param run: What its script holds.
    :param uses: What the action it uses starts with.
    :param pattern: The pattern of the artifacts it downloads.
    """
    [found] = [
        step
        for step in steps
        if run in step.get("run", "")
        and step.get("uses", "").startswith(uses)
        and step.get("with", {}).get("pattern", "") == pattern
    ]
    return found
