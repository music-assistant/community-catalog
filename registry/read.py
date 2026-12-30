"""The read step: each new version read against the rules of the community catalog, by Claude."""

from __future__ import annotations

import sys
import tarfile
import tempfile
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING

from registry.admission import check_admission, earlier_reading
from registry.content import content_hash, unpack
from registry.edit import get_provider, now, write_indexes, write_version
from registry.files import dumps
from registry.formats import MAX_REASON, format_date
from registry.models import ReadingResult, UnreadVersion, Verdict, VersionReading
from registry.pipeline import (
    ADMISSION_READING,
    archive_path,
    reading_base,
    versions_to_read,
    waits_for_reading,
    write_readings,
)
from registry.reading import (
    ReadingConfigurationError,
    ReadingRejectedError,
    ReadingUnavailableError,
    Side,
    TokenUsage,
    read_release,
)

if TYPE_CHECKING:
    import anthropic

    from registry.github import GitHub
    from registry.models import AdmissionReport, ChannelResults, Reading
    from registry.packages import Packages
    from registry.pipeline import PlannedReading
    from registry.registry import Provider, Registry

# the most providers whose request the API refuses as not valid in one run before the reading
# stops: then the request of the reading is wrong, rather than those releases
MAX_REJECTED = 3
# why a version cannot be read now: the API, or its archives in the work folder
_NOT_READ = (ReadingUnavailableError, ValueError, OSError, tarfile.TarError, EOFError)


@dataclass
class ReadCounts:
    """How many versions a run of the read step passed, held, and left for another night."""

    passed: int = 0
    held: int = 0
    pending: int = 0
    # the tokens of all its requests
    usage: TokenUsage = field(default_factory=TokenUsage)


def read_versions(
    registry: Registry, client: anthropic.Anthropic, packages: Packages, work: Path
) -> ReadCounts:
    """
    Read the versions versions_to_read gives, and record the verdict of each in its version file.

    A version is read from its archive in the work folder, against the archive of the base
    reading_base gives when its turn comes, so one that passed earlier in the run can be it; a
    version that such a pass made accepted again is not read. A version whose archives are missing
    or do not hold its content, whose packages could not be fetched, or that the API could not read
    for now, gets no verdict and is read on another night. So does one whose request the API refused
    as not valid, and the later versions of its provider in this run; once that happened to
    MAX_REJECTED providers, the reading stops. After each version, what this run read, and what it
    could not read and why, is written into the work folder for the report; at the end, the index
    files.

    :param registry: The registry.
    :param client: The client of the Claude API.
    :param packages: Gives the packages of a version that few others use.
    :param work: The work folder, with the archives of the fetch step.
    :raises ReadingConfigurationError: The credentials or the configuration of the reading are
        wrong; the verdicts before are recorded.
    """
    counts = ReadCounts()
    results: list[ReadingResult] = []
    unread: list[UnreadVersion] = []
    rejected: set[str] = set()
    try:
        for planned in versions_to_read(registry):
            provider = registry.providers[planned.domain]
            if planned.version not in waits_for_reading(provider):
                continue
            base = reading_base(provider, planned.version)
            try:
                if planned.domain in rejected:
                    msg = "the API refused an earlier version of it"
                    raise ReadingUnavailableError(msg)
                reading = _read(
                    provider, planned.version, base, client, packages, work, counts.usage
                )
            except ReadingRejectedError as err:
                rejected.add(planned.domain)
                _leave(planned, err, unread)
                write_readings(results, unread, work)
                counts.pending += 1
                if len(rejected) >= MAX_REJECTED:
                    msg = f"the API refused the requests of {len(rejected)} providers in this run"
                    raise ReadingConfigurationError(msg) from err
                continue
            except _NOT_READ as err:
                _leave(planned, err, unread)
                write_readings(results, unread, work)
                counts.pending += 1
                continue
            file = provider.versions[planned.version]
            recorded = VersionReading(verdict=reading.verdict, read=format_date(now()), base=base)
            write_version(registry, planned.domain, replace(file, reading=recorded))
            results.append(
                ReadingResult(
                    domain=planned.domain, version=planned.version, base=base, reading=reading
                )
            )
            write_readings(results, unread, work)
            if reading.verdict is Verdict.PASS:
                counts.passed += 1
            else:
                counts.held += 1
    finally:
        write_indexes(registry.root)
    return counts


def read_admission(
    registry: Registry,
    report: AdmissionReport | None,
    results: list[ChannelResults],
    *,
    repository: str,
    github: GitHub,
    client: anthropic.Anthropic,
    packages: Packages,
    work: Path,
) -> Reading | None:
    """
    Read the latest release of a submission whose admission checks passed, and describe it.

    The release is read in full from its archive in the work folder, and the reading written
    there for the propose step. Nothing is read when the checks did not pass, or when a pull
    request of the bot, open or closed and of any issue, shows a reading of the same release.
    Returns the reading, None when nothing was read.

    :param registry: The registry, with the provider and the version file of the prepare step.
    :param report: The admission checks of the prepare step, None when they could not run.
    :param results: The results of the check step, as read_results returns them.
    :param repository: The repository of the registry, as owner/name.
    :param github: A client that may read the pull requests of the registry.
    :param client: The client of the Claude API.
    :param packages: Gives the packages of the release that few others use.
    :param work: The work folder, with the archive of the release.
    :raises ReadingUnavailableError: The API could not read it for now, or its packages could not
        be fetched.
    :raises ReadingRejectedError: The API refused the request as not valid.
    :raises ReadingConfigurationError: The credentials or the configuration of the reading are
        wrong.
    :raises CommandError: The registry has no version file of the release.
    :raises ValueError: The archive does not hold the content of its version file.
    :raises OSError: The archive is not in the work folder or cannot be read, or GitHub refused
        a request.
    """
    if report is None or not check_admission(registry, report, results)[0]:
        print("nothing to read: the admission checks did not pass")
        return None
    if (earlier := earlier_reading(github, repository, report)) is not None:
        print(f"nothing to read: the release was read before, in {earlier.url}")
        return None
    assert report.domain is not None
    assert report.version is not None
    provider = get_provider(registry, report.domain)
    reading = _read(
        provider, report.version, None, client, packages, work, TokenUsage(), admission=True
    )
    print(f"{report.domain} {report.version}: {reading.verdict}")
    (work / ADMISSION_READING).write_bytes(dumps(reading.to_dict()))
    return reading


def _read(
    provider: Provider,
    version: str,
    base: str | None,
    client: anthropic.Anthropic,
    packages: Packages,
    work: Path,
    usage: TokenUsage,
    *,
    admission: bool = False,
) -> Reading:
    """
    Return the reading of a version.

    The tokens its requests used are logged and added to the usage.

    :param provider: The provider.
    :param version: The version.
    :param base: The version it is read against; None to read it in full.
    :param client: The client of the Claude API.
    :param packages: Gives the packages of the version that few others use.
    :param work: The work folder, with the archives.
    :param usage: Where the tokens of the requests of the run are added up.
    :param admission: Read it as at its admission, with a profile.
    :raises ReadingUnavailableError: The API could not read it for now, or its packages could not
        be fetched.
    :raises ReadingRejectedError: The API refused the request as not valid.
    :raises ReadingConfigurationError: The credentials or the configuration of the reading are
        wrong.
    :raises ValueError: An archive does not hold the content of its version file.
    :raises OSError: An archive is not in the work folder or cannot be read.
    """
    domain, used = provider.file.domain, TokenUsage()
    try:
        with tempfile.TemporaryDirectory() as folder:
            release = _side(provider, version, work, Path(folder, "release"))
            base_side = None
            if base is not None:
                base_side = _side(provider, base, work, Path(folder, "base"))
            return read_release(client, packages, release, base_side, used, admission=admission)
    finally:
        if used.input_tokens or used.output_tokens:
            print(
                f"{domain} {version}: {used.input_tokens} input, {used.output_tokens} output tokens"
            )
            usage.input_tokens += used.input_tokens
            usage.output_tokens += used.output_tokens


def _side(provider: Provider, version: str, work: Path, target: Path) -> Side:
    """
    Return a version of a provider, unpacked from its archive in the work folder.

    :param provider: The provider.
    :param version: The version, which has a version file.
    :param work: The work folder.
    :param target: The folder to unpack to, which must not exist.
    :raises FileNotFoundError: The archive is not in the work folder.
    :raises ValueError: The archive does not hold the content of the version file.
    :raises OSError: The archive cannot be read.
    """
    file = provider.versions[version]
    archive = archive_path(work, provider.file.domain, version)
    if not archive.is_file():
        msg = f"the archive of {version} is not in the work folder"
        raise FileNotFoundError(msg)
    unpack(archive, file.folder, target)
    if content_hash(target) != file.content_hash:
        msg = f"the archive of {version} does not hold the content of its version file"
        raise ValueError(msg)
    commit_url = f"https://github.com/{provider.file.repository}/commit/{file.commit}"
    return Side(target, version, commit_url)


def _leave(planned: PlannedReading, reason: object, unread: list[UnreadVersion]) -> None:
    """
    Warn that a version is read on another night, with the reason, and add it to the unread.

    :param planned: The version.
    :param reason: Why it is not read now.
    :param unread: The versions of this run that could not be read.
    """
    print(f"warning: {planned.domain} {planned.version}: not read: {reason}", file=sys.stderr)
    line = " ".join(str(reason).split()) or type(reason).__name__
    if len(line) > MAX_REASON:
        line = f"{line[: MAX_REASON - 1]}…"
    unread.append(UnreadVersion(domain=planned.domain, version=planned.version, reason=line))
