# Maintaining the registry

How the registry of the community catalog works inside: its files, its commands and its
workflows, and what a registry maintainer does with a submission and a report. What a user or a
provider maintainer needs is in the [README](README.md).

## How a server uses it

- A server reads one file, once a day: the index of its own channel, at
  `https://catalog.music-assistant.io/v1/<channel>.json`. The channel is `nightly`, `beta`, or
  the stable minor version such as `2.11`, which the issues of the catalog call stable 2.11. A
  server that has not enabled the community catalog and has no community provider installed
  makes no request at all.
- It installs only a version its index lists: it downloads the GitHub archive of the pinned
  commit, takes the provider folder from it and compares its content hash with the index.
- It stops loading a provider, or a version, the index blocks.

## What a provider needs

The exact rules a provider and its releases meet; the checks name the one that fails.

- The repository is public, not archived, and has an open source licence GitHub recognises.
- The provider is in a folder named after its domain, named `provider`, or `providers/<domain>`.
  A server in development mode, the test fixture and the Dev app load all three.
- The domain is free: not in `reserved_domains.json` (see [Reserved domains](#reserved-domains))
  and not a folder in `providers/`.
- The `manifest.json` is plain JSON the server reads (no `NaN` or `Infinity`, no key twice), at
  most 16 KiB, with at most 10 `codeowners` and 50 `requirements`.
- A `min_server_version` in the manifest is optional: the first server version the provider is for,
  as the text `MAJOR.MINOR`, such as `"2.12"`. A patch version is refused, because the servers of
  one minor version read the same index.
- Each requirement is a package name with version specifiers (no URLs, markers or options) of at
  most 100 characters, available as wheels for linux amd64 and arm64.
- An `icon.svg` is optional: at most 5 KB, and it only draws ([The icon](#the-icon)); an icon
  that does not pass is left out.
- Once installed, a provider never writes into its own folder: the server replaces a folder that
  differs from the release.
- A release is a published GitHub release, not a draft, whose tag is the version,
  `MAJOR.MINOR.PATCH` with or without `v`, after the tag prefix of the provider when it has one.
  A pre-release is one as well, with the same version numbers, but only servers that get
  pre-releases are offered it; a submission needs a release that is no pre-release.

## Layout

| Path | What it is |
|---|---|
| `providers/<domain>/provider.json` | A provider: where it lives and its status. Written by the bot at admission. |
| `providers/<domain>/versions/<version>.json` | A released version: the pinned commit, its content hash, its manifest and the result of the checks per channel. Generated. |
| `providers/<domain>/refused/<version>.json` | A release that could not become a version, and why. Generated, so the release is not tried again. |
| `channels.json` | The channels an index is built for, each with its server image. |
| `reserved_domains.json` | The domains a community provider cannot take. |
| `site/v1/<channel>.json` | The index of each channel, generated from the files above. `site/` is what is published, so it holds nothing else. |
| `registry/` | The code that checks the files and builds the index. |

No file or folder the commands read or write may be a symbolic link.

### provider.json

```json
{
  "added": "2026-11-14T12:00:00Z",
  "domain": "sample_music",
  "folder": "sample_music",
  "owner_id": 987654,
  "repository": "someone/ma-sample-music",
  "repository_id": 123456789
}
```

The bot writes it from the submission (see [Admission](#admission)): the ids from GitHub, the
domain from the manifest of the latest release. A key that has its default value is left out.
Who decided on the admission, and when, is in the history of its pull request. The maintainers
of a provider are the owner of its repository and the code owners in the manifest of its highest
version that everyone is offered (accepted, see [The index](#the-index), passed on a channel and
no pre-release); without such a version, the owner alone. The `music-assistant` organisation is
never one: a provider it keeps for want of a maintainer names the people who made it.

| Key | Rule |
|---|---|
| `domain` | Lower case letters, digits and underscores, starting with a letter. Equals the name of the folder in `providers/`, and is not a domain the server ships or reserves. |
| `repository` | The GitHub repository as `owner/name`. |
| `repository_id`, `owner_id` | The ids GitHub gives the repository and its owner (`databaseId` in the GraphQL API). A rename keeps both, a transfer keeps `repository_id` but changes `owner_id`, and another repository under the same name has other ids. While GitHub gives other ids, no release of it is fetched until a registry maintainer updates them. |
| `folder` | The provider folder in that repository, such as `sample_music`, `providers/sample_music` or `provider`. Its last part is the domain or `provider`: one predictable layout for a repository with a single provider (`provider`), and one for a repository with several (each in a folder named after its domain). A server installs it as a folder named after the domain. |
| `added` | When the provider entered the catalog, which servers show as new in the community catalog. |
| `tag_prefix` | Optional, default empty. What the release tags of this provider start with, for a repository that holds several providers. |
| `status` | Optional, default `listed`. `listed`, `withdrawn` (not offered; what is installed keeps loading) or `blocked` (loaded by no server). |
| `reason`, `reason_url` | Why the provider is withdrawn or blocked, and an `https` link to more. Required for those two, absent for `listed`. |
| `blocked_versions` | Optional. Version to reason. A blocked version is loaded by no server. |
| `cleared_versions` | Optional. Version to an `https` link to why: a version a registry maintainer accepted after reading it, while it was not accepted: the [reading](#versionsversionjson) held it, had not read it yet (for example when the reading cannot run), or passed it against a base that is no longer accepted. A clearance may be removed again: the version, and a pass read against it, are then no longer accepted. Each cleared version has a version file, except the version of `admission_reading`, which a merged admission whose reading held clears before the release pipeline takes it. |
| `admission_reading` | Optional, written by the bot at admission. The reading of the release the provider was admitted with: its `version`, the `content_hash` that was read, the `verdict` and when it was `read`. When the release pipeline takes that version as the first version of the provider, its version file gets this reading as a reading in full, so it counts as a reading of the release pipeline; a release of that version with another content hash is refused. Once the provider has a version, it counts for nothing. |

### versions/\<version\>.json

```json
{
  "version": "1.2.0",
  "tag": "v1.2.0",
  "commit": "0123456789abcdef0123456789abcdef01234567",
  "folder": "sample_music",
  "content_hash": "8c33d2fc23165aa1d2614cd70625ae7d1592a73207a6ecacee4fa9f65b51737e",
  "manifest": {"type": "music", "domain": "sample_music", "name": "Sample music", "description": "...", "codeowners": ["@someone"], "requirements": ["some-package==1.0"]},
  "requirements": ["some-package==1.0"],
  "icon_svg": "<svg xmlns=\"http://www.w3.org/2000/svg\" viewBox=\"0 0 24 24\">...</svg>",
  "released": "2026-11-14T12:00:00Z",
  "notes": "## What's new\n\n- Faster search",
  "checks": {
    "nightly": {"passed": true, "checked": "2026-11-15T03:00:00Z", "reason": null},
    "beta": {"passed": false, "checked": "2026-11-15T03:00:00Z", "reason": "dependencies: some-package==1.0 clashes with the server"}
  },
  "reading": {"verdict": "hold", "read": "2026-11-15T03:41:12Z", "base": "1.1.0"}
}
```

| Key | Rule |
|---|---|
| `version` | `MAJOR.MINOR.PATCH`, numbers without leading zeros. Equals the file name. |
| `tag` | The release tag: the tag prefix and the version, with or without `v`. |
| `commit` | The full SHA of the tagged commit, in lower case. |
| `folder` | The provider folder in the repository at this commit. |
| `content_hash` | The content hash of that folder in the GitHub archive of the commit (see below). |
| `manifest` | The provider's `manifest.json` as it is in the release. Its `domain` is the provider's, its `type` is `music`, `player`, `metadata`, `plugin` or `audio_analysis`. At most 16 KiB as compact JSON, with at most 10 `codeowners`. Its `min_server_version`, when it has one, is `MAJOR.MINOR`. |
| `requirements` | The requirements of the manifest: at most 50 package names with version specifiers only, no URLs, markers or options, each one line of at most 100 printable characters. |
| `icon_svg` | The provider's `icon.svg`, when it has one that passes the icon rules below. |
| `released` | When the version was released. |
| `notes` | The text of the GitHub release when the release pipeline took it, which the Marketplace shows with the update: at most 5000 characters, a longer text is cut. `null` when the release has no text. A later edit of the release on GitHub is not followed, but the text is read again when a pre-release becomes an ordinary version. |
| `checks` | The result per channel in `channels.json`: passed or not, when, and why not, in one line of at most 300 printable characters. `too_new` is `true` for a version that did not pass because its `min_server_version` is above the server of the channel, and absent otherwise. |
| `reading` | Absent until the version is read against the rules, by the release pipeline or, for the release a provider was admitted with, at its admission. `verdict` is `pass` or `hold` (waits for a person), `read` when. `base` is the lower version whose change was read, or `null` when the version was read in full; it has a version file. A pass accepts the version only while its base is accepted (see [The index](#the-index)). |
| `prerelease` | `true` for a pre-release, which only servers that get pre-releases are offered. Absent for any other version. It goes away when the release on GitHub is no pre-release any more, and never comes back. |

### refused/\<version\>.json

```json
{
  "version": "1.3.0",
  "tag": "v1.3.0",
  "commit": "0123456789abcdef0123456789abcdef01234567",
  "released": "2026-11-20T12:00:00Z",
  "refused": "2026-11-21T03:17:00Z",
  "reason": "providers/sample_music/versions/1.3.0.json: manifest.domain: 'sample' is not sample_music"
}
```

The reason holds at most 2000 characters. `prerelease` is `true` when the release was a
pre-release, and absent otherwise. A version has a version file or a refused file, never both, with
one exception: a pre-release keeps its version file when the release it became is refused, because
its commit is another one. Deleting a refused file makes the pipeline try the release again.

All dates are UTC, as `2026-11-14T12:00:00Z`. A file with an unknown key, a missing required key
or a value of another type is refused, as is a JSON object with a key that appears twice.

Every file, and the manifest of a provider, is plain JSON that the server's parser (orjson)
reads: `NaN`, `Infinity`, a number beyond the range of a double and a lone surrogate are
refused. A server that cannot read its index keeps its old copy, and with it misses every new
block.

### The index

Each `site/v1/<channel>.json` holds, for every provider with at least one version file:

- its status, reason and reason link, repository, maintainers (see
  [provider.json](#providerjson), as handles without `@`), the date it entered the catalog, and
  its blocked versions;
- `latest`: the highest accepted version that passed the checks for this channel and is no
  pre-release. Versions are compared as versions (`1.10.0` is above `1.9.0`), not as text and not
  by date;
- `prerelease` and `prerelease_notes`: the highest accepted pre-release that passed the checks for
  this channel, and its notes, `null` when it has none. Both are left out unless that version is
  above `latest`, or there is no `latest`. A server offers it only where its administrator chose
  to get the pre-releases of the provider;
- `versions`: the five highest versions as `latest` is one, and the five highest pre-releases, so
  an installed pre-release stays listed. Each has its release tag, commit, folder, content hash,
  requirements and release date, and a pre-release has `"prerelease": true`;
- `notes`: the notes of `latest`, `null` when it has none or there is no `latest`. The notes of
  the other versions are left out: every server downloads the index, and the notes of five
  versions would multiply its size;
- the manifest and icon of `latest`; without it, those of the highest accepted version, or of the
  highest version when none is accepted. Those of a pre-release show only a provider that has no
  other version.

A version is accepted when it is not blocked, and a registry maintainer cleared it or the
[reading](#the-reading-of-a-release) passed it: in full, or against a base that is accepted
itself. So a version the reading held or has not read yet is not offered, and neither is a pass
whose base was blocked, or lost its clearance, since; the previous accepted version stays
`latest`.

Blocked and withdrawn providers stay in the index with their versions, so a server recognises
what it has installed. The output is deterministic: an unchanged registry gives byte-identical
files, and `generated` changes only when the content of that index changes.

An index file holds at most 4 MiB: a server gives up on an index it cannot download within 10
seconds and keeps its old copy, with which it misses every new block. `build` and `validate`
refuse a larger one. The limits on a manifest, its requirements and its notes keep each provider
small.

### The content hash

For every regular file below the provider folder, except files inside a `__pycache__` folder
and `*.pyc` files, take the line `<sha256 of the file><two spaces><path relative to the
folder>\n`. Sort the lines by path as UTF-8 bytes; the hash is the sha256 of all lines together.
Modes, times and empty folders do not count. In the provider folder this equals:

```sh
find . -type f ! -path '*/__pycache__/*' ! -name '*.pyc' | sed 's|^\./||' | LC_ALL=C sort \
  | xargs sha256sum | sha256sum
```

The hash a version file records is computed from the GitHub archive of the commit, which is what
a server downloads; a checkout can differ from it (for example through `export-ignore` in
`.gitattributes`). The provider folder in that archive holds only regular files and folders: a
link or a special file refuses the version.

### The icon

The `icon.svg` of a provider is handed to every server in the index, so it is at most 5 KB (the
budget the server sets for its own provider icons) and only draws: no scripts, no event
handlers, no elements that link, animate or embed other content, no reference to anything
outside the file (an `image` may embed a PNG, JPEG, GIF or WebP as a data URI), no document type
or entity declarations and no editor data such as Inkscape attributes. Rather than parse CSS,
the check also refuses a backslash in a style sheet or an attribute value, an element inside a
`style` element, `image-set()`, `src()` and `xml:base`. An icon that does not
pass is left out of the version, with a warning; a tool such as `svgo` removes most of what is
refused.

## Commands

Requires [uv](https://docs.astral.sh/uv/). `uv sync` sets up the environment;
`uv run pre-commit install` adds the checks to every commit. Every command takes
`--root <folder>` (default: the current folder).

| Command | What it does |
|---|---|
| `uv run python -m registry validate` | Checks every file, and that the index files are up to date. CI runs it on every change. |
| `uv run python -m registry build` | Writes the index file of every channel. |
| `uv run python -m registry add-version <domain> <version> <source> --tag <tag> --commit <sha> [--released <date>]` | Writes the version file of a release. The source is the downloaded GitHub archive of the commit, or a local provider folder. |
| `uv run python -m registry record-check <domain> <version> <channel> (--passed \| --failed <reason>) [--checked <date>]` | Records the result of the checks of a version on a channel. |
| `uv run python -m registry content-hash <source> [--folder <folder>]` | Prints the content hash of a provider folder, or of a folder in an archive. |
| `uv run python -m registry read-archive <archive> --folder <folder> [--base <archive>]` | Reads a release against the rules (see [The reading of a release](#the-reading-of-a-release)) and prints the reading, with its advice; writes nothing. Without `--base` the release is read in full. Needs `ANTHROPIC_API_KEY`. |
| `uv run python -m registry refresh-reserved <server checkout>...` | Adds the built-in providers and core controllers of server checkouts to `reserved_domains.json`. |
| `uv run python -m registry set-status <domain> listed\|withdrawn\|blocked [--reason <text>] [--reason-url <url>]` | Withdraws, blocks or lists a provider again, and writes the index files. |
| `uv run python -m registry block-version <domain> <version> --reason <text>` | Blocks a version, and writes the index files; `unblock-version <domain> <version>` lifts it. |
| `uv run python -m registry clear-version <domain> <version> --reason <url>` | Accepts a version that is not accepted yet, after a person read it, with an `https` link to why, and writes the index files, which then offer it on the channels where it passed its checks. A version that is accepted already is refused: it needs no clearance. A clearance is withdrawn by removing it from `cleared_versions` and running `build`, or by blocking the version. |

Blocking is one command and one commit:

```sh
uv run python -m registry set-status sample_music blocked --reason "Sends the library elsewhere" \
  --reason-url https://github.com/music-assistant/community-catalog/issues/12
git commit -am "Block sample_music"
```

Once it is on `main`, the maintainers of the provider are told (see
[Withdrawals and blocks](#withdrawals-and-blocks)).

The commands of the release pipeline, which the workflows run:

| Command | What it does |
|---|---|
| `fetch` | Reads the releases of every provider that is not blocked and writes the version files of the newest release and the newest pre-release when they are new, or their refused files, and makes a pre-release that became a release an ordinary version. Downloads the archives the check step and the read step need into the work folder and writes `plan.json` (what to check on each channel) and `fetch.json` there. Needs `GITHUB_TOKEN`. |
| `check --channel <channel> --domain <domain> --version <version> --stage install\|load --scratch <folder> --output <file>` | Runs inside the server image of the channel. One stage of the checks of one version (see below); writes the results file when the stage has a verdict, and changes nothing else. |
| `check-folder <folder>` | Runs inside a server image. Checks one provider folder, for a provider's own CI. |
| `apply-results <folder>` | Records the results the plan names in the version files and writes the index files. A check that could not run in the server image removes a failed result of its version on that channel. |
| `read` | Reads the new versions against the rules, at most 25 a run, records each verdict in its version file and writes the index files (see [In the release pipeline](#in-the-release-pipeline)). Writes `readings.json` into the work folder, with what the reading found, its advice and the versions it could not read with why, for the report. Needs the identity token of the workflow job and the ids of the federation. |
| `report <folder>` | Writes the report of every provider into the work folder: its failures in this run that are not settled (failed checks, refused releases, versions the reading held, a repository that is not the admitted one), what settles them, and the advice of the reading in this run. Also the report of every channel with results: whether its checks could run; and of the versions that wait too long for their reading. |
| `post-issues --repository <owner/name>` | Opens, adds to or closes the issue of each provider, of each channel whose checks cannot run and of the versions that wait for their reading on the registry after those reports, and opens and closes an issue for the advice of a provider without an open one (see [Release issues](#release-issues)). Needs `GITHUB_TOKEN`. |
| `tell-makers --before <commit> --repository <owner/name>` | Tells the maintainers of each provider what changed in its `provider.json` since a commit: it was withdrawn, blocked or listed again, or a version of it was blocked (see [Withdrawals and blocks](#withdrawals-and-blocks)). Tells nobody when the commit or a file at it cannot be read. Exits with 1 when GitHub refused a request for one provider, after the others had their turn. Needs the commit in the checkout, and `GITHUB_TOKEN`. |
| `prepare-admission --repository <owner/name> --issue <number>` | The admission checks of a submission that need GitHub: reads the issue through the API, finds the provider in the latest release, writes the `provider.json` it leads to and the version file of that release into the checkout, and the report and the plan into the work folder. An issue that is no valid submission gets a report with the refusal. Needs `GITHUB_TOKEN`. |
| `check-admission <folder> [--comment <file>] [--run-url <url>] [--proposal <result>] [--outcome <outcome>] [--pull-request <url>] [--others <urls>] [--reading <verdict>] [--automatic true]` | Prints the result of the admission checks with the check results of the latest release, and writes it as the comment for the issue. What happens next follows from the result of the propose job and its outcome. Exits with 1 when the checks did not pass. |
| `propose-admission <folder> --repository <owner/name> --issue <number> --author <account> --run-url <url> [--output <file>]` | Opens the pull request of a submission whose checks passed, leaves standing the open one that holds the same, or closes it (see [Admission](#admission)). Adds its outcome (`opened`, `stands`, `not-passed`, `closed`, `changed` or `conflict`), the address of its pull request, those of other submissions of the domain, the verdict of the reading it shows and whether it is merged by itself to the outputs file of the job. Needs `GITHUB_TOKEN` of the app. |
| `merge-admissions --repository <owner/name> --author <account>` | Merges every pull request of a submission that is marked to be merged by itself and that nobody stopped, after checking every condition again (see [Admission by itself](#admission-by-itself)), and prints what became of each. Exits with 1 when a request to GitHub failed for one, after the others had their turn. Needs `GITHUB_TOKEN` of the app. |
| `post-admission-comment <file> --repository <owner/name> --issue <number>` | Writes the comment on the issue, or updates the one an earlier run wrote. Needs `GITHUB_TOKEN`. |
| `check-changes <file>` | Fails when a pull request adds or changes a version file or a refusal; the file lists the changed paths, separated by NUL characters. |

The work folder is `work/` in the root unless `--work` names another. It is never committed.

A version file starts without check results, so it is in no index until a channel records a pass.
The whole flow for one release:

```sh
curl -L -o release.tar.gz https://codeload.github.com/someone/ma-sample-music/tar.gz/<sha>
uv run python -m registry add-version sample_music 1.2.0 release.tar.gz --tag v1.2.0 --commit <sha>
uv run python -m registry record-check sample_music 1.2.0 nightly --passed
uv run python -m registry build
uv run python -m registry validate
```

## Channels

`channels.json` lists the channels an index is built for:

```json
{"channels": {"beta": {"frozen": false, "image": "ghcr.io/music-assistant/server:beta"}, "nightly": {"frozen": false, "image": "ghcr.io/music-assistant/server:nightly"}}}
```

`image` is the official server image the checks of the channel run in. The server's release
workflow tags every image with its channel (`nightly`, `beta`) and every stable release also with
its minor version, so the image of stable 2.11 is `ghcr.io/music-assistant/server:2.11`.

Every stable minor version is a channel of its own, added as
`"2.11": {"frozen": false, "image": "ghcr.io/music-assistant/server:2.11"}`, followed by `build`.
A channel that needs its index before its first release, because a provider moves out of the
server in it, is added during its beta with the beta image,
`"2.11": {"frozen": false, "image": "ghcr.io/music-assistant/server:beta"}`, and its image is
set to `ghcr.io/music-assistant/server:2.11` once that release is out. A channel stays in the
file for as long as servers on that channel exist. When the next stable version appears, the
previous channel is marked `frozen`: its versions are no longer tested, while blocks and
withdrawals still reach its index.

## Reserved domains

`reserved_domains.json` holds the domains a community provider cannot take:

- `builtin_providers`: the providers the server ships, every package in its `providers` folder
  with or without a manifest, as the server's own package wins over a community provider of
  the same name;
- `core_controllers`: the core controllers of the server, which share the namespace of provider
  domains;
- `reserved_names`: names the server gives a meaning of its own, such as `library`;
- `moving`: built-in providers that move to the community catalog under their own domain, and
  may be admitted while the server still ships them. Until it no longer does, the load check
  imports the release's code instead of the server's own copy, but the requirements still
  resolve against the server's packages, which include the pins of that copy: a release keeps
  those pins until the server no longer ships the provider.

A provider the server ships is one in `builtin_providers`, or one the server has a folder
`music_assistant/providers/<domain>` for on its `dev` or `stable` branch: the list can lag the
server. A move normally arrives through the form: a code owner of the provider in the server ticks
"Moving from the server". A code owner is in `codeowners` of its `manifest.json` on the server's
`dev` branch, and authored at least one commit of its folder there with that same account (GitHub
gives a freed handle to whoever takes it next). The pull request of the bot adds the domain to
`moving` next to the `provider.json` (and to `builtin_providers` when the list lacks it), so
merging it admits the move. After the merge, the team removes the provider from the server in the
release whose catalog index offers it; the server's CI refuses the removal before that. `moving`
is still edited by hand, but only for a move the team agreed outside the form.

A provider that the server ships again, because the team takes it into the server or takes a move
back, is deleted from the registry instead of withdrawn: delete its folder in `providers`, take its
domain off `moving`, and run `build`. Its domain stays in `builtin_providers`. The checks would
otherwise fail every night against the server's own copy. A server from 2.11.1 removes a community
copy of a provider it ships itself; an older one says that the copy is no longer in the catalog.

`refresh-reserved` only adds domains. Run it against the `dev` branch and every supported stable
branch of the server; a domain leaves the list by hand, once no supported channel ships it.

## The release pipeline

The workflow `releases.yml` runs every night, after the nightly of the server, on request, and on
a push to `main` that changes a `provider.json`, so an admission, a clearance or a block takes
effect within minutes: those are full runs. It also runs every hour as a light run, which checks
only the releases it takes, so a new release is offered within the hour (see
[The light run](#the-light-run)). Only a run on `main` records or reports anything. The pipeline
never writes a `provider.json`: apply fails when it finds a change to one, so its own push cannot
start the workflow again. Fetch checks out the head of the branch when it starts, not the commit
the run was started for, and apply and report check out that same commit, so a run that waited for
another works on what that one pushed. Runs wait for each other in the order they started, and
none takes the place of another that waits. Its jobs share only files:

1. **Fetch** reads the releases of every provider that is not blocked, many repositories per
   GraphQL request, with the ids of each repository and its owner. A provider whose repository
   has other ids than its `provider.json` is skipped and reported, and so is one whose
   repository GitHub could not answer for; the others are fetched all the same. It takes the
   most recently published release whose tag names a version of the provider (drafts are
   ignored, and pre-releases are taken apart), when that version has neither a version file nor a
   refused file. So of several releases since the last run only the newest is taken. In the same
   way it takes the most recently published pre-release whose version is higher than that
   release. It makes a pre-release an ordinary version when its release is no pre-release any
   more (see [Pre-releases](#pre-releases)). It reads the text of the
   release as its notes, streams the archive of the tagged commit to disk, at most 100 MiB, and
   runs `add-version` on it: what that refuses (also a larger archive, or a provider folder of
   more than 100 MiB) becomes a refused file with the reason, and the release is not tried again.
   The release of the `admission_reading` of a provider gets that reading in its version file,
   and is refused when its content hash is not the one that was read. A release whose text or
   archive cannot be downloaded is tried again in the next run. It then downloads the archives of
   every version the check step needs,
   and writes the plan: per channel that is tested, the versions to check whose archive it has.
   Those are the versions without a result for the channel, the current `latest` of each provider
   on the channel, the pre-release it offers there, and the three newest of each kind above those
   two that are not blocked, so a version that failed once (on a night the server image was broken,
   say) can pass again. A version that waits
   for its reading or for a person is above `latest` too, and keeps a recent result that way. So is
   one that is for a newer server, which passes once the server of the channel is new enough.
2. **Check** runs once per channel the plan checks a version on, inside the official server image
   of that channel. For each version of the plan, `scripts/check-channel.sh` runs two containers:
   * **install**, with network, runs no provider code: the provider folder is unpacked from the
     archive and its content hash compared with the version file. A version whose
     `min_server_version` is above the version of that server ends here, with a result that did
     not pass and says so (`too_new`); the server counts by its major and minor version, so a beta
     or a nightly is the version it leads up to, and a server from source (`0.0.0`) is new enough
     for any. The version in the image decides, not the name of the channel. Then the requirements
     are resolved against the packages of that server by the server's own code
     (`CommunityDependencies` of the community catalog controller, wheels only) and installed
     into a scratch folder, so the verdict is what a server on that channel decides. The
     requirements are also resolved, without installing, for linux arm64 with the C library of
     the image: the arm64 image has the same packages, and a server installs wheels only, so
     this tells whether an arm64 server can install them. A clash with the server, a requirement
     that cannot be installed or one without wheels for arm64 fails the version with the
     explanation of the resolver;
   * **load**, without network and with the scratch folder read-only, unpacks the folder again
     and, in a process of its own, parses the manifest and imports the module the way the server
     does for a community provider, from the release's folder also where the image still ships a
     provider of that domain. A manifest the server refuses, an import that fails or one
     that takes more than 300 seconds fails the version; every process the import started is
     ended with it, and the issue gets the last 50 kB of its output.

   A check that cannot run (the package index cannot be reached, a container that runs out of
   time) gives no result; the version is checked again the next night. When the registry's own
   load script cannot start in the server image (it imports from the server what that server
   lacks), the load stage runs no provider code and gives a result that says so: no version
   fails because of it, and the channel gets an issue for the registry maintainers instead (see
   [Release issues](#release-issues)). The provider's own tests are not run.
3. **Apply** records the results with the rules of `record-check`, writes the index files, reads
   the new versions against the rules (see [In the release pipeline](#in-the-release-pipeline)),
   writes the index files again (also when the read step was stopped before it did), validates
   and pushes to `main` with the token of the Music Assistant Bot app, which it makes once the
   reading is done: the token lives an hour. When a merge moved `main` during the run, the commit
   is rebased onto it, the index files are written again and the registry validated again before
   the push. Index files the merge changed as well (a clearance, say) are taken from `main` before
   they are written again, so the readings of the run are kept; any other conflict, or a registry
   that is no longer valid, fails the run, and the run that merge started records it all again.
   A version that stops passing on a channel
   leaves that channel's index: the newest version that still passes there becomes `latest`. A
   check that could not run removes a failed result of its version on that channel and keeps a
   passed one, so the version is not offered there until it passes. The push starts the Publish
   workflow.
4. **Report** tells the maintainers of a provider about every version that failed a check on a
   channel (first checks and versions that stopped passing, not one that is for a newer server),
   every release refused in this run, every version the reading held in this run and a repository
   that is not the admitted one, in one issue per provider on this repository, with the advice of
   the reading in this run (see
   [Release issues](#release-issues)), and the registry maintainers about the versions that wait
   too long for their reading. It runs once the results are on `main`, also when the reading
   failed. It writes the issues with the workflow's own token, which may write issues and nothing
   else.

### The light run

A run of the hourly schedule (at minute 47) is light. Its fetch step reads the releases of every
provider as a full run does, but plans only the versions it took, on every channel that is tested,
and downloads only their archives and those the read step needs. When it took, promoted or refused
no release, it downloads and plans nothing, and the run ends there: nothing is checked, read,
committed or reported. Otherwise apply and report run as in a full run:

- apply records the results of the new versions; the results of the other versions stay as they
  are, and so does what the index offers of them. Checking the `latest` of each channel again, and
  the versions above it, waits for the next full run;
- the read step reads as in a full run, at most 25 of the versions that wait for their reading:
  the new versions, and also those an earlier run left for later;
- the report tests no channel for a provider whose newest version the run did not check (a
  backport it took is not the newest, and a pre-release is so only for the failures of
  pre-releases). Of such a provider it tells what the run refused or read, and a repository that is
  not the admitted one, as a full run does, but settles only a hold the team cleared or blocked, and
  what a version for older servers settles when the run did check that one (see
  [Release issues](#release-issues)). The issues about channels and about versions that wait for
  their reading are kept up to date as in a full run.

### Pre-releases

A pre-release on GitHub is checked, read, cleared and blocked as any version; its version file has
`"prerelease": true`, and the index offers it apart from `latest`. It counts only while it is the
highest version that passed on the channel: a higher ordinary version always wins.

When the release of such a version is no pre-release on GitHub any more, whenever it was published:

- of the same commit, the version is promoted: fetch takes the mark off and reads the text of the
  release again, because a maintainer rewrites it for everyone. The checks and the reading stay, so
  nothing is checked or read again. A light run in which only this happened checks nothing, but
  records and publishes it;
- of another commit, it is refused, once, and its maintainers are told to publish a new version.
  The pre-release stays as it was checked and read.

A version everyone is offered never becomes a pre-release, whatever its release says later.

### Provider code runs without secrets

The check executes provider code, so it runs in a job of its own:

- the job has no permissions, no checkout and no token: it gets the registry, the archives and
  the plan from the artifact of the fetch job, which ran no provider code;
- the provider code runs only inside `docker run` of the server image: one container per version
  and stage, which gets none of the job's environment, the files of the registry read-only, a
  scratch folder of that version and one empty folder for its results file, and runs as a user
  without privileges, with at most 512 processes, 4 GiB of memory and a time limit;
- after each container has ended, the script copies only the results file the container was
  asked for, when it is a regular file below 200 kB, to the name the plan gives that version
  (`<channel>/<domain>-<version>.json`); links, folders and anything else a container wrote are
  left behind, and only those copies are uploaded;
- the apply job, which can push, runs only its own checked out code and reads a result only at
  the name the plan gives it, when it holds exactly one result of that channel, provider and
  version, with a reason of one line. Anything else is ignored with a warning, and a result that
  cannot be recorded skips that version only.

The container of the load stage runs the provider's code and writes the results file itself. The
check therefore finds honest mistakes; a provider that wants to can write a pass for itself.

The admission runs the same check in the same way. The reusable workflow for a provider's own
CI runs the same checks on the provider's checkout, in one container.

## The reading of a release

`registry/reading.py` reads a release against the
[rules](https://github.com/music-assistant/.github/blob/main/COMMUNITY_CATALOG_RULES.md) with
one request to the Claude API (`claude-opus-5-6`): in full, or as its change since an earlier
version. The release pipeline reads every new version this way, the admission the latest release
of a submission (see [Admission](#admission)); `read-archive` runs it by hand.

- The model gets the instructions and rules in `registry/reading/` and one message with the
  release: a header from the manifest, a table of the files that were added, changed or removed,
  and the numbered lines of each added file or the diff of each changed or removed one, with
  lines as Python counts them. Media and fonts are listed but not shown; a media or font file
  counts as one only when its content is of the format its name says (its first bytes and, where
  that is cheap, its structure). Code that decodes, decompresses, unpickles, evaluates, executes
  or imports a file listed as not shown is a finding of the rule `unclear`.
- Of the packages in the requirements, the reading reads those few others use, often one of the
  maintainer's own (`registry/packages.py`). Left out are the 15,000 most downloaded of PyPI
  ([top-pypi-packages](https://hugovk.dev/top-pypi-packages/)), those in `requirements_all.txt` of
  the server on both `dev` and `stable`, whose version always wins, and what a package requires in
  turn. A package is shown as the files of its wheel on PyPI, named `pypi://<package>/<path>`: all
  of them the first time, the change when its version differs from the one in the base, nothing when
  it is the same. The model judges them for the safety of users only: data sent elsewhere, code
  fetched and run, files that are not its own, and hidden code, also in what the provider does not
  use. The code holds a release that requires such a package without an exact version
  (`name==1.2.3`) or that is not a single pure Python wheel, or whose packages hold more than 100 MB
  or 10,000 files together. A list or a package that cannot be fetched or unpacked leaves the release
  for another night. PyPI takes another wheel for a version until 14 days after its release, which
  the reading does not see.
- The model has no tools and gets no credentials. Its answer is a fixed JSON shape: a verdict,
  findings, advice and a summary. The code takes it as it is meant: findings make a hold whatever
  the verdict says, a hold without a finding is held for that reason, advice changes no verdict,
  a citation of a file or line the model was not shown is left out of its finding or advice, an
  explanation or summary that is too long is cut, and advice beyond five is left out. The code is
  never led by the answer to run, open or fetch anything.
- Advice is for the maintainer of the provider, and never a reason to hold: code that holds the
  server's event loop (CPU-heavy pure-Python work, or blocking I/O in async code or a callback on
  the loop, without `asyncio.to_thread` or an executor) where it plausibly runs often or long.
  The server runs every provider in one event loop, so a provider that holds it for hundreds of
  milliseconds makes playback stutter on every player. The rules say nothing about it, so the
  instructions ask for it, not `rules.md`.
- At admission (and with `read-archive --admission`), the model also gets
  `registry/reading/admission.md` and answers with a profile of the release as well: the service
  it uses, how the audio reaches the server, the account it needs, the hosts the code contacts
  and the dependencies beyond its requirements. A host is cited as a finding is, at most 20 are
  kept, and each text is cut at 300 characters. A release the code holds has no profile. The
  request of the release pipeline does not change.
- The code holds a release without asking the model when an added or changed file is binary code
  or data, or text that declares a text encoding other than UTF-8 the way Python reads such a
  declaration (in which a line shown as a comment can run); and when its request (instructions,
  header, file table and content together) would hold more than 1.5 MB, or more than 900,000
  tokens as the token counting endpoint of the API counts them first. No text is numbered or
  diffed beyond that size. The request is streamed, and its answer may take 64,000 tokens,
  thinking included: an answer that is cut off is asked for once more, and a second one that is
  cut off is a hold, as a refusal is. A failure of the API for now (no connection, a time-out, a
  stream that breaks off, 408, 409, 429 or an error from 500 on) gives no verdict: the release is
  read again later. So does an answer that is not in the answer format, which says nothing about
  the release, and a 400, which may be the release's own. A token exchange that fails, and any
  other error status but 413 (such as 401, 402, 403 or 404), is a fault of the credentials or the
  configuration, which stops the reading.
- `registry/reading/rules.md` is a verbatim copy of the sections "What is not accepted" and "What
  is allowed" of the rules; a change to those sections is copied in the same week, with the
  command in `test_rules_are_the_two_sections_of_the_rules_page` (`tests/test_reading.py`).

### In the release pipeline

The apply job runs `read` after the results are recorded and before `validate`. It reads the
versions that are neither accepted nor blocked, without a reading or with a pass whose base is no
longer accepted, of a provider that is not blocked, and that did not fail on every channel they
were checked on: at most 25 a run, and the others in a later run. The providers take turns, the
one with the most recently released version first, and the versions of a provider come oldest
first. Each is read against the highest lower version that is accepted (see
[The index](#the-index)), chosen when its turn comes, so a version that passed earlier in the run
can be it; or in full when there is none. So the first version of a provider is read in full, and
each later one as its change since the last accepted version. The fetch step downloads the archives of each version and of its base
as planned (a base chosen later is a version read earlier in the run, whose archive is there),
and the read step reads them only when they hold the content of their version files.

The verdict goes into the version file, and what the reading found, its advice too, into
`readings.json`, which the report gets as an artifact; the log shows counts, the input and output
tokens of each reading and of the run, and a warning with the reason for each version left for
another night, which `readings.json` lists too. A version the API could not read for now, whose
packages could not be fetched, or whose answer was not in the answer format (the warning names the
check that failed, without the answer), is read on another night. So is a version whose request
the API refused with 400, and the later versions of its provider in that run; a 400 for three
providers in one run says the request of the reading is wrong, and stops it as a fault of the
configuration. A fault of the credentials or the configuration stops the reading: the version it
was reading gets no verdict, those before keep theirs, and the run fails once the results are
pushed and reported. So does a reading that takes more than four hours. A version that was not
read is not offered: servers keep the version they have.

**A hold.** A version the reading held is not offered either. The hold goes into the release
issue of the provider (see [Release issues](#release-issues)): the version, each finding with the
rule in plain words, its file and line, and the explanation and summary of the reading as code,
or, for a hold the code decided, its reason. The issue says that a person of the Music Assistant
team reads the release, and that servers are not offered it until then. If a finding is wrong,
the maintainer says so in the issue. That person reads the release, and then accepts the version
with `clear-version <domain> <version> --reason <issue>` or blocks it with `block-version`, in a
pull request; the next run closes the issue when nothing else in it waits. A new provider is
offered once the reading passed its first version or a registry maintainer cleared it. The reading
at admission is the first reading of the release it read (see `admission_reading` in
[provider.json](#providerjson)): merging the admission accepts that version, a pass as a pass and
a hold by the clearance its pull request adds, so the person who decides does so once.

**Advice.** Advice holds nothing and waits on nobody. It is told once, in the run that read the
version: in the release issue the provider gets in that run, as a comment on its open one, or
else in an issue that the pipeline closes at once (see [Release issues](#release-issues)). The
version file keeps no advice.

**Waiting.** A version of a listed provider that passed the checks on a channel and still waits
for its reading on the third night after its release (two days after it) goes into one issue for
the registry maintainers, with why the read step did not read it in the last run (see
[Release issues](#release-issues)).

**Authentication.** The reading has no key of the API: it uses workload identity federation. The
apply job and the read job of the admission have the permission `id-token: write`, and the
environment `releases` holds four variables: `ANTHROPIC_ORGANIZATION_ID`, `ANTHROPIC_FEDERATION_RULE_ID`,
`ANTHROPIC_SERVICE_ACCOUNT_ID` and `ANTHROPIC_WORKSPACE_ID`. For each token of the API, the
client requests a new identity token of the job from GitHub, for the audience
`https://api.anthropic.com`, and exchanges it under the federation rule: an identity token lives
about five minutes and works once. The rule takes the subject
`repo:music-assistant@71128003/community-catalog@1457741033:environment:releases`, with the claims
`ref` = `refs/heads/main` and `repository_owner` = `music-assistant`. The repository is newer than
2026-07-15, so GitHub puts its ids and those of its owner in the subject: a repository made
again under the same name does not match. The workspace has a spend limit, which caps what the
reading costs. No workflow sets `ANTHROPIC_API_KEY` or `ANTHROPIC_AUTH_TOKEN`; a test refuses
them.

## Admission

A provider is submitted with the issue form "Submit a provider"
(`.github/ISSUE_TEMPLATE/submit-provider.yml`), which gives the issue the label `submission`. It
holds the repository, and only when needed the provider folder and the tag prefix. Without a
folder, the checks take `provider` when it holds a `manifest.json`, and otherwise the one
top-level folder that holds one; several or none is a refusal that asks for the folder. The
search reads only the names in the archive of the release, at most 20,000 members and 1 GiB, and
then the one `manifest.json` it takes.

The workflow `admission.yml` runs when such an issue is opened, edited, reopened or closed, and by
hand for an issue number (Actions → Admission → Run workflow), for example after a new release. It
runs the workflow file and the code of the commit it runs at: `main` for an issue, the chosen branch
by hand. Nothing of the event reaches a script but through its environment; the registry reads the
issue (author, text) through the API, as data, and accepts only the fields of the form. One run per
issue runs at a time and none is cancelled for a newer one, so a reading that started ends and
counts: an event while a run is in progress waits, and a later one takes its place.

It checks:

- that the repository exists, is public, not archived, and has an open source licence GitHub
  recognises;
- that its latest release has a provider folder whose manifest names a domain that is free: not
  reserved, not a provider the server ships, and not a provider in the catalog. A provider the
  server ships is free only for a move, with the box "Moving from the server" ticked by a code
  owner of it in the server (see [Reserved domains](#reserved-domains)); the checkout then lists
  it as moving, so the provider.json is valid there;
- that the `provider.json` it leads to is valid; its ids come from GitHub;
- that the author of the issue owns the repository or is a code owner in the manifest of the
  latest release;
- that the latest release becomes a version and passes the checks on at least one channel. A
  channel whose server is older than its `min_server_version` shows as one it is not for, which is
  no failure.

Its jobs:

1. **prepare** reads the issue and GitHub with a read-only token, and plans the check only when
   every requirement above the release checks passed;
2. **check** runs once per channel the plan holds a version for, exactly as the check of the
   release pipeline: no token, provider code only in the containers of `scripts/check-channel.sh`.
   A submission that failed a requirement starts no check job, so its code never runs;
3. **read** runs only on `main`, in the environment `releases`, and reads the latest release in
   full against the rules (see [The reading of a release](#the-reading-of-a-release)), with the
   profile of an admission: only when every requirement passed and the release passed on a
   channel. It holds the identity token of the reading and may read pull requests, but holds no
   token of the app. It takes only the files of the providers, the work folder of the prepare
   job (the checks, the plan and the archive) and its reserved domains, which hold a move as its
   pull request does, as data, and runs only its checked out code. A
   release is read once: nothing is read when a pull request of the bot, open or closed and of
   any issue, shows a reading of the same domain, version and content hash, so closing and
   reopening the issue or submitting it again buys no new reading. A reading that cannot run
   fails this job but not the run;
4. **propose** runs only on `main`, in the environment `releases`, with a token of the Music
   Assistant Bot app limited to the contents and pull requests of this repository, and to
   reading its issues. It runs only its checked out code, and reads the report, the plan, the
   results and the reading as data. It runs also for every event of a closed submission. It reads
   the issue again, and a pull request is never changed: it holds what one run checked and read.
   * The checks passed and the issue is still open, labelled and holds the text that was
     checked: when the open pull request of the issue holds the same `provider.json` (whatever
     its `added`) and release, as a move or not as the submission, it stands. Otherwise that
     pull request is closed first, with a line that says why, and its branch deleted; then the
     branch `admit/<domain>-<issue>` is made from `main` with one commit that adds only the
     `provider.json` (a move adds a second one that adds the domain to `moving` in the
     `reserved_domains.json` of that commit of `main`, unless that lists it already), and only
     then the pull request "Admit <domain>" is opened, with the reading and the result, and
     closes the issue when merged. Before it writes, it checks the provider against the `reserved_domains.json` of that
     commit, which may be newer than the checkout: the domain of a plain admission is still free,
     the one of a move is still a provider the server ships. A run cut off at any of these steps
     leaves no open pull request whose file and text disagree, and the next run finishes the
     work.
   * With a reading, its own or the one it carries from a pull request before it, the
     `provider.json` also holds it as `admission_reading`, and a hold clears the version in
     `cleared_versions` with the issue as the reason; the pull request says in bold that merging
     also accepts that version. Without a reading it holds neither, and the release pipeline
     reads the release after the merge.
   * The reading is a section above the result: the verdict, the findings and the summary, the
     profile (the service, how the audio reaches the server, the account, the requirements of the
     manifest and what the provider uses beyond them, and the hosts it contacts), and the advice.
     The summary wraps as a paragraph, with Markdown and references shown literally. Model text
     in the other parts is shown as code. The second line of the pull request,
     `<!-- admission-reading: pass <domain> <version> <content hash> -->` or `hold`, gives the
     verdict and the release it is about. Without a reading the section says so and how to have
     the release read: run the workflow again for the issue; the pull request then opens as a
     draft, so it is not merged by mistake. A release that was read before is
     not read again: the pull request carries the second line of the pull request with that
     reading, and the section names that pull request for the findings. A pull request without a
     reading does not stand for a run that read the release: the one with the reading takes its
     place, with a line that says so on the one it closes. So does a hold for a pass, never a
     pass for a hold. One with a reading stands for a run that read nothing.
   * Above the reading, a section lists the other releases of the domain the reading held, in
     pull requests of the bot, open or closed and of any issue, so a release submitted again
     after a hold is not merged without a look at what held the one before.
   * When the reading passed the release, which was checked on every channel that is not frozen
     and passed on each it is for, and it is no move, and no other pull request, open or closed
     and of any issue, proposes the domain, the third line
     `<!-- automatic-admission: <digest of the issue> <commit> <channels> -->` marks the pull
     request to be merged by itself, with the commit the bot made its branch point to, and the
     pull request and the result say so (see [Admission by itself](#admission-by-itself)). Such a
     pull request stands only while the run would write the same line for it; otherwise it is
     closed and replaced, and the new one, which has an earlier pull request of the domain, waits
     for a person.
   * Nothing is written to the branch while another pull request (of a person, say) uses it:
     the outcome is a conflict, which the result names.
   * Otherwise, and when the issue is closed, the open pull request of the issue is closed with
     a line that says why and its branch deleted; a merged pull request gets no line.

   The branch belongs to the issue, so two submissions of one domain give two pull requests, and
   the result of the second names the first. Titles and commit messages hold the domain only:
   GitHub reads keywords such as "Closes #1" and "[skip ci]" in them. A branch of the issue
   that no open pull request uses, left by an interrupted run, is deleted first. One propose job
   per issue runs at a time: the next waits until the one before has ended, also when that one
   was cancelled. The job reports its outcome to the next one;
5. **result** writes the result in the job summary and as one comment on the issue, which every
   run updates, with the workflow's own token: what was checked (repository, release, commit and
   when), what passed and what happens next, also when the issue is no valid submission or the
   checks could not run. What happens next follows from the outcome of propose: only a pull
   request that holds what this run checked is offered for merging, with its link and one line
   with the verdict of its reading; a closed or changed issue, a conflict on the branch or a
   failed propose job says so instead. For a hold, the comment and the pull request tell the
   submitter to publish a new release and then close and reopen the issue: the form has no field
   for a note, and a comment starts no run. The job fails when the checks did not pass.

Everything the issue, the repository or the release holds is shown as code; the repository, the
release and the commit link to GitHub. A channel whose checks could not run shows as not checked,
which is no failure. A registry maintainer reviews the provider against the
[rules](https://github.com/music-assistant/.github/blob/main/COMMUNITY_CATALOG_RULES.md), with the
reading at the top of the pull request, and decides by approving and merging it, unless it is
merged by itself (see below). The merge starts the release pipeline, which takes its latest release
within minutes.

Removing the label `submission` takes an issue out of the flow: no run looks at it any more, so
whoever removes the label closes the bot's pull request of that issue by hand.

CI refuses a pull request that adds or changes a version file or a refusal, which only the
pipeline writes.

### Admission by itself

The workflow `merge-admissions.yml` runs every hour at minute 23, apart from the release pipeline,
and by hand (Actions → Merge admissions → Run workflow). It runs only on `main`, in the environment
`releases`, one run at a time, and only its checked out code, with a token of the app limited to
the contents and pull requests of this repository, and to reading its issues and checks. It merges
a pull request whose third line marks it to be merged by itself once it is six hours old, when
everything holds again right before:

- its second line shows a pass, and the `provider.json` of the commit in its third line, the one
  the bot made, holds that reading and no `cleared_versions`, and `main` can take it;
- its third line names every channel of `channels.json` that is not frozen: a channel added
  since was not checked;
- the check "Lint, types, tests and validation" of GitHub Actions passed on that commit;
- no other pull request, open or closed and of any issue, proposes the domain: a registry
  maintainer rejects a submission by closing its issue or pull request, so one submitted again,
  or replaced by a run with another result, waits for a person;
- the issue is open, labelled `submission` and holds the text that was checked;
- read last, the pull request as it is then has no review and no comment of anyone but the bot,
  targets `main`, is no draft, has no label, and its branch still points to that commit: a push
  to it leaves it to a person.

The squash merge pins that commit, so a pull request that changed meanwhile is not merged. A
request to GitHub that fails for one pull request is named in the output and fails the run, after
the others had their turn. After the merge the bot comments that it admitted the provider and
why; when that comment fails, the merge stands and the run fails, so it shows. The merge starts the
release pipeline as any other does.

A registry maintainer stops it with a comment, a review, a label or by making it a draft; then it
waits for a person as any other admission does. A comment or a review stops it for good, a label
or the draft only while it lasts. A comment of anyone else stops it too.

## Issues

This repository gives no support, and takes issues only through its two forms. The workflow
`close-issues.yml` closes any other issue as not planned, with one fixed comment that says where
to go (a reopened one is closed again without a second comment). Exempt are issues by people with
write access (a registry maintainer may open a plain issue about the registry), bots, and the
issues of the release pipeline (label `release-check`), also when a provider maintainer reopens
one. The workflow never reads the title or text of an issue.

An issue of the form "Report or change a provider" has the label `report`. No workflow acts on it;
a registry maintainer reads it and makes the change in an ordinary pull request:

- **it breaks the rules**, or **a copyright or takedown request**: when it holds, block the
  provider (`set-status <domain> blocked --reason <text> --reason-url <issue>`), withdraw it
  (`set-status <domain> withdrawn ...`), or block one version (`block-version`). When only the
  notes of a version break the rules, set its `notes` to `null` in the version file instead: the
  reading does not read the notes, and the check of the changed files refuses that pull request,
  so it is merged by an administrator;
- **its maintainer changed the repository, folder or tag prefix**: check that the author owns the
  repository or is a code owner in its manifest, then edit `repository` (and `repository_id` and
  `owner_id` when it is another repository or was transferred: `gh api repos/<owner>/<name> --jq
  '{repository_id: .id, owner_id: .owner.id}'`), `folder` or `tag_prefix` in its `provider.json`,
  and run `validate`;
- **its maintainer wants it removed**: after the same check,
  `set-status <domain> withdrawn --reason "Withdrawn by its maintainer" --reason-url <issue>`.
  A reason that starts with these words opens no issue for the maintainer; an explanation for
  users can follow them;
- **its maintainer asks for it to be listed again**: after the same check, and once the reason of
  the withdrawal is gone and its newest release passes the checks on a channel,
  `set-status <domain> listed`. The releases of a blocked provider are not fetched, so its new
  release is checked and read only once it is listed. Do that in one pull request: first
  `block-version` every version that has the problem, then `set-status <domain> listed`. The
  catalog would otherwise offer the old version again until the new release has passed. Servers
  that had a blocked version switch to the new one once it is offered.

### Release issues

The release pipeline keeps one open issue per provider that needs its maintainers, with the label
`release-check`, opened by `github-actions[bot]`; `is:issue is:open label:release-check` lists
them. A new issue mentions the maintainers of the provider (at most 10): the owner of its
repository and the code owners in its manifest. A provider that uses its manifest to notify others
is blocked. A new failure while it is open becomes a comment without mentions, and a failure is
never told twice: the first line of the issue and of each comment of the pipeline names the
failures it tells, and only those lines of `github-actions[bot]` count. Everything a provider
controls (reasons, output, manifest values) is shown as code; the title shows the name of the
manifest only when it is plain text.

The title is set when the issue is opened and a later comment never changes it. An issue that
opens with only holds is titled `<name> (<domain>): a release needs a closer look`, because the
checks passed, and tells the maintainers that nothing is needed of them until a person of the team
has read the release. Any other issue is titled `<name> (<domain>): release checks failed`. The
pipeline finds its issues by label, author and the first line, never by title.

A version the reading held is settled once a registry maintainer cleared or blocked it. Any
failure is also settled when the newest version of the provider (the highest with a version file
or a refusal that is no pre-release) passed on a channel that is tested, and:

- for a failed check, also on the channel of the check, unless that channel is not tested in this
  run (no longer tested, or its checks could not run);
- for a version the reading held, the reading also passed the newest version;
- for a repository that was not the admitted one, GitHub gives the admitted one again.

The newest version can be for newer servers than the one of a channel. On that channel, the highest
version that is for it counts in its place, when it was released after a higher version: its
maintainer looks after the older servers as well, so a failure of it is told. That version then
settles the failed checks on that channel, and the holds and refusals of the versions up to it, in
the same way, with its own checks and reading, and the newest version does not, also when the
checks of the channel could not run. Without such a version nothing is expected there, as on a
channel that is not tested, so a failure of an older version is settled.

A pre-release that passes settles no failure of an ordinary version, and one that fails keeps
none from being settled. A failure of a pre-release is settled in the same way by the newest
version of any kind. An issue that tells failures of both kinds waits for both.

A light run tests no channel for a provider whose newest version it did not check, so of such a
provider it settles only a hold the team cleared or blocked. A failure that is settled when it
happens is not told. A hold is told only in the run that read the version, so a later run does not
open a closed issue for it again. Once every failure an issue tells is settled, the pipeline
comments what settled them (the newest version that passed, or the one that counts in its place on
the channel of the failure, and the versions the team accepted or blocked) and closes the issue as
completed; a failure after that opens a new issue.

Advice of the reading is told the same way, once, with the key `advice <version>`, but is no
failure: it settles nothing and keeps no issue open. A new issue tells it with the failures, and
an open issue gets it as a comment. A provider without either gets an issue titled
`<name> (<domain>): advice on a release` that mentions the maintainers as a new issue does, and
that the pipeline closes as completed at once, because nothing waits on it. Its first line,
`<!-- release-check advice: <domain>; advice <version> -->`, is not the one of the issue of a
provider, so it never counts as one.

An issue that stays open without a reaction of the provider's maintainer is a reason to withdraw
the provider: `set-status <domain> withdrawn --reason <text> --reason-url <issue>`. Nothing does
this automatically.

A channel whose checks cannot run in its server image gets one issue for the registry
maintainers, with the same label, titled "The release checks cannot run on the beta channel" (or
"on stable 2.11") and without mentions; its first line `<!-- release-check channel: <channel> -->`
names the channel. Its text shows the newest output and is kept up to date while the checks
cannot run, and the pipeline closes it once they run on that channel again.

While versions wait too long for their reading (see
[In the release pipeline](#in-the-release-pipeline)), one issue
for the registry maintainers, with the same label, titled "Versions wait for their reading" and
without mentions, lists them (at most 50), each with why the read step did not read it in the
last run; its first line is `<!-- release-check unread -->`. Its text is kept up to date, and the
pipeline closes it once none waits.

### Withdrawals and blocks

The workflow `tell-makers.yml` runs on a push to `main` that changes a `provider.json`, and tells
the maintainers of the provider what the team changed. Its issues have the label `release-check`
as well, and mention the maintainers as a new release issue does:

- **withdrawn or blocked**: an issue with the effect, the reason and what to do, titled
  `<name> (<domain>): withdrawn from the community catalog` or
  `<name> (<domain>): blocked in the community catalog`. It stays open, and a change from the one
  to the other is a comment on it;
- **listed again**: a comment on that issue, which is then closed. The comment also tells the
  versions blocked in the same push;
- **a version blocked**: a comment on the open release issue of the provider, or else an issue that
  is closed at once. Not told when the provider itself was withdrawn or blocked in the same push.

Nobody is told of a new provider, of a deleted one (close its issue by hand), or of a withdrawal
whose reason starts with "Withdrawn by its maintainer". The maintainer answers in the issue or with
the form; list the provider again as described above.

The first line of these issues, `<!-- release-check status: <domain> -->` or
`<!-- release-check blocked: <domain> -->`, is not the one of a release issue, so the release
pipeline neither closes them nor comments on them.

## Still open

- The app token of `propose` could write to `main` if that job were ever compromised, since the
  same app pushes the commits of the release pipeline to `main`. A separate app for the pull
  requests would remove that.
- Running the provider's own tests in the check step.
- Making the changes a maintainer asks for with the form "Report or change a provider" by the bot.
