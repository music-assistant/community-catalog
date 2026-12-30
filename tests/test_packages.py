"""Tests for the packages the reading gets of a release, with a fake PyPI."""

from __future__ import annotations

import http.client
import io
import json
import zipfile
from typing import TYPE_CHECKING, Any, BinaryIO, cast

import pytest

from registry import packages as packages_module
from registry.github import USER_AGENT
from registry.packages import POPULAR_URL, RELEASE_URL, SERVER_URL, PackageFiles, Packages

if TYPE_CHECKING:
    import urllib.request
    from collections.abc import Mapping

NAME = "own-package"
CODE = {"own_package/__init__.py": b"LIMIT = 1\n", "own_package-1.0.dist-info/METADATA": b"1.0\n"}
CHANGED = {"own_package/__init__.py": b"LIMIT = 2\n", "own_package-2.0.dist-info/METADATA": b"2\n"}


def build_wheel(files: Mapping[str, bytes]) -> bytes:
    """
    Return a wheel, with its folders as members too.

    :param files: The content of each file, by path in the wheel.
    """
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for folder in sorted({path.split("/", maxsplit=1)[0] for path in files}):
            archive.mkdir(folder)
        for path, content in files.items():
            archive.writestr(path, content)
    return buffer.getvalue()


class FakePyPI:
    """A transport that answers as PyPI and the two lists of packages in wide use do."""

    def __init__(self) -> None:
        """Return a PyPI without packages, and lists that hold one package each."""
        # the status and the content of each answer, by address; 404 for any other address
        self.answers: dict[str, tuple[int, bytes]] = {
            POPULAR_URL: (200, b'{"rows":[{"download_count":9,"project":"some-package"}]}'),
            SERVER_URL: (200, b"# made by a script\n\n--index a\nServer_Package[extra]==1.0\n"),
        }
        self.requests: list[urllib.request.Request] = []

    def __call__(self, request: urllib.request.Request) -> tuple[int, BinaryIO]:
        """Answer a request."""
        self.requests.append(request)
        status, content = self.answers.get(request.full_url, (404, b"not found"))
        return status, io.BytesIO(content)

    @property
    def urls(self) -> list[str]:
        """Return the address of each request."""
        return [request.full_url for request in self.requests]

    def release(self, version: str, files: Mapping[str, bytes], *tags: str) -> str:
        """
        Add a version of the package NAME, and return the address of its first wheel.

        :param version: The version.
        :param files: The content of its wheels.
        :param tags: The tags of each wheel; one wheel of only Python code when omitted.
        """
        names = [f"own_package-{version}-{tag}.whl" for tag in tags or ("py3-none-any",)]
        urls = [{"packagetype": "sdist", "filename": "a.tar.gz", "url": "https://pypi.test/a"}]
        for name in names:
            url = f"https://pypi.test/{name}"
            urls.append({"packagetype": "bdist_wheel", "filename": name, "url": url})
            self.answers[url] = (200, build_wheel(files))
        content = json.dumps({"urls": urls}).encode()
        self.answers[RELEASE_URL.format(name=NAME, version=version)] = (200, content)
        return f"https://pypi.test/{names[0]}"


class _BrokenSocket:
    """A connection whose answer ends before the length it gave."""

    def makefile(self, *_: Any, **__: Any) -> BinaryIO:
        """Return the answer."""
        return io.BytesIO(b"HTTP/1.1 200 OK\r\nContent-Length: 1000\r\n\r\nserver-package==1.0\n")


def _named(files: Mapping[str, bytes]) -> dict[str, bytes]:
    """Return the files of the package as the reading gets them."""
    return {f"pypi://{NAME}/{path}": content for path, content in files.items()}


@pytest.fixture
def pypi() -> FakePyPI:
    """Return a PyPI with two versions of a package that few others use."""
    fake = FakePyPI()
    fake.release("1.0", CODE)
    fake.release("2.0", CHANGED)
    return fake


@pytest.mark.parametrize("requirement", ["own-package==1.0", "Own_.Package[extra, b] == 1.0"])
def test_every_file_of_a_package_few_others_use(pypi: FakePyPI, requirement: str) -> None:
    """The whole wheel is given, its metadata too, under the normalized name of the package."""
    assert Packages(pypi).compare([requirement], []) == PackageFiles(_named(CODE), {}, [])
    # nothing but the name of the registry goes along
    assert [request.headers for request in pypi.requests] == [{"User-agent": USER_AGENT}] * 4


@pytest.mark.parametrize(
    "requirement", ["some-package==1.0", "Some.Package>=1", "server-package", "SERVER__package~=2"]
)
def test_a_package_in_wide_use_is_skipped(pypi: FakePyPI, requirement: str) -> None:
    """A package in one of the lists is not asked for, whatever its spelling or version."""
    assert Packages(pypi).compare([requirement], []) == PackageFiles()
    assert pypi.urls == [POPULAR_URL, SERVER_URL]


@pytest.mark.parametrize(
    ("release", "base"),
    [
        ([], []),
        ([], ["own-package==1.0"]),
        (["own-package==1.0"], ["other==1", "Own_Package[extra]==1.0"]),
    ],
    ids=["none", "only in the base", "the same version"],
)
def test_nothing_to_read_makes_no_request(
    pypi: FakePyPI, release: list[str], base: list[str]
) -> None:
    """Without requirements, or with the exact versions of the base, nothing is fetched."""
    assert Packages(pypi).compare(release, base) == PackageFiles()
    assert pypi.urls == []


def test_the_lists_are_fetched_once(pypi: FakePyPI) -> None:
    """The releases of one run share the lists."""
    packages = Packages(pypi)

    packages.compare(["some-package==1.0", "own-package==1.0"], [])
    packages.compare(["own-package==2.0"], [])

    assert (pypi.urls.count(POPULAR_URL), pypi.urls.count(SERVER_URL)) == (1, 1)


@pytest.mark.parametrize(
    "requirement",
    [
        "own-package",
        "own-package>=1.0",
        "own-package~=1.0",
        "own-package==1.*",
        "own-package==1.0,!=2.0",
        "own-package<2,==1.0",
    ],
)
def test_a_package_without_an_exact_version_is_unreadable(pypi: FakePyPI, requirement: str) -> None:
    """Without one exact version nobody knows what is installed, also when the base had it."""
    result = Packages(pypi).compare([requirement], [requirement])

    assert result == PackageFiles(unreadable=[requirement])


@pytest.mark.parametrize(
    "tags",
    [("py3-none-macosx_11_0_arm64",), ("py3-none-any", "cp314-cp314-manylinux_2_28_x86_64")],
    ids=["a platform", "two wheels"],
)
def test_a_package_that_is_not_one_wheel_of_python_is_unreadable(
    pypi: FakePyPI, tags: tuple[str, ...]
) -> None:
    """A wheel for a platform, or more than one wheel, is not read; the other packages are."""
    pypi.release("3.0", CODE, *tags)

    result = Packages(pypi).compare(["own-package==3.0", "own-package==1.0"], [])

    assert result == PackageFiles(_named(CODE), {}, ["own-package==3.0"])


def test_a_package_without_a_wheel_or_not_on_pypi_is_unreadable(pypi: FakePyPI) -> None:
    """A version with only a source archive, and one PyPI does not know, are not read."""
    url = RELEASE_URL.format(name=NAME, version="3.0")
    pypi.answers[url] = (200, b'{"urls":[{"packagetype":"sdist","filename":"a","url":"b"}]}')
    required = ["own-package==3.0", "own-package==4.0"]

    assert Packages(pypi).compare(required, []) == PackageFiles(unreadable=required)


@pytest.mark.parametrize(
    "files",
    [
        # half of the most a wheel may hold unpacked in each of three files
        {f"{number}.py": b"\n" * 5000 for number in range(3)},
        # empty files with long names
        {f"{number:0100d}.py": b"" for number in range(50)},
    ],
    ids=["unpacked", "packed"],
)
def test_a_package_that_is_too_large_is_unreadable(
    pypi: FakePyPI, monkeypatch: pytest.MonkeyPatch, files: dict[str, bytes]
) -> None:
    """A wheel of more than MAX_FOLDER_SIZE bytes, packed or unpacked, is not read."""
    monkeypatch.setattr(packages_module, "MAX_FOLDER_SIZE", 10_000)
    pypi.release("3.0", files)

    result = Packages(pypi).compare(["own-package==3.0"], [])

    assert result == PackageFiles(unreadable=["own-package==3.0"])


def test_another_version_is_compared_with_the_one_of_the_base(pypi: FakePyPI) -> None:
    """The files of both versions are given."""
    result = Packages(pypi).compare(["own-package==2.0"], ["Own-Package==1.0", "gone==1.0"])

    assert result == PackageFiles(_named(CHANGED), _named(CODE), [])


@pytest.mark.parametrize("base", ["own-package==0.9", "own-package>=1.0"])
def test_a_base_that_cannot_be_read_is_no_base(pypi: FakePyPI, base: str) -> None:
    """A package whose version in the base is gone from PyPI or not exact is given in full."""
    result = Packages(pypi).compare(["own-package==2.0"], [base])

    assert result == PackageFiles(_named(CHANGED), {}, [])


@pytest.mark.parametrize(
    ("url", "status", "content"),
    [
        (POPULAR_URL, 404, b""),
        (POPULAR_URL, 200, b'{"rows":[]}'),
        (SERVER_URL, 404, b""),
        (SERVER_URL, 200, b"# nothing\n"),
        (RELEASE_URL.format(name=NAME, version="1.0"), 503, b""),
        ("https://pypi.test/own_package-1.0-py3-none-any.whl", 500, b""),
    ],
    ids=["no-popular", "empty-popular", "no-server", "empty-server", "release", "wheel"],
)
def test_an_answer_that_says_nothing_about_the_package_is_an_error(
    pypi: FakePyPI, url: str, status: int, content: bytes
) -> None:
    """A list that is missing or empty, or another status of PyPI, is no verdict on a package."""
    pypi.answers[url] = (status, content)

    with pytest.raises(OSError, match=rf"^{url} answered .*{status}"):
        Packages(pypi).compare(["own-package==1.0"], [])


def test_a_wheel_that_broke_off_is_an_error(pypi: FakePyPI) -> None:
    """A wheel that is not whole is no verdict on the package."""
    url = pypi.release("1.0", CODE)
    pypi.answers[url] = (200, pypi.answers[url][1][:-30])

    with pytest.raises(zipfile.BadZipFile):
        Packages(pypi).compare(["own-package==1.0"], [])


def test_a_list_that_broke_off_is_an_error(pypi: FakePyPI) -> None:
    """A list shorter than its answer says would make a package in wide use one to read."""

    def transport(request: urllib.request.Request) -> tuple[int, BinaryIO]:
        if request.full_url != SERVER_URL:
            return pypi(request)
        response = http.client.HTTPResponse(cast("Any", _BrokenSocket()))
        response.begin()
        return 200, cast("BinaryIO", response)

    with pytest.raises(http.client.IncompleteRead):
        Packages(transport).compare(["own-package==1.0"], [])
