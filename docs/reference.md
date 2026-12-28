# Reference

The platform clients are documented on their own pages under
[](platforms/index.md). This page covers what they share.

(what-stays-the-same)=
## What stays the same in 2.x

From 2.0.0 until 3.0:

- The classes, methods, arguments, errors, commands and exit statuses that this
  documentation describes keep their names and what they do. A release can add to them.
- A checkpoint file of an earlier 2.x release is continued where it stopped, or refused
  with an error. It is never read as something else.
- If a platform changes or drops a part of its API, the methods for that part can change
  or go in a minor release, such as 2.1. Items are the platform's own JSON, so their
  fields are up to the platform.
- The hooks for [platforms of your own](guide/own-platforms.md) can change in a minor
  release. The changelog lists that under a heading of its own.
- Facebook and Threads are not covered yet, since most of what they do has not been run
  against the live API. Their methods can change in a minor release.

What is not in the documentation can change in any release.

## Clients

```{eval-rst}
.. autoclass:: socialreaper.Client
   :members: from_env, fetch, afetch, paginate, call, operations, aoperations, send, asend, close, aclose

.. autoclass:: socialreaper.ClientOptions
   :no-show-inheritance:

.. autoclass:: socialreaper.client.Stats
   :no-show-inheritance:
```

The hooks a platform overrides, for platforms of your own
([](guide/own-platforms.md)):

```{eval-rst}
.. automethod:: socialreaper.Client._page
.. automethod:: socialreaper.Client._error
.. automethod:: socialreaper.Client._failure
.. automethod:: socialreaper.Client._recover
.. automethod:: socialreaper.Client._rate_limit
.. automethod:: socialreaper.Client._bucket
.. automethod:: socialreaper.Client._prepare
.. automethod:: socialreaper.Client._credential_hosts
.. automethod:: socialreaper.Client._source
.. automethod:: socialreaper.Client._new_transport
.. automethod:: socialreaper.Client._new_async_transport
.. automethod:: socialreaper.Client._exchange
.. automethod:: socialreaper.Client._follow
.. automethod:: socialreaper.Client._page_size
.. autoattribute:: socialreaper.Client._page_size_param
.. automethod:: socialreaper.Client._until

.. autoclass:: socialreaper.RateLimit
```

## Credentials

```{eval-rst}
.. automodule:: socialreaper.auth
   :members: Auth, CookieAuth, NoAuth, HeaderAuth, BearerAuth, BasicAuth, QueryAuth, ClientCredentialsAuth
   :member-order: bysource
```

## Queries

```{eval-rst}
.. autoclass:: socialreaper.Query
   :members: collect, acollect, first, afirst, one, aone, limit, select, common, map, where, take_while, resume, resumable, continuing, skip_errors, raise_errors, with_parent

.. autoclass:: socialreaper.QueryIterator
   :members: checkpoint, ended, skipped, first_skipped, save_checkpoint, close

.. autoclass:: socialreaper.AsyncQueryIterator
   :members: checkpoint, ended, skipped, first_skipped, save_checkpoint, aclose

.. autoclass:: socialreaper.query.Skipped
```

What a query class can override and call, and the steps that queries are made
of, for platforms of your own:

```{eval-rst}
.. automethod:: socialreaper.Query._key
.. automethod:: socialreaper.Query._each
.. automethod:: socialreaper.Query._look_up

.. autoclass:: socialreaper.query.Common
.. autoclass:: socialreaper.query.Node
   :members: flow
.. autoclass:: socialreaper.query.Paged
.. autoclass:: socialreaper.query.Page
.. autoclass:: socialreaper.query.Fixed
.. autoclass:: socialreaper.query.Nested
.. autoclass:: socialreaper.query.Concat
.. autoclass:: socialreaper.query.Lookup
.. autoclass:: socialreaper.query.Limited
.. autoclass:: socialreaper.query.Ending
.. autoclass:: socialreaper.query.Skippable
.. autoclass:: socialreaper.query.Custom
.. autoclass:: socialreaper.query.Emit
.. autoclass:: socialreaper.query.Place
.. autodata:: socialreaper.query.DONE
.. autodata:: socialreaper.query.State
.. autodata:: socialreaper.query.Flow
```

## Retries

```{eval-rst}
.. autoclass:: socialreaper.Retry

.. autodata:: socialreaper.RetryPolicy
```

## Exceptions

```{eval-rst}
.. automodule:: socialreaper.exceptions
   :members:
   :member-order: bysource
```

## Saving results

```{eval-rst}
.. automodule:: socialreaper.tools
   :members: write_csv, write_jsonl, write_json, CsvWriter, JsonlWriter, get, flatten, download
   :member-order: bysource
```

## OpenAPI and GraphQL

```{eval-rst}
.. autoclass:: socialreaper.openapi.OpenAPI
   :members: load, parse, operation, find, to_index

.. autoclass:: socialreaper.openapi.Operation
   :members: request, parameter

.. autoclass:: socialreaper.graphql.GraphQL
```

## Requests and testing

```{eval-rst}
.. autoclass:: socialreaper.Request
   :members: get, from_url, with_params, with_headers, describe

.. autoclass:: socialreaper.Response
   :members: ok, text, json, json_or_none, need

.. autoclass:: socialreaper.http.Headers
   :members: get_all, without

.. autoclass:: socialreaper.http.Send

.. autoclass:: socialreaper.http.Sleep

.. autoclass:: socialreaper.http.Call

.. autodata:: socialreaper.http.Effect

.. automodule:: socialreaper.transport
   :members: Transport, AsyncTransport, TransportError
   :member-order: bysource

.. automodule:: socialreaper.testing
   :members: MockTransport, json_response, instant, Cassette, RecordingTransport, ReplayTransport, Scrubber
   :member-order: bysource
```
