"""
The reading of a release against the rules of the community catalog, by Claude.

The provider's files are a stranger's data. The model gets them in one message, without tools,
and answers in a fixed shape that the code checks; an answer that does not fit it is not used.
"""

from __future__ import annotations

import codecs
import contextlib
import difflib
import functools
import hashlib
import http.client
import io
import json
import os
import re
import secrets
import stat
import tokenize
import zipfile
import zlib
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Final, NoReturn

import anthropic
import httpx2

from registry.content import read_folder
from registry.files import parse_model
from registry.models import (
    Reading,
    ReadingAdvice,
    ReadingFinding,
    ReleaseHost,
    ReleaseProfile,
    Rule,
    StrictModel,
    Verdict,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from anthropic.types import Message
    from anthropic.types.message_create_params import MessageCreateParamsBase

    from registry.github import GitHub
    from registry.packages import PackageFiles, Packages

MODEL: Final = "claude-opus-5-6"
EFFORT: Final = "high"
# thinking included; an answer cut off at this limit is asked for once more, then held
MAX_TOKENS = 64000
# the most the request may hold as JSON, a cheap first check before its tokens are counted: about
# 430k tokens of the 1M the model takes; a larger change waits for a person
MAX_REQUEST = 1_500_000
# the most input tokens the request may hold, which leaves room for the answer in the 1M
MAX_INPUT_TOKENS = 900_000
MAX_EXPLANATION = 400
MAX_SUMMARY = 600
# the most advice a reading keeps, the first the model gives
MAX_ADVICE = 5
# each text of the profile of a release at admission, and how many hosts it names
MAX_PROFILE_TEXT = 300
MAX_HOSTS = 20
# the instructions and the rules the reading follows, also for the summary of a submission
INSTRUCTIONS_FOLDER = Path(__file__).parent / "reading"

# the reasons of a hold the code decides, which hold no detail of the release
UNREADABLE = "it holds code or data the reading cannot read"
UNREADABLE_PACKAGE = (
    "it requires a package that few others use, which the reading can only read with an exact "
    "version (name==1.2.3) and as a single pure Python wheel"
)
TOO_LARGE = "the change is larger than the reading takes"
REFUSED = "the reading was refused"
CUT_OFF = "the answer of the reading was cut off"
NO_FINDING = "the reading held it without naming a finding"

_CODE_SUFFIXES = frozenset({".so", ".pyd", ".dll", ".dylib", ".exe", ".whl", ".jar", ".zip"})
# the encodings Python decodes a source file by that show it as the reading sees it
_UTF8 = frozenset({"utf-8", "utf-8-sig"})
# Python reads \r\n, \r and \n as the end of a line, and nothing else
_LINE = re.compile(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+\Z")
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_SFNT_VERSIONS = (b"\x00\x01\x00\x00", b"true", b"OTTO")
_CUT_OFF_REASONS = frozenset({"max_tokens", "model_context_window_exceeded"})
# the API refuses a request that is too large, which says the change is
_TOO_LARGE_STATUS = 413
# the API refuses a request that is not valid, which may be that release's own
_REJECTED_STATUS = 400
# what the API answers for a while, and the client tries again: a time-out, a conflict, too many
# requests, and its own failures from 500 on; any other error status is the request's own
_TRANSIENT_STATUSES = frozenset({408, 409, 429})
_CLIENT_ERRORS = 400
_SERVER_ERRORS = 500
# who the identity token of the workflow job is for, as the federation rule of the API expects
AUDIENCE: Final = "https://api.anthropic.com"


class Status(StrEnum):
    """How a file changed since the version a release is read against."""

    ADDED = "added"
    CHANGED = "changed"
    REMOVED = "removed"


@dataclass
class ReadingAnswer(StrictModel):
    """The answer of the model, in the shape of ANSWER_SCHEMA."""

    verdict: Verdict
    findings: list[ReadingFinding]
    advice: list[ReadingAdvice]
    summary: str


@dataclass
class AdmissionAnswer(ReadingAnswer):
    """The answer of the model at admission, in the shape of ADMISSION_SCHEMA."""

    profile: ReleaseProfile


@dataclass
class TokenUsage:
    """The tokens the requests of the reading used."""

    input_tokens: int = 0
    output_tokens: int = 0


class ReadingUnavailableError(Exception):
    """The reading could not run, for a reason that says nothing about the release."""


class ReadingRejectedError(Exception):
    """The API refused the request of a release as not valid; the release is read another night."""


class ReadingConfigurationError(Exception):
    """The credentials or the configuration of the reading are wrong, so no release can be read."""


class _RequestTooLargeError(Exception):
    """The API refused a request as too large."""


@dataclass(frozen=True, slots=True)
class Side:
    """One version of a provider folder, unpacked."""

    folder: Path
    version: str | None = None
    # the address of the commit on GitHub
    commit_url: str | None = None


@dataclass(frozen=True, slots=True)
class FileChange:
    """A file that differs between the base and the release, as the reading gets it."""

    path: str
    status: Status
    # of the file in the release, or in the base for a removed file
    size: int
    sha256: str
    # numbered lines of an added file, or the unified diff of a changed or removed one
    text: str | None
    # the lines a finding may cite, as numbered in the release, or in the base for a removed
    # file: those the text shows
    shown_lines: tuple[range, ...] = ()
    # why the content is not shown; None when it is
    not_shown: str | None = None
    # added or changed content the reading cannot read, which holds the release
    unreadable: bool = False
    # text beyond what the reading takes, which holds the release
    too_large: bool = False


ANSWER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": [verdict.value for verdict in Verdict]},
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "rule": {"type": "string", "enum": [rule.value for rule in Rule]},
                    "file": {"type": "string"},
                    "line": {"anyOf": [{"type": "integer"}, {"type": "null"}]},
                    "explanation": {"type": "string"},
                },
                "required": ["rule", "file", "line", "explanation"],
                "additionalProperties": False,
            },
        },
        "advice": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "file": {"type": "string"},
                    "line": {"anyOf": [{"type": "integer"}, {"type": "null"}]},
                    "explanation": {"type": "string"},
                },
                "required": ["file", "line", "explanation"],
                "additionalProperties": False,
            },
        },
        "summary": {"type": "string"},
    },
    "required": ["verdict", "findings", "advice", "summary"],
    "additionalProperties": False,
}
# the answer format at admission: also the profile of the release
ADMISSION_SCHEMA: dict[str, Any] = {
    **ANSWER_SCHEMA,
    "properties": {
        **ANSWER_SCHEMA["properties"],
        "profile": {
            "type": "object",
            "properties": {
                "service": {"type": "string"},
                "audio": {"type": "string"},
                "account": {"type": "string"},
                "hosts": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "host": {"type": "string"},
                            "file": {"type": "string"},
                            "line": {"anyOf": [{"type": "integer"}, {"type": "null"}]},
                        },
                        "required": ["host", "file", "line"],
                        "additionalProperties": False,
                    },
                },
                "dependencies": {"type": "string"},
            },
            "required": ["service", "audio", "account", "hosts", "dependencies"],
            "additionalProperties": False,
        },
    },
    "required": [*ANSWER_SCHEMA["required"], "profile"],
}


def read_release(
    client: anthropic.Anthropic,
    packages: Packages,
    release: Side,
    base: Side | None,
    usage: TokenUsage | None = None,
    *,
    admission: bool = False,
) -> Reading:
    """
    Read a release against the rules of the community catalog.

    The release is read in full without a base, otherwise as its change since the base, and so
    are the packages it requires that few others use. A release with code, data or such a package
    the reading cannot read, or a request larger than MAX_REQUEST bytes or MAX_INPUT_TOKENS
    tokens, is held without asking the model. An answer that was cut off is asked for once more
    before the release is held.

    :param client: The client of the Claude API.
    :param packages: Gives the packages it requires that few others use.
    :param release: The release.
    :param base: The accepted version it is read against; None for a full read.
    :param usage: Where the tokens of the requests are added up; None to not count them.
    :param admission: Also describe the release in the profile of the reading, for the person
        who decides its admission; a release the code holds has none.
    :raises ReadingUnavailableError: The API could not be used for now, its answer is not in the
        answer format, or the packages could not be fetched; the release is read again later.
    :raises ReadingRejectedError: The API refused the request as not valid; the release is read
        again later.
    :raises ReadingConfigurationError: The credentials could not be exchanged, or the API refused
        the request for another reason than its size, its validity or its load.
    :raises ValueError: A provider folder holds no valid manifest.
    :raises OSError: A provider folder cannot be read.
    """
    required = _package_files(packages, release, base)
    changes = compare_folders(release.folder, base.folder if base else None, required)
    reason, unreadable = UNREADABLE, [change.path for change in changes if change.unreadable]
    if required.unreadable:
        reason, unreadable = UNREADABLE_PACKAGE, required.unreadable
    if unreadable:
        return Reading(
            Verdict.HOLD,
            reason=reason,
            findings=[ReadingFinding(Rule.UNCLEAR, name, None, reason) for name in unreadable],
        )
    if any(change.too_large for change in changes):
        return Reading(Verdict.HOLD, reason=TOO_LARGE)
    request: MessageCreateParamsBase = {
        "model": MODEL,
        "max_tokens": MAX_TOKENS,
        "thinking": {"type": "adaptive"},
        "output_config": {
            "effort": EFFORT,
            "format": {
                "type": "json_schema",
                "schema": ADMISSION_SCHEMA if admission else ANSWER_SCHEMA,
            },
        },
        "system": system_prompt(admission=admission),
        "messages": [{"role": "user", "content": build_message(release, base, changes)}],
    }
    if len(_json(request).encode()) > MAX_REQUEST:
        return Reading(Verdict.HOLD, reason=TOO_LARGE)
    try:
        if _count_tokens(client, request) > MAX_INPUT_TOKENS:
            return Reading(Verdict.HOLD, reason=TOO_LARGE)
        response = _ask(client, request, usage)
        if response.stop_reason in _CUT_OFF_REASONS:
            # the thinking of another answer may take less room
            response = _ask(client, request, usage)
    except _RequestTooLargeError:
        return Reading(Verdict.HOLD, reason=TOO_LARGE)
    return _verdict(response, changes, admission=admission)


def compare_folders(
    release: Path, base: Path | None, packages: PackageFiles | None = None
) -> list[FileChange]:
    """
    Return the files that differ between two provider folders and their packages, sorted by path.

    Text is shown until it reaches MAX_REQUEST; the text after that is marked too large and
    not built.

    :param release: The provider folder of the release.
    :param base: The provider folder it is compared with; None to take every file as added.
    :param packages: The files of the packages of both, None without any.
    :raises OSError: A folder cannot be read.
    """
    after = _files(release)
    before = _files(base) if base else {}
    if packages is not None:
        # no file of a provider can take such a path: a path in its folder never holds "//"
        after |= packages.release
        before |= packages.base
    changes = []
    budget = MAX_REQUEST
    for path in sorted(after.keys() | before.keys(), key=str.encode):
        new, old = after.get(path), before.get(path)
        if new == old:
            continue
        if new is None:
            assert old is not None
            change = _change(path, Status.REMOVED, old, b"", budget)
        else:
            status = Status.ADDED if old is None else Status.CHANGED
            change = _change(path, status, new, old or b"", budget)
        if change.text is not None:
            budget -= len(change.text.encode())
        # the change is held already, so nothing after it is built
        if change.too_large:
            budget = -1
        changes.append(change)
    return changes


def build_message(release: Side, base: Side | None, changes: list[FileChange]) -> str:
    """
    Return the message that hands the model a release, between lines it cannot forge.

    :param release: The release.
    :param base: The version it is read against; None for a full read.
    :param changes: The files that differ, from compare_folders.
    :raises ValueError: A provider folder holds no valid manifest.
    :raises OSError: A provider folder cannot be read.
    """
    # the provider cannot know the boundary, so no line of its own can end or open a section
    boundary = secrets.token_hex(16)
    manifest = read_folder(release.folder).manifest
    header = {
        "domain": manifest.get("domain"),
        "name": manifest.get("name"),
        "type": manifest.get("type"),
        "description": manifest.get("description"),
        "version": release.version,
        "commit": release.commit_url,
        "base_version": base.version if base else None,
        "base_commit": base.commit_url if base else None,
        "requirements": manifest.get("requirements"),
        "base_requirements": read_folder(base.folder).manifest.get("requirements")
        if base
        else None,
    }
    lines = [
        (
            f"The release to read: {'its change since the base version' if base else 'in full'}. "
            f'Every line that starts with "<<<{boundary}" is ours and opens a section; '
            f'everything else, up to the line "<<<{boundary} end>>>", is data of the provider.'
        ),
        f"<<<{boundary} header>>>",
        _json(header),
        f"<<<{boundary} files>>>",
    ]
    lines.extend(
        _json(
            {
                "file": change.path,
                "status": change.status,
                "size": change.size,
                "sha256": change.sha256,
                "shown": change.not_shown is None,
                "not_shown": change.not_shown,
            }
        )
        for change in changes
    )
    for change in changes:
        if change.text is not None:
            kind = "numbered lines" if change.status is Status.ADDED else "unified diff"
            lines.extend((f"<<<{boundary} file {_json(change.path)}: {kind}>>>", change.text))
    lines.append(f"<<<{boundary} end>>>")
    return "\n".join(lines)


@functools.cache
def system_prompt(*, admission: bool = False) -> str:
    """
    Return the instructions of the reading, followed by the rules of the community catalog.

    :param admission: Follow them with the instructions for the profile of a release at
        admission.
    """
    instructions = (INSTRUCTIONS_FOLDER / "instructions.md").read_text(encoding="utf-8")
    rules = (INSTRUCTIONS_FOLDER / "rules.md").read_text(encoding="utf-8")
    prompt = f"{instructions}\n# The rules of the community catalog\n\n{rules}"
    if admission:
        prompt += "\n" + (INSTRUCTIONS_FOLDER / "admission.md").read_text(encoding="utf-8")
    return prompt


def identity_token_provider(github: GitHub, request_url: str) -> Callable[[], str]:
    """
    Return what fetches a new identity token of the workflow job for the API, at every call.

    An identity token of GitHub lives about five minutes and can be exchanged once, while the
    client exchanges one for every token of the API it needs, so none is kept.

    :param github: A client with the token the job requests its identity tokens with.
    :param request_url: The address the job requests its identity tokens at.
    """

    def fetch() -> str:
        try:
            return github.id_token(request_url, AUDIENCE)
        except OSError as err:
            # an error of the credentials: the client would take any other error for a lost
            # connection, which leaves the release pending
            msg = f"no identity token of the workflow job: {err}"
            raise anthropic.CredentialsError(msg) from err

    return fetch


def federated_client(
    identity_token: Callable[[], str],
    *,
    organization_id: str,
    federation_rule_id: str,
    service_account_id: str,
    workspace_id: str,
    http_client: httpx2.Client | None = None,
) -> anthropic.Anthropic:
    """
    Return a client of the API that authenticates by workload identity federation, without a key.

    :param identity_token: Returns a new identity token of the workflow job at every call.
    :param organization_id: The organization of the API.
    :param federation_rule_id: The federation rule that accepts the identity token.
    :param service_account_id: The service account the client acts as.
    :param workspace_id: The workspace the requests are billed to.
    :param http_client: What sends the requests, also those that exchange the identity token; the
        client's own when None.
    """
    credentials = anthropic.WorkloadIdentityCredentials(
        identity_token_provider=identity_token,
        federation_rule_id=federation_rule_id,
        organization_id=organization_id,
        service_account_id=service_account_id,
        workspace_id=workspace_id,
        http_client=http_client,
    )
    return anthropic.Anthropic(credentials=credentials, http_client=http_client)


def _package_files(packages: Packages, release: Side, base: Side | None) -> PackageFiles:
    """
    Return the files of the packages the reading compares, from the requirements in the manifests.

    :param packages: Gives the packages.
    :param release: The release.
    :param base: The version it is read against; None for a full read.
    :raises ReadingUnavailableError: The packages could not be fetched.
    :raises ValueError: A provider folder holds no valid manifest.
    :raises OSError: A provider folder cannot be read.
    """
    required, before = (
        (read_folder(side.folder).manifest.get("requirements") or []) if side else []
        for side in (release, base)
    )
    try:
        return packages.compare(required, before)
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        http.client.HTTPException,
        # the last three are how a wheel that cannot be unpacked fails
        zipfile.BadZipFile,
        zlib.error,
        RuntimeError,
    ) as err:
        msg = f"the packages of the release could not be fetched: {err!r}"
        raise ReadingUnavailableError(msg) from err


def _count_tokens(client: anthropic.Anthropic, request: MessageCreateParamsBase) -> int:
    """
    Return how many input tokens a request holds, as the API counts them.

    :param client: The client of the Claude API.
    :param request: The request.
    :raises: The errors of _api_errors.
    """
    with _api_errors():
        counted = client.messages.count_tokens(
            model=request["model"],
            thinking=request["thinking"],
            output_config=request["output_config"],
            system=request["system"],
            messages=request["messages"],
        )
    return counted.input_tokens


def _ask(
    client: anthropic.Anthropic, request: MessageCreateParamsBase, usage: TokenUsage | None
) -> Message:
    """
    Return the answer of the model to a request, which is streamed for its length.

    :param client: The client of the Claude API.
    :param request: The request.
    :param usage: Where the tokens of the request are added up; None to not count them.
    :raises: The errors of _api_errors.
    """
    with _api_errors(), client.messages.stream(**request) as stream:
        response = stream.get_final_message()
    if usage is not None:
        usage.input_tokens += response.usage.input_tokens
        usage.output_tokens += response.usage.output_tokens
    return response


@contextlib.contextmanager
def _api_errors() -> Iterator[None]:
    """
    Turn an error of the API into what it means for the reading.

    :raises _RequestTooLargeError: The API refused the request as too large.
    :raises ReadingRejectedError: The API refused the request as not valid.
    :raises ReadingUnavailableError: The API could not be used for now.
    :raises ReadingConfigurationError: The credentials could not be exchanged, or the API refused
        the request for another reason.
    """
    try:
        yield
    except (anthropic.WorkloadIdentityError, anthropic.CredentialsError) as err:
        msg = f"the credentials of the API could not be exchanged: {err}"
        raise ReadingConfigurationError(msg) from err
    except anthropic.APIStatusError as err:
        status = err.status_code
        if status == _TOO_LARGE_STATUS:
            raise _RequestTooLargeError from err
        # an error the API sends in a stream it started, which has the status of that stream
        if status < _CLIENT_ERRORS:
            msg = "the API broke off its answer"
            raise ReadingUnavailableError(msg) from err
        if status in _TRANSIENT_STATUSES or status >= _SERVER_ERRORS:
            msg = f"the API answered {status}"
            raise ReadingUnavailableError(msg) from err
        if status == _REJECTED_STATUS:
            msg = f"the API refused the request with {status}: {err.message}"
            raise ReadingRejectedError(msg) from err
        msg = f"the API refused the request: {err.message}"
        raise ReadingConfigurationError(msg) from err
    # a connection lost while the answer streams is an error of the HTTP client
    except (anthropic.APIConnectionError, httpx2.TransportError) as err:
        msg = "the API could not be reached"
        raise ReadingUnavailableError(msg) from err
    except anthropic.AnthropicError as err:
        msg = f"the API could not be used: {err}"
        raise ReadingUnavailableError(msg) from err


def _verdict(response: Message, changes: list[FileChange], *, admission: bool) -> Reading:
    """
    Return the reading the answer of the model gives.

    An answer in the answer format is taken as it is meant: a hold, or a pass with findings, is a
    hold, and advice changes no verdict. A citation of a file or line the model was not shown is
    left out, and a text that is too long is shortened, as are the advice beyond MAX_ADVICE and
    the hosts of a profile beyond MAX_HOSTS.

    :param response: The answer of the API.
    :param changes: The files the model was shown.
    :param admission: The answer is in the answer format at admission, with a profile.
    :raises ReadingUnavailableError: The answer is not in the answer format, which says nothing
        about the release.
    """
    if response.stop_reason == "refusal":
        return Reading(Verdict.HOLD, reason=REFUSED)
    if response.stop_reason in _CUT_OFF_REASONS:
        return Reading(Verdict.HOLD, reason=CUT_OFF)
    if response.stop_reason != "end_turn":
        raise _invalid("it did not end")
    texts = [block.text for block in response.content if block.type == "text"]
    others = [block for block in response.content if block.type not in {"text", "thinking"}]
    if len(texts) != 1 or others:
        raise _invalid("it is not one text")
    try:
        answer = parse_model(texts[0].encode(), AdmissionAnswer if admission else ReadingAnswer)
    except ValueError:
        raise _invalid("it is not in the answer format") from None
    shown = {change.path: change for change in changes}
    findings = [_shown_finding(finding, shown) for finding in answer.findings]
    advice = [_shown_advice(item, shown) for item in answer.advice[:MAX_ADVICE]]
    summary = _shorten(answer.summary, MAX_SUMMARY)
    profile = _shown_profile(answer.profile, shown) if isinstance(answer, AdmissionAnswer) else None
    if findings:
        return Reading(
            Verdict.HOLD, findings=findings, advice=advice, summary=summary, profile=profile
        )
    if answer.verdict is Verdict.PASS:
        return Reading(Verdict.PASS, advice=advice, summary=summary, profile=profile)
    return Reading(Verdict.HOLD, reason=NO_FINDING, advice=advice, summary=summary, profile=profile)


def _invalid(flaw: str) -> ReadingUnavailableError:
    """Return the error for an answer that is not valid, naming its flaw."""
    return ReadingUnavailableError(f"the answer of the reading is not valid: {flaw}")


def _shown_finding(finding: ReadingFinding, changes: dict[str, FileChange]) -> ReadingFinding:
    """
    Return a finding of the model without a file or line it was not shown, and not too long.

    :param finding: The finding.
    :param changes: The files the model was shown, by path.
    """
    file, line = _shown_citation(finding.file, finding.line, changes)
    return ReadingFinding(finding.rule, file, line, _shorten(finding.explanation, MAX_EXPLANATION))


def _shown_advice(advice: ReadingAdvice, changes: dict[str, FileChange]) -> ReadingAdvice:
    """
    Return advice of the model without a file or line it was not shown, and not too long.

    :param advice: The advice.
    :param changes: The files the model was shown, by path.
    """
    file, line = _shown_citation(advice.file, advice.line, changes)
    return ReadingAdvice(file, line, _shorten(advice.explanation, MAX_EXPLANATION))


def _shown_profile(profile: ReleaseProfile, changes: dict[str, FileChange]) -> ReleaseProfile:
    """
    Return a profile of the model with short texts, at most MAX_HOSTS hosts and only shown lines.

    A host keeps no file or line the model was not shown, as a finding.

    :param profile: The profile.
    :param changes: The files the model was shown, by path.
    """
    hosts = [
        ReleaseHost(
            _shorten(host.host, MAX_PROFILE_TEXT), *_shown_citation(host.file, host.line, changes)
        )
        for host in profile.hosts[:MAX_HOSTS]
    ]
    return ReleaseProfile(
        service=_shorten(profile.service, MAX_PROFILE_TEXT),
        audio=_shorten(profile.audio, MAX_PROFILE_TEXT),
        account=_shorten(profile.account, MAX_PROFILE_TEXT),
        hosts=hosts,
        dependencies=_shorten(profile.dependencies, MAX_PROFILE_TEXT),
    )


def _shown_citation(
    file: str, line: int | None, changes: dict[str, FileChange]
) -> tuple[str, int | None]:
    """
    Return a file and line the model cited, each left out when the model was not shown it.

    :param file: The file, as in the file table.
    :param line: The line in it; None for the file as a whole.
    :param changes: The files the model was shown, by path.
    """
    change = changes.get(file)
    if change is None or (
        line is not None and not any(line in lines for lines in change.shown_lines)
    ):
        line = None
    return (file if change is not None else ""), line


def _shorten(text: str, limit: int) -> str:
    """Return a text of at most limit characters, marked where it was cut."""
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _files(folder: Path) -> dict[str, bytes]:
    """
    Return the content of every regular file below a folder, by path relative to it.

    :param folder: The folder, as content.unpack wrote it.
    :raises OSError: The folder or a file in it cannot be read.
    """
    files = {}
    for root, _, names in os.walk(folder, onerror=_raise):
        for name in names:
            path = Path(root, name)
            if stat.S_ISREG(path.lstat().st_mode):
                files[path.relative_to(folder).as_posix()] = path.read_bytes()
    return files


def _change(path: str, status: Status, content: bytes, base: bytes, budget: int) -> FileChange:
    """
    Return a file that differs, with what the reading is shown of it.

    :param path: The path in the provider folder.
    :param status: How it changed.
    :param content: Its content in the release, or in the base when it was removed.
    :param base: Its content in the base; empty when it was added or removed.
    :param budget: How much more text the reading takes, in bytes.
    """
    size, digest = len(content), hashlib.sha256(content).hexdigest()
    name = PurePosixPath(path).name.lower()
    suffix = PurePosixPath(name).suffix
    text = _text(content)
    if text is None or suffix in _CODE_SUFFIXES:
        if _is_media(suffix, content):
            return FileChange(path, status, size, digest, None, not_shown="media or font")
        return FileChange(
            path,
            status,
            size,
            digest,
            None,
            not_shown="binary code or data",
            unreadable=status is not Status.REMOVED,
        )
    # Python decodes source by its declared encoding, in which a line shown as a comment can run
    if status is not Status.REMOVED and _declares_other_encoding(content):
        return FileChange(
            path,
            status,
            size,
            digest,
            None,
            not_shown="an encoding other than UTF-8",
            unreadable=True,
        )
    too_large = FileChange(
        path, status, size, digest, None, not_shown="larger than the reading takes", too_large=True
    )
    # neither the numbering nor the diff of more than the reading takes is built
    if max(len(content), len(base)) > budget:
        return too_large
    lines = _lines(text)
    if status is Status.ADDED:
        shown = "\n".join(
            f"{number:6d}\t{line.rstrip('\r\n')}" for number, line in enumerate(lines, 1)
        )
        shown_lines: tuple[range, ...] = (range(1, len(lines) + 1),)
    elif status is Status.REMOVED:
        shown, shown_lines = _diff(path, lines, [], in_base=True)
    else:
        shown, shown_lines = _diff(path, _lines(_text(base) or ""), lines, in_base=False)
    if len(shown.encode()) > budget:
        return too_large
    return FileChange(path, status, size, digest, shown, shown_lines)


def _diff(
    path: str, before: list[str], after: list[str], *, in_base: bool
) -> tuple[str, tuple[range, ...]]:
    """
    Return the unified diff of two versions of a file, and the lines it shows.

    A last line without a line end is marked, so a change of only the end of the file shows.

    :param path: The path in the provider folder.
    :param before: The lines in the base, with their line ends.
    :param after: The lines in the release, with their line ends.
    :param in_base: Give the lines shown as numbered in the base, for a removed file.
    """
    label = _json(path)[1:-1]
    diff = [f"--- a/{label}", f"+++ b/{label}"]
    shown = []
    for group in difflib.SequenceMatcher(None, before, after).get_grouped_opcodes(3):
        (_, i1, _, j1, _), (_, _, i2, _, j2) = group[0], group[-1]
        diff.append(f"@@ -{_hunk_range(i1, i2)} +{_hunk_range(j1, j2)} @@")
        shown.append(range(i1 + 1, i2 + 1) if in_base else range(j1 + 1, j2 + 1))
        for tag, a1, a2, b1, b2 in group:
            if tag == "equal":
                diff.extend(_diff_lines(" ", after[b1:b2]))
                continue
            diff.extend(_diff_lines("-", before[a1:a2]))
            diff.extend(_diff_lines("+", after[b1:b2]))
    return "\n".join(diff), tuple(shown)


def _diff_lines(prefix: str, lines: list[str]) -> Iterator[str]:
    """Return lines of a diff, marking a line without a line end."""
    for line in lines:
        yield prefix + line.rstrip("\r\n")
        if not line.endswith(("\r", "\n")):
            yield "\\ No newline at end of file"


def _hunk_range(start: int, stop: int) -> str:
    """Return the lines start to stop, counted from 0, as a unified diff names them."""
    if stop - start == 1:
        return str(start + 1)
    return f"{start + 1 if stop > start else start},{stop - start}"


def _is_media(suffix: str, content: bytes) -> bool:
    """
    Return whether binary content is the media or font format its suffix names.

    The format is told by its first bytes and, where that is cheap, its structure.

    :param suffix: The suffix of the file, in lower case.
    :param content: The content.
    """
    formats: dict[str, Callable[[], bool]] = {
        ".png": lambda: _is_png(content),
        ".jpg": lambda: content.startswith(b"\xff\xd8\xff") and content.endswith(b"\xff\xd9"),
        ".gif": lambda: content[:6] in {b"GIF87a", b"GIF89a"} and content.endswith(b";"),
        ".webp": lambda: _is_riff(content, b"WEBP"),
        ".wav": lambda: _is_riff(content, b"WAVE"),
        ".ico": lambda: _is_ico(content),
        ".flac": lambda: content.startswith(b"fLaC"),
        ".ogg": lambda: content.startswith(b"OggS"),
        ".opus": lambda: content.startswith(b"OggS"),
        ".m4a": lambda: _is_mp4(content),
        # an ID3 tag, or the sync bits of the first frame
        ".mp3": lambda: content.startswith(b"ID3") or content[:2] >= b"\xff\xe0",
        ".woff": lambda: _is_woff(content, b"wOFF"),
        ".woff2": lambda: _is_woff(content, b"wOF2"),
        ".ttf": lambda: _is_sfnt(content),
        ".otf": lambda: _is_sfnt(content),
    }
    formats[".jpeg"] = formats[".jpg"]
    return (check := formats.get(suffix)) is not None and check()


def _is_mp4(content: bytes) -> bool:
    """Return whether content is an MP4 file: an ftyp box first, then boxes up to its end."""
    if content[4:8] != b"ftyp":
        return False
    position = 0
    while position < len(content):
        size, header = int.from_bytes(content[position : position + 4]), 8
        if size == 1:
            # a box larger than 4 GB gives its size after its type
            size, header = int.from_bytes(content[position + 8 : position + 16]), 16
        elif size == 0:
            # the last box runs to the end of the file
            size = len(content) - position
        if size < header or position + size > len(content):
            return False
        position += size
    return True


def _is_woff(content: bytes, signature: bytes) -> bool:
    """Return whether content is a WOFF or WOFF2 font of the length it gives."""
    return content[:4] == signature and int.from_bytes(content[8:12]) == len(content)


def _is_png(content: bytes) -> bool:
    """Return whether content is a PNG: its signature, then chunks with their CRC up to IEND."""
    if not content.startswith(_PNG_SIGNATURE):
        return False
    position = len(_PNG_SIGNATURE)
    while position + 12 <= len(content):
        length = int.from_bytes(content[position : position + 4])
        end = position + 12 + length
        if end > len(content):
            return False
        body = content[position + 4 : end - 4]
        if zlib.crc32(body) != int.from_bytes(content[end - 4 : end]):
            return False
        if body[:4] == b"IEND":
            return end == len(content)
        position = end
    return False


def _is_riff(content: bytes, form: bytes) -> bool:
    """Return whether content is a RIFF file of a form whose size is the size of the file."""
    size = int.from_bytes(content[4:8], "little")
    return (
        content[:4] == b"RIFF" and content[8:12] == form and size + 8 + (size & 1) == len(content)
    )


def _is_ico(content: bytes) -> bool:
    """Return whether content is an icon file whose images all lie inside it."""
    count = int.from_bytes(content[4:6], "little")
    table = 6 + 16 * count
    if content[:4] != b"\x00\x00\x01\x00" or not count or table > len(content):
        return False
    for entry in range(6, table, 16):
        size = int.from_bytes(content[entry + 8 : entry + 12], "little")
        offset = int.from_bytes(content[entry + 12 : entry + 16], "little")
        if offset < table or offset + size > len(content):
            return False
    return True


def _is_sfnt(content: bytes) -> bool:
    """Return whether content is a TrueType or OpenType font whose tables all lie inside it."""
    count = int.from_bytes(content[4:6])
    directory = 12 + 16 * count
    if content[:4] not in _SFNT_VERSIONS or not count or directory > len(content):
        return False
    for record in range(12, directory, 16):
        offset = int.from_bytes(content[record + 8 : record + 12])
        length = int.from_bytes(content[record + 12 : record + 16])
        if offset < directory or offset + length > len(content):
            return False
    return True


def _text(content: bytes) -> str | None:
    """Return the content of a file as text, or None when it is binary."""
    if b"\0" in content:
        return None
    try:
        return content.decode()
    except UnicodeDecodeError:
        return None


def _declares_other_encoding(content: bytes) -> bool:
    """Return whether text declares a text encoding other than UTF-8, as Python reads it."""
    # Python ends a line at a lone \r too when it looks for the declaration
    lines = content.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    try:
        encoding, _ = tokenize.detect_encoding(io.BytesIO(lines).readline)
    except SyntaxError, LookupError:
        # Python runs no source declared in an encoding it does not know or that is not of text
        return False
    return codecs.lookup(encoding).name not in _UTF8


def _lines(text: str) -> list[str]:
    """Return the lines of a text with their line ends, as Python reads source."""
    return _LINE.findall(text)


def _json(value: Any) -> str:
    """Return a value as one line of JSON."""
    return json.dumps(value, ensure_ascii=False)


def _raise(err: OSError) -> NoReturn:
    """Raise an error of os.walk, which would skip what it cannot read."""
    raise err
