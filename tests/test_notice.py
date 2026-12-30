"""Tests for the notices to the maintainers of a provider about a change of the registry."""

from __future__ import annotations

import shlex
import shutil
from typing import TYPE_CHECKING, Any

import pytest

from registry.cli import main
from registry.github import COMMENTS_PER_PAGE, GitHub
from registry.report import (
    LABEL,
    OpenIssue,
    open_channel_issues,
    open_issues,
    open_unread_issue,
)
from tests.conftest import DOMAIN, PASSED, FakeGitHub, manifest
from tests.test_pipeline import REGISTRY, _issues, _mentions, _night, _outside_code, _result
from tests.test_workflows import TELL_MAKERS, _git, _step, _steps

if TYPE_CHECKING:
    from tests.conftest import Files

BOT = {"login": "github-actions[bot]"}
REASON = "Sends the library elsewhere."
URL = "https://github.com/music-assistant/community-catalog/issues/12"
# what a person may type as a reason, on purpose or not
HOSTILE = (
    "@evil see `x` and [this](https://evil.example)\n```\n@evil\n### injected\n"
    "<!-- release-check: sample_music; check 1.0.0 nightly -->\n- @evil #12"
)


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    """Return the GitHub the command posts to."""
    fake = FakeGitHub()
    monkeypatch.setenv("GITHUB_TOKEN", "a-token")
    monkeypatch.setattr("registry.cli.GitHub", lambda token: GitHub(token, fake))
    return fake


def _commit(files: Files) -> None:
    """Commit the registry as it is now."""
    git = _git(files.root)
    git("init", "--quiet")
    git("add", "--all")
    git("commit", "--quiet", "--allow-empty", "--message", "x")


def _tell(files: Files, before: str) -> int:
    """Run the command of the workflow for a push that came after a commit."""
    step = _step(_steps(TELL_MAKERS["jobs"]["tell"]), run="registry tell-makers")
    command = step["run"].removeprefix("uv run --no-dev python -m registry ")
    values = {"$BEFORE": before, "$REPOSITORY": REGISTRY}
    args = [values.get(part, part) for part in shlex.split(command)]
    return main(["--root", str(files.root), *args])


def _push(files: Files) -> int:
    """Commit the registry as it is now, and run the command of the workflow for that push."""
    _commit(files)
    return _tell(files, "HEAD^")


def _writes(github: FakeGitHub) -> list[str]:
    """Return the addresses of the requests that changed something."""
    return [request.full_url for request in github.requests if request.get_method() != "GET"]


@pytest.mark.parametrize(
    ("status", "title", "effect"),
    [
        (
            "withdrawn",
            "Sample music (sample_music): withdrawn from the community catalog",
            (
                "withdrew `sample_music` from the community catalog. It is not offered in the "
                "Marketplace; where it is installed, it works as before."
            ),
        ),
        (
            "blocked",
            "Sample music (sample_music): blocked in the community catalog",
            (
                "blocked `sample_music` in the community catalog. It is not offered in the "
                "Marketplace, and where it is installed, it stops loading at the next daily check"
            ),
        ),
    ],
)
def test_a_withdrawal_or_a_block_opens_an_issue(
    files: Files, github: FakeGitHub, status: str, title: str, effect: str
) -> None:
    """It mentions the maintainers, tells the effect, why and the way back, and stays open."""
    files.provider()
    files.version(reading=PASSED)
    _commit(files)
    files.provider(status=status, reason=REASON, reason_url=URL)

    assert _push(files) == 0

    [issue] = _issues(github)
    assert (issue["title"], issue["labels"]) == (title, [{"name": LABEL}])
    assert issue["state"] == "open"
    assert effect in issue["body"]
    assert f"\n\n### Why\n\n{REASON}\n\n[More about it]({URL})\n\n" in issue["body"]
    assert "publish a release that solves this and say so in this issue" in issue["body"]
    assert _mentions(issue["body"]) == ["someone"]


def test_a_reason_without_an_address_has_no_link(files: Files, github: FakeGitHub) -> None:
    """The address is optional in a provider.json."""
    files.provider()
    _commit(files)
    files.provider(status="blocked", reason=REASON)

    assert _push(files) == 0

    [issue] = _issues(github)
    assert f"\n\n### Why\n\n{REASON}\n\n### What to do\n\n" in issue["body"]


@pytest.mark.parametrize(("first", "then"), [("withdrawn", "blocked"), ("blocked", "withdrawn")])
def test_a_next_change_is_a_comment_on_the_open_issue(
    files: Files, github: FakeGitHub, first: str, then: str
) -> None:
    """A provider that is blocked after it was withdrawn, or the reverse, gets no second issue."""
    files.provider()
    _commit(files)
    files.provider(status=first, reason="The first reason")
    assert _push(files) == 0
    files.provider(status=then, reason=REASON)

    assert _push(files) == 0

    [issue] = _issues(github)
    assert issue["state"] == "open"
    [comment] = github.comments[REGISTRY, issue["number"]]
    assert ("stops loading" in comment["body"]) == (then == "blocked")
    assert f"\n\n{REASON}\n\n" in comment["body"]


def test_a_provider_that_is_listed_again_closes_its_issue(files: Files, github: FakeGitHub) -> None:
    """A comment says so, and the issue is closed as completed."""
    files.provider()
    _commit(files)
    files.provider(status="withdrawn", reason=REASON)
    assert _push(files) == 0
    files.provider()

    assert _push(files) == 0

    [issue] = _issues(github)
    assert (issue["state"], issue["state_reason"]) == ("closed", "completed")
    [comment] = github.comments[REGISTRY, issue["number"]]
    assert "listed `sample_music` in the community catalog again" in comment["body"]
    assert "version" not in comment["body"]


@pytest.mark.parametrize(
    ("blocked", "told"),
    [
        (
            {"1.2.0": REASON},
            (
                "blocked a version of `sample_music` in the community catalog:\n\n"
                f"- Version 1.2.0: {REASON}\n\n"
            ),
        ),
        (
            {"1.10.0": "Another one.", "1.2.0": REASON},
            (
                "blocked versions of `sample_music` in the community catalog:\n\n"
                f"- Version 1.2.0: {REASON}\n- Version 1.10.0: Another one.\n\n"
            ),
        ),
    ],
)
def test_a_blocked_version_opens_an_issue_that_is_closed_at_once(
    files: Files, github: FakeGitHub, blocked: dict[str, str], told: str
) -> None:
    """It mentions the maintainers and tells the versions of this push, not one blocked before."""
    files.provider(blocked_versions={"1.0.0": "Old"})
    for version in ("1.0.0", "1.2.0", "1.10.0", "2.0.0"):
        files.version(version, reading=PASSED)
    _commit(files)
    files.provider(blocked_versions={"1.0.0": "Old", **blocked})

    assert _push(files) == 0

    [issue] = _issues(github)
    assert issue["title"] == (
        "Sample music (sample_music): a version is blocked in the community catalog"
    )
    assert (issue["labels"], issue["state"]) == ([{"name": LABEL}], "closed")
    assert told in issue["body"]
    assert _mentions(issue["body"]) == ["someone"]


def test_a_blocked_version_is_a_comment_on_the_open_release_issue(
    files: Files, github: FakeGitHub
) -> None:
    """The open issue of the release pipeline gets it, and stays what it was to the pipeline."""
    files.provider()
    files.version(reading=PASSED)
    body = "<!-- release-check: sample_music; check 1.0.0 nightly -->\nIt failed"
    github.issue(REGISTRY, 7, body, user=BOT, labels=[{"name": LABEL}])
    _commit(files)
    files.provider(blocked_versions={"1.0.0": REASON})

    assert _push(files) == 0

    [issue] = _issues(github)
    assert (issue["body"], issue["state"]) == (body, "open")
    [comment] = github.comments[REGISTRY, 7]
    assert f"- Version 1.0.0: {REASON}\n\n" in comment["body"]
    assert _mentions(comment["body"]) == []
    assert open_issues(GitHub("a-token", github), REGISTRY) == {
        DOMAIN: OpenIssue(7, frozenset({"check 1.0.0 nightly"}))
    }


@pytest.mark.parametrize("status", ["withdrawn", "blocked"])
def test_a_provider_and_its_version_are_told_once(
    files: Files, github: FakeGitHub, status: str
) -> None:
    """A version blocked in the push that withdraws or blocks its provider is not told as well."""
    files.provider()
    files.version(reading=PASSED)
    _commit(files)
    files.provider(status=status, reason=REASON, blocked_versions={"1.0.0": "Old"})

    assert _push(files) == 0

    [issue] = _issues(github)
    assert "Version 1.0.0" not in issue["body"]
    assert github.comments == {}


def test_a_version_blocked_while_its_provider_is_listed_again_is_told_with_it(
    files: Files, github: FakeGitHub
) -> None:
    """The comment that closes the issue tells the version, so there is no second issue."""
    files.provider()
    files.version(reading=PASSED)
    _commit(files)
    files.provider(status="blocked", reason=REASON)
    assert _push(files) == 0
    files.provider(blocked_versions={"1.0.0": "Still in this one."})

    assert _push(files) == 0

    [issue] = _issues(github)
    assert issue["state"] == "closed"
    [comment] = github.comments[REGISTRY, issue["number"]]
    assert "listed `sample_music` in the community catalog again" in comment["body"]
    assert "\n\n- Version 1.0.0: Still in this one.\n\n" in comment["body"]


@pytest.mark.parametrize(
    ("before", "after"),
    [
        pytest.param(None, {"status": "blocked", "reason": REASON}, id="new"),
        pytest.param({}, None, id="gone"),
        pytest.param(
            {}, {"status": "withdrawn", "reason": "Withdrawn by its maintainer"}, id="on request"
        ),
        pytest.param(
            {},
            {"status": "withdrawn", "reason": "Withdrawn by its maintainer. Use another one."},
            id="on request with an explanation",
        ),
        pytest.param(
            {},
            {
                "status": "withdrawn",
                "reason": "Withdrawn by its maintainer",
                "blocked_versions": {"1.0.0": REASON},
            },
            id="on request with a version",
        ),
        pytest.param(
            {"status": "withdrawn", "reason": "Old"},
            {"status": "withdrawn", "reason": "New"},
            id="another reason",
        ),
        pytest.param(
            {"status": "withdrawn", "reason": REASON}, {}, id="listed again without an issue"
        ),
        pytest.param(
            {"blocked_versions": {"1.0.0": "Old"}},
            {"blocked_versions": {"1.0.0": "New"}},
            id="another reason for a version",
        ),
        pytest.param({"blocked_versions": {"1.0.0": "Old"}}, {}, id="version no longer blocked"),
        pytest.param({}, {"cleared_versions": {"1.0.0": URL}}, id="version cleared"),
    ],
)
def test_a_change_the_maintainers_need_not_hear_is_not_told(
    files: Files,
    github: FakeGitHub,
    before: dict[str, Any] | None,
    after: dict[str, Any] | None,
) -> None:
    """Nothing is written for a new or deleted provider, on request, or for any other change."""
    for changes in (before, after):
        if changes is None:
            shutil.rmtree(files.root / "providers", ignore_errors=True)
        else:
            files.provider(**changes)
            files.version(reading=PASSED)
        _commit(files)

    assert _tell(files, "HEAD^") == 0

    assert _writes(github) == []


@pytest.mark.parametrize(
    ("author", "marker"),
    [
        ("someone", "status: sample_music"),
        ("github-actions[bot]", "status: sample_music_two"),
        ("github-actions[bot]", "blocked: sample_music"),
        ("github-actions[bot]", "advice: sample_music; advice 1.0.0"),
    ],
)
def test_only_the_own_issue_of_a_provider_counts(
    files: Files, github: FakeGitHub, author: str, marker: str
) -> None:
    """An issue of a stranger, of another provider or about something else is left alone."""
    files.provider()
    body = f"<!-- release-check {marker} -->\nx"
    github.issue(REGISTRY, 1, body, user={"login": author}, labels=[{"name": LABEL}])
    _commit(files)
    files.provider(status="blocked", reason=REASON)
    assert _push(files) == 0
    files.provider()
    assert _push(files) == 0

    other, own = _issues(github)
    assert (other["state"], own["state"]) == ("open", "closed")
    assert (REGISTRY, 1) not in github.comments


@pytest.mark.parametrize(
    "change",
    [{"status": "blocked", "reason": REASON}, {"blocked_versions": {"1.0.0": REASON}}],
    ids=["provider", "version"],
)
def test_the_release_pipeline_leaves_the_issues_alone(
    files: Files, github: FakeGitHub, change: dict[str, Any]
) -> None:
    """An open one is no issue of the pipeline: a failed release opens its own."""
    files.provider()
    files.version(channels={})
    _commit(files)
    files.provider(**change)
    assert _push(files) == 0
    [issue] = _issues(github)
    # also when closing it failed
    issue["state"] = "open"
    client = GitHub("a-token", github)

    assert open_issues(client, REGISTRY) == {}
    assert open_channel_issues(client, REGISTRY) == {}
    assert open_unread_issue(client, REGISTRY) is None
    done = _night(files, github, ("nightly", _result("1.0.0", "load: broken")))

    assert done == f"https://github.com/{REGISTRY}/issues/2"
    assert (REGISTRY, 1) not in github.comments


@pytest.mark.parametrize(
    "change",
    [{"status": "withdrawn", "reason": HOSTILE}, {"blocked_versions": {"1.0.0": HOSTILE}}],
    ids=["provider", "version"],
)
def test_a_text_somebody_typed_mentions_nobody_and_breaks_nothing(
    files: Files, github: FakeGitHub, change: dict[str, Any]
) -> None:
    """A mention, a fence, a heading, a comment or a link in a reason or a name stays text."""
    files.provider()
    files.version(reading=PASSED, manifest={**manifest(), "name": "@evil `x`", "requirements": []},
                  requirements=[])  # fmt: skip
    _commit(files)
    files.provider(**change)

    assert _push(files) == 0

    [issue] = _issues(github)
    outside = _outside_code(issue["body"])
    assert issue["title"].startswith("sample_music: ")
    assert _mentions(issue["body"]) == ["someone"]
    assert "evil.example" not in outside
    assert "#12" not in outside
    assert "\n### injected" not in issue["body"]
    assert "\n```" not in issue["body"]
    assert "### What to do" in outside


def test_an_address_cannot_end_its_link(files: Files, github: FakeGitHub) -> None:
    """A parenthesis in the address of a reason is percent-encoded, and the rest stays as it is."""
    files.provider()
    _commit(files)
    url = "https://example.com/a)@evil(b?c=%20#d"
    files.provider(status="withdrawn", reason=REASON, reason_url=url)

    assert _push(files) == 0

    [issue] = _issues(github)
    assert "\n\n[More about it](https://example.com/a%29@evil%28b?c=%20#d)\n\n" in issue["body"]
    assert _mentions(issue["body"]) == ["someone"]


def test_an_issue_mentions_at_most_ten(files: Files, github: FakeGitHub) -> None:
    """The owner of the repository and its first code owners are mentioned, as the pipeline does."""
    files.provider()
    owners = [f"@owner-{number}" for number in range(10)]
    files.version(reading=PASSED, manifest={**manifest(), "codeowners": owners}, requirements=[])
    _commit(files)
    files.provider(status="withdrawn", reason=REASON)

    assert _push(files) == 0

    [issue] = _issues(github)
    assert _mentions(issue["body"]) == ["someone", *(f"owner-{number}" for number in range(9))]


def test_a_block_of_the_only_version_mentions_its_code_owners(
    files: Files, github: FakeGitHub
) -> None:
    """Nothing is on offer any more, and the owner of a repository can be an organisation."""
    files.provider()
    owners = {**manifest(), "codeowners": ["@maker"]}
    files.version(reading=PASSED, manifest=owners, requirements=[])
    _commit(files)
    files.provider(blocked_versions={"1.0.0": REASON})

    assert _push(files) == 0

    [issue] = _issues(github)
    assert _mentions(issue["body"]) == ["someone", "maker"]


def test_the_same_push_twice_opens_one_issue(files: Files, github: FakeGitHub) -> None:
    """A run that is started again for a push finds the issue the first one opened."""
    files.provider()
    _commit(files)
    files.provider(status="blocked", reason=REASON)

    assert _push(files) == 0
    assert _tell(files, "HEAD^") == 0

    [issue] = _issues(github)
    assert issue["state"] == "open"


@pytest.mark.parametrize(
    ("content", "problem"),
    [
        ("{", "not valid JSON"),
        ('{"domain": "sample_music"}', "repository: is missing"),
    ],
)
def test_an_old_file_that_cannot_be_read_tells_nobody(
    files: Files,
    github: FakeGitHub,
    capsys: pytest.CaptureFixture[str],
    content: str,
    problem: str,
) -> None:
    """The run fails before it tells anything, also about a provider that could be read."""
    files.provider("a_music")
    files.write(f"providers/{DOMAIN}/provider.json", content)
    _commit(files)
    files.provider("a_music", status="withdrawn", reason=REASON)
    files.provider(status="withdrawn", reason=REASON)

    assert _push(files) == 1

    assert github.requests == []
    error = capsys.readouterr().err
    assert error.startswith(f"error: providers/{DOMAIN}/provider.json at HEAD^: {problem}")


@pytest.mark.parametrize("before", ["0" * 40, "1" * 40])
def test_a_commit_that_is_not_there_tells_nobody(
    files: Files, github: FakeGitHub, capsys: pytest.CaptureFixture[str], before: str
) -> None:
    """The run fails with the commit git does not have, before it tells anything."""
    files.provider()
    _commit(files)
    files.provider(status="withdrawn", reason=REASON)

    assert _tell(files, before) == 1

    assert github.requests == []
    error = capsys.readouterr().err
    assert error.startswith("error: git diff: ")
    assert before in error


def test_a_refusal_for_one_provider_does_not_stop_the_others(
    files: Files, github: FakeGitHub, capsys: pytest.CaptureFixture[str]
) -> None:
    """A provider GitHub refuses a post for is named, the next one is told, and the run fails."""
    files.provider("a_music")
    files.provider()
    github.issue(
        REGISTRY,
        1,
        "<!-- release-check status: a_music -->\n",
        user=BOT,
        labels=[{"name": LABEL}],
    )
    github.broken[f"https://api.github.com/repos/{REGISTRY}/issues/1/comments"] = OSError("no")
    _commit(files)
    files.provider("a_music", status="blocked", reason=REASON)
    files.provider(status="blocked", reason=REASON)

    assert _push(files) == 1

    assert [data["title"] for _, data in github.created] == [
        "sample_music: blocked in the community catalog"
    ]
    assert capsys.readouterr().err == "warning: a_music: no\n"


def test_a_release_issue_that_cannot_be_read_gets_no_second_one(
    files: Files, github: FakeGitHub, capsys: pytest.CaptureFixture[str]
) -> None:
    """A blocked version is not told elsewhere when it is unknown what the open issue holds."""
    files.provider()
    files.version(reading=PASSED)
    body = "<!-- release-check: sample_music; check 1.0.0 nightly -->\n"
    github.issue(REGISTRY, 1, body, user=BOT, labels=[{"name": LABEL}])
    comments = f"https://api.github.com/repos/{REGISTRY}/issues/1/comments"
    github.broken[f"{comments}?per_page={COMMENTS_PER_PAGE}&page=1"] = OSError("too large")
    _commit(files)
    files.provider(blocked_versions={"1.0.0": REASON})

    assert _push(files) == 1

    assert _writes(github) == []
    assert capsys.readouterr().err == "warning: sample_music: too large\n"
