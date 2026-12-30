"""Tests for what the steps after the checks do: record the results, and report failures."""

from __future__ import annotations

import json
import re
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest

from registry.cli import main
from registry.edit import refuse_release
from registry.files import load_model
from registry.github import COMMENTS_PER_PAGE, GitHub
from registry.markdown import code_block, code_span
from registry.models import (
    ChannelResults,
    FetchReport,
    ProviderReport,
    ProviderVersion,
    ReadingResult,
    ReadingResults,
    RefusedRelease,
    RepositoryState,
    Rule,
    UnreadReport,
    UnreadVersion,
)
from registry.pipeline import versions_to_check
from registry.reading import NO_FINDING, TOO_LARGE, UNREADABLE
from registry.registry import load_registry
from registry.report import (
    LABEL,
    MAX_UNREAD,
    RULES,
    build_channel_reports,
    build_reports,
    build_unread_report,
    describe_advice,
    is_settled,
    open_channel_issues,
    open_issues,
    open_unread_issue,
    post_channel_report,
    post_report,
    post_unread_report,
)
from tests.conftest import (
    CHECKED,
    COMMIT,
    DOMAIN,
    OWNER_ID,
    PASSED,
    RELEASED,
    REPOSITORY_ID,
    FakeGitHub,
    manifest,
)

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from tests.conftest import Files

REPOSITORY = "someone/ma-sample"
REGISTRY = "music-assistant/community-catalog"
# the reason of a check that could not run in the server image
UNAVAILABLE = "load: the load script cannot start in this server image: cannot import name 'x'"
# the reason of a version that is for newer servers, and its result in a version file
NEEDS = "needs Music Assistant 2.12 or newer"
TOO_NEW = {"passed": False, "checked": CHECKED, "reason": NEEDS, "too_new": True}
FAILS = {"passed": False, "checked": CHECKED, "reason": "it does not load"}
PASSES = {"passed": True, "checked": CHECKED}
# what a reading of the model found, and what it says the change does
FINDING: dict[str, Any] = {
    "rule": "harms_user",
    "file": "api.py",
    "line": 5,
    "explanation": "Sends the library to a host the description does not name.",
}
SUMMARY = "Adds an API module that sends the library elsewhere."
# advice of a reading on code that holds the event loop of the server
ADVICE: dict[str, Any] = {
    "file": "api.py",
    "line": 5,
    "explanation": "Parses a large answer on the event loop; asyncio.to_thread moves it off.",
}
READ = "2026-11-03T03:00:00Z"


def _results(channel: str, *results: dict[str, Any]) -> dict[str, Any]:
    """Return the content of a results file."""
    return {"channel": channel, "checked": "2026-11-15T03:00:00Z", "results": list(results)}


def _result(version: str, reason: str | None = None, **changes: Any) -> dict[str, Any]:
    """Return the result of a version of the sample provider; passed without a reason."""
    return {"domain": DOMAIN, "version": version, "passed": reason is None, "reason": reason,
            **changes}  # fmt: skip


def _reading(
    version: str, verdict: str = "hold", base: str | None = None, **changes: Any
) -> ReadingResult:
    """Return the reading of a version of the sample provider in this run; a hold finds FINDING."""
    findings = [FINDING] if verdict == "hold" else []
    reading = {"verdict": verdict, "findings": findings, "summary": SUMMARY, **changes}
    return ReadingResult.from_dict(
        {"domain": DOMAIN, "version": version, "base": base, "reading": reading}
    )


def _unavailable(version: str) -> dict[str, Any]:
    """Return the result of a version of the sample provider whose check could not run."""
    output = "Traceback\nImportError: cannot import name 'x'"
    return _result(version, UNAVAILABLE, output=output, unavailable=True)


def _too_new(version: str) -> dict[str, Any]:
    """Return the result of a version of the sample provider that is for newer servers."""
    return _result(version, NEEDS, too_new=True)


def _run(files: Files, *args: str) -> int:
    """Run a command on the registry of the fixture."""
    return main(["--root", str(files.root), *args])


def _plan(files: Files, channels: dict[str, list[str]], domain: str = DOMAIN) -> None:
    """Write the plan of the check step: the versions of a provider to check, by channel."""
    plan = {
        channel: [{"domain": domain, "version": version} for version in versions]
        for channel, versions in channels.items()
    }
    files.write("work/plan.json", {"channels": plan})


def _write_result(files: Files, channel: str, result: dict[str, Any], name: str = "") -> Path:
    """Write the results file of one version where the check step puts it, or at a name."""
    name = name or f"{result['domain']}-{result['version']}.json"
    return files.write(f"results/{channel}/{name}", _results(channel, result))


def _apply(files: Files) -> int:
    """Run apply-results on the results folder of the fixture."""
    return _run(files, "apply-results", str(files.root / "results"))


def _index(files: Files, channel: str) -> dict[str, Any]:
    """Return the index file of a channel."""
    index: dict[str, Any] = json.loads((files.root / f"site/v1/{channel}.json").read_text())
    return index


def test_versions_to_check(files: Files) -> None:
    """Versions without a result and each latest are checked; nothing blocked or frozen."""
    files.write(
        "channels.json",
        {
            "channels": {
                "nightly": {"image": "ghcr.io/music-assistant/server:nightly"},
                "2.11": {"image": "ghcr.io/music-assistant/server:2.11", "frozen": True},
            }
        },
    )
    files.provider(blocked_versions={"1.3.0": "Sends the library elsewhere"})
    files.version("1.0.0", channels={"nightly": True})
    files.version("1.1.0", channels={"nightly": True})
    files.version("1.2.0", channels={"nightly": False})
    files.version("1.3.0", channels={})
    files.version("1.4.0", channels={})
    files.provider("blocked_music", status="blocked", reason="Sends the library elsewhere")
    files.version("1.0.0", domain="blocked_music", channels={})
    registry = load_registry(files.root)

    assert versions_to_check(registry, "nightly") == [
        (DOMAIN, "1.1.0"),
        (DOMAIN, "1.2.0"),
        (DOMAIN, "1.4.0"),
    ]
    assert versions_to_check(registry, "2.11") == []


def test_a_version_that_failed_once_gets_another_chance(files: Files) -> None:
    """A latest version that failed on a broken night is checked again, and comes back."""
    files.provider()
    files.version("1.4.0", channels={"nightly": True}, reading=PASSED)
    files.version("1.5.0", channels={"nightly": True}, reading=PASSED)
    _plan(files, {"nightly": ["1.4.0", "1.5.0"]})
    _write_result(files, "nightly", _result("1.5.0", "load: ImportError in the server"))
    assert _apply(files) == 0
    assert _index(files, "nightly")["providers"][DOMAIN]["latest"] == "1.4.0"

    assert versions_to_check(load_registry(files.root), "nightly") == [
        (DOMAIN, "1.4.0"),
        (DOMAIN, "1.5.0"),
    ]
    _write_result(files, "nightly", _result("1.5.0"))
    assert _apply(files) == 0
    assert _index(files, "nightly")["providers"][DOMAIN]["latest"] == "1.5.0"


def test_only_the_newest_versions_above_the_latest_are_checked_again(files: Files) -> None:
    """Of the versions above the latest that failed, the three newest are checked again."""
    files.provider()
    files.version("1.0.0", channels={"nightly": True}, reading=PASSED)
    for version in ("1.1.0", "1.2.0", "1.3.0", "1.4.0", "1.5.0"):
        files.version(version, channels={"nightly": False})

    assert versions_to_check(load_registry(files.root), "nightly") == [
        (DOMAIN, "1.0.0"),
        (DOMAIN, "1.3.0"),
        (DOMAIN, "1.4.0"),
        (DOMAIN, "1.5.0"),
    ]


def test_pre_releases_take_no_turn_of_an_ordinary_version(files: Files) -> None:
    """Of each kind, the version on offer and the newest ones above it are checked again."""
    files.provider()
    failed = {"nightly": False}
    files.version("1.0.0", reading=PASSED)
    files.version("1.1.0", channels=failed)
    files.version("1.2.0", reading=PASSED, prerelease=True)
    for version in ("1.3.0", "1.4.0", "1.5.0", "1.6.0"):
        files.version(version, channels=failed, prerelease=True)

    assert versions_to_check(load_registry(files.root), "nightly") == [
        (DOMAIN, version) for version in ("1.0.0", "1.1.0", "1.2.0", "1.4.0", "1.5.0", "1.6.0")
    ]


def test_a_pre_release_below_the_one_on_offer_is_not_checked_again(files: Files) -> None:
    """One that failed can no longer be offered once a higher pre-release passed."""
    files.provider()
    files.version("1.0.0", reading=PASSED)
    files.version("1.1.0", channels={"nightly": False}, prerelease=True)
    files.version("1.2.0", reading=PASSED, prerelease=True)

    assert versions_to_check(load_registry(files.root), "nightly") == [
        (DOMAIN, "1.0.0"),
        (DOMAIN, "1.2.0"),
    ]


def test_apply_results(files: Files) -> None:
    """The results of every channel are recorded and the index files written."""
    files.provider()
    files.version("1.0.0", channels={}, reading=PASSED)
    _plan(files, {"nightly": ["1.0.0"], "beta": ["1.0.0"]})
    _write_result(files, "nightly", _result("1.0.0"))
    _write_result(files, "beta", _result("1.0.0", "load: no module"))

    assert _apply(files) == 0

    checks = load_registry(files.root).providers[DOMAIN].versions["1.0.0"].checks
    assert (checks["nightly"].passed, checks["nightly"].checked) == (True, "2026-11-15T03:00:00Z")
    assert (checks["beta"].passed, checks["beta"].reason) == (False, "load: no module")
    assert _index(files, "nightly")["providers"][DOMAIN]["latest"] == "1.0.0"
    assert DOMAIN in _index(files, "beta")["providers"]
    assert _index(files, "beta")["providers"][DOMAIN]["latest"] is None
    assert _run(files, "validate") == 0


def test_a_version_for_newer_servers_waits_for_them(files: Files) -> None:
    """It is offered where the server is new enough, and elsewhere once the server is."""
    files.provider()
    files.version("1.0.0", channels={"nightly": True, "beta": True}, reading=PASSED)
    files.version("2.0.0", channels={}, reading=PASSED)
    _plan(files, {"nightly": ["2.0.0"], "beta": ["2.0.0"]})
    _write_result(files, "nightly", _result("2.0.0"))
    _write_result(files, "beta", _too_new("2.0.0"))

    assert _apply(files) == 0

    check = load_registry(files.root).providers[DOMAIN].versions["2.0.0"].checks["beta"]
    assert (check.passed, check.too_new, check.reason) == (False, True, NEEDS)
    assert _index(files, "nightly")["providers"][DOMAIN]["latest"] == "2.0.0"
    assert _index(files, "beta")["providers"][DOMAIN]["latest"] == "1.0.0"
    assert (DOMAIN, "2.0.0") in versions_to_check(load_registry(files.root), "beta")
    assert _run(files, "validate") == 0
    _write_result(files, "beta", _result("2.0.0"))
    assert _apply(files) == 0
    assert _index(files, "beta")["providers"][DOMAIN]["latest"] == "2.0.0"


def test_a_version_that_stops_passing_falls_back(files: Files) -> None:
    """When the latest version stops passing, the newest version that still passes is latest."""
    files.provider()
    files.version("1.0.0", channels={"nightly": True}, reading=PASSED)
    files.version("1.1.0", channels={"nightly": False}, reading=PASSED)
    files.version("1.2.0", channels={"nightly": True}, reading=PASSED)
    assert _run(files, "build") == 0
    assert _index(files, "nightly")["providers"][DOMAIN]["latest"] == "1.2.0"
    _plan(files, {"nightly": ["1.2.0"]})
    _write_result(files, "nightly", _result("1.2.0", "load: broken"))

    assert _apply(files) == 0

    provider = _index(files, "nightly")["providers"][DOMAIN]
    assert provider["latest"] == "1.0.0"
    assert set(provider["versions"]) == {"1.0.0"}
    # the night after, the new latest and both versions above it are checked
    assert versions_to_check(load_registry(files.root), "nightly") == [
        (DOMAIN, "1.0.0"),
        (DOMAIN, "1.1.0"),
        (DOMAIN, "1.2.0"),
    ]


def test_a_light_run_keeps_what_it_did_not_check(files: Files) -> None:
    """Only the new version gets results; the other files and the index stay as they were."""
    files.provider()
    files.version("1.0.0", channels={"nightly": True, "beta": True}, reading=PASSED)
    files.version("1.1.0", channels={})
    files.provider("other_music")
    files.version("1.0.0", "other_music", channels={"nightly": True, "beta": False}, reading=PASSED)
    assert _run(files, "build") == 0
    kept = [
        *(files.root / "site").rglob("*.json"),
        *(path for path in (files.root / "providers").rglob("*.json") if path.stem != "1.1.0"),
    ]
    before = {path: path.read_bytes() for path in kept}
    _plan(files, {"nightly": ["1.1.0"], "beta": ["1.1.0"]})
    _write_result(files, "nightly", _result("1.1.0"))
    _write_result(files, "beta", _result("1.1.0", "load: broken"))

    assert _apply(files) == 0

    assert {path: path.read_bytes() for path in kept} == before
    checks = load_registry(files.root).providers[DOMAIN].versions["1.1.0"].checks
    assert (checks["nightly"].passed, checks["beta"].passed) == (True, False)
    assert _run(files, "validate") == 0


@pytest.mark.parametrize(
    ("content", "problem"),
    [
        (_results("nightly", _result("1.0.0", "")), "a failed check has one line of reason"),
        (_results("nightly", _result("1.0.0", "x" * 301)), "a failed check has one line"),
        (
            _results("nightly", _result("1.0.0", "load: forged " + "x" * 1_000_000)),
            "ignored, not a regular file of at most 200000 bytes",
        ),
        (_results("nightly", _result("1.0.0", "load: a\nb")), "a failed check has one line"),
        (
            _results("nightly", {**_result("1.0.0"), "reason": "load: x"}),
            "a failed check has one line of reason and a pass none",
        ),
        (
            _results("nightly", {**_result("1.0.0"), "too_new": True}),
            "and a pass is not too new",
        ),
        (
            {**_results("nightly", _result("1.0.0")), "checked": "today"},
            "checks.nightly.checked: 'today' is not a date",
        ),
        ({**_results("nightly"), "extra": 1}, "unknown key extra"),
        ({"channel": "nightly", "checked": CHECKED, "results": "all"}, '"results" must be a list'),
    ],
)
def test_a_result_that_is_not_valid_is_skipped(
    files: Files, capsys: pytest.CaptureFixture[str], content: dict[str, Any], problem: str
) -> None:
    """Results come from containers that ran provider code; one that is not valid is skipped."""
    files.provider()
    path = files.version("1.0.0", channels={})
    before = path.read_bytes()
    files.version("1.1.0", channels={})
    _plan(files, {"nightly": ["1.0.0", "1.1.0"]})
    files.write(f"results/nightly/{DOMAIN}-1.0.0.json", content)
    _write_result(files, "nightly", _result("1.1.0"))

    assert _apply(files) == 0

    assert problem in capsys.readouterr().err
    assert path.read_bytes() == before
    versions = load_registry(files.root).providers[DOMAIN].versions
    assert versions["1.1.0"].checks["nightly"].passed
    assert _run(files, "validate") == 0


def test_a_result_counts_only_for_its_own_version(
    files: Files, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """A result is read only at the name the plan gives it, for exactly that version."""
    files.provider("aaa_evil", repository="someone/aaa-evil", folder="aaa_evil")
    files.version("1.0.0", "aaa_evil", folder="aaa_evil", channels={"nightly": True})
    files.provider()
    victim = files.version("1.0.0", channels={"nightly": True}, reading=PASSED)
    files.version("1.1.0", channels={"nightly": True}, reading=PASSED)
    before = victim.read_bytes()
    assert _run(files, "build") == 0
    _plan(files, {"nightly": ["1.0.0"], "beta": ["1.0.0"]}, domain="aaa_evil")
    forged = _result("1.0.0", "load: forged")
    # in the file of the evil provider, about the victim
    _write_result(files, "nightly", forged, name="aaa_evil-1.0.0.json")
    # in the file of the evil provider for beta, about nightly
    files.write("results/beta/aaa_evil-1.0.0.json", _results("nightly", _result("1.0.0")))
    # at the name of the victim, which is not in the plan
    _write_result(files, "nightly", forged)
    # at a name of its own, and behind a link
    _write_result(files, "nightly", forged, name="extra.json")
    (tmp_path / "secret").write_text("{}")
    (files.root / "results" / "2.11").symlink_to(tmp_path)

    assert _apply(files) == 0

    err = capsys.readouterr().err
    assert "aaa_evil-1.0.0.json: ignored, it does not hold the one result of aaa_evil 1.0.0" in err
    assert f"{DOMAIN}-1.0.0.json': ignored, not a results file of the plan" in err
    assert "extra.json': ignored, not a results file of the plan" in err
    assert victim.read_bytes() == before
    assert _index(files, "nightly")["providers"][DOMAIN]["latest"] == "1.1.0"
    assert _run(files, "validate") == 0


def test_a_results_file_behind_a_link_or_too_large_is_ignored(
    files: Files, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """Only a regular file of at most 200 kB at the name of the plan is read."""
    files.provider()
    files.version("1.0.0", channels={})
    files.version("1.1.0", channels={})
    _plan(files, {"nightly": ["1.0.0", "1.1.0"]})
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps(_results("nightly", _result("1.0.0"))))
    (files.root / "results" / "nightly").mkdir(parents=True)
    (files.root / "results" / "nightly" / f"{DOMAIN}-1.0.0.json").symlink_to(outside)
    _write_result(files, "nightly", _result("1.1.0", output="x" * 200_000))

    assert _apply(files) == 0

    err = capsys.readouterr().err
    assert err.count("ignored, not a regular file of at most 200000 bytes") == 2
    assert all(not v.checks for v in load_registry(files.root).providers[DOMAIN].versions.values())


def test_a_missing_result_and_a_frozen_channel(
    files: Files, capsys: pytest.CaptureFixture[str]
) -> None:
    """A version without a result keeps its results; a frozen channel takes none."""
    files.write(
        "channels.json",
        {
            "channels": {
                "nightly": {"image": "ghcr.io/music-assistant/server:nightly"},
                "2.11": {"image": "ghcr.io/music-assistant/server:2.11", "frozen": True},
            }
        },
    )
    files.provider()
    files.version("1.0.0", channels={})
    _plan(files, {"nightly": ["1.0.0"], "2.11": ["1.0.0"]})
    _write_result(files, "2.11", _result("1.0.0"))

    assert _apply(files) == 0

    err = capsys.readouterr().err
    assert f"{DOMAIN} 1.0.0 on nightly: no result" in err
    assert "'2.11': skipped, not a channel that is tested" in err
    assert load_registry(files.root).providers[DOMAIN].versions["1.0.0"].checks == {}


def test_a_check_that_could_not_run_removes_a_failure(files: Files) -> None:
    """A check that could not run removes a failed result of its version there, not a pass."""
    files.provider()
    files.version("1.0.0", channels={"beta": True, "nightly": True}, reading=PASSED)
    files.version("1.1.0", channels={"beta": False, "nightly": True}, reading=PASSED)
    assert _run(files, "build") == 0
    _plan(files, {"beta": ["1.0.0", "1.1.0"]})
    _write_result(files, "beta", _unavailable("1.0.0"))
    _write_result(files, "beta", _unavailable("1.1.0"))

    assert _apply(files) == 0

    versions = load_registry(files.root).providers[DOMAIN].versions
    assert (versions["1.0.0"].checks["beta"].passed, versions["1.0.0"].checks["beta"].checked) == (
        True,
        CHECKED,
    )
    assert set(versions["1.1.0"].checks) == {"nightly"}
    beta = _index(files, "beta")["providers"][DOMAIN]
    assert (beta["latest"], set(beta["versions"])) == ("1.0.0", {"1.0.0"})
    assert _run(files, "validate") == 0


def _fetched(*, refused: bool = False, owner_id: int = OWNER_ID) -> FetchReport:
    """Return the report of a fetch step that read the sample repository."""
    state = RepositoryState(
        owner="someone",
        repository_id=REPOSITORY_ID,
        owner_id=owner_id,
        private=False,
        archived=False,
        has_issues=True,
        license="mit",
    )
    return FetchReport.from_dict(
        {
            "repositories": {REPOSITORY: state.to_dict()},
            "refused": [{"domain": DOMAIN, "version": "2.0.0"}] if refused else [],
        }
    )


def _report(
    files: Files,
    *results: tuple[str, dict[str, Any]],
    fetched: FetchReport | None = None,
    readings: Sequence[ReadingResult] = (),
) -> ProviderReport:
    """Return the report of the sample provider after one result per (channel, result)."""
    files_results = [
        ChannelResults.from_dict(_results(channel, result)) for channel, result in results
    ]
    registry = load_registry(files.root)
    [report] = build_reports(registry, fetched or _fetched(), files_results, readings)
    return report


def _night(
    files: Files,
    github: FakeGitHub,
    *results: tuple[str, dict[str, Any]],
    readings: Sequence[ReadingResult] = (),
    **fetched: Any,
) -> str | None:
    """Run the report and the posting of one night for the sample provider; return what was done."""
    report = _report(files, *results, fetched=_fetched(**fetched), readings=readings)
    client = GitHub("a-token", github)
    issue = open_issues(client, REGISTRY).get(DOMAIN)
    assert not isinstance(issue, OSError)
    return post_report(report, issue, client, REGISTRY)


def _refuse(files: Files, version: str, reason: str, *, prerelease: bool = False) -> None:
    """Record a refused release of the sample provider."""
    release = RefusedRelease(
        version=version,
        tag=f"v{version}",
        commit=COMMIT,
        released=RELEASED,
        refused=CHECKED,
        reason=reason,
        prerelease=prerelease,
    )
    refuse_release(load_registry(files.root), DOMAIN, release)


def _failure_on_older_servers(files: Files, kind: str) -> str:
    """
    Release a version for older servers after one for newer servers, and return its failure.

    :param kind: What happened to it: `check`, `hold` or `refused`.
    """
    files.provider()
    checks = {"nightly": PASSES, "beta": TOO_NEW}
    files.version("2.0.0", checks=checks, released="2026-10-01T12:00:00Z", reading=PASSED)
    if kind == "refused":
        _refuse(files, "1.0.1", "refused")
    else:
        held = {"verdict": "hold", "read": READ} if kind == "hold" else None
        files.version("1.0.1", channels={"beta": kind == "hold"}, reading=held)
    return "check 1.0.1 beta" if kind == "check" else f"{kind} 1.0.1"


def _outside_code(markdown: str) -> str:
    """Return a text without its code and comments, which GitHub shows as they are."""
    # a fence may be indented by up to three spaces, as inside a list item
    text = re.sub(r"(?ms)^ {0,3}(`{3,})\n.*?^ {0,3}\1$", "", markdown)
    text = re.sub(r"(?s)(?<!`)(`+)(?!`).*?(?<!`)\1(?!`)", "", text)
    return re.sub(r"(?s)<!--.*?-->", "", text)


def _mentions(markdown: str) -> list[str]:
    """Return the handles a text mentions outside code and comments, as GitHub reads it."""
    return re.findall(r"(?<![\w`])@([A-Za-z0-9-]+)", _outside_code(markdown))


def _issues(github: FakeGitHub) -> list[dict[str, Any]]:
    """Return the issues on the registry, by number."""
    return [
        issue for (owner, _), issue in sorted(github.issue_answers.items()) if owner == REGISTRY
    ]


def test_reports_for_failures_and_refusals(files: Files) -> None:
    """A refused release and each failed check are failures, their text of the provider fenced."""
    files.provider()
    files.version("1.0.0", channels={})
    files.version("1.1.0", channels={})
    _refuse(files, "2.0.0", "unknown key 'x'\n```\ninjected")

    report = _report(
        files,
        ("nightly", _result("1.0.0", "load: broken", output="Traceback\n````\nload: broken")),
        ("nightly", _result("1.1.0", "load: broken", passed_before=True)),
        fetched=_fetched(refused=True),
    )

    assert report.subject == "Sample music (sample_music)"
    assert [failure.key for failure in report.failures] == [
        "refused 2.0.0",
        "check 1.0.0 nightly",
        "check 1.1.0 nightly",
    ]
    refused, failed, stopped = report.failures
    assert "````\nunknown key 'x'\n```\ninjected\n````" in refused.text
    assert "not tried again" in refused.text
    assert failed.output == "Traceback\n````\nload: broken"
    assert "It passed before" in stopped.text
    assert (report.newest.version, report.newest.tested, report.newest.passed) == (
        "2.0.0",
        ["beta", "nightly"],
        [],
    )
    assert report.admitted
    assert report.maintainers == ["someone"]


def test_a_repository_that_is_not_the_admitted_one(files: Files) -> None:
    """Another repository under the name of a provider is a failure until GitHub gives it again."""
    files.provider()
    files.version("1.0.0", channels={"beta": True})

    report = _report(files, fetched=_fetched(owner_id=999))

    [failure] = report.failures
    assert failure.key == f"repository {REPOSITORY_ID} 999"
    assert failure.text.startswith("The repository `someone/ma-sample` was transferred")
    assert f"owner_id 999; the catalog admitted repository_id {REPOSITORY_ID}" in failure.text
    assert "Report or change a provider" in failure.text
    assert not report.admitted
    assert is_settled(_report(files), failure.key)


@pytest.mark.parametrize(
    ("checks", "refused", "key", "settled"),
    [
        # the newest version passed on the channel of the failure
        (
            {"1.0.0": {"nightly": False}, "1.1.0": {"nightly": True}},
            None,
            "check 1.0.0 nightly",
            True,
        ),
        # it passed on another channel only
        (
            {"1.0.0": {"nightly": False}, "1.1.0": {"beta": True}},
            None,
            "check 1.0.0 nightly",
            False,
        ),
        # a version that failed and passed again
        ({"1.0.0": {"nightly": True}}, None, "check 1.0.0 nightly", True),
        # a channel that is no longer tested, while the newest version passes on another one
        ({"1.0.0": {"beta": True}}, None, "check 1.0.0 2.11", True),
        ({"1.0.0": {}}, None, "check 1.0.0 2.11", False),
        # a refused release, settled by a higher version that passed on a channel
        ({"2.1.0": {"beta": True}}, "2.0.0", "refused 2.0.0", True),
        ({"2.1.0": {"beta": False}}, "2.0.0", "refused 2.0.0", False),
        # a newest release that was refused settles nothing
        ({"1.0.0": {"nightly": True, "beta": True}}, "2.0.0", "check 0.9.0 nightly", False),
        ({"1.0.0": {"nightly": True}}, None, "repository 1 2", True),
        ({"1.0.0": {"nightly": True}}, None, "unknown", False),
    ],
)
def test_when_a_failure_is_settled(
    files: Files,
    checks: dict[str, dict[str, bool]],
    refused: str | None,
    key: str,
    settled: bool,
) -> None:
    """A failure is settled once the newest version passed where it failed, or anywhere at all."""
    files.provider()
    for version, channels in checks.items():
        files.version(version, channels=channels)
    if refused is not None:
        _refuse(files, refused, "refused")

    assert is_settled(_report(files), key) is settled


@pytest.mark.parametrize(
    ("ordinary", "prereleases", "key", "settled"),
    [
        # a pre-release that passes settles no failure of an ordinary version
        ({"1.0.0": False}, {"1.1.0": True}, "check 1.0.0 nightly", False),
        ({"1.0.0": False}, {"1.1.0": True}, "hold 1.0.0", False),
        # one that fails keeps none open
        ({"1.0.0": False, "1.1.0": True}, {"1.2.0": False}, "check 1.0.0 nightly", True),
        # a failure of a pre-release is settled by the newest version of any kind
        ({}, {"1.1.0": True}, "check 1.1.0 nightly", True),
        ({}, {"1.1.0": False, "1.2.0": True}, "check 1.1.0 nightly", True),
        ({}, {"1.1.0": False, "1.2.0": True}, "hold 1.1.0", True),
        ({"1.2.0": True}, {"1.1.0": False}, "check 1.1.0 nightly", True),
        # and by no lower one
        ({"1.0.0": True}, {"1.1.0": False}, "check 1.1.0 nightly", False),
        ({"1.0.0": True}, {"1.1.0": False}, "hold 1.1.0", False),
        # a channel that is no longer tested
        ({}, {"1.1.0": True}, "check 1.1.0 2.11", True),
        ({"1.0.0": True}, {"1.1.0": False}, "check 1.1.0 2.11", False),
    ],
)
def test_when_a_failure_with_pre_releases_is_settled(
    files: Files,
    ordinary: dict[str, bool],
    prereleases: dict[str, bool],
    key: str,
    settled: bool,
) -> None:
    """Ordinary versions settle every failure, pre-releases only those of pre-releases."""
    files.provider()
    for versions, prerelease in ((ordinary, False), (prereleases, True)):
        for version, passed in versions.items():
            files.version(
                version, channels={"nightly": passed}, reading=PASSED, prerelease=prerelease
            )

    assert is_settled(_report(files), key) is settled


def test_a_version_for_newer_servers_settles_what_failed_on_older_ones(files: Files) -> None:
    """It is no failure on an older server, where nothing is expected of a version before it."""
    files.provider()
    files.version("1.0.0", channels={})
    github = FakeGitHub()
    failed = ("beta", _result("1.0.0", "load: broken"))
    _night(files, github, failed)
    files.version("1.0.0", channels={"beta": False})
    files.version("2.0.0", channels={})

    done = _night(files, github, failed, ("beta", _too_new("2.0.0")), ("nightly", _result("2.0.0")))

    assert done == "#1: closed"
    [comment] = github.comments[REGISTRY, 1]
    assert comment["body"] == "Version 2.0.0 passed the checks, so this issue is closed."


def test_a_version_no_server_is_new_enough_for_is_no_failure(files: Files) -> None:
    """Nobody is told while it waits on every channel."""
    files.provider()
    files.version("1.0.0", channels={"nightly": True, "beta": True})
    files.version("2.0.0", channels={})

    report = _report(files, ("nightly", _too_new("2.0.0")), ("beta", _too_new("2.0.0")))

    assert report.failures == []


def test_a_later_version_for_older_servers_is_told_and_settled(files: Files) -> None:
    """What is released for older servers after a version for newer ones counts there."""
    files.provider()
    files.version("2.0.0", checks={"nightly": PASSES, "beta": TOO_NEW})
    files.version("1.0.1", channels={}, released="2026-11-10T12:00:00Z")
    github = FakeGitHub()

    _night(files, github, ("beta", _result("1.0.1", "load: broken")))

    [(_, created)] = github.created
    assert created["body"].startswith("<!-- release-check: sample_music; check 1.0.1 beta -->\n")
    files.version("1.0.2", channels={"beta": True}, released="2026-11-11T12:00:00Z")
    assert _night(files, github) == "#1: closed"
    [comment] = github.comments[REGISTRY, 1]
    assert comment["body"] == "Version 1.0.2 passed the checks, so this issue is closed."


@pytest.mark.parametrize("kind", ["hold", "refused"])
def test_only_the_next_version_for_older_servers_settles_one_for_them(
    files: Files, kind: str
) -> None:
    """That waits for the team, or until the next version for the older servers is accepted."""
    key = _failure_on_older_servers(files, kind)

    assert not is_settled(_report(files), key)
    # one that is not read yet settles no hold, and one that fails nothing
    files.version("1.0.2", channels={"beta": kind == "hold"})
    assert not is_settled(_report(files), key)
    files.version("1.0.2", channels={"beta": True}, reading=PASSED)
    assert is_settled(_report(files), key)


@pytest.mark.parametrize("kind", ["hold", "refused", "check"])
def test_the_next_version_for_newer_servers_settles_nothing_of_one_for_older_servers(
    files: Files, kind: str
) -> None:
    """A version for older servers counts there until the next one for them."""
    key = _failure_on_older_servers(files, kind)
    checks = {"nightly": PASSES, "beta": TOO_NEW}
    files.version("2.0.1", checks=checks, released="2026-12-01T12:00:00Z", reading=PASSED)

    assert not is_settled(_report(files), key)


@pytest.mark.parametrize("kind", ["hold", "refused", "check"])
def test_a_channel_that_could_not_be_checked_settles_nothing_of_a_version_for_it(
    files: Files, kind: str
) -> None:
    """The newest version, for newer servers, does not count there either then."""
    key = _failure_on_older_servers(files, kind)

    report = _report(files, ("beta", _unavailable("1.0.1")))

    assert (report.newest.tested, report.newest.passed) == (["nightly"], ["nightly"])
    assert not is_settled(report, key)


def test_a_check_that_could_not_run_hides_no_version_for_newer_servers(files: Files) -> None:
    """The other results of its channel still say which version counts there."""
    files.provider()
    files.version("2.0.0", channels={}, released="2026-10-01T12:00:00Z", reading=PASSED)
    files.version("1.0.1", channels={"beta": True}, reading={"verdict": "hold", "read": READ})

    report = _report(
        files,
        ("nightly", _result("2.0.0")),
        ("beta", _too_new("2.0.0")),
        ("beta", _unavailable("1.0.1")),
    )

    assert report.newest.passed == ["nightly"]
    assert not is_settled(report, "hold 1.0.1")


def test_a_version_that_waits_for_its_servers_keeps_no_hold_for_older_ones_open(
    files: Files,
) -> None:
    """It is not read before a server is new enough for it."""
    files.provider()
    checks = {"nightly": TOO_NEW, "beta": TOO_NEW}
    files.version("2.0.0", checks=checks, released="2026-10-01T12:00:00Z")
    files.version("1.0.1", channels={"beta": True}, reading={"verdict": "hold", "read": READ})
    files.version("1.0.2", channels={"nightly": True, "beta": True}, reading=PASSED)

    assert is_settled(_report(files), "hold 1.0.1")


def test_a_version_for_older_servers_settles_no_refusal_of_a_newer_one(files: Files) -> None:
    """The release of a pre-release can be refused while the version keeps its checks."""
    files.provider()
    checks = {"nightly": PASSES, "beta": TOO_NEW}
    files.version("2.0.0", checks=checks, prerelease=True)
    _refuse(files, "2.0.0", "its commit is not the one that was read")
    files.version("1.0.1", channels={"beta": True}, released="2026-11-10T12:00:00Z")

    assert not is_settled(_report(files), "refused 2.0.0")


def test_a_pre_release_for_newer_servers_settles_no_ordinary_failure(files: Files) -> None:
    """Only the failures of pre-releases are settled where the newest pre-release is too new."""
    files.provider()
    files.version("1.0.0", channels={"nightly": True, "beta": False})
    files.version("1.1.0", channels={"nightly": True, "beta": False}, prerelease=True)
    files.version("2.0.0", checks={"nightly": PASSES, "beta": TOO_NEW}, prerelease=True)

    report = _report(files)

    assert is_settled(report, "check 1.1.0 beta")
    assert not is_settled(report, "check 1.0.0 beta")


def test_a_version_for_older_servers_settles_no_failure_on_newer_ones(files: Files) -> None:
    """There the newest version counts, for every version before it."""
    files.provider()
    files.version("1.0.0", channels={"nightly": False, "beta": False})
    files.version("2.0.0", checks={"nightly": FAILS, "beta": TOO_NEW})
    files.version("1.0.1", channels={"beta": True}, released="2026-11-10T12:00:00Z")

    report = _report(files)

    assert not is_settled(report, "check 1.0.0 nightly")
    assert is_settled(report, "check 1.0.0 beta")


@pytest.mark.parametrize("nightly", [None, _unavailable("1.0.1")])
def test_a_light_run_of_a_version_for_older_servers_settles_only_theirs(
    files: Files, nightly: dict[str, Any] | None
) -> None:
    """It did not check the newest version, so a failure of that one stays."""
    files.provider()
    files.version("1.0.0", channels={"beta": False})
    files.version("2.0.0", checks={"nightly": FAILS, "beta": TOO_NEW})
    files.version("1.0.1", channels={}, released="2026-11-10T12:00:00Z")
    taken = [ProviderVersion(domain=DOMAIN, version="1.0.1")]
    results = [("beta", _result("1.0.1"))]
    if nightly is not None:
        results.append(("nightly", nightly))

    report = _report(files, *results, fetched=replace(_fetched(), light=True, taken=taken))

    assert (report.newest.tested, report.newest.passed) == ([], [])
    assert not is_settled(report, "check 2.0.0 nightly")
    assert is_settled(report, "check 1.0.0 beta")


def test_a_light_run_of_the_newest_version_settles_nothing_for_older_servers(files: Files) -> None:
    """It did not check the version that counts there, so a failure of that one stays."""
    files.provider()
    files.version("2.0.0", channels={})
    files.version("1.0.1", channels={"beta": False}, released="2026-11-10T12:00:00Z")
    taken = [ProviderVersion(domain=DOMAIN, version="2.0.0")]

    report = _report(
        files,
        ("beta", _too_new("2.0.0")),
        ("nightly", _result("2.0.0")),
        fetched=replace(_fetched(), light=True, taken=taken),
    )

    assert report.newest.passed == ["nightly"]
    assert not is_settled(report, "check 1.0.1 beta")


def test_a_refused_pre_release_keeps_no_ordinary_failure_open(files: Files) -> None:
    """It is told itself, until a higher version passes."""
    files.provider()
    files.version("1.0.0", channels={"nightly": True})
    _refuse(files, "2.0.0", "unknown key 'x'", prerelease=True)

    report = _report(files, fetched=_fetched(refused=True))

    assert (report.newest.version, report.newest_of_all.version) == ("1.0.0", "2.0.0")
    assert is_settled(report, "check 0.9.0 nightly")
    assert [failure.key for failure in report.failures] == ["refused 2.0.0"]
    files.version("2.1.0", prerelease=True)
    assert is_settled(_report(files), "refused 2.0.0")


def test_the_refused_release_of_a_pre_release_is_told(files: Files) -> None:
    """The checks of the pre-release and a higher pre-release settle nothing of its release."""
    files.provider()
    files.version("1.0.0", reading=PASSED)
    files.version("2.0.0", reading=PASSED, prerelease=True)
    files.version("2.1.0", reading=PASSED, prerelease=True)
    _refuse(files, "2.0.0", "its commit is another one")

    report = _report(files, fetched=_fetched(refused=True))

    [failure] = report.failures
    assert failure.key == "refused 2.0.0"
    assert failure.text.endswith("Nothing changes for servers that get pre-releases.")
    files.version("2.2.0", reading=PASSED)
    assert is_settled(_report(files), "refused 2.0.0")


def test_a_light_run_settles_a_pre_release_with_what_it_checked(files: Files) -> None:
    """A failure of a pre-release is settled by one the run took, not by one it did not check."""
    files.provider()
    files.version("1.0.0")
    files.version("1.1.0", channels={"nightly": False}, prerelease=True)
    files.version("1.2.0", channels={"nightly": True}, prerelease=True)

    def light(*versions: str) -> ProviderReport:
        taken = [ProviderVersion(domain=DOMAIN, version=version) for version in versions]
        return _report(files, fetched=replace(_fetched(), light=True, taken=taken))

    assert not is_settled(light(), "check 1.1.0 nightly")
    assert is_settled(light("1.2.0"), "check 1.1.0 nightly")
    # nothing is tested of the newest ordinary version
    assert light("1.2.0").newest.tested == []


def test_the_issue_tells_what_closes_it_with_pre_releases(files: Files) -> None:
    """A pre-release that passes leaves the issue of an ordinary version open, and it says so."""
    files.provider()
    files.version("1.0.0", channels={})
    files.version("1.1.0", channels={}, prerelease=True)
    github = FakeGitHub()

    _night(files, github, ("nightly", _result("1.0.0", "load: broken")))
    assert _night(files, github, ("nightly", _result("1.1.0"))) is None

    [(_, created)] = github.created
    assert "once the newest release that is no pre-release passes the checks." in created["body"]


def test_an_issue_about_both_kinds_waits_for_both(files: Files) -> None:
    """Each failure is settled by the newest version of its kind, and the comment names both."""
    files.provider()
    files.version("1.0.0", channels={})
    files.version("1.1.0", channels={}, prerelease=True)
    github = FakeGitHub()
    failed = [("nightly", _result(version, "load: broken")) for version in ("1.0.0", "1.1.0")]
    _night(files, github, *failed)
    files.version("1.0.1")
    assert _night(files, github) is None
    files.version("1.1.1", prerelease=True)

    assert _night(files, github) == "#1: closed"

    [comment] = github.comments[REGISTRY, 1]
    assert comment["body"] == (
        "Versions 1.0.1 and 1.1.1 passed the checks, so this issue is closed."
    )


def test_a_light_run_settles_nothing_of_a_provider_it_did_not_check(files: Files) -> None:
    """
    A light run tests no channel for a provider without a version taken in it.

    So its issue stays open, where a full run with the same results counts beta as not tested and
    closes it.
    """
    files.provider()
    files.version("1.0.0", channels={"nightly": True, "beta": False})
    files.provider("other_music")
    files.version("2.0.0", "other_music", channels={})
    github = FakeGitHub()
    github.issue(
        REGISTRY,
        1,
        "<!-- release-check: sample_music; check 1.0.0 beta -->\n",
        labels=[{"name": LABEL}],
        user={"login": "github-actions[bot]"},
    )
    # the version the run took, whose check could not run on beta
    other = {"domain": "other_music"}
    results = [
        ChannelResults.from_dict(_results("beta", {**_unavailable("2.0.0"), **other})),
        ChannelResults.from_dict(_results("nightly", {**_result("2.0.0"), **other})),
    ]
    taken = [ProviderVersion(domain="other_music", version="2.0.0")]
    client = GitHub("a-token", github)

    def run(fetched: FetchReport) -> tuple[dict[str, ProviderReport], str | None]:
        reports = build_reports(load_registry(files.root), fetched, results)
        by_domain = {report.domain: report for report in reports}
        issue = open_issues(client, REGISTRY).get(DOMAIN)
        assert not isinstance(issue, OSError)
        return by_domain, post_report(by_domain[DOMAIN], issue, client, REGISTRY)

    reports, done = run(replace(_fetched(), light=True, taken=taken))

    newest, newest_other = reports[DOMAIN].newest, reports["other_music"].newest
    assert (newest.tested, newest.passed, done) == ([], [], None)
    assert (newest_other.tested, newest_other.passed) == (["nightly"], ["nightly"])
    assert _issues(github)[0]["state"] == "open"
    assert run(replace(_fetched(), taken=taken))[1] == "#1: closed"


def test_a_light_run_that_took_a_backport_tests_no_channel(files: Files) -> None:
    """A backport a light run took is not the newest version, so the run settles nothing of it."""
    files.provider()
    files.version("2.0.0", channels={"nightly": True, "beta": False})
    files.version("1.5.0", channels={})
    taken = [ProviderVersion(domain=DOMAIN, version="1.5.0")]

    report = _report(
        files,
        ("beta", _unavailable("1.5.0")),
        ("nightly", _result("1.5.0")),
        fetched=replace(_fetched(), light=True, taken=taken),
    )

    newest = report.newest
    assert (newest.version, newest.tested, newest.passed) == ("2.0.0", [], [])
    assert not is_settled(report, "check 2.0.0 beta")


def test_a_light_run_tells_what_it_refused_or_read(files: Files) -> None:
    """Of a provider without a version taken in it, a refusal and a hold of the run are told."""
    files.provider()
    files.version("1.0.0")
    _refuse(files, "2.0.0", "unknown key 'x'")

    report = _report(
        files, fetched=replace(_fetched(refused=True), light=True), readings=[_reading("1.0.0")]
    )

    assert [failure.key for failure in report.failures] == ["refused 2.0.0", "hold 1.0.0"]
    assert (report.newest.tested, report.newest.passed) == ([], [])


def test_the_report_leaves_out_what_is_settled(files: Files) -> None:
    """A failure of an older version on a channel where the newest passes needs nobody."""
    files.provider()
    files.version("1.0.0", channels={})
    files.version("1.1.0", channels={"nightly": True})

    report = _report(files, ("nightly", _result("1.0.0", "load: x")))

    assert report.failures == []


def test_a_first_failure_opens_one_issue(files: Files) -> None:
    """The first failure opens one labelled issue on the registry that mentions the maintainers."""
    files.provider()
    files.version("1.0.0", channels={})
    github = FakeGitHub()

    done = _night(files, github, ("nightly", _result("1.0.0", "load: broken")))

    [(repository, created)] = github.created
    assert (repository, done) == (REGISTRY, f"https://github.com/{REGISTRY}/issues/1")
    assert created["title"] == "Sample music (sample_music): release checks failed"
    assert created["labels"] == [LABEL]
    body = created["body"]
    assert body.startswith("<!-- release-check: sample_music; check 1.0.0 nightly -->\n")
    assert "### Version 1.0.0 does not pass the checks on the nightly channel" in body
    assert "```\nload: broken\n```" in body
    assert "#releasing-updates" in body
    assert "closes by itself" in body
    assert _mentions(body) == ["someone"]
    # the same failure the next night is told no more
    assert _night(files, github, ("nightly", _result("1.0.0", "load: broken"))) is None
    assert len(github.created) == 1
    assert github.comments.get((REGISTRY, 1), []) == []


def test_a_new_issue_mentions_at_most_ten(files: Files) -> None:
    """The owner and the code owners of the newest version that passed: at most ten of them."""
    owners = [f"@owner-{number}" for number in range(10)]
    files.provider()
    files.version(
        "1.0.0",
        channels={"beta": True},
        manifest={**manifest(requirements=["some-package==1.0"]), "codeowners": owners},
        reading=PASSED,
    )
    github = FakeGitHub()

    _night(files, github, ("nightly", _result("1.0.0", "load: broken")))

    [(_, created)] = github.created
    assert _mentions(created["body"]) == ["someone", *(f"owner-{n}" for n in range(9))]


def test_a_new_failure_while_open_is_a_comment(files: Files) -> None:
    """Another failure while the issue is open is one comment, without mentions, told once."""
    files.provider()
    files.version("1.0.0", channels={})
    github = FakeGitHub()
    _night(files, github, ("nightly", _result("1.0.0", "load: broken")))
    files.version("1.0.0", channels={"nightly": False})
    files.version("1.1.0", channels={})

    done = _night(files, github, ("beta", _result("1.1.0", "load: other")))
    again = _night(files, github, ("beta", _result("1.1.0", "load: other")))

    assert (done, again) == ("#1: 1 new failure(s)", None)
    assert len(github.created) == 1
    [comment] = github.comments[REGISTRY, 1]
    assert comment["body"].startswith("<!-- release-check: sample_music; check 1.1.0 beta -->\n")
    assert "### Version 1.1.0 does not pass the checks on the beta channel" in comment["body"]
    assert _mentions(comment["body"]) == []


def test_a_passing_release_closes_the_issue(files: Files) -> None:
    """When the newest version passed where the issue says it failed, it is closed, once."""
    files.provider()
    files.version("1.0.0", channels={})
    github = FakeGitHub()
    _night(files, github, ("nightly", _result("1.0.0", "load: broken")))
    files.version("1.0.0", channels={"nightly": False})
    files.version("1.1.0", channels={})

    done = _night(files, github, ("nightly", _result("1.1.0")))

    assert done == "#1: closed"
    [issue] = _issues(github)
    assert (issue["state"], issue["state_reason"]) == ("closed", "completed")
    [comment] = github.comments[REGISTRY, 1]
    assert comment["body"] == "Version 1.1.0 passed the checks, so this issue is closed."
    # a failure after that opens a new issue
    files.version("1.1.0", channels={"nightly": True})
    files.version("1.2.0", channels={})
    assert _night(files, github, ("nightly", _result("1.2.0", "load: again"))) == (
        f"https://github.com/{REGISTRY}/issues/2"
    )
    assert [issue["state"] for issue in _issues(github)] == ["closed", "open"]


def test_an_issue_stays_open_until_every_channel_passes(files: Files) -> None:
    """A newest version that passes on one channel of the issue only leaves it open."""
    files.provider()
    files.version("1.0.0", channels={})
    github = FakeGitHub()
    _night(files, github, ("nightly", _result("1.0.0", "load: x")), ("beta", _result("1.0.0", "y")))
    files.version("1.0.0", channels={"nightly": False, "beta": False})
    files.version("1.1.0", channels={"nightly": True})

    assert _night(files, github, ("beta", _result("1.1.0", "y"))) == "#1: 1 new failure(s)"
    files.version("1.1.0", channels={"nightly": True, "beta": False})
    assert _night(files, github) is None
    assert _issues(github)[0]["state"] == "open"


def test_a_key_written_by_someone_else_does_not_count(files: Files) -> None:
    """Only the issue and comments of the pipeline's account count, and only their first line."""
    files.provider()
    files.version("1.0.0", channels={})
    github = FakeGitHub()
    marker = "<!-- release-check: sample_music; check 1.0.0 nightly; check 1.0.0 beta -->"
    # an issue of a stranger with the label, and one of the pipeline that quotes a marker
    github.issue(REGISTRY, 1, f"{marker}\n", labels=[{"name": LABEL}])
    github.issue(
        REGISTRY,
        2,
        "<!-- release-check: sample_music; refused 0.1.0 -->\n```\n" + marker + "\n```\n",
        labels=[{"name": LABEL}],
        user={"login": "github-actions[bot]"},
    )
    github.comments[REGISTRY, 2] = [{"id": 7, "user": {"login": "a-stranger"}, "body": marker}]

    done = _night(files, github, ("nightly", _result("1.0.0", "load: x")))

    assert done == "#2: 1 new failure(s)"
    assert github.created == []


def test_text_of_a_provider_mentions_nobody(files: Files) -> None:
    """A mention in a manifest name, a reason or an output stays code and leaves the title."""
    evil = {**manifest(DOMAIN, ["some-package==1.0"]), "name": "@evil `` @evil", "codeowners": [
        "@someone", "@another"]}  # fmt: skip
    files.provider()
    files.version("1.0.0", channels={}, manifest=evil)
    _refuse(files, "2.0.0", "@evil ```` @evil\n@evil")
    github = FakeGitHub()

    _night(
        files,
        github,
        ("nightly", _result("1.0.0", "load: @evil", output="````\n@evil\n`` @evil")),
        refused=True,
    )

    [(_, created)] = github.created
    assert created["title"] == "sample_music: release checks failed"
    # the owner alone: no version passed, so the code owners of a manifest do not count
    assert _mentions(created["body"]) == ["someone"]
    # the reason of the refusal (3), of the check (1) and the output (2), all as code
    assert created["body"].count("@evil") == 6


def test_the_output_in_a_post_fits_github(files: Files) -> None:
    """GitHub takes 65536 characters in an issue: the failures share the end of their output."""
    files.provider()
    files.version("1.0.0", channels={})
    output = "start" + "x" * 60_000 + "load: the end"
    github = FakeGitHub()

    _night(
        files,
        github,
        ("nightly", _result("1.0.0", "load: x", output=output)),
        ("beta", _result("1.0.0", "load: x", output=output)),
    )

    [(_, created)] = github.created
    assert len(created["body"]) < 45_000
    assert created["body"].count("load: the end\n") == 2
    assert "start" not in created["body"]


@pytest.mark.parametrize(
    "output",
    ["`" * 40_000, "~" * 60_000, "\U0001f600" * 40_000],
    ids=["backticks", "tildes", "astral"],
)
@pytest.mark.parametrize("open_issue", [False, True], ids=["issue", "comment"])
def test_a_post_fits_github_whatever_the_output(
    files: Files,
    output: str,
    open_issue: bool,
) -> None:
    """The whole text of an issue or comment stays within 65536 characters, fences and all."""
    files.provider()
    files.version("1.0.0", channels={})
    github = FakeGitHub()
    if open_issue:
        github.issue(
            REGISTRY,
            1,
            "<!-- release-check: sample_music; refused 0.1.0 -->\n",
            labels=[{"name": LABEL}],
            user={"login": "github-actions[bot]"},
        )

    _night(files, github, ("nightly", _result("1.0.0", "load: x", output=output + "end")))

    if open_issue:
        [comment] = github.comments[REGISTRY, 1]
        body = comment["body"]
    else:
        [(_, created)] = github.created
        body = created["body"]
    assert len(body.encode("utf-16-le")) // 2 <= 65_536
    assert body.startswith("<!-- release-check: sample_music; check 1.0.0 nightly -->\n")
    found = re.search(r"Output, shortened to its last (\d+) characters", body)
    assert found is not None
    shown = (output + "end")[-int(found[1]) :]
    assert shown.endswith("end")
    assert code_block(shown) in body


def test_the_largest_comments_are_read() -> None:
    """A full page of comments of 65536 characters, each escaped in JSON, fits an answer."""
    github = FakeGitHub()
    body = "\x01" * 65_536
    github.comments[REGISTRY, 1] = [
        {"id": number, "user": {"login": "github-actions[bot]"}, "body": body}
        for number in range(100)
    ]

    comments = GitHub("a-token", github).comments(REGISTRY, 1)

    assert len(comments) == 100


def test_a_provider_whose_issue_cannot_be_read_is_skipped(
    files: Files, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The others are still reported, the skipped one gets no second issue, and the run fails."""
    github = FakeGitHub()
    for domain in ("other_music", DOMAIN, "third_music"):
        files.provider(domain)
        files.version("1.0.0", domain=domain, channels={})
    results = [
        ChannelResults.from_dict(
            _results(
                "nightly",
                *({**_result("1.0.0", "x"), "domain": d} for d in ("other_music", "third_music")),
                _result("1.0.0", "x"),
            )
        )
    ]
    for report in build_reports(load_registry(files.root), _fetched(), results):
        files.write(f"work/issues/{report.domain}.json", report.to_dict())
    # the comments of the open issue of sample_music cannot be read
    github.issue(
        REGISTRY,
        1,
        "<!-- release-check: sample_music; refused 0.1.0 -->\n",
        labels=[{"name": LABEL}],
        user={"login": "github-actions[bot]"},
    )
    comments = f"https://api.github.com/repos/{REGISTRY}/issues/1/comments?per_page={COMMENTS_PER_PAGE}&page=1"
    github.broken[comments] = OSError("too large")
    monkeypatch.setenv("GITHUB_TOKEN", "a-token")
    monkeypatch.setattr("registry.cli.GitHub", lambda token: GitHub(token, github))

    assert _run(files, "post-issues", "--repository", REGISTRY) == 1

    assert [data["title"] for _, data in github.created] == [
        "Sample music (other_music): release checks failed",
        "Sample music (third_music): release checks failed",
    ]
    assert "warning: sample_music: skipped, its issue cannot be read" in capsys.readouterr().err


def test_report_writes_the_reports(files: Files) -> None:
    """The report command writes the report of each provider, only from results of the plan."""
    files.provider()
    files.version("1.0.0", channels={})
    _plan(files, {"nightly": ["1.0.0"]})
    _write_result(files, "nightly", _result("1.0.0", "load: x"))
    # a result the plan does not name is not reported
    _write_result(files, "nightly", _result("1.0.0", "load: forged"), name="other.json")
    files.write("work/fetch.json", _fetched().to_dict())

    assert _run(files, "report", str(files.root / "results")) == 0

    [path] = (files.root / "work" / "issues").glob("*.json")
    report = load_model(path, ProviderReport)
    assert path.name == f"{DOMAIN}.json"
    assert [failure.text.count("load: x") for failure in report.failures] == [1]


def test_a_hold_tells_the_maintainers_what_the_reading_found(files: Files) -> None:
    """The issue names the version, the rule in plain words, the file and line, and the texts."""
    files.provider()
    files.version("1.0.0", reading={"verdict": "pass", "read": READ})
    files.version("1.1.0")
    github = FakeGitHub()

    done = _night(files, github, readings=[_reading("1.1.0", base="1.0.0")])

    [(_, created)] = github.created
    body = created["body"]
    assert done == f"https://github.com/{REGISTRY}/issues/1"
    assert body.startswith("<!-- release-check: sample_music; hold 1.1.0 -->\n")
    assert "### Version 1.1.0 may cross a line of the catalog rules\n" in body
    assert f"version 1.1.0 (commit `{COMMIT}`, its change since version 1.0.0) found" in body
    assert f"- In {code_span('api.py')}, line 5, it may {RULES[Rule.HARMS_USER]}:\n\n" in body
    assert code_block(FINDING["explanation"], "  ") in body
    assert f"in the words of the reading:\n\n{code_block(SUMMARY)}" in body
    assert "harms_user" not in body
    assert "Until then, servers are not offered it and keep the version they have." in body
    assert "If a finding is wrong, say so in this issue." in body
    # a person of the team looks at a hold first
    assert "Publish a new release" not in body
    assert "Nothing for now: a person of the Music Assistant team reads the release" in body
    assert (
        "closes when the team accepts or blocks the release, or by itself once the newest release "
        "passes the checks and the reading." in body
    )
    # the rules of the catalog, not the safety of the code
    assert not any(word in body.lower() for word in ("security", "vulnerability", "vulnerable"))
    assert _mentions(body) == ["someone"]


def test_a_finding_on_a_file_the_reading_was_not_shown_names_no_file(files: Files) -> None:
    """The reading keeps a finding whose file it was not shown, and the issue names no file."""
    files.provider()
    files.version("1.0.0")
    github = FakeGitHub()
    finding = {**FINDING, "file": "", "line": None}

    _night(files, github, readings=[_reading("1.0.0", findings=[finding])])

    [(_, created)] = github.created
    assert f"- It may {RULES[Rule.HARMS_USER]}:\n\n" in created["body"]
    assert code_span("") not in created["body"]


def test_a_hold_without_a_finding_shows_what_the_reading_says(files: Files) -> None:
    """A hold that names no finding is the model's own; its summary is the clue for a person."""
    files.provider()
    files.version("1.0.0")
    github = FakeGitHub()

    _night(files, github, readings=[_reading("1.0.0", reason=NO_FINDING, findings=[])])

    [(_, created)] = github.created
    body = created["body"]
    assert "### Version 1.0.0 may cross a line of the catalog rules\n" in body
    assert "in full) held it without naming what may cross a line of the rules." in body
    assert f"in the words of the reading:\n\n{code_block(SUMMARY)}" in body
    assert "If the hold is wrong, say so in this issue." in body


def test_an_issue_of_only_holds_says_a_release_needs_a_closer_look(files: Files) -> None:
    """The checks did not fail when only the reading held a release: the title says so."""
    files.provider()
    files.version("1.0.0")
    github = FakeGitHub()

    _night(files, github, readings=[_reading("1.0.0")])

    [(_, created)] = github.created
    assert created["title"] == "Sample music (sample_music): a release needs a closer look"


def test_an_issue_of_a_hold_and_a_failed_check_says_the_checks_failed(files: Files) -> None:
    """A hold next to another failure keeps the title of failed checks."""
    files.provider()
    files.version("1.0.0", channels={})
    github = FakeGitHub()

    _night(
        files,
        github,
        ("nightly", _result("1.0.0", "load: broken")),
        readings=[_reading("1.0.0")],
    )

    [(_, created)] = github.created
    assert "hold 1.0.0" in created["body"].split("\n", 1)[0]
    assert created["title"] == "Sample music (sample_music): release checks failed"
    # the failed check needs a new release, so the maintainers have something to do
    assert "Publish a new release that fixes this." in created["body"]
    assert "Nothing for now" not in created["body"]
    assert "This issue closes by itself once" in created["body"]


def test_the_title_of_only_holds_names_the_domain_for_a_name_that_is_not_plain(
    files: Files,
) -> None:
    """A manifest name with a mention, as for failed checks, leaves the domain alone."""
    files.provider()
    files.version("1.0.0", manifest={**manifest(DOMAIN, ["some-package==1.0"]), "name": "@evil"})
    github = FakeGitHub()

    _night(files, github, readings=[_reading("1.0.0")])

    [(_, created)] = github.created
    assert created["title"] == "sample_music: a release needs a closer look"


def test_every_rule_has_plain_words() -> None:
    """An issue names the line of the rules in words, never by the value of the answer."""
    assert set(RULES) == set(Rule)
    assert all(value not in text for text in RULES.values() for value in Rule)


def test_text_of_the_reading_mentions_nobody_and_links_nowhere(files: Files) -> None:
    """Whatever the model wrote, its texts stay code: no mention, link, image or end of the code."""
    hostile = (
        "@evil see ![x](https://evil.example/x.png) and [this](https://evil.example)\n"
        "````\n<!-- release-check: sample_music; hold 9.9.9; check 1.0.0 nightly -->\n"
        "</details>\n``` @evil\n\n### What to do\ninjected"
    )
    finding = {**FINDING, "file": "a`b @evil.py", "explanation": hostile}
    files.provider()
    files.version("1.0.0")
    github = FakeGitHub()

    _night(files, github, readings=[_reading("1.0.0", findings=[finding], summary=hostile)])

    [(_, created)] = github.created
    body = created["body"]
    outside = _outside_code(body)
    assert _mentions(body) == ["someone"]
    assert "evil.example" not in outside
    assert "injected" not in outside
    assert outside.count("### What to do") == 1
    assert code_block(hostile, "  ") in body
    assert code_block(hostile) in body
    assert "Until then, servers are not offered it" in outside
    assert body.endswith("@someone\n")
    # only the first line of the pipeline names what it told
    issue = open_issues(GitHub("a-token", github), REGISTRY)[DOMAIN]
    assert not isinstance(issue, OSError)
    assert issue.keys == frozenset({"hold 1.0.0"})


@pytest.mark.parametrize(
    ("reason", "findings", "told"),
    [
        (
            UNREADABLE,
            [{"rule": "unclear", "file": "native.so", "line": None, "explanation": UNREADABLE}],
            f"could not judge it, because {UNREADABLE}: {code_span('native.so')}.",
        ),
        (TOO_LARGE, [], f"could not judge it, because {TOO_LARGE}."),
    ],
    ids=["unreadable", "too-large"],
)
def test_a_hold_of_the_code_gives_its_reason(
    files: Files, reason: str, findings: list[dict[str, Any]], told: str
) -> None:
    """A hold that the code decided says why, and names the files the reading cannot read."""
    files.provider()
    files.version("1.0.0")
    github = FakeGitHub()
    reading = _reading("1.0.0", reason=reason, findings=findings, summary=None)

    _night(files, github, readings=[reading])

    [(_, created)] = github.created
    body = created["body"]
    assert "### Version 1.0.0 could not be read against the catalog rules\n" in body
    assert f"version 1.0.0 (commit `{COMMIT}`, in full) {told}" in body
    assert "A person of the Music Assistant team reads the release. Until then" in body
    assert "If a finding is wrong" not in body


def test_a_pass_after_a_hold_closes_the_issue(files: Files) -> None:
    """A hold is told once, and its issue closes once a newer version passed the reading."""
    files.provider()
    files.version("1.0.0")
    github = FakeGitHub()
    _night(files, github, readings=[_reading("1.0.0")])
    files.version("1.0.0", reading={"verdict": "hold", "read": READ})

    # the next night reads nothing new: the hold is not told again, and the issue stays open
    assert _night(files, github) is None
    files.version("1.1.0")
    done = _night(files, github, readings=[_reading("1.1.0", "pass", base=None)])

    assert done == "#1: closed"
    [comment] = github.comments[REGISTRY, 1]
    assert comment["body"] == (
        "Version 1.1.0 passed the checks and the reading, so this issue is closed."
    )
    assert len(github.created) == 1


@pytest.mark.parametrize(
    ("kept", "told"),
    [
        ("cleared_versions", "The team accepted version 1.0.0"),
        ("blocked_versions", "The team blocked version 1.0.0"),
    ],
)
def test_a_hold_is_settled_once_the_team_clears_or_blocks_it(
    files: Files, kept: str, told: str
) -> None:
    """A cleared or blocked version is settled, also while the newest version passes no check."""
    files.provider()
    files.version("1.0.0", channels={})
    github = FakeGitHub()
    _night(files, github, readings=[_reading("1.0.0")])
    files.version("1.0.0", channels={}, reading={"verdict": "hold", "read": READ})
    assert _night(files, github) is None

    decided: dict[str, Any] = {kept: {"1.0.0": "https://github.com/a/b/issues/1"}}
    files.provider(**decided)
    done = _night(files, github)

    assert done == "#1: closed"
    [comment] = github.comments[REGISTRY, 1]
    assert comment["body"] == f"{told}, so this issue is closed."


def test_the_closing_comment_tells_what_settled_each_failure(files: Files) -> None:
    """A version that passed, and each version the team cleared or blocked, are named."""
    files.provider()
    files.version("1.0.0")
    files.version("1.1.0")
    files.version("1.2.0")
    github = FakeGitHub()
    holds = [_reading("1.0.0"), _reading("1.1.0"), _reading("1.2.0")]
    _night(files, github, readings=holds)
    for version in ("1.0.0", "1.1.0", "1.2.0"):
        files.version(version, reading={"verdict": "hold", "read": READ})
    issue = "https://github.com/a/b/issues/1"
    files.provider(cleared_versions={"1.0.0": issue}, blocked_versions={"1.1.0": "x"})
    files.version("1.3.0")

    done = _night(files, github, readings=[_reading("1.3.0", "pass", base="1.0.0")])

    assert done == "#1: closed"
    [comment] = github.comments[REGISTRY, 1]
    assert comment["body"] == (
        "Version 1.3.0 passed the checks and the reading, and the team accepted version 1.0.0, "
        "and the team blocked version 1.1.0, so this issue is closed."
    )


def test_a_hold_is_not_told_again_after_its_issue_was_closed(files: Files) -> None:
    """A later run does not tell a hold again, also when a person closed its issue."""
    files.provider()
    files.version("1.0.0")
    github = FakeGitHub()
    _night(files, github, readings=[_reading("1.0.0")])
    files.version("1.0.0", reading={"verdict": "hold", "read": READ})
    github.issue_answers[REGISTRY, 1]["state"] = "closed"

    assert _night(files, github) is None

    assert len(github.created) == 1


def test_a_hold_is_settled_by_a_pass_of_the_newest_version(files: Files) -> None:
    """A hold of an older version needs nobody when the newest passed the checks and the reading."""
    files.provider()
    files.version("1.0.0")
    files.version("1.1.0")

    report = _report(files, readings=[_reading("1.1.0", "pass"), _reading("1.0.0")])
    held = _report(files, readings=[_reading("1.1.0"), _reading("1.0.0")])

    assert (report.failures, report.newest.reading_passed) == ([], True)
    assert [failure.key for failure in held.failures] == ["hold 1.1.0", "hold 1.0.0"]
    assert not held.newest.reading_passed
    # a pass of the reading alone settles nothing while the newest version passes no check
    files.version("1.1.0", channels={}, reading={"verdict": "pass", "read": READ})
    assert not is_settled(_report(files), "hold 1.0.0")


def test_report_takes_the_readings_of_the_run(files: Files) -> None:
    """The report command reads the readings file of the read step from the work folder."""
    files.provider()
    files.version("1.0.0", channels={})
    _plan(files, {})
    files.write("work/fetch.json", _fetched().to_dict())
    files.write("work/readings.json", ReadingResults(results=[_reading("1.0.0")]).to_dict())

    assert _run(files, "report", str(files.root / "results")) == 0

    report = load_model(files.root / "work" / "issues" / f"{DOMAIN}.json", ProviderReport)
    assert [failure.key for failure in report.failures] == ["hold 1.0.0"]


def test_advice_goes_into_the_report(files: Files) -> None:
    """Advice of a reading in this run is told as it is, its texts as code, and is no failure."""
    files.provider()
    files.version("1.0.0", reading={"verdict": "pass", "read": READ})
    files.version("1.1.0")

    report = _report(files, readings=[_reading("1.1.0", "pass", base="1.0.0", advice=[ADVICE])])
    held = _report(files, readings=[_reading("1.1.0", base="1.0.0", advice=[ADVICE])])

    assert report.failures == []
    [advice] = report.advice
    assert (advice.key, advice.heading) == ("advice 1.1.0", "Advice on version 1.1.0")
    assert f"version 1.1.0 (commit `{COMMIT}`, its change since version 1.0.0) also" in advice.text
    assert f"- In {code_span('api.py')}, line 5:\n\n{code_block(ADVICE['explanation'], '  ')}" in (
        advice.text
    )
    assert "This advice does not hold the release, and nothing waits on it." in advice.text
    # advice of a version the reading held goes with the hold
    assert [failure.key for failure in held.failures] == ["hold 1.1.0"]
    assert [item.key for item in held.advice] == ["advice 1.1.0"]


def test_advice_on_a_file_the_reading_was_not_shown_names_no_file(files: Files) -> None:
    """The reading keeps advice whose file it was not shown, and the report names no file."""
    files.provider()
    files.version("1.0.0")

    report = _report(
        files, readings=[_reading("1.0.0", "pass", advice=[{**ADVICE, "file": "", "line": None}])]
    )

    [advice] = report.advice
    assert "- Elsewhere:\n\n" in advice.text
    assert code_span("") not in advice.text


def test_report_writes_the_advice_of_the_run(
    files: Files, capsys: pytest.CaptureFixture[str]
) -> None:
    """The report command takes the advice from the readings file, and logs its heading only."""
    files.provider()
    files.version("1.0.0")
    _plan(files, {})
    files.write("work/fetch.json", _fetched().to_dict())
    readings = ReadingResults(results=[_reading("1.0.0", "pass", advice=[ADVICE])])
    files.write("work/readings.json", readings.to_dict())

    assert _run(files, "report", str(files.root / "results")) == 0

    report = load_model(files.root / "work" / "issues" / f"{DOMAIN}.json", ProviderReport)
    assert [item.key for item in report.advice] == ["advice 1.0.0"]
    output = capsys.readouterr().out
    assert f"{DOMAIN}: Advice on version 1.0.0\n" in output
    assert ADVICE["explanation"] not in output


def test_advice_without_an_open_issue_opens_one_that_closes_at_once(files: Files) -> None:
    """Nothing waits on advice: its issue mentions the maintainers and is closed as completed."""
    files.provider()
    files.version("1.0.0")
    github = FakeGitHub()

    done = _night(files, github, readings=[_reading("1.0.0", "pass", advice=[ADVICE])])

    url = f"https://github.com/{REGISTRY}/issues/1"
    assert done == f"{url}: closed"
    [(_, created)] = github.created
    assert created["title"] == "Sample music (sample_music): advice on a release"
    assert created["labels"] == [LABEL]
    body = created["body"]
    assert body.startswith("<!-- release-check advice: sample_music; advice 1.0.0 -->\n")
    assert "### Advice on version 1.0.0\n" in body
    assert code_block(ADVICE["explanation"], "  ") in body
    assert "Nothing waits on it, so this issue is closed at once." in body
    assert _mentions(body) == ["someone"]
    [issue] = _issues(github)
    assert (issue["state"], issue["state_reason"]) == ("closed", "completed")
    assert github.comments.get((REGISTRY, 1), []) == []


def test_advice_while_an_issue_is_open_is_a_comment(files: Files) -> None:
    """Advice is added to the open issue without mentions, told once, and keeps it as it is."""
    files.provider()
    files.version("1.0.0", channels={})
    github = FakeGitHub()
    _night(files, github, ("nightly", _result("1.0.0", "load: broken")))
    files.version("1.0.0", channels={"nightly": False})
    files.version("1.1.0", channels={"nightly": False})
    readings = [_reading("1.1.0", "pass", advice=[ADVICE])]

    done = _night(files, github, readings=readings)
    again = _night(files, github, readings=readings)

    assert (done, again) == ("#1: advice", None)
    assert len(github.created) == 1
    [comment] = github.comments[REGISTRY, 1]
    assert comment["body"].startswith("<!-- release-check: sample_music; advice 1.1.0 -->\n")
    assert "### Advice on version 1.1.0\n" in comment["body"]
    assert _mentions(comment["body"]) == []
    assert _issues(github)[0]["state"] == "open"


def test_a_new_issue_tells_the_advice_with_the_failures(files: Files) -> None:
    """Advice of a run that opens an issue goes into it, after the failures, named on its line."""
    files.provider()
    files.version("1.0.0")
    github = FakeGitHub()

    _night(files, github, readings=[_reading("1.0.0", advice=[ADVICE])])

    [(_, created)] = github.created
    body = created["body"]
    assert created["title"] == "Sample music (sample_music): a release needs a closer look"
    assert body.startswith("<!-- release-check: sample_music; hold 1.0.0; advice 1.0.0 -->\n")
    assert (
        body.index("### Version 1.0.0 may cross a line")
        < body.index("### Advice on version 1.0.0")
        < body.index("### What to do")
    )
    issue = open_issues(GitHub("a-token", github), REGISTRY)[DOMAIN]
    assert not isinstance(issue, OSError)
    assert issue.keys == frozenset({"hold 1.0.0", "advice 1.0.0"})


def test_advice_keeps_no_issue_open(files: Files) -> None:
    """An issue whose failures are settled closes, with its new advice told first."""
    files.provider()
    files.version("1.0.0")
    github = FakeGitHub()
    _night(files, github, readings=[_reading("1.0.0", advice=[ADVICE])])
    files.version("1.0.0", reading={"verdict": "hold", "read": READ})
    files.version("1.1.0")

    done = _night(files, github, readings=[_reading("1.1.0", "pass", advice=[ADVICE])])

    assert done == "#1: advice, closed"
    advice, closing = github.comments[REGISTRY, 1]
    assert advice["body"].startswith("<!-- release-check: sample_music; advice 1.1.0 -->\n")
    assert closing["body"] == (
        "Version 1.1.0 passed the checks and the reading, so this issue is closed."
    )
    assert _issues(github)[0]["state"] == "closed"


def test_an_advice_issue_is_never_the_issue_of_a_provider(files: Files) -> None:
    """An advice issue left open counts for nothing: a failure opens an issue of its own."""
    files.provider()
    files.version("1.0.0", channels={})
    github = FakeGitHub()
    github.issue(
        REGISTRY,
        1,
        "<!-- release-check advice: sample_music; advice 1.0.0 -->\n",
        labels=[{"name": LABEL}],
        user={"login": "github-actions[bot]"},
    )
    client = GitHub("a-token", github)

    assert open_issues(client, REGISTRY) == {}
    assert open_channel_issues(client, REGISTRY) == {}
    assert open_unread_issue(client, REGISTRY) is None
    done = _night(files, github, ("nightly", _result("1.0.0", "load: broken")))

    assert done == f"https://github.com/{REGISTRY}/issues/2"
    assert github.comments.get((REGISTRY, 1), []) == []


def test_text_of_advice_mentions_nobody_and_links_nowhere(files: Files) -> None:
    """Whatever the model wrote as advice, it stays code."""
    hostile = (
        "@evil see [this](https://evil.example)\n````\n"
        "<!-- release-check: sample_music; check 1.0.0 nightly -->\n``` @evil\n### injected"
    )
    files.provider()
    files.version("1.0.0")
    github = FakeGitHub()
    advice = [{**ADVICE, "file": "a`b @evil.py", "explanation": hostile}]

    _night(files, github, readings=[_reading("1.0.0", "pass", advice=advice)])

    [(_, created)] = github.created
    body = created["body"]
    outside = _outside_code(body)
    assert _mentions(body) == ["someone"]
    assert "evil.example" not in outside
    assert "injected" not in outside
    assert describe_advice(_reading("1.0.0", "pass", advice=advice).reading) in body


def test_post_issues_goes_on_after_a_refusal(
    files: Files, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A provider whose issue GitHub refuses is reported, and the others are posted all the same."""
    github = FakeGitHub()
    files.provider()
    files.provider("other_music")
    files.version("1.0.0", channels={})
    files.version("1.0.0", domain="other_music", channels={})
    results = [
        ChannelResults.from_dict(
            _results(
                "nightly", _result("1.0.0", "x"), {**_result("1.0.0", "x"), "domain": "other_music"}
            )
        )
    ]
    for report in build_reports(load_registry(files.root), _fetched(), results):
        files.write(f"work/issues/{report.domain}.json", report.to_dict())
    # other_music has an open issue, on which GitHub refuses the comment
    github.issue(
        REGISTRY,
        1,
        "<!-- release-check: other_music; refused 0.1.0 -->\n",
        labels=[{"name": LABEL}],
        user={"login": "github-actions[bot]"},
    )
    github.broken[f"https://api.github.com/repos/{REGISTRY}/issues/1/comments"] = OSError("no")
    monkeypatch.setenv("GITHUB_TOKEN", "a-token")
    monkeypatch.setattr("registry.cli.GitHub", lambda token: GitHub(token, github))

    assert _run(files, "post-issues", "--repository", REGISTRY) == 1

    assert [data["title"] for _, data in github.created] == [
        "Sample music (sample_music): release checks failed"
    ]
    assert "warning: other_music: no" in capsys.readouterr().err
    assert all(r.get_header("Authorization") == "Bearer a-token" for r in github.requests)


def _channel_night(
    files: Files, github: FakeGitHub, *results: tuple[str, dict[str, Any]]
) -> str | None:
    """Run the report and the posting of one night for the one channel of the results."""
    files_results = [
        ChannelResults.from_dict(_results(channel, result)) for channel, result in results
    ]
    [report] = build_channel_reports(load_registry(files.root), files_results)
    client = GitHub("a-token", github)
    issue = open_channel_issues(client, REGISTRY).get(report.channel)
    return post_channel_report(report, issue, client, REGISTRY)


def test_a_check_that_could_not_run_fails_no_provider(files: Files) -> None:
    """The issue of a provider about a channel whose checks could not run closes, and none opens."""
    files.provider()
    files.version("1.0.0", channels={"nightly": True, "beta": False})
    github = FakeGitHub()
    github.issue(
        REGISTRY,
        1,
        "<!-- release-check: sample_music; check 1.0.0 beta -->\n",
        labels=[{"name": LABEL}],
        user={"login": "github-actions[bot]"},
    )
    results = (("beta", _unavailable("1.0.0")), ("nightly", _result("1.0.0")))

    report = _report(files, *results)
    done = _night(files, github, *results)

    assert report.failures == []
    assert (report.newest.tested, report.newest.passed) == (["nightly"], ["nightly"])
    assert done == "#1: closed"
    assert github.created == []
    [comment] = github.comments[REGISTRY, 1]
    assert comment["body"] == "Version 1.0.0 passed the checks, so this issue is closed."


def test_a_channel_whose_checks_cannot_run_has_one_issue(files: Files) -> None:
    """The maintainers get one issue per channel, kept up to date, closed once the checks run."""
    files.provider()
    files.version("1.0.0", channels={})
    github = FakeGitHub()
    # an issue of a stranger with the label and the first line of the pipeline does not count
    github.issue(REGISTRY, 1, "<!-- release-check channel: beta -->\n", labels=[{"name": LABEL}])

    opened = _channel_night(files, github, ("beta", _unavailable("1.0.0")))
    again = _channel_night(files, github, ("beta", _unavailable("1.0.0")))

    assert (opened, again) == (f"https://github.com/{REGISTRY}/issues/2", None)
    [(_, created)] = github.created
    assert created["title"] == "The release checks cannot run on the beta channel"
    assert created["labels"] == [LABEL]
    body = created["body"]
    assert body.startswith("<!-- release-check channel: beta -->\n")
    assert f"```\n{UNAVAILABLE}\n```" in body
    assert "ImportError: cannot import name 'x'" in body
    assert "closes by itself" in body
    assert _mentions(body) == []
    # another reason replaces the text of the issue
    other = _result("1.0.0", "load: other", unavailable=True)
    assert _channel_night(files, github, ("beta", other)) == "#2: updated"
    assert "```\nload: other\n```" in _issues(github)[1]["body"]
    # once the checks run, failed or not, the issue is closed, once
    assert _channel_night(files, github, ("beta", _result("1.0.0", "load: x"))) == "#2: closed"
    assert _channel_night(files, github, ("beta", _result("1.0.0", "load: x"))) is None
    assert [issue["state"] for issue in _issues(github)] == ["open", "closed"]
    [comment] = github.comments[REGISTRY, 2]
    assert comment["body"] == "The checks run on the beta channel again, so this issue is closed."
    assert len(github.created) == 1


def test_an_open_channel_issue_with_the_line_marker_is_updated(files: Files) -> None:
    """An open issue whose first line names the channel with "line" gets the new text, once."""
    files.provider()
    files.version("1.0.0", channels={})
    github = FakeGitHub()
    github.issue(
        REGISTRY,
        1,
        "<!-- release-check line: beta -->\nThe checks cannot run on the `beta` line.\n",
        user={"login": "github-actions[bot]"},
        labels=[{"name": LABEL}],
    )

    assert _channel_night(files, github, ("beta", _unavailable("1.0.0"))) == "#1: updated"
    assert _channel_night(files, github, ("beta", _unavailable("1.0.0"))) is None

    assert github.created == []
    [issue] = _issues(github)
    assert issue["body"].startswith("<!-- release-check channel: beta -->\n")
    assert "cannot check releases on the beta channel." in issue["body"]


def test_report_and_post_issues_for_a_channel_whose_checks_cannot_run(
    files: Files, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The report of each channel with results is written, and only the maintainers get an issue."""
    files.provider()
    files.version("1.0.0", channels={})
    _plan(files, {"beta": ["1.0.0"], "nightly": ["1.0.0"]})
    _write_result(files, "beta", _unavailable("1.0.0"))
    _write_result(files, "nightly", _result("1.0.0"))
    files.write("work/fetch.json", _fetched().to_dict())
    github = FakeGitHub()
    monkeypatch.setenv("GITHUB_TOKEN", "a-token")
    monkeypatch.setattr("registry.cli.GitHub", lambda token: GitHub(token, github))

    assert _run(files, "report", str(files.root / "results")) == 0
    assert _run(files, "post-issues", "--repository", REGISTRY) == 0

    channels = files.root / "work" / "issues" / "channels"
    assert sorted(path.name for path in channels.iterdir()) == ["beta.json", "nightly.json"]
    assert [data["title"] for _, data in github.created] == [
        "The release checks cannot run on the beta channel"
    ]


def test_versions_that_wait_for_their_reading_on_their_third_night(files: Files) -> None:
    """A version of a listed provider that would be offered once read, and why it was not."""
    now = datetime(2026, 11, 20, 6, 30, tzinfo=UTC)
    old, new = "2026-11-18T06:00:00Z", "2026-11-18T07:00:00Z"
    files.provider(blocked_versions={"1.7.0": "x"})
    files.version("1.0.0", released=old, reading=PASSED)
    # waits since before its third night, with the reason of this run
    files.version("1.1.0", released=old)
    # its third night is the next one
    files.version("1.2.0", released=new)
    # fails every check, so it would not be offered
    files.version("1.3.0", released=old, channels={"nightly": False})
    # read in this run
    files.version("1.4.0", released=old)
    # a hold waits for a person, not for the reading
    files.version("1.5.0", released=old, reading={"verdict": "hold", "read": READ})
    # not tried in this run
    files.version("1.6.0", released=old)
    files.version("1.7.0", released=old)
    files.provider("other_music", status="withdrawn", reason="No longer kept up")
    files.version("1.0.0", domain="other_music", released=old)
    readings = ReadingResults(
        results=[_reading("1.4.0", "pass", base="1.0.0")],
        unread=[UnreadVersion(domain=DOMAIN, version="1.1.0", reason="the API is unavailable")],
    )

    report = build_unread_report(load_registry(files.root), readings, now)

    assert report.versions == [
        UnreadVersion(domain=DOMAIN, version="1.1.0", reason="the API is unavailable"),
        UnreadVersion(domain=DOMAIN, version="1.6.0", reason=None),
    ]


def test_one_issue_while_versions_wait_for_their_reading() -> None:
    """The maintainers of the catalog get one issue, kept up to date, closed once none waits."""
    github = FakeGitHub()
    client = GitHub("a-token", github)
    # an issue of a stranger with the label and the first line of the pipeline does not count
    github.issue(REGISTRY, 1, "<!-- release-check unread -->\n", labels=[{"name": LABEL}])
    hostile = "`` @someone ```\ninjected"
    waiting = UnreadReport(
        versions=[
            UnreadVersion(domain=DOMAIN, version="1.1.0", reason=hostile),
            UnreadVersion(domain=DOMAIN, version="1.2.0"),
        ]
    )

    def night(report: UnreadReport) -> str | None:
        return post_unread_report(report, open_unread_issue(client, REGISTRY), client, REGISTRY)

    assert night(waiting) == f"https://github.com/{REGISTRY}/issues/2"
    assert night(waiting) is None
    [(_, created)] = github.created
    assert created["title"] == "Versions wait for their reading"
    assert created["labels"] == [LABEL]
    body = created["body"]
    assert body.startswith("<!-- release-check unread -->\n")
    assert f"- {code_span(DOMAIN)} 1.1.0: {code_span(hostile)}\n" in body
    assert f"- {code_span(DOMAIN)} 1.2.0: not tried in the last run, which reads at most" in body
    assert "injected" not in _outside_code(body)
    assert _mentions(body) == []
    # another reason replaces the text of the issue
    fewer = UnreadReport(versions=[UnreadVersion(domain=DOMAIN, version="1.2.0", reason="x")])
    assert night(fewer) == "#2: updated"
    assert "1.1.0" not in _issues(github)[1]["body"]
    # once none waits, the issue is closed, once
    assert night(UnreadReport(versions=[])) == "#2: closed"
    assert night(UnreadReport(versions=[])) is None
    [comment] = github.comments[REGISTRY, 2]
    assert comment["body"] == "No version waits for its reading any more, so this issue is closed."
    assert len(github.created) == 1


def test_the_issue_about_waiting_versions_lists_a_number_of_them() -> None:
    """Beyond MAX_UNREAD versions, the issue says how many more wait."""
    github = FakeGitHub()
    client = GitHub("a-token", github)
    versions = [UnreadVersion(domain=DOMAIN, version=f"1.{n}.0") for n in range(MAX_UNREAD + 2)]

    post_unread_report(UnreadReport(versions=versions), None, client, REGISTRY)

    [(_, created)] = github.created
    assert created["body"].count(f"- {code_span(DOMAIN)} 1.") == MAX_UNREAD
    assert "- And 2 more.\n" in created["body"]


def test_report_and_post_issues_for_versions_that_wait_for_their_reading(
    files: Files, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The report of the versions that wait is written, and the maintainers get an issue."""
    files.provider()
    files.version("1.0.0")
    _plan(files, {})
    files.write("work/fetch.json", _fetched().to_dict())
    github = FakeGitHub()
    monkeypatch.setenv("GITHUB_TOKEN", "a-token")
    monkeypatch.setattr("registry.cli.GitHub", lambda token: GitHub(token, github))

    assert _run(files, "report", str(files.root / "results")) == 0
    assert _run(files, "post-issues", "--repository", REGISTRY) == 0

    report = load_model(files.root / "work" / "issues" / "reading" / "unread.json", UnreadReport)
    assert report.versions == [UnreadVersion(domain=DOMAIN, version="1.0.0")]
    assert [data["title"] for _, data in github.created] == ["Versions wait for their reading"]
