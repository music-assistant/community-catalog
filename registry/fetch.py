"""The fetch step: the newest releases of every provider become version files, or are refused."""

from __future__ import annotations

import sys
from dataclasses import replace
from typing import TYPE_CHECKING

from registry.checks import MAX_NOTES, MAX_REFUSAL
from registry.edit import CommandError, add_version, now, refuse_release, write_version
from registry.files import dumps
from registry.formats import format_date, is_date, release_version, version_key
from registry.github import ArchiveTooLargeError, GitHubError
from registry.models import (
    FetchReport,
    ProviderStatus,
    ProviderVersion,
    RefusedRelease,
    RepositoryState,
)
from registry.pipeline import (
    FETCH_REPORT,
    archive_path,
    make_plan,
    versions_to_check,
    versions_to_read,
    write_plan,
)
from registry.registry import InvalidRegistryError, load_registry

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence
    from pathlib import Path

    from registry.github import GitHub, Release, RepositoryInfo
    from registry.models import VersionFile
    from registry.registry import Provider, Registry


def fetch(registry: Registry, github: GitHub, work: Path, *, light: bool = False) -> FetchReport:
    """
    Write a version file for the newest releases of every provider that is not blocked.

    Only the releases releases_to_take gives count, and only when take_release has something to
    record of them; a release that cannot become a version is recorded as refused.
    Nothing is fetched of a provider whose repository is not the one that was admitted (its
    ids differ), or could not be read; the others are fetched all the same. The archives of
    every version the check step and the read step need are downloaded into the work folder,
    the plan of the check step and what was found are written there. A light run plans only
    the versions it took, and downloads and plans nothing when it recorded nothing.

    :param registry: The registry.
    :param github: The GitHub client.
    :param work: The work folder.
    :param light: Check only the versions taken in this run.
    """
    providers = [
        provider
        for provider in registry.providers.values()
        if provider.file.status != ProviderStatus.BLOCKED
    ]
    infos = github.repositories(sorted({provider.file.repository for provider in providers}))
    report = FetchReport(repositories={}, refused=[], light=light)
    known = {
        (domain, version)
        for domain, provider in registry.providers.items()
        for version in provider.versions
    }
    prereleases = {
        (domain, version)
        for domain, provider in registry.providers.items()
        for version, file in provider.versions.items()
        if file.prerelease
    }
    admitted: set[str] = set()
    for provider in sorted(providers, key=lambda provider: provider.file.domain):
        domain, repository = provider.file.domain, provider.file.repository
        info = infos[repository]
        if info is None or isinstance(info, GitHubError):
            problem = info or f"{repository} does not exist or is not public"
            print(f"warning: {domain}: {problem}", file=sys.stderr)
            continue
        report.repositories[repository] = repository_state(info)
        ids = (info.repository_id, info.owner_id)
        if ids != (provider.file.repository_id, provider.file.owner_id):
            print(
                f"warning: {domain}: {repository} is not the repository that was admitted: "
                f"repository_id {ids[0]}, owner_id {ids[1]}",
                file=sys.stderr,
            )
            continue
        admitted.add(domain)
        for release in releases_to_take(info.releases, provider):
            try:
                refused = take_release(registry, github, work, provider, release)
            except OSError as err:
                # GitHub may answer again in a later run, so this is no refusal. The releases after
                # it wait as well: the reading of the admission counts for the first version only
                print(f"warning: {domain} {release.tag}: {err}", file=sys.stderr)
                break
            if refused is not None:
                report.refused.append(ProviderVersion(domain=domain, version=refused.version))
    registry = load_registry(registry.root)
    report.taken = [
        ProviderVersion(domain=domain, version=version)
        for domain, provider in sorted(registry.providers.items())
        for version in sorted(provider.versions, key=version_key)
        if (domain, version) not in known
    ]
    report.promoted = [
        ProviderVersion(domain=domain, version=version)
        for domain, provider in sorted(registry.providers.items())
        for version in sorted(provider.versions, key=version_key)
        if (domain, version) in prereleases and not provider.versions[version].prerelease
    ]
    checked = {(entry.domain, entry.version) for entry in report.taken} if light else None
    if records(report):
        download_archives(registry, github, work, admitted, checked)
    else:
        print("no release taken, promoted or refused, so this light run records nothing")
    write_plan(make_plan(registry, work, checked), work)
    path = work / FETCH_REPORT
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(dumps(report.to_dict()))
    return report


def records(report: FetchReport) -> bool:
    """
    Return whether the run checks, records and reports after the fetch step.

    A full run always does; a light run only when it took, promoted or refused a release.

    :param report: What the fetch step found.
    """
    return not report.light or bool(report.taken or report.promoted or report.refused)


def releases_to_take(releases: Sequence[Release], provider: Provider) -> list[Release]:
    """
    Return the releases of a provider the catalog follows, in the order they are taken.

    Those are the newest release, as newest_release gives it, the ordinary release of each version
    that is a pre-release in the catalog, and the most recently published pre-release whose
    version is above the newest release.

    :param releases: The published releases of the repository.
    :param provider: The provider.
    """
    prefix = provider.file.tag_prefix
    newest = newest_release(releases, prefix)
    newest_version = release_version(newest.tag, prefix) if newest is not None else None
    promoted: list[Release] = []
    prereleases: list[Release] = []
    for release in releases:
        if (version := release_version(release.tag, prefix)) is None:
            continue
        known = provider.versions.get(version)
        if release.prerelease:
            if newest_version is None or version_key(version) > version_key(newest_version):
                prereleases.append(release)
        elif release != newest and known is not None and known.prerelease:
            promoted.append(release)
    result = [newest] if newest is not None else []
    result += promoted
    if prereleases:
        result.append(max(prereleases, key=lambda release: release.published))
    return result


def newest_release(releases: Sequence[Release], tag_prefix: str) -> Release | None:
    """
    Return the most recently published release whose tag names a version of a provider.

    Pre-releases are ignored, as are tags of other providers in the same repository.

    :param releases: The published releases of the repository.
    :param tag_prefix: What the release tags of the provider start with.
    """
    candidates = [
        release
        for release in releases
        if not release.prerelease and release_version(release.tag, tag_prefix) is not None
    ]
    return max(candidates, key=lambda release: release.published, default=None)


def take_release(
    registry: Registry, github: GitHub, work: Path, provider: Provider, release: Release
) -> RefusedRelease | None:
    """
    Write the version file of a release, or record why it is refused.

    A release whose version has a version file or a refusal already is left alone, except the
    ordinary release of a version that is a pre-release: that becomes an ordinary version, or is
    refused when it is of another commit. The version file records the text of the release as its
    notes. The release of the admission reading gets that reading when it is the first version of
    the provider, and is refused when its content is not the content that was read. Returns the
    refusal, when the release was refused now.

    :param registry: The registry.
    :param github: The GitHub client.
    :param work: The work folder, which keeps the archive of the release.
    :param provider: The provider.
    :param release: A release whose tag names a version of the provider.
    :raises OSError: The text or the commit of the release could not be read, or the archive could
        not be downloaded.
    """
    domain = provider.file.domain
    version = release_version(release.tag, provider.file.tag_prefix)
    assert version is not None
    if version in provider.refused:
        return None
    if (known := provider.versions.get(version)) is not None:
        if known.prerelease and not release.prerelease:
            return _promote(registry, github, provider, release, known)
        return None
    archive = archive_path(work, domain, version)
    admission = provider.file.admission_reading
    # the reading of the admission counts for the first version only, not one a later change of
    # the provider.json names
    if provider.versions or (admission is not None and admission.version != version):
        admission = None
    notes = release_notes(github.release_body(provider.file.repository, release.tag))
    try:
        github.download_archive(provider.file.repository, release.commit, archive)
        add_version(
            registry,
            domain,
            version,
            archive,
            tag=release.tag,
            commit=release.commit,
            released=_released(release),
            reading=admission,
            notes=notes,
            prerelease=release.prerelease,
        )
    except (ArchiveTooLargeError, CommandError, InvalidRegistryError) as err:
        problems = err.problems if isinstance(err, InvalidRegistryError) else [str(err)]
        # the path of the archive in the work folder means nothing to the maintainer
        problems = [problem.removeprefix(f"{archive}: ") for problem in problems]
        return _refuse(registry, domain, version, release, "\n".join(problems))
    print(f"{domain} {release.tag}: added version {version}")
    return None


def release_notes(body: str) -> str | None:
    """
    Return the notes a version file records of the text of a release; None when it is empty.

    Line ends become plain newlines, and a text longer than MAX_NOTES characters is cut to that
    length, ending in an ellipsis.

    :param body: The text of the GitHub release.
    """
    # a release can hold what plain JSON cannot
    notes = body.replace("\r\n", "\n").strip().encode(errors="replace").decode()
    if len(notes) > MAX_NOTES:
        notes = f"{notes[: MAX_NOTES - 1]}…"
    return notes or None


def download_archives(
    registry: Registry,
    github: GitHub,
    work: Path,
    domains: Collection[str],
    checked: Collection[tuple[str, str]] | None = None,
) -> None:
    """
    Download the archive of every version of some providers the check step or the read step needs.

    The read step needs each version it reads and the version it is read against. An archive in
    the work folder already is kept; one that cannot be downloaded is left out, and its version
    is checked or read in a later run.

    :param registry: The registry.
    :param github: The GitHub client.
    :param work: The work folder.
    :param domains: The providers whose archives are downloaded.
    :param checked: The versions the check step may check, as (domain, version); None for any.
    """
    needed = {
        (domain, version)
        for channel in registry.channels
        for domain, version in versions_to_check(registry, channel)
        if domain in domains and (checked is None or (domain, version) in checked)
    }
    needed |= {
        (planned.domain, version)
        for planned in versions_to_read(registry)
        if planned.domain in domains
        for version in (planned.version, planned.base)
        if version is not None
    }
    for domain, version in sorted(needed):
        if (path := archive_path(work, domain, version)).is_file():
            continue
        provider = registry.providers[domain]
        try:
            github.download_archive(
                provider.file.repository, provider.versions[version].commit, path
            )
        except OSError as err:
            print(f"warning: {domain} {version}: {err}", file=sys.stderr)


def repository_state(info: RepositoryInfo) -> RepositoryState:
    """
    Return what the report and the admission keep of a repository.

    :param info: The repository as GitHub answered it.
    """
    return RepositoryState(
        owner=info.owner,
        repository_id=info.repository_id,
        owner_id=info.owner_id,
        private=info.private,
        archived=info.archived,
        has_issues=info.has_issues,
        license=info.license,
    )


def _promote(
    registry: Registry, github: GitHub, provider: Provider, release: Release, known: VersionFile
) -> RefusedRelease | None:
    """
    Make a pre-release an ordinary version, or refuse its release when it is of another commit.

    :param registry: The registry.
    :param github: The GitHub client.
    :param provider: The provider.
    :param release: The release, no pre-release any more.
    :param known: The version file of the pre-release.
    :raises OSError: The text or the commit of the release could not be read.
    """
    domain = provider.file.domain
    if not release.commit:
        msg = "GitHub gives no commit for its tag"
        raise GitHubError(msg)
    if release.commit != known.commit:
        reason = (
            f"its commit is not the one that was read and checked as a pre-release, "
            f"{known.commit}: publish a new version"
        )
        return _refuse(registry, domain, known.version, release, reason)
    # the text of a pre-release is for who tests it, and is rewritten for everyone
    notes = release_notes(github.release_body(provider.file.repository, release.tag))
    write_version(registry, domain, replace(known, prerelease=False, notes=notes))
    print(f"{domain} {release.tag}: version {known.version} is no pre-release any more")
    return None


def _refuse(
    registry: Registry, domain: str, version: str, release: Release, reason: str
) -> RefusedRelease:
    """
    Record a release as refused and return the refusal.

    :param registry: The registry.
    :param domain: The domain of the provider.
    :param version: The version the release names.
    :param release: The release.
    :param reason: Why it is refused, of any length.
    """
    # a name in the archive can hold what plain JSON cannot
    reason = reason.encode(errors="replace").decode()
    if len(reason) > MAX_REFUSAL:
        reason = f"{reason[: MAX_REFUSAL - 1]}…"
    refused = RefusedRelease(
        version=version,
        tag=release.tag,
        commit=release.commit,
        released=_released(release),
        refused=format_date(now()),
        reason=reason,
        prerelease=release.prerelease,
    )
    refuse_release(registry, domain, refused)
    # every line of the log starts with the domain, whatever the reason holds
    for line in refused.reason.splitlines():
        print(f"{domain} {release.tag}: refused: {line}")
    return refused


def _released(release: Release) -> str:
    """Return when a release was published; now when GitHub gives no date the registry takes."""
    return release.published if is_date(release.published) else format_date(now())
