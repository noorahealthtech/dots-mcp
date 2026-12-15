"""Async HTTP client for KMS discovery and create-and-publish APIs.

Encapsulates the three things that are easy to get wrong by hand:

1. The **double-stringify**: the request body is a JSON object whose ``configs``
   field is itself the config object run through ``json.dumps`` (a JSON *string*).
2. **Error parsing**: the API signals problems via ``{"errors": [{name, msg}]}``
   (often alongside a 400/401), so a 200 is not the only thing to check.
3. **Create encoding**: create-and-publish sends the document as ordinary JSON and
   never retries a timeout because the first request may have succeeded.
"""

from __future__ import annotations

import json
from typing import Any, Protocol, runtime_checkable

import httpx

from .configs import merge_find_query, validate_configs
from .dots_accounts import current_write_token
from .errors import KmsApiError, KmsAuthError
from .settings import Settings

# The document status field + the value that means "visible". Confirmed against the
# live tenant (e.g. reports: 81/300 published; every content type has published docs).
PUBLISHED_FIELD = "kp_published_status"
PUBLISHED_VALUE = "published"


@runtime_checkable
class KmsClientProtocol(Protocol):
    """Either the real client or the mock satisfies this; tools depend on it."""

    async def get_data(self, configs: dict[str, Any]) -> dict[str, Any]: ...

    async def create_and_publish(
        self, content_type: str, document: dict[str, Any]
    ) -> dict[str, Any]: ...

    async def quick_update(
        self, content_type: str, content_id: str, body: dict[str, Any]
    ) -> dict[str, Any]: ...

    async def upload_media(
        self, configs: dict[str, Any], urls: list[str]
    ) -> list[dict[str, Any]]: ...

    async def upload_media_files(
        self, configs: dict[str, Any], files: list[tuple[str, bytes, str]]
    ) -> list[dict[str, Any]]: ...

    async def get_users(
        self, profile_type: str, ids: list[str]
    ) -> list[dict[str, Any]]: ...


def build_client(settings: Settings) -> KmsClientProtocol:
    """Return a mock or real client based on ``settings.mock``.

    Wrapped in ``PublishedOnlyClient`` when ``settings.published_only`` (default under
    the HTTP transport) so the public connector never surfaces unpublished drafts.
    The mock is imported lazily to keep it out of the hot path for live deployments.
    """
    client: KmsClientProtocol
    if settings.mock:
        from .mock_client import MockKmsClient

        client = MockKmsClient()
    else:
        client = KmsClient(settings)
    if settings.published_only:
        client = PublishedOnlyClient(client)
    return client


class PublishedOnlyClient:
    """Client decorator that restricts CONTENT queries to published documents.

    Merges ``{kp_published_status: "published"}`` into the findQuery of every
    ``contentTypes`` query and leaves ``profileTypes`` queries untouched. The merge is
    a hard AND (via ``merge_find_query``), so it can't be overridden to reveal drafts —
    a query that also asked for drafts collides under ``$and`` and returns nothing.
    Used on the public remote connector, which runs on one shared service token.
    """

    def __init__(
        self,
        inner: KmsClientProtocol,
        field: str = PUBLISHED_FIELD,
        value: str = PUBLISHED_VALUE,
    ) -> None:
        self._inner = inner
        self._field = field
        self._value = value

    async def get_data(self, configs: dict[str, Any]) -> dict[str, Any]:
        if configs.get("contentTypes"):
            merged = merge_find_query(configs.get("findQuery"), {self._field: self._value})
            configs = {**configs, "findQuery": merged}  # copy; never mutate the caller's dict
        return await self._inner.get_data(configs)

    async def create_and_publish(
        self, content_type: str, document: dict[str, Any]
    ) -> dict[str, Any]:
        return await self._inner.create_and_publish(content_type, document)

    async def quick_update(
        self, content_type: str, content_id: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        return await self._inner.quick_update(content_type, content_id, body)

    async def upload_media(
        self, configs: dict[str, Any], urls: list[str]
    ) -> list[dict[str, Any]]:
        return await self._inner.upload_media(configs, urls)

    async def upload_media_files(
        self, configs: dict[str, Any], files: list[tuple[str, bytes, str]]
    ) -> list[dict[str, Any]]:
        return await self._inner.upload_media_files(configs, files)

    async def get_users(
        self, profile_type: str, ids: list[str]
    ) -> list[dict[str, Any]]:
        return await self._inner.get_users(profile_type, ids)


class KmsClient:
    """Real client for getData and create-and-publish operations."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    @property
    def _headers(self) -> dict[str, str]:
        return {
            "x-auth-token": self._settings.token or "",
            "tenant": self._settings.tenant or "",
            "content-type": "application/json",
        }

    async def get_data(self, configs: dict[str, Any]) -> dict[str, Any]:
        # Fail fast on the content/profile invariant before hitting the network.
        validate_configs(configs)

        # The critical double-stringify: configs is a JSON STRING inside the body.
        body = {"configs": json.dumps(configs, separators=(",", ":"), ensure_ascii=False)}

        try:
            async with httpx.AsyncClient(timeout=self._settings.timeout) as client:
                response = await client.post(
                    self._settings.getdata_url,
                    headers=self._headers,
                    json=body,
                )
        except httpx.TimeoutException as exc:
            raise KmsApiError(f"Request to getData timed out: {exc}") from exc
        except httpx.HTTPError as exc:
            raise KmsApiError(f"HTTP error calling getData: {exc}") from exc

        return self._parse_response(response, "getData")

    async def _post_write(
        self,
        url: str,
        operation: str,
        *,
        json_body: Any = None,
        params: dict[str, str] | None = None,
        files: list[tuple[str, tuple[str, bytes, str]]] | None = None,
    ) -> httpx.Response:
        """POST a write. Never retried: the first request may have succeeded.

        Sent with the signed-in person's own DOTS token when the server set one
        (per-user DOTS sign-in), else with the shared service token.
        """
        headers = self._headers
        user_token = current_write_token()
        if user_token:
            headers = {**headers, "x-auth-token": user_token}
        if files is not None:
            # httpx sets the multipart content-type (with its boundary) itself.
            headers = {k: v for k, v in headers.items() if k != "content-type"}
        try:
            async with httpx.AsyncClient(timeout=self._settings.write_timeout) as client:
                if files is not None:
                    return await client.post(url, headers=headers, files=files, params=params)
                return await client.post(
                    url, headers=headers, json=json_body, params=params
                )
        except httpx.TimeoutException as exc:
            raise KmsApiError(
                f"Request to {operation} timed out; outcome may be unknown. "
                f"Do not retry automatically: {exc}"
            ) from exc
        except httpx.HTTPError as exc:
            raise KmsApiError(
                f"HTTP error calling {operation}; outcome may be unknown. "
                f"Do not retry automatically: {exc}"
            ) from exc

    async def create_and_publish(
        self, content_type: str, document: dict[str, Any]
    ) -> dict[str, Any]:
        operation = "createAndPublishContent"
        response = await self._post_write(
            self._settings.create_url(content_type), operation, json_body=document
        )
        payload = self._parse_response(response, operation)
        if not isinstance(payload.get("content"), dict):
            raise KmsApiError(
                f"Unexpected {operation} response "
                f"(HTTP {response.status_code}): expected a content object."
            )
        return payload

    async def quick_update(
        self, content_type: str, content_id: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        operation = "quickUpdateContent"
        response = await self._post_write(
            self._settings.quick_update_url(content_type, content_id),
            operation,
            json_body=body,
        )
        payload = self._parse_response(response, operation)
        if not isinstance(payload.get("content"), dict):
            raise KmsApiError(
                f"Unexpected {operation} response "
                f"(HTTP {response.status_code}): expected a content object."
            )
        return payload

    async def upload_media(
        self, configs: dict[str, Any], urls: list[str]
    ) -> list[dict[str, Any]]:
        """uploadMediaToGCS in its URL mode: the platform fetches each URL itself.

        ``configs`` travels as a JSON-stringified query parameter; the body is
        ``{"urls": [...]}``. The response is one entry per URL, in order, each
        ``{status: "success", fileData}`` or ``{status: "error", message, fileName}``.
        """
        operation = "uploadMediaToGCS"
        response = await self._post_write(
            self._settings.upload_media_url,
            operation,
            json_body={"urls": urls},
            params={"configs": json.dumps(configs, separators=(",", ":"))},
        )
        return self._parse_upload_response(response, operation)

    async def upload_media_files(
        self, configs: dict[str, Any], files: list[tuple[str, bytes, str]]
    ) -> list[dict[str, Any]]:
        """uploadMediaToGCS in its file mode: multipart form-data, one part per file.

        ``files`` is ``(filename, content, content_type)`` per file. Same per-file
        response as the URL mode, in the order sent.
        """
        operation = "uploadMediaToGCS"
        response = await self._post_write(
            self._settings.upload_media_url,
            operation,
            params={"configs": json.dumps(configs, separators=(",", ":"))},
            files=[(str(i), (name, content, ctype)) for i, (name, content, ctype) in enumerate(files)],
        )
        return self._parse_upload_response(response, operation)

    def _parse_upload_response(
        self, response: httpx.Response, operation: str
    ) -> list[dict[str, Any]]:
        if response.status_code == 200:
            try:
                payload = response.json()
            except (json.JSONDecodeError, ValueError):
                payload = None
            if isinstance(payload, list):
                return [item for item in payload if isinstance(item, dict)]
        self._parse_response(response, operation)  # raises on API errors
        raise KmsApiError(
            f"Unexpected {operation} response (HTTP {response.status_code}): "
            "expected an array of per-file results."
        )

    async def get_users(
        self, profile_type: str, ids: list[str]
    ) -> list[dict[str, Any]]:
        """Look users up by _id; returns only ``{_id, name}`` for each match."""
        operation = "getAllUsers"
        params = {
            "findQuery": json.dumps({"profileType": profile_type, "_id": {"$in": ids}}),
            "projection": json.dumps({"name": 1}),
            "limit": str(len(ids)),
        }
        try:
            async with httpx.AsyncClient(timeout=self._settings.timeout) as client:
                response = await client.get(
                    self._settings.users_lookup_url, headers=self._headers, params=params
                )
        except httpx.HTTPError as exc:
            raise KmsApiError(f"HTTP error calling {operation}: {exc}") from exc
        payload = self._parse_response(response, operation)
        users = payload.get("data")
        if not isinstance(users, list):
            raise KmsApiError(f"Unexpected {operation} response: expected data array.")
        # Keep only what verification needs; never pass other profile fields along.
        return [
            {"_id": user.get("_id"), "name": user.get("name")}
            for user in users
            if isinstance(user, dict)
        ]

    @staticmethod
    def _parse_response(
        response: httpx.Response, operation: str
    ) -> dict[str, Any]:
        status = response.status_code

        # Parse JSON defensively — error responses may not always be JSON.
        payload: Any
        try:
            payload = response.json()
        except (json.JSONDecodeError, ValueError):
            payload = None

        context = ""
        if status == 404:
            context += "; check the tenant configuration and content type"
        if status == 429 and response.headers.get("RateLimit-Reset"):
            context += f"; RateLimit-Reset: {response.headers['RateLimit-Reset']}"

        # API-level errors arrive as {"errors": [{name, msg}]}, sometimes with 200.
        if isinstance(payload, dict) and payload.get("errors"):
            errors = payload["errors"]
            message = f"{operation} returned errors{context}"
            exc_cls = KmsAuthError if status == 401 else KmsApiError
            raise exc_cls(message, errors=errors, status_code=status)

        api_error = payload.get("error") if isinstance(payload, dict) else None
        if isinstance(api_error, str) and api_error.strip():
            message = f"{operation} returned error: {api_error.strip()[:300]}{context}"
            exc_cls = KmsAuthError if status == 401 else KmsApiError
            raise exc_cls(message, status_code=status)

        if status >= 400:
            text = (response.text or "").strip()
            snippet = text[:300] if text else "(no body)"
            message = f"{operation} failed with HTTP {status}: {snippet}{context}"
            exc_cls = KmsAuthError if status == 401 else KmsApiError
            raise exc_cls(message, status_code=status)

        if not isinstance(payload, dict):
            raise KmsApiError(
                f"Unexpected {operation} response (HTTP {status}): "
                "expected a JSON object."
            )

        return payload
