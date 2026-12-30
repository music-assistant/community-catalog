"""The Python packages a provider requires that few others use, often its maintainer's own."""

from __future__ import annotations

import functools
import io
import json
import re
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from registry.content import MAX_FOLDER_SIZE
from registry.github import USER_AGENT, urlopen

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from registry.github import Transport

# the 15,000 most downloaded packages of PyPI
POPULAR_URL = "https://hugovk.dev/top-pypi-packages/top-pypi-packages.min.json"
# the packages the newest and the stable server install themselves, whose version wins over the
# one a provider requires
SERVER_URLS = tuple(
    f"https://raw.githubusercontent.com/music-assistant/server/{branch}/requirements_all.txt"
    for branch in ("dev", "stable")
)
# the files of a version of a package
RELEASE_URL = "https://pypi.org/pypi/{name}/{version}/json"
# the most files the packages of a release may hold together
MAX_FILES = 10_000

_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
# a requirement with one exact version, with or without extras
_EXACT = re.compile(rf"({_NAME.pattern})(?:\[[^]]*\])?\s*==\s*([A-Za-z0-9.!+_-]+)")
_OK = 200
_NOT_FOUND = 404


@dataclass(frozen=True, slots=True)
class PackageFiles:
    """What the reading compares of the packages of a release, and what it cannot read."""

    # the content of each file, by pypi://<package>/<path in the wheel>
    release: dict[str, bytes] = field(default_factory=dict)
    base: dict[str, bytes] = field(default_factory=dict)
    # the requirements without an exact version, not a single pure Python wheel, or too large
    unreadable: list[str] = field(default_factory=list)


class Packages:
    """The packages on PyPI that few others than a provider use."""

    def __init__(self, transport: Transport = urlopen) -> None:
        """
        Initialize the packages.

        :param transport: What sends the requests.
        """
        self._transport = transport

    def compare(self, release: Sequence[str], base: Sequence[str]) -> PackageFiles:
        """
        Return the files of the packages a release requires that few others use.

        Left out are packages in wide use, those every server installs itself, and those the base
        requires in the same exact version. Of a package the base requires in another exact
        version, the files of that version are given to compare with.

        :param release: The requirements of the release.
        :param base: The requirements of the version it is read against; empty without one.
        :raises OSError: A list of packages or a package could not be fetched.
        :raises http.client.HTTPException: A download broke off.
        :raises ValueError, KeyError, TypeError: An answer is not in the format of PyPI, or a
            wheel cannot be unpacked.
        """
        result = PackageFiles()
        before = dict(exact for requirement in base if (exact := _exact(requirement)))
        for requirement in release:
            exact = _exact(requirement)
            if exact and before.get(exact[0]) == exact[1]:
                continue
            if _name(requirement) in self._in_wide_use:
                continue
            files = self._wheel(*exact) if exact else None
            if exact is None or files is None or not _fits(result.release | files):
                result.unreadable.append(requirement)
                continue
            result.release.update(files)
            if exact[0] in before:
                result.base.update(self._wheel(exact[0], before[exact[0]]) or {})
        return result

    @functools.cached_property
    def _in_wide_use(self) -> frozenset[str]:
        """Return the normalized names of the packages that are not read."""
        popular = json.loads(self._fetch(POPULAR_URL))["rows"]
        lists = {POPULAR_URL: {_name(row["project"]) for row in popular}}
        for url in SERVER_URLS:
            lines = self._fetch(url).decode().splitlines()
            lists[url] = {_name(line) for line in lines if _NAME.match(line)}
        for url, names in lists.items():
            if not names:
                msg = f"{url} answered 200 without a package"
                raise OSError(msg)
        # a server without a package installs the version a provider requires
        on_every_server = set.intersection(*(lists[url] for url in SERVER_URLS))
        return frozenset(lists[POPULAR_URL] | on_every_server)

    def _wheel(self, name: str, version: str) -> dict[str, bytes] | None:
        """
        Return every file of the wheel of a package, None when the reading cannot read it.

        :param name: The normalized name.
        :param version: The version.
        """
        url = RELEASE_URL.format(name=name, version=urllib.parse.quote(version, safe=""))
        try:
            files = json.loads(self._fetch(url))["urls"]
        except FileNotFoundError:
            return None
        wheels = [file for file in files if file["packagetype"] == "bdist_wheel"]
        if len(wheels) != 1 or not wheels[0]["filename"].endswith("-none-any.whl"):
            return None
        wheel = self._fetch(wheels[0]["url"])
        if len(wheel) > MAX_FOLDER_SIZE:
            return None
        try:
            content = _unpack(wheel)
        except Exception as err:
            # every compression has an error of its own for content that is damaged
            msg = f"the wheel of {name} {version} cannot be unpacked: {err!r}"
            raise ValueError(msg) from err
        if content is None:
            return None
        return {f"pypi://{name}/{path}": data for path, data in content.items()}

    def _fetch(self, url: str) -> bytes:
        """
        Return what an address answers, cut off beyond MAX_FOLDER_SIZE.

        :param url: The address.
        :raises FileNotFoundError: It answered 404.
        :raises OSError: It could not be reached, or answered another status than 200.
        :raises http.client.HTTPException: The download broke off.
        """
        headers = {"User-Agent": USER_AGENT}
        request = urllib.request.Request(url, headers=headers)  # noqa: S310 - https only
        status, body = self._transport(request)
        with body:
            if status != _OK:
                msg = f"{url} answered {status}"
                raise FileNotFoundError(msg) if status == _NOT_FOUND else OSError(msg)
            content = body.read(MAX_FOLDER_SIZE + 1)
            # only a read without a limit raises when the download broke off
            return content if len(content) > MAX_FOLDER_SIZE else content + body.read()


def _fits(files: Mapping[str, bytes]) -> bool:
    """Return whether the files of all packages of a release are within the limits."""
    return len(files) <= MAX_FILES and sum(map(len, files.values())) <= MAX_FOLDER_SIZE


def _unpack(wheel: bytes) -> dict[str, bytes] | None:
    """
    Return the content of each file of a wheel, None when it unpacks to more than MAX_FOLDER_SIZE.

    :param wheel: The wheel.
    :raises: What zipfile and the module of the compression raise when it is damaged.
    """
    with zipfile.ZipFile(io.BytesIO(wheel)) as archive:
        members = [member for member in archive.infolist() if not member.is_dir()]
        if sum(member.file_size for member in members) > MAX_FOLDER_SIZE:
            return None
        content = {}
        for member in members:
            with archive.open(member) as file:
                # a limit, as a member may unpack to more than the size it declares
                content[member.filename] = file.read(member.file_size + 1)
        return content


def _exact(requirement: str) -> tuple[str, str] | None:
    """Return the normalized name and the version of a requirement; None without an exact one."""
    match = _EXACT.fullmatch(requirement)
    return (_name(match[1]), match[2]) if match else None


def _name(requirement: str) -> str:
    """Return the name of the package of a requirement, normalized as PEP 503 says."""
    match = _NAME.match(requirement)
    return re.sub(r"[-_.]+", "-", match[0]).lower() if match else ""
