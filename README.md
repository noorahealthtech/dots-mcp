# dots-kms-mcp

An **MCP (Model Context Protocol) server** that wraps the Noora KMS `getData`
discovery API so you can ask natural-language questions about your knowledge base
from a chat interface like **Claude Desktop** or **Claude Code**.

The model is given a set of well-described tools and retrieves on demand — it
decides what to search, applies filters, paginates, and synthesizes an answer.
Your whole knowledge base never has to fit in the context window. (This is
"agentic RAG over an API.")

> **Runs without credentials.** If no API token is set, the server starts in
> **mock mode** and returns realistic sample data, so you can wire it into Claude
> and watch the tool-calling work today. Drop in your real token later — no code
> changes.

---

## What it wraps

One endpoint:

```
POST https://okf-be-prod-dot-ok-framework.el.r.appspot.com/api/discovery/getData
Headers: x-auth-token: <token>,  tenant: <tenant-id>
Body:    { "configs": "<JSON.stringify(configObject)>" }   # configs is a JSON *string*
```

A flexible, filterable read API over a MongoDB-backed knowledge base (content
types like articles/stories, profile types like volunteers, tag-based filtering,
full-text search, pagination, joins). This server hides the awkward bits (the
double-encoded `configs`, header auth, error parsing) behind clean tools.

## Requirements

- Python **3.10+**
- [`uv`](https://docs.astral.sh/uv/) (run `which uv` to find its install path — used in the wiring examples below)

## Install

```bash
uv sync
```

## Configuration

All config is via environment variables (load them from a local `.env`, which is
gitignored). Copy the template:

```bash
cp .env.example .env
```

| Variable          | Default                                | Purpose |
|-------------------|----------------------------------------|---------|
| `KMS_AUTH_TOKEN`  | *(none)*                               | API token. Secret. |
| `KMS_TENANT`      | *(none)*                               | Tenant identifier string. |
| `KMS_MOCK`        | auto: **on** when creds are missing    | `1`/`true` forces mock; `0`/`false` forces live (needs creds). |
| `KMS_BASE_URL`    | `https://okf-be-prod-dot-ok-framework.el.r.appspot.com` | API host; the `/api/discovery/getData` path is appended. |
| `KMS_SCHEMA_PATH` | bundled default                        | Path to your `kms_schema.json` (see below). |
| `KMS_TIMEOUT`     | `30`                                   | Request timeout (seconds). |
| `KMS_CREATE_ENABLED` | `0`                                | Register the write tools. Requires authenticated Streamable HTTP, or `KMS_CREATE_LOCAL_ACTOR` under stdio. |
| `KMS_CREATE_CONTENT_TYPES` | *(none)*                       | Required comma-separated allowlist when writes are enabled; `*` = every registry type. |
| `KMS_CREATE_SCHEMA_PATH` | packaged registry (from templates) | Path to an alternative creation registry. |
| `KMS_CREATE_LOCAL_ACTOR` | *(none)*                         | Staging/dev only: enables writes over stdio, recording this email as the actor. |
| `KMS_WRITE_TIMEOUT` | `90`                                  | Timeout (seconds) for create/update/upload calls. |
| `KMS_DOTS_LOGIN` | `0`                                      | Remote only: after Google, ask for the person's DOTS password and make their writes with their own DOTS token. |
| `KMS_USER_TOKEN_KEY` | *(none)*                             | Fernet key encrypting stored per-user DOTS tokens. Unset = memory only. |
| `KMS_USER_TOKEN_STORE` | *(none)*                           | File for the encrypted per-user tokens (needed with a key). |

**Auto-mock:** with no `KMS_AUTH_TOKEN`/`KMS_TENANT`, the server logs (to stderr)
that it's in mock mode and serves sample data. Set both vars (and optionally
`KMS_MOCK=0`) to go live.

## The discovery schema (`kms_schema.json`)

The `getData` API has **no endpoint to list content/profile/tag types**, so those
live in a local file. Generate it from your live tenant (recommended) — the script
confirms each content type is readable, fetches counts, and harvests the tag
vocabularies from real documents:

```bash
uv run python scripts/build_schema.py            # writes ./kms_schema.json
uv run python scripts/build_schema.py someNewType # also confirm/add UI-found types
```

> ⚠️ Content-type ids are exactly as the API spells them, which is **not always
> the web-UI URL**. e.g. the API type is `organisationalReports` (British "s"),
> while the UI URL shows `organizationalReports` (which 401s). The script warns on
> any id it can't read.

Shape:

```jsonc
{
  "content_types": [{ "id": "reports", "name": "Reports", "description": "...", "count": 300 }],
  "profile_types": [],   // none are accessible in this tenant
  "tag_types": [
    { "id": "country", "name": "Country", "name_path": "tags.country.data.display",
      "filter_field": "tagId",                       // "tagId" slug, or "_id" for slug-less collections
      "values": { "Indonesia": "indonesia" },        // display -> filter id
      "content_types": ["reports", "routineVisits"] } // which types carry this collection
  ]
}
```

- `list_content_types` / `list_profile_types` / `list_tag_types` read from this file.
- **Tag filtering uses Mongo `findQuery` on `tags.<collection>.data.<filter_field>`**
  (the documented `activeFilters`/`tagType` shape is rejected by the API). The tools
  build this for you — just pass display names via the `tags` param (below).

If `KMS_SCHEMA_PATH` is unset, the server uses `./kms_schema.json` when present,
otherwise the packaged default.

### Filtering by tags

Every query tool (`search_knowledge`, `collect`, `count_only`, `facet_counts`) takes
a `tags` map of collection → values (display names or slugs):

```jsonc
search_knowledge(content_types=["reports"],
                 tags={"country": ["Indonesia"], "conditionAreas": ["Antenatal Care (ANC)"]})
```

Values within a list are OR'd; collections are AND'd. `list_tag_types` shows valid
values per collection (and which content types carry each — vocabularies differ by
type). `search_by_tag_name` and `compare_regions` are one-step convenience wrappers.

### Citations & attachments

**Every returned document carries a `source_url`** — a clickable deep link to its page in
the KMS web app (`{KMS_WEB_URL}/published-page/{content_type}?id={_id}`, default base
`https://knowledge.noorahealth.org`, override with `KMS_WEB_URL`). The server steers the
model to cite sources as clickable links in every answer.

**Attachments** (uploaded PDFs/images/videos + external Drive/Docs links) are extracted on
demand:

- pass `include_attachments=true` to `search_knowledge` / `get_document` / `get_documents`
  / `collect` → each doc gains an `attachments` list, OR
- call **`document_attachments(content_type, document_id, kinds=["pdf"])`** for just one
  document's files.

Each attachment is `{kind: "pdf"|"image"|"video"|"file"|"link", filename, url, content_type,
size}`, **PDFs first**. Uploaded-file `url`s are directly downloadable (public GCS links).

## Run & inspect

```bash
# Run the stdio server (Ctrl-C to stop)
uv run dots-kms-mcp                      # console script
uv run python -m dots_kms_mcp           # equivalent

# Quick CLI tool tester (no client needed)
uv run python scripts/try_tool.py                       # list tools
uv run python scripts/try_tool.py count_only '{"content_types": ["reports"], "tags": {"country": ["Indonesia"]}}'

# Explore the tools interactively in the MCP Inspector
uv run mcp dev src/dots_kms_mcp/server.py
```

> Launch it as a **package**, not a loose file — `python src/dots_kms_mcp/server.py`
> fails with `attempted relative import with no known parent package`. Use the console
> script or `python -m dots_kms_mcp` above.

In the Inspector (or `scripts/try_tool.py`) you can list the tools, see their schemas,
and call `search_knowledge` / `list_content_types` to view (mock or live) results.
Run `try_tool.py <tool>` with no JSON to print that tool's parameters.

## Wire into Claude Desktop

Edit `~/Library/Application Support/Claude/claude_desktop_config.json` (macOS) and
add the server under `mcpServers`, then **restart Claude Desktop**. Tools appear
under the MCP (plug) icon.

```jsonc
{
  "mcpServers": {
    "dots-kms": {
      "command": "/opt/homebrew/bin/uv",
      "args": [
        "--directory", "/path/to/dots-mcp",
        "run", "dots-kms-mcp"
      ],
      "env": {
        "KMS_MOCK": "1"
        // To go live, replace the line above with:
        // "KMS_AUTH_TOKEN": "your-token",
        // "KMS_TENANT": "your-tenant"
      }
    }
  }
}
```

Use the absolute path to `uv` (Claude Desktop doesn't inherit your shell `PATH`).

## Wire into Claude Code

```bash
claude mcp add dots-kms -e KMS_MOCK=1 -- \
  /opt/homebrew/bin/uv --directory "/path/to/dots-mcp" run dots-kms-mcp
```

(Swap `-e KMS_MOCK=1` for `-e KMS_AUTH_TOKEN=... -e KMS_TENANT=...` to go live.)

## Remote deployment (VM) — a shared connector for Claude web & others

The two sections above run the server **locally over stdio** (one machine, Claude
Desktop). To make it a **publicly reachable connector** that anyone can add to
**claude.ai (web/Cowork)**, Claude Team/Enterprise org connectors, or other MCP
clients (ChatGPT connectors, Cursor, VS Code), run it over **Streamable HTTP** behind
TLS, with **OAuth** so only your people can use it. Same code, different transport.

**1. Switch transport.** Set in `.env` (see `.env.example` for all knobs):

```bash
KMS_TRANSPORT=streamable-http
KMS_HOST=127.0.0.1            # bind to loopback; nginx is the only public listener
KMS_PORT=8900
KMS_PUBLIC_URL=https://dots.mcp.noorahealth.org   # public HTTPS base (no trailing slash)
KMS_AUTH_TOKEN=...            # the shared KMS service token
KMS_TENANT=nkms
```

The MCP endpoint is then served at `${KMS_PUBLIC_URL}/mcp`.

**2. Turn on OAuth (Google-delegated).** Claude's web connector authenticates via
OAuth — there's no place to paste a header — so a public deployment needs it. Reuse
your **existing Google OAuth client**: it logs the human in (restricted to your
Workspace domain); a thin in-process bridge then mints this server's *own*
audience-bound token (Google's token is never passed through). Add to `.env`:

```bash
GOOGLE_CLIENT_ID=...
GOOGLE_CLIENT_SECRET=...
KMS_ALLOWED_EMAIL_DOMAINS=noorahealth.org   # only these domains may obtain a token
```

In the Google Cloud console, add these **Authorized redirect URIs** to that client:

```
https://claude.ai/api/mcp/auth_callback              # Claude's callback
https://dots.mcp.noorahealth.org/auth/google/callback # this server's callback
```

> Why a bridge and not Google directly? The MCP spec requires the server to validate
> that a token was minted **for it** (RFC 8707 audience binding); Google can't issue
> such a token, so a small authorization-server shim (the SDK's `auth_server_provider`,
> implemented in `src/dots_kms_mcp/auth.py`) sits in front and delegates login to
> Google. See `CLAUDE.md` for the details.

**3. Run it (Docker Compose).** Build the image ([`Dockerfile`](Dockerfile)) and run the
container; your own nginx terminates TLS and proxies to it. The container publishes a
**loopback** port so only nginx can reach it:

```yaml
# docker-compose.yml
services:
  dots-kms-mcp:
    build: { context: ., dockerfile: Dockerfile }
    restart: unless-stopped
    env_file: [ .env ]                 # KMS_* + GOOGLE_* secrets (keep chmod 600)
    environment:
      KMS_TRANSPORT: streamable-http
      KMS_HOST: "0.0.0.0"
      KMS_PORT: "8900"
    ports: [ "127.0.0.1:8900:8900" ]   # nginx proxies to http://127.0.0.1:8900
```

```bash
docker compose up -d --build
docker compose logs -f                 # diagnostics (the app logs to stderr)
```

Point an nginx `server` block (TLS via `certbot`) at the published port. The settings
that matter for MCP's streaming transport:

```nginx
location / {
    proxy_pass http://127.0.0.1:8900;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_set_header Connection "";
    proxy_buffering off;               # required — don't buffer Streamable HTTP / SSE
    proxy_read_timeout 3600s;
}
```

> `docker-compose.yml` + `Dockerfile` are committed; keep your environment-specific nginx
> config and `.env` out of git (`deploy/` is **gitignored** for local copies). If you'd
> rather run nginx in the same compose, drop the `ports:` mapping and proxy to
> `http://dots-kms-mcp:8900` over the compose network.

**4. Verify** the OAuth handshake is live:

```bash
curl -s https://dots.mcp.noorahealth.org/.well-known/oauth-protected-resource/mcp
curl -s https://dots.mcp.noorahealth.org/.well-known/oauth-authorization-server
curl -i https://dots.mcp.noorahealth.org/mcp      # -> 401 + WWW-Authenticate (expected)
```

**5. Add the connector.**

- **claude.ai (Pro/Max):** Settings → Connectors → *Add custom connector* →
  `https://dots.mcp.noorahealth.org/mcp` → sign in with your Noora Google account.
- **Team/Enterprise:** an **Owner** adds it under Organization settings → Connectors;
  members then connect individually (each does the Google sign-in).
- **Other MCP clients:** same URL — e.g. `claude mcp add --transport http dots-kms https://dots.mcp.noorahealth.org/mcp`.

**Credentials model:** one **shared** KMS service token (in `.env`), so every connector
user sees that token's clearance. OAuth gates *who* can reach the server; it does not
map to per-user KMS clearance (that's a future enhancement). Tokens the bridge issues
are opaque and held **in memory** — a restart just forces users to re-authenticate.

**Drafts are hidden by default.** Because everyone shares one token, the HTTP transport
defaults to **published-only** (`kp_published_status == "published"`) so unpublished drafts
(~73% of docs) aren't exposed org-wide. It applies to content queries (profiles untouched)
and can't be overridden to reveal drafts. Set `KMS_PUBLISHED_ONLY=0` to expose everything.

## Create, update and attach (write tools)

The write tools follow the DOTS API documentation (`platformBuilder/apiDocumentation`):
`createAndPublishContent`, `quickUpdateContent` and `uploadMediaToGCS`. They are
disabled by default and publish immediately. Unless per-user DOTS sign-in is on (see
below), all users of a connector write as the shared DOTS service account and share
its **60 write requests/minute** limit.

| Tool | API | What it does |
|---|---|---|
| `get_creation_template` | — | Lists creatable types (kind `content` or `tag`); for one type, every field path with its component, required flag, legal choice values, tag type and `only_when` condition. |
| `preview_content_creation` | — | Validates a candidate (shapes, required/conditional fields, choices, that referenced tags exist, duplicate tag titles). Never writes. |
| `create_and_publish_content` | `createAndPublishContent` | Revalidates and publishes, only with `confirm_publish=true`. Works for content records **and tags** (subject, facility, districts, ...). |
| `preview_content_update` | — | Validates a `$set` of dot paths against the template and checks the document exists and is published. |
| `update_published_content` | `quickUpdateContent` | Applies the `$set` in place, only with `confirm_update=true`. Tag and rich-text fields are replaced whole; `null` clears an optional field. |
| `upload_media_from_urls` | `uploadMediaToGCS` (URL mode) | The platform fetches public URLs and returns `fileData`; put that list unchanged into an `ImageInput`/`PDFInput` field. |
| `create_upload_link` | — | Remote only. A one-time link (30 min, up to 10 files of 25 MB) where the person picks photos/files from their own phone or laptop; this server sends them to DOTS (`uploadMediaToGCS`, multipart mode) with their own DOTS account. For files attached to a chat, which the model cannot forward. |
| `get_uploaded_files` | — | Collects the `fileData` from that link (`waiting` / `uploaded` / `expired`); only the person who asked for the link can read it. |

### Where the field contract comes from

The registry (`src/dots_kms_mcp/data/kms_create_schema.default.json`) is **generated
from the platform's own form templates** (`GET /api/tpl/getAllTpls`, the same data the
web app renders its create forms from), so required fields, choice options, tag types
and display conditions match what a person filling the form sees. Fields that a form
only shows for some choices (e.g. Learning Reports' Co-Creation fields, Routine Visits'
New-launch fields) carry `show_when`: they are required only when shown and rejected
when hidden. Regenerate after a template change:

```bash
uv run python scripts/build_create_schema.py --out src/dots_kms_mcp/data/kms_create_schema.default.json
```

Shapes follow the API docs' *Reference - Field Types*: rich text is
`{isLexical: true, allText, editorState}` (`SummaryInput` too), choices are
`{value, display}` (the display label is filled in from the template), tags are
`{collectionId, data: [{_id, display, tagId}]}`, people (`tags.nooraUsers`) are
`{_id, display}`. Person tags are checked against the users endpoint the web app's
picker uses (`/api/users/getAllUsers`, read-only), because `getData`'s `profileTypes`
returns nothing for API tokens.

### Per-user DOTS sign-in (write as yourself)

With `KMS_DOTS_LOGIN=1` (remote only), connecting the connector has one extra step
after Google: a page on this server asks for the person's **DOTS password**. The DOTS
email is not typed; it is fixed to the verified Google email, so a Google login can
only be tied to the DOTS account with the same address. The password goes straight to
`POST /api/auth/login` and is discarded; only the token DOTS returns (valid 100 days)
is kept, keyed to the Google account.

- **Writes** (create, update, upload) are sent with that person's token, so DOTS
  records them as the contributor and applies *their* permissions (e.g. editing
  someone else's record needs MODERATE on that type). A person who has not connected
  DOTS can still search and read, but writes are refused; there is no fallback to the
  shared token.
- **Reads** keep the shared service token and the published-only filter, unchanged.
- People who joined DOTS with Google have no password: they set one once with
  "Forgot password" on the knowledge platform. "Skip, read only" on the page connects
  without DOTS.
- Tokens are encrypted at rest with `KMS_USER_TOKEN_KEY` (a Fernet key) in
  `KMS_USER_TOKEN_STORE` (`/data/dots_tokens.enc` on a Docker volume in
  `docker-compose.yml`), so they survive restarts; without a key they live in memory
  and everyone signs in to DOTS again after a restart. A token DOTS rejects, or one
  within a day of expiry, is dropped and the person is asked to reconnect.

```bash
KMS_DOTS_LOGIN=1
KMS_USER_TOKEN_KEY=...   # uv run python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

### Enabling writes

Remote (production connector): authenticated Streamable HTTP + Google OAuth, plus

```bash
KMS_CREATE_ENABLED=1
KMS_CREATE_CONTENT_TYPES=routineVisits,subject   # or * for every registry type
# KMS_CREATE_SCHEMA_PATH=...                     # omit to use the packaged registry
```

Local, for **staging/dev testing only**: set `KMS_CREATE_LOCAL_ACTOR` to your email and
the write tools also work over stdio; that email is recorded as the actor in the audit
log. It is refused under an HTTP transport. Staging hosts:

```bash
KMS_BASE_URL=https://okf-be-staging-dot-ok-framework.el.r.appspot.com
KMS_WEB_URL=https://nkms-staging.okftesting.in
KMS_TENANT=nkms
KMS_CREATE_ENABLED=1
KMS_CREATE_CONTENT_TYPES=*
KMS_CREATE_LOCAL_ACTOR=you@noorahealth.org
```

`scripts/staging_write_smoke.py` runs the full write path against such a setup (it
refuses a `prod` host): creates a Subject tag, checks the duplicate guard, uploads a
PDF by URL, creates a Routine Visit with tags, a person, the PDF and rich text, updates
it, renames the tag and reads everything back. Its records are titled `[MCP smoke] ...`.

`scripts/staging_all_types_smoke.py` goes wider: for every creatable content and tag
type it builds a record that fills every field the form shows (one record per choice
for forms that change with a choice, e.g. each Learning Report type), creates it,
reads it back and updates it. Pass type ids to limit it, e.g.
`uv run python scripts/staging_all_types_smoke.py reports routineVisits`. It is
throttled under the 60 requests/minute limit, so a full run takes several minutes.

### Flow

```text
get_creation_template("routineVisits")
preview_content_creation(content_type="routineVisits", document={"main": {...}, "tags": {...}})
create_and_publish_content(..., confirm_publish=true)          # after the user confirms

preview_content_update("routineVisits", "<_id>", {"main.author": "Jane"})
update_published_content("routineVisits", "<_id>", {"main.author": "Jane"}, confirm_update=true)
```

Writes are never retried automatically: a timeout can have an unknown outcome, so check
DOTS before trying again. A `429` error includes `RateLimit-Reset` when provided.
Updating a document another account created needs MODERATE permission on that type.

Attribution has three distinct parts:

- `main.author` is ordinary caller-supplied text in the content template. It does not
  control the linked contributor shown in the DOTS page header.
- `meta.kp_contributed_by` is server-managed DOTS metadata and cannot be supplied or
  overridden by an MCP request. DOTS derives it from the shared service token, so the
  linked contributor/header attribution belongs to that shared DOTS account, not the
  Google user.
- MCP audit provenance records the initiating Google subject and verified email, plus
  the request hash, outcome, and returned DOTS content ID. One-line events prefixed
  `[dots-kms-mcp.audit]` go to stderr and are visible through `docker compose logs`;
  tokens and full document bodies are not logged.

Use `update_published_content` to correct a published document. There is no unpublish
or delete tool; do that in the DOTS web app.

## Tools, prompts & resources

Exercises all three MCP primitives: **Tools** (model-called), **Prompts** (user-triggered
slash commands), and **Resources** (host-loaded context).

### Tools

| Name | What it does |
|------|--------------|
| `search_knowledge` | The workhorse: query content **or** profiles with search, filters, sort, projection, pagination. |
| `get_document` | Fetch one document by `_id` within a content/profile type. |
| `get_documents` | Batch-fetch several documents by `_id` (optionally expanding references / joins). |
| `count_only` | Just the total count for a query (cheap; uses the API's optimized count mode). |
| `facet_counts` | Counts grouped by a field/tag (e.g. articles per category) — no documents fetched. |
| `collect` | Auto-paginate up to N results in one call (for "a bunch" / "representative sample"; capped at 200). |
| `search_by_tag_name` | Search filtered by a tag **name** in one step (resolves the id for you). |
| `related_documents` | Find documents sharing a given document's tags. |
| `compare_regions` | Pull symmetric, comparable samples for two regions (the cross-synthesis recipe, as code). |
| `list_content_types` / `list_profile_types` / `list_tag_types` | Discovery from `kms_schema.json`. |
| `resolve_tag` | Turn a tag name ("Karnataka") into its ObjectId (cache first; speculative live fallback). |
| `query_getdata` | Raw escape hatch: run any `configs` object (population/joins, facet, aggregation, …). |
| `get_creation_template` | Creatable types and each type's field contract. Write tools are registered only when writes are enabled. |
| `preview_content_creation` | Validate a creation candidate (content or tag) without creating it. |
| `create_and_publish_content` | Revalidate, create, and immediately publish one candidate after explicit confirmation. |
| `preview_content_update` | Validate a partial update to a published document without changing it. |
| `update_published_content` | Apply a partial update (quickUpdateContent) after explicit confirmation. |
| `upload_media_from_urls` | Upload public files by URL; returns `fileData` for image/PDF fields. |

### Prompts (slash commands — `/mcp__dots-kms__<name>` in Claude Code)

| Name | What it does |
|------|--------------|
| `kms_compare(region_a, region_b, period?)` | Recipe: resolve both regions, pull samples, cross-synthesize with citations. |
| `kms_research(topic, content_types?)` | Recipe: search + broaden + paginate → a cited research brief. |
| `kms_brief(content_type)` | Recipe: count + facet + recent items → an overview digest. |

### Resources

| URI | What it is |
|-----|------------|
| `kms://schema` | The full discovery schema (static). |
| `kms://content-type/{content_type}` | A content type's schema entry + a recent sample (templated). |
| `kms://recent/{content_type}` | The latest items of a content type (templated). |

## Testing

```bash
uv run pytest
```

Covers the configs builder, the **double-stringify on the wire** (via `respx`),
error/auth parsing, the mock client (pagination, search, determinism), settings
resolution, the group A/B tools (count/facet, `collect` pagination & capping,
tag-name search, region compare, batch/related fetch), attachments/citations, the
**transport selection** (stdio vs streamable-http), the **OAuth bridge** (domain
restriction, audience binding, token rotation), and prompt/resource registration. No
live credentials required. Creation tests additionally cover the fail-closed registry,
validation, create wire format, audit safety, preview/commit behavior, and conditional
tool registration without calling the live create endpoint.

## Security

- Never commit secrets. `.env` and `kms_schema.json` are gitignored.
- Prefer the `env` block / `.env` over inlining tokens anywhere shared.
- Under stdio, **stdout is the protocol channel** — all logging goes to stderr.
- **Remote deployment:** auth is mandatory before exposing real data — the OAuth
  bridge restricts access to `KMS_ALLOWED_EMAIL_DOMAINS` and the server only accepts
  tokens it minted for itself (RFC 8707 audience binding). Keep secrets in a
  `chmod 600` `.env` on the VM; terminate TLS at nginx; rate-limit at the proxy. The
  default tools are **read-only** (`getData`), so the default blast radius is read access
  of the shared token. Enabling content creation adds an immediate-publication operation;
  grant the shared account `PUBLISH` only for intentionally exposed content types. Decide
  whether unpublished drafts should be reachable before going live.

## Roadmap

- **Remote HTTP transport** for multi-user / ChatGPT connectors: change only
  `main()` to `mcp.run(transport="streamable-http")`; the tools are unchanged.
- **Confirm `resolve_tag`'s live fallback.** The documented API exposes only
  `getData` (no tags endpoint), so the fallback is speculative — validate it
  against a real tenant, and treat the schema cache as the source of truth.
