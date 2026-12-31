"""
The notices to the maintainers of a provider about what the team changed in the registry.

They are told when their provider is withdrawn, blocked or listed again, and when a version of it
is blocked, in an issue on the registry that mentions them.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING
from urllib.parse import quote

from registry.edit import CommandError
from registry.files import parse_model
from registry.formats import version_key
from registry.github import ACTIONS_LOGIN
from registry.markdown import literal_paragraph
from registry.models import ProviderFile, ProviderStatus
from registry.registry import PROVIDER_FILE, PROVIDERS_FOLDER
from registry.report import LABEL, MAX_MENTIONS, open_issues, subject

if TYPE_CHECKING:
    from pathlib import Path

    from registry.github import GitHub
    from registry.registry import Provider, Registry

# how the reason starts when a maintainer asked for the withdrawal, and so needs no notice
WITHDRAWN_BY_MAINTAINER = "Withdrawn by its maintainer"
# what the title of an issue says after the name of the provider, for the statuses that open one
_TITLES = {
    ProviderStatus.WITHDRAWN: "withdrawn from the community catalog",
    ProviderStatus.BLOCKED: "blocked in the community catalog",
}
# what an address keeps in a link: not a parenthesis, which could end the link
_ADDRESS_CHARACTERS = "%/:?#[]@!$&'*+,;="


@dataclass(frozen=True, slots=True)
class Notice:
    """What the maintainers of a provider are to hear."""

    provider: Provider
    # the GitHub handles of the maintainers
    maintainers: list[str]
    # its new status, None when that did not change
    status: ProviderStatus | None
    # the versions that became blocked, the lowest first
    blocked: list[str]


def build_notices(registry: Registry, before: str) -> list[Notice]:
    """
    Return what the maintainers of each provider are to hear about the changes since a commit.

    There is no notice for a provider that is new since then, nor for one that was withdrawn
    because its maintainer asked for that.

    :param registry: The registry as it is now, in its git checkout.
    :param before: The commit.
    :raises CommandError: The commit, or a provider.json at it, cannot be read.
    """
    # M leaves out the files of providers that are new or gone
    changed = _git(
        registry.root, "diff", "--name-only", "--diff-filter=M", before, "--", PROVIDERS_FOLDER
    )
    paths = changed.decode().splitlines()
    notices: list[Notice] = []
    for domain, provider in sorted(registry.providers.items()):
        path = f"{PROVIDERS_FOLDER}/{domain}/{PROVIDER_FILE}"
        if path not in paths:
            continue
        try:
            old = parse_model(_git(registry.root, "show", f"{before}:{path}"), ProviderFile)
        except ValueError as err:
            msg = f"{path} at {before}: {err}"
            raise CommandError(msg) from err
        file = provider.file
        status = file.status if file.status != old.status else None
        blocked = sorted(file.blocked_versions.keys() - old.blocked_versions, key=version_key)
        asked = status == ProviderStatus.WITHDRAWN and (file.reason or "").startswith(
            WITHDRAWN_BY_MAINTAINER
        )
        if (status is not None or blocked) and not asked:
            # the code owners are those of the newest version on offer, which this push may block
            offered = replace(file, blocked_versions=old.blocked_versions)
            maintainers = replace(provider, file=offered).maintainers()
            notices.append(Notice(provider, maintainers, status, blocked))
    return notices


def post_notice(notice: Notice, github: GitHub, repository: str) -> str | None:
    """
    Tell the maintainers of a provider what changed.

    A withdrawal or a block opens an issue that mentions them, or is a comment on the open one,
    which is closed once the provider is listed again. A blocked version of a provider that keeps
    its status is a comment on its open issue of the release pipeline, or else opens an issue that
    is closed at once. Returns what was done, or None when there was nothing to tell.

    :param notice: The notice.
    :param github: A client whose token may write issues on the registry.
    :param repository: The repository of the registry, as owner/name.
    :raises OSError: GitHub refused a request.
    """
    file = notice.provider.file
    issue = _open_issue(file.domain, github, repository)
    if notice.status in _TITLES:
        text = _status_text(file)
        if issue is not None:
            github.add_comment(repository, issue, text)
            return f"#{issue}: {notice.status}"
        body = f"{_marker(file.domain)}\n{text}"
        _, url = _create_issue(notice, _TITLES[notice.status], body, github, repository)
        return url
    blocked = _blocked_text(file, notice.blocked) if notice.blocked else ""
    if notice.status == ProviderStatus.LISTED and issue is not None:
        listed = (
            f"The Music Assistant team listed `{file.domain}` in the community catalog again, so "
            "this issue is closed. Servers are offered its newest release once that has passed "
            "the checks and the reading."
        )
        github.add_comment(repository, issue, f"{listed}\n\n{blocked}" if blocked else listed)
        github.close_issue(repository, issue)
        return f"#{issue}: closed"
    if not blocked:
        return None
    text = (
        f"{blocked}\n\n### What to do\n\nPublish a release that solves this, unless there is one "
        "already. If the block is wrong, say so in this issue."
    )
    release_issue = open_issues(github, repository).get(file.domain)
    if isinstance(release_issue, OSError):
        raise release_issue
    if release_issue is not None:
        github.add_comment(repository, release_issue.number, text)
        return f"#{release_issue.number}: a version is blocked"
    body = (
        f"<!-- release-check blocked: {file.domain} -->\n{text} Nothing waits on this issue, so "
        "it is closed at once."
    )
    title = "a version is blocked in the community catalog"
    number, url = _create_issue(notice, title, body, github, repository)
    github.close_issue(repository, number)
    return f"{url}: closed"


def _git(root: Path, *args: str) -> bytes:
    """
    Return what a git command prints.

    :param root: The folder of the checkout.
    :param args: The command and its arguments.
    :raises CommandError: The command failed.
    """
    command = ["git", *args]
    run = subprocess.run(command, cwd=root, capture_output=True, check=False)  # noqa: S603 - always git
    if run.returncode:
        msg = f"git {args[0]}: {run.stderr.decode(errors='replace').strip()}"
        raise CommandError(msg)
    return run.stdout


def _marker(domain: str) -> str:
    """Return the first line of the issue about the status of a provider, unlike the pipeline's."""
    return f"<!-- release-check status: {domain} -->"


def _open_issue(domain: str, github: GitHub, repository: str) -> int | None:
    """Return the number of the open issue about the status of a provider, None without one."""
    for issue in github.issues(repository, LABEL):
        # only what the workflow's own account wrote counts
        if issue.author == ACTIONS_LOGIN and issue.body.startswith(_marker(domain)):
            return issue.number
    return None


def _create_issue(
    notice: Notice, title: str, body: str, github: GitHub, repository: str
) -> tuple[int, str]:
    """Open an issue that mentions the maintainers of a provider; return its number and address."""
    mentions = " ".join(f"@{handle}" for handle in notice.maintainers[:MAX_MENTIONS])
    return github.create_issue(
        repository, f"{subject(notice.provider)}: {title}", f"{body}\n\n{mentions}\n", [LABEL]
    )


def _status_text(file: ProviderFile) -> str:
    """Return what the withdrawal or the block of a provider means, why, and what lifts it."""
    if file.status == ProviderStatus.BLOCKED:
        effect = (
            f"The Music Assistant team blocked `{file.domain}` in the community catalog. It is "
            "not offered in the Marketplace, and where it is installed, it stops loading at the "
            "next daily check of the server, which tells the administrator why. Its settings and "
            "library items are kept."
        )
    else:
        effect = (
            f"The Music Assistant team withdrew `{file.domain}` from the community catalog. It is "
            "not offered in the Marketplace; where it is installed, it works as before."
        )
    reason = literal_paragraph(file.reason or "")
    if file.reason_url is not None:
        reason += f"\n\n[More about it]({quote(file.reason_url, safe=_ADDRESS_CHARACTERS)})"
    return (
        f"{effect}\n\n### Why\n\n{reason}\n\n### What to do\n\nTo have it listed again, publish a "
        "release that solves this and say so in this issue. A person of the Music Assistant team "
        "then lists it, and the release is checked and read before servers get it. If the reason "
        "is wrong, say so here as well. This issue closes by itself once the provider is listed "
        "again."
    )


def _blocked_text(file: ProviderFile, versions: list[str]) -> str:
    """Return which versions of a provider became blocked, each with why, and what that means."""
    what = "a version" if len(versions) == 1 else "versions"
    items = "\n".join(
        f"- Version {version}: {literal_paragraph(file.blocked_versions[version])}"
        for version in versions
    )
    return (
        f"The Music Assistant team blocked {what} of `{file.domain}` in the community catalog:\n\n"
        f"{items}\n\nNo server loads a blocked version. A server that has it installed switches "
        "to the version the catalog offers, once there is one."
    )
