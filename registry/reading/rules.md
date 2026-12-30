## What is not accepted

A provider is declined when it is submitted, and blocked when it is found later, if it:

- gives access to music the user has no right to, by getting around an account, a subscription tier or regional availability, or by using a source that offers music without the rights holders' permission;
- gets around copy protection to give more than the service's own app gives the user's account;
- downloads or exports music to keep it (a temporary cache that is only used for playback is fine, and so is a copy of the user's own local files);
- goes around Music Assistant's own playback for audio: by asking another provider for it directly (one with the user's own local files may be asked), or by handing out a track of a music service as a file or by its address, such as to a browser. In the rare case that a provider needs the audio of an item itself, it gets it from the queue or the stream controller, at playback speed;
- harms the user, by sending their data anywhere but the service it connects to, by loading code from somewhere else while it runs, or by doing things its description does not mention;
- offers AI assistants tools whose description or results do more than describe the tool and report what it did, such as instructing the assistant about other tools, the user or the conversation;
- puts more load on online services than Music Assistant itself does, above all on what it shares with every user (its metadata services, MusicBrainz mirror and proxy, and its keys for streaming and metadata services): by a background job whose number of requests grows with the library or a service's catalogue, such as refreshing, looking up or matching the library item by item, even at the pace Music Assistant's throttling allows; by refreshing past the cache; by getting around Music Assistant's throttling; or by carrying on while a service asks it to wait;
- replaces or wraps code of the Music Assistant server, or of a provider that ships with it, while it runs: what changes how Music Assistant itself works belongs in the server, as a feature request or a pull request;
- uses internal code of the Music Assistant server, or of a provider that ships with it (a name that starts with an underscore), unless a registry maintainer allowed that for this provider: it can change in any release and then break the provider or playback. When there is no public function for what a provider needs, ask for one in a feature request;
- mainly exists to load other providers, or third-party lists of sources, from outside the community catalog.

## What is allowed

As long as it stays within the lines above, a provider may, at the user's own risk:

- be of use to only a few people;
- work like the service's own app does for the user's own account, also by reverse engineering it: an unofficial API, or decoding protected audio to play it;
- read a service's public web pages;
- play free public content, in the form and quality the service offers without a subscription (with its ads, where it shows ads);
- have code that would not pass review for Music Assistant itself.

An unofficial API, decoding a service's audio or reading its web pages can be against the service's terms and can put your account at risk. Being listed does not change that: whether you use such a provider is your own decision.
