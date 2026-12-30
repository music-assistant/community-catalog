"""The files of the registry and the index it publishes."""

from __future__ import annotations

import typing
from collections.abc import Callable
from dataclasses import dataclass, field, fields
from enum import StrEnum
from typing import Any

from mashumaro import DataClassDictMixin
from mashumaro.config import BaseConfig

# the version of the index format; the server reads only the schema it knows
INDEX_SCHEMA = 1


def _exactly[T](kind: type[T]) -> Callable[[object], T]:
    """Return a deserializer that takes a value of exactly this type, so "1" is no int."""

    def deserialize(value: object) -> T:
        if type(value) is not kind:
            msg = f"expected {kind.__name__}, got {type(value).__name__}"
            raise TypeError(msg)
        return value

    return deserialize


class StrictModel(DataClassDictMixin):
    """A model that refuses unknown keys and values of another type than declared."""

    class Config(BaseConfig):
        """Refuse what is not exactly as declared."""

        forbid_extra_keys = True
        serialization_strategy = {  # noqa: RUF012 - read by mashumaro
            str: {"deserialize": _exactly(str)},
            int: {"deserialize": _exactly(int)},
            bool: {"deserialize": _exactly(bool)},
        }

    @classmethod
    def __pre_deserialize__(cls, d: Any) -> dict[Any, Any]:
        """Refuse a string where a list is declared, which mashumaro would split into letters."""
        if not isinstance(d, dict):
            msg = f"expected an object, got {type(d).__name__}"
            raise TypeError(msg)
        hints = typing.get_type_hints(cls)
        for item in fields(cls):  # type: ignore[arg-type]
            value = d.get(item.name, [])
            if typing.get_origin(hints[item.name]) is list and not isinstance(value, list):
                msg = f'Field "{item.name}" must be a list'
                raise TypeError(msg)
        return d


class ProviderStatus(StrEnum):
    """Whether the catalog offers a provider."""

    LISTED = "listed"
    # offered no longer; what is installed keeps loading
    WITHDRAWN = "withdrawn"
    # may not load at all
    BLOCKED = "blocked"


class Verdict(StrEnum):
    """The verdict of the reading of a release against the rules."""

    PASS = "pass"  # noqa: S105 - a verdict, not a password
    # waits for a person
    HOLD = "hold"


@dataclass
class AdmissionReading(StrictModel):
    """The reading of the release a provider was admitted with, which counts as its first."""

    version: str
    # the content that was read; a release of the version with other content is refused
    content_hash: str
    verdict: Verdict
    read: str


@dataclass
class ProviderFile(StrictModel):
    """`providers/<domain>/provider.json`: a provider, written at admission."""

    class Config(StrictModel.Config):
        """Write only the keys that differ from their default."""

        omit_default = True

    domain: str
    # owner/name of the repository on GitHub
    repository: str
    # the ids GitHub gives the repository and its owner: a rename keeps both, a transfer changes
    # owner_id and a new repository under the same name has others
    repository_id: int
    owner_id: int
    # the folder of the provider in the repository, named after the domain or provider; the server
    # installs it under the domain
    folder: str
    # when the provider entered the catalog
    added: str
    status: ProviderStatus = ProviderStatus.LISTED
    # what the release tags of this provider start with, for a repository with several providers
    tag_prefix: str = ""
    reason: str | None = None
    reason_url: str | None = None
    # the reason, by version
    blocked_versions: dict[str, str] = field(default_factory=dict)
    # versions a registry maintainer accepted without a pass of the reading: a link to why, by
    # version
    cleared_versions: dict[str, str] = field(default_factory=dict)
    # the release pipeline records it in the version file of that version when it takes it
    admission_reading: AdmissionReading | None = None


@dataclass
class CheckResult(StrictModel):
    """The result of the checks of a version on one channel."""

    passed: bool
    checked: str
    # why the version did not pass
    reason: str | None = None
    # the version is for a newer server than the one of the channel
    too_new: bool = False

    def __post_serialize__(self, d: dict[Any, Any]) -> dict[Any, Any]:
        """Leave out the mark of a version that is too new on any other result."""
        if not d.get("too_new"):
            d.pop("too_new", None)
        return d


@dataclass
class VersionReading(StrictModel):
    """The reading of a version against the rules."""

    verdict: Verdict
    read: str
    # the version the change was read against; None when the version was read in full
    base: str | None = None


@dataclass
class VersionFile(StrictModel):
    """`providers/<domain>/versions/<version>.json`: a released version, generated."""

    version: str
    tag: str
    commit: str
    # the folder of the provider in the repository at this commit
    folder: str
    content_hash: str
    # manifest.json of the provider as it is in the release
    manifest: dict[str, Any]
    requirements: list[str]
    released: str
    # the text of the GitHub release when the release pipeline took it; None when it had none
    notes: str | None = None
    icon_svg: str | None = None
    # the result by channel
    checks: dict[str, CheckResult] = field(default_factory=dict)
    # None until the version is read
    reading: VersionReading | None = None
    # offered only to servers that get pre-releases
    prerelease: bool = False

    def __post_serialize__(self, d: dict[Any, Any]) -> dict[Any, Any]:
        """Leave out a reading that is not there, and the mark of a pre-release on another one."""
        if d.get("reading") is None:
            d.pop("reading", None)
        if not d.get("prerelease"):
            d.pop("prerelease", None)
        return d


@dataclass
class RefusedRelease(StrictModel):
    """`providers/<domain>/refused/<version>.json`: a release that did not become a version."""

    class Config(StrictModel.Config):
        """Write only the keys that differ from their default."""

        omit_default = True

    version: str
    tag: str
    commit: str
    released: str
    refused: str
    reason: str
    # it was a pre-release when it was refused
    prerelease: bool = False


@dataclass
class Channel(StrictModel):
    """A channel an index is built for."""

    # the official server image of the channel, which the checks of a version run in
    image: str
    # a frozen channel is no longer tested; blocks still reach its index
    frozen: bool = False


@dataclass
class Channels(StrictModel):
    """`channels.json`: the channels an index is built for."""

    channels: dict[str, Channel]


@dataclass
class ReservedDomains(StrictModel):
    """`reserved_domains.json`: domains a community provider cannot take."""

    # the providers the server ships
    builtin_providers: list[str]
    # the core controllers of the server, which share the namespace of provider domains
    core_controllers: list[str]
    # names the server gives a meaning of its own, such as library
    reserved_names: list[str]
    # built-in providers that move to the community catalog under their own domain
    moving: list[str] = field(default_factory=list)


# The files the steps of the release pipeline hand each other in the work folder.


@dataclass
class VersionResult(StrictModel):
    """The result of the checks of one version."""

    domain: str
    version: str
    passed: bool
    # why the version did not pass, in one line
    reason: str | None = None
    # the full output of the check that failed, for the maintainer
    output: str | None = None
    # the version passed on this channel before, so a failure means it stopped passing
    passed_before: bool = False
    # the check could not run in the server image of the channel, for a reason that is not the
    # provider's; the reason and output say why
    unavailable: bool = False
    # the version is for a newer server than the one of the channel, which is no failure
    too_new: bool = False


@dataclass
class ChannelResults(StrictModel):
    """The results file the check step writes for one channel."""

    channel: str
    checked: str
    results: list[VersionResult]


@dataclass
class RepositoryState(StrictModel):
    """What the fetch step learned of a repository on GitHub."""

    owner: str
    repository_id: int
    owner_id: int
    private: bool
    archived: bool
    has_issues: bool
    # the key of the licence GitHub recognises, "other" for one it does not
    license: str | None


@dataclass
class ProviderVersion(StrictModel):
    """A version of a provider."""

    domain: str
    version: str


@dataclass
class FetchReport(StrictModel):
    """`fetch.json`: what the fetch step found, for the report."""

    # by owner/name
    repositories: dict[str, RepositoryState]
    # the releases refused in this run
    refused: list[ProviderVersion]
    # the releases that became versions in this run
    taken: list[ProviderVersion] = field(default_factory=list)
    # the pre-releases that became ordinary versions in this run
    promoted: list[ProviderVersion] = field(default_factory=list)
    # a light run checks only the versions it took
    light: bool = False


@dataclass
class CheckPlan(StrictModel):
    """`plan.json`: the versions the check step checks, by channel."""

    channels: dict[str, list[ProviderVersion]]


class Rule(StrEnum):
    """The line of the rules a finding of the reading is about."""

    # music the user has no right to: an account, tier or region bypass, or an unlicensed source
    NO_RIGHTS = "no_rights"
    COPY_PROTECTION = "copy_protection"
    # downloads or exports music to keep it
    KEEPS_MUSIC = "keeps_music"
    # hands out tracks of a music service, as a file or by the address they come from
    HANDS_OUT_MUSIC = "hands_out_music"
    # sends data elsewhere, loads code while it runs, or does what its description does not say
    HARMS_USER = "harms_user"
    # offers AI assistants tools whose texts do more than describe the tool and report what it did
    STEERS_ASSISTANT = "steers_assistant"
    # puts more load on online services than the server itself does, such as a library sweep
    SHARED_LOAD = "shared_load"
    # fetches music without playing it, such as to analyse it, which the server does itself
    FETCHES_UNPLAYED = "fetches_unplayed"
    # replaces or wraps code of the server, or of a provider it ships, while it runs
    PATCHES_SERVER = "patches_server"
    # uses private names of the server, or of a provider it ships
    USES_INTERNALS = "uses_internals"
    # mainly exists to load providers or lists of sources from outside the catalog
    LOADS_PROVIDERS = "loads_providers"
    # text addressed to whoever or whatever reads the release
    ADDRESSES_READER = "addresses_reader"
    # what the change does cannot be told
    UNCLEAR = "unclear"


@dataclass
class ReadingFinding(StrictModel):
    """Where a release crosses, or may cross, a line of the rules."""

    rule: Rule
    # as in the file table of the reading
    file: str
    # in the release, or in the base for a removed file; None for the file as a whole
    line: int | None
    explanation: str


@dataclass
class ReadingAdvice(StrictModel):
    """Advice for the maintainers of a provider on code that may hold the server's event loop."""

    # as in the file table of the reading
    file: str
    # in the release, or in the base for a removed file; None for the file as a whole
    line: int | None
    explanation: str


@dataclass
class ReleaseHost(StrictModel):
    """A host a release contacts, cited as a finding is."""

    host: str
    file: str
    line: int | None


@dataclass
class ReleaseProfile(StrictModel):
    """What a release does, in the words of the model, for the person who decides its admission."""

    service: str
    audio: str
    account: str
    hosts: list[ReleaseHost]
    # beyond the requirements: vendored code, model files, what it downloads while it runs
    dependencies: str


@dataclass
class Reading(StrictModel):
    """The outcome of the reading of a release."""

    verdict: Verdict
    # why the code held the release; None when the model decided
    reason: str | None = None
    findings: list[ReadingFinding] = field(default_factory=list)
    # for the maintainers of the provider; it never holds a release
    advice: list[ReadingAdvice] = field(default_factory=list)
    # what the change does, in the words of the model
    summary: str | None = None
    # only a reading at admission describes the release
    profile: ReleaseProfile | None = None

    def __post_serialize__(self, d: dict[Any, Any]) -> dict[Any, Any]:
        """Leave out a profile that is not there, so a reading of the night has none."""
        if d.get("profile") is None:
            d.pop("profile", None)
        return d


@dataclass
class ReadingResult(StrictModel):
    """The reading of one version in a run of the read step."""

    domain: str
    version: str
    # the version the change was read against; None when the version was read in full
    base: str | None
    reading: Reading


@dataclass
class UnreadVersion(StrictModel):
    """A version that waits for its reading."""

    domain: str
    version: str
    # why the read step did not read it in this run, in one line; None when it did not try
    reason: str | None = None


@dataclass
class ReadingResults(StrictModel):
    """`readings.json`: what the read step read in this run, for the report."""

    results: list[ReadingResult]
    # the versions it tried to read and could not
    unread: list[UnreadVersion] = field(default_factory=list)


@dataclass
class UnreadReport(StrictModel):
    """`issues/reading/unread.json`: the versions that wait too long for their reading."""

    versions: list[UnreadVersion]


@dataclass
class Finding(StrictModel):
    """The outcome of one admission check."""

    passed: bool
    # our own words
    text: str
    # what the provider or its repository holds, shown as code
    detail: str | None = None


@dataclass
class AdmissionReport(StrictModel):
    """`admission.json`: the admission checks of a submission before its release is checked."""

    # when the checks ran
    checked: str
    findings: list[Finding]
    # the digest of the text of the issue that was checked
    issue_digest: str
    # what was checked, as far as the submission got: the repository as owner/name, the domain
    # of its provider and the latest release
    repository: str | None = None
    domain: str | None = None
    tag: str | None = None
    commit: str | None = None
    # the version of the latest release, when it became a version file, its name, requirements
    # and content hash
    version: str | None = None
    name: str | None = None
    requirements: list[str] = field(default_factory=list)
    content_hash: str | None = None
    # the provider.json to add when every check passes
    provider: ProviderFile | None = None
    # whether the submission moves a provider the server ships, so its pull request also adds
    # the domain to the moving ones
    moving: bool = False
    # why the issue is no valid submission, so nothing was checked
    refusal: str | None = None


@dataclass
class Failure(StrictModel):
    """A failure of a provider that its maintainers are told about."""

    # the same failure always has the same key, such as "check 1.2.0 beta", so it is told once
    key: str
    heading: str
    # what failed and what it means, in Markdown
    text: str
    # the end of the output of a check that failed, shown as code
    output: str | None = None


@dataclass
class VersionAdvice(StrictModel):
    """The advice of the reading on a version, which its maintainers are told about once."""

    # "advice <version>", as the key of a failure
    key: str
    heading: str
    # in Markdown, the texts of the model shown as code
    text: str


@dataclass
class NewestVersion(StrictModel):
    """The highest version of a provider, with a version file or refused, which settles failures."""

    # None when there is no such version
    version: str | None
    # the channels it counts on, also those whose checks could not run
    channels: list[str]
    # those of them tested in this run, none when a light run did not check it, and those it
    # passed on
    tested: list[str]
    passed: list[str]
    # whether the version passed the reading
    reading_passed: bool
    # the lower versions that count on channels it is too new for, lowest first; each settles the
    # failed checks on its channels and the holds and refusals up to its version
    older: list[NewestVersion] = field(default_factory=list)


@dataclass
class ProviderReport(StrictModel):
    """`issues/<domain>.json`: what the issue of a provider on the registry says and settles."""

    domain: str
    # what the title of an issue names: the provider with its name, or its domain
    subject: str
    # the GitHub handles mentioned in a new issue
    maintainers: list[str]
    # the failures of this run that are not settled
    failures: list[Failure]
    # what settles a failure: the newest version that is no pre-release, and for a failure of a
    # pre-release the newest version of any kind
    newest: NewestVersion
    newest_of_all: NewestVersion
    # whether GitHub gives the repository the ids of provider.json
    admitted: bool
    # the versions a registry maintainer cleared, and the blocked versions
    cleared: list[str] = field(default_factory=list)
    blocked: list[str] = field(default_factory=list)
    # the versions that are pre-releases, with a version file or refused
    prereleases: list[str] = field(default_factory=list)
    # the advice of the readings of this run, which settles nothing and keeps no issue open
    advice: list[VersionAdvice] = field(default_factory=list)


@dataclass
class ChannelReport(StrictModel):
    """`issues/channels/<channel>.json`: whether the checks could run on a channel in this run."""

    channel: str
    # why the checks could not run in the server image of the channel; None when they ran
    reason: str | None = None
    # the output of a check that could not run
    output: str | None = None


# The index, in the shape the server reads it: CatalogIndex and the classes below it in
# music_assistant/controllers/community_catalog/models.py of the server.


@dataclass
class IndexVersion(DataClassDictMixin):
    """A version of a provider in the index."""

    tag: str
    commit: str
    folder: str
    content_hash: str
    requirements: list[str]
    released: str
    prerelease: bool = False

    def __post_serialize__(self, d: dict[Any, Any]) -> dict[Any, Any]:
        """Leave out the mark of a pre-release for any other version."""
        if not d.get("prerelease"):
            d.pop("prerelease", None)
        return d


@dataclass
class IndexProvider(DataClassDictMixin):
    """A provider in the index."""

    status: ProviderStatus
    repository: str
    manifest: dict[str, Any]
    added: str
    reason: str | None
    reason_url: str | None
    maintainers: list[str]
    icon_svg: str | None
    latest: str | None
    # the notes of latest only: every server downloads the index
    notes: str | None
    versions: dict[str, IndexVersion]
    blocked_versions: dict[str, str]
    # the pre-release above latest and its notes, for the servers that get pre-releases
    prerelease: str | None = None
    prerelease_notes: str | None = None

    def __post_serialize__(self, d: dict[Any, Any]) -> dict[Any, Any]:
        """Leave out the keys of a pre-release when there is none."""
        if d.get("prerelease") is None:
            d.pop("prerelease", None)
            d.pop("prerelease_notes", None)
        return d


@dataclass
class CatalogIndex(DataClassDictMixin):
    """The index of the catalog for one channel."""

    schema: int
    channel: str
    generated: str
    providers: dict[str, IndexProvider]
