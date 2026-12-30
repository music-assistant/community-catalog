"""
The report step: one issue on the registry for each provider whose releases need attention.

Also one issue for each channel whose checks cannot run, and one while versions wait too long for
their reading, for the maintainers of the registry.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING

from registry.formats import channel_name, format_date, version_key
from registry.github import ACTIONS_LOGIN
from registry.markdown import code_block, code_span
from registry.models import (
    ChannelReport,
    Failure,
    NewestVersion,
    ProviderReport,
    ProviderStatus,
    Rule,
    UnreadReport,
    UnreadVersion,
    Verdict,
    VersionAdvice,
)
from registry.pipeline import MAX_READINGS_PER_RUN, waits_for_reading

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping, Sequence
    from datetime import datetime

    from registry.github import GitHub, IssueInfo
    from registry.models import (
        ChannelResults,
        CheckResult,
        FetchReport,
        Reading,
        ReadingResult,
        ReadingResults,
        RefusedRelease,
        VersionFile,
        VersionResult,
    )
    from registry.registry import Provider, Registry

# the label of the issues of the release pipeline
LABEL = "release-check"
README_URL = "https://github.com/music-assistant/community-catalog#releasing-updates"
CHANGE_FORM_URL = (
    "https://github.com/music-assistant/community-catalog/issues/new?template=report-provider.yml"
)
RULES_URL = "https://github.com/music-assistant/.github/blob/main/COMMUNITY_CATALOG_RULES.md"
# the most maintainers a new issue mentions
MAX_MENTIONS = 10
# the most findings, or files, of one reading a post shows
MAX_FINDINGS = 10
# a version of a listed provider that still waits for its reading this long after its release,
# on its third night, goes into the issue about the versions that wait for their reading
UNREAD_AFTER = timedelta(days=2)
# the most of those versions that issue lists
MAX_UNREAD = 50
# each line of the rules in the words of the rules page, following "it may"
RULES = {
    Rule.NO_RIGHTS: "give access to music the user has no right to",
    Rule.COPY_PROTECTION: (
        "get around copy protection to give more than the service's own app gives the user's "
        "account"
    ),
    Rule.KEEPS_MUSIC: "download or export music to keep it",
    Rule.HANDS_OUT_MUSIC: (
        "hand out tracks of a music service, as a file or by the address they come from, "
        "instead of a stream at playback speed"
    ),
    Rule.HARMS_USER: (
        "harm the user, by sending their data elsewhere, by loading code while it runs, or by "
        "doing what its description does not mention"
    ),
    Rule.STEERS_ASSISTANT: (
        "offer AI assistants tools whose description or results do more than describe the tool "
        "and report what it did"
    ),
    Rule.SHARED_LOAD: (
        "put more load on online services than Music Assistant itself does, such as a "
        "background job whose requests grow with the library"
    ),
    Rule.FETCHES_UNPLAYED: (
        "fetch music without playing it, such as to analyse it in advance, which Music Assistant "
        "does itself"
    ),
    Rule.PATCHES_SERVER: (
        "replace or wrap code of the Music Assistant server, or of a provider that ships with it, "
        "while it runs"
    ),
    Rule.USES_INTERNALS: (
        "use internal code of the Music Assistant server, or of a provider that ships with it, "
        "which can change in any release"
    ),
    Rule.LOADS_PROVIDERS: (
        "mainly exist to load other providers, or lists of sources, from outside the community "
        "catalog"
    ),
    Rule.ADDRESSES_READER: "address whoever reads the release, such as a reviewer or an AI",
    Rule.UNCLEAR: "do what the reading cannot tell from the code, such as obfuscated code",
}
# GitHub takes 65536 characters in an issue or a comment, counted as UTF-16
_MAX_TEXT = 65_536
# the failures of one post share at most this much of the end of their output
_MAX_OUTPUT = 40_000
# the first line of an issue or comment of the pipeline: the domain and the keys of its failures
_MARKER = re.compile(r"<!-- release-check: ([a-z][a-z0-9_]*)((?:; [a-z0-9. ]+)*) -->")
# the first line of an issue of the pipeline about a channel whose checks cannot run; an open
# issue may still name it with "line", which its next update replaces
_CHANNEL_MARKER = re.compile(r"<!-- release-check (?:channel|line): ([a-z0-9.]+) -->")
# the first line of the issue of the pipeline about the versions that wait for their reading
_UNREAD_MARKER = "<!-- release-check unread -->"
# a manifest name a title shows; any other name is left out of the title
_TITLE_NAME = re.compile(r"[\w .,()&'+-]{1,60}")


@dataclass(frozen=True, slots=True)
class OpenIssue:
    """The open issue of the pipeline for a provider."""

    number: int
    # the keys of the failures and advice it tells, in its text and in the comments of the
    # pipeline
    keys: frozenset[str]


def build_reports(
    registry: Registry,
    fetched: FetchReport,
    results: list[ChannelResults],
    readings: Sequence[ReadingResult] = (),
) -> list[ProviderReport]:
    """
    Return the report of every provider: its failures in this run not settled, and its state.

    The failures are the releases refused in this run, the versions that failed a check, the
    versions the reading held in this run and a repository that is not the admitted one. A failure
    is settled when is_settled says so. A version that is too new for a channel did not fail there.
    A channel whose checks could not run in this run counts as not tested, and a light run tests no
    channel for a version it did not check.
    The report also holds the advice of the readings in this run.

    :param registry: The registry, with the refused releases of the fetch step.
    :param fetched: What the fetch step found.
    :param results: The results of the check step, as read_results returns them.
    :param readings: The readings of the read step in this run, as read_readings returns them.
    """
    unavailable = {
        channel.channel
        for channel in build_channel_reports(registry, results)
        if channel.reason is not None
    }
    channels = sorted(name for name, config in registry.channels.items() if not config.frozen)
    tested = [channel for channel in channels if channel not in unavailable]
    checked = {(entry.domain, entry.version) for entry in fetched.taken} if fetched.light else None
    checks: dict[tuple[str, str, str], CheckResult | VersionResult] = {
        (domain, version, channel): check
        for domain, provider in registry.providers.items()
        for version, file in provider.versions.items()
        for channel, check in file.checks.items()
    }
    verdicts: dict[tuple[str, str], Verdict] = {
        (domain, version): file.reading.verdict
        for domain, provider in registry.providers.items()
        for version, file in provider.versions.items()
        if file.reading is not None
    }
    failures: dict[str, list[Failure]] = {}
    for refused in fetched.refused:
        if refused.domain in registry.providers:
            provider = registry.providers[refused.domain]
            failures.setdefault(refused.domain, []).append(_refusal(provider, refused.version))
    for file in results:
        for result in file.results:
            if result.unavailable:
                continue
            checks[result.domain, result.version, file.channel] = result
            failed = file.channel in tested and not (result.passed or result.too_new)
            if failed and result.domain in registry.providers:
                provider = registry.providers[result.domain]
                failure = _check_failure(provider, file.channel, result)
                failures.setdefault(result.domain, []).append(failure)
    advice: dict[str, list[VersionAdvice]] = {}
    for read in readings:
        verdicts[read.domain, read.version] = read.reading.verdict
        if read.domain not in registry.providers:
            continue
        provider = registry.providers[read.domain]
        if read.reading.verdict is Verdict.HOLD:
            failures.setdefault(read.domain, []).append(_hold(provider, read))
        if read.reading.advice:
            advice.setdefault(read.domain, []).append(_advice(provider, read))

    def newest_version(
        provider: Provider, versions: Mapping[str, VersionFile | RefusedRelease]
    ) -> NewestVersion:
        if not versions:
            return NewestVersion(
                version=None, channels=[], tested=[], passed=[], reading_passed=False
            )
        domain, outcomes = provider.file.domain, []
        counted = _counted_versions(domain, versions, channels, checks)
        for version in sorted(counted, key=version_key):
            was_checked = checked is None or (domain, version) in checked
            own_tested = [name for name in counted[version] if was_checked and name in tested]
            # a refused release passed no channel, also when the pre-release it was did
            own_passed = [] if version in provider.refused else own_tested
            outcomes.append(
                NewestVersion(
                    version=version,
                    channels=counted[version],
                    tested=own_tested,
                    passed=[
                        channel
                        for channel in own_passed
                        if (check := checks.get((domain, version, channel))) is not None
                        and check.passed
                    ],
                    reading_passed=verdicts.get((domain, version)) is Verdict.PASS,
                )
            )
        *older, result = outcomes
        result.older = older
        return result

    reports: list[ProviderReport] = []
    for domain, provider in sorted(registry.providers.items()):
        # the ordinary release of a pre-release can be refused, and then stands for the version
        versions: dict[str, VersionFile | RefusedRelease] = {
            **provider.versions,
            **provider.refused,
        }
        ordinary = {version: file for version, file in versions.items() if not file.prerelease}
        prereleases = versions.keys() - ordinary.keys()
        state = fetched.repositories.get(provider.file.repository)
        ids = (provider.file.repository_id, provider.file.owner_id)
        report = ProviderReport(
            domain=domain,
            subject=_subject(provider),
            maintainers=provider.maintainers()[:MAX_MENTIONS],
            failures=[],
            newest=newest_version(provider, ordinary),
            newest_of_all=newest_version(provider, versions),
            admitted=state is not None and (state.repository_id, state.owner_id) == ids,
            cleared=sorted(provider.file.cleared_versions, key=version_key),
            blocked=sorted(provider.file.blocked_versions, key=version_key),
            prereleases=sorted(prereleases, key=version_key),
            advice=advice.get(domain, []),
        )
        found = failures.get(domain, [])
        if state is not None and not report.admitted:
            found.insert(0, _repository_failure(provider, state.repository_id, state.owner_id))
        report.failures = [failure for failure in found if not is_settled(report, failure.key)]
        reports.append(report)
    return reports


def is_settled(report: ProviderReport, key: str) -> bool:
    """
    Return whether a failure of a provider no longer needs its maintainers.

    A version the reading held is settled once a registry maintainer cleared or blocked it. Else a
    failure is settled when the newest version passed on a tested channel, and also on the channel
    of a failed check, unless that channel is not tested in this run; for a version the reading
    held, the newest version must also have passed the reading; for a repository that was not the
    admitted one, GitHub must give the admitted one again. A pre-release counts as the newest
    version only for the failures of pre-releases. A channel the newest version is too new for is
    as one that is not tested, unless the highest version for it was released after a higher one: it
    then settles the failed checks on the channel, and the holds and refusals of the versions up to
    it.

    :param report: The report of the provider.
    :param key: The key of the failure.
    """
    newest = _newest_for(report, key)
    kind, *rest = key.split(" ")
    match kind, rest:
        case "hold", [version] if version in report.cleared or version in report.blocked:
            return True
        case "check", [_, channel]:
            settled = channel in newest.passed or channel not in newest.tested
        case "refused", [_]:
            settled = True
        case "hold", [_]:
            settled = newest.reading_passed
        case "repository", [_, _]:
            settled = report.admitted
        case _:
            settled = False
    return bool(newest.passed) and settled


def build_channel_reports(registry: Registry, results: list[ChannelResults]) -> list[ChannelReport]:
    """
    Return whether the checks could run, for every tested channel with results in this run.

    :param registry: The registry.
    :param results: The results of the check step, as read_results returns them.
    """
    reports: dict[str, ChannelReport] = {}
    for file in results:
        if (config := registry.channels.get(file.channel)) is None or config.frozen:
            continue
        report = reports.setdefault(file.channel, ChannelReport(channel=file.channel))
        for result in file.results:
            if result.unavailable and report.reason is None:
                report.reason, report.output = result.reason, result.output
    return [reports[channel] for channel in sorted(reports)]


def open_issues(github: GitHub, repository: str) -> dict[str, OpenIssue | OSError]:
    """
    Return the open issue of the pipeline of each provider, by domain.

    Only what the pipeline's own account wrote counts, so nobody can settle or hide a failure by
    writing its key. A provider whose issue could not be read this time gets the error instead.

    :param github: A client.
    :param repository: The repository of the registry, as owner/name.
    :raises OSError: The issues could not be listed.
    """
    result: dict[str, OpenIssue | OSError] = {}
    for issue in sorted(github.issues(repository, LABEL), key=lambda issue: issue.number):
        if issue.author != ACTIONS_LOGIN or (told := _marker(issue.body)) is None:
            continue
        domain, keys = told
        if domain in result:
            continue
        try:
            comments = github.comments(repository, issue.number)
        except OSError as err:
            result[domain] = err
            continue
        for comment in comments:
            if comment.author == ACTIONS_LOGIN and (more := _marker(comment.body)) is not None:
                keys |= more[1]
        result[domain] = OpenIssue(issue.number, keys)
    return result


def post_report(
    report: ProviderReport, issue: OpenIssue | None, github: GitHub, repository: str
) -> str | None:
    """
    Tell the maintainers of a provider about its new failures, or close its issue once settled.

    Without an open issue, new failures open one that mentions the maintainers. With one, they
    are added as a comment, and an issue whose failures are all settled is closed. New advice
    goes with the new failures; without them, it is a comment on the open issue, or else opens an
    issue that is closed at once. Returns what was done, or None when nothing was.

    :param report: The report of the provider.
    :param issue: The open issue of the pipeline for the provider.
    :param github: A client whose token may write issues on the registry.
    :param repository: The repository of the registry, as owner/name.
    :raises GitHubError: GitHub refused a request.
    """
    told = issue.keys if issue is not None else frozenset()
    new = [failure for failure in report.failures if failure.key not in told]
    advice = [item for item in report.advice if item.key not in told]
    if issue is None:
        if not new:
            return _post_advice(report, advice, github, repository) if advice else None
        mentions = " ".join(f"@{handle}" for handle in report.maintainers)
        # the checks did not fail when only the reading held a release
        held = all(failure.key.startswith("hold ") for failure in new)
        if held:
            # a hold waits for a person of the team, who says what is needed
            fix = (
                "Nothing for now: a person of the Music Assistant team reads the release and says "
                "here if anything is needed. "
            )
        elif any(failure.key.split(" ", 1)[0] in {"check", "refused"} for failure in new):
            fix = "Publish a new release that fixes this. A refused release is not tried again. "
        else:
            fix = ""
        ordinary = any(not _names_prerelease(report, failure.key) for failure in new)
        counted = " that is no pre-release" if report.prereleases and ordinary else ""
        accepted = "when the team accepts or blocks the release, or " if held else ""
        passes = _passes([failure.key for failure in new])
        body = _fit(
            lambda room: (
                f"{_marker_line(report.domain, [*new, *advice])}\n"
                f"The Music Assistant community catalog checks the releases of `{report.domain}`. "
                f"This needs the attention of its maintainers:\n\n{_failures(new, room)}"
                f"{_advice_sections(advice)}"
                f"### What to do\n\n{fix}[Releasing updates]({README_URL}) tells how releases are "
                f"checked. This issue closes {accepted}by itself once the newest release"
                f"{counted} passes {passes}.\n\n{mentions}\n"
            )
        )
        outcome = "a release needs a closer look" if held else "release checks failed"
        _, url = github.create_issue(repository, f"{report.subject}: {outcome}", body, [LABEL])
        return url
    if new or advice:
        body = _fit(
            lambda room: (
                f"{_marker_line(report.domain, [*new, *advice])}\n"
                f"{_failures(new, room) if new else ''}{_advice_sections(advice)}"
            )
        )
        github.add_comment(repository, issue.number, body)
    if new:
        return f"#{issue.number}: {len(new)} new failure(s)" + (" and advice" if advice else "")
    # advice settles nothing, so it keeps no issue open
    failed = [key for key in told if not key.startswith("advice ")]
    if all(is_settled(report, key) for key in failed):
        github.add_comment(repository, issue.number, _closing(report, failed))
        github.close_issue(repository, issue.number)
        return f"#{issue.number}: {'advice, ' if advice else ''}closed"
    return f"#{issue.number}: advice" if advice else None


def open_channel_issues(github: GitHub, repository: str) -> dict[str, IssueInfo]:
    """
    Return the open issue of the pipeline about each channel whose checks cannot run, by channel.

    Only what the pipeline's own account wrote counts.

    :param github: A client.
    :param repository: The repository of the registry, as owner/name.
    :raises OSError: The issues could not be listed.
    """
    result: dict[str, IssueInfo] = {}
    for issue in sorted(github.issues(repository, LABEL), key=lambda issue: issue.number):
        found = _CHANNEL_MARKER.fullmatch(issue.body.split("\n", 1)[0])
        if issue.author == ACTIONS_LOGIN and found is not None:
            result.setdefault(found[1], issue)
    return result


def post_channel_report(
    report: ChannelReport, issue: IssueInfo | None, github: GitHub, repository: str
) -> str | None:
    """
    Tell the maintainers of the registry that the checks cannot run on a channel.

    A channel whose checks cannot run gets an issue, whose text is kept up to date while they
    cannot; once they run again, the issue is closed. Returns what was done, or None when
    nothing was.

    :param report: The report of the channel.
    :param issue: The open issue of the pipeline about the channel.
    :param github: A client whose token may write issues on the registry.
    :param repository: The repository of the registry, as owner/name.
    :raises GitHubError: GitHub refused a request.
    """
    channel = report.channel
    name = channel_name(channel)
    if report.reason is None:
        if issue is None:
            return None
        text = f"The checks run on {name} again, so this issue is closed."
        github.add_comment(repository, issue.number, text)
        github.close_issue(repository, issue.number)
        return f"#{issue.number}: closed"
    failure = Failure(
        key=f"channel {channel}",
        heading=f"The checks cannot run in the server image of {name}",
        text=(
            f"The checks of every version stopped in the server image of {name}, before any "
            f"provider code ran:\n\n{code_block(report.reason)}\n"
            f"Until this is fixed, no version gets a new result on {name}: servers on {name} are "
            "offered only the versions that passed there before. The maintainers of the "
            "providers are not told about this."
        ),
        output=report.output if report.output != report.reason else None,
    )
    body = _fit(
        lambda room: (
            f"<!-- release-check channel: {channel} -->\n"
            f"The Music Assistant community catalog cannot check releases on {name}. "
            f"This needs the attention of the maintainers of the catalog:\n\n"
            f"{_failures([failure], room)}### What to do\n\n"
            "Make the checks of the catalog run in the server image of this channel again. This "
            "issue is kept up to date while the checks cannot run, and closes by itself once "
            f"they run on {name} again.\n"
        )
    )
    if issue is None:
        title = f"The release checks cannot run on {name}"
        _, url = github.create_issue(repository, title, body, [LABEL])
        return url
    if issue.body == body:
        return None
    github.update_issue(repository, issue.number, body)
    return f"#{issue.number}: updated"


def build_unread_report(
    registry: Registry, readings: ReadingResults, now: datetime
) -> UnreadReport:
    """
    Return the versions of listed providers that still wait for their reading on their third night.

    Those are the versions that wait for their reading, as waits_for_reading says, that passed the
    checks on a channel, were released more than UNREAD_AFTER ago and were not read in this run,
    each with why the read step did not read it in this run.

    :param registry: The registry, with the files of the fetch step.
    :param readings: What the read step read in this run, as read_readings returns it.
    :param now: When the report is made.
    """
    read = {(result.domain, result.version) for result in readings.results}
    reasons = {(entry.domain, entry.version): entry.reason for entry in readings.unread}
    # dates in the one format of the registry compare as text
    released_before = format_date(now - UNREAD_AFTER)
    return UnreadReport(
        versions=[
            UnreadVersion(domain=domain, version=version, reason=reasons.get((domain, version)))
            for domain, provider in sorted(registry.providers.items())
            if provider.file.status == ProviderStatus.LISTED
            for version in sorted(waits_for_reading(provider), key=version_key)
            if (domain, version) not in read
            and provider.versions[version].released < released_before
            and any(check.passed for check in provider.versions[version].checks.values())
        ]
    )


def open_unread_issue(github: GitHub, repository: str) -> IssueInfo | None:
    """
    Return the open issue of the pipeline about the versions that wait for their reading, if any.

    Only what the pipeline's own account wrote counts.

    :param github: A client.
    :param repository: The repository of the registry, as owner/name.
    :raises OSError: The issues could not be listed.
    """
    for issue in sorted(github.issues(repository, LABEL), key=lambda issue: issue.number):
        if issue.author == ACTIONS_LOGIN and issue.body.split("\n", 1)[0] == _UNREAD_MARKER:
            return issue
    return None


def post_unread_report(
    report: UnreadReport, issue: IssueInfo | None, github: GitHub, repository: str
) -> str | None:
    """
    Tell the maintainers of the registry about the versions that wait too long for their reading.

    While versions wait, an issue lists them, and its text is kept up to date; once none waits,
    the issue is closed. Returns what was done, or None when nothing was.

    :param report: The versions that wait, as build_unread_report returns them.
    :param issue: The open issue of the pipeline about them.
    :param github: A client whose token may write issues on the registry.
    :param repository: The repository of the registry, as owner/name.
    :raises GitHubError: GitHub refused a request.
    """
    if not report.versions:
        if issue is None:
            return None
        text = "No version waits for its reading any more, so this issue is closed."
        github.add_comment(repository, issue.number, text)
        github.close_issue(repository, issue.number)
        return f"#{issue.number}: closed"
    not_tried = (
        f"not tried in the last run, which reads at most {MAX_READINGS_PER_RUN} versions and "
        "stops at a fault of its credentials or configuration"
    )
    shown = report.versions[:MAX_UNREAD]
    items = "".join(
        f"- {code_span(entry.domain)} {entry.version}: "
        f"{code_span(entry.reason) if entry.reason else not_tried}\n"
        for entry in shown
    )
    if more := len(report.versions) - len(shown):
        items += f"- And {more} more.\n"
    body = (
        f"{_UNREAD_MARKER}\n"
        "The Music Assistant community catalog has not read these versions against its rules by "
        "their third night, so servers are not offered them. This needs the attention of the "
        f"maintainers of the catalog:\n\n{items}\n### What to do\n\n"
        "Find out why the reading did not read them; the log of the last run of the release "
        "pipeline has more. A person may also read a version and accept it with `clear-version`. "
        "This issue is kept up to date while versions wait, and closes by itself once none does.\n"
    )
    if issue is None:
        _, url = github.create_issue(repository, "Versions wait for their reading", body, [LABEL])
        return url
    if issue.body == body:
        return None
    github.update_issue(repository, issue.number, body)
    return f"#{issue.number}: updated"


def describe_hold(reading: Reading) -> str:
    """
    Return what a reading that held a release found, to follow "The reading of <the release>".

    Its findings are shown as code, at most MAX_FINDINGS of them; a hold of the code gives its
    reason instead.

    :param reading: The reading, a hold.
    """
    shown = reading.findings[:MAX_FINDINGS]
    more = len(reading.findings) - len(shown)
    # without a summary, the code held the release instead of the model
    if reading.summary is None:
        files = ", ".join(code_span(finding.file) for finding in shown)
        files += f" and {more} more" if more else ""
        return f"could not judge it, because {reading.reason}{': ' if files else ''}{files}."
    items = []
    for finding in shown:
        line = f", line {finding.line}" if finding.line is not None else ""
        # a finding on a file the reading was not shown names no file
        where = f"In {code_span(finding.file)}{line}, it" if finding.file else "It"
        items.append(
            f"- {where} may {RULES[finding.rule]}:\n\n{code_block(finding.explanation, '  ')}"
        )
    if more:
        items.append(f"- And {more} more findings.\n")
    if not items:
        return "held it without naming what may cross a line of the rules."
    return f"found what may cross a line of the rules:\n\n{''.join(items).rstrip('\n')}"


def describe_advice(reading: Reading) -> str:
    """
    Return the advice of a reading as a Markdown list, its explanations shown as code.

    :param reading: The reading, with advice.
    """
    items = []
    for advice in reading.advice:
        line = f", line {advice.line}" if advice.line is not None else ""
        # advice on a file the reading was not shown names no file
        where = f"In {code_span(advice.file)}{line}" if advice.file else "Elsewhere"
        items.append(f"- {where}:\n\n{code_block(advice.explanation, '  ')}")
    return "".join(items).rstrip("\n")


def _check_failure(provider: Provider, channel: str, result: VersionResult) -> Failure:
    """Return the failure of a version that failed the checks on a channel."""
    version = result.version
    commit = provider.versions[version].commit
    name = channel_name(channel)
    if result.passed_before:
        heading = f"Version {version} no longer passes the checks on {name}"
        effect = (
            f"It passed before. Servers on {name} get the newest version that still passes "
            "there, if there is one."
        )
    else:
        heading = f"Version {version} does not pass the checks on {name}"
        effect = f"Servers on {name} are not offered this version."
    text = (
        f"Version {version} (commit `{commit}`) was checked in the server image of {name}, and "
        f"did not pass:\n\n{code_block(result.reason or '')}\n{effect}"
    )
    output = result.output if result.output and result.output != result.reason else None
    return Failure(
        key=f"check {version} {channel}",
        heading=heading,
        text=text,
        output=output,
    )


def _refusal(provider: Provider, version: str) -> Failure:
    """Return the failure of a release that was refused in this run."""
    release = provider.refused[version]
    text = (
        f"Release {code_span(release.tag)} (commit `{release.commit}`) could not become a "
        f"version:\n\n{code_block(release.reason)}\nThis release is not offered to any server "
        "and is not tried again."
    )
    if version in provider.versions:
        text += " Nothing changes for servers that get pre-releases."
    return Failure(key=f"refused {version}", heading=f"Release {version} was refused", text=text)


def _hold(provider: Provider, result: ReadingResult) -> Failure:
    """Return the failure of a version the reading held in this run, its findings shown as code."""
    version, reading = result.version, result.reading
    commit = provider.versions[version].commit
    read = f"its change since version {result.base}" if result.base is not None else "in full"
    intro = (
        f"Each new release is read by Claude, an AI model, against the [rules of the community "
        f"catalog]({RULES_URL}). The reading of version {version} (commit `{commit}`, {read})"
    )
    waits = (
        "A person of the Music Assistant team reads the release. Until then, servers are not "
        "offered it and keep the version they have."
    )
    # without a summary, the code held the release instead of the model
    if reading.summary is None:
        return Failure(
            key=f"hold {version}",
            heading=f"Version {version} could not be read against the catalog rules",
            text=f"{intro} {describe_hold(reading)}\n\n{waits}",
        )
    return Failure(
        key=f"hold {version}",
        heading=f"Version {version} may cross a line of the catalog rules",
        text=(
            f"{intro} {describe_hold(reading)}\n\nWhat the change does, in the words of the "
            f"reading:\n\n{code_block(reading.summary)}\n"
            f"{waits} If {'a finding' if reading.findings else 'the hold'} is wrong, say so in "
            "this issue."
        ),
    )


def _advice(provider: Provider, result: ReadingResult) -> VersionAdvice:
    """Return the advice of the reading on a version read in this run, its texts shown as code."""
    version = result.version
    commit = provider.versions[version].commit
    read = f"its change since version {result.base}" if result.base is not None else "in full"
    text = (
        f"Each new release is read by Claude, an AI model, against the [rules of the community "
        f"catalog]({RULES_URL}). The reading of version {version} (commit `{commit}`, {read}) also "
        "found code that may hold the event loop of the server. The server runs every provider in "
        "one event loop, so a provider that holds it for hundreds of milliseconds, with CPU-heavy "
        "work or blocking I/O, makes playback stutter on every player; such work belongs in "
        f"`asyncio.to_thread` or an executor.\n\n{describe_advice(result.reading)}\n\n"
        "This advice does not hold the release, and nothing waits on it."
    )
    return VersionAdvice(key=f"advice {version}", heading=f"Advice on version {version}", text=text)


def _repository_failure(provider: Provider, repository_id: int, owner_id: int) -> Failure:
    """Return the failure of a repository that has other ids than when it was admitted."""
    file = provider.file
    text = (
        f"The repository `{file.repository}` was transferred, or replaced by another one under the "
        "same name, so its releases are not checked until a registry maintainer updates the "
        "catalog. If you moved the repository, ask for the change with the form "
        f"[Report or change a provider]({CHANGE_FORM_URL}). GitHub gives it repository_id "
        f"{repository_id} and owner_id {owner_id}; the catalog admitted repository_id "
        f"{file.repository_id} and owner_id {file.owner_id}."
    )
    return Failure(
        key=f"repository {repository_id} {owner_id}",
        heading="The repository is not the one that was admitted",
        text=text,
    )


def _subject(provider: Provider) -> str:
    """Return what a title names: the name of the newest manifest when plain, and the domain."""
    domain = provider.file.domain
    highest = max(provider.versions, key=version_key, default=None)
    name = provider.versions[highest].manifest.get("name") if highest is not None else None
    if isinstance(name, str) and name == name.strip() and _TITLE_NAME.fullmatch(name):
        return f"{name} ({domain})"
    return domain


def _counted_versions(
    domain: str,
    versions: Mapping[str, VersionFile | RefusedRelease],
    channels: Iterable[str],
    checks: Mapping[tuple[str, str, str], CheckResult | VersionResult],
) -> dict[str, list[str]]:
    """
    Return the newest version and those that count in its place, with the channels each counts on.

    On a channel the newest version is too new for, that is the highest version for the channel,
    when it was released after a higher one.

    :param domain: The domain of the provider.
    :param versions: Its versions, with a version file or refused; at least one.
    :param channels: The channels that are not frozen, also those not tested in this run.
    :param checks: The result of each version, by domain, version and channel.
    """
    newest = max(versions, key=version_key)
    counted: dict[str, list[str]] = {newest: []}
    for channel in channels:
        suited = [
            version
            for version in versions
            if (check := checks.get((domain, version, channel))) is None or not check.too_new
        ]
        highest = max(suited, key=version_key, default=None)
        if highest is None:
            continue
        higher = [version for version in versions if version_key(version) > version_key(highest)]
        # one released before all of those is no longer looked after; dates compare as text
        if not higher or versions[highest].released > min(versions[x].released for x in higher):
            counted.setdefault(highest, []).append(channel)
    return counted


def _newest_for(report: ProviderReport, key: str) -> NewestVersion:
    """Return the version that settles the failure with a key once it is accepted."""
    newest = report.newest_of_all if _names_prerelease(report, key) else report.newest
    match key.split(" "):
        case ["check", _, channel]:
            return next((older for older in newest.older if channel in older.channels), newest)
        case ["refused" | "hold", failed]:
            for older in newest.older:
                if older.version is not None and version_key(failed) <= version_key(older.version):
                    return older
    return newest


def _names_prerelease(report: ProviderReport, key: str) -> bool:
    """Return whether the failure with a key is one of a pre-release."""
    return not set(report.prereleases).isdisjoint(key.split(" "))


def _fit(render: Callable[[int], str]) -> str:
    """
    Return the text of a post with as much output as GitHub takes in it.

    :param render: Returns the text with at most this many characters of output.
    """
    room = _MAX_OUTPUT
    # the fences grow with the output, so the whole text is measured
    while len((text := render(room)).encode("utf-16-le")) // 2 > _MAX_TEXT and room:
        room //= 2
    return text


def _failures(failures: list[Failure], room: int) -> str:
    """Return failures in Markdown, each under its heading, sharing the room for output."""
    share = room // len(failures)
    text = ""
    for failure in failures:
        text += f"### {failure.heading}\n\n{failure.text}\n\n"
        if failure.output:
            shown = failure.output[-share:] if share else ""
            summary = (
                "Output"
                if shown == failure.output
                else f"Output, shortened to its last {len(shown)} characters"
            )
            output = code_block(shown)
            text += f"<details><summary>{summary}</summary>\n\n{output}\n</details>\n\n"
    return text


def _advice_sections(advice: list[VersionAdvice]) -> str:
    """Return advice in Markdown, each under its heading."""
    return "".join(f"### {item.heading}\n\n{item.text}\n\n" for item in advice)


def _post_advice(
    report: ProviderReport, advice: list[VersionAdvice], github: GitHub, repository: str
) -> str:
    """
    Tell the maintainers of a provider without an open issue about advice, in an issue of its own.

    Nothing waits on advice, so the issue is closed as completed once it is opened. Its first
    line is not the one of the issue of a provider, so it never counts as one. Returns what was
    done.

    :param report: The report of the provider.
    :param advice: The advice to tell.
    :param github: A client whose token may write issues on the registry.
    :param repository: The repository of the registry, as owner/name.
    :raises GitHubError: GitHub refused a request.
    """
    keys = "; ".join([report.domain, *(item.key for item in advice)])
    mentions = " ".join(f"@{handle}" for handle in report.maintainers)
    body = (
        f"<!-- release-check advice: {keys} -->\n"
        "The Music Assistant community catalog has advice for the maintainers of "
        f"`{report.domain}`. Nothing waits on it, so this issue is closed at once.\n\n"
        f"{_advice_sections(advice)}{mentions}\n"
    )
    title = f"{report.subject}: advice on a release"
    number, url = github.create_issue(repository, title, body, [LABEL])
    github.close_issue(repository, number)
    return f"{url}: closed"


def _closing(report: ProviderReport, told: Iterable[str]) -> str:
    """
    Return the comment that closes the issue of a provider: what settled the failures it tells.

    :param report: The report of the provider.
    :param told: The keys of the failures the issue tells, all settled.
    """
    held = {key.removeprefix("hold ") for key in told if key.startswith("hold ")}
    blocked = sorted(held & set(report.blocked), key=version_key)
    cleared = sorted(held & set(report.cleared) - set(blocked), key=version_key)
    rest = [key for key in told if key.removeprefix("hold ") not in {*blocked, *cleared}]
    newest = {version for key in rest if (version := _newest_for(report, key).version)}
    done = [f"{_versions(sorted(newest, key=version_key))} passed {_passes(rest)}"] if rest else []
    done += [f"the team accepted {_versions(cleared)}"] if cleared else []
    done += [f"the team blocked {_versions(blocked)}"] if blocked else []
    text = ", and ".join(done)
    return f"{text[:1].upper()}{text[1:]}, so this issue is closed."


def _versions(versions: list[str]) -> str:
    """Return versions in words, such as version 1.0.0 or versions 1.0.0 and 1.1.0."""
    if len(versions) == 1:
        return f"version {versions[0]}"
    return f"versions {', '.join(versions[:-1])} and {versions[-1]}"


def _passes(keys: Iterable[str]) -> str:
    """Return what the newest version passes to settle failures: the checks, and the reading."""
    if any(key.startswith("hold ") for key in keys):
        return "the checks and the reading"
    return "the checks"


def _marker_line(domain: str, told: Sequence[Failure | VersionAdvice]) -> str:
    """Return the first line of a post of the pipeline, naming the failures and advice it tells."""
    return f"<!-- release-check: {'; '.join([domain, *(item.key for item in told)])} -->"


def _marker(body: str) -> tuple[str, frozenset[str]] | None:
    """
    Return the domain and the keys a post of the pipeline tells, or None for another text.

    Only the first line counts: the rest shows text of the provider.

    :param body: The text of the issue or comment.
    """
    if (found := _MARKER.fullmatch(body.split("\n", 1)[0])) is None:
        return None
    return found[1], frozenset(found[2].split("; ")[1:])
