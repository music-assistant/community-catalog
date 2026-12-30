"""Tests for the read step: which versions it reads, against what, and what it records."""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any

import anthropic
import httpx2
import pytest
from anthropic.types import MessageTokensCount

from registry import reading as reading_module
from registry.admission import proposal_marker
from registry.cli import main
from registry.content import read_archive
from registry.files import load_model
from registry.github import GitHub
from registry.models import (
    AdmissionReport,
    Finding,
    ProviderFile,
    Reading,
    ReadingAdvice,
    ReadingResults,
    ReleaseHost,
    ReleaseProfile,
    Verdict,
    VersionReading,
)
from registry.packages import RELEASE_URL, Packages
from registry.pipeline import (
    ADMISSION_READING,
    MAX_READINGS_PER_RUN,
    READINGS_FILE,
    PlannedReading,
    archive_path,
    versions_to_read,
)
from registry.read import MAX_REJECTED
from registry.reading import ADMISSION_SCHEMA
from registry.registry import load_registry
from tests.conftest import COMMIT, DOMAIN, FakeGitHub, provider_archive, provider_file
from tests.test_packages import CODE, NAME, FakePyPI
from tests.test_reading import (
    ADVICE,
    PASS,
    PROFILE,
    REQUEST_URL,
    FakeClient,
    FakeStream,
    FakeTokenService,
    _message,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from anthropic.types import Message

    from tests.conftest import Files

READ = "2026-11-02T03:00:00Z"
# the variables the read command takes from the environment of the workflow job
ENVIRONMENT = {
    "ACTIONS_ID_TOKEN_REQUEST_URL": REQUEST_URL,
    "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "request-token",
    "ANTHROPIC_ORGANIZATION_ID": "organization",
    "ANTHROPIC_FEDERATION_RULE_ID": "fdrl_rule",
    "ANTHROPIC_SERVICE_ACCOUNT_ID": "svac_account",
    "ANTHROPIC_WORKSPACE_ID": "wrkspc_workspace",
}
_REQUEST = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
# a hold on the one file of code of the provider
HOLD: dict[str, Any] = {
    "verdict": "hold",
    "findings": [
        {
            "rule": "harms_user",
            "file": "__init__.py",
            "line": 1,
            "explanation": "Sends the library to a host the description does not name.",
        }
    ],
    "advice": [],
    "summary": "Sets the version.",
}


class VersionClient:
    """A client of the API that answers the reading of each version as it is told."""

    def __init__(self, answers: Mapping[str, Message | Exception]) -> None:
        """
        Return a client with an answer per version.

        :param answers: The message to answer with, or the error to raise, by version.
        """
        self.answers = answers
        # the version and the base version of each request, in their order
        self.read: list[tuple[str, str | None]] = []
        self.messages = self

    def count_tokens(self, **_: Any) -> MessageTokensCount:
        """Count the tokens of a request, which are few."""
        return MessageTokensCount(input_tokens=1)

    def stream(self, **kwargs: Any) -> FakeStream:
        """Record the version a request reads, and stream its answer."""
        header = json.loads(kwargs["messages"][0]["content"].split("\n")[2])
        self.read.append((header["version"], header["base_version"]))
        return FakeStream(self.answers[header["version"]])


def _status_error(kind: type[anthropic.APIStatusError], status: int) -> anthropic.APIStatusError:
    """Return an error the API answers with."""
    return kind("error", response=httpx2.Response(status, request=_REQUEST), body=None)


def _version(
    files: Files,
    version: str,
    released: str = "2026-11-01T12:00:00Z",
    domain: str = DOMAIN,
    requirements: Sequence[str] = (),
    **changes: Any,
) -> None:
    """Write a version of a provider, the sample one by default, and its archive into the work."""
    archive = archive_path(files.root / "work", domain, version)
    archive.parent.mkdir(parents=True, exist_ok=True)
    code = f"VERSION = {version!r}\n".encode()
    archive.write_bytes(provider_archive(domain, code, requirements=list(requirements)))
    content = read_archive(archive, f"providers/{domain}")
    files.version(
        version,
        domain=domain,
        content_hash=content.content_hash,
        manifest=content.manifest,
        requirements=list(requirements),
        released=released,
        **changes,
    )


def _read(
    files: Files,
    monkeypatch: pytest.MonkeyPatch,
    client: VersionClient,
    environment: Mapping[str, str] = ENVIRONMENT,
) -> int:
    """Run the read command with a client of the API that answers as it is told."""
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(reading_module, "federated_client", lambda *_, **__: client)
    return main(["--root", str(files.root), "read"])


def _readings(files: Files) -> dict[str, str | None]:
    """Return the verdict of each version of the sample provider; None for one not read."""
    versions = load_registry(files.root).providers[DOMAIN].versions
    return {
        version: file.reading.verdict.value if file.reading else None
        for version, file in sorted(versions.items())
    }


def test_read_records_each_verdict_oldest_first(
    files: Files, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Each new version is read against the last accepted one; the report gets what it found."""
    files.provider()
    _version(files, "1.0.0", reading={"verdict": "pass", "read": READ})
    _version(files, "1.1.0", "2026-11-03T12:00:00Z")
    _version(files, "1.2.0", "2026-11-04T12:00:00Z")
    client = VersionClient({"1.1.0": _message(PASS), "1.2.0": _message(HOLD)})

    assert _read(files, monkeypatch, client) == 0

    # the base is taken when a version's turn comes: one that passed in the run is one
    assert client.read == [("1.1.0", "1.0.0"), ("1.2.0", "1.1.0")]
    versions = load_registry(files.root).providers[DOMAIN].versions
    assert {v: (f.reading.verdict, f.reading.base) for v, f in versions.items() if f.reading} == {
        "1.0.0": (Verdict.PASS, None),
        "1.1.0": (Verdict.PASS, "1.0.0"),
        "1.2.0": (Verdict.HOLD, "1.1.0"),
    }
    results = load_model(files.root / "work" / READINGS_FILE, ReadingResults).results
    assert [(r.version, r.base, r.reading.verdict) for r in results] == [
        ("1.1.0", "1.0.0", Verdict.PASS),
        ("1.2.0", "1.1.0", Verdict.HOLD),
    ]
    assert results[1].reading.findings[0].explanation == HOLD["findings"][0]["explanation"]
    assert results[1].reading.summary == HOLD["summary"]
    output = capsys.readouterr()
    # the log has counts and tokens, nothing of what the reading says
    assert f"{DOMAIN} 1.2.0: 1 input, 1 output tokens\n" in output.out
    assert output.out.endswith(
        "1 passed, 1 held, 0 left for another night; 2 input, 2 output tokens\n"
    )
    assert HOLD["summary"] not in output.out + output.err
    assert main(["--root", str(files.root), "validate"]) == 0


def test_advice_goes_into_the_readings_and_not_into_the_version_file(
    files: Files, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A pass with advice is a pass; the report gets the advice, the version file and log do not."""
    files.provider()
    _version(files, "1.0.0")
    client = VersionClient({"1.0.0": _message({**PASS, "advice": [ADVICE]})})

    assert _read(files, monkeypatch, client) == 0

    assert _readings(files) == {"1.0.0": "pass"}
    file = files.root / "providers" / DOMAIN / "versions" / "1.0.0.json"
    assert set(json.loads(file.read_bytes())["reading"]) == {"verdict", "read", "base"}
    [result] = load_model(files.root / "work" / READINGS_FILE, ReadingResults).results
    # the provider has no api.py, so the advice keeps no file or line
    assert result.reading.advice == [ReadingAdvice("", None, ADVICE["explanation"])]
    output = capsys.readouterr()
    assert output.out.endswith(
        "1 passed, 0 held, 0 left for another night; 1 input, 1 output tokens\n"
    )
    assert ADVICE["explanation"] not in output.out + output.err


def test_at_most_a_number_of_versions_a_run(files: Files, monkeypatch: pytest.MonkeyPatch) -> None:
    """The oldest versions of a provider are read first; the others wait for the next night."""
    files.provider()
    count = MAX_READINGS_PER_RUN + 1
    for number in range(count):
        _version(files, f"1.0.{number}", f"2026-11-{number + 1:02d}T12:00:00Z")
    client = VersionClient({f"1.0.{number}": _message(PASS) for number in range(count)})

    assert _read(files, monkeypatch, client) == 0

    assert [version for version, _ in client.read] == [
        f"1.0.{number}" for number in range(count - 1)
    ]
    assert client.read[1] == ("1.0.1", "1.0.0")
    assert _readings(files)[f"1.0.{count - 1}"] is None


def test_what_is_not_read(files: Files, monkeypatch: pytest.MonkeyPatch) -> None:
    """Read, cleared, blocked and failed versions, and blocked providers, are not read."""
    issue = "https://github.com/music-assistant/community-catalog/issues/31"
    files.provider(
        cleared_versions={"1.1.0": issue}, blocked_versions={"1.2.0": "Sends the library away"}
    )
    _version(files, "1.0.0", reading={"verdict": "hold", "read": READ})
    _version(files, "1.1.0")
    _version(files, "1.2.0")
    _version(files, "1.3.0", channels={"nightly": False, "beta": False})
    # not checked yet: it may pass
    _version(files, "1.4.0", channels={})
    files.provider("other_music", status="blocked", reason="Sends the library away")
    files.version("1.0.0", domain="other_music")
    client = VersionClient({"1.4.0": _message(PASS)})

    assert _read(files, monkeypatch, client) == 0

    # read against the cleared version
    assert client.read == [("1.4.0", "1.1.0")]
    assert _readings(files) == {
        "1.0.0": "hold",
        "1.1.0": None,
        "1.2.0": None,
        "1.3.0": None,
        "1.4.0": "pass",
    }


def test_the_base_is_the_highest_lower_version_accepted(files: Files) -> None:
    """A pass of the reading or a clearance makes a base; a hold or a block does not."""
    issue = "https://github.com/music-assistant/community-catalog/issues/31"
    files.provider(
        cleared_versions={"1.1.0": issue}, blocked_versions={"1.2.0": "Sends the library away"}
    )
    files.version("1.0.0", reading={"verdict": "pass", "read": READ})
    files.version("1.1.0")
    files.version("1.2.0", reading={"verdict": "pass", "read": READ})
    files.version("1.3.0", reading={"verdict": "hold", "read": READ})
    files.version("1.4.0", released="2026-11-05T12:00:00Z")
    files.provider("other_music")
    files.version("0.1.0", domain="other_music", released="2026-11-04T12:00:00Z")
    files.version("0.2.0", domain="other_music", reading={"verdict": "hold", "read": READ})

    assert versions_to_read(load_registry(files.root)) == [
        PlannedReading(DOMAIN, "1.4.0", "1.1.0"),
        PlannedReading("other_music", "0.1.0", None),
    ]


def test_a_pass_whose_base_is_no_longer_accepted_is_read_again(
    files: Files, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A version read against a base that was blocked since is read again, against its base now."""
    files.provider(blocked_versions={"1.1.0": "Sends the library away"})
    _version(files, "1.0.0", reading={"verdict": "pass", "read": READ})
    _version(files, "1.1.0", reading={"verdict": "pass", "read": READ, "base": "1.0.0"})
    _version(files, "1.2.0", reading={"verdict": "pass", "read": READ, "base": "1.1.0"})
    # a hold waits for a person, whatever its base
    _version(files, "1.3.0", reading={"verdict": "hold", "read": READ, "base": "1.2.0"})
    client = VersionClient({"1.2.0": _message(HOLD)})

    assert _read(files, monkeypatch, client) == 0

    assert client.read == [("1.2.0", "1.0.0")]
    versions = load_registry(files.root).providers[DOMAIN].versions
    assert {v: (f.reading.verdict, f.reading.base) for v, f in versions.items() if f.reading} == {
        "1.0.0": (Verdict.PASS, None),
        "1.1.0": (Verdict.PASS, "1.0.0"),
        "1.2.0": (Verdict.HOLD, "1.0.0"),
        "1.3.0": (Verdict.HOLD, "1.2.0"),
    }


def test_a_version_accepted_again_in_the_run_is_not_read(
    files: Files, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pass in the run that makes the base of a later version accepted again spares its read."""
    files.provider(blocked_versions={"1.1.0": "Sends the library away"})
    _version(files, "1.0.0", reading={"verdict": "pass", "read": READ})
    _version(files, "1.1.0", reading={"verdict": "pass", "read": READ, "base": "1.0.0"})
    _version(files, "1.2.0", reading={"verdict": "pass", "read": READ, "base": "1.1.0"})
    _version(files, "1.3.0", reading={"verdict": "pass", "read": READ, "base": "1.2.0"})
    client = VersionClient({"1.2.0": _message(PASS)})

    assert _read(files, monkeypatch, client) == 0

    assert client.read == [("1.2.0", "1.0.0")]
    provider = load_registry(files.root).providers[DOMAIN]
    assert provider.versions["1.3.0"].reading == VersionReading(Verdict.PASS, READ, "1.2.0")
    assert provider.accepted() == {"1.0.0", "1.2.0", "1.3.0"}


def test_providers_take_turns_with_their_oldest_version(files: Files) -> None:
    """The provider with the most recent release starts, then each reads one version in turn."""
    files.provider()
    files.version("1.0.0", released="2026-11-01T12:00:00Z")
    files.version("1.1.0", released="2026-11-02T12:00:00Z")
    files.version("1.2.0", released="2026-11-06T12:00:00Z")
    files.provider("other_music")
    files.version("0.1.0", domain="other_music", released="2026-11-05T12:00:00Z")

    planned = versions_to_read(load_registry(files.root))

    assert [(reading.domain, reading.version) for reading in planned] == [
        (DOMAIN, "1.0.0"),
        ("other_music", "0.1.0"),
        (DOMAIN, "1.1.0"),
        (DOMAIN, "1.2.0"),
    ]


def test_a_request_the_api_refuses_leaves_its_provider_for_another_night(
    files: Files, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A 400 leaves that version and the later ones of its provider unread; others are read."""
    files.provider()
    _version(files, "1.0.0", "2026-11-02T12:00:00Z")
    _version(files, "1.1.0", "2026-11-03T12:00:00Z")
    files.provider("other_music")
    _version(files, "0.1.0", "2026-11-01T12:00:00Z", domain="other_music")
    error = _status_error(anthropic.BadRequestError, 400)
    client = VersionClient({"1.0.0": error, "1.1.0": _message(PASS), "0.1.0": _message(PASS)})

    assert _read(files, monkeypatch, client) == 0

    assert client.read == [("1.0.0", None), ("0.1.0", None)]
    assert _readings(files) == {"1.0.0": None, "1.1.0": None}
    output = capsys.readouterr()
    assert f"warning: {DOMAIN} 1.0.0: not read: the API refused the request with 400" in output.err
    assert f"warning: {DOMAIN} 1.1.0: not read: the API refused an earlier version of it" in (
        output.err
    )
    assert output.out.endswith(
        "1 passed, 0 held, 2 left for another night; 1 input, 1 output tokens\n"
    )


def test_requests_refused_for_three_providers_stop_the_reading(
    files: Files, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A 400 for MAX_REJECTED providers in one run says the request of the reading is wrong."""
    error = _status_error(anthropic.BadRequestError, 400)
    for number, domain in enumerate((DOMAIN, "other_music", "third_music"), 1):
        files.provider(domain)
        _version(files, f"{number}.0.0", domain=domain)
    client = VersionClient({"1.0.0": error, "2.0.0": error, "3.0.0": error})

    assert _read(files, monkeypatch, client) == 1

    assert len(client.read) == MAX_REJECTED
    assert capsys.readouterr().err.endswith(
        f"error: the reading cannot run: the API refused the requests of {MAX_REJECTED} "
        "providers in this run\n"
    )


@pytest.mark.parametrize(
    "error",
    [
        anthropic.WorkloadIdentityError("Token exchange failed (HTTP 401)", status_code=401),
        _status_error(anthropic.AuthenticationError, 401),
        _status_error(anthropic.PaymentRequiredError, 402),
        _status_error(anthropic.PermissionDeniedError, 403),
        _status_error(anthropic.NotFoundError, 404),
    ],
    ids=["exchange", "401", "402", "403", "404"],
)
def test_a_fault_fails_the_command_and_records_nothing_for_its_version(
    files: Files,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    error: Exception,
) -> None:
    """A failed exchange or a refused request fails loudly; what was read before is recorded."""
    files.provider()
    _version(files, "1.0.0", "2026-11-01T12:00:00Z")
    _version(files, "1.1.0", "2026-11-02T12:00:00Z")
    _version(files, "1.2.0", "2026-11-03T12:00:00Z")
    client = VersionClient({"1.0.0": _message(PASS), "1.1.0": error, "1.2.0": _message(PASS)})

    assert _read(files, monkeypatch, client) == 1

    assert [version for version, _ in client.read] == ["1.0.0", "1.1.0"]
    assert _readings(files) == {"1.0.0": "pass", "1.1.0": None, "1.2.0": None}
    results = load_model(files.root / "work" / READINGS_FILE, ReadingResults).results
    assert [result.version for result in results] == ["1.0.0"]
    assert capsys.readouterr().err.startswith("error: the reading cannot run: ")
    assert main(["--root", str(files.root), "validate"]) == 0


@pytest.mark.parametrize(
    "answer",
    [
        anthropic.APIConnectionError(request=_REQUEST),
        anthropic.APITimeoutError(request=_REQUEST),
        _status_error(anthropic.RateLimitError, 429),
        _status_error(anthropic.InternalServerError, 500),
        _message("not JSON"),
        _message(PASS, "pause_turn"),
    ],
    ids=["connection", "timeout", "429", "500", "malformed-answer", "unfinished-answer"],
)
def test_a_failure_of_the_api_or_an_invalid_answer_leaves_the_version_for_another_night(
    files: Files,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    answer: Message | Exception,
) -> None:
    """The version stays without a verdict, and the next one is read all the same."""
    files.provider()
    _version(files, "1.0.0", "2026-11-01T12:00:00Z")
    _version(files, "1.1.0", "2026-11-02T12:00:00Z")
    client = VersionClient({"1.1.0": answer, "1.0.0": _message(HOLD)})

    assert _read(files, monkeypatch, client) == 0

    assert _readings(files) == {"1.0.0": "hold", "1.1.0": None}
    output = capsys.readouterr()
    assert "0 passed, 1 held, 1 left for another night; " in output.out
    assert f"warning: {DOMAIN} 1.1.0: not read: " in output.err


def test_a_version_without_its_archives_waits(
    files: Files, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Without the archive of a version or its base, or with another content, it is not read."""
    files.provider()
    _version(files, "1.0.0", "2026-11-01T12:00:00Z", reading={"verdict": "pass", "read": READ})
    _version(files, "1.1.0", "2026-11-02T12:00:00Z")
    _version(files, "1.2.0", "2026-11-03T12:00:00Z")
    _version(files, "1.3.0", "2026-11-04T12:00:00Z")
    work = files.root / "work"
    archive_path(work, DOMAIN, "1.0.0").unlink()
    archive_path(work, DOMAIN, "1.3.0").write_bytes(provider_archive(code=b"OTHER = 1\n"))

    assert _read(files, monkeypatch, VersionClient({})) == 0

    assert _readings(files) == {"1.0.0": "pass", "1.1.0": None, "1.2.0": None, "1.3.0": None}
    err = capsys.readouterr().err
    assert f"{DOMAIN} 1.2.0: not read: the archive of 1.0.0 is not in the work folder" in err
    assert f"{DOMAIN} 1.3.0: not read: the archive of 1.3.0 does not hold the content" in err
    readings = load_model(work / READINGS_FILE, ReadingResults)
    assert readings.results == []
    assert [(entry.version, entry.reason) for entry in readings.unread] == [
        ("1.1.0", "the archive of 1.0.0 is not in the work folder"),
        ("1.2.0", "the archive of 1.0.0 is not in the work folder"),
        ("1.3.0", "the archive of 1.3.0 does not hold the content of its version file"),
    ]


def test_a_version_whose_package_cannot_be_fetched_waits(
    files: Files, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Its reading is left for another night, and the others are read all the same."""
    files.provider()
    _version(files, "1.0.0", "2026-11-01T12:00:00Z", requirements=[f"{NAME}==1.0"])
    _version(files, "1.1.0", "2026-11-02T12:00:00Z", requirements=[f"{NAME}==2.0"])
    _version(files, "1.2.0", "2026-11-03T12:00:00Z")
    pypi = FakePyPI()
    pypi.release("1.0", CODE)
    url = RELEASE_URL.format(name=NAME, version="2.0")
    pypi.answers[url] = (503, b"")
    monkeypatch.setattr("registry.cli.Packages", lambda: Packages(pypi))
    client = VersionClient({"1.0.0": _message(PASS), "1.2.0": _message(PASS)})

    assert _read(files, monkeypatch, client) == 0

    assert _readings(files) == {"1.0.0": "pass", "1.1.0": None, "1.2.0": "pass"}
    [unread] = load_model(files.root / "work" / READINGS_FILE, ReadingResults).unread
    assert unread.version == "1.1.0"
    assert unread.reason == (
        f"the packages of the release could not be fetched: OSError('{url} answered 503')"
    )
    assert "2 passed, 0 held, 1 left for another night; " in capsys.readouterr().out


def test_read_needs_the_identity_token_and_the_ids(
    files: Files, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Without the permission id-token: write or the ids of the federation, nothing is read."""
    files.provider()
    _version(files, "1.0.0")
    environment = {**ENVIRONMENT, "ACTIONS_ID_TOKEN_REQUEST_URL": "", "ANTHROPIC_WORKSPACE_ID": ""}

    assert _read(files, monkeypatch, VersionClient({}), environment) == 1

    assert capsys.readouterr().err == (
        "error: set ACTIONS_ID_TOKEN_REQUEST_URL, ANTHROPIC_WORKSPACE_ID\n"
    )
    assert _readings(files) == {"1.0.0": None}


def test_read_authenticates_by_federation(files: Files, monkeypatch: pytest.MonkeyPatch) -> None:
    """The client gets the ids of the environment and an identity token of the job per call."""
    files.provider()
    service = FakeTokenService()
    made: dict[str, Any] = {}

    def credentials(**kwargs: Any) -> object:
        made.update(kwargs)
        return object()

    for name, value in ENVIRONMENT.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(anthropic, "WorkloadIdentityCredentials", credentials)
    monkeypatch.setattr(anthropic, "Anthropic", lambda **_: VersionClient({}))
    monkeypatch.setattr("registry.cli.GitHub", lambda token: GitHub(token, service))

    assert main(["--root", str(files.root), "read"]) == 0

    provider = made.pop("identity_token_provider")
    assert made == {
        "organization_id": "organization",
        "federation_rule_id": "fdrl_rule",
        "service_account_id": "svac_account",
        "workspace_id": "wrkspc_workspace",
        "http_client": None,
    }
    assert [provider(), provider()] == ["jwt-1", "jwt-2"]
    assert all(r.get_header("Authorization") == "Bearer request-token" for r in service.requests)
    assert re.fullmatch(rf"{re.escape(REQUEST_URL)}&audience=.+", service.requests[0].full_url)


REGISTRY = "music-assistant/community-catalog"
ISSUE = 7


def _admission(files: Files, *, passed: bool = True) -> AdmissionReport:
    """Write what the prepare and check steps of the admission leave for the read step."""
    files.provider()
    _version(files, "1.0.0")
    report = AdmissionReport(
        checked=READ,
        findings=[Finding(passed=True, text="The domain is free", detail=DOMAIN)],
        issue_digest="",
        repository="someone/ma-sample",
        domain=DOMAIN,
        tag="v1.0.0",
        commit=COMMIT,
        version="1.0.0",
        name="Sample music",
        content_hash=load_registry(files.root).providers[DOMAIN].versions["1.0.0"].content_hash,
        provider=ProviderFile.from_dict(provider_file()),
    )
    files.write("work/admission.json", report.to_dict())
    files.write(
        "work/plan.json", {"channels": {"nightly": [{"domain": DOMAIN, "version": "1.0.0"}]}}
    )
    result = {"domain": DOMAIN, "version": "1.0.0", "passed": passed}
    if not passed:
        result["reason"] = "it does not load"
    files.write(
        f"results/nightly/{DOMAIN}-1.0.0.json",
        {"channel": "nightly", "checked": READ, "results": [result]},
    )
    return report


def _read_admission(
    files: Files, monkeypatch: pytest.MonkeyPatch, client: FakeClient, github: FakeGitHub
) -> int:
    """Run the read-admission command with a client of the API that answers as it is told."""
    for name, value in {**ENVIRONMENT, "GITHUB_TOKEN": "a-token"}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(reading_module, "federated_client", lambda *_, **__: client)
    monkeypatch.setattr("registry.cli.GitHub", lambda token: GitHub(token, github))
    return main(["--root", str(files.root), "read-admission", str(files.root / "results"),
                 "--repository", REGISTRY])  # fmt: skip


def test_read_admission_reads_the_release_in_full_and_describes_it(
    files: Files, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The release of a submission whose checks passed is read with its profile, for propose."""
    _admission(files)
    client = FakeClient(_message({**PASS, "profile": PROFILE}))

    assert _read_admission(files, monkeypatch, client, FakeGitHub()) == 0

    [request] = client.requests
    assert request["output_config"]["format"]["schema"] is ADMISSION_SCHEMA
    header = json.loads(request["messages"][0]["content"].split("\n")[2])
    assert (header["version"], header["base_version"]) == ("1.0.0", None)
    reading = load_model(files.root / "work" / ADMISSION_READING, Reading)
    # the provider has no api.py, so the host keeps no file or line
    assert reading == Reading(
        Verdict.PASS,
        summary=PASS["summary"],
        profile=ReleaseProfile(
            service=PROFILE["service"],
            audio=PROFILE["audio"],
            account=PROFILE["account"],
            hosts=[ReleaseHost("api.example.com", "", None)],
            dependencies=PROFILE["dependencies"],
        ),
    )
    output = capsys.readouterr().out
    assert f"{DOMAIN} 1.0.0: 1 input, 1 output tokens\n{DOMAIN} 1.0.0: pass\n" in output
    assert PASS["summary"] not in output


def test_read_admission_reads_nothing_when_the_checks_did_not_pass(
    files: Files, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A release that failed its checks is not read, and the job succeeds."""
    _admission(files, passed=False)

    assert _read_admission(files, monkeypatch, FakeClient(), FakeGitHub()) == 0

    assert not (files.root / "work" / ADMISSION_READING).exists()
    assert "nothing to read: the admission checks did not pass" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("issue", "state", "release", "read"),
    [
        (ISSUE, "open", None, False),
        (ISSUE + 2, "closed", None, False),
        (ISSUE, "closed", "1.0.0 " + "5" * 64, True),
        (ISSUE, "open", "", True),
    ],
    ids=["its open pull request", "a closed one of another issue", "other content", "unread"],
)
def test_read_admission_reads_a_release_once(
    files: Files,
    monkeypatch: pytest.MonkeyPatch,
    issue: int,
    state: str,
    release: str | None,
    read: bool,
) -> None:
    """A release a pull request of the bot shows a reading of, of any issue, is not read again."""
    report = _admission(files)
    assert report.provider is not None
    github = FakeGitHub()
    if release is None:
        release = f"{report.version} {report.content_hash}"
    line = f"<!-- admission-reading: hold {DOMAIN} {release} -->\n" if release else ""
    github.pull(
        REGISTRY,
        f"admit/{DOMAIN}-{issue}",
        f"{proposal_marker(report.provider, report)}\n{line}Closes #{issue}\n",
        state=state,
    )
    client = FakeClient(_message({**PASS, "profile": PROFILE}))

    assert _read_admission(files, monkeypatch, client, github) == 0

    assert len(client.requests) == read
    assert (files.root / "work" / ADMISSION_READING).exists() == read


def test_read_admission_fails_when_the_reading_cannot_run(
    files: Files, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Without a verdict the command fails and writes nothing, so propose says it was not read."""
    _admission(files)
    client = FakeClient(_status_error(anthropic.RateLimitError, 429))

    assert _read_admission(files, monkeypatch, client, FakeGitHub()) == 1

    assert not (files.root / "work" / ADMISSION_READING).exists()
    assert capsys.readouterr().err == "error: the release could not be read: the API answered 429\n"
