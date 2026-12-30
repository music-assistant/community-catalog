# Music Assistant community catalog

The community catalog holds providers (music sources, player support, metadata sources and
plugins) that the community builds and maintains. Each provider lives in the repository of its
maintainer, with its own documentation, support and releases. This repository is the registry:
the list of those providers. It holds no code.

An administrator of a Music Assistant server (a user with the admin role) enables the community
catalog in the Marketplace of that server, and installs providers from it.

## For users

Every provider in the community catalog was accepted for what it does, and every release is
checked automatically: it must install and load. The Music Assistant project does not review the
code of a provider, does not test whether it works and does not support it. A provider runs
inside your server, at your own risk.

A registry maintainer can withdraw or block a provider. A withdrawn provider is not offered in the
Marketplace; where it is installed, it keeps working. A blocked provider stops loading at the next
daily check of the server, which tells the administrator why; its settings and library items are
kept.

This repository gives no support. Help with a provider comes from its maintainer: the **Get
help** button in the app, or the repository of the provider. Help with Music Assistant itself
comes from the [support repository](https://github.com/music-assistant/support/issues/new/choose).

To report a provider that breaks the
[rules of the community catalog](https://github.com/music-assistant/.github/blob/main/COMMUNITY_CATALOG_RULES.md),
or to make a copyright or takedown request, use the form
[Report or change a provider](https://github.com/music-assistant/community-catalog/issues/new?template=report-provider.yml).

<a name="admission"></a><a name="for-provider-maintainers"></a>

## Getting your provider listed

Registry maintainers are the Music Assistant core team.

1. **Start from the [provider template](https://github.com/music-assistant/community-provider-template).**
   It holds a working provider, its tests and the checks of the community catalog for your CI.
2. **Meet the requirements:**
   - a public repository with an open source licence;
   - a valid `manifest.json`;
   - a `domain` in that manifest (the unique id of the provider, such as `sample_music`) that no
     other provider uses;
   - the provider in a folder named after its domain, `provider`, or `providers/<domain>` in a
     repository with several providers;
   - requirements that install as wheels;
   - <a name="the-icon"></a>optionally an `icon.svg` ([what it may hold](MAINTAINING.md#the-icon)).

   When something does not pass, the checks say exactly what is wrong. The exact limits are in
   [What a provider needs](MAINTAINING.md#what-a-provider-needs); the
   [contributors site](https://contributors.music-assistant.io/providers/building-a-provider/)
   explains how to build a provider.
3. **Publish a GitHub release** whose tag is the version, such as `v1.2.0`. A repository with
   several providers puts a tag prefix in front, such as `sample_music-v1.2.0`.
4. **Run the checks in your CI** with the reusable workflow (the template does this):

   ```yaml
   jobs:
     catalog:
       uses: music-assistant/community-catalog/.github/workflows/check-provider.yml@main
       with:
         folder: my_provider
         channel: nightly
   ```

5. **Submit the provider** with the form
   [Submit a provider](https://github.com/music-assistant/community-catalog/issues/new?template=submit-provider.yml).

A provider you maintain as a code owner in the Music Assistant server can move here under its own
domain: submit it with the box "Moving from the server" ticked. After the merge, the team removes
it from the server in the release whose catalog index offers it, and servers that use it install
your version and keep their settings.

The result of the checks appears as a comment on your issue. When a check fails, fix it, then
edit the issue, or close and reopen it after a new release. When every check passes, Claude, an
AI model, reads your release against the rules and describes what it does. When the reading finds
nothing against the rules, the release passed the checks on every channel it is for, and its pull
request is the first for the domain and no move from the server, the provider is admitted by itself
six hours later, unless a registry maintainer stops it to have a look; the pull request says so.
Otherwise a registry maintainer reviews the provider with that reading and decides once about what
it does. Once merged, the catalog offers that release within minutes, and servers pick it up when
they next read the catalog, once a day. Closing the issue withdraws the submission.

When the reading holds your release and you fix what it found, publish a new release, then close
and reopen the issue: reopening runs the checks and the reading on the new release. A comment on
the issue does not start them.

## Releasing updates

After admission, you release whenever you want: publish a GitHub release, and nothing else is
needed. The registry looks for new releases every hour, and checks the newest one on each channel
(nightly, beta, and one per stable version such as stable 2.11). A release that passes the checks
and the reading below reaches the servers on that channel without waiting for anyone. A release
that is refused or fails gets an issue on this repository that mentions you, with the reason; it
closes by itself when a later release passes. A refused release is not tried again; publish a new
version.

The text of your GitHub release is what the Marketplace shows as "What's new" when it offers the
update, up to its first 5,000 characters. The registry keeps the text as it is when it takes the
release, within the hour, so write it before you publish: a later edit does not reach the
Marketplace.

Each new release is also read by Claude, an AI model, against the
[rules of the community catalog](https://github.com/music-assistant/.github/blob/main/COMMUNITY_CATALOG_RULES.md):
your first release in full when you submit it, and each later one as its change since the last
accepted release. When it finds something, the release is held: the issue tells you what and where,
and the release waits until a person of the Music Assistant team has read it. Until then, servers
keep the release they have. If a finding is wrong, say so in the issue.

It reads your provider folder. Of the packages in its requirements it reads only those few others
use, such as one of your own, and only for the safety of users. Give such a package an exact version
(`my-package==1.2.3`) and publish it as a single pure Python wheel; otherwise the release is held.

The reading may also advise you on code that holds the event loop of the server, which makes
playback stutter on every player. Advice never holds a release; you get it once, in the pull
request of your admission or later in an issue on this repository.

### Testing a version with a few users first

Publish the release with "Set as a pre-release" ticked and an ordinary version number, such as
`v1.3.0`, higher than your newest release. It is checked and read as any release, and then offered
only to servers where an administrator switched on "Get pre-releases" for your provider in the
Marketplace, from Music Assistant 2.12 on. Everyone else sees nothing of it.

- **It is good:** untick "Set as a pre-release" on that same release, and in the same edit write
  its text for everyone. Within the hour everyone is offered exactly that version, without a
  second check or reading.
- **It is not:** publish the next number, as a pre-release or as a release.

Do not move the tag of a pre-release: a version is the commit that was checked and read. When the
release has another commit than the pre-release had, it is refused, and you publish a new version.

A pre-release that is refused, fails or is held gets an issue as a release does, which closes by
itself once that version or a higher one passes. A pre-release that passes does not close the
issue of a release. The catalog follows the most recently published pre-release, and only while
its version is higher than your newest release. A submission needs a release that is no
pre-release.

### A version for newer servers only

When a version needs a newer Music Assistant, name the first one it works with in its
`manifest.json`, as major and minor version:

```json
"min_server_version": "2.12"
```

Servers older than that are not offered the version. They keep the newest version that is for them,
and you get no issue about the channels the version is not for. A beta or a nightly counts as the
version it leads up to, so `2.12.0b3` is 2.12. A patch version such as `2.12.1` is refused.

The version waits by itself: once the server of a channel is new enough, it is checked there and
offered. The checks in your own CI fail on a channel the version is not for, so leave that channel
out. A submission needs a release that passes on at least one channel.

To help users on older servers later on, publish a version for them with a lower number than the
newer version, such as `1.4.3` next to `2.0.0`, and without the field or with a lower one. The
registry takes only the most recently published release each time it looks. So publish one, wait
until it appears in `providers/<domain>/versions/` of this repository, and then publish the other.

## Changing or leaving

To move your provider to another repository, folder or tag prefix, to withdraw it, or to have it
listed again, use the form
[Report or change a provider](https://github.com/music-assistant/community-catalog/issues/new?template=report-provider.yml).
A registry maintainer makes the change.

**When the team withdraws or blocks it.** An issue on this repository mentions you, with the reason
and what it means for your users, also when only one version is blocked. To have your provider
listed again, publish a release that solves the problem, and say so in that issue or in the form
[Report or change a provider](https://github.com/music-assistant/community-catalog/issues/new?template=report-provider.yml).

**Handing it over.** To add a maintainer, add their GitHub handle to `codeowners` in the manifest
and publish a release. To give the provider away, transfer the repository on GitHub and fill in
the form [Report or change a provider](https://github.com/music-assistant/community-catalog/issues/new?template=report-provider.yml)
with the new repository. New releases are not checked after a transfer until a registry
maintainer has updated the listing.

## For registry maintainers

How the registry works: [MAINTAINING.md](MAINTAINING.md).
