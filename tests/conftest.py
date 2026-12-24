"""Fixtures for the tests of the registry: a registry in a temporary folder."""

from __future__ import annotations

import base64
import hashlib
import io
import itertools
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import urllib.request
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, BinaryIO
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

ROOT = Path(__file__).parent.parent
DOMAIN = "sample_music"
ADDED = "2026-10-01T12:00:00Z"
RELEASED = "2026-11-01T12:00:00Z"
CHECKED = "2026-11-02T03:00:00Z"
# the reading of a version the reading passed in full, which the index offers
PASSED = {"verdict": "pass", "read": CHECKED}
COMMIT = "0123456789abcdef0123456789abcdef01234567"
CONTENT_HASH = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
ICON = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
    '<path fill="#fff" d="M0 0h24v24H0z"/></svg>'
)
RESERVED = {
    "builtin_providers": ["builtin_one", "moving_one"],
    "core_controllers": ["players"],
    "reserved_names": ["library"],
    "moving": ["moving_one"],
}
NIGHTLY_IMAGE = "ghcr.io/music-assistant/server:nightly"
BETA_IMAGE = "ghcr.io/music-assistant/server:beta"
# the top-level folder of an archive GitHub serves
ARCHIVE_ROOT = "someone-sample-0123456"
# the ids GitHub gives the sample repository and its owner
REPOSITORY_ID = 101
OWNER_ID = 201
# the account of the app that opens the pull requests of submissions
BOT_LOGIN = "a-bot[bot]"
# when the pull requests of the fake GitHub opened
PULL_CREATED = "2026-11-16T12:00:00Z"


def manifest(domain: str = DOMAIN, requirements: Sequence[str] = ()) -> dict[str, Any]:
    """
    Return the manifest of a music provider.

    :param domain: The domain of the provider.
    :param requirements: The requirements of the provider.
    """
    return {
        "type": "music",
        "domain": domain,
        "name": "Sample music",
        "description": "A provider for the tests",
        "codeowners": ["@someone"],
        "requirements": list(requirements),
    }


def provider_file(domain: str = DOMAIN, **changes: Any) -> dict[str, Any]:
    """
    Return the content of a valid provider.json.

    :param domain: The domain of the provider.
    :param changes: Keys to set; a value of None removes the key.
    """
    data: dict[str, Any] = {
        "domain": domain,
        "repository": "someone/ma-sample",
        "repository_id": REPOSITORY_ID,
        "owner_id": OWNER_ID,
        "folder": f"providers/{domain}",
        "status": "listed",
        "added": ADDED,
    }
    data.update(changes)
    return {key: value for key, value in data.items() if value is not None}


def version_file(
    version: str = "1.0.0",
    domain: str = DOMAIN,
    channels: Mapping[str, bool] | None = None,
    **changes: Any,
) -> dict[str, Any]:
    """
    Return the content of a valid version file.

    :param version: The version.
    :param domain: The domain of the provider.
    :param channels: Whether the version passed, by channel; nightly passed when omitted.
    :param changes: Keys to set; a value of None removes the key.
    """
    channels = {"nightly": True} if channels is None else channels
    data: dict[str, Any] = {
        "version": version,
        "tag": f"v{version}",
        "commit": COMMIT,
        "folder": f"providers/{domain}",
        "content_hash": CONTENT_HASH,
        "manifest": manifest(domain, ["some-package==1.0"]),
        "requirements": ["some-package==1.0"],
        "released": RELEASED,
        "icon_svg": ICON,
        "checks": {
            channel: {"passed": True, "checked": CHECKED}
            if passed
            else {"passed": False, "checked": CHECKED, "reason": "it does not load"}
            for channel, passed in channels.items()
        },
    }
    data.update(changes)
    return {key: value for key, value in data.items() if value is not None}


@dataclass
class Files:
    """A registry in a folder, with helpers to write its files."""

    root: Path

    def write(self, path: str, data: Any) -> Path:
        """
        Write a JSON file of the registry.

        :param path: The file, relative to the root.
        :param data: The content; a str is written as it is.
        """
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
        return target

    def provider(self, domain: str = DOMAIN, **changes: Any) -> Path:
        """
        Write a provider.json.

        :param domain: The domain, also the name of the folder.
        :param changes: Keys to set in the file.
        """
        return self.write(f"providers/{domain}/provider.json", provider_file(domain, **changes))

    def version(
        self,
        version: str = "1.0.0",
        domain: str = DOMAIN,
        channels: Mapping[str, bool] | None = None,
        **changes: Any,
    ) -> Path:
        """
        Write a version file.

        :param version: The version, also the name of the file.
        :param domain: The domain of the provider.
        :param channels: Whether the version passed, by channel; nightly passed when omitted.
        :param changes: Keys to set in the file.
        """
        data = version_file(version, domain, channels, **changes)
        return self.write(f"providers/{domain}/versions/{version}.json", data)


@pytest.fixture
def files(tmp_path: Path) -> Files:
    """Return a registry without providers, for the channels nightly and beta."""
    registry = Files(tmp_path)
    registry.write(
        "channels.json",
        {
            "channels": {
                "nightly": {"image": NIGHTLY_IMAGE},
                "beta": {"image": BETA_IMAGE, "frozen": False},
            }
        },
    )
    registry.write("reserved_domains.json", RESERVED)
    return registry


def build_archive(
    files: Mapping[str, bytes],
    *,
    extra: Sequence[tarfile.TarInfo] = (),
) -> bytes:
    """
    Return a repository as GitHub archives it: one top-level folder, each folder before its files.

    :param files: The content of each file, by path in the repository.
    :param extra: Members added after the files, named by their full path in the archive.
    """
    folders = {parent for path in files for parent in PurePosixPath(path).parents}
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for folder in sorted(folders, key=str):
            info = tarfile.TarInfo(str(PurePosixPath(ARCHIVE_ROOT, folder)))
            info.type, info.mode = tarfile.DIRTYPE, 0o755
            tar.addfile(info)
        for path, content in files.items():
            info = tarfile.TarInfo(f"{ARCHIVE_ROOT}/{path}")
            info.size, info.mode = len(content), 0o644
            tar.addfile(info, io.BytesIO(content))
        for info in extra:
            tar.addfile(info)
    return buffer.getvalue()


def member(name: str, kind: bytes, linkname: str = "") -> tarfile.TarInfo:
    """
    Return an archive member that is not a regular file.

    :param name: The full path in the archive.
    :param kind: The tarfile type of the member.
    :param linkname: The target of a link.
    """
    info = tarfile.TarInfo(name)
    info.type, info.linkname = kind, linkname
    return info


def write_tree(folder: Path, content: Mapping[str, bytes]) -> None:
    """
    Write files below a folder.

    :param folder: The folder.
    :param content: The content of each file, by relative path.
    """
    for path, data in content.items():
        target = folder / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)


def provider_archive(domain: str = DOMAIN, code: bytes = b"VALUE = 1\n", **changes: Any) -> bytes:
    """
    Return a GitHub archive of a repository with one valid provider in providers/<domain>.

    :param domain: The domain of the provider.
    :param code: The content of its __init__.py.
    :param changes: Keys to set in its manifest.
    """
    content = json.dumps({**manifest(domain), **changes}).encode()
    return build_archive(
        {f"providers/{domain}/manifest.json": content, f"providers/{domain}/__init__.py": code}
    )


class FakeGitHub:
    """A transport that answers as GitHub does, for the repositories, archives and issues it has."""

    def __init__(self) -> None:
        """Initialize a GitHub without repositories."""
        # the GraphQL node of each repository, by owner/name
        self.repositories: dict[str, dict[str, Any]] = {}
        # a GraphQL error about a repository instead of its node, by owner/name
        self.errors: dict[str, dict[str, Any]] = {}
        # the archive of each commit, by (owner/name, commit)
        self.archives: dict[tuple[str, str], bytes] = {}
        # the text of each release that has one, by (owner/name, tag)
        self.release_bodies: dict[tuple[str, str], str] = {}
        # what reading the answer to an address raises, by address
        self.broken: dict[str, Exception] = {}
        self.created: list[tuple[str, dict[str, Any]]] = []
        # each issue as the API answers it, by (owner/name, number)
        self.issue_answers: dict[tuple[str, int], dict[str, Any]] = {}
        # the comments of each issue or pull request, by (owner/name, number)
        self.comments: dict[tuple[str, int], list[dict[str, Any]]] = {}
        # the pull requests of each repository as the API answers them, open or closed
        self.pulls: dict[str, list[dict[str, Any]]] = {}
        # the commit of each branch, by (owner/name, branch)
        self.branches: dict[tuple[str, str], str] = {}
        # the files the contents API reads, by owner/name, branch or commit, and path
        self.contents: dict[tuple[str, str, str], bytes] = {}
        # the folders the contents API lists, as owner/name, branch or commit, and path
        self.folders: set[tuple[str, str, str]] = set()
        # the accounts that authored commits of a path in the history of a branch, by owner/name,
        # branch and path
        self.authors: dict[tuple[str, str, str], list[str]] = {}
        # the files committed through the contents API and their commit messages, by owner/name,
        # branch and path
        self.files: dict[tuple[str, str, str], bytes] = {}
        self.messages: dict[tuple[str, str, str], str] = {}
        # the accounts that authored the commits on each branch since it was made, by owner/name
        # and branch; a file committed through the contents API is a commit of the bot
        self.commits: dict[tuple[str, str], list[str | None]] = {}
        # the reviews of each pull request as the API answers them, by (owner/name, number)
        self.reviews: dict[tuple[str, int], list[dict[str, Any]]] = {}
        # the check runs of each commit as the API answers them, by (owner/name, commit)
        self.check_runs: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.requests: list[urllib.request.Request] = []
        self._ids = itertools.count(1)

    def repository(
        self,
        name: str = "someone/ma-sample",
        releases: Sequence[dict[str, Any]] = (),
        **changes: Any,
    ) -> None:
        """
        Add a repository.

        :param name: The repository, as owner/name.
        :param releases: Its releases, newest first, as made by release().
        :param changes: Fields of the GraphQL node to set.
        """
        self.repositories[name] = {
            "nameWithOwner": name,
            "databaseId": REPOSITORY_ID,
            "isPrivate": False,
            "isArchived": False,
            "hasIssuesEnabled": True,
            "owner": {"login": name.split("/", maxsplit=1)[0], "databaseId": OWNER_ID},
            "licenseInfo": {"key": "mit"},
            "releases": {"nodes": list(releases)},
            **changes,
        }

    def issue(self, repository: str, number: int, body: str, **changes: Any) -> None:
        """
        Add an issue with the label of a submission.

        :param repository: The repository, as owner/name.
        :param number: The number of the issue.
        :param body: The text of the issue.
        :param changes: Fields of the answer to set.
        """
        self.issue_answers[repository, number] = {
            "number": number,
            "user": {"login": "someone"},
            "body": body,
            "labels": [{"name": "submission"}],
            "state": "open",
            **changes,
        }

    def pull(self, repository: str, branch: str, body: str, **changes: Any) -> dict[str, Any]:
        """
        Add an open pull request of the bot from a branch of the repository, and return it.

        :param repository: The repository, as owner/name.
        :param branch: The branch of the pull request.
        :param body: The text of the pull request.
        :param changes: Fields of the answer to set.
        """
        pulls = self.pulls.setdefault(repository, [])
        number = 100 + len(pulls)
        pull = {
            "number": number,
            "html_url": f"https://github.com/{repository}/pull/{number}",
            "user": {"login": BOT_LOGIN},
            "head": {"ref": branch, "repo": {"full_name": repository}},
            "base": {"ref": "main"},
            "body": body,
            "state": "open",
            "draft": False,
            "labels": [],
            "created_at": PULL_CREATED,
            **changes,
        }
        # the commit its branch points to, one of its own
        head = hashlib.sha256(f"{repository}#{number}".encode()).hexdigest()[:40]
        pull["head"].setdefault("sha", head)
        pulls.append(pull)
        return pull

    def __call__(self, request: urllib.request.Request) -> tuple[int, BinaryIO]:
        """Answer a request."""
        self.requests.append(request)
        status, body = self._answer(request)
        if (error := self.broken.get(request.full_url)) is not None:
            return status, _Broken(error)
        return status, io.BytesIO(body)

    def _answer(self, request: urllib.request.Request) -> tuple[int, bytes]:
        """Return the status and the body of the answer to a request."""
        url = request.full_url
        if url == "https://api.github.com/graphql":
            return 200, json.dumps(self._graphql(request)).encode()
        if url.startswith("https://codeload.github.com/"):
            owner, name, _, commit = url.removeprefix("https://codeload.github.com/").split("/")
            archive = self.archives.get((f"{owner}/{name}", commit))
            return (200, archive) if archive is not None else (404, b"Not Found")
        if url.startswith("https://api.github.com/repos/"):
            return self._repository_api(request)
        return 404, b"{}"

    def _repository_api(self, request: urllib.request.Request) -> tuple[int, bytes]:
        """Answer for the releases, issues, pull requests, branches, files and commits."""
        url = request.full_url
        found = re.fullmatch(r"https://api\.github\.com/repos/([\w-]+/[\w-]+)/(.+)", url)
        assert found is not None, url
        repository, path = found[1], found[2]
        if path.startswith("releases/tags/"):
            return self._release(repository, unquote(path.removeprefix("releases/tags/")))
        if path.startswith("pulls"):
            return self._pulls(request, repository, path)
        if path.startswith("issues"):
            return self._issues(request, repository, path)
        if path.startswith("contents/"):
            return self._contents(request, repository, path)
        if path.startswith("commits"):
            return self._commits(request, repository, path)
        return self._git(request, repository, path)

    def _release(self, repository: str, tag: str) -> tuple[int, bytes]:
        """Read a published release by its tag; GitHub answers null for one without text."""
        nodes = self.repositories.get(repository, {}).get("releases", {}).get("nodes", [])
        if not any(node["tagName"] == tag and not node["isDraft"] for node in nodes):
            return 404, b'{"message": "Not Found"}'
        answer = {"tag_name": tag, "body": self.release_bodies.get((repository, tag))}
        return 200, json.dumps(answer).encode()

    def _issues(
        self, request: urllib.request.Request, repository: str, path: str
    ) -> tuple[int, bytes]:
        """Open, list, read or change issues, or list, add or update a comment."""
        if path == "issues":
            return self._create_issue(request, repository)
        if path.startswith("issues?"):
            query = parse_qs(urlsplit(request.full_url).query)
            assert query["state"] == ["open"]
            size, page = int(query["per_page"][0]), int(query["page"][0])
            listed = [
                issue
                for (owner, _), issue in sorted(self.issue_answers.items())
                if owner == repository
                and issue["state"] == "open"
                and query["labels"][0] in [label["name"] for label in issue["labels"]]
            ]
            return 200, json.dumps(listed[(page - 1) * size : page * size]).encode()
        if found := re.fullmatch(r"issues/(\d+)", path):
            issue = self.issue_answers.get((repository, int(found[1])))
            if issue is not None and request.get_method() == "PATCH":
                issue.update(request_json(request))
            return (404, b"{}") if issue is None else (200, json.dumps(issue).encode())
        if found := re.fullmatch(r"issues/comments/(\d+)", path):
            assert request.get_method() == "PATCH"
            [comment] = [
                c for c in itertools.chain(*self.comments.values()) if c["id"] == int(found[1])
            ]
            comment["body"] = request_json(request)["body"]
            return 200, json.dumps(comment).encode()
        if found := re.fullmatch(r"issues/(\d+)/comments\b.*", path):
            return self._comments(request, repository, int(found[1]))
        return 404, b"{}"

    def _create_issue(self, request: urllib.request.Request, repository: str) -> tuple[int, bytes]:
        """Open an issue as the account of a workflow."""
        data = request_json(request)
        self.created.append((repository, data))
        number = 1 + max((n for owner, n in self.issue_answers if owner == repository), default=0)
        self.issue(
            repository,
            number,
            data["body"],
            title=data["title"],
            user={"login": "github-actions[bot]"},
            labels=[{"name": label} for label in data.get("labels", [])],
        )
        url = f"https://github.com/{repository}/issues/{number}"
        return 201, json.dumps({"number": number, "html_url": url}).encode()

    def _git(
        self, request: urllib.request.Request, repository: str, path: str
    ) -> tuple[int, bytes]:
        """Read, create or move a branch."""
        method = request.get_method()
        if found := re.fullmatch(r"git/matching-refs/heads/(.*)", path):
            prefix = unquote(found[1])
            refs = [
                {"ref": f"refs/heads/{branch}"}
                for owner, branch in sorted(self.branches)
                if owner == repository and branch.startswith(prefix)
            ]
            return 200, json.dumps(refs).encode()
        if found := re.fullmatch(r"git/ref/heads/(.+)", path):
            commit = self.branches.get((repository, unquote(found[1])))
            answer = {"object": {"sha": commit, "type": "commit"}}
            return (404, b"{}") if commit is None else (200, json.dumps(answer).encode())
        if path == "git/refs" and method == "POST":
            data = request_json(request)
            branch = data["ref"].removeprefix("refs/heads/")
            assert (repository, branch) not in self.branches
            self.branches[repository, branch] = data["sha"]
            return 201, b"{}"
        if found := re.fullmatch(r"git/refs/heads/(.+)", path):
            return self._move_branch(request, repository, unquote(found[1]))
        return 404, b"{}"

    def _commits(
        self, request: urllib.request.Request, repository: str, path: str
    ) -> tuple[int, bytes]:
        """List the commits of an account that changed a path, at most one, or check runs."""
        query = parse_qs(urlsplit(request.full_url).query)
        if checked := re.fullmatch(r"commits/([0-9a-f]{40})/check-runs\?.+", path):
            # the latest runs of a check on a commit, made by an app
            assert query["filter"] == ["latest"]
            runs = [
                run
                for run in self.check_runs.get((repository, checked[1]), [])
                if [run["name"]] == query["check_name"]
                and [str(run["app"]["id"])] == query["app_id"]
            ]
            return 200, json.dumps({"total_count": len(runs), "check_runs": runs}).encode()
        assert query["per_page"] == ["1"]
        authors = self.authors.get((repository, query["sha"][0], query["path"][0]), [])
        # GitHub matches the handle of the account without case
        found = [
            {"sha": "0" * 40} for author in authors if author.lower() == query["author"][0].lower()
        ]
        return 200, json.dumps(found[:1]).encode()

    def _contents(
        self, request: urllib.request.Request, repository: str, path: str
    ) -> tuple[int, bytes]:
        """Read a file at a branch or commit, or commit a file to a branch."""
        if found := re.fullmatch(r"contents/([^?]+)\?ref=(.+)", path):
            assert request.get_method() == "GET"
            key = (repository, unquote(found[2]), unquote(found[1]))
            if key in self.folders:
                return 200, json.dumps([{"type": "file", "name": "manifest.json"}]).encode()
            if (content := self.contents.get(key)) is None:
                return 404, b"{}"
            answer = {
                "type": "file",
                "encoding": "base64",
                # GitHub breaks the content into lines
                "content": base64.encodebytes(content).decode(),
                "sha": blob_sha(content),
            }
            return 200, json.dumps(answer).encode()
        assert request.get_method() == "PUT"
        data = request_json(request)
        key = (repository, data["branch"], unquote(path.removeprefix("contents/")))
        assert (repository, data["branch"]) in self.branches
        assert key not in self.files
        # a file that exists where the branch was made from is replaced by its blob only
        base = self.contents.get((repository, self.branches[key[:2]], key[2]))
        assert data.get("sha") == (None if base is None else blob_sha(base))
        self.files[key] = base64.b64decode(data["content"])
        self.messages[key] = data["message"]
        self.commits.setdefault(key[:2], []).append(BOT_LOGIN)
        # GitHub answers 200 for a file it updated and 201 for one it created
        return (201 if base is None else 200), b"{}"

    def _move_branch(
        self, request: urllib.request.Request, repository: str, branch: str
    ) -> tuple[int, bytes]:
        """Point a branch at another commit, or delete it; either drops its files and commits."""
        for key in [key for key in self.files if key[:2] == (repository, branch)]:
            del self.files[key]
        self.commits.pop((repository, branch), None)
        if request.get_method() == "DELETE":
            gone = self.branches.pop((repository, branch), None) is None
            return (422, b'{"message": "Reference does not exist"}') if gone else (204, b"")
        assert request.get_method() == "PATCH"
        data = request_json(request)
        assert data["force"] is True
        self.branches[repository, branch] = data["sha"]
        return 200, b"{}"

    def _comments(
        self, request: urllib.request.Request, repository: str, number: int
    ) -> tuple[int, bytes]:
        """List the comments of an issue or a pull request, or add one."""
        comments = self.comments.setdefault((repository, number), [])
        if request.get_method() == "POST":
            comment = {
                "id": next(self._ids),
                "user": {"login": "github-actions[bot]"},
                "body": request_json(request)["body"],
                "html_url": f"https://github.com/{repository}/pull/{number}#c{len(comments)}",
            }
            comments.append(comment)
            return 201, json.dumps(comment).encode()
        query = parse_qs(urlsplit(request.full_url).query)
        size, page = int(query["per_page"][0]), int(query["page"][0])
        return 200, json.dumps(comments[(page - 1) * size : page * size]).encode()

    def _pulls(
        self, request: urllib.request.Request, repository: str, path: str
    ) -> tuple[int, bytes]:
        """List the open pull requests of a repository, or all, open one, or change one."""
        method = request.get_method()
        pulls = self.pulls.setdefault(repository, [])
        if found := re.fullmatch(r"pulls/(\d+)/(files|commits|reviews|merge)\b.*", path):
            [pull] = [pull for pull in pulls if pull["number"] == int(found[1])]
            return self._pull_request(request, repository, pull, found[2])
        if found := re.fullmatch(r"pulls/(\d+)", path):
            assert method == "PATCH"
            [pull] = [pull for pull in pulls if pull["number"] == int(found[1])]
            pull.update(request_json(request))
            return 200, json.dumps(pull).encode()
        if method == "POST":
            data = request_json(request)
            assert data["base"] == "main"
            assert (repository, data["head"]) in self.branches
            # GitHub keeps one open pull request per head and base
            if any(p["head"]["ref"] == data["head"] and p["state"] == "open" for p in pulls):
                return 422, b'{"message": "A pull request already exists"}'
            pull = self.pull(
                repository, data["head"], data["body"], title=data["title"], draft=data["draft"]
            )
            return 201, json.dumps(pull).encode()
        query = parse_qs(urlsplit(request.full_url).query)
        assert query["state"] in (["open"], ["all"])
        size, page = int(query["per_page"][0]), int(query["page"][0])
        listed = [pull for pull in pulls if query["state"] == ["all"] or pull["state"] == "open"]
        return 200, json.dumps(listed[(page - 1) * size : page * size]).encode()

    def _pull_request(
        self, request: urllib.request.Request, repository: str, pull: dict[str, Any], what: str
    ) -> tuple[int, bytes]:
        """List the files, commits or reviews of a pull request, or squash it into its base."""
        branch = (repository, pull["head"]["ref"])
        if what == "merge":
            assert request.get_method() == "PUT"
            data = request_json(request)
            assert data["merge_method"] == "squash"
            if pull["state"] != "open":
                return 405, b'{"message": "Pull Request is not mergeable"}'
            # GitHub merges the head it has unless the request pins one
            if data.get("sha", pull["head"]["sha"]) != pull["head"]["sha"]:
                return 409, b'{"message": "Head branch was modified"}'
            pull.update(state="closed", merged=True)
            return 200, b'{"merged": true}'
        if what == "files":
            # the branch was made from a commit of main, whose files it changes or adds
            base = self.branches[branch]
            items: list[dict[str, Any]] = [
                {
                    "filename": key[2],
                    "status": "modified"
                    if (repository, base, key[2]) in self.contents
                    else "added",
                }
                for key in self.files
                if key[:2] == branch
            ]
        elif what == "commits":
            items = [
                {"sha": "0" * 40, "author": None if author is None else {"login": author}}
                for author in self.commits.get(branch, [])
            ]
        else:
            items = self.reviews.get((repository, pull["number"]), [])
        query = parse_qs(urlsplit(request.full_url).query)
        size, page = int(query["per_page"][0]), int(query["page"][0])
        return 200, json.dumps(items[(page - 1) * size : page * size]).encode()

    def _graphql(self, request: urllib.request.Request) -> dict[str, Any]:
        """Answer a GraphQL query for repositories, by the variables it passes."""
        assert request.get_header("Authorization") == "Bearer a-token"
        variables = request_json(request)["variables"]
        data: dict[str, Any] = {}
        errors = []
        for key, owner in variables.items():
            if not key.startswith("o"):
                continue
            number = key.removeprefix("o")
            name = f"{owner}/{variables[f'n{number}']}"
            data[f"r{number}"] = None if name in self.errors else self.repositories.get(name)
            if name in self.errors:
                errors.append({**self.errors[name], "path": [f"r{number}"]})
            elif name not in self.repositories:
                errors.append({"type": "NOT_FOUND", "path": [f"r{number}"]})
        return {"data": data, "errors": errors} if errors else {"data": data}


class _Broken(io.BytesIO):
    """A body whose reading fails."""

    def __init__(self, error: Exception) -> None:
        """Initialize a body that raises an error when it is read."""
        super().__init__()
        self._error = error

    def read(self, size: int | None = -1) -> bytes:  # noqa: ARG002 - the signature of read
        """Raise the error."""
        raise self._error


def release(
    tag: str,
    commit: str = COMMIT,
    published: str = RELEASED,
    *,
    draft: bool = False,
    prerelease: bool = False,
) -> dict[str, Any]:
    """
    Return a release as the GraphQL API answers it.

    :param tag: The tag of the release.
    :param commit: The tagged commit.
    :param published: When it was published.
    :param draft: Whether it is a draft.
    :param prerelease: Whether it is a pre-release.
    """
    return {
        "tagName": tag,
        "isDraft": draft,
        "isPrerelease": prerelease,
        "publishedAt": None if draft else published,
        "tagCommit": {"oid": commit},
    }


def blob_sha(content: bytes) -> str:
    """
    Return the SHA git gives the blob of a file.

    :param content: The content of the file.
    """
    return hashlib.sha1(b"blob %d\0" % len(content) + content, usedforsecurity=False).hexdigest()


def request_json(request: urllib.request.Request) -> dict[str, Any]:
    """
    Return the JSON object a request sends.

    :param request: The request.
    """
    assert isinstance(request.data, bytes)
    data = json.loads(request.data)
    assert isinstance(data, dict)
    return data


# stands in for docker in the tests of scripts/check-channel.sh: it records every call, and runs the
# command of a container on this machine, with its paths mapped to the folders mounted there
_FAKE_DOCKER = """#!{python}
import json, os, subprocess, sys

VALUED = {{
    "--name", "--pull", "--platform", "--network", "--user", "--cap-drop", "--security-opt",
    "--pids-limit", "--memory", "--memory-swap", "--env", "--volume", "--workdir", "--entrypoint",
}}
args = sys.argv[1:]
with open(os.environ["FAKE_DOCKER_LOG"], "a") as log:
    log.write(json.dumps(args) + "\\n")
if args[0] != "run":
    sys.exit(0)
rest, options, mounts = args[1:], {{}}, []
while rest[0].startswith("--"):
    flag = rest.pop(0)
    if flag in VALUED:
        value = rest.pop(0)
        options[flag] = value
        if flag == "--volume":
            host, inside = value.split(":")[:2]
            mounts.append((inside, host))


def mapped(arg):
    for inside, host in mounts:
        if arg == inside or arg.startswith(inside + "/"):
            return host + arg[len(inside):]
    return arg


command = [mapped(arg) for arg in rest[1:]]
assert command[:2] == ["-m", "registry"], command
run = json.loads(os.environ["FAKE_DOCKER_COMMAND"]) + command[2:]
code = subprocess.run(run, cwd=mapped(options["--workdir"]), stdin=subprocess.DEVNULL).returncode
sys.exit(code)
"""
CHECK_CHANNEL = ROOT / "scripts" / "check-channel.sh"


def can_run_check_channel() -> bool:
    """Return whether this machine has what scripts/check-channel.sh needs besides docker."""
    return all(shutil.which(tool) for tool in ("bash", "jq", "timeout", "find"))


def run_check_channel(
    catalog: Path, channel: str, command: Sequence[str], log: Path
) -> subprocess.CompletedProcess[str]:
    """
    Run scripts/check-channel.sh with a docker that runs each container's command on this machine.

    :param catalog: The folder the script mounts as /catalog, with work/plan.json.
    :param channel: The channel.
    :param command: What runs in place of `python -m registry` in each container.
    :param log: The file the fake docker writes each of its calls to, as a JSON list.
    """
    folder = log.parent / "bin"
    folder.mkdir(exist_ok=True)
    docker = folder / "docker"
    docker.write_text(_FAKE_DOCKER.format(python=sys.executable))
    docker.chmod(0o755)
    environment = {key: value for key, value in os.environ.items() if not key.startswith("UV_")}
    environment |= {
        "PATH": f"{folder}{os.pathsep}{os.environ['PATH']}",
        "FAKE_DOCKER_LOG": str(log),
        "FAKE_DOCKER_COMMAND": json.dumps(list(command)),
        "UV_OFFLINE": "1",
    }
    bash = shutil.which("bash")
    assert bash is not None
    return subprocess.run(
        [bash, str(CHECK_CHANNEL), str(catalog), channel, "ghcr.io/music-assistant/server:nightly",
         str(catalog / "results")],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
        timeout=600,
    )  # fmt: skip


def docker_runs(log: Path) -> list[list[str]]:
    """Return the `docker run` calls the fake docker recorded."""
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    return [call for call in calls if call[0] == "run"]
