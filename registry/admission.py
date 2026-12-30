"""The admission checks of a provider submitted with the issue form, and its pull request."""

from __future__ import annotations

import hashlib
import re
import tempfile
from dataclasses import dataclass, field, replace
from datetime import timedelta
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING

from registry import formats
from registry.checks import check_provider, reserved_reason
from registry.content import MANIFEST_FILE
from registry.edit import CommandError, now
from registry.fetch import newest_release, repository_state, take_release
from registry.files import dumps, loads, parse_model
from registry.formats import format_date, is_commit, release_version
from registry.github import ArchiveTooLargeError, GitHubError
from registry.markdown import code_block, code_span, github_link, literal_paragraph
from registry.models import (
    AdmissionReading,
    AdmissionReport,
    CheckPlan,
    Finding,
    ProviderFile,
    ReservedDomains,
    Verdict,
)
from registry.pipeline import make_plan, write_plan
from registry.registry import (
    PROVIDER_FILE,
    PROVIDERS_FOLDER,
    RESERVED_DOMAINS_FILE,
    InvalidRegistryError,
    load_registry,
)
from registry.report import describe_advice, describe_hold
from registry.reserved import add_moving
from registry.submission import (
    MOVE_FIELD,
    SUBMISSION_LABEL,
    Submission,
    SubmissionError,
    find_provider,
    parse_submission,
)

if TYPE_CHECKING:
    from datetime import datetime

    from registry.github import GitHub, IssueInfo, PullRequest, Release, RepositoryInfo
    from registry.models import ChannelResults, Reading, ReleaseProfile, VersionResult
    from registry.registry import Registry


class Outcome(StrEnum):
    """What became of the pull request of a submission in a run."""

    # a new pull request holds what this run checked, and read
    OPENED = "opened"
    # the open pull request holds what this run checked already, and its reading if any
    STANDS = "stands"
    # the checks did not pass, so nothing is proposed
    NOT_PASSED = "not-passed"
    # the issue was closed, or its text or label changed, while it was checked
    CLOSED = "closed"
    CHANGED = "changed"
    # another pull request uses the branch of the submission
    CONFLICT = "conflict"


@dataclass(frozen=True, slots=True)
class Proposal:
    """The pull request of a submission after a run."""

    outcome: Outcome
    # the pull request that holds what this run checked, or for a conflict the other one
    url: str | None = None
    # the open pull requests of other submissions of the same domain
    others: list[str] = field(default_factory=list)
    # the verdict of the reading the pull request shows; None when it shows none
    reading: Verdict | None = None
    # whether the pull request is merged by itself once it waited QUIET_TIME unstopped
    automatic: bool = False


@dataclass(frozen=True, slots=True)
class MergeResult:
    """What merge_admissions did with the pull request of a submission."""

    url: str
    # why it was not merged, None for one that was; for a failed one, the request that failed
    why: str | None
    # whether a request to GitHub about it failed, which fails the run
    failed: bool = False


# what the comment with the result on the issue starts with, to find it again
COMMENT_MARKER = "<!-- admission-checks -->"
# well below the 65536 characters GitHub allows in a comment or the body of a pull request
MAX_COMMENT_SIZE = 60_000
RULES_URL = "https://github.com/music-assistant/.github/blob/main/COMMUNITY_CATALOG_RULES.md"
FORM_URL = (
    "https://github.com/music-assistant/community-catalog/issues/new?template=submit-provider.yml"
)
# the branch of the pull request of a submission is this, its domain and its issue; a domain
# holds no hyphen
BRANCH_PREFIX = "admit/"
BASE_BRANCH = "main"
# where the code owners of a provider the server ships are read, for a move out of the server
SERVER_REPOSITORY = "music-assistant/server"
SERVER_BRANCH = "dev"
# the branches of the server whose providers are providers the server ships
SERVER_BRANCHES = ("dev", "stable")
SERVER_PROVIDERS = "music_assistant/providers"
# how long the pull request of a submission that is merged by itself waits for a registry
# maintainer to stop it
QUIET_TIME = timedelta(hours=6)
# the check main requires of a pull request, and the GitHub App that runs it: GitHub Actions
REQUIRED_CHECK = "Lint, types, tests and validation"
ACTIONS_APP_ID = 15368
_BRANCH = re.compile(rf"{BRANCH_PREFIX}([a-z][a-z0-9_]*)-([1-9][0-9]*)")
_TITLE = "## Technical admission checks"
_GITHUB_URL = "https://github.com"
_READING_TITLE = "## Reading against the catalog rules"
_CHECKS_MET = "The release met the technical admission requirements"
_HOLD_WARNING = (
    "> [!WARNING]\n"
    "> **Manual rules review required.** Merging the pull request overrides the hold and "
    "accepts this release."
)
# the second line of a pull request whose release was read: the verdict, and the domain, version
# and content hash of the release
_READING_MARKER = re.compile(
    r"<!-- admission-reading: (pass|hold) ([a-z][a-z0-9_]*) ([0-9]+\.[0-9]+\.[0-9]+) "
    r"([0-9a-f]{64}) -->"
)
# the third line of a pull request that is merged by itself: the digest of the text of the issue
# that was checked, the commit the bot made its branch point to, and the channels the release
# was checked on
_AUTOMATIC_MARKER = re.compile(
    r"<!-- automatic-admission: ([0-9a-f]{64}) ([0-9a-f]{40}) ([a-z0-9. ]+) -->"
)
# the comment of the bot on a pull request it merges by itself, which says why
_MERGED_MARKER = "<!-- admission-merged -->"
_MERGED = (
    "Admitted automatically: the reading found nothing against the "
    f"[rules of the community catalog]({RULES_URL}) in the release, which passed the checks on "
    "every channel it is for, and no registry maintainer stopped this pull request in the six "
    "hours after it opened."
)
# the next step of a submitter whose release the reading held, on the issue and in the pull request
_AFTER_HOLD = (
    "To have a new release checked and read, publish it, then close and reopen the submission "
    "issue. Otherwise a registry maintainer reads this release and decides."
)
_READ_AFTER_MERGE = (
    "Merged without a reading, the release pipeline reads the release once it takes it, after the "
    "merge."
)
# what happens next for a submission whose checks passed and that gets no pull request
_NOT_PROPOSED = {
    Outcome.CLOSED: f"{_CHECKS_MET}, but the issue was closed, so the submission is withdrawn.",
    Outcome.CHANGED: (
        f"{_CHECKS_MET}, but the issue changed while it was checked, so this result does not count."
    ),
}


def prepare_admission(
    root: Path, *, repository: str, issue: int, github: GitHub, work: Path
) -> AdmissionReport:
    """
    Run the admission checks of a submission that need GitHub, and take its latest release.

    The issue is read through the API, as data. The provider.json the submission leads to and
    the version file of the latest release are written into the registry at root, a scratch
    checkout, and the plan of the check step into the work folder. An issue that is no valid
    submission gets a report with the refusal, and nothing is checked.

    :param root: The root folder of the registry, a checkout of the commit the workflow runs.
    :param repository: The repository of the registry, which holds the issue, as owner/name.
    :param issue: The number of the issue.
    :param github: The GitHub client.
    :param work: The work folder, which keeps the archive of the release.
    :raises CommandError: The author of the issue is not a GitHub handle.
    :raises GitHubError: GitHub could not answer.
    """
    found = github.issue(repository, issue)
    report = AdmissionReport(
        checked=format_date(now()), findings=[], issue_digest=issue_digest(found.body)
    )
    if not formats.is_github_handle(found.author):
        msg = f"{found.author!r} is not a GitHub handle"
        raise CommandError(msg)
    try:
        report.findings = _prepare(root, report, found, issue=issue, github=github, work=work)
    except SubmissionError as err:
        report.refusal = str(err)
    # the release of a submission that failed a requirement is not checked: its code never runs
    admitted = report.version is not None and all(finding.passed for finding in report.findings)
    write_plan(make_plan(load_registry(root), work) if admitted else CheckPlan(channels={}), work)
    return report


def check_admission(
    registry: Registry,
    report: AdmissionReport | None,
    results: list[ChannelResults],
    *,
    run_url: str | None = None,
    proposal: Proposal | None = None,
    proposal_failed: bool = False,
) -> tuple[bool, str]:
    """
    Return whether every admission check passed, and the result in Markdown.

    The result is for the submitter and for the registry maintainer who decides: what was
    checked, and what happens next. The latest release passes when it passed on at least one
    channel that is tested. Everything the issue, the repository or the release holds is
    shown as code; the repository, the release and the commit link to GitHub.

    :param registry: The registry, for its channels.
    :param report: The admission checks of the prepare step, None when they could not run.
    :param results: The results of the check step, as read_results returns them.
    :param run_url: The address of the workflow run, to link to.
    :param proposal: What became of the pull request of the submission in this run; None when
        no run on main took care of it.
    :param proposal_failed: Whether the job that takes care of the pull request failed.
    """
    link = f"\n[The run of these checks]({run_url})\n" if run_url else ""
    if report is None:
        text = (
            "The checks could not finish. A registry maintainer runs them again; there is "
            "nothing for you to do."
        )
        return False, f"{_TITLE}\n\n{text}\n{link}"
    what = _what(report)
    if report.refusal is not None or report.domain is None:
        intro = "This issue is not a valid submission, so nothing was checked:"
        advice = (
            "Edit the issue to correct it; the checks then run again. The "
            f"[form]({FORM_URL}) says what each field holds."
        )
        refusal = code_block(report.refusal or "")
        return False, f"{_TITLE}\n\n{what}{intro}\n\n{refusal}\n{advice}\n{link}"
    rows = [_row(finding) for finding in report.findings]
    passed_on_a_channel = False
    # without every requirement met, the release is not checked on any channel
    if report.version is not None and all(finding.passed for finding in report.findings):
        by_channel = _by_channel(report, results)
        for channel, config in sorted(registry.channels.items()):
            if config.frozen:
                continue
            name = formats.channel_name(channel)
            if (result := by_channel.get(channel)) is None:
                rows.append(f"- ⚪ Not checked on {name}\n")
                continue
            if result.too_new:
                rows.append(f"- ⚪ Not for {name}: {code_span(result.reason or '')}\n")
                continue
            text = f"Passed on {name}" if result.passed else f"Failed on {name}"
            rows.append(_row(Finding(passed=result.passed, text=text, detail=result.reason)))
            passed_on_a_channel = passed_on_a_channel or result.passed
    passed = passed_on_a_channel and all(finding.passed for finding in report.findings)
    if passed:
        verdict = _proposal_verdict(proposal, proposal_failed=proposal_failed, run_url=run_url)
    else:
        verdict = (
            "The technical admission requirements were not met. Fix what failed, then edit "
            "this issue, or close and reopen it after you publish a new release; the checks "
            "then run again."
        )
    title = f"{_TITLE} for {code_span(report.domain)}"
    if report.moving:
        what += f"{_move_note(report.domain)}\n\n"
    return passed, f"{title}\n\n{what}{''.join(rows)}\n{verdict}\n{link}"


def admission_comment(result: str, run_url: str | None = None) -> str:
    """
    Return the result of check_admission as a comment or as the body of a pull request.

    A result too long for GitHub is replaced by where to find it.

    :param result: The result in Markdown.
    :param run_url: The address of the workflow run, whose summary holds the result.
    """
    if len(result) <= MAX_COMMENT_SIZE:
        return result
    run = f"[the run of these checks]({run_url})" if run_url else "the run of these checks"
    return f"{_TITLE}\n\nThe result is too long for a comment; it is in the summary of {run}.\n"


def propose_admission(  # noqa: PLR0915 - the steps of a proposal, in the order they must run
    registry: Registry,
    report: AdmissionReport | None,
    results: list[ChannelResults],
    *,
    repository: str,
    issue: int,
    author: str,
    run_url: str,
    github: GitHub,
    reading: Reading | None = None,
) -> Proposal:
    """
    Open the pull request that adds a provider whose checks passed, or close it.

    A pull request is never changed: it holds what one run checked, and the reading of its
    release when there is one, at the top. Its branch, admit/<domain>-<issue>, is made from main
    with only the provider.json, and the pull request is opened last, so an interrupted run
    leaves no pull request whose file and text disagree. An open pull request of the issue that
    holds the same provider.json and release stands, unless it has no reading and this run
    has one; any other is closed with a line that says why and its branch deleted, before a new
    one is made. A pull request is proposed only while the issue is open, labelled and holds the
    text that was checked, and never on a branch another pull request uses. A branch of the
    issue that no open pull request uses is deleted first. A pull request that merge_admissions
    may merge by itself says so, and stands only while this run would say the same of it.

    :param registry: The registry of main.
    :param report: The admission checks of the prepare step, None when they did not run.
    :param results: The results of the check step, as read_results returns them.
    :param repository: The repository of the registry, as owner/name.
    :param issue: The number of the issue of the submission.
    :param author: The account of the token, which opens the pull requests.
    :param run_url: The address of the workflow run.
    :param github: A client whose token may push branches, write pull requests and read issues.
    :param reading: The reading of the release in this run; None when it did not run.
    :raises CommandError: The provider cannot be added to main.
    :raises GitHubError: GitHub refused a request.
    """
    found = github.issue(repository, issue)
    pulls = [
        pull for pull in github.pull_requests(repository) if pull.head_repository == repository
    ]
    ours = [pull for pull in pulls if pull.author == author and _branch_issue(pull.branch) == issue]
    _delete_unused_branches(github, repository, issue, pulls)
    passed = check_admission(registry, report, results)[0]
    unchanged = (
        report is not None
        and report.issue_digest == issue_digest(found.body)
        and SUBMISSION_LABEL in found.labels
        and not found.pull_request
    )
    if not found.open:
        outcome, why = Outcome.CLOSED, f"Closed: #{issue} is closed."
    elif report is None:
        outcome = Outcome.NOT_PASSED
        why = f"Closed: the checks of #{issue} could not run in [this run]({run_url})."
    elif not unchanged:
        outcome = Outcome.CHANGED
        why = f"Closed: #{issue} changed while [this run]({run_url}) checked it."
    else:
        outcome = Outcome.NOT_PASSED
        why = f"Closed: the checks of #{issue} did not pass in [this run]({run_url})."
    if not (found.open and unchanged and passed) or report is None or report.provider is None:
        for pull in ours:
            _close(github, repository, pull, why)
        return Proposal(outcome)
    provider = report.provider
    _check_proposal(registry, provider, registry.reserved, moving=report.moving)
    branch = f"{BRANCH_PREFIX}{provider.domain}-{issue}"
    others = [
        pull.url
        for pull in pulls
        if pull not in ours
        and pull.branch != branch
        and _branch_domain(pull.branch) == provider.domain
    ]
    # nothing is written to a branch another pull request uses
    if taken := [pull for pull in pulls if pull.branch == branch and pull not in ours]:
        return Proposal(Outcome.CONFLICT, taken[0].url, others)
    marker = proposal_marker(provider, report)
    standing = _unless_stale(
        registry, github, repository, report, results, _standing(ours, branch, marker, reading)
    )
    for pull in ours:
        if pull is not standing:
            why = _replaced(pull, marker, reading, issue=issue, run_url=run_url)
            _close(github, repository, pull, why)
    if standing is not None:
        return Proposal(
            Outcome.STANDS,
            standing.url,
            others,
            pull_request_reading(standing.body),
            automatic=_automatic_line(standing.body) is not None,
        )
    if (base := github.branch_commit(repository, BASE_BRANCH)) is None:
        msg = f"{repository} has no branch {BASE_BRANCH}"
        raise GitHubError(msg)
    # main may have changed since the checkout: what is written is checked against the commit
    # the branch is made from
    reserved, blob = _reserved_at(github, repository, base)
    earlier, shown = _reading_shown(github, repository, report, reading)
    proposed = _with_reading(provider, report, shown, f"{_GITHUB_URL}/{repository}/issues/{issue}")
    _check_proposal(registry, proposed, reserved, moving=report.moving)
    moved = add_moving(reserved, provider.domain) if report.moving else reserved
    # the domain is validated; nothing a submission writes reaches a title or a commit message
    title = f"Admit {provider.domain}" + (", moved from the server" if report.moving else "")
    path = f"{PROVIDERS_FOLDER}/{provider.domain}/{PROVIDER_FILE}"
    github.set_branch(repository, branch, base)
    head = github.put_file(repository, branch, path, dumps(proposed.to_dict()), title)
    if moved != reserved:
        content = dumps(moved.to_dict())
        head = github.put_file(
            repository, branch, RESERVED_DOMAINS_FILE, content, title, replaces=blob
        )
    automatic = _automatic_marker(
        registry, github, repository, report, results, shown, commit=head, number=None
    )
    result = check_admission(
        registry,
        report,
        results,
        run_url=run_url,
        proposal=Proposal(Outcome.OPENED, reading=shown, automatic=automatic is not None),
    )[1]
    what = _proposed(report, provider, _lists_added(reserved, moved, provider.domain))
    read = "" if shown is None else f"{_reading_marker(report, shown)}\n"
    body = (
        f"{marker}\n{read}{automatic + '\n' if automatic else ''}Closes #{issue}\n\n{what}\n\n"
        f"{_HOLD_WARNING + '\n\n' if shown is Verdict.HOLD else ''}"
        f"{_holds_section(github, repository, report)}"
        f"{_reading_section(report, reading, issue, earlier)}\n\n"
        f"{admission_comment(result, run_url)}"
    )
    # a release that was not read is not merged by mistake
    url = github.create_pull_request(
        repository, title=title, branch=branch, base=BASE_BRANCH, body=body, draft=shown is None
    )
    return Proposal(Outcome.OPENED, url, others, shown, automatic is not None)


def proposal_fingerprint(provider: ProviderFile, report: AdmissionReport) -> str:
    """
    Return what tells whether a pull request holds a provider.json and the release checked.

    The date the provider.json gives as added does not count, since every run sets it.

    :param provider: The provider.json the pull request adds.
    :param report: The report of the run, with the release it checked.
    """
    held = {key: value for key, value in provider.to_dict().items() if key != "added"}
    data: dict[str, object] = {"provider": held, "tag": report.tag, "commit": report.commit}
    # a move is another proposal than the plain admission of the same provider and release
    if report.moving:
        data["moving"] = True
    return hashlib.sha256(dumps(data)).hexdigest()


def issue_digest(body: str) -> str:
    """
    Return the digest of the text of an issue, to tell whether it changed.

    :param body: The text of the issue.
    """
    return hashlib.sha256(body.encode()).hexdigest()


def proposal_marker(provider: ProviderFile, report: AdmissionReport) -> str:
    """
    Return the first line of the pull request of a proposal, which names what it holds.

    :param provider: The provider.json the pull request adds.
    :param report: The report of the run, with the release it checked.
    """
    return f"<!-- proposal: {proposal_fingerprint(provider, report)} -->"


def pull_request_reading(body: str) -> Verdict | None:
    """
    Return the verdict of the reading a pull request of a submission shows, None for none.

    :param body: The text of the pull request; its first lines are the bot's own.
    """
    found = _reading_line(body)
    return Verdict(found[1]) if found else None


def earlier_reading(github: GitHub, repository: str, report: AdmissionReport) -> PullRequest | None:
    """
    Return a pull request of a submission that shows a reading of the release of a report.

    That is a pull request of the bot, open or closed and of any issue, of the same domain,
    version and content. A hold goes before a pass, and else the newest goes first; None when
    the release was never read.

    :param github: A client that may read the pull requests of the registry.
    :param repository: The repository of the registry, as owner/name.
    :param report: The report of the run, with the release it checked.
    :raises GitHubError: GitHub refused a request.
    """
    release = (report.domain, report.version, report.content_hash)
    found = [
        pull
        for pull in github.pull_requests(repository, closed=True)
        if pull.head_repository == repository
        and _BRANCH.fullmatch(pull.branch)
        and (line := _reading_line(pull.body)) is not None
        and line.groups()[1:] == release
    ]
    return max(
        found,
        key=lambda pull: (pull_request_reading(pull.body) is Verdict.HOLD, pull.number),
        default=None,
    )


def merge_admissions(
    registry: Registry, *, repository: str, author: str, github: GitHub, now: datetime
) -> list[MergeResult]:
    """
    Merge every pull request of a submission marked to be merged by itself that nobody stopped.

    The bot marks such a pull request in its text, with the commit it made its branch point to.
    It is merged once it waited QUIET_TIME, when everything holds again right before: the
    reading passed its release, which was checked on every channel main tests and passed on
    each it is for; the provider.json of that commit holds that reading and main can take it;
    the check main requires passed on that commit; no other pull request, open or closed and of
    any issue, proposes its domain; its issue is open, labelled and holds the text that was
    checked; and, read last, it has no review or comment of anyone else, targets main, is no
    draft, has no label and its branch still points to that commit. It is merged only at that
    commit, and then gets a comment that says why.

    Returns what became of every pull request of a submission. A request to GitHub that fails
    for one is in its result, and the others are merged all the same.

    :param registry: The registry of main, for its channels, providers and reserved domains.
    :param repository: The repository of the registry, as owner/name.
    :param author: The account of the token, which opened the pull requests.
    :param github: A client whose token may merge into main without a review, comment on pull
        requests, and read them, the issues and the checks.
    :param now: The current moment.
    :raises GitHubError: GitHub refused to list the pull requests.
    """
    pulls = [
        pull for pull in github.pull_requests(repository) if pull.head_repository == repository
    ]
    results: list[MergeResult] = []
    for pull in pulls:
        if pull.author != author or _branch_issue(pull.branch) is None:
            continue
        try:
            why = _why_not_merged(
                registry, pull, repository=repository, author=author, github=github, now=now
            )
            if why is None:
                # the commit the bot made, which was checked and its branch still points to
                line = _automatic_line(pull.body)
                assert line is not None
                github.merge_pull_request(repository, pull.number, line[2])
                github.set_comment(
                    repository, pull.number, _MERGED, marker=_MERGED_MARKER, author=author
                )
        except GitHubError as err:
            results.append(MergeResult(pull.url, str(err), failed=True))
        else:
            results.append(MergeResult(pull.url, why))
    return results


def _prepare(
    root: Path,
    report: AdmissionReport,
    found: IssueInfo,
    *,
    issue: int,
    github: GitHub,
    work: Path,
) -> list[Finding]:
    """
    Return the findings of a submission, and add what was checked to its report.

    :param root: The root folder of the registry, a scratch checkout.
    :param report: The report, which gets the repository, release and provider checked.
    :param found: The issue of the submission.
    :param issue: The number of the issue.
    :param github: The GitHub client.
    :param work: The work folder, which keeps the archive of the release.
    :raises SubmissionError: The issue is no valid submission.
    :raises GitHubError: GitHub could not answer.
    """
    info, release, submission, folder = _locate(report, found, issue=issue, github=github)
    assert report.domain is not None
    domain, prefix = report.domain, submission.tag_prefix
    version = release_version(release.tag, prefix)
    assert version is not None
    state = repository_state(info)
    findings = [
        Finding(
            passed=not state.private and not state.archived,
            text="The repository is public and "
            + ("archived" if state.archived else "not archived"),
            detail=info.name,
        ),
        Finding(
            passed=state.license not in {None, "other"},
            text="A licence GitHub recognises",
            detail=state.license or "none",
        ),
    ]
    registry = load_registry(root)
    if domain in registry.providers:
        text = "The domain is taken by a provider in the community catalog"
        return [*findings, Finding(passed=False, text=text, detail=domain)]
    findings += _domain_findings(
        root, registry, report, move=submission.move, author=found.author, github=github
    )
    candidate = ProviderFile(
        domain=domain,
        repository=info.name,
        repository_id=info.repository_id,
        owner_id=info.owner_id,
        folder=folder,
        added=report.checked,
        tag_prefix=prefix,
    )
    target = root / PROVIDERS_FOLDER / domain / PROVIDER_FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(dumps(candidate.to_dict()))
    try:
        registry = load_registry(root)
    except InvalidRegistryError as err:
        return findings + [
            Finding(passed=False, text="Not valid", detail=problem) for problem in err.problems
        ]
    report.provider = candidate
    findings.append(Finding(passed=True, text=f"{PROVIDER_FILE} is valid"))
    provider = registry.providers[domain]
    take_release(registry, github, work, provider, release)
    codeowners: list[str] = []
    if (refused := provider.refused.get(version)) is not None:
        text = f"The latest release, version {version}, is refused"
        findings.append(Finding(passed=False, text=text, detail=refused.reason))
    else:
        text = f"The latest release is version {version}"
        findings.append(Finding(passed=True, text=text, detail=release.tag))
        manifest = provider.versions[version].manifest
        report.version, report.name = version, manifest["name"]
        report.requirements = provider.versions[version].requirements
        report.content_hash = provider.versions[version].content_hash
        codeowners = manifest.get("codeowners", [])
    owners = {state.owner.lower(), *(owner.removeprefix("@").lower() for owner in codeowners)}
    findings.append(
        Finding(
            passed=found.author.lower() in owners,
            text="The submitter owns the repository or is a code owner in the manifest of the "
            "latest release",
            detail=found.author,
        )
    )
    return findings


def _locate(
    report: AdmissionReport, found: IssueInfo, *, issue: int, github: GitHub
) -> tuple[RepositoryInfo, Release, Submission, str]:
    """
    Return the repository, latest release, form and provider folder of a submission.

    The report gets the repository, the release and the domain.

    :param report: The report of the submission.
    :param found: The issue of the submission.
    :param issue: The number of the issue.
    :param github: The GitHub client.
    :raises SubmissionError: The issue is no valid submission.
    :raises GitHubError: GitHub could not answer.
    """
    if SUBMISSION_LABEL not in found.labels or found.pull_request:
        msg = f"#{issue} is no issue with the label {SUBMISSION_LABEL}"
        raise SubmissionError(msg)
    if not found.open:
        msg = f"#{issue} is closed"
        raise SubmissionError(msg)
    submission = parse_submission(found.body)
    info = github.repositories([submission.repository])[submission.repository]
    if isinstance(info, GitHubError):
        raise info
    if info is None:
        msg = f"{submission.repository} does not exist or is not public"
        raise SubmissionError(msg)
    report.repository = info.name
    prefix = submission.tag_prefix
    if (release := newest_release(info.releases, prefix)) is None:
        msg = f"{info.name} has no published release with a tag such as {prefix}v1.0.0"
        raise SubmissionError(msg)
    report.tag, report.commit = release.tag, release.commit
    # the domain names the place of the archive in the work folder, so take_release downloads
    # it again there
    with tempfile.TemporaryDirectory() as scratch:
        try:
            downloaded = Path(scratch, "release.tar.gz")
            github.download_archive(info.name, release.commit, downloaded)
            folder, report.domain = find_provider(downloaded, submission.folder)
        except (ArchiveTooLargeError, SubmissionError) as err:
            msg = f"release {release.tag}: {err}"
            raise SubmissionError(msg) from err
    return info, release, submission, folder


def _domain_findings(
    root: Path,
    registry: Registry,
    report: AdmissionReport,
    *,
    move: bool,
    author: str,
    github: GitHub,
) -> list[Finding]:
    """
    Return whether a submission may take its domain, and mark a move out of the server.

    A move is written into the reserved domains of the registry at root.

    :param root: The root folder of the registry, a scratch checkout.
    :param registry: The registry at root.
    :param report: The report, with the domain; it gets whether the submission is a move.
    :param move: Whether the box of a move out of the server is ticked.
    :param author: The submitter, a GitHub handle.
    :param github: The GitHub client.
    :raises GitHubError: GitHub could not answer.
    """
    domain = report.domain
    assert domain is not None
    # the list lags the server, so a provider only the server has yet is one it ships as well
    builtin = domain in registry.reserved.builtin_providers or any(
        github.has_folder(SERVER_REPOSITORY, f"{SERVER_PROVIDERS}/{domain}", ref)
        for ref in SERVER_BRANCHES
    )
    if builtin and move:
        report.moving = True
        # the registry the provider.json is validated in, and the check step loads from, holds
        # the move as its pull request does
        reserved = add_moving(registry.reserved, domain)
        (root / RESERVED_DOMAINS_FILE).write_bytes(dumps(reserved.to_dict()))
        text = "The domain is a provider the server ships, which this submission moves here"
        return [
            Finding(passed=True, text=text, detail=domain),
            _code_owner_finding(github, domain, author),
        ]
    if builtin:
        text = (
            "The domain is a provider the server ships; only a code owner of it in the server "
            f"moves it here, with the box {MOVE_FIELD}"
        )
        return [Finding(passed=False, text=text, detail=domain)]
    if move:
        text = (
            "The domain is not a provider the server ships, so there is nothing to move: untick "
            f"the box {MOVE_FIELD}"
        )
        return [Finding(passed=False, text=text, detail=domain)]
    if reason := reserved_reason(domain, registry.reserved):
        return [Finding(passed=False, text=f"The domain is {reason}", detail=domain)]
    return [Finding(passed=True, text="The domain is free", detail=domain)]


def _code_owner_finding(github: GitHub, domain: str, author: str) -> Finding:
    """
    Return whether the submitter of a move is a code owner of the provider in the server.

    :param github: The GitHub client.
    :param domain: The domain of the provider the server ships.
    :param author: The submitter, a GitHub handle.
    :raises GitHubError: GitHub could not answer.
    """
    folder = f"{SERVER_PROVIDERS}/{domain}"
    manifest_path = f"{folder}/{MANIFEST_FILE}"
    codeowners: list[object] = []
    if (found := github.file(SERVER_REPOSITORY, manifest_path, SERVER_BRANCH)) is not None:
        try:
            manifest = loads(found[0])
        except ValueError:
            manifest = None
        if isinstance(manifest, dict) and isinstance(manifest.get("codeowners"), list):
            codeowners = manifest["codeowners"]
    owners = {owner.removeprefix("@").lower() for owner in codeowners if isinstance(owner, str)}
    if author.lower() not in owners:
        text = (
            "The submitter is no code owner of the provider in the server, and only a code owner "
            "moves it here: ask one of them to submit it"
        )
        return Finding(passed=False, text=text, detail=author)
    # GitHub frees the handle of a renamed account, so the handle alone is no proof: the account
    # itself has worked on the provider
    if not github.has_commit(SERVER_REPOSITORY, SERVER_BRANCH, folder, author):
        text = (
            "The submitter is a code owner of the provider in the server by handle, but no commit "
            "of the provider there is theirs, so it may be another account by that name: ask a "
            "code owner or the team"
        )
        return Finding(passed=False, text=text, detail=author)
    text = "The submitter is a code owner of the provider in the server"
    return Finding(passed=True, text=text, detail=author)


def _check_proposal(
    registry: Registry, provider: ProviderFile, reserved: ReservedDomains, *, moving: bool
) -> None:
    """
    Refuse to propose a provider main cannot take.

    :param registry: The registry of the checkout of main.
    :param provider: The provider.json to add.
    :param reserved: The reserved domains of main to check against.
    :param moving: Whether it moves a provider the server ships.
    :raises CommandError: The provider cannot be added.
    """
    domain = provider.domain
    if moving:
        problems = check_provider(provider, add_moving(reserved, domain))
        if (
            domain in registry.reserved.builtin_providers
            and domain not in reserved.builtin_providers
        ):
            problems.append(f"domain: {domain} is no longer a provider the server ships")
    else:
        # a plain admission takes no provider the server ships, also none that moves
        problems = check_provider(provider, replace(reserved, moving=[]))
    if domain in registry.providers:
        problems.append(f"domain: {domain} is in the community catalog already")
    if problems:
        raise CommandError("; ".join(problems))


def _reserved_at(github: GitHub, repository: str, commit: str) -> tuple[ReservedDomains, str]:
    """
    Return the reserved domains of a commit of the registry, and the blob SHA of their file.

    :param github: The GitHub client.
    :param repository: The repository of the registry, as owner/name.
    :param commit: The full SHA of the commit.
    :raises CommandError: The commit holds no valid reserved_domains.json.
    :raises GitHubError: GitHub refused the request.
    """
    if (found := github.file(repository, RESERVED_DOMAINS_FILE, commit)) is None:
        msg = f"{repository} has no {RESERVED_DOMAINS_FILE} at {commit}"
        raise CommandError(msg)
    content, blob = found
    try:
        return parse_model(content, ReservedDomains), blob
    except ValueError as err:
        msg = f"{RESERVED_DOMAINS_FILE} at {commit}: {err}"
        raise CommandError(msg) from err


def _why_not_merged(  # noqa: PLR0911 - one return per condition
    registry: Registry,
    pull: PullRequest,
    *,
    repository: str,
    author: str,
    github: GitHub,
    now: datetime,
) -> str | None:
    """
    Return why a pull request of a submission is not merged by itself now, None when it is.

    :param registry: The registry of main.
    :param pull: The pull request, of the bot, from a branch admit/<domain>-<issue>.
    :param repository: The repository of the registry, as owner/name.
    :param author: The account of the bot.
    :param github: The GitHub client.
    :param now: The current moment.
    :raises GitHubError: GitHub refused a request.
    """
    found = _BRANCH.fullmatch(pull.branch)
    assert found is not None
    domain, issue = found[1], int(found[2])
    reading, automatic = _reading_line(pull.body), _automatic_line(pull.body)
    if reading is None or automatic is None or reading.groups()[:2] != (Verdict.PASS, domain):
        return "its text does not say that it is merged by itself"
    commit = automatic[2]
    # dates in the one format of the registry compare as text
    if pull.created > format_date(now - QUIET_TIME):
        return "it opened less than six hours ago"
    tested = sorted(channel for channel, config in registry.channels.items() if not config.frozen)
    if missing := [channel for channel in tested if channel not in automatic[3].split(" ")]:
        return f"its release was not checked on {', '.join(missing)}"
    if others := _other_proposals(github, repository, domain, pull.number):
        return f"#{others[0]} proposes its domain too"
    if problem := _admitted_problem(registry, github, repository, commit, reading):
        return problem
    conclusions = github.check_conclusions(repository, commit, REQUIRED_CHECK, ACTIONS_APP_ID)
    if not conclusions or any(conclusion != "success" for conclusion in conclusions):
        return f"the check {REQUIRED_CHECK} did not pass on its head"
    submission = github.issue(repository, issue)
    if (
        not submission.open
        or SUBMISSION_LABEL not in submission.labels
        or submission.pull_request
        or issue_digest(submission.body) != automatic[1]
    ):
        return f"#{issue} is closed, lost its label or changed since it was checked"
    # what a registry maintainer stops it with, read last
    if reviewers := github.reviewers(repository, pull.number):
        return f"{reviewers[0]} reviewed it"
    comments = github.comments(repository, pull.number)
    if commenters := [comment.author for comment in comments if comment.author != author]:
        return f"{commenters[0]} commented on it"
    current = github.pull_request(repository, pull.number)
    if current.draft or current.labels or current.base != BASE_BRANCH:
        return "it is a draft, has a label or targets another branch than main"
    if current.head != commit:
        return "its branch no longer points to the commit the bot made"
    return None


def _admitted_problem(
    registry: Registry, github: GitHub, repository: str, commit: str, reading: re.Match[str]
) -> str | None:
    """
    Return why the provider.json of a pull request is not admitted by itself, None when it is.

    It is when it holds the reading its text shows, a pass, and no clearance, and main can take
    it.

    :param registry: The registry of main.
    :param github: The GitHub client.
    :param repository: The repository of the registry, as owner/name.
    :param commit: The commit the bot made the branch of the pull request point to.
    :param reading: The reading line of the pull request, of a pass.
    :raises GitHubError: GitHub refused a request.
    """
    domain, version, content_hash = reading.groups()[1:]
    found = github.file(repository, f"{PROVIDERS_FOLDER}/{domain}/{PROVIDER_FILE}", commit)
    try:
        provider = None if found is None else parse_model(found[0], ProviderFile)
    except ValueError:
        provider = None
    admission = None if provider is None else provider.admission_reading
    if (
        provider is None
        or provider.domain != domain
        or provider.cleared_versions
        or admission is None
        or (admission.verdict, admission.version, admission.content_hash)
        != (Verdict.PASS, version, content_hash)
    ):
        return f"its {PROVIDER_FILE} does not hold the reading that passed"
    try:
        _check_proposal(registry, provider, registry.reserved, moving=False)
    except CommandError as err:
        return f"main cannot take it: {err}"
    return None


def _lists_added(before: ReservedDomains, after: ReservedDomains, domain: str) -> list[str]:
    """Return the lists of the reserved domains a domain was added to, by their keys."""
    return [
        key
        for key in ("builtin_providers", "moving")
        if domain in getattr(after, key) and domain not in getattr(before, key)
    ]


def _with_reading(
    provider: ProviderFile, report: AdmissionReport, verdict: Verdict | None, issue_url: str
) -> ProviderFile:
    """
    Return the provider.json a pull request adds: with the reading of its release, if any.

    The reading counts as the first of that release; merging a hold also clears it.

    :param provider: The provider.json the checks lead to.
    :param report: The report of the run, with the release it checked.
    :param verdict: The verdict the pull request shows, of this run or of a reading before it;
        None when it shows none.
    :param issue_url: The address of the issue of the submission, the reason of a clearance.
    """
    if verdict is None:
        return provider
    assert report.version is not None
    assert report.content_hash is not None
    admission = AdmissionReading(
        version=report.version,
        content_hash=report.content_hash,
        verdict=verdict,
        read=format_date(now()),
    )
    cleared = {report.version: issue_url} if verdict is Verdict.HOLD else {}
    return replace(provider, admission_reading=admission, cleared_versions=cleared)


def _standing(
    pulls: list[PullRequest], branch: str, marker: str, reading: Reading | None
) -> PullRequest | None:
    """
    Return the pull request of the bot that holds what a run proposes, None when there is none.

    The reading of the run takes the place of a pull request without one, and a hold that of a
    pass; a pass never that of a hold.

    :param pulls: The open pull requests of the bot for the issue.
    :param branch: The branch of the proposal.
    :param marker: The first line of the proposal, as proposal_marker gives it.
    :param reading: The reading of the release in the run; None when it did not run.
    """
    # the body quotes text of the submission, so only its first line tells what it holds
    standing = next(
        (p for p in pulls if p.branch == branch and p.body.split("\n", 1)[0] == marker), None
    )
    if standing is None or reading is None:
        return standing
    shown = pull_request_reading(standing.body)
    if shown is None or (shown is Verdict.PASS and reading.verdict is Verdict.HOLD):
        return None
    return standing


def _replaced(
    pull: PullRequest, marker: str, reading: Reading | None, *, issue: int, run_url: str
) -> str:
    """
    Return why a pull request of the bot for an issue is closed before a new one is made.

    :param pull: The pull request.
    :param marker: The first line of the proposal of the run, as proposal_marker gives it.
    :param reading: The reading of the release in the run; None when it did not run.
    :param issue: The number of the issue.
    :param run_url: The address of the workflow run.
    """
    if (
        pull.body.split("\n", 1)[0] == marker
        and reading is not None
        and pull_request_reading(pull.body) is not reading.verdict
    ):
        return (
            f"Closed: [this run]({run_url}) read the release of #{issue}, and a pull request with "
            "that reading takes the place of this one."
        )
    return f"Closed: [this run]({run_url}) checked #{issue} again, with another result."


def _delete_unused_branches(
    github: GitHub, repository: str, issue: int, pulls: list[PullRequest]
) -> None:
    """
    Delete the branches of an issue that no open pull request uses, left by an interrupted run.

    :param github: The GitHub client.
    :param repository: The repository of the registry, as owner/name.
    :param issue: The number of the issue; only branches admit/<domain>-<issue> are deleted.
    :param pulls: The open pull requests of the repository.
    """
    used = {pull.branch for pull in pulls}
    for branch in github.branches(repository, BRANCH_PREFIX):
        if _branch_issue(branch) == issue and branch not in used:
            github.delete_branch(repository, branch)


def _close(github: GitHub, repository: str, pull: PullRequest, why: str) -> None:
    """Close a pull request of the bot, say why, and delete its branch."""
    github.update_pull_request(repository, pull.number, state="closed")
    github.add_comment(repository, pull.number, why)
    github.delete_branch(repository, pull.branch)


def _branch_issue(branch: str) -> int | None:
    """Return the issue a branch of a pull request of the bot belongs to, None for another."""
    found = _BRANCH.fullmatch(branch)
    return int(found[2]) if found else None


def _branch_domain(branch: str) -> str | None:
    """Return the domain a branch of a pull request of the bot proposes, None for another."""
    found = _BRANCH.fullmatch(branch)
    return found[1] if found else None


def _proposal_verdict(
    proposal: Proposal | None, *, proposal_failed: bool, run_url: str | None
) -> str:
    """
    Return what happens next for a submission whose checks passed.

    :param proposal: What became of its pull request in this run, None when no run on main
        took care of it.
    :param proposal_failed: Whether the job that takes care of the pull request failed.
    :param run_url: The address of the workflow run.
    """
    if proposal_failed:
        run = f"[the run]({run_url})" if run_url else "the run"
        return (
            f"{_CHECKS_MET}, but a step after the checks could not finish. A registry "
            f"maintainer looks into it; {run} shows why."
        )
    if proposal is None:
        return f"{_CHECKS_MET}. A test run from a branch opens no pull request."
    outcome = proposal.outcome
    if outcome in {Outcome.OPENED, Outcome.STANDS}:
        adds = (
            f"[the pull request that adds it]({proposal.url})"
            if proposal.url
            else "this pull request"
        )
        if proposal.reading is Verdict.HOLD:
            # without an address this is the body of the pull request, which shows the warning
            # and the reading above
            warning, found = "", ""
            if proposal.url:
                warning = f"{_HOLD_WARNING}\n\n"
                found = f" [The pull request]({proposal.url}) shows what the reading found."
            verdict = (
                f"{_CHECKS_MET}.\n\n{warning}Rules review: Claude, an AI model, held the "
                f"release.{found} {_AFTER_HOLD}"
            )
        else:
            verdict = _who_decides(proposal, adds)
            if proposal.url:
                if proposal.reading is Verdict.PASS:
                    verdict += (
                        "\n\nRules review: Claude, an AI model, passed the release. "
                        f"[The pull request]({proposal.url}) shows what the reading found."
                    )
                else:
                    verdict += "\n\nRules review: No AI reading is available."
        if proposal.others:
            links = ", ".join(f"[#{url.rsplit('/', 1)[-1]}]({url})" for url in proposal.others)
            verdict += (
                f"\n\nAnother submission for this domain is open: {links}. A registry "
                "maintainer decides between them."
            )
        return verdict
    if outcome == Outcome.CONFLICT:
        return (
            f"{_CHECKS_MET}. Before the provider can be added, a registry maintainer "
            f"resolves a conflict with [another pull request]({proposal.url})."
        )
    return _NOT_PROPOSED.get(outcome, f"{_CHECKS_MET}.")


def _who_decides(proposal: Proposal, adds: str) -> str:
    """
    Return who decides on a submission whose checks passed and whose release was not held.

    :param proposal: What became of its pull request in this run.
    :param adds: The pull request, as a link or as this pull request.
    """
    if proposal.automatic:
        return (
            f"{_CHECKS_MET} and passed on every channel it is for, and the reading found nothing "
            f"against the [rules of the community catalog]({RULES_URL}), so {adds} is merged by "
            "itself six hours after it opened, unless a registry maintainer stops it with a "
            "comment, a review, a label or by making it a draft; there is nothing more for you to "
            "do."
        )
    return (
        f"{_CHECKS_MET}. A registry maintainer reviews the provider against the "
        f"[rules of the community catalog]({RULES_URL}) and decides by merging "
        f"{adds}; there is nothing more for you to do."
    )


def _proposed(report: AdmissionReport, provider: ProviderFile, lists: list[str]) -> str:
    """
    Return what the pull request of a submission does, as its text starts.

    :param report: The report of the run.
    :param provider: The provider.json the pull request adds.
    :param lists: The lists of reserved_domains.json the pull request adds the domain to.
    """
    path = f"{PROVIDERS_FOLDER}/{provider.domain}/{PROVIDER_FILE}"
    adds = (
        f"Adds {code_span(path)}: {code_span(report.name or provider.domain)} from "
        f"{github_link(provider.repository, provider.repository)}."
    )
    if not report.moving:
        return adds
    move = f"Admits {code_span(provider.domain)} as a move out of the Music Assistant server"
    if lists:
        names = " and ".join(code_span(key) for key in lists)
        move += f", and adds it to {names} in {code_span(RESERVED_DOMAINS_FILE)}"
    return f"{move}.\n\n{adds}"


def _reading_section(
    report: AdmissionReport, reading: Reading | None, issue: int, earlier: PullRequest | None
) -> str:
    """
    Return what the reading of the release found, as a section of its pull request.

    The summary wraps as prose; findings, profile values and advice are shown as code.

    :param report: The report of the run, with the release.
    :param reading: The reading of the release in this run; None when it did not run.
    :param issue: The number of the issue of the submission.
    :param earlier: The pull request with an earlier reading of the release, which is not read
        again; None when there is none.
    """
    if reading is None and earlier is not None:
        shown = pull_request_reading(earlier.body)
        verdict = "held" if shown is Verdict.HOLD else "passed"
        return (
            f"{_READING_TITLE}: {verdict} before\n\nThis release was read before and {verdict} "
            f"in #{earlier.number}, which shows what the reading found. It is not read again: "
            f"this pull request carries that verdict.\n\n{_after_merge(shown, issue)}"
        )
    if reading is None:
        return (
            f"{_READING_TITLE}: not read\n\nThe reading could not run, so this pull request holds "
            "the technical results only. To have the release read, a registry maintainer runs "
            f"the workflow Admission for #{issue} again (Actions → Admission → Run workflow): "
            "a pull request with the reading then takes the place of this one. "
            f"{_READ_AFTER_MERGE} "
            "It opens as a draft: a registry maintainer who merges it without a reading marks it "
            "ready for review first."
        )
    intro = (
        f"Claude, an AI model, read release {code_span(report.tag or '')} in full against the "
        f"[rules of the community catalog]({RULES_URL}) and"
    )
    if reading.verdict is Verdict.PASS:
        parts = [f"{_READING_TITLE}: passed", f"{intro} passed it."]
    else:
        parts = [f"{_READING_TITLE}: held", f"{intro} {describe_hold(reading)}"]
    if reading.summary is not None:
        summary = literal_paragraph(reading.summary)
        parts.append(f"What the provider does, in the words of the reading:\n\n{summary}")
    if reading.profile is not None:
        parts.append(_profile(reading.profile, report.requirements))
    if reading.advice:
        parts.append(
            "Advice for the maintainers on code that may hold the event loop of the server, "
            "which makes playback stutter on every player. It plays no part in the verdict:\n\n"
            f"{describe_advice(reading)}"
        )
    parts.append(_after_merge(reading.verdict, issue))
    return "\n\n".join(parts)


def _after_merge(verdict: Verdict | None, issue: int) -> str:
    """Return what merging the pull request of a release with a reading of that verdict does."""
    if verdict is Verdict.HOLD:
        return f"This pull request records the override in `cleared_versions`, citing #{issue}."
    return (
        "Merging accepts this version: the release pipeline takes it minutes after the merge, "
        "with this reading as its first, and does not read it again."
    )


def _other_proposals(github: GitHub, repository: str, domain: str, number: int | None) -> list[int]:
    """
    Return the other pull requests that propose a domain, open or closed and of any issue.

    :param github: A client that may read the pull requests of the registry.
    :param repository: The repository of the registry, as owner/name.
    :param domain: The domain.
    :param number: The pull request that does not count; None for none.
    :raises GitHubError: GitHub refused a request.
    """
    return [
        pull.number
        for pull in github.pull_requests(repository, closed=True)
        if pull.number != number
        and pull.head_repository == repository
        and _branch_domain(pull.branch) == domain
    ]


def _earlier_holds(
    github: GitHub, repository: str, report: AdmissionReport
) -> list[tuple[int, str]]:
    """
    Return the other releases of a domain the reading held, as pull request and version.

    Those are in pull requests of the bot, open or closed and of any issue, newest first; the
    release of the report itself is not one of them.

    :param github: A client that may read the pull requests of the registry.
    :param repository: The repository of the registry, as owner/name.
    :param report: The report of the run, with the release it checked.
    :raises GitHubError: GitHub refused a request.
    """
    release = (report.domain, report.version, report.content_hash)
    held = [
        (pull.number, line[3])
        for pull in github.pull_requests(repository, closed=True)
        if pull.head_repository == repository
        and _BRANCH.fullmatch(pull.branch)
        and (line := _reading_line(pull.body)) is not None
        and line[1] == Verdict.HOLD
        and line[2] == report.domain
        and line.groups()[1:] != release
    ]
    return sorted(held, reverse=True)


def _holds_section(github: GitHub, repository: str, report: AdmissionReport) -> str:
    """Return the earlier holds of a domain as a section of its pull request, empty for none."""
    if not (holds := _earlier_holds(github, repository, report)):
        return ""
    listed = "".join(f"- {code_span(version)} in #{number}\n" for number, version in holds)
    return (
        "## Earlier releases held by the reading\n\nThe reading held other releases of "
        f"{code_span(report.domain or '')}:\n\n{listed}\nBefore merging, a registry maintainer "
        "checks that what held them does not hold this release.\n\n"
    )


def _reading_shown(
    github: GitHub, repository: str, report: AdmissionReport, reading: Reading | None
) -> tuple[PullRequest | None, Verdict | None]:
    """Return the pull request read before when this run read nothing, and the verdict to show."""
    if reading is not None:
        return None, reading.verdict
    earlier = earlier_reading(github, repository, report)
    return earlier, None if earlier is None else pull_request_reading(earlier.body)


def _reading_marker(report: AdmissionReport, verdict: Verdict) -> str:
    """Return the second line of a pull request whose release was read: the verdict and release."""
    return (
        f"<!-- admission-reading: {verdict} {report.domain} {report.version} "
        f"{report.content_hash} -->"
    )


def _reading_line(body: str) -> re.Match[str] | None:
    """Return the reading line of the text of a pull request of a submission, None for none."""
    lines = body.split("\n", 2)
    return _READING_MARKER.fullmatch(lines[1]) if len(lines) > 1 else None


def _automatic_marker(
    registry: Registry,
    github: GitHub,
    repository: str,
    report: AdmissionReport,
    results: list[ChannelResults],
    verdict: Verdict | None,
    *,
    commit: str,
    number: int | None,
) -> str | None:
    """
    Return the third line of a pull request that is merged by itself, None for one that is not.

    It is merged by itself when the reading passed its release, which was checked on every channel
    that is tested and passed on each it is for, and it moves no provider; and when no other pull
    request, open or closed and of any issue, proposes its domain.

    :param registry: The registry of main, for its channels.
    :param github: A client that may read the pull requests of the registry.
    :param repository: The repository of the registry, as owner/name.
    :param report: The report of the run, with the release it checked, which passed on a channel.
    :param results: The results of the check step, as read_results returns them.
    :param verdict: The verdict of the reading the pull request shows; None when it shows none.
    :param commit: The commit the bot made the branch of the pull request point to.
    :param number: The pull request, once it is open; None before.
    :raises GitHubError: GitHub refused a request.
    """
    by_channel = _by_channel(report, results)
    tested = sorted(channel for channel, config in registry.channels.items() if not config.frozen)
    checked = [by_channel[channel] for channel in tested if channel in by_channel]
    if (
        verdict is not Verdict.PASS
        or report.moving
        or report.domain is None
        or len(checked) < len(tested)
        or not all(result.passed or result.too_new for result in checked)
        or _other_proposals(github, repository, report.domain, number)
    ):
        return None
    return f"<!-- automatic-admission: {report.issue_digest} {commit} {' '.join(tested)} -->"


def _unless_stale(
    registry: Registry,
    github: GitHub,
    repository: str,
    report: AdmissionReport,
    results: list[ChannelResults],
    pull: PullRequest | None,
) -> PullRequest | None:
    """
    Return the pull request that stands for a run, None when its third line went stale.

    Its third line is stale when this run would not write that line for it. One without a third
    line, which is not merged by itself, says nothing that can go stale.

    :param registry: The registry of main, for its channels.
    :param github: A client that may read the pull requests of the registry.
    :param repository: The repository of the registry, as owner/name.
    :param report: The report of the run, with the release it checked.
    :param results: The results of the check step, as read_results returns them.
    :param pull: The pull request that holds the provider.json and release of the run; None
        for none.
    :raises GitHubError: GitHub refused a request.
    """
    if pull is None or (line := _automatic_line(pull.body)) is None:
        return pull
    verdict = pull_request_reading(pull.body)
    expected = _automatic_marker(
        registry, github, repository, report, results, verdict, commit=line[2], number=pull.number
    )
    return pull if line[0] == expected else None


def _automatic_line(body: str) -> re.Match[str] | None:
    """Return the line of a pull request that is merged by itself, None for one that is not."""
    third = body.split("\n", 3)[2:3]
    return _AUTOMATIC_MARKER.fullmatch(third[0]) if third else None


def _by_channel(report: AdmissionReport, results: list[ChannelResults]) -> dict[str, VersionResult]:
    """Return the result of the release of a report, by channel it was checked on."""
    return {
        file.channel: result
        for file in results
        for result in file.results
        # a check that could not run in the server image is no verdict on the release
        if (result.domain, result.version) == (report.domain, report.version)
        and not result.unavailable
    }


def _profile(profile: ReleaseProfile, requirements: list[str]) -> str:
    """
    Return the profile of a release as a Markdown list, the texts of the model as code.

    :param profile: The profile, from the reading.
    :param requirements: The requirements of the release, from its manifest.
    """
    hosts = "".join(
        f"\n  - {code_span(host.host)}"
        + (f", in {code_span(host.file)}" if host.file else "")
        + (f", line {host.line}" if host.line is not None else "")
        for host in profile.hosts
    )
    return "\n".join(
        [
            f"- Service: {code_span(profile.service)}",
            f"- Audio: {code_span(profile.audio)}",
            f"- Account: {code_span(profile.account)}",
            f"- Requirements: {', '.join(map(code_span, requirements)) or 'none'}",
            f"- Beyond the requirements: {code_span(profile.dependencies)}",
            f"- Hosts it contacts:{hosts or ' none named'}",
        ]
    )


def _move_note(domain: str) -> str:
    """Return what a move of a provider out of the server means, and what happens after it."""
    return (
        f"This admits {code_span(domain)} as a move out of the Music Assistant server. Once its "
        "pull request is merged, the team removes the provider from the server in the release "
        "whose catalog index offers it; the server's CI refuses the removal before that."
    )


def _what(report: AdmissionReport) -> str:
    """Return a paragraph that says what was checked and when, as far as the checks got."""
    repository = report.repository or ""
    parts = [f"repository {github_link(repository, repository)}"] if repository else []
    if report.tag is not None and report.commit is not None:
        release = github_link(report.tag, repository, f"releases/tag/{report.tag}")
        if not is_commit(report.commit):
            commit = code_span(report.commit)
        elif report.provider is not None:
            page = f"tree/{report.commit}/{report.provider.folder}"
            commit = github_link(report.commit, repository, page)
        else:
            commit = github_link(report.commit, repository, f"commit/{report.commit}")
        parts.append(f"release {release} (commit {commit})")
    return f"Checked {report.checked}: {', '.join(parts) or 'the issue'}.\n\n"


def _row(finding: Finding) -> str:
    """Return a finding as an item of a Markdown list, with its detail as code."""
    mark = "✅" if finding.passed else "❌"
    if finding.detail is None:
        return f"- {mark} {finding.text}\n"
    if len(finding.detail.splitlines()) > 1:
        return f"- {mark} {finding.text}:\n\n{code_block(finding.detail, '  ')}\n"
    return f"- {mark} {finding.text}: {code_span(finding.detail)}\n"
