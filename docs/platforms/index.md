# Platforms

Each platform's page links to where to get credentials, and says what the
module collects and which limits apply.

| Platform | Class | Credentials | Notes |
| --- | --- | --- | --- |
| [Bluesky](bluesky.md) | `Bluesky` | optional | Most public data needs no account. |
| [Facebook](facebook.md) | `Facebook` | access token | Pages you manage; other Pages need Meta's approval. |
| [GitHub](github.md) | `GitHub` | optional token | REST, OpenAPI operations and GraphQL. |
| [Hacker News](hackernews.md) | `HackerNews` | none | The official API, and Algolia's search. |
| [Kick](kick.md) | `Kick` | app id and secret | |
| [Mastodon](mastodon.md) | `Mastodon` | instance URL, optional token | Any Mastodon server. |
| [Pinterest](pinterest.md) | `Pinterest` | access token | The token owner's own account only. |
| [Stack Exchange](stackexchange.md) | `StackExchange` | optional key | Stack Overflow and every other Stack Exchange site. |
| [Threads](threads.md) | `Threads` | access token | Mostly the token owner's own content without App Review. |
| [Tumblr](tumblr.md) | `Tumblr` | API key | |
| [Twitch](twitch.md) | `Twitch` | app id and secret | |
| [X](x.md) | `X` | bearer token | Paid per item read, $0.005 for a post. |
| [YouTube](youtube.md) | `YouTube` | API key | Daily quota. |

The clients for Facebook and Threads follow Meta's documentation, and most of what they
do has not been run against the live API. Their pages say which parts have.

Reddit, which socialreaper 1.x supported, is gone: Reddit stopped accepting
new API applications in October 2026 and is closing its public API in 2027.

```{toctree}
:hidden:
:glob:

*
```
