"""FastMCP server exposing the Noora KMS getData API as chat-callable tools.

Tool docstrings ARE the model's interface — they are what an LLM reads to decide
when and how to call each tool — so they carry the full contract (parameters,
invariants, examples) rather than just a one-liner.

Run as a local stdio server: ``dots-kms-mcp`` (or ``python -m dots_kms_mcp``).
"""

from __future__ import annotations

import contextlib
import sys
from typing import Any, Iterator, NoReturn

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from .audit import CreateActor, emit_create_audit
from .auth import _public_url, build_auth
from .configs import build_configs, date_query, merge_find_query, tag_query
from .create_schema import load_create_schema
from .dots_accounts import (
    LINK_PAGE_HEADERS,
    build_dots_accounts,
    render_link_page,
    using_write_token,
)
from .upload_links import (
    MAX_FILE_BYTES,
    MAX_FILES,
    MAX_REQUEST_BYTES,
    PAGE_HEADERS,
    UploadLinkStore,
    render_upload_done,
    render_upload_form,
    render_upload_message,
    safe_filename,
)
from .create_validation import (
    ValidationIssue,
    ValidationResult,
    validate_create_document,
    validate_update,
)
from .errors import KmsAuthError, KmsError
from .getdata_client import build_client
from .schema import (
    _cached_schema,
    document_citation,
    extract_doc_attachments,
    extract_doc_tag_ids,
    find_tag_type,
    get_content_types,
    get_profile_types,
    get_tag_types,
)
from .settings import Settings

# Resolve settings first (it logs the chosen mock/live mode to stderr) so the
# FastMCP instance can be configured with the HTTP host/port for remote mode.
_settings = Settings.from_env()

# Under the HTTP transport the connector may require OAuth (Google-delegated). Under
# stdio there is no auth — the spec says stdio takes creds from the environment — so
# the bridge is only built for HTTP, which also keeps the mock/stdio test path clean.
_dots_accounts = build_dots_accounts(_settings) if _settings.is_http else None
_auth = build_auth(_settings, _dots_accounts) if _settings.is_http else None
_settings.validate_dots_login(oauth_configured=_auth is not None)

_fastmcp_kwargs: dict[str, Any] = {
    "instructions": (
        "CITATIONS ARE MANDATORY. Every document returned by these tools includes a "
        "`source_url` (a clickable link to its page in the KMS web app) and, when "
        "include_attachments is set or via document_attachments, an `attachments` list of "
        "file URLs. RULES you must follow in every response that uses these tools:\n"
        "1. For EVERY document whose content you use, cite it inline as a clickable Markdown "
        "link — [short title](source_url) — right where you use that information.\n"
        "2. Do NOT state anything drawn from the KMS without its source_url link. An answer "
        "that presents KMS information without citations is incomplete — add the links before "
        "responding.\n"
        "3. If you also reference an attachment, link it too.\n"
        "4. Never invent or guess a source_url or attachment URL; use only the exact values "
        "present in tool results. If a result has no source_url, say so rather than inventing one."
    ),
    # HTTP-transport settings (ignored under stdio). bind + streaming behaviour.
    "host": _settings.host,
    "port": _settings.port,
    "stateless_http": _settings.stateless_http,
    "json_response": _settings.json_response,
}
if _auth is not None:
    _fastmcp_kwargs["auth_server_provider"] = _auth.provider
    _fastmcp_kwargs["auth"] = _auth.auth_settings

mcp = FastMCP("dots-kms", **_fastmcp_kwargs)

if _auth is not None:
    # The Google OAuth redirect lands here; we complete the login (domain check + mint
    # our own code) and redirect the user-agent back to the MCP client. This is the
    # custom return-flow handler the provider's authorize() step expects.
    from mcp.server.auth.provider import AuthorizeError
    from starlette.requests import Request
    from starlette.responses import JSONResponse, RedirectResponse

    _provider = _auth.provider

    @mcp.custom_route(_auth.callback_path, methods=["GET"])
    async def _google_oauth_callback(request: "Request"):
        try:
            location = await _provider.complete_google_login(
                request.query_params.get("code"), request.query_params.get("state")
            )
        except AuthorizeError as exc:
            return JSONResponse(
                {"error": exc.error, "error_description": exc.error_description},
                status_code=400,
            )
        return RedirectResponse(location, status_code=302)

    if _dots_accounts is not None:
        from urllib.parse import parse_qs

        from starlette.responses import HTMLResponse

        def _link_page(session: str, email: str, error: str | None, status: int = 200):
            page = render_link_page(email=email, session=session, action=_auth.dots_link_path,
                                    web_url=_settings.web_url, error=error)
            return HTMLResponse(page, status_code=status, headers=LINK_PAGE_HEADERS)

        @mcp.custom_route(_auth.dots_link_path, methods=["GET"])
        async def _dots_link_form(request: "Request"):
            session = request.query_params.get("session") or ""
            email = _provider.link_session_email(session)
            if email is None:
                return HTMLResponse("This sign-in page has expired. Connect again from Claude.",
                                    status_code=400, headers=LINK_PAGE_HEADERS)
            return _link_page(session, email, None)

        @mcp.custom_route(_auth.dots_link_path, methods=["POST"])
        async def _dots_link_submit(request: "Request"):
            # Parsed by hand to avoid a python-multipart dependency; the form is tiny.
            form = parse_qs((await request.body())[:8192].decode("utf-8", "replace"))
            session = (form.get("session") or [""])[0]
            password = (form.get("password") or [""])[0]
            skip = (form.get("choice") or [""])[0] == "skip"
            email = _provider.link_session_email(session)
            outcome = await _provider.complete_dots_link(session, password, skip)
            del password, form
            if outcome.redirect:
                return RedirectResponse(outcome.redirect, status_code=303)
            if email is None or _provider.link_session_email(session) is None:
                return HTMLResponse(outcome.error or "Expired", status_code=400,
                                    headers=LINK_PAGE_HEADERS)
            return _link_page(session, email, outcome.error, status=401)

_client = build_client(_settings)
_create_registry = (
    load_create_schema(_settings.create_schema_path) if _settings.create_enabled else None
)

# Hard ceiling on how many documents `collect` will pull, to protect context size.
MAX_COLLECT = 200


def _schema() -> dict[str, Any]:
    return _cached_schema(_settings.schema_path)


def _raise_readable(exc: KmsError) -> NoReturn:
    """Re-raise a KMS error as a ValueError the model can read and recover from."""
    detail = getattr(exc, "detail", None) or str(exc)
    raise ValueError(detail) from exc


def _annotate(
    doc: Any, content_type: str | None = None, include_attachments: bool = False
) -> Any:
    """Add a citation `source_url` (always) and `attachments` (opt-in) to a document."""
    if not isinstance(doc, dict):
        return doc
    url = document_citation(doc, content_type, _settings.web_url)
    if url:
        doc["source_url"] = url
    if include_attachments:
        doc["attachments"] = extract_doc_attachments(doc)
    return doc


def _annotate_result(
    result: dict[str, Any], content_type: str | None = None, include_attachments: bool = False
) -> dict[str, Any]:
    """Annotate every document in a getData ``{"data": [...]}`` response in place."""
    for doc in result.get("data") or []:
        _annotate(doc, content_type, include_attachments)
    return result


def _ct_hint(content_types: list[str] | None) -> str | None:
    """Use a single content type as the citation hint; if ambiguous, let each doc's
    metadata.contentType decide."""
    return content_types[0] if content_types and len(content_types) == 1 else None


def _resolve_tag(tag_type: str, name: str) -> dict[str, Any]:
    """Resolve a tag NAME to the identifier used for filtering, from the schema cache.

    Tags filter via findQuery on ``tags.<collection>.data.<filter_field>`` (see
    ``tag_query``), where ``filter_field`` is ``tagId`` for slugged collections or
    ``_id`` for slug-less ones (e.g. nooraUsers). This returns what ``name`` maps to,
    so callers can report it. Match is case-insensitive on the display name.

    Returns {"tag_type", "name", "display"?, "value"?, "filter_field"?,
    "source": "cache"|"not_found", "candidates"?: [near-matches]}.
    """
    entry = find_tag_type(_schema(), tag_type) or {}
    field = entry.get("filter_field", "tagId")
    values: dict[str, str] = entry.get("values", {}) or {}
    by_display = {disp.lower(): (disp, val) for disp, val in values.items()}

    hit = by_display.get(name.lower())
    if hit:
        disp, val = hit
        return {
            "tag_type": tag_type, "name": name, "display": disp,
            "value": val, "filter_field": field, "source": "cache",
        }
    # Not cached: tag_query will still match it on `display`. Offer near-matches.
    candidates = [disp for disp in values if name.lower() in disp.lower()][:8]
    return {"tag_type": tag_type, "name": name, "source": "not_found", "candidates": candidates}


async def _collect(
    *,
    content_types: list[str] | None = None,
    profile_types: list[str] | None = None,
    search_term: str | None = None,
    filters: list[dict[str, Any]] | None = None,
    find_query: dict[str, Any] | None = None,
    tags: dict[str, Any] | None = None,
    sort: dict[str, Any] | None = None,
    projection: dict[str, Any] | None = None,
    max_results: int = 50,
    page_size: int = 25,
    include_attachments: bool = False,
) -> dict[str, Any]:
    """Auto-paginate getData up to ``max_results``. Shared by the collect tool and
    compare_regions. Honors the returned ``skip``; stops at the cap or last page.
    """
    if tags:
        find_query = merge_find_query(find_query, tag_query(tags, _schema()))
    cap = min(int(max_results), MAX_COLLECT)
    size = min(int(page_size) or 1, cap)
    collected: list[dict[str, Any]] = []
    skip = 0
    pages = 0
    total: int | None = None

    while len(collected) < cap:
        configs = build_configs(
            content_types=content_types, profile_types=profile_types,
            search_term=search_term, filters=filters, find_query=find_query,
            sort=sort, projection=projection,
            limit=min(size, cap - len(collected)), skip=skip, count=True,
        )
        result = await _client.get_data(configs)
        pages += 1
        data = result.get("data") or []
        if total is None:
            total = result.get("count")
        collected.extend(data)
        next_skip = result.get("skip")
        if not data or next_skip is None:
            break
        skip = next_skip

    truncated = total is not None and len(collected) >= cap and total > len(collected)
    if truncated:
        print(
            f"[dots-kms-mcp] collect: truncated at {cap} of {total} total results.",
            file=sys.stderr,
        )
    docs = collected[:cap]
    for doc in docs:
        _annotate(doc, _ct_hint(content_types), include_attachments)
    return {
        "data": docs, "count": total,
        "pages_fetched": pages, "truncated": truncated,
    }


# --------------------------------------------------------------------------- #
# Querying
# --------------------------------------------------------------------------- #
@mcp.tool()
async def search_knowledge(
    content_types: list[str] | None = None,
    profile_types: list[str] | None = None,
    search_term: str | None = None,
    tags: dict[str, list[str]] | None = None,
    find_query: dict[str, Any] | None = None,
    sort: dict[str, Any] | None = None,
    projection: dict[str, Any] | None = None,
    limit: int | None = 10,
    skip: int = 0,
    count: bool = True,
    include_attachments: bool = False,
    filters: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Search and filter the knowledge base. This is the primary query tool.

    Query EITHER content OR profiles — never both in one call:
      - content_types: e.g. ["reports"], ["routineVisits"]. Use list_content_types to discover.
      - profile_types: e.g. ["volunteers"]. Use list_profile_types to discover.
    Exactly one of content_types / profile_types must be provided.

    search_term: full-text query (e.g. "breastfeeding"); results come back in
      relevance order. Omit to browse/filter without text search.

    tags: THE way to filter by tag — a map of tag collection -> list of values
      (human display names or slugs), e.g.
      {"country": ["Indonesia"], "conditionAreas": ["Antenatal Care (ANC)"]}.
      Multiple values in a list are OR'd; multiple collections are AND'd. Discover
      collections and their valid values with list_tag_types (values differ by
      content type — see each tag type's "content_types"). No ObjectIds needed.

    Pagination: pass limit (default 10) and skip (default 0). The response may
    include a "skip" value — pass that exact value back as `skip` to get the next
    page. When the response has no "skip", you've reached the last page. The
    response "count" is the total number of matching documents.

    sort: {"<field>": 1 | -1}, e.g. {"kp_date_created": -1} for newest first.
    projection: MongoDB projection to limit returned fields,
      e.g. {"meta.title": 1, "main.giveASummary": 1, "kp_date_created": 1}.
    find_query: raw MongoDB conditions merged into the query (AND'd with `tags`),
      e.g. {"kp_published_status": "published"} or a date range
      {"kp_date_created": {"$gte": "2024-01-01", "$lte": "2025-01-01"}}. Tag
      filtering also goes through findQuery under the hood
      ({"tags.<collection>.data.tagId": {"$in": [...]}}); prefer the `tags` param.

    filters: ADVANCED/raw activeFilters passthrough. NOTE: the tagType/activeFilters
      mechanism is NOT supported by this tenant's API (returns HTTP 500) — use `tags`
      and `find_query` instead. Left here only for raw experimentation.

    include_attachments: when true, each returned document also gets an `attachments`
      list (PDFs/images/links with direct urls).

    Returns {"data": [...documents], "count"?: int, "skip"?: int}. EVERY returned
    document carries a `source_url` (its KMS web-app page) — cite it as a clickable
    link when you use the document. For advanced options (population/joins, facet,
    aggregation), use query_getdata.
    """
    try:
        if tags:
            find_query = merge_find_query(find_query, tag_query(tags, _schema()))
        configs = build_configs(
            content_types=content_types,
            profile_types=profile_types,
            search_term=search_term,
            filters=filters,
            find_query=find_query,
            sort=sort,
            projection=projection,
            limit=limit,
            skip=skip,
            count=count,
        )
        result = await _client.get_data(configs)
        return _annotate_result(result, _ct_hint(content_types), include_attachments)
    except KmsError as exc:
        _raise_readable(exc)


@mcp.tool()
async def get_document(
    document_id: str,
    content_type: str | None = None,
    profile_type: str | None = None,
    projection: dict[str, Any] | None = None,
    include_attachments: bool = False,
) -> dict[str, Any]:
    """Fetch a single document by its _id.

    Provide the type the document belongs to: exactly one of content_type (e.g.
    "reports") or profile_type (e.g. "volunteers"). projection optionally limits
    returned fields. include_attachments adds an `attachments` list (PDFs/images/links).

    Returns {"document": {...}} when found (the document carries a `source_url` to its
    KMS page — cite it), or {"document": None, "found": false} when no document matches.
    """
    try:
        configs = build_configs(
            content_types=[content_type] if content_type else None,
            profile_types=[profile_type] if profile_type else None,
            find_query={"_id": document_id},
            projection=projection,
            limit=1,
            count=False,
        )
        result = await _client.get_data(configs)
    except KmsError as exc:
        _raise_readable(exc)

    data = result.get("data") or []
    if not data:
        return {"document": None, "found": False, "document_id": document_id}
    return {"document": _annotate(data[0], content_type, include_attachments), "found": True}


# --------------------------------------------------------------------------- #
# Discovery (from the local, developer-maintained schema)
# --------------------------------------------------------------------------- #
@mcp.tool()
async def list_content_types() -> list[dict[str, Any]]:
    """List the content types you can query (e.g. reports, routineVisits, successStory).

    Sourced from a local, developer-maintained schema (kms_schema.json), not a
    live endpoint. Call this before building a content query if you are unsure
    which content_types exist (each entry includes a doc count). Each entry:
    {id, name, description, count?}.
    """
    return get_content_types(_schema())


@mcp.tool()
async def list_profile_types() -> list[dict[str, Any]]:
    """List the profile types you can query (people/entities, as opposed to content).

    Sourced from the local kms_schema.json. A query targets content OR profiles,
    never both. NOTE: this tenant exposes no readable profile types (the list may be
    empty) — most queries use content_types. Each entry: {id, name, description}.
    """
    return get_profile_types(_schema())


@mcp.tool()
async def list_tag_types() -> list[dict[str, Any]]:
    """List tag collections available for filtering (e.g. country, states, districts,
    conditionAreas, subject, stakeholder, teams, nooraUsers, type, lens).

    Sourced from the local kms_schema.json (harvested from live data). Pass a tag
    type's id and one of its display values to the `tags` param of search_knowledge /
    collect / count_only / facet_counts, e.g. tags={"country": ["Indonesia"]}.
    Each entry: {id, name, description, name_path, filter_field, values: {display: id},
    content_types: [...]}. "content_types" lists which content types actually carry
    that collection — tag vocabularies differ by content type.
    """
    return get_tag_types(_schema())


@mcp.tool()
async def resolve_tag(
    tag_type: str,
    name: str,
) -> dict[str, Any]:
    """Look up what a tag NAME maps to in a collection (mostly a sanity check).

    You usually DON'T need this — just pass display names straight to the `tags`
    param of search_knowledge (e.g. tags={"states": ["East Java"]}); it resolves
    names for you. Use this only to confirm a name exists or to see near-matches.

    Resolves from the local schema cache (case-insensitive on the display name).
    Returns {"tag_type", "name", "display"?, "value"?, "filter_field"?,
    "source": "cache"|"not_found", "candidates"?: [near-matches]}.
    """
    return _resolve_tag(tag_type, name)


# --------------------------------------------------------------------------- #
# Retrieval power tools (group A): unlock getData features + reliable big pulls
# --------------------------------------------------------------------------- #
@mcp.tool()
async def count_only(
    content_types: list[str] | None = None,
    profile_types: list[str] | None = None,
    search_term: str | None = None,
    tags: dict[str, list[str]] | None = None,
    find_query: dict[str, Any] | None = None,
    filters: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Return ONLY the total number of matching documents — no documents fetched.

    Uses the API's optimized count mode (useCountDAL), so it's cheap. Call this when
    the user asks "how many…", or before a large pull to decide how many pages to
    fetch. Provide exactly one of content_types / profile_types. Filter by tag with
    `tags`, e.g. tags={"country": ["Indonesia"]} (see search_knowledge). Returns
    {"count": int}.
    """
    try:
        if tags:
            find_query = merge_find_query(find_query, tag_query(tags, _schema()))
        configs = build_configs(
            content_types=content_types, profile_types=profile_types,
            search_term=search_term, filters=filters, find_query=find_query,
            limit=0, count=True, extra={"useCountDAL": True},
        )
        result = await _client.get_data(configs)
    except KmsError as exc:
        _raise_readable(exc)
    # useCountDAL returns the count nested per type ({"data": [{"count": N, ...}]});
    # the mock returns a top-level "count". Read top-level first, else sum the rows.
    count = result.get("count")
    if count is None:
        rows = result.get("data") or []
        per_type = [r["count"] for r in rows if isinstance(r, dict) and isinstance(r.get("count"), int)]
        count = sum(per_type) if per_type else None
    return {"count": count}


@mcp.tool()
async def facet_counts(
    facets: list[dict[str, Any]],
    content_types: list[str] | None = None,
    profile_types: list[str] | None = None,
    tags: dict[str, list[str]] | None = None,
    find_query: dict[str, Any] | None = None,
    search_term: str | None = None,
    filters: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Get counts grouped by a field/tag, WITHOUT fetching documents.

    `facets` is a list like [{"field": "category", "tagType": "category"}]; each entry
    groups results and returns a count per bucket. Great for overviews and comparisons
    ("how many reports per conditionArea", distributions per region). Provide exactly
    one of content_types / profile_types. Narrow the population first with `tags`
    (e.g. tags={"country": ["India"]}) or `find_query`. Returns the API's faceted counts.
    """
    try:
        if tags:
            find_query = merge_find_query(find_query, tag_query(tags, _schema()))
        configs = build_configs(
            content_types=content_types, profile_types=profile_types,
            search_term=search_term, filters=filters, find_query=find_query, count=True,
            extra={"facet": facets, "useCountDAL": True},
        )
        return await _client.get_data(configs)
    except KmsError as exc:
        _raise_readable(exc)


@mcp.tool()
async def get_documents(
    document_ids: list[str],
    content_type: str | None = None,
    profile_type: str | None = None,
    projection: dict[str, Any] | None = None,
    populate: list[dict[str, Any]] | None = None,
    include_attachments: bool = False,
) -> dict[str, Any]:
    """Fetch several full documents by their _ids in one call.

    Provide the type they belong to (one of content_type / profile_type) and a list of
    document_ids. `populate` optionally expands reference fields (joins), e.g.
    [{"path": "meta.kp_contributed_by", "select": "name email"}]. include_attachments
    adds an `attachments` list per doc. Use after a search returns ids when you need
    full document bodies for synthesis. Each document carries a `source_url` to cite.
    Returns {"documents": [...], "found": int, "missing": [...ids]}.
    """
    try:
        configs = build_configs(
            content_types=[content_type] if content_type else None,
            profile_types=[profile_type] if profile_type else None,
            find_query={"_id": {"$in": list(document_ids)}},
            projection=projection,
            limit=len(document_ids) or 1, count=False,
            extra={"population": populate} if populate else None,
        )
        result = await _client.get_data(configs)
    except KmsError as exc:
        _raise_readable(exc)
    docs = result.get("data") or []
    for doc in docs:
        _annotate(doc, content_type, include_attachments)
    returned = {d.get("_id") for d in docs}
    missing = [i for i in document_ids if i not in returned]
    return {"documents": docs, "found": len(docs), "missing": missing}


@mcp.tool()
async def collect(
    content_types: list[str] | None = None,
    profile_types: list[str] | None = None,
    search_term: str | None = None,
    tags: dict[str, list[str]] | None = None,
    find_query: dict[str, Any] | None = None,
    sort: dict[str, Any] | None = None,
    projection: dict[str, Any] | None = None,
    max_results: int = 50,
    page_size: int = 25,
    include_attachments: bool = False,
    filters: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Gather up to `max_results` matching documents in ONE call — the server
    paginates for you, so you don't manage `skip`.

    Use for "a bunch of…" or "a representative sample" requests. Capped at 200 to
    protect context size (the response notes if it truncated). Provide exactly one of
    content_types / profile_types. Filter by tag with `tags`, e.g.
    tags={"states": ["East Java"]} (see search_knowledge). include_attachments adds an
    `attachments` list per doc; every doc carries a `source_url` to cite. Returns
    {"data": [...], "count": <total>, "pages_fetched": int, "truncated": bool}.
    """
    try:
        return await _collect(
            content_types=content_types, profile_types=profile_types,
            search_term=search_term, filters=filters, find_query=find_query,
            tags=tags, sort=sort, projection=projection,
            max_results=max_results, page_size=page_size,
            include_attachments=include_attachments,
        )
    except KmsError as exc:
        _raise_readable(exc)


@mcp.tool()
async def document_attachments(
    document_id: str,
    content_type: str | None = None,
    profile_type: str | None = None,
    kinds: list[str] | None = None,
) -> dict[str, Any]:
    """Get the attachments (PDFs, images, videos, external links) of one document.

    Pulls the file/link references out of the document — each as
    {kind: "pdf"|"image"|"video"|"file"|"link", filename, url, content_type, size}.
    PDFs come first. `kinds` filters (e.g. ["pdf"] for just PDFs). The urls are direct
    and openable; surface them to the user as clickable links. Provide the type the
    document belongs to (one of content_type / profile_type).
    Returns {"document_id", "found", "source_url", "attachments": [...], "count": int}.
    """
    try:
        result = await _client.get_data(
            build_configs(
                content_types=[content_type] if content_type else None,
                profile_types=[profile_type] if profile_type else None,
                find_query={"_id": document_id}, limit=1, count=False,
            )
        )
    except KmsError as exc:
        _raise_readable(exc)
    doc = (result.get("data") or [None])[0]
    if not doc:
        return {"document_id": document_id, "found": False, "attachments": [], "count": 0}
    attachments = extract_doc_attachments(doc, kinds=kinds)
    return {
        "document_id": document_id, "found": True,
        "source_url": document_citation(doc, content_type, _settings.web_url),
        "attachments": attachments, "count": len(attachments),
    }


# --------------------------------------------------------------------------- #
# Friction-reducers & composite (group B)
# --------------------------------------------------------------------------- #
@mcp.tool()
async def search_by_tag_name(
    content_types: list[str],
    tag_type: str,
    tag_name: str,
    search_term: str | None = None,
    sort: dict[str, Any] | None = None,
    limit: int = 10,
    skip: int = 0,
) -> dict[str, Any]:
    """Search content filtered by a single tag NAME in one step.

    e.g. tag_type="conditionAreas", tag_name="Antenatal Care (ANC)". Builds the tag
    findQuery for you — equivalent to search_knowledge with tags={tag_type:[tag_name]}.
    For multiple tags/collections at once, use search_knowledge's `tags` param directly.
    Returns the search result plus "resolved_tag": {tag_type, name, value?, source}.
    """
    tag = _resolve_tag(tag_type, tag_name)
    try:
        configs = build_configs(
            content_types=content_types, search_term=search_term,
            find_query=tag_query({tag_type: [tag_name]}, _schema()),
            sort=sort, limit=limit, skip=skip,
        )
        result = await _client.get_data(configs)
    except KmsError as exc:
        _raise_readable(exc)
    result = dict(result)
    result["resolved_tag"] = tag
    return result


@mcp.tool()
async def related_documents(
    document_id: str,
    content_type: str,
    by_tag_type: str | None = None,
    limit: int = 5,
) -> dict[str, Any]:
    """Find documents related to a given one by shared tags.

    Reads the source document's tags, then searches the same content_type for other
    documents sharing those tag ids via findQuery (excluding the source). `by_tag_type`
    limits which tag collection defines "related" (default: every collection on the
    document — a match must share a tag in EACH). Each related doc carries a `source_url`
    to cite. Returns {"document_id", "found", "filtered_on": {tagType: [ids]}, "related": [...]}.
    """
    try:
        src_res = await _client.get_data(
            build_configs(
                content_types=[content_type],
                find_query={"_id": document_id}, limit=1, count=False,
            )
        )
        src = (src_res.get("data") or [None])[0]
        if not src:
            return {"document_id": document_id, "found": False, "related": []}

        tag_ids = extract_doc_tag_ids(src, by_tag_type)
        find_query: dict[str, Any] = {"_id": {"$ne": document_id}}
        for tt, ids in tag_ids.items():
            if ids:
                find_query[f"tags.{tt}.data._id"] = {"$in": ids}
        if len(find_query) == 1:  # only the _id exclusion -> nothing to match on
            return {
                "document_id": document_id, "found": True, "filtered_on": {},
                "related": [], "note": "source document has no extractable tags to match on",
            }

        rel_res = await _client.get_data(
            build_configs(
                content_types=[content_type], find_query=find_query,
                limit=limit, count=False,
            )
        )
    except KmsError as exc:
        _raise_readable(exc)
    related = rel_res.get("data") or []
    for doc in related:
        _annotate(doc, content_type)
    return {
        "document_id": document_id, "found": True,
        "filtered_on": tag_ids, "related": related,
    }


@mcp.tool()
async def compare_regions(
    region_a: str,
    region_b: str,
    content_types: list[str] | None = None,
    tag_type: str = "states",
    period: dict[str, Any] | None = None,
    sample_size: int = 20,
    date_field: str = "kp_date_created",
) -> dict[str, Any]:
    """Pull comparable samples of content for two regions so you can cross-synthesize them.

    Filters each region by `tag_type` (default "states") via tag findQuery, plus an
    optional date window, and collects up to `sample_size` documents per region.
    `period` is an optional {"start": ISO8601, "end": ISO8601} window on `date_field`
    (default "kp_date_created"; note this data has no "createdAt"). The server
    guarantees symmetric, complete retrieval; YOU do the synthesis — cite _id + title,
    and only cite ids present in the results. Returns
    {"region_a": {region, resolved_tag, count, documents}, "region_b": {...},
     "shared_tag_type", "content_types"}.
    """
    content_types = content_types or ["reports"]
    period = period or {}
    try:
        out: dict[str, Any] = {"shared_tag_type": tag_type, "content_types": content_types}
        for key, region in (("region_a", region_a), ("region_b", region_b)):
            tag = _resolve_tag(tag_type, region)
            find_query = tag_query({tag_type: [region]}, _schema())
            if period.get("start") or period.get("end"):
                find_query = merge_find_query(
                    find_query, date_query(date_field, period.get("start"), period.get("end"))
                )
            collected = await _collect(
                content_types=content_types, find_query=find_query,
                max_results=sample_size, page_size=min(int(sample_size), 25),
            )
            out[key] = {
                "region": region, "resolved_tag": tag,
                "count": collected.get("count"), "documents": collected.get("data"),
            }
        return out
    except KmsError as exc:
        _raise_readable(exc)


# --------------------------------------------------------------------------- #
# Raw escape hatch
# --------------------------------------------------------------------------- #
@mcp.tool()
async def query_getdata(configs: dict[str, Any]) -> dict[str, Any]:
    """Advanced: run a raw getData `configs` object (still validated + correctly encoded).

    Use this for capabilities search_knowledge doesn't expose directly, such as:
      - population: [{"path": "meta.kp_contributed_by", "select": "name email"}]  (joins)
      - facet: [{"field": "conditionAreas", "tagType": "conditionAreas"}]  (counts per group)
      - useAggregation: {"groupByWithLookup": true}
      - lookupConfig, taggedResourcesCount, ksConfig, etc.

    `configs` must still contain exactly one of contentTypes / profileTypes. Tag filters
    go in findQuery, e.g. {"tags.country.data.tagId": {"$in": ["indonesia"]}}.
    Example: {"contentTypes": ["reports"], "limit": 10,
              "population": [{"path": "meta.kp_contributed_by", "select": "name"}]}

    Returns the raw API response: {"data": [...], "count"?: int, "skip"?: int}.
    """
    try:
        return await _client.get_data(configs)
    except KmsError as exc:
        _raise_readable(exc)


# --------------------------------------------------------------------------- #
# Content creation (conditionally registered for authenticated HTTP only)
# --------------------------------------------------------------------------- #
def _require_create_actor() -> CreateActor:
    """Resolve the initiating Google identity from the current MCP auth context.

    Under stdio with ``KMS_CREATE_LOCAL_ACTOR`` set (local staging/dev testing), the
    configured email is the actor; there is no OAuth session to read it from.
    """
    if _auth is None and _settings.create_local_actor and _settings.transport == "stdio":
        return CreateActor(subject="local", email=_settings.create_local_actor)
    if _auth is None:
        raise ValueError("Content creation is unavailable because OAuth is not configured")
    access_token = get_access_token()
    if access_token is None:
        raise ValueError("Content creation requires an authenticated MCP access token")
    subject = access_token.subject
    if not subject:
        raise ValueError("Content creation requires an authenticated Google subject")
    identity = _auth.provider.identity_for_subject(subject)
    if identity is None or not identity.email:
        raise ValueError("The authenticated Google identity is unavailable; sign in again")
    return CreateActor(subject=subject, email=identity.email)


_RECONNECT_HINT = (
    "Reconnect the Dots KMS connector (disconnect and connect again in your Claude "
    "settings) and enter your DOTS password when asked."
)


def _user_write_token(actor: CreateActor) -> str | None:
    """The actor's own DOTS token for a write, when per-user DOTS sign-in is on.

    Returns None when it is off (writes use the shared token, as before). When it is
    on, a write without a connected DOTS account is refused rather than falling back
    to the shared token, so nothing is ever written under someone else's name.
    """
    if _dots_accounts is None:
        return None
    link = _dots_accounts.store.get(actor.subject, actor.email)
    if link is None:
        raise ValueError(
            f"Your DOTS account ({actor.email}) is not connected, so you can search and "
            f"read but not create or edit. {_RECONNECT_HINT}"
        )
    return link.token


def _written_as(actor: CreateActor) -> dict[str, Any]:
    """Whose DOTS account a write by this actor uses, stated for the model and user."""
    if _dots_accounts is None:
        return {
            "dots_account": "shared service account",
            "contributor_recorded_by_dots": "the shared service account",
            "note": (
                "This connector writes with one shared DOTS account; DOTS records it as the "
                f"contributor. {actor.email} is kept in the connector's audit log."
            ),
        }
    link = _dots_accounts.store.get(actor.subject, actor.email)
    if link is None:
        return {
            "dots_account": None,
            "contributor_recorded_by_dots": None,
            "note": (
                f"{actor.email} has not connected their DOTS account, so writing will be "
                f"refused. {_RECONNECT_HINT}"
            ),
        }
    return {
        "dots_account": link.email,
        "contributor_recorded_by_dots": link.email,
        "note": (
            f"The write is made with {link.email}'s own DOTS account: DOTS records them as "
            "the contributor (meta.kp_contributed_by) and applies their role's permissions."
        ),
    }


@contextlib.contextmanager
def _writing_as(actor: CreateActor, token: str | None) -> Iterator[None]:
    """Send the enclosed write with the actor's token; forget it if DOTS rejects it."""
    try:
        with using_write_token(token):
            yield
    except KmsAuthError as exc:
        if token is not None and _dots_accounts is not None and "token" in str(
            getattr(exc, "detail", "") or exc
        ).lower():
            _dots_accounts.store.drop(actor.subject)
            raise ValueError(
                f"DOTS no longer accepts your sign-in (it may have expired or your password "
                f"changed). {_RECONNECT_HINT}"
            ) from exc
        raise


def _require_create_content_type(content_type: str) -> None:
    if not _settings.create_allows(content_type):
        raise ValueError(f"{content_type} is not enabled for content creation")


def _issue_dict(issue: ValidationIssue) -> dict[str, str]:
    return {"path": issue.path, "code": issue.code, "message": issue.message}


_MODEL_RETRYABLE_CREATE_CODES = {
    "field_hidden",
    "invalid_media",
    "invalid_tag",
    "tag_display_mismatch",
    "tag_id_mismatch",
    "invalid_choice_shape",
    "invalid_date",
    "invalid_date_range",
    "invalid_lexical_root",
    "invalid_link",
    "invalid_number",
    "invalid_rich_text",
    "invalid_text",
    "invalid_url",
    "not_writable",
    "reversed_date_range",
    "rich_text_mismatch",
    "tag_collection_mismatch",
    "unknown_path",
}
_TECH_CONFIGURATION_CREATE_CODES = {
    "choice_options_unconfigured",
    "invalid_tag_schema",
    "schema_incomplete",
    "unknown_content_type",
    "unsupported_component",
}


def _creation_support(
    content_type: str, issues: list[ValidationIssue]
) -> dict[str, Any]:
    fields = sorted({issue.path for issue in issues if issue.path != "content_type"})
    version = _create_registry.version if _create_registry is not None else "unavailable"
    return {
        "code": "KMS_CREATE_CONFIGURATION_REQUIRED",
        "content_type": content_type,
        "schema_version": version,
        "fields": fields,
        "issues": sorted({issue.code for issue in issues}),
        "details": [_issue_dict(issue) for issue in issues],
        "action": (
            "Ask the DOTS MCP technical team to complete the creation registry "
            "for this content type and restart the connector."
        ),
    }


def _preview_resolution(
    content_type: str, validation: ValidationResult
) -> dict[str, Any]:
    if not validation.valid:
        configuration_errors = [
            issue
            for issue in validation.errors
            if issue.code in _TECH_CONFIGURATION_CREATE_CODES
        ]
        if configuration_errors:
            return {
                "status": "needs_tech_configuration",
                "model_retry_allowed": False,
                "max_model_retries": 0,
                "action": (
                    "Do not retry. Share the support details with the DOTS MCP "
                    "technical team."
                ),
                "support": _creation_support(content_type, configuration_errors),
            }
        if validation.errors and all(
            issue.code in _MODEL_RETRYABLE_CREATE_CODES
            for issue in validation.errors
        ):
            return {
                "status": "model_retryable",
                "model_retry_allowed": True,
                "max_model_retries": 1,
                "action": "Correct the listed payload formats and retry preview once.",
                "support": None,
            }
        return {
            "status": "needs_user_input",
            "model_retry_allowed": False,
            "max_model_retries": 0,
            "action": (
                "Ask the user for missing or ambiguous information; do not invent "
                "values."
            ),
            "support": None,
        }

    if validation.commit_ready:
        return {
            "status": "ready",
            "model_retry_allowed": False,
            "max_model_retries": 0,
            "action": "Preview is valid. Ask for explicit confirmation before publishing.",
            "support": None,
        }

    configuration_warnings = [
        issue
        for issue in validation.warnings
        if issue.code in _TECH_CONFIGURATION_CREATE_CODES
    ]
    return {
        "status": "preview_only",
        "model_retry_allowed": False,
        "max_model_retries": 0,
        "action": (
            "Preview is valid, but publishing is disabled until the technical team "
            "completes the creation configuration."
        ),
        "support": _creation_support(content_type, configuration_warnings),
    }


def _creation_title(document: dict[str, Any]) -> str:
    main = document.get("main")
    title = main.get("title") if isinstance(main, dict) else None
    return title if isinstance(title, str) else ""


def _validation_error(issues: tuple[ValidationIssue, ...]) -> str:
    details = "; ".join(
        f"{issue.path} [{issue.code}]: {issue.message}" for issue in issues
    )
    return f"Content creation validation failed: {details}"


async def preview_content_creation(
    content_type: str, document: dict[str, Any]
) -> dict[str, Any]:
    """Validate a candidate before using the immediate-publication create tool.

    Call get_creation_template(content_type) first to see the fields, their shapes,
    which are required, the legal choice values and which fields only apply for some
    choices. Then call this before create_and_publish_content. Preview never creates
    content, but the corresponding create operation publishes immediately.

    document is {"main": {...}, "tags": {...}} keyed by the template's field paths:
    main.title is always required. Shapes: text/URL = string; number = number; date =
    ISO 8601 string ("2026-08-11T18:00:00.000Z"); date range = [start, end]; single
    choice = {"value": "<option value>"}; multiple choice = [{"value": ...}, ...] (the
    display label is filled in for you); rich text = {"isLexical": true, "allText",
    "editorState": {"root": {...}}} (allText must equal the editor text); tag field =
    {"collectionId": "<tagType>", "data": [{"_id", "display", "tagId"}]} for EXISTING
    tags (look them up with resolve_tag); link embed = {"url": "https://..."}; image/PDF
    = a list of fileData objects returned by upload_media_from_urls, unchanged.

    The same tool creates TAGS: pass a tag type (subject, stakeholder, facility,
    districts, ...) as content_type; preview reports tag_exists when a published tag
    with that title is already there, so reuse it rather than duplicating it.

    Only registry-approved paths are accepted: system metadata such as
    meta.kp_contributed_by cannot be overridden. The returned actor is the initiating
    Google user; `written_as` says whose DOTS account the write would use and so who
    DOTS records as the contributor. Report that to the user as given; do not assume a
    shared service account. Follow the returned resolution exactly: retry once only when
    model_retry_allowed is true; ask the user for needs_user_input; for
    needs_tech_configuration, do not retry and share the support block verbatim. Never
    invent missing facts, tags, or choice values.
    """
    _require_create_content_type(content_type)
    actor = _require_create_actor()
    if _create_registry is None:
        raise ValueError("Content creation registry is unavailable")
    try:
        validation = await validate_create_document(
            content_type,
            document,
            _create_registry,
            _client,
            require_commit_ready=False,
        )
    except KmsError as exc:
        _raise_readable(exc)
    return {
        "valid": validation.valid,
        "commit_ready": validation.commit_ready,
        "document": validation.document,
        "errors": [_issue_dict(issue) for issue in validation.errors],
        "warnings": [_issue_dict(issue) for issue in validation.warnings],
        "actor": {"email": actor.email},
        "written_as": _written_as(actor),
        "publishes_immediately": True,
        "publication_warning": (
            "Creating this content publishes it immediately; preview does not create it."
        ),
        "resolution": _preview_resolution(content_type, validation),
    }


async def create_and_publish_content(
    content_type: str,
    document: dict[str, Any],
    confirm_publish: bool = False,
) -> dict[str, Any]:
    """Validate, create, and immediately publish one DOTS document.

    Run preview_content_creation first, then pass confirm_publish=True only after the
    user confirms immediate publication. The candidate is revalidated on every call.
    System metadata, including meta.kp_contributed_by, cannot be overridden; only
    existing tags may be referenced; attach files by passing fileData objects from
    upload_media_from_urls. Works for content records and tag types alike. The initiating
    actor is resolved only from MCP Google OAuth; `written_as` says whose DOTS account
    made the write (with per-user DOTS sign-in, the person's own, so DOTS records them as
    the contributor). A failed or timed-out create must not be retried
    automatically because the original request may have succeeded.
    """
    _require_create_content_type(content_type)
    if not confirm_publish:
        raise ValueError(
            "Immediate publication requires confirm_publish=True after a successful preview"
        )
    actor = _require_create_actor()
    user_token = _user_write_token(actor)
    if _create_registry is None:
        raise ValueError("Content creation registry is unavailable")

    audit_document = document
    try:
        validation = await validate_create_document(
            content_type,
            document,
            _create_registry,
            _client,
            require_commit_ready=True,
        )
        audit_document = validation.document
        if not validation.valid:
            error = _validation_error(validation.errors)
            emit_create_audit(
                actor=actor,
                content_type=content_type,
                title=_creation_title(audit_document),
                document=audit_document,
                outcome="failure",
                content_id=None,
                error=error,
                status_code=None,
            )
            raise ValueError(error)

        with _writing_as(actor, user_token):
            result = await _client.create_and_publish(content_type, validation.document)
    except KmsError as exc:
        emit_create_audit(
            actor=actor,
            content_type=content_type,
            title=_creation_title(audit_document),
            document=audit_document,
            outcome="failure",
            content_id=None,
            error=getattr(exc, "detail", None) or str(exc),
            status_code=getattr(exc, "status_code", None),
        )
        _raise_readable(exc)

    content = result["content"]
    _annotate(content, content_type)
    content_id = content.get("_id")
    emit_create_audit(
        actor=actor,
        content_type=content_type,
        title=_creation_title(validation.document),
        document=validation.document,
        outcome="success",
        content_id=content_id if isinstance(content_id, str) else None,
        error=None,
        status_code=200,
    )
    return {
        **result,
        "actor": {"email": actor.email},
        "written_as": _written_as(actor),
        "publishes_immediately": True,
    }


def _require_registry():
    if _create_registry is None:
        raise ValueError("Content creation registry is unavailable")
    return _create_registry


def _field_contract(rule: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "component": rule.component,
        "required": rule.required,
        "writable": rule.writable,
    }
    if rule.options:
        entry["options"] = [
            {"value": value, "display": display.strip()} for value, display in rule.options
        ]
    if rule.collection_id:
        entry["tag_type"] = rule.collection_id
        entry["cardinality"] = rule.cardinality
        entry["item_shape"] = (
            {"_id": "<user _id>", "display": "<person's name>"}
            if rule.collection_id == "nooraUsers"
            else {"_id": "<tag _id>", "display": "<tag title>", "tagId": "<tag slug>"}
        )
    if rule.show_when is not None:
        entry["only_when"] = {
            "field": rule.show_when.path,
            "is_one_of": list(rule.show_when.any_of),
        }
    return entry


async def get_creation_template(content_type: str | None = None) -> dict[str, Any]:
    """Describe what can be created and exactly which fields a type takes.

    With no content_type: lists every type you may create here, as kind "content"
    (reports, routineVisits, successStory, ...) or kind "tag" (subject, facility,
    districts, ...). With a content_type: returns every field path with its component,
    whether it is required, legal choice options, the tag type a tag field points at,
    and "only_when" for fields that apply (and are only then required) when another
    choice field holds one of the listed values. Leave out fields whose only_when is
    not met. Use this before preview_content_creation; never guess field paths.
    """
    registry = _require_registry()
    if content_type is None:
        return {
            "schema_version": registry.version,
            "content_types": [
                {
                    "content_type": ct,
                    "kind": schema.kind,
                    "fields": len(schema.fields),
                    "ready": schema.commit_ready,
                }
                for ct, schema in sorted(registry.content_types.items())
                if _settings.create_allows(ct)
            ],
        }
    _require_create_content_type(content_type)
    schema = registry.content_types.get(content_type)
    if schema is None:
        raise ValueError(f"No creation schema is configured for {content_type}")
    return {
        "content_type": content_type,
        "kind": schema.kind,
        "schema_version": registry.version,
        "ready": schema.commit_ready,
        "missing_contract": list(schema.missing_contract),
        "fields": {path: _field_contract(rule) for path, rule in schema.fields.items()},
        "server_sets": [
            "kp_published_status",
            "kp_date_published",
            "kp_date_created",
            "meta.kp_contributed_by",
            "meta.kp_content_type",
        ],
    }


def _update_resolution(validation: ValidationResult) -> dict[str, Any]:
    if validation.valid and not validation.commit_ready:
        return {
            "status": "preview_only",
            "action": (
                "Preview is valid, but updating is disabled until the technical team "
                "completes the creation configuration for this type."
            ),
        }
    if validation.valid:
        return {
            "status": "ready",
            "action": "Preview is valid. Ask for explicit confirmation before updating.",
        }
    if all(issue.code in _MODEL_RETRYABLE_CREATE_CODES for issue in validation.errors):
        return {
            "status": "model_retryable",
            "action": "Correct the listed payload formats and retry preview once.",
        }
    return {
        "status": "needs_user_input",
        "action": "Ask the user for missing or ambiguous information; do not invent values.",
    }


async def preview_content_update(
    content_type: str, content_id: str, set_fields: dict[str, Any]
) -> dict[str, Any]:
    """Validate a partial update to a PUBLISHED document without changing anything.

    set_fields maps full dot paths to new values, e.g. {"main.title": "New title",
    "tags.facility": {"collectionId": "facility", "data": [...]}}. Values use the same
    shapes as preview_content_creation. A tag field or rich-text field is replaced as a
    whole (send the complete list / complete text). null clears an optional field;
    required fields cannot be cleared. The document must exist and be published.
    Call update_published_content with confirm_update=True only after the user agrees.
    """
    _require_create_content_type(content_type)
    actor = _require_create_actor()
    registry = _require_registry()
    try:
        validation = await validate_update(
            content_type, content_id, set_fields, registry, _client
        )
    except KmsError as exc:
        _raise_readable(exc)
    return {
        "valid": validation.valid,
        "commit_ready": validation.commit_ready,
        "body": validation.document,
        "errors": [_issue_dict(issue) for issue in validation.errors],
        "warnings": [_issue_dict(issue) for issue in validation.warnings],
        "actor": {"email": actor.email},
        "written_as": _written_as(actor),
        "resolution": _update_resolution(validation),
    }


async def update_published_content(
    content_type: str,
    content_id: str,
    set_fields: dict[str, Any],
    confirm_update: bool = False,
) -> dict[str, Any]:
    """Apply a partial update to a published document in place (quickUpdateContent).

    Run preview_content_update first and pass confirm_update=True only after the user
    confirms. Only the named fields change and the document stays published. The
    writing DOTS account (see `written_as`) can update documents it created; editing
    someone else's needs MODERATE permission on the type (the API answers "not authorized" otherwise).
    A failed or timed-out update must not be retried automatically.
    """
    _require_create_content_type(content_type)
    if not confirm_update:
        raise ValueError("Updating requires confirm_update=True after a successful preview")
    actor = _require_create_actor()
    user_token = _user_write_token(actor)
    registry = _require_registry()
    body: dict[str, Any] = {"$set": set_fields}
    title = ""
    try:
        validation = await validate_update(
            content_type, content_id, set_fields, registry, _client,
            require_commit_ready=True,
        )
        body = validation.document
        new_title = body["$set"].get("main.title") if isinstance(body.get("$set"), dict) else None
        title = new_title if isinstance(new_title, str) else ""
        if not validation.valid:
            error = _validation_error(validation.errors)
            emit_create_audit(
                actor=actor, content_type=content_type, title=title, document=body,
                outcome="failure", content_id=content_id, error=error,
                status_code=None, event="content_update",
            )
            raise ValueError(error)
        with _writing_as(actor, user_token):
            result = await _client.quick_update(content_type, content_id, body)
    except KmsError as exc:
        emit_create_audit(
            actor=actor, content_type=content_type, title=title, document=body,
            outcome="failure", content_id=content_id,
            error=getattr(exc, "detail", None) or str(exc),
            status_code=getattr(exc, "status_code", None), event="content_update",
        )
        _raise_readable(exc)
    content = result["content"]
    _annotate(content, content_type)
    emit_create_audit(
        actor=actor, content_type=content_type, title=title, document=body,
        outcome="success", content_id=content_id, error=None, status_code=200,
        event="content_update",
    )
    return {**result, "actor": {"email": actor.email}, "written_as": _written_as(actor)}


MEDIA_TYPES = {
    "image": "images",
    "pdf": "pdfs",
    "audio": "audio",
    "video": "videos",
    "files": "files",
    "resources": "resources",
}
MAX_MEDIA_URLS = 10


async def upload_media_from_urls(
    urls: list[str], media_type: str, folder_name: str | None = None
) -> dict[str, Any]:
    """Upload files by URL so they can be attached to a document.

    The platform downloads each URL itself, so every URL must be publicly reachable
    without login (a Google Drive link must be a direct-download link). media_type
    decides the accepted formats and should match the field you will fill: "image"
    (jpeg/png/jpg/webp) for ImageInput, "pdf" for PDFInput; also "audio", "video",
    "files" (pdf/csv) or "resources". Returns file_data: put that list, unchanged, as the
    field's value (e.g. main.uploadPdf) in preview_content_creation. Never hand-write or
    trim these objects. Uploaded files are publicly served, so never upload anything
    private. For photos or files on the user's own device (including ones attached to
    this chat, which you cannot forward), use create_upload_link instead.
    """
    actor = _require_create_actor()
    user_token = _user_write_token(actor)
    if media_type not in MEDIA_TYPES:
        raise ValueError(f"media_type must be one of {', '.join(MEDIA_TYPES)}")
    if not isinstance(urls, list) or not urls:
        raise ValueError("Pass at least one URL")
    if len(urls) > MAX_MEDIA_URLS:
        raise ValueError(f"Upload at most {MAX_MEDIA_URLS} URLs per call")
    bad = [u for u in urls if not (isinstance(u, str) and u.startswith(("http://", "https://")))]
    if bad:
        raise ValueError(f"Not an http(s) URL: {bad[0]!r}")
    configs = {"folderName": folder_name or MEDIA_TYPES[media_type], "mediaType": media_type}
    try:
        with _writing_as(actor, user_token):
            results = await _client.upload_media(configs, urls)
    except KmsError as exc:
        _raise_readable(exc)
    file_data = [r["fileData"] for r in results if r.get("status") == "success" and isinstance(r.get("fileData"), dict)]
    failures = [
        {"url": url, "message": r.get("message"), "file_name": r.get("fileName")}
        for url, r in zip(urls, results)
        if r.get("status") != "success"
    ]
    return {
        "file_data": file_data,
        "failures": failures,
        "usage": "Use file_data unchanged as the value of an ImageInput/PDFInput field.",
    }


_upload_links = UploadLinkStore()
UPLOAD_PATH = "/upload/{link_id}"


async def create_upload_link(
    media_type: str, purpose: str | None = None, folder_name: str | None = None
) -> dict[str, Any]:
    """Give the user a one-time link to upload photos or files from their own device.

    Use this whenever the files are on the user's phone or computer, or the user
    attached them to this chat: you cannot pass chat attachments to a tool, so do not
    try to rebuild or re-encode them. (For files already at a public URL, use
    upload_media_from_urls.) media_type decides what the page accepts and should match
    the field you will fill: "image" (jpeg/png/webp) for ImageInput, "pdf" for PDFInput;
    also "audio", "video", "files" (pdf/csv) or "resources". purpose is a short line
    shown on the page, e.g. "Photos for the 24 March Bengaluru routine visit".

    Show upload_url to the user as a clickable link and ask them to upload, then say
    "done". Then call get_uploaded_files(upload_id) and put its file_data, unchanged,
    into the file field. Files go up with the user's own DOTS account, are publicly
    served, and the link works once and expires in 30 minutes. Up to 10 files, 25 MB
    each.
    """
    actor = _require_create_actor()
    _user_write_token(actor)  # refuse now, not after they pick files
    if not _settings.is_http:
        raise ValueError(
            "Upload links need the remote connector; here, use upload_media_from_urls"
        )
    if media_type not in MEDIA_TYPES:
        raise ValueError(f"media_type must be one of {', '.join(MEDIA_TYPES)}")
    link = _upload_links.create(
        subject=actor.subject, email=actor.email, media_type=media_type,
        folder=folder_name or MEDIA_TYPES[media_type],
        purpose=(purpose or "").strip()[:200],
    )
    return {
        "upload_id": link.id,
        "upload_url": _public_url(_settings) + UPLOAD_PATH.format(link_id=link.id),
        "media_type": media_type,
        "expires_in_minutes": 30,
        "max_files": MAX_FILES,
        "instructions": (
            "Show upload_url to the user as a clickable link. When they say they have "
            "uploaded, call get_uploaded_files with upload_id."
        ),
    }


async def get_uploaded_files(upload_id: str) -> dict[str, Any]:
    """Collect what the user uploaded through a create_upload_link link.

    status "uploaded": file_data is the list to put, unchanged, into an
    ImageInput/PDFInput field (failures lists files DOTS rejected, e.g. wrong format).
    "waiting": nothing uploaded yet; ask the user to finish, then call again.
    "expired": the link timed out unused; offer a new one.
    """
    actor = _require_create_actor()
    link = _upload_links.get(upload_id)
    if link is None or link.subject != actor.subject:
        raise ValueError("Unknown upload link; create a new one with create_upload_link")
    if link.used:
        return {
            "status": "uploaded",
            "file_data": link.file_data,
            "failures": link.failures,
            "usage": "Use file_data unchanged as the value of an ImageInput/PDFInput field.",
        }
    return {"status": "expired" if link.expired else "waiting", "file_data": [],
            "failures": link.failures}


async def _receive_upload(link, request: Any) -> str | None:
    """Store the files from an upload page post. Returns an error to show, or None."""
    from starlette.datastructures import UploadFile
    from starlette.formparsers import MultiPartException

    length = request.headers.get("content-length")
    if not length or not length.isdigit() or int(length) > MAX_REQUEST_BYTES:
        return f"Too much at once: up to {MAX_FILES} files of {MAX_FILE_BYTES // 2**20} MB each."
    try:
        form = await request.form(max_files=MAX_FILES, max_fields=5)
    except MultiPartException as exc:
        return f"Could not read the upload ({exc}). Try fewer files."
    try:
        uploads = [f for f in form.getlist("files") if isinstance(f, UploadFile) and f.filename]
        if not uploads:
            return "Choose at least one file."
        files: list[tuple[str, bytes, str]] = []
        for index, upload in enumerate(uploads):
            content = await upload.read(MAX_FILE_BYTES + 1)
            name = safe_filename(upload.filename, index)
            if len(content) > MAX_FILE_BYTES:
                return f"{name} is larger than {MAX_FILE_BYTES // 2**20} MB."
            if not content:
                # DOTS answers an empty file with an HTTP 500, so catch it here.
                return f"{name} is empty."
            files.append((name, content, upload.content_type or "application/octet-stream"))
    finally:
        await form.close()

    actor = CreateActor(subject=link.subject, email=link.email)
    try:
        token = _user_write_token(actor)
        configs = {"folderName": link.folder, "mediaType": link.media_type}
        with _writing_as(actor, token):
            results = await _client.upload_media_files(configs, files)
    except ValueError as exc:
        return str(exc)
    except KmsError as exc:
        return getattr(exc, "detail", None) or str(exc)
    link.file_data = [r["fileData"] for r in results
                      if r.get("status") == "success" and isinstance(r.get("fileData"), dict)]
    link.failures = [{"file_name": r.get("fileName") or name, "message": r.get("message")}
                     for (name, _, _), r in zip(files, results) if r.get("status") != "success"]
    emit_create_audit(
        actor=actor, content_type=f"media:{link.media_type}",
        title=f"{len(link.file_data)} file(s) uploaded", document={"files": [n for n, _, _ in files]},
        outcome="success" if link.file_data else "failure", content_id=None,
        error=None if link.file_data else "every file was rejected", status_code=200,
        event="media_upload",
    )
    if not link.file_data:
        reasons = "; ".join(f"{f['file_name']}: {f['message']}" for f in link.failures)
        return f"None of the files were accepted ({reasons})."
    link.used = True
    return None


async def _upload_page(request: Any):
    """GET shows the file picker for a live link; POST uploads the chosen files."""
    from starlette.responses import HTMLResponse

    link = _upload_links.get(request.path_params.get("link_id", ""))
    if link is None:
        return HTMLResponse(render_upload_message("This upload link is not valid."),
                            status_code=404, headers=PAGE_HEADERS)
    if link.used:
        return HTMLResponse(render_upload_done(link), headers=PAGE_HEADERS)
    if link.expired:
        return HTMLResponse(render_upload_message(
            "This upload link has expired. Ask Claude for a new one."),
            status_code=410, headers=PAGE_HEADERS)
    action = UPLOAD_PATH.format(link_id=link.id)
    if request.method == "GET":
        return HTMLResponse(render_upload_form(link, action), headers=PAGE_HEADERS)
    error = await _receive_upload(link, request)
    if error:
        return HTMLResponse(render_upload_form(link, action, error),
                            status_code=400, headers=PAGE_HEADERS)
    return HTMLResponse(render_upload_done(link), headers=PAGE_HEADERS)


if _settings.create_enabled and _settings.is_http:
    mcp.custom_route(UPLOAD_PATH, methods=["GET", "POST"])(_upload_page)


if _settings.create_enabled:
    _settings.validate_create_runtime(oauth_configured=_auth is not None)
    mcp.tool(
        annotations=ToolAnnotations(
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=True,
        )
    )(preview_content_creation)
    mcp.tool(
        annotations=ToolAnnotations(
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=False,
            openWorldHint=True,
        )
    )(create_and_publish_content)
    _read_only = ToolAnnotations(
        readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True
    )
    _write = ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True
    )
    mcp.tool(annotations=_read_only)(get_creation_template)
    mcp.tool(annotations=_read_only)(preview_content_update)
    mcp.tool(
        annotations=ToolAnnotations(
            readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=True
        )
    )(update_published_content)
    mcp.tool(annotations=_write)(upload_media_from_urls)
    if _settings.is_http:
        mcp.tool(annotations=_write)(create_upload_link)
        mcp.tool(annotations=_read_only)(get_uploaded_files)


# --------------------------------------------------------------------------- #
# Prompts (group C): user-triggered recipes — appear as slash commands.
# In Claude Code: /mcp__dots-kms__<name>. The model does not auto-invoke these;
# the user runs them, and the returned text steers the model through the tools.
# --------------------------------------------------------------------------- #
@mcp.prompt()
def kms_compare(region_a: str, region_b: str, period: str = "") -> str:
    """Cross-synthesis recipe: compare two regions' content, with citations."""
    window = f" within {period}" if period else ""
    period_arg = f', period covering {period}' if period else ""
    return (
        f"Compare the knowledge base content for {region_a} vs {region_b}{window}.\n\n"
        "Steps:\n"
        f"1. Call compare_regions(region_a=\"{region_a}\", region_b=\"{region_b}\"{period_arg}) "
        "to pull a symmetric sample for each region. (Or manually: collect(content_types=..., "
        "tags={\"states\": [region]}) for each.)\n"
        "2. Read both sets; identify common themes AND notable differences.\n"
        "3. Write a cross-synthesis. Cite every document you reference as a clickable "
        "link using its `source_url` (e.g. [title](source_url)); ONLY cite source_urls "
        "that appear in the tool results — never invent one.\n"
        "4. If either region returned few results, say so explicitly."
    )


@mcp.prompt()
def kms_research(topic: str, content_types: str = "reports") -> str:
    """Guided research recipe: a thorough, cited brief on a topic."""
    return (
        f'Research the topic "{topic}" in the knowledge base '
        f"(content type(s): {content_types}).\n\n"
        "Steps:\n"
        f'1. Run search_knowledge with search_term="{topic}".\n'
        "2. Broaden recall: run 2-3 more searches with synonyms / related terms.\n"
        "3. Use collect (or paginate) to gather a representative sample, not just page one.\n"
        "4. Synthesize a concise brief grouped by sub-theme. Cite each claim with a "
        "clickable link to the document's `source_url` (e.g. [title](source_url)); only "
        "cite source_urls present in tool results.\n"
        "5. Note any gaps or thin areas you found."
    )


@mcp.prompt()
def kms_brief(content_type: str) -> str:
    """Overview/digest recipe for one content type."""
    return (
        f'Produce an overview digest of the "{content_type}" content type.\n\n'
        "Steps:\n"
        f"1. Use count_only to get the total number of {content_type}.\n"
        '2. Use facet_counts (e.g. facets=[{"field": "conditionAreas", "tagType": "conditionAreas"}]) '
        "for a breakdown.\n"
        '3. Use collect with sort={"kp_date_created": -1} to gather the most recent items.\n'
        "4. Summarize: total volume, distribution across categories, and 3-5 recent "
        "highlights — cite each as a clickable link to its `source_url`."
    )


# --------------------------------------------------------------------------- #
# Resources (group C): app/host-loaded context (not model-invoked actions).
# `kms://schema` is static (no params); the two below are TEMPLATED (path params
# map to function args) — they surface via list_resource_templates(), not list_resources().
# --------------------------------------------------------------------------- #
@mcp.resource("kms://schema")
def schema_resource() -> dict[str, Any]:
    """The full discovery schema (content/profile/tag types + cached tag ids)."""
    return _schema()


@mcp.resource("kms://content-type/{content_type}", mime_type="application/json")
async def content_type_resource(content_type: str) -> dict[str, Any]:
    """A content type's schema entry plus a small recent sample, as loadable context."""
    schema = _schema()
    entry = next(
        (c for c in get_content_types(schema) if c.get("id") == content_type),
        {"id": content_type, "note": "not described in kms_schema.json"},
    )
    sample = await _client.get_data(
        build_configs(
            content_types=[content_type], sort={"createdAt": -1},
            projection={"meta.title": 1, "createdAt": 1}, limit=5, count=True,
        )
    )
    return {
        "content_type": entry, "total": sample.get("count"),
        "recent_sample": sample.get("data"),
    }


@mcp.resource("kms://recent/{content_type}", mime_type="application/json")
async def recent_resource(content_type: str) -> dict[str, Any]:
    """The latest items of a content type (sorted by createdAt desc), as context."""
    res = await _client.get_data(
        build_configs(
            content_types=[content_type], sort={"createdAt": -1}, limit=10, count=True,
        )
    )
    return {"content_type": content_type, "total": res.get("count"), "recent": res.get("data")}


def main() -> None:
    """Console entry point: run the server over the configured transport.

    Defaults to stdio (Claude Desktop / local). Set ``KMS_TRANSPORT=streamable-http``
    (plus ``KMS_HOST``/``KMS_PORT``) to serve the remote MCP connector over HTTP.
    """
    transport = _settings.transport
    if _settings.is_http:
        where = f"http://{_settings.host}:{_settings.port}/mcp"
        auth_state = "OAuth ON" if _auth is not None else "NO AUTH"
        pub_state = "published-only" if _settings.published_only else "ALL docs (incl. drafts)"
        print(
            f"[dots-kms-mcp] starting (mock={_settings.mock}) — {transport} on {where} "
            f"[{auth_state}; {pub_state}].",
            file=sys.stderr,
        )
        if _auth is None:
            print(
                "[dots-kms-mcp] WARNING: HTTP transport with NO authentication — the /mcp "
                "endpoint is OPEN. Set GOOGLE_CLIENT_ID/GOOGLE_CLIENT_SECRET (+ KMS_PUBLIC_URL) "
                "to enable the OAuth bridge before exposing real data publicly.",
                file=sys.stderr,
            )
    else:
        print(
            f"[dots-kms-mcp] starting (mock={_settings.mock}) — {transport} transport.",
            file=sys.stderr,
        )
    mcp.run(transport=transport)  # type: ignore[arg-type]


if __name__ == "__main__":
    main()
