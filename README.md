# Notion for Wormation

Install `notion` on Wormation v0.31.0 or later with protocol 0.3 enabled.
Verify the bundle SHA-256 against its release digest and approve the host
`api.notion.com` and HTTP credential access. Create an HTTP Bearer credential
at `https://api.notion.com` with the Notion integration secret. Share the
target page or parent with the integration and grant read or insert content
access as needed. The worker applies the required credential.

Import `smoke.json`, bind your credential and supply one item with `page` set
to a shared page ID. This runs **Get page** without creating content.

## Operations

`notion.pages` sends one request per item with `Notion-Version: 2022-06-28`.
All operations accept ordered query pairs and return `status`, `headers`
and `body`. The API base URL is `https://api.notion.com` without `/v1`.

| Operation | Request | Configuration |
|---|---|---|
| Create page (default) | `POST /v1/pages` | Set JSON payload to `{{ $json.data }}` for a mapped object such as `{"parent":{"page_id":"PARENT_ID"},"properties":{"title":[{"type":"text","text":{"content":"Notes"}}]}}`. |
| Get page | `GET /v1/pages/{page}` | Set Page ID to `{{ $json.page }}`. Supply the original ID without URL encoding. |
| Search pages | `POST /v1/search` | Use a JSON payload such as `{"query":"Notes","page_size":10}`. When `body.has_more` is true, pass `{{ $json.body.next_cursor }}` unchanged as `start_cursor` in the next payload. |

POST payloads default to `{}`. Check page sharing on 404 and respect
`Retry-After` on 429. Check Notion before retrying an uncertain create:
replaying the request can create a duplicate.

Keep custom endpoints, batches over 1,024 items and bodies exceeding 10 MiB
on the native node. The worker deadline and total output budget span all
items. Publish a reviewed draft separately; restore the native revision to
roll back and retain pinned installations for pending runs.

## Verification

Use the matching debug server and isolated worker built with
`python3 crates/plugin-host/fixtures/mock_worker.py` in the core checkout.
From this directory:

```sh
cargo test --locked
cargo clippy --locked --all-targets -- -D warnings
sh build.sh
../../wormation/target/debug/wormation-server plugin pack --manifest manifest.toml --component plugin.wasm --output target/notion.wormation-plugin
python3 -B parity.py --wormation ../../wormation
```

The fixture runs the installed plugin and native node against a local mock.
Use `--bundle PATH --export-smoke smoke.json` for a CI candidate. Add
`--migration` with the matching replacement catalog to check draft migration,
rollback and version pins. Add `--marketplace` for a published asset.

Releases use the [Wormation release action](https://github.com/wormation/plugin-release-action) on version tags matching the package manifest.
