"""Tests for the fetch step, against a fake GitHub."""

from __future__ import annotations

import http.client
import json
import os
from dataclasses import replace
from typing import TYPE_CHECKING, Any

import pytest

from registry.cli import main
from registry.content import read_archive
from registry.fetch import fetch, records
from registry.files import load_model
from registry.github import GitHub, GitHubError
from registry.models import CheckPlan, FetchReport, Verdict, VersionReading
from registry.pipeline import FETCH_REPORT, PLAN_FILE, archive_path, versions_to_read
from registry.registry import load_registry
from tests.conftest import (
    DOMAIN,
    PASSED,
    FakeGitHub,
    build_archive,
    manifest,
    provider_archive,
    release,
    request_json,
)

if TYPE_CHECKING:
    from tests.conftest import Files

REPOSITORY = "someone/ma-sample"
COMMIT_1 = "1" * 40
COMMIT_2 = "2" * 40
COMMIT_3 = "3" * 40
COMMIT_4 = "4" * 40


@pytest.fixture
def github() -> FakeGitHub:
    """Return a GitHub without repositories."""
    return FakeGitHub()


def _fetch(files: Files, github: FakeGitHub) -> FetchReport:
    """Run the fetch step on the registry of the fixture, with its work folder."""
    return fetch(load_registry(files.root), GitHub("a-token", github), files.root / "work")


def _light(files: Files, github: FakeGitHub) -> FetchReport:
    """Run the fetch step of a light run on the registry of the fixture, with its work folder."""
    return fetch(
        load_registry(files.root), GitHub("a-token", github), files.root / "work", light=True
    )


def _downloads(github: FakeGitHub) -> list[str]:
    """Return the archives downloaded so far."""
    return [r.full_url for r in github.requests if r.full_url.startswith("https://codeload")]


def _planned(files: Files) -> dict[str, list[tuple[str, str]]]:
    """Return the plan the fetch step wrote, as (domain, version) by channel."""
    plan = load_model(files.root / "work" / PLAN_FILE, CheckPlan)
    return {
        channel: [(entry.domain, entry.version) for entry in entries]
        for channel, entries in plan.channels.items()
    }


def test_only_the_newest_release_becomes_a_version(files: Files, github: FakeGitHub) -> None:
    """Of several new releases only the newest is taken; drafts are ignored."""
    files.provider()
    github.repository(
        REPOSITORY,
        [
            release("v3.0.0", COMMIT_3, "2026-11-06T00:00:00Z", draft=True),
            release("v1.2.0", COMMIT_2, "2026-11-03T00:00:00Z"),
            release("v1.1.0", COMMIT_1, "2026-11-02T00:00:00Z"),
        ],
    )
    github.archives[REPOSITORY, COMMIT_2] = provider_archive()
    github.archives[REPOSITORY, COMMIT_1] = provider_archive()

    report = _fetch(files, github)

    versions = load_registry(files.root).providers[DOMAIN].versions
    assert set(versions) == {"1.2.0"}
    version = versions["1.2.0"]
    assert (version.tag, version.commit, version.released) == (
        "v1.2.0",
        COMMIT_2,
        "2026-11-03T00:00:00Z",
    )
    assert version.checks == {}
    assert archive_path(files.root / "work", DOMAIN, "1.2.0").is_file()
    assert report.refused == []
    assert report.repositories[REPOSITORY].has_issues
    assert load_model(files.root / "work" / FETCH_REPORT, FetchReport) == report


@pytest.mark.parametrize(
    ("body", "notes"),
    [
        ("\r\n## What's new\r\n\r\n- Faster search\r\n", "## What's new\n\n- Faster search"),
        (" \r\n", None),
        (None, None),
        ("x" * 6000, "x" * 4999 + "…"),
        # a lone surrogate, which plain JSON cannot hold
        ("\ud800 Fixed", "? Fixed"),
    ],
)
def test_the_text_of_the_release_becomes_its_notes(
    files: Files, github: FakeGitHub, body: str | None, notes: str | None
) -> None:
    """The version file records the text of the release as plain JSON, cut at 5000 characters."""
    files.provider()
    github.repository(REPOSITORY, [release("v1.0.0", COMMIT_1)])
    github.archives[REPOSITORY, COMMIT_1] = provider_archive()
    if body is not None:
        github.release_bodies[REPOSITORY, "v1.0.0"] = body

    _fetch(files, github)

    assert load_registry(files.root).providers[DOMAIN].versions["1.0.0"].notes == notes


def test_a_release_whose_text_cannot_be_read_is_taken_later(
    files: Files, github: FakeGitHub, capsys: pytest.CaptureFixture[str]
) -> None:
    """A text GitHub does not answer is no refusal: nothing is recorded until a later run."""
    files.provider()
    github.repository(REPOSITORY, [release("v1.0.0", COMMIT_1)])
    github.archives[REPOSITORY, COMMIT_1] = provider_archive()
    github.release_bodies[REPOSITORY, "v1.0.0"] = "Faster search"
    url = f"https://api.github.com/repos/{REPOSITORY}/releases/tags/v1.0.0"
    github.broken[url] = http.client.IncompleteRead(b"", 100)

    report = _fetch(files, github)

    provider = load_registry(files.root).providers[DOMAIN]
    assert (provider.versions, provider.refused, report.refused) == ({}, {}, [])
    assert "sample_music v1.0.0: the answer broke off" in capsys.readouterr().err
    del github.broken[url]
    _fetch(files, github)
    assert load_registry(files.root).providers[DOMAIN].versions["1.0.0"].notes == "Faster search"


def test_the_most_recently_published_release_counts(files: Files, github: FakeGitHub) -> None:
    """A release for an older channel, published after a higher version, is taken."""
    files.provider()
    files.version("2.0.0")
    github.repository(
        REPOSITORY,
        [
            release("v1.5.0", COMMIT_1, "2026-11-04T00:00:00Z"),
            release("v2.0.0", COMMIT_2, "2026-11-03T00:00:00Z"),
        ],
    )
    github.archives[REPOSITORY, COMMIT_1] = provider_archive()

    _fetch(files, github)

    assert set(load_registry(files.root).providers[DOMAIN].versions) == {"1.5.0", "2.0.0"}


def test_the_newest_pre_release_above_the_newest_release_is_taken(
    files: Files, github: FakeGitHub
) -> None:
    """It is taken next to the newest release; one that is older or of a lower version is not."""
    files.provider()
    github.repository(
        REPOSITORY,
        [
            release("v1.1.0", COMMIT_4, "2026-11-06T00:00:00Z", prerelease=True),
            release("v1.3.0", COMMIT_3, "2026-11-05T00:00:00Z", prerelease=True),
            release("v1.4.0", COMMIT_4, "2026-11-04T00:00:00Z", prerelease=True),
            release("v1.2.0", COMMIT_2, "2026-11-03T00:00:00Z"),
        ],
    )
    for commit in (COMMIT_2, COMMIT_3, COMMIT_4):
        github.archives[REPOSITORY, commit] = provider_archive()

    report = _fetch(files, github)

    versions = load_registry(files.root).providers[DOMAIN].versions
    assert {version: file.prerelease for version, file in versions.items()} == {
        "1.2.0": False,
        "1.3.0": True,
    }
    assert [entry.version for entry in report.taken] == ["1.2.0", "1.3.0"]
    assert _planned(files)["nightly"] == [(DOMAIN, "1.2.0"), (DOMAIN, "1.3.0")]
    assert _to_read(files) == ["1.2.0", "1.3.0"]


def test_a_pre_release_that_became_a_release_is_promoted(files: Files, github: FakeGitHub) -> None:
    """
    It becomes an ordinary version with its new text, and keeps its checks and its reading.

    So does one published before the newest release; a light run records it and checks nothing.
    """
    files.provider()
    both = {"nightly": True, "beta": True}
    files.version("1.2.0", commit=COMMIT_1, channels=both, reading=PASSED)
    files.version("1.3.0", commit=COMMIT_3, channels=both, reading=PASSED, prerelease=True)
    before = load_registry(files.root).providers[DOMAIN].versions["1.3.0"]
    github.repository(
        REPOSITORY,
        [
            release("v1.2.0", COMMIT_1, "2026-11-05T00:00:00Z"),
            release("v1.3.0", COMMIT_3, "2026-11-04T00:00:00Z"),
        ],
    )
    github.release_bodies[REPOSITORY, "v1.3.0"] = "For everyone"

    report = _light(files, github)

    after = load_registry(files.root).providers[DOMAIN].versions["1.3.0"]
    assert after == replace(before, prerelease=False, notes="For everyone")
    assert [(entry.domain, entry.version) for entry in report.promoted] == [(DOMAIN, "1.3.0")]
    assert (report.taken, report.refused, records(report)) == ([], [], True)
    assert _planned(files) == {"beta": [], "nightly": []}
    assert _downloads(github) == []
    assert main(["--root", str(files.root), "apply-results", str(files.root / "results")]) == 0
    index = json.loads((files.root / "site/v1/nightly.json").read_text())
    assert index["providers"][DOMAIN]["latest"] == "1.3.0"
    assert "prerelease" not in index["providers"][DOMAIN]
    # the next light run has nothing to record
    assert not records(_light(files, github))


def test_a_pre_release_whose_tag_moved_is_not_promoted(files: Files, github: FakeGitHub) -> None:
    """Its release is refused once, and the pre-release stays as it was read and checked."""
    files.provider()
    files.version("1.3.0", commit=COMMIT_3, reading=PASSED, prerelease=True)
    before = load_registry(files.root).providers[DOMAIN].versions["1.3.0"]
    github.repository(REPOSITORY, [release("v1.3.0", COMMIT_4)])

    report = _light(files, github)
    again = _light(files, github)

    provider = load_registry(files.root).providers[DOMAIN]
    assert provider.versions["1.3.0"] == before
    refused = provider.refused["1.3.0"]
    assert (refused.commit, refused.prerelease) == (COMMIT_4, False)
    assert refused.reason == (
        f"its commit is not the one that was read and checked as a pre-release, {COMMIT_3}: "
        "publish a new version"
    )
    assert [entry.version for entry in report.refused] == ["1.3.0"]
    assert (report.promoted, again.refused) == ([], [])


def test_a_pre_release_whose_tag_has_no_commit_waits(
    files: Files, github: FakeGitHub, capsys: pytest.CaptureFixture[str]
) -> None:
    """Without the commit nothing can be compared, so nothing is recorded and the run goes on."""
    files.provider()
    files.version("1.3.0", commit=COMMIT_3, prerelease=True)
    github.repository(REPOSITORY, [{**release("v1.3.0"), "tagCommit": None}])

    _fetch(files, github)

    provider = load_registry(files.root).providers[DOMAIN]
    assert (provider.versions["1.3.0"].prerelease, provider.refused) == (True, {})
    assert "sample_music v1.3.0: GitHub gives no commit for its tag" in capsys.readouterr().err


def test_a_version_never_becomes_a_pre_release(files: Files, github: FakeGitHub) -> None:
    """A release everyone is offered stays that, also when it is marked as a pre-release later."""
    files.provider()
    files.version("1.3.0", commit=COMMIT_3)
    github.repository(REPOSITORY, [release("v1.3.0", COMMIT_3, prerelease=True)])

    report = _light(files, github)

    assert not load_registry(files.root).providers[DOMAIN].versions["1.3.0"].prerelease
    assert not records(report)


def test_a_refused_pre_release_is_recorded_as_one(files: Files, github: FakeGitHub) -> None:
    """The refusal says that it was a pre-release."""
    files.provider()
    github.repository(REPOSITORY, [release("v1.3.0", COMMIT_3, prerelease=True)])
    github.archives[REPOSITORY, COMMIT_3] = provider_archive(type="core")

    _fetch(files, github)

    assert load_registry(files.root).providers[DOMAIN].refused["1.3.0"].prerelease


def test_a_known_newest_release_is_left_alone(files: Files, github: FakeGitHub) -> None:
    """When the newest release has a version file, an older release without one is not taken."""
    files.provider()
    files.version("1.2.0", commit=COMMIT_2, channels={"nightly": False, "beta": False})
    github.repository(
        REPOSITORY,
        [
            release("v1.2.0", COMMIT_2, "2026-11-03T00:00:00Z"),
            release("v1.1.0", COMMIT_1, "2026-11-02T00:00:00Z"),
        ],
    )
    github.archives[REPOSITORY, COMMIT_1] = provider_archive()

    _fetch(files, github)

    assert set(load_registry(files.root).providers[DOMAIN].versions) == {"1.2.0"}
    # only to check the known version again, as it passes on no channel
    assert _downloads(github) == [f"https://codeload.github.com/{REPOSITORY}/tar.gz/{COMMIT_2}"]


def test_tags_of_other_providers_are_ignored(files: Files, github: FakeGitHub) -> None:
    """In a repository with several providers only tags with the provider's prefix count."""
    files.provider(tag_prefix="sample_music-")
    files.provider("other_music", tag_prefix="other_music-")
    github.repository(
        REPOSITORY,
        [
            release("other_music-v2.0.0", COMMIT_3, "2026-11-05T00:00:00Z"),
            release("1.9.0", COMMIT_3, "2026-11-04T00:00:00Z"),
            release("sample_music-1.0.0", COMMIT_1, "2026-11-03T00:00:00Z"),
        ],
    )
    archive = provider_archive()
    github.archives[REPOSITORY, COMMIT_1] = archive
    github.archives[REPOSITORY, COMMIT_3] = provider_archive("other_music")

    _fetch(files, github)

    providers = load_registry(files.root).providers
    assert set(providers[DOMAIN].versions) == {"1.0.0"}
    assert providers[DOMAIN].versions["1.0.0"].tag == "sample_music-1.0.0"
    assert set(providers["other_music"].versions) == {"2.0.0"}
    # one GraphQL request for both providers of the repository
    assert len([r for r in github.requests if r.full_url.endswith("/graphql")]) == 1


def test_a_refused_release_is_recorded_and_not_tried_again(
    files: Files, github: FakeGitHub
) -> None:
    """A release that cannot become a version is recorded with the reason, once."""
    files.provider()
    github.repository(REPOSITORY, [release("v1.0.0", COMMIT_1)])
    github.archives[REPOSITORY, COMMIT_1] = provider_archive(domain="other_music")

    report = _fetch(files, github)
    again = _fetch(files, github)

    provider = load_registry(files.root).providers[DOMAIN]
    assert provider.versions == {}
    refused = provider.refused["1.0.0"]
    assert (refused.tag, refused.commit) == ("v1.0.0", COMMIT_1)
    assert refused.reason == "the repository has no folder providers/sample_music"
    assert [(r.domain, r.version) for r in report.refused] == [(DOMAIN, "1.0.0")]
    assert again.refused == []
    assert len(_downloads(github)) == 1


def test_an_invalid_manifest_refuses_the_release(files: Files, github: FakeGitHub) -> None:
    """The checks of add-version decide what is refused."""
    files.provider()
    github.repository(REPOSITORY, [release("v1.0.0", COMMIT_1)])
    github.archives[REPOSITORY, COMMIT_1] = provider_archive(type="core")

    _fetch(files, github)

    reason = load_registry(files.root).providers[DOMAIN].refused["1.0.0"].reason
    assert "manifest.type: 'core' is not one of" in reason


def test_a_download_that_fails_is_tried_again(files: Files, github: FakeGitHub) -> None:
    """An archive GitHub does not serve is no refusal: nothing is recorded."""
    files.provider()
    github.repository(REPOSITORY, [release("v1.0.0", COMMIT_1)])

    report = _fetch(files, github)

    provider = load_registry(files.root).providers[DOMAIN]
    assert (provider.versions, provider.refused, report.refused) == ({}, {}, [])


def test_blocked_and_missing_repositories(
    files: Files, github: FakeGitHub, capsys: pytest.CaptureFixture[str]
) -> None:
    """A blocked provider is not read; a repository that is gone is a warning."""
    files.provider(status="blocked", reason="Sends the library elsewhere")
    files.provider("gone_music", repository="someone/gone")
    files.provider("other_music", repository="someone/other", status="withdrawn", reason="Old")
    github.repository(REPOSITORY, [release("v1.0.0", COMMIT_1)])
    github.repository("someone/other", [release("v1.0.0", COMMIT_2)])
    github.archives["someone/other", COMMIT_2] = provider_archive("other_music")

    report = _fetch(files, github)

    providers = load_registry(files.root).providers
    assert providers[DOMAIN].versions == {}
    assert set(providers["other_music"].versions) == {"1.0.0"}
    assert set(report.repositories) == {"someone/other"}
    assert "gone_music: someone/gone does not exist or is not public" in capsys.readouterr().err
    [query] = [r for r in github.requests if r.full_url.endswith("/graphql")]
    assert REPOSITORY not in request_json(query)["variables"].values()


def test_archives_of_the_versions_to_check(files: Files, github: FakeGitHub) -> None:
    """The latest version of each channel and versions without a result are downloaded too."""
    files.provider()
    # read already, so the read step needs none of them
    read = {"verdict": "pass", "read": "2026-11-02T03:00:00Z"}
    # the latest on nightly, without a result for beta
    files.version("1.2.0", commit=COMMIT_3, channels={"nightly": True}, reading=read)
    # the latest on beta
    files.version("1.1.0", commit=COMMIT_2, channels={"nightly": True, "beta": True}, reading=read)
    # below the latest on both channels
    files.version("1.0.0", commit=COMMIT_1, channels={"nightly": True, "beta": False}, reading=read)
    github.repository(REPOSITORY, [release("v1.2.0", COMMIT_3)])
    for commit in (COMMIT_1, COMMIT_2, COMMIT_3):
        github.archives[REPOSITORY, commit] = provider_archive()

    _fetch(files, github)

    work = files.root / "work"
    assert archive_path(work, DOMAIN, "1.2.0").is_file()
    assert archive_path(work, DOMAIN, "1.1.0").is_file()
    assert not archive_path(work, DOMAIN, "1.0.0").exists()
    plan = load_model(work / PLAN_FILE, CheckPlan)
    assert {
        channel: [(e.domain, e.version) for e in v] for channel, v in plan.channels.items()
    } == {
        "beta": [(DOMAIN, "1.1.0"), (DOMAIN, "1.2.0")],
        "nightly": [(DOMAIN, "1.2.0")],
    }


def test_archives_of_the_versions_to_read(files: Files, github: FakeGitHub) -> None:
    """Each version the read step reads is downloaded, and the version it is read against."""
    files.provider(cleared_versions={"1.2.0": "https://github.com/a/b/issues/1"})
    passed = {"nightly": True, "beta": True}
    read = {"verdict": "pass", "read": "2026-11-02T03:00:00Z"}
    # a hold is no base, and below the latest the check step does not need it
    files.version("0.9.0", commit=COMMIT_4, channels=passed, reading={**read, "verdict": "hold"})
    # the base of 1.1.0, which the check step does not need: below the latest, read already
    files.version("1.0.0", commit=COMMIT_1, channels=passed, reading=read)
    # without a reading, below the latest
    files.version("1.1.0", commit=COMMIT_2, channels=passed)
    # the latest, cleared
    files.version("1.2.0", commit=COMMIT_3, channels=passed)
    github.repository(REPOSITORY, [release("v1.2.0", COMMIT_3)])
    for commit in (COMMIT_1, COMMIT_2, COMMIT_3, COMMIT_4):
        github.archives[REPOSITORY, commit] = provider_archive()

    _fetch(files, github)

    work = files.root / "work"
    assert not archive_path(work, DOMAIN, "0.9.0").exists()
    assert archive_path(work, DOMAIN, "1.0.0").is_file()
    assert archive_path(work, DOMAIN, "1.1.0").is_file()
    assert archive_path(work, DOMAIN, "1.2.0").is_file()


def test_a_light_run_checks_only_the_versions_it_took(files: Files, github: FakeGitHub) -> None:
    """The new version is planned on every channel; its archive and its base are downloaded."""
    files.provider()
    # the latest on both channels, and the base of the reading of the new version
    files.version(
        "1.0.0", commit=COMMIT_1, channels={"nightly": True, "beta": True}, reading=PASSED
    )
    files.provider("other_music", repository="someone/other", folder="other_music")
    # the latest on nightly, without a result for beta
    files.version("1.0.0", "other_music", commit=COMMIT_3, folder="other_music", reading=PASSED)
    github.repository(REPOSITORY, [release("v1.1.0", COMMIT_2)])
    github.repository("someone/other", [release("v1.0.0", COMMIT_3)])
    github.archives[REPOSITORY, COMMIT_1] = provider_archive()
    github.archives[REPOSITORY, COMMIT_2] = provider_archive()
    github.archives["someone/other", COMMIT_3] = _other_archive()

    report = _light(files, github)

    assert [(entry.domain, entry.version) for entry in report.taken] == [(DOMAIN, "1.1.0")]
    assert (report.light, report.refused, records(report)) == (True, [], True)
    assert load_model(files.root / "work" / FETCH_REPORT, FetchReport) == report
    assert _planned(files) == {"beta": [(DOMAIN, "1.1.0")], "nightly": [(DOMAIN, "1.1.0")]}
    assert _downloads(github) == [
        f"https://codeload.github.com/{REPOSITORY}/tar.gz/{COMMIT_2}",
        f"https://codeload.github.com/{REPOSITORY}/tar.gz/{COMMIT_1}",
    ]
    # a full run checks the latest versions of every provider again
    assert records(_fetch(files, github))
    assert _planned(files) == {
        "beta": [("other_music", "1.0.0"), (DOMAIN, "1.0.0"), (DOMAIN, "1.1.0")],
        "nightly": [("other_music", "1.0.0"), (DOMAIN, "1.0.0"), (DOMAIN, "1.1.0")],
    }


def test_a_light_run_without_a_new_release_ends_after_the_fetch(
    files: Files, github: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It downloads and plans nothing, and the output of the job says the run records nothing."""
    files.provider()
    # passed on both channels, and waits for its reading
    files.version("1.0.0", commit=COMMIT_1, channels={"nightly": True, "beta": True})
    github.repository(REPOSITORY, [release("v1.0.0", COMMIT_1)])
    github.archives[REPOSITORY, COMMIT_1] = provider_archive()
    monkeypatch.setenv("GITHUB_TOKEN", "a-token")
    monkeypatch.setattr("registry.cli.GitHub", lambda token: GitHub(token, github))
    output = files.root / "output"
    fetch_command = ["--root", str(files.root), "fetch", "--output", str(output)]

    assert main([*fetch_command, "--light"]) == 0

    assert output.read_text() == "record=false\n"
    assert _downloads(github) == []
    assert _planned(files) == {"beta": [], "nightly": []}
    report = load_model(files.root / "work" / FETCH_REPORT, FetchReport)
    assert (report.light, report.taken, report.refused) == (True, [], [])
    # a full run checks it again and reads it
    assert main(fetch_command) == 0
    assert output.read_text() == "record=false\nrecord=true\n"
    assert _downloads(github) == [f"https://codeload.github.com/{REPOSITORY}/tar.gz/{COMMIT_1}"]
    assert _planned(files) == {"beta": [(DOMAIN, "1.0.0")], "nightly": [(DOMAIN, "1.0.0")]}


def test_a_light_run_that_refused_a_release_records_it(files: Files, github: FakeGitHub) -> None:
    """With nothing to check, the run goes on for the refusal, and reads what waits."""
    files.provider()
    # passed on nightly, and waits for its reading
    files.version("1.0.0", commit=COMMIT_1)
    github.repository(REPOSITORY, [release("v1.1.0", COMMIT_2)])
    github.archives[REPOSITORY, COMMIT_1] = provider_archive()
    github.archives[REPOSITORY, COMMIT_2] = provider_archive(type="core")

    report = _light(files, github)

    assert [(entry.domain, entry.version) for entry in report.refused] == [(DOMAIN, "1.1.0")]
    assert (report.taken, records(report)) == ([], True)
    assert _planned(files) == {"beta": [], "nightly": []}
    assert archive_path(files.root / "work", DOMAIN, "1.0.0").is_file()


def test_repositories_are_read_in_batches(files: Files, github: FakeGitHub) -> None:
    """Many repositories take a few requests, and their names are passed as variables."""
    for number in range(60):
        files.provider(f"music_{number}", repository=f"someone/repository-{number}")
        github.repository(f"someone/repository-{number}")

    _fetch(files, github)

    queries = [r for r in github.requests if r.full_url.endswith("/graphql")]
    assert len(queries) == 2
    for query in queries:
        assert "repository-" not in request_json(query)["query"]


def test_fetch_needs_a_token(
    files: Files, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Without a token in the environment nothing is requested."""
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)

    assert main(["--root", str(files.root), "fetch"]) == 1
    assert "set GITHUB_TOKEN to a GitHub token" in capsys.readouterr().err


def test_a_repository_that_is_not_the_admitted_one_is_skipped(
    files: Files, github: FakeGitHub, capsys: pytest.CaptureFixture[str]
) -> None:
    """Whoever holds the name of a repository with other ids releases nothing into the index."""
    files.provider()
    files.version("1.0.0", channels={"nightly": True})
    files.provider("other_music", repository="someone/other", folder="other_music")
    github.repository(REPOSITORY, [release("v1.1.0", COMMIT_1)], databaseId=999)
    github.repository("someone/other", [release("v1.0.0", COMMIT_2)])
    github.archives[REPOSITORY, COMMIT_1] = provider_archive()
    github.archives["someone/other", COMMIT_2] = _other_archive()

    report = _fetch(files, github)

    providers = load_registry(files.root).providers
    assert set(providers[DOMAIN].versions) == {"1.0.0"}
    assert set(providers["other_music"].versions) == {"1.0.0"}
    assert REPOSITORY not in "".join(_downloads(github))
    assert report.repositories[REPOSITORY].repository_id == 999
    assert f"{DOMAIN}: {REPOSITORY} is not the repository that was admitted" in (
        capsys.readouterr().err
    )
    plan = load_model(files.root / "work" / PLAN_FILE, CheckPlan)
    assert all(entry.domain != DOMAIN for entries in plan.channels.values() for entry in entries)


def test_one_repository_that_cannot_be_read_does_not_stop_the_others(
    files: Files, github: FakeGitHub, capsys: pytest.CaptureFixture[str]
) -> None:
    """A GraphQL error about one repository skips that provider only."""
    files.provider()
    files.provider("other_music", repository="someone/other", folder="other_music")
    github.repository(REPOSITORY, [release("v1.0.0", COMMIT_1)])
    github.errors[REPOSITORY] = {"type": "FORBIDDEN", "message": "Resource not accessible"}
    github.repository("someone/other", [release("v1.0.0", COMMIT_2)])
    github.archives["someone/other", COMMIT_2] = _other_archive()

    _fetch(files, github)

    providers = load_registry(files.root).providers
    assert providers[DOMAIN].versions == {}
    assert set(providers["other_music"].versions) == {"1.0.0"}
    assert "sample_music: GitHub could not answer someone/ma-sample: Resource not" in (
        capsys.readouterr().err
    )


def test_a_batch_that_fails_does_not_stop_the_next(
    files: Files, github: FakeGitHub, capsys: pytest.CaptureFixture[str]
) -> None:
    """When GitHub refuses a whole request, the repositories of the other requests are read."""
    for number in range(51):
        files.provider(f"music_{number}", repository=f"someone/repository-{number}")
        github.repository(f"someone/repository-{number}")
    graphql = GitHub("a-token", github)._graphql  # noqa: SLF001 - fails the first request
    calls: list[int] = []

    def flaky(query: str, variables: dict[str, str]) -> Any:
        calls.append(1)
        if len(calls) == 1:
            raise GitHubError("https://api.github.com/graphql answered 502")
        return graphql(query, variables)

    client = GitHub("a-token", github)
    client._graphql = flaky  # type: ignore[method-assign] # noqa: SLF001

    report = fetch(load_registry(files.root), client, files.root / "work")

    assert set(report.repositories) == {"someone/repository-9"}
    assert "music_0: https://api.github.com/graphql answered 502" in capsys.readouterr().err


def test_a_download_that_breaks_off_does_not_stop_the_others(
    files: Files, github: FakeGitHub, capsys: pytest.CaptureFixture[str]
) -> None:
    """An archive whose download breaks off is tried again tomorrow; the rest goes on."""
    files.provider()
    files.provider("other_music", repository="someone/other", folder="other_music")
    files.version("1.0.0", "other_music", commit=COMMIT_3, folder="other_music", channels={})
    github.repository(REPOSITORY, [release("v1.0.0", COMMIT_1)])
    github.repository("someone/other", [release("v2.0.0", COMMIT_2)])
    github.archives[REPOSITORY, COMMIT_1] = provider_archive()
    github.archives["someone/other", COMMIT_2] = _other_archive()
    github.archives["someone/other", COMMIT_3] = _other_archive()
    broken = f"https://codeload.github.com/{REPOSITORY}/tar.gz/{COMMIT_1}"
    github.broken[broken] = http.client.IncompleteRead(b"partial", 100)
    github.broken[f"https://codeload.github.com/someone/other/tar.gz/{COMMIT_3}"] = (
        http.client.IncompleteRead(b"", 100)
    )

    report = _fetch(files, github)

    providers = load_registry(files.root).providers
    assert (providers[DOMAIN].versions, providers[DOMAIN].refused) == ({}, {})
    assert set(providers["other_music"].versions) == {"1.0.0", "2.0.0"}
    assert report.refused == []
    err = capsys.readouterr().err
    assert "sample_music v1.0.0: the answer broke off: IncompleteRead" in err
    assert "other_music 1.0.0: the answer broke off" in err
    work = files.root / "work"
    assert not archive_path(work, DOMAIN, "1.0.0").exists()
    assert not list(work.rglob("*.part"))


def test_an_archive_beyond_the_limit_is_refused(
    files: Files, github: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A download larger than the limit is stopped there, and the release is refused."""
    monkeypatch.setattr("registry.github.MAX_ARCHIVE_SIZE", 100_000)
    files.provider()
    github.repository(REPOSITORY, [release("v1.0.0", COMMIT_1)])
    github.archives[REPOSITORY, COMMIT_1] = build_archive(
        {
            f"providers/{DOMAIN}/manifest.json": json.dumps(manifest()).encode(),
            "media/large.bin": os.urandom(150_000),
        }
    )

    report = _fetch(files, github)

    refused = load_registry(files.root).providers[DOMAIN].refused["1.0.0"]
    assert refused.reason == "the archive of the commit is larger than 100000 bytes"
    assert [(r.domain, r.version) for r in report.refused] == [(DOMAIN, "1.0.0")]
    assert not list((files.root / "work").rglob("*.tar.gz*"))


def test_deleting_a_refused_file_tries_the_release_again(files: Files, github: FakeGitHub) -> None:
    """A release whose refused file is deleted is downloaded and checked again."""
    files.provider()
    github.repository(REPOSITORY, [release("v1.0.0", COMMIT_1)])
    github.archives[REPOSITORY, COMMIT_1] = provider_archive(type="core")
    _fetch(files, github)
    path = files.root / "providers" / DOMAIN / "refused" / "1.0.0.json"
    assert path.is_file()
    # the reason was ours: a rule of the registry changed, say
    github.archives[REPOSITORY, COMMIT_1] = provider_archive()
    path.unlink()

    _fetch(files, github)

    provider = load_registry(files.root).providers[DOMAIN]
    assert (set(provider.versions), provider.refused) == ({"1.0.0"}, {})
    assert len(_downloads(github)) == 2


def test_a_long_refusal_is_cut(files: Files, github: FakeGitHub) -> None:
    """The reason of a refused release keeps at most 2000 characters."""
    files.provider()
    github.repository(REPOSITORY, [release("v1.0.0", COMMIT_1)])
    many = [f"bad requirement {number}" for number in range(40)]
    github.archives[REPOSITORY, COMMIT_1] = provider_archive(requirements=many, name="x" * 1000)

    _fetch(files, github)

    reason = load_registry(files.root).providers[DOMAIN].refused["1.0.0"].reason
    assert len(reason) == 2000
    assert reason.endswith("…")


def _other_archive() -> bytes:
    """Return an archive of the repository of other_music, with the provider at its root."""
    return build_archive(
        {
            "other_music/manifest.json": json.dumps(manifest("other_music")).encode(),
            "other_music/__init__.py": b"",
        }
    )


ISSUE = "https://github.com/music-assistant/community-catalog/issues/7"
READ = "2026-11-02T12:00:00Z"


def _admitted(files: Files, github: FakeGitHub, verdict: str, archive: bytes) -> None:
    """Admit the sample provider with a reading of an archive of its release v1.0.0."""
    path = files.root / "read.tar.gz"
    path.write_bytes(archive)
    content_hash = read_archive(path, f"providers/{DOMAIN}").content_hash
    path.unlink()
    admission = {"version": "1.0.0", "content_hash": content_hash, "verdict": verdict, "read": READ}
    cleared = {"1.0.0": ISSUE} if verdict == "hold" else {}
    files.provider(admission_reading=admission, cleared_versions=cleared)
    github.repository(REPOSITORY, [release("v1.0.0", COMMIT_1, "2026-11-01T00:00:00Z")])


def _to_read(files: Files) -> list[str]:
    """Return the versions of the sample provider the read step reads."""
    return [
        planned.version
        for planned in versions_to_read(load_registry(files.root))
        if planned.domain == DOMAIN
    ]


@pytest.mark.parametrize("verdict", ["pass", "hold"])
def test_the_release_read_at_admission_keeps_that_reading(
    files: Files, github: FakeGitHub, verdict: str
) -> None:
    """The version file of the admitted release records the reading, which counts in full."""
    archive = provider_archive()
    _admitted(files, github, verdict, archive)
    github.archives[REPOSITORY, COMMIT_1] = archive

    _fetch(files, github)

    provider = load_registry(files.root).providers[DOMAIN]
    assert provider.versions["1.0.0"].reading == VersionReading(Verdict(verdict), READ)
    # a pass counts as a pass of the night, a hold through the clearance of the merge
    assert provider.accepted() == {"1.0.0"}
    assert "1.0.0" not in _to_read(files)


def test_a_release_with_other_content_than_was_read_is_refused(
    files: Files, github: FakeGitHub
) -> None:
    """A tag moved to other content after the admission gets no reading and no clearance."""
    _admitted(files, github, "hold", provider_archive())
    github.archives[REPOSITORY, COMMIT_1] = provider_archive(code=b"VALUE = 2\n")

    report = _fetch(files, github)

    provider = load_registry(files.root).providers[DOMAIN]
    assert provider.versions == {}
    assert "its content is not the content that was read at its admission" in (
        provider.refused["1.0.0"].reason
    )
    assert [refused.version for refused in report.refused] == ["1.0.0"]
    assert provider.accepted() == set()


def test_a_newer_release_than_was_read_is_read_as_any(files: Files, github: FakeGitHub) -> None:
    """Only the version that was read gets the reading; a newer one waits for the read step."""
    _admitted(files, github, "pass", provider_archive())
    github.repository(REPOSITORY, [release("v1.1.0", COMMIT_2, "2026-11-03T00:00:00Z")])
    github.archives[REPOSITORY, COMMIT_2] = provider_archive()

    _fetch(files, github)

    provider = load_registry(files.root).providers[DOMAIN]
    assert provider.versions["1.1.0"].reading is None
    assert "1.1.0" in _to_read(files)


def test_a_pre_release_waits_for_the_release_read_at_admission(
    files: Files, github: FakeGitHub
) -> None:
    """The release of the admission is taken first, and keeps its reading when it comes late."""
    archive = provider_archive()
    _admitted(files, github, "pass", archive)
    github.repository(
        REPOSITORY,
        [
            release("v1.1.0", COMMIT_2, "2026-11-03T00:00:00Z", prerelease=True),
            release("v1.0.0", COMMIT_1, "2026-11-01T00:00:00Z"),
        ],
    )
    github.archives[REPOSITORY, COMMIT_2] = provider_archive()

    # the archive of the release cannot be downloaded yet
    _fetch(files, github)
    assert load_registry(files.root).providers[DOMAIN].versions == {}
    github.archives[REPOSITORY, COMMIT_1] = archive
    _fetch(files, github)

    versions = load_registry(files.root).providers[DOMAIN].versions
    assert versions["1.0.0"].reading == VersionReading(Verdict.PASS, READ)
    assert (versions["1.1.0"].prerelease, versions["1.1.0"].reading) == (True, None)


def test_a_reading_named_after_the_first_version_counts_for_nothing(
    files: Files, github: FakeGitHub
) -> None:
    """A provider.json changed to name a reading of a later release does not make it read."""
    archive = provider_archive()
    path = files.root / "read.tar.gz"
    path.write_bytes(archive)
    content_hash = read_archive(path, f"providers/{DOMAIN}").content_hash
    path.unlink()
    admission = {"version": "1.1.0", "content_hash": content_hash, "verdict": "pass", "read": READ}
    files.provider(admission_reading=admission)
    files.version("1.0.0")
    github.repository(REPOSITORY, [release("v1.1.0", COMMIT_2, "2026-11-03T00:00:00Z")])
    github.archives[REPOSITORY, COMMIT_2] = archive

    _fetch(files, github)

    provider = load_registry(files.root).providers[DOMAIN]
    assert provider.versions["1.1.0"].reading is None
    assert "1.1.0" in _to_read(files)
