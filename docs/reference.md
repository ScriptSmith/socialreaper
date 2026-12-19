# Reference

The platform clients are documented on their own pages under
[](platforms/index.md). This page covers what they share.

## Clients

```{eval-rst}
.. autoclass:: socialreaper.Client
   :members: from_env, fetch, afetch, paginate, call, operations, aoperations, send, asend, close, aclose

.. autoclass:: socialreaper.ClientOptions
   :no-show-inheritance:

.. autoclass:: socialreaper.client.Stats
   :no-show-inheritance:
```

## Queries

```{eval-rst}
.. autoclass:: socialreaper.Query
   :members: collect, acollect, first, afirst, limit, select, map, where, resume, resumable, continuing, skip_errors, raise_errors, with_parent

.. autoclass:: socialreaper.QueryIterator
   :members: checkpoint, save_progress, close

.. autoclass:: socialreaper.AsyncQueryIterator
   :members: checkpoint, save_progress, aclose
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
   :members: ok, text, json

.. automodule:: socialreaper.testing
   :members: MockTransport, json_response, instant, Cassette, RecordingTransport, ReplayTransport, Scrubber, Anonymiser, Rule
   :member-order: bysource
```
