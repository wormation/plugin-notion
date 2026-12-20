# Notion for Wormation

Install `notion` 0.2.0 on Wormation v0.31.0 or later with protocol 0.3 enabled.
Verify the bundle SHA-256 against its release digest and approve the host
`api.notion.com` and HTTP credential access. Create an HTTP Bearer credential
at `https://api.notion.com` with the Notion integration secret. Share the
target page or parent with the integration and grant read or insert content
access as needed. The worker applies the required credential.

Import `smoke.json`, bind your credential and supply one item with `page` set
to a shared page ID. This runs **Get page** without creating content. Check
`{{ $json.id }}` downstream. Enable **Raw data (full response)**, save and
reopen the draft, then check `{{ $json.body.id }}` on another Get.

## Operations

`notion.pages` sends one request per item with `Notion-Version: 2022-06-28`.
All operations accept ordered query pairs and return the parsed API data
directly. The API base URL is `https://api.notion.com` without `/v1`.

| Operation | Request | Configuration |
|---|---|---|
| Create page (default) | `POST /v1/pages` | Set JSON payload to `{{ $json.data }}` for a mapped object such as `{"parent":{"page_id":"PARENT_ID"},"properties":{"title":[{"type":"text","text":{"content":"Notes"}}]}}`. |
| Get page | `GET /v1/pages/{page}` | Set Page ID to `{{ $json.page }}`. Supply the original ID without URL encoding. Get ignores a retained Create payload. |
| Search pages | `POST /v1/search` | Use a JSON payload such as `{"query":"Notes","page_size":10}`. When `{{ $json.has_more }}` is true, pass `{{ $json.next_cursor }}` unchanged as `start_cursor` with the same query in the next payload. |

POST payloads default to `{}`. Check page sharing on 404 and respect
`Retry-After` on 429. The plugin sends Create once per input per attempt.
Leave workflow retries off for Create. A lost reply leaves the result
unknown; check Notion before retrying to avoid duplicate pages.

## Breaking change from 0.1.0

Get and Create return the page object. Search returns one object per
request, even when `results` is empty. Read `{{ $json.results[0].id }}`
only when there is a result. For HTTP metadata or existing expressions
such as `{{ $json.body.next_cursor }}`, enable **Raw data (full response)**.
This returns one redacted `{status, headers, body}` per successful request,
including an intact array body. `useRawData` is a static boolean; omitted
and `false` select direct output. Neither mode changes the request.

By default a top-level array emits one item per entry in order. An empty
array emits no items and normally skips downstream actions. Objects retain
all fields, including nested arrays. Scalars and non-object array elements
use `{"value":…}`. A top-level JSON null or an empty response emits `{}`.
HTTP and JSON failures still follow the node's error settings.

Approve and enable 0.2.0 separately. Keep 0.1.0, credentials and grants
available for pinned workflows and queued runs. The native replacement
catalog still targets 0.1.0. In a draft, select the new version, confirm
the connection, update expressions or enable full responses, and review
downstream counts and writes. Publish only after approval. To roll back,
restore the prior revision without replaying writes.

Keep custom endpoints, batches over 1,024 items and bodies exceeding 10 MiB
on the native node. The execution shares one deadline and an output limit
of 100,000 items and 16 MiB of serialized JSON across all input windows.
Lower worker limits take precedence.

## Verification

Use the matching debug server and isolated worker built with
`python3 crates/plugin-host/fixtures/mock_worker.py` in the core checkout.
From this directory:

```sh
cargo test --locked
cargo fmt --all -- --check
cargo clippy --locked --all-targets -- -D warnings
sh build.sh
wasm-tools component wit plugin.wasm
../../wormation/target/debug/wormation-server plugin pack --manifest manifest.toml --component plugin.wasm --output target/notion.wormation-plugin
python3 -B parity.py --wormation ../../wormation
```

The guest uses SDK `=0.3.0` and exports `wormation:node/node@0.3.0`.
The fixture runs the installed plugin and native node against a local mock.
Use `--bundle PATH --export-smoke smoke.json` to refresh the component pin
for a CI candidate. Add `--previous-bundle PATH` with the published
[0.1.0 bundle](https://github.com/wormation/plugin-notion/releases/tag/v0.1.0)
to verify its digest, draft upgrade and rollback. With that bundle, add
`--migration` to test the native catalog's 0.1.0 path separately.
Use `--marketplace` for a published candidate.

Releases use the [Wormation release action](https://github.com/wormation/plugin-release-action) on version tags matching the package manifest.
