"""
The requests the registry makes to GitHub: releases, archives, issues and pull requests.

Also the identity token of a workflow job, which the reading exchanges for a token of the API.
"""

from __future__ import annotations

import base64
import http.client
import itertools
import json
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, BinaryIO, Protocol, cast

from registry.formats import is_commit

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path

API_URL = "https://api.github.com"
GRAPHQL_URL = f"{API_URL}/graphql"
ARCHIVE_URL = "https://codeload.github.com/{repository}/tar.gz/{commit}"
USER_AGENT = "music-assistant-community-catalog"
# the account of the token of a workflow
ACTIONS_LOGIN = "github-actions[bot]"
# repositories per GraphQL request; well below the limits GitHub sets for one query
BATCH_SIZE = 50
# the releases read per repository, newest first; also for a repository with several providers
RELEASES_PER_REPOSITORY = 30
# the largest archive of a commit that is downloaded; a larger one is refused
MAX_ARCHIVE_SIZE = 100 * 1024 * 1024
# the issues and comments read per request: GitHub takes 65536 characters in each, at most 6
# bytes apiece as JSON (\uXXXX), so a full page stays below the largest answer read
ISSUES_PER_PAGE = 25
COMMENTS_PER_PAGE = 25
# the pull requests read per request, and the files, commits and reviews of one; the most GitHub
# answers
PULL_REQUESTS_PER_PAGE = 100
# far more than any answer of the API the registry asks for
_MAX_ANSWER_SIZE = 10 * 1024 * 1024
_CHUNK_SIZE = 64 * 1024
_TIMEOUT = 60
_REPOSITORY_FIELDS = f"""
    nameWithOwner databaseId isPrivate isArchived hasIssuesEnabled
    owner {{ login ... on User {{ databaseId }} ... on Organization {{ databaseId }} }}
    licenseInfo {{ key }}
    releases(first: {RELEASES_PER_REPOSITORY}, orderBy: {{field: CREATED_AT, direction: DESC}}) {{
      nodes {{ tagName isDraft isPrerelease publishedAt tagCommit {{ oid }} }}
    }}
"""


class Transport(Protocol):
    """Sends a request and returns the status and the body of the response, to be read."""

    def __call__(self, request: urllib.request.Request) -> tuple[int, BinaryIO]:
        """
        Send a request; the caller closes the body.

        :param request: The request.
        :raises OSError: The request could not be sent.
        """


class GitHubError(OSError):
    """GitHub did not answer as expected."""


class ArchiveTooLargeError(GitHubError):
    """The archive of a commit is larger than the registry downloads."""


class NotFoundError(GitHubError):
    """GitHub answered that what was asked for does not exist."""


@dataclass(frozen=True, slots=True)
class Release:
    """A published release of a repository."""

    tag: str
    commit: str
    published: str
    prerelease: bool


@dataclass(frozen=True, slots=True)
class RepositoryInfo:
    """What the registry reads of a repository."""

    # owner/name as GitHub spells it
    name: str
    owner: str
    repository_id: int
    owner_id: int
    private: bool
    archived: bool
    has_issues: bool
    # the key of the licence GitHub recognises, "other" for one it does not
    license: str | None
    # newest first
    releases: list[Release]


@dataclass(frozen=True, slots=True)
class IssueInfo:
    """What the registry reads of an issue."""

    number: int
    author: str
    body: str
    labels: list[str]
    open: bool
    # the API answers a pull request as an issue as well
    pull_request: bool


@dataclass(frozen=True, slots=True)
class Comment:
    """A comment on an issue or a pull request."""

    id: int
    author: str
    body: str


@dataclass(frozen=True, slots=True)
class PullRequest:
    """An open pull request."""

    number: int
    url: str
    author: str
    # owner/name of the repository its branch is in, None when that repository is deleted
    head_repository: str | None
    branch: str
    body: str
    # the commit its branch points to, and the branch it merges into
    head: str
    base: str
    draft: bool
    labels: list[str]
    # when it was opened, as 2026-11-14T08:00:00Z
    created: str


def urlopen(request: urllib.request.Request) -> tuple[int, BinaryIO]:
    """
    Send a request over the network.

    :param request: The request.
    :raises OSError: The request could not be sent.
    """
    try:
        response = urllib.request.urlopen(request, timeout=_TIMEOUT)  # noqa: S310 - https only
    except urllib.error.HTTPError as err:
        # the error is the response, with its body to read
        return err.code, cast("BinaryIO", err)
    except http.client.HTTPException as err:
        msg = f"{request.full_url}: {err!r}"
        raise GitHubError(msg) from err
    return response.status, response


class GitHub:
    """The GitHub API and the archives of commits."""

    def __init__(self, token: str | None, transport: Transport = urlopen) -> None:
        """
        Initialize the client.

        :param token: The token to authenticate with; the GraphQL API needs one.
        :param transport: What sends the requests.
        """
        self._token = token
        self._transport = transport

    def repositories(self, names: Sequence[str]) -> dict[str, RepositoryInfo | GitHubError | None]:
        """
        Return what the registry reads of repositories, with their releases, in a few requests.

        Each repository is None when it does not exist or is not public, and a GitHubError when
        it could not be read this time; the others are read all the same.

        :param names: The repositories, as owner/name.
        """
        result: dict[str, RepositoryInfo | GitHubError | None] = {}
        for start in range(0, len(names), BATCH_SIZE):
            batch = names[start : start + BATCH_SIZE]
            # the names are passed as variables, never written into the query
            variables: dict[str, str] = {}
            parts: list[str] = []
            for number, name in enumerate(batch):
                variables[f"o{number}"], variables[f"n{number}"] = name.split("/", 1)
                parts.append(f"r{number}: repository(owner: $o{number}, name: $n{number}) {{")
                parts.append(f"{_REPOSITORY_FIELDS}}}")
            arguments = ", ".join(f"${key}: String!" for key in variables)
            query = f"query({arguments}) {{\n{'\n'.join(parts)}\n}}"
            try:
                data, errors = self._graphql(query, variables)
            except OSError as err:
                failure = err if isinstance(err, GitHubError) else GitHubError(str(err))
                result |= dict.fromkeys(batch, failure)
                continue
            for number, name in enumerate(batch):
                if (error := errors.get(f"r{number}")) is not None:
                    result[name] = GitHubError(f"GitHub could not answer {name}: {error}")
                elif (node := data.get(f"r{number}")) is None:
                    result[name] = None
                else:
                    try:
                        result[name] = _repository(node)
                    except GitHubError as err:
                        result[name] = err
        return result

    def release_body(self, repository: str, tag: str) -> str:
        """
        Return the text of a published release, empty when it has none.

        :param repository: The repository, as owner/name.
        :param tag: The tag of the release.
        :raises NotFoundError: The repository has no published release with this tag.
        :raises GitHubError: GitHub refused the request, or answered no release.
        """
        url = f"{API_URL}/repos/{repository}/releases/tags/{urllib.parse.quote(tag)}"
        found = self._json(self._request(url))
        try:
            return _text(found.get("body") or "")
        except TypeError as err:
            msg = f"{url} answered no release: {err!r}"
            raise GitHubError(msg) from err

    def download_archive(self, repository: str, commit: str, target: Path) -> None:
        """
        Download the GitHub archive of a commit, which is what a server installs from.

        :param repository: The repository, as owner/name.
        :param commit: The full SHA of the commit.
        :param target: The file to write.
        :raises GitHubError: The archive could not be downloaded.
        :raises OSError: The request could not be sent or the file not written.
        """
        if not is_commit(commit):
            msg = f"{commit!r} is not a commit"
            raise GitHubError(msg)
        url = ARCHIVE_URL.format(repository=repository, commit=commit)
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = target.with_name(f"{target.name}.part")
        try:
            status, body = self._transport(self._request(url, authenticated=False))
            with body, partial.open("wb") as file:
                if status != 200:  # noqa: PLR2004
                    msg = f"{url} answered {status}"
                    raise GitHubError(msg)
                size = 0
                while chunk := _read(body, _CHUNK_SIZE):
                    size += len(chunk)
                    if size > MAX_ARCHIVE_SIZE:
                        msg = f"the archive of the commit is larger than {MAX_ARCHIVE_SIZE} bytes"
                        raise ArchiveTooLargeError(msg)
                    file.write(chunk)
            partial.replace(target)
        finally:
            partial.unlink(missing_ok=True)

    def set_comment(
        self, repository: str, number: int, body: str, *, marker: str, author: str
    ) -> str:
        """
        Update the comment of an account that starts with a marker, or add it; return its address.

        The comment is on an issue or a pull request, and its text is the marker and the body.

        :param repository: The repository, as owner/name.
        :param number: The number of the issue or pull request.
        :param body: The text of the comment, in Markdown.
        :param marker: What the comment starts with, such as an HTML comment.
        :param author: The account of the token, whose comment is updated.
        :raises GitHubError: GitHub refused a request.
        """
        content = json.dumps({"body": f"{marker}\n{body}"}).encode()
        for comment in self.comments(repository, number):
            if comment.author == author and comment.body.startswith(marker):
                request = self._request(
                    f"{API_URL}/repos/{repository}/issues/comments/{comment.id}",
                    content,
                    method="PATCH",
                )
                return str(self._json(request).get("html_url"))
        comments = f"{API_URL}/repos/{repository}/issues/{number}/comments"
        return str(self._json(self._request(comments, content), expected=201).get("html_url"))

    def comments(self, repository: str, number: int) -> list[Comment]:
        """
        Return the comments on an issue or a pull request, oldest first.

        :param repository: The repository, as owner/name.
        :param number: The number of the issue or pull request.
        :raises GitHubError: GitHub refused a request, or answered a comment that cannot be read.
        """
        url = f"{API_URL}/repos/{repository}/issues/{number}/comments"
        return self._pages(url, COMMENTS_PER_PAGE, _comment)

    def add_comment(self, repository: str, number: int, body: str) -> None:
        """
        Add a comment to an issue or a pull request.

        :param repository: The repository, as owner/name.
        :param number: The number of the issue or pull request.
        :param body: The text of the comment, in Markdown.
        :raises GitHubError: GitHub refused the request.
        """
        content = json.dumps({"body": body}).encode()
        url = f"{API_URL}/repos/{repository}/issues/{number}/comments"
        self._json(self._request(url, content), expected=201)

    def issue(self, repository: str, number: int) -> IssueInfo:
        """
        Return what the registry reads of an issue.

        :param repository: The repository, as owner/name.
        :param number: The number of the issue.
        :raises GitHubError: GitHub refused the request, or answered an issue that cannot be read.
        """
        found = self._json(self._request(f"{API_URL}/repos/{repository}/issues/{number}"))
        try:
            return _issue(found)
        except (KeyError, TypeError) as err:
            msg = f"GitHub answered an issue that cannot be read: {err!r}"
            raise GitHubError(msg) from err

    def issues(self, repository: str, label: str) -> list[IssueInfo]:
        """
        Return the open issues of a repository that have a label, without pull requests.

        :param repository: The repository, as owner/name.
        :param label: The label.
        :raises GitHubError: GitHub refused a request, or answered an issue that cannot be read.
        """
        query = urllib.parse.urlencode({"state": "open", "labels": label})
        url = f"{API_URL}/repos/{repository}/issues?{query}"
        return [
            issue for issue in self._pages(url, ISSUES_PER_PAGE, _issue) if not issue.pull_request
        ]

    def pull_requests(self, repository: str, *, closed: bool = False) -> list[PullRequest]:
        """
        Return the open pull requests of a repository.

        :param repository: The repository, as owner/name.
        :param closed: Return the closed and merged ones as well.
        :raises GitHubError: GitHub refused a request, or answered a pull request that cannot be
            read.
        """
        url = f"{API_URL}/repos/{repository}/pulls?state={'all' if closed else 'open'}"
        return self._pages(url, PULL_REQUESTS_PER_PAGE, _pull_request)

    def create_pull_request(
        self, repository: str, *, title: str, branch: str, base: str, body: str, draft: bool
    ) -> str:
        """
        Open a pull request from a branch of the repository itself and return its address.

        :param repository: The repository, as owner/name.
        :param title: The title.
        :param branch: The branch with the changes.
        :param base: The branch to merge into.
        :param body: The text of the pull request, in Markdown.
        :param draft: Open it as a draft, which is not merged until it is marked ready.
        :raises GitHubError: GitHub refused the request.
        """
        fields = {"title": title, "head": branch, "base": base, "body": body, "draft": draft}
        content = json.dumps(fields)
        request = self._request(f"{API_URL}/repos/{repository}/pulls", content.encode())
        return str(self._json(request, expected=201).get("html_url"))

    def update_pull_request(self, repository: str, number: int, **fields: str) -> None:
        """
        Change a pull request.

        :param repository: The repository, as owner/name.
        :param number: The number of the pull request.
        :param fields: What to set, such as its title, body or state.
        :raises GitHubError: GitHub refused the request.
        """
        url = f"{API_URL}/repos/{repository}/pulls/{number}"
        self._json(self._request(url, json.dumps(fields).encode(), method="PATCH"))

    def pull_request_files(self, repository: str, number: int) -> dict[str, str]:
        """
        Return the files a pull request changes, by path, each with how: added, modified, removed.

        :param repository: The repository, as owner/name.
        :param number: The number of the pull request.
        :raises GitHubError: GitHub refused a request, or answered a file that cannot be read.
        """
        url = f"{API_URL}/repos/{repository}/pulls/{number}/files"
        return dict(self._pages(url, PULL_REQUESTS_PER_PAGE, _changed_file))

    def pull_request_authors(self, repository: str, number: int) -> list[str | None]:
        """
        Return the accounts that authored the commits of a pull request, oldest first.

        A commit GitHub matches to no account is None.

        :param repository: The repository, as owner/name.
        :param number: The number of the pull request.
        :raises GitHubError: GitHub refused a request, or answered a commit that cannot be read.
        """
        url = f"{API_URL}/repos/{repository}/pulls/{number}/commits"
        return self._pages(url, PULL_REQUESTS_PER_PAGE, _commit_author)

    def reviewers(self, repository: str, number: int) -> list[str]:
        """
        Return the accounts of the reviews of a pull request, one per review.

        A comment on a line of a pull request belongs to a review, so it counts as one.

        :param repository: The repository, as owner/name.
        :param number: The number of the pull request.
        :raises GitHubError: GitHub refused a request, or answered a review that cannot be read.
        """
        url = f"{API_URL}/repos/{repository}/pulls/{number}/reviews"
        return self._pages(url, PULL_REQUESTS_PER_PAGE, _reviewer)

    def check_conclusions(
        self, repository: str, commit: str, name: str, app_id: int
    ) -> list[str | None]:
        """
        Return the conclusions of the latest check runs of a name on a commit, made by an app.

        A check run that has not finished is None.

        :param repository: The repository, as owner/name.
        :param commit: The full SHA of the commit.
        :param name: The name of the check.
        :param app_id: The id of the GitHub App that runs the check.
        :raises GitHubError: GitHub refused the request, or answered no list of check runs.
        """
        query = urllib.parse.urlencode(
            {"check_name": name, "app_id": app_id, "filter": "latest", "per_page": 100}
        )
        url = f"{API_URL}/repos/{repository}/commits/{commit}/check-runs?{query}"
        runs = self._json(self._request(url)).get("check_runs")
        if not isinstance(runs, list) or not all(isinstance(run, dict) for run in runs):
            msg = f"{url} answered no list of check runs"
            raise GitHubError(msg)
        return [
            conclusion if isinstance(conclusion := run.get("conclusion"), str) else None
            for run in runs
        ]

    def merge_pull_request(self, repository: str, number: int, commit: str) -> None:
        """
        Squash a pull request into its base, but only while its branch points to a commit.

        :param repository: The repository, as owner/name.
        :param number: The number of the pull request.
        :param commit: The full SHA of the commit its branch must point to.
        :raises GitHubError: GitHub refused the merge, also because the branch points elsewhere.
        """
        content = json.dumps({"merge_method": "squash", "sha": commit}).encode()
        url = f"{API_URL}/repos/{repository}/pulls/{number}/merge"
        if self._json(self._request(url, content, method="PUT")).get("merged") is not True:
            msg = f"{url} answered that it did not merge"
            raise GitHubError(msg)

    def branch_commit(self, repository: str, branch: str) -> str | None:
        """
        Return the commit a branch points to, or None when there is no such branch.

        :param repository: The repository, as owner/name.
        :param branch: The name of the branch.
        :raises GitHubError: GitHub refused the request, or answered no commit.
        """
        url = f"{API_URL}/repos/{repository}/git/ref/heads/{urllib.parse.quote(branch)}"
        try:
            found = self._json(self._request(url))
        except NotFoundError:
            return None
        commit = (found.get("object") or {}).get("sha")
        if not isinstance(commit, str) or not is_commit(commit):
            msg = f"{url} answered no commit"
            raise GitHubError(msg)
        return commit

    def branches(self, repository: str, prefix: str) -> list[str]:
        """
        Return the names of the branches that start with a prefix.

        :param repository: The repository, as owner/name.
        :param prefix: What the names start with, such as admit/.
        :raises GitHubError: GitHub refused the request, or answered no list of branches.
        """
        url = f"{API_URL}/repos/{repository}/git/matching-refs/heads/{urllib.parse.quote(prefix)}"
        found = self._answer(self._request(url))
        if not isinstance(found, list) or not all(
            isinstance(ref, dict) and isinstance(ref.get("ref"), str) for ref in found
        ):
            msg = f"{url} answered no list of branches"
            raise GitHubError(msg)
        return [ref["ref"].removeprefix("refs/heads/") for ref in found]

    def set_branch(self, repository: str, branch: str, commit: str) -> None:
        """
        Point a branch at a commit, creating the branch or moving it there whatever it held.

        :param repository: The repository, as owner/name.
        :param branch: The name of the branch.
        :param commit: The full SHA of the commit.
        :raises GitHubError: GitHub refused a request.
        """
        refs = f"{API_URL}/repos/{repository}/git/refs"
        if self.branch_commit(repository, branch) is None:
            content = json.dumps({"ref": f"refs/heads/{branch}", "sha": commit}).encode()
            self._json(self._request(refs, content), expected=201)
            return
        content = json.dumps({"sha": commit, "force": True}).encode()
        url = f"{refs}/heads/{urllib.parse.quote(branch)}"
        self._json(self._request(url, content, method="PATCH"))

    def delete_branch(self, repository: str, branch: str) -> None:
        """
        Delete a branch, unless it is gone already.

        :param repository: The repository, as owner/name.
        :param branch: The name of the branch.
        :raises GitHubError: GitHub refused the request.
        """
        url = f"{API_URL}/repos/{repository}/git/refs/heads/{urllib.parse.quote(branch)}"
        status, answer = self._transport(self._request(url, method="DELETE"))
        with answer:
            body = _read(answer, 1000)
        # 422 is the answer for a branch that does not exist
        if status not in {204, 404, 422}:
            msg = f"{url} answered {status}: {body[:500]!r}"
            raise GitHubError(msg)

    def file(self, repository: str, path: str, ref: str) -> tuple[bytes, str] | None:
        """
        Return the content of a file at a branch or commit and the SHA of its blob, or None.

        None is for a file that does not exist there.

        :param repository: The repository, as owner/name.
        :param path: The path of the file in the repository.
        :param ref: The branch or the full SHA of the commit.
        :raises GitHubError: GitHub refused the request, or answered no file.
        """
        query = urllib.parse.urlencode({"ref": ref})
        url = f"{API_URL}/repos/{repository}/contents/{urllib.parse.quote(path)}?{query}"
        try:
            found = self._json(self._request(url))
        except NotFoundError:
            return None
        content, sha = found.get("content"), found.get("sha")
        if (
            found.get("type") != "file"
            or found.get("encoding") != "base64"
            or not isinstance(content, str)
            or not isinstance(sha, str)
        ):
            msg = f"{url} answered no file"
            raise GitHubError(msg)
        try:
            return base64.b64decode(content), sha
        except ValueError as err:
            msg = f"{url} answered a file that cannot be read: {err}"
            raise GitHubError(msg) from err

    def has_folder(self, repository: str, path: str, ref: str) -> bool:
        """
        Return whether a repository has a folder at a branch or commit.

        :param repository: The repository, as owner/name.
        :param path: The path of the folder in the repository.
        :param ref: The branch or the full SHA of the commit.
        :raises GitHubError: GitHub refused the request.
        """
        query = urllib.parse.urlencode({"ref": ref})
        url = f"{API_URL}/repos/{repository}/contents/{urllib.parse.quote(path)}?{query}"
        try:
            # the listing of a folder is a list, a file is an object
            return isinstance(self._answer(self._request(url)), list)
        except NotFoundError:
            return False

    def has_commit(self, repository: str, ref: str, path: str, author: str) -> bool:
        """
        Return whether an account authored a commit that changed a path, in the history of a ref.

        GitHub matches the commits by the account, not by the name a commit gives.

        :param repository: The repository, as owner/name.
        :param ref: The branch or the full SHA of the commit whose history is searched.
        :param path: The file or folder the commit changed.
        :param author: The GitHub handle of the account.
        :raises GitHubError: GitHub refused the request, or answered no list of commits.
        """
        query = urllib.parse.urlencode({"sha": ref, "path": path, "author": author, "per_page": 1})
        url = f"{API_URL}/repos/{repository}/commits?{query}"
        found = self._answer(self._request(url))
        if not isinstance(found, list):
            msg = f"{url} answered no list of commits"
            raise GitHubError(msg)
        return bool(found)

    def put_file(
        self,
        repository: str,
        branch: str,
        path: str,
        content: bytes,
        message: str,
        *,
        replaces: str | None = None,
    ) -> None:
        """
        Commit a file to a branch.

        :param repository: The repository, as owner/name.
        :param branch: The name of the branch.
        :param path: The path of the file in the repository.
        :param content: The content of the file.
        :param message: The commit message.
        :param replaces: The blob SHA of the file it replaces; None for a file that does not
            exist on the branch yet.
        :raises GitHubError: GitHub refused the request.
        """
        data = {
            "message": message,
            "content": base64.b64encode(content).decode(),
            "branch": branch,
        }
        if replaces is not None:
            data["sha"] = replaces
        url = f"{API_URL}/repos/{repository}/contents/{urllib.parse.quote(path)}"
        # GitHub answers 200 for a file it updated and 201 for one it created
        expected = 201 if replaces is None else 200
        self._json(self._request(url, json.dumps(data).encode(), method="PUT"), expected=expected)

    def create_issue(
        self, repository: str, title: str, body: str, labels: list[str]
    ) -> tuple[int, str]:
        """
        Open an issue and return its number and address.

        :param repository: The repository, as owner/name.
        :param title: The title of the issue.
        :param body: The text of the issue, in Markdown.
        :param labels: The labels of the issue, which exist on the repository.
        :raises GitHubError: GitHub refused the request, or answered an issue that cannot be read.
        """
        content = json.dumps({"title": title, "body": body, "labels": labels}).encode()
        request = self._request(f"{API_URL}/repos/{repository}/issues", content)
        found = self._json(request, expected=201)
        try:
            return _id(found.get("number")), _text(found.get("html_url"))
        except TypeError as err:
            msg = f"GitHub answered an issue that cannot be read: {err!r}"
            raise GitHubError(msg) from err

    def update_issue(self, repository: str, number: int, body: str) -> None:
        """
        Replace the text of an issue.

        :param repository: The repository, as owner/name.
        :param number: The number of the issue.
        :param body: The new text of the issue, in Markdown.
        :raises GitHubError: GitHub refused the request.
        """
        content = json.dumps({"body": body}).encode()
        url = f"{API_URL}/repos/{repository}/issues/{number}"
        self._json(self._request(url, content, method="PATCH"))

    def close_issue(self, repository: str, number: int) -> None:
        """
        Close an issue as completed.

        :param repository: The repository, as owner/name.
        :param number: The number of the issue.
        :raises GitHubError: GitHub refused the request.
        """
        content = json.dumps({"state": "closed", "state_reason": "completed"}).encode()
        url = f"{API_URL}/repos/{repository}/issues/{number}"
        self._json(self._request(url, content, method="PATCH"))

    def id_token(self, request_url: str, audience: str) -> str:
        """
        Return a new OpenID Connect token of the workflow job, for an audience.

        The token of the client is the one the job requests its identity tokens with.

        :param request_url: The address the job requests its identity tokens at.
        :param audience: Who the identity token is for.
        :raises GitHubError: GitHub answered no identity token.
        :raises OSError: The request could not be sent.
        """
        request = self._request(f"{request_url}&{urllib.parse.urlencode({'audience': audience})}")
        # the token service answers plain JSON
        request.add_header("Accept", "application/json")
        found = self._answer(request)
        token = found.get("value") if isinstance(found, dict) else None
        if not isinstance(token, str) or not token:
            msg = f"{request.full_url} answered no identity token"
            raise GitHubError(msg)
        return token

    def _graphql(
        self, query: str, variables: dict[str, str]
    ) -> tuple[dict[str, Any], dict[str, str]]:
        """
        Run a GraphQL query and return its data and the errors by the field they are about.

        A repository that does not exist is None in the data and no error.

        :param query: The query.
        :param variables: The values of its variables.
        :raises GitHubError: GitHub refused the query, or reported an error about no field.
        """
        content = json.dumps({"query": query, "variables": variables}).encode()
        answer = self._json(self._request(GRAPHQL_URL, content))
        data = answer.get("data")
        errors: dict[str, str] = {}
        for error in answer.get("errors") or []:
            path = error.get("path") if isinstance(error, dict) else None
            # a repository that does not exist, or is not public, is an error of its own and null
            if isinstance(path, list) and path and isinstance(path[0], str):
                if error.get("type") != "NOT_FOUND":
                    errors.setdefault(path[0], str(error.get("message") or error)[:500])
            else:
                data = None
        if not isinstance(data, dict):
            msg = f"GitHub refused the query: {str(answer)[:500]}"
            raise GitHubError(msg)
        return data, errors

    def _pages[T](self, url: str, size: int, parse: Callable[[dict[str, Any]], T]) -> list[T]:
        """
        Return every item of a listing of the API, read page by page.

        :param url: The address of the listing.
        :param size: The items per page.
        :param parse: Returns an item as the API answers it.
        :raises GitHubError: GitHub refused a request, or answered an item that cannot be read.
        """
        result: list[T] = []
        separator = "&" if "?" in url else "?"
        for page in itertools.count(1):
            address = f"{url}{separator}per_page={size}&page={page}"
            listed = self._answer(self._request(address))
            if not isinstance(listed, list):
                msg = f"{address} answered no list"
                raise GitHubError(msg)
            try:
                result += [parse(item) for item in listed]
            except (KeyError, TypeError) as err:
                msg = f"{address} answered an item that cannot be read: {err!r}"
                raise GitHubError(msg) from err
            if len(listed) < size:
                break
        return result

    def _json(self, request: urllib.request.Request, expected: int = 200) -> dict[str, Any]:
        """
        Send a request to the API and return the JSON object it answers.

        :param request: The request.
        :param expected: The status of a successful answer.
        :raises NotFoundError: GitHub answered that it does not exist.
        :raises GitHubError: GitHub answered another status or no JSON object.
        """
        data = self._answer(request, expected)
        if not isinstance(data, dict):
            msg = f"{request.full_url} answered no JSON object"
            raise GitHubError(msg)
        return data

    def _answer(self, request: urllib.request.Request, expected: int = 200) -> Any:
        """
        Send a request to the API and return the JSON it answers.

        :param request: The request.
        :param expected: The status of a successful answer.
        :raises NotFoundError: GitHub answered that it does not exist.
        :raises GitHubError: GitHub answered another status or no JSON.
        """
        status, answer = self._transport(request)
        with answer:
            body = _read(answer, _MAX_ANSWER_SIZE + 1)
        if status != expected:
            msg = f"{request.full_url} answered {status}: {body[:500]!r}"
            raise (NotFoundError if status == 404 else GitHubError)(msg)  # noqa: PLR2004
        if len(body) > _MAX_ANSWER_SIZE:
            msg = f"{request.full_url} answered more than {_MAX_ANSWER_SIZE} bytes"
            raise GitHubError(msg)
        try:
            return json.loads(body)
        except ValueError as err:
            msg = f"{request.full_url} answered no JSON: {err}"
            raise GitHubError(msg) from err

    def _request(
        self,
        url: str,
        content: bytes | None = None,
        *,
        authenticated: bool = True,
        method: str | None = None,
    ) -> urllib.request.Request:
        """
        Return a request to GitHub, a POST when it has content and no other method.

        :param url: The address.
        :param content: The JSON body.
        :param authenticated: Whether to send the token.
        :param method: The HTTP method.
        """
        headers = {"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"}
        if authenticated and self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        if content is not None:
            headers["Content-Type"] = "application/json"
        # https only
        return urllib.request.Request(url, content, headers, method=method)  # noqa: S310


def _repository(node: dict[str, Any]) -> RepositoryInfo:
    """
    Return a repository as the GraphQL API answers it.

    :param node: The repository in the answer.
    :raises GitHubError: The answer is not as queried.
    """
    try:
        releases = [
            Release(
                tag=release["tagName"],
                commit=(release["tagCommit"] or {}).get("oid", ""),
                published=release["publishedAt"],
                prerelease=release["isPrerelease"],
            )
            for release in node["releases"]["nodes"]
            # a draft is not released; only a token with push access sees it
            if not release["isDraft"] and release["publishedAt"]
        ]
        return RepositoryInfo(
            name=node["nameWithOwner"],
            owner=node["owner"]["login"],
            repository_id=_id(node["databaseId"]),
            owner_id=_id(node["owner"]["databaseId"]),
            private=node["isPrivate"],
            archived=node["isArchived"],
            has_issues=node["hasIssuesEnabled"],
            license=(node["licenseInfo"] or {}).get("key"),
            releases=releases,
        )
    except (KeyError, TypeError, AttributeError) as err:
        msg = f"GitHub answered a repository that cannot be read: {err!r}"
        raise GitHubError(msg) from err


def _issue(found: dict[str, Any]) -> IssueInfo:
    """
    Return an issue as the API answers it.

    :param found: The issue in the answer.
    :raises KeyError: A field is missing.
    :raises TypeError: A field is of another type.
    """
    return IssueInfo(
        number=_id(found["number"]),
        author=_text(found["user"]["login"]),
        body=_text(found["body"] or ""),
        labels=[_text(label["name"]) for label in found["labels"]],
        open=found["state"] == "open",
        pull_request="pull_request" in found,
    )


def _comment(comment: dict[str, Any]) -> Comment:
    """
    Return a comment as the API answers it.

    :param comment: The comment in the answer.
    :raises KeyError: A field is missing.
    :raises TypeError: A field is of another type.
    """
    return Comment(
        id=_id(comment["id"]),
        author=_text(comment["user"]["login"]),
        body=_text(comment["body"] or ""),
    )


def _pull_request(pull: dict[str, Any]) -> PullRequest:
    """
    Return a pull request as the API answers it.

    :param pull: The pull request in the answer.
    :raises KeyError: A field is missing.
    :raises TypeError: A field is of another type.
    """
    head_repository = pull["head"]["repo"]
    return PullRequest(
        number=_id(pull["number"]),
        url=_text(pull["html_url"]),
        author=_text(pull["user"]["login"]),
        head_repository=None if head_repository is None else _text(head_repository["full_name"]),
        branch=_text(pull["head"]["ref"]),
        body=_text(pull["body"] or ""),
        head=_text(pull["head"]["sha"]),
        base=_text(pull["base"]["ref"]),
        draft=pull["draft"] is True,
        labels=[_text(label["name"]) for label in pull["labels"]],
        created=_text(pull["created_at"]),
    )


def _changed_file(file: dict[str, Any]) -> tuple[str, str]:
    """
    Return the path of a file a pull request changes, and how, as the API answers it.

    :param file: The file in the answer.
    :raises KeyError: A field is missing.
    :raises TypeError: A field is of another type.
    """
    return _text(file["filename"]), _text(file["status"])


def _commit_author(commit: dict[str, Any]) -> str | None:
    """
    Return the account that authored a commit as the API answers it, None when GitHub knows none.

    :param commit: The commit in the answer.
    :raises KeyError: A field is missing.
    :raises TypeError: A field is of another type.
    """
    author = commit["author"]
    return None if author is None else _text(author["login"])


def _reviewer(review: dict[str, Any]) -> str:
    """
    Return the account that wrote a review, as the API answers it.

    :param review: The review in the answer.
    :raises KeyError: A field is missing.
    :raises TypeError: A field is of another type.
    """
    return _text(review["user"]["login"])


def _id(value: object) -> int:
    """
    Return an id GitHub answered.

    :param value: The id in the answer.
    :raises TypeError: It is no id.
    """
    if type(value) is not int:
        msg = f"{value!r} is no id"
        raise TypeError(msg)
    return value


def _text(value: object) -> str:
    """
    Return a text GitHub answered.

    :param value: The text in the answer.
    :raises TypeError: It is no text.
    """
    if not isinstance(value, str):
        msg = f"{value!r} is no text"
        raise TypeError(msg)
    return value


def _read(body: BinaryIO, size: int) -> bytes:
    """
    Return up to size bytes of the body of a response.

    :param body: The body.
    :param size: The most bytes to read.
    :raises GitHubError: The response broke off.
    """
    try:
        return body.read(size)
    except http.client.HTTPException as err:
        msg = f"the answer broke off: {err!r}"
        raise GitHubError(msg) from err
