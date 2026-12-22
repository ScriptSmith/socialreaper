# Platforms

Each platform's page links to where to get credentials, and says what the
module collects and which limits apply.

| Platform | Class | Credentials | Notes |
| --- | --- | --- | --- |
| [Bluesky](bluesky.md) | `Bluesky` | optional | Most public data needs no account. |
| [Facebook](facebook.md) | `Facebook` | access token | Pages you manage; other Pages need Meta's approval. Partly verified. |
| [GitHub](github.md) | `GitHub` | optional token | REST, OpenAPI operations and GraphQL. |
| [Hacker News](hackernews.md) | `HackerNews` | none | The official API, and Algolia's search. |
| [Kick](kick.md) | `Kick` | app id and secret | |
| [Mastodon](mastodon.md) | `Mastodon` | instance URL, optional token | Any Mastodon server. |
| [Pinterest](pinterest.md) | `Pinterest` | access token | The token owner's own account only. |
| [Stack Exchange](stackexchange.md) | `StackExchange` | optional key | Stack Overflow and every other Stack Exchange site. |
| [Threads](threads.md) | `Threads` | access token | Mostly the token owner's own content without App Review. Partly verified. |
| [Tumblr](tumblr.md) | `Tumblr` | API key | |
| [Twitch](twitch.md) | `Twitch` | app id and secret | |
| [X](x.md) | `X` | bearer token | Paid per item read, $0.005 for a post in December 2026. |
| [YouTube](youtube.md) | `YouTube` | API key | Daily quota. |

Partly verified means that most of the module follows Meta's documentation and
has not been run against the live API yet. The page of each platform says what
was checked, and when.

Reddit, which socialreaper 1.x supported, is gone: Reddit stopped accepting
new API applications in October 2026 and is closing its public API in 2027.

```{toctree}
:hidden:
:glob:

*
```
