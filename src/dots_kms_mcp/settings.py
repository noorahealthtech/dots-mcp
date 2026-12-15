"""Runtime configuration, loaded from environment variables.

Loads a local ``.env`` (via python-dotenv) if present, then reads:

- ``KMS_AUTH_TOKEN``  - API token (secret)
- ``KMS_TENANT``      - tenant identifier string
- ``KMS_BASE_URL``    - API base URL (default: prod host)
- ``KMS_MOCK``        - force mock on/off; auto-on when creds are missing
- ``KMS_SCHEMA_PATH`` - path to kms_schema.json (else the packaged default)
- ``KMS_TIMEOUT``     - request timeout in seconds (default 30)
- ``KMS_CREATE_ENABLED``       - opt in to content creation (default off)
- ``KMS_CREATE_CONTENT_TYPES`` - comma-separated creation allowlist
- ``KMS_CREATE_SCHEMA_PATH``   - path to the creation schema
- ``KMS_CREATE_LOCAL_ACTOR``   - staging/dev: allow writes over stdio as this email
- ``KMS_WRITE_TIMEOUT``        - timeout for create/update/upload (default 90)

IMPORTANT: under the stdio transport, stdout is the protocol channel. Any
diagnostics MUST go to stderr — never print() to stdout.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass

from dotenv import load_dotenv

DEFAULT_BASE_URL = "https://okf-be-prod-dot-ok-framework.el.r.appspot.com"
# Web-app base for human-facing citation deep links (separate from the API host).
DEFAULT_WEB_URL = "https://knowledge.noorahealth.org"
GETDATA_PATH = "/api/discovery/getData"
CREATE_AND_PUBLISH_PATH = "/api/content/createAndPublishContent"
QUICK_UPDATE_PATH = "/api/content/quickUpdateContent"
UPLOAD_MEDIA_PATH = "/api/media/uploadMediaToGCS"
# Not in the public API docs; the web app's own user picker uses it. Read-only, used
# only to confirm a referenced person (nooraUsers tag) exists, since getData's
# profileTypes returns nothing for API tokens.
USERS_LOOKUP_PATH = "/api/users/getAllUsers"
# Email + password -> that user's own token (JWT, valid 100 days).
LOGIN_PATH = "/api/auth/login"
DEFAULT_TIMEOUT = 30.0
# Writes index the document and may fetch remote files, so they get longer.
DEFAULT_WRITE_TIMEOUT = 90.0

# Transport defaults. stdio keeps Claude Desktop working unchanged; streamable-http
# is the remote-connector mode. Host/port apply only under an HTTP transport.
DEFAULT_TRANSPORT = "stdio"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8900
_HTTP_TRANSPORTS = {"streamable-http", "sse"}

_TRUTHY = {"1", "true", "yes", "on"}
_FALSY = {"0", "false", "no", "off"}


def _env_bool(value: str | None) -> bool | None:
    """Parse a tri-state boolean env var. Returns None if unset/blank/unknown."""
    if value is None:
        return None
    v = value.strip().lower()
    if v in _TRUTHY:
        return True
    if v in _FALSY:
        return False
    return None


@dataclass(frozen=True)
class Settings:
    """Resolved runtime settings."""

    token: str | None
    tenant: str | None
    base_url: str
    web_url: str
    mock: bool
    schema_path: str | None
    timeout: float
    # Transport (defaulted so existing callers constructing Settings directly,
    # e.g. the test fixtures, keep working without these kwargs).
    transport: str = DEFAULT_TRANSPORT
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    stateless_http: bool = True
    json_response: bool = True
    # Restrict content queries to published docs (defaults on under HTTP so the public
    # connector doesn't expose unpublished drafts on the shared service token).
    published_only: bool = False
    create_enabled: bool = False
    create_content_types: tuple[str, ...] = ()
    create_schema_path: str | None = None
    # Local (stdio) writes, for staging/dev testing only: the email recorded as the
    # actor in the audit log. Unset = writes need the remote OAuth connector.
    create_local_actor: str | None = None
    write_timeout: float = DEFAULT_WRITE_TIMEOUT
    # Per-user DOTS sign-in (remote only): after Google login, staff enter their DOTS
    # password once; their own token then makes every write, so DOTS records them as
    # the author and enforces their permissions. Reads keep the shared token.
    dots_login: bool = False
    # Fernet key that encrypts the stored per-user tokens at rest. Unset = tokens are
    # kept in memory only (everyone re-enters the password after a restart).
    user_token_key: str | None = None
    user_token_store_path: str | None = None

    @property
    def getdata_url(self) -> str:
        return self.base_url.rstrip("/") + GETDATA_PATH

    def create_url(self, content_type: str) -> str:
        return self.base_url.rstrip("/") + CREATE_AND_PUBLISH_PATH + "/" + content_type

    def quick_update_url(self, content_type: str, content_id: str) -> str:
        return (
            self.base_url.rstrip("/") + QUICK_UPDATE_PATH + "/" + content_type + "/" + content_id
        )

    @property
    def users_lookup_url(self) -> str:
        return self.base_url.rstrip("/") + USERS_LOOKUP_PATH

    @property
    def login_url(self) -> str:
        return self.base_url.rstrip("/") + LOGIN_PATH

    @property
    def upload_media_url(self) -> str:
        return self.base_url.rstrip("/") + UPLOAD_MEDIA_PATH

    def create_allows(self, content_type: str) -> bool:
        """True when the allowlist names this type, or is ``*`` (every registry type)."""
        return "*" in self.create_content_types or content_type in self.create_content_types

    @property
    def is_http(self) -> bool:
        """True when running under an HTTP-based (remote) transport."""
        return self.transport in _HTTP_TRANSPORTS

    def validate_create_runtime(self, oauth_configured: bool) -> None:
        if not self.create_enabled:
            return
        if self.create_local_actor:
            if self.transport != "stdio":
                raise ValueError(
                    "KMS_CREATE_LOCAL_ACTOR is only for local stdio testing; "
                    "remote writes must use OAuth"
                )
            if "@" not in self.create_local_actor:
                raise ValueError("KMS_CREATE_LOCAL_ACTOR must be an email address")
        else:
            if self.transport != "streamable-http":
                raise ValueError(
                    "Content creation requires KMS_TRANSPORT=streamable-http "
                    "(or KMS_CREATE_LOCAL_ACTOR for local stdio testing)"
                )
            if not oauth_configured:
                raise ValueError("Content creation requires configured OAuth")
        if not self.create_content_types:
            raise ValueError("Content creation requires a content type allowlist")

    def validate_dots_login(self, oauth_configured: bool) -> None:
        if not self.dots_login:
            return
        if not (self.is_http and oauth_configured):
            raise ValueError("KMS_DOTS_LOGIN needs the remote transport with Google OAuth")
        if self.user_token_key and not self.user_token_store_path:
            raise ValueError("KMS_USER_TOKEN_KEY needs KMS_USER_TOKEN_STORE (a file path)")

    @classmethod
    def from_env(cls, *, load_env_file: bool = True) -> "Settings":
        if load_env_file:
            # override=False so real environment vars win over a stale .env.
            load_dotenv(override=False)

        token = (os.environ.get("KMS_AUTH_TOKEN") or "").strip() or None
        tenant = (os.environ.get("KMS_TENANT") or "").strip() or None
        base_url = (os.environ.get("KMS_BASE_URL") or "").strip() or DEFAULT_BASE_URL
        web_url = (os.environ.get("KMS_WEB_URL") or "").strip() or DEFAULT_WEB_URL
        schema_path = (os.environ.get("KMS_SCHEMA_PATH") or "").strip() or None
        create_enabled = _env_bool(os.environ.get("KMS_CREATE_ENABLED")) is True
        create_content_types = tuple(
            dict.fromkeys(
                content_type
                for value in (os.environ.get("KMS_CREATE_CONTENT_TYPES") or "").split(",")
                if (content_type := value.strip())
            )
        )
        create_schema_path = (
            (os.environ.get("KMS_CREATE_SCHEMA_PATH") or "").strip() or None
        )
        create_local_actor = (
            (os.environ.get("KMS_CREATE_LOCAL_ACTOR") or "").strip() or None
        )
        write_timeout_raw = (os.environ.get("KMS_WRITE_TIMEOUT") or "").strip()
        try:
            write_timeout = (
                float(write_timeout_raw) if write_timeout_raw else DEFAULT_WRITE_TIMEOUT
            )
        except ValueError:
            write_timeout = DEFAULT_WRITE_TIMEOUT

        dots_login = _env_bool(os.environ.get("KMS_DOTS_LOGIN")) is True
        user_token_key = (os.environ.get("KMS_USER_TOKEN_KEY") or "").strip() or None
        user_token_store_path = (os.environ.get("KMS_USER_TOKEN_STORE") or "").strip() or None

        timeout_raw = (os.environ.get("KMS_TIMEOUT") or "").strip()
        try:
            timeout = float(timeout_raw) if timeout_raw else DEFAULT_TIMEOUT
        except ValueError:
            timeout = DEFAULT_TIMEOUT

        transport = (
            (os.environ.get("KMS_TRANSPORT") or "").strip().lower() or DEFAULT_TRANSPORT
        )
        host = (os.environ.get("KMS_HOST") or "").strip() or DEFAULT_HOST

        # KMS_PORT, else the conventional $PORT, else the default.
        port_raw = (
            (os.environ.get("KMS_PORT") or "").strip()
            or (os.environ.get("PORT") or "").strip()
        )
        try:
            port = int(port_raw) if port_raw else DEFAULT_PORT
        except ValueError:
            port = DEFAULT_PORT

        # Default both on (None -> True); only an explicit falsy value turns them off.
        stateless_http = _env_bool(os.environ.get("KMS_STATELESS_HTTP")) is not False
        json_response = _env_bool(os.environ.get("KMS_JSON_RESPONSE")) is not False

        # Published-only defaults ON under an HTTP transport (the public connector) and
        # OFF under stdio (local/trusted); KMS_PUBLISHED_ONLY overrides either way.
        explicit_pub = _env_bool(os.environ.get("KMS_PUBLISHED_ONLY"))
        published_only = (
            explicit_pub if explicit_pub is not None else transport in _HTTP_TRANSPORTS
        )

        has_creds = bool(token and tenant)
        explicit_mock = _env_bool(os.environ.get("KMS_MOCK"))
        if explicit_mock is None:
            # Auto-mock whenever credentials are absent.
            mock = not has_creds
        else:
            mock = explicit_mock

        settings = cls(
            token=token,
            tenant=tenant,
            base_url=base_url,
            web_url=web_url,
            mock=mock,
            schema_path=schema_path,
            timeout=timeout,
            transport=transport,
            host=host,
            port=port,
            stateless_http=stateless_http,
            json_response=json_response,
            published_only=published_only,
            create_enabled=create_enabled,
            create_content_types=create_content_types,
            create_schema_path=create_schema_path,
            create_local_actor=create_local_actor,
            write_timeout=write_timeout,
            dots_login=dots_login,
            user_token_key=user_token_key,
            user_token_store_path=user_token_store_path,
        )
        settings._warn_if_inconsistent()
        return settings

    def _warn_if_inconsistent(self) -> None:
        """Emit guidance to stderr about the chosen mode."""
        if self.mock:
            if not (self.token and self.tenant):
                print(
                    "[dots-kms-mcp] Running in MOCK mode (no KMS_AUTH_TOKEN/KMS_TENANT). "
                    "Tools return realistic sample data. Set both env vars and KMS_MOCK=0 "
                    "to query the live KMS.",
                    file=sys.stderr,
                )
            else:
                print(
                    "[dots-kms-mcp] Running in MOCK mode (KMS_MOCK is set). "
                    "Tools return sample data; the live KMS is not contacted.",
                    file=sys.stderr,
                )
        else:
            if not (self.token and self.tenant):
                print(
                    "[dots-kms-mcp] WARNING: live mode requested but KMS_AUTH_TOKEN/KMS_TENANT "
                    "are incomplete — API calls will fail with auth errors.",
                    file=sys.stderr,
                )
            else:
                print(
                    f"[dots-kms-mcp] Running in LIVE mode against {self.base_url}.",
                    file=sys.stderr,
                )
