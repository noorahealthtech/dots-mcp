"""Per-user DOTS sign-in for the remote connector (``KMS_DOTS_LOGIN``).

Google proves who the person is; it cannot make DOTS treat them as themselves. So
after the Google step the OAuth bridge shows one extra page where the person types
their DOTS password. Their email is NOT typed: it is fixed to the verified Google
email, so a Google login can only ever be tied to the DOTS account with the same
address. The password goes straight to ``POST /api/auth/login`` and is then dropped;
only the token DOTS returns (valid 100 days) is kept, keyed by the Google subject.

Writes (create, update, upload) then carry that person's token instead of the shared
service token, so DOTS records them as the contributor and applies their own
permissions. Reads keep the shared token (published-only), unchanged.

Tokens are encrypted at rest with ``KMS_USER_TOKEN_KEY`` (Fernet) in
``KMS_USER_TOKEN_STORE``; without a key they live in memory only.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import html
import json
import os
import sys
import tempfile
import time
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from typing import Iterator

import httpx

from .settings import Settings

# Stop using a stored token this long before DOTS would expire it.
EXPIRY_MARGIN_SECONDS = 24 * 3600
# DOTS tokens last 100 days; used only if a token carries no ``exp`` claim.
DEFAULT_TOKEN_LIFETIME = 100 * 24 * 3600

# The token a write should be sent with, set by the server around a write call.
# KmsClient's write path reads it; reads never do.
_write_token: ContextVar[str | None] = ContextVar("dots_write_token", default=None)


def current_write_token() -> str | None:
    return _write_token.get()


@contextlib.contextmanager
def using_write_token(token: str | None) -> Iterator[None]:
    reset = _write_token.set(token)
    try:
        yield
    finally:
        _write_token.reset(reset)


class DotsLoginError(Exception):
    """DOTS refused the login; ``message`` is safe to show the person."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


@dataclass(frozen=True)
class DotsLink:
    email: str
    token: str
    user_id: str | None
    expires_at: float


def token_claims(token: str) -> tuple[str | None, float | None]:
    """(DOTS user id, expiry) from the token's payload. Not verified: DOTS verifies."""
    parts = token.split(".")
    if len(parts) != 3:
        return None, None
    payload = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        data = json.loads(base64.urlsafe_b64decode(payload))
    except (binascii.Error, ValueError):
        return None, None
    if not isinstance(data, dict):
        return None, None
    user = data.get("user")
    user_id = user.get("id") if isinstance(user, dict) else None
    exp = data.get("exp")
    return (str(user_id) if user_id else None,
            float(exp) if isinstance(exp, (int, float)) else None)


async def dots_login(settings: Settings, email: str, password: str) -> DotsLink:
    """Exchange email + password for the person's own DOTS token."""
    try:
        async with httpx.AsyncClient(timeout=settings.timeout) as client:
            response = await client.post(
                settings.login_url,
                headers={"tenant": settings.tenant or "", "content-type": "application/json"},
                json={"email": email, "password": password},
            )
    except httpx.HTTPError as exc:
        raise DotsLoginError("Could not reach DOTS. Try again in a minute.") from exc
    try:
        payload = response.json()
    except ValueError:
        payload = None
    token = payload.get("token") if isinstance(payload, dict) else None
    if response.status_code == 200 and isinstance(token, str) and token:
        user_id, exp = token_claims(token)
        return DotsLink(email=email, token=token, user_id=user_id,
                        expires_at=exp or time.time() + DEFAULT_TOKEN_LIFETIME)
    message = None
    if isinstance(payload, dict) and isinstance(payload.get("errors"), list):
        first = payload["errors"][0] if payload["errors"] else None
        if isinstance(first, dict) and isinstance(first.get("msg"), str):
            message = first["msg"]
    if response.status_code >= 500 or not message:
        message = f"DOTS could not sign you in (HTTP {response.status_code})."
    raise DotsLoginError(message)


class DotsTokenStore:
    """Google subject -> DotsLink, optionally persisted as one Fernet-encrypted file."""

    def __init__(self, key: str | None = None, path: str | None = None) -> None:
        self._links: dict[str, DotsLink] = {}
        self._fernet = None
        self._path = path
        if key:
            from cryptography.fernet import Fernet  # installed with the mcp SDK

            self._fernet = Fernet(key.encode())
            self._load()

    @property
    def persistent(self) -> bool:
        return self._fernet is not None

    def get(self, subject: str, email: str) -> DotsLink | None:
        link = self._links.get(subject)
        if link is None:
            return None
        if link.email.lower() != email.lower() or link.expires_at - EXPIRY_MARGIN_SECONDS < time.time():
            self.drop(subject)
            return None
        return link

    def put(self, subject: str, link: DotsLink) -> None:
        self._links[subject] = link
        self._save()

    def drop(self, subject: str) -> None:
        if self._links.pop(subject, None) is not None:
            self._save()

    def _load(self) -> None:
        if not (self._fernet and self._path and os.path.exists(self._path)):
            return
        from cryptography.fernet import InvalidToken

        try:
            with open(self._path, "rb") as fh:
                raw = json.loads(self._fernet.decrypt(fh.read()))
            self._links = {sub: DotsLink(**item) for sub, item in raw.items()}
        except (InvalidToken, ValueError, TypeError, OSError) as exc:
            # Wrong key or damaged file: start empty; people sign in to DOTS again.
            print(f"[dots-kms-mcp] could not read the DOTS token store ({type(exc).__name__}); "
                  "starting empty", file=sys.stderr)
            self._links = {}

    def _save(self) -> None:
        if not (self._fernet and self._path):
            return
        data = self._fernet.encrypt(json.dumps(
            {sub: asdict(link) for sub, link in self._links.items()}).encode())
        directory = os.path.dirname(os.path.abspath(self._path))
        fd, tmp = tempfile.mkstemp(dir=directory, prefix=".dots-tokens-")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
            os.chmod(tmp, 0o600)
            os.replace(tmp, self._path)
        except OSError:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise


@dataclass
class DotsAccounts:
    """What the OAuth bridge needs to run the DOTS step."""

    settings: Settings
    store: DotsTokenStore

    async def login(self, email: str, password: str) -> DotsLink:
        return await dots_login(self.settings, email, password)


def build_dots_accounts(settings: Settings) -> DotsAccounts | None:
    if not settings.dots_login:
        return None
    store = DotsTokenStore(settings.user_token_key, settings.user_token_store_path)
    if not store.persistent:
        print("[dots-kms-mcp] KMS_DOTS_LOGIN without KMS_USER_TOKEN_KEY: DOTS sign-ins are "
              "kept in memory and lost on restart", file=sys.stderr)
    return DotsAccounts(settings=settings, store=store)


# --------------------------------------------------------------------------- #
# The sign-in page
# --------------------------------------------------------------------------- #
LINK_PAGE_HEADERS = {
    "Cache-Control": "no-store",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": (
        # No form-action: browsers apply it to the redirect that follows the post,
        # which here goes back to the MCP client (e.g. claude.ai).
        "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; "
        "base-uri 'none'"
    ),
}


def render_link_page(*, email: str, session: str, action: str, web_url: str,
                     error: str | None = None) -> str:
    e = html.escape
    reset_url = web_url.rstrip("/")
    error_html = f'<p class="error" role="alert">{e(error)}</p>' if error else ""
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Connect your DOTS account</title>
<style>
body {{ font-family: system-ui, -apple-system, sans-serif; background: #f5f6f8; color: #1d2433;
       display: flex; justify-content: center; padding: 48px 16px; margin: 0; }}
main {{ background: #fff; max-width: 420px; width: 100%; padding: 32px; border-radius: 12px;
       box-shadow: 0 1px 3px rgba(0,0,0,.08); }}
h1 {{ font-size: 1.3rem; margin: 0 0 8px; }}
p {{ line-height: 1.5; margin: 0 0 16px; font-size: .95rem; }}
label {{ display: block; font-weight: 600; font-size: .9rem; margin: 16px 0 6px; }}
input[type=email], input[type=password] {{ width: 100%; box-sizing: border-box; padding: 10px 12px;
       font-size: 1rem; border: 1px solid #c8ccd4; border-radius: 8px; }}
input[readonly] {{ background: #f0f1f4; color: #4a5263; }}
.actions {{ display: flex; gap: 12px; margin-top: 24px; align-items: center; }}
button {{ font-size: 1rem; padding: 10px 18px; border-radius: 8px; cursor: pointer; border: 0; }}
.primary {{ background: #1a73e8; color: #fff; }}
.secondary {{ background: none; color: #4a5263; text-decoration: underline; padding: 10px 4px; }}
.error {{ background: #fdecea; color: #8a1c13; padding: 10px 12px; border-radius: 8px; }}
.hint {{ color: #5b6475; font-size: .85rem; margin-top: 16px; }}
</style></head>
<body><main>
<h1>Connect your DOTS account</h1>
<p>To create or edit content on the knowledge platform as yourself, sign in to DOTS once.
Your password goes only to DOTS; it is not stored here.</p>
{error_html}
<form method="post" action="{e(action)}">
<input type="hidden" name="session" value="{e(session)}">
<label for="email">DOTS email</label>
<input id="email" type="email" name="email" value="{e(email)}" readonly autocomplete="username">
<label for="password">DOTS password</label>
<input id="password" type="password" name="password" autocomplete="current-password" autofocus>
<div class="actions">
<button class="primary" type="submit" name="choice" value="connect">Connect</button>
<button class="secondary" type="submit" name="choice" value="skip" formnovalidate>Skip, read only</button>
</div>
</form>
<p class="hint">Signed up to DOTS with Google and never set a password? Use
"Forgot password" on <a href="{e(reset_url)}" target="_blank" rel="noopener">the knowledge
platform</a> to set one, then come back here. Skipping still lets you search and read;
creating and editing will ask you to connect.</p>
</main></body></html>"""
