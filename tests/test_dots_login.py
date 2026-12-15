"""Per-user DOTS sign-in (KMS_DOTS_LOGIN): the extra step after Google, the token
store, and writes carrying the person's own token.

Security properties covered:
- the DOTS email is always the verified Google email, whatever the form sends;
- the password is never stored; only the token DOTS returns is kept;
- a write without a connected account is refused (no fallback to the shared token);
- reads keep the shared token; writes use the person's token;
- tokens at rest are encrypted, and a rejected token is forgotten.
"""

from __future__ import annotations

import base64
import json
import os
import stat
import time
from dataclasses import replace
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
import respx
from cryptography.fernet import Fernet
from pydantic import AnyUrl

from dots_kms_mcp import server
from dots_kms_mcp.auth import GoogleBridgeProvider, GoogleIdentity, LINK_MAX_ATTEMPTS
from dots_kms_mcp.dots_accounts import (
    DotsAccounts,
    DotsLink,
    DotsLoginError,
    DotsTokenStore,
    dots_login,
    render_link_page,
    token_claims,
    using_write_token,
)
from dots_kms_mcp.errors import KmsAuthError
from dots_kms_mcp.getdata_client import KmsClient
from dots_kms_mcp.mock_client import MockKmsClient
from dots_kms_mcp.settings import Settings
from mcp.server.auth.provider import AuthorizationParams
from mcp.shared.auth import OAuthClientInformationFull

RES = "https://dots.mcp.noorahealth.org/mcp"
LINK_URL = "https://dots.mcp.noorahealth.org/auth/dots/link"
CLAUDE_CB = "https://claude.ai/api/mcp/auth_callback"
ALICE = GoogleIdentity(sub="g-alice", email="alice@noorahealth.org", email_verified=True)


def _jwt(exp: float, user_id: str = "u-1") -> str:
    def part(obj: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")
    return f"{part({'alg': 'HS256'})}.{part({'user': {'id': user_id}, 'exp': exp})}.sig"


def _settings(**kw) -> Settings:
    base = dict(token="SHARED", tenant="nkms", base_url="https://api.test", web_url="https://w",
                mock=False, schema_path=None, timeout=5.0)
    base.update(kw)
    return Settings(**base)


def _link(email: str = "alice@noorahealth.org", days: float = 50) -> DotsLink:
    exp = time.time() + days * 86400
    return DotsLink(email=email, token=_jwt(exp), user_id="u-1", expires_at=exp)


# --------------------------------------------------------------------------- #
# DOTS login call
# --------------------------------------------------------------------------- #
@respx.mock
async def test_dots_login_returns_the_persons_token_and_its_expiry():
    exp = time.time() + 100 * 86400
    route = respx.post("https://api.test/api/auth/login").mock(
        return_value=httpx.Response(200, json={"token": _jwt(exp, "u-42")}))
    link = await dots_login(_settings(), "alice@noorahealth.org", "pw")
    sent = route.calls.last.request
    assert sent.headers["tenant"] == "nkms" and "x-auth-token" not in sent.headers
    assert json.loads(sent.content) == {"email": "alice@noorahealth.org", "password": "pw"}
    assert link.user_id == "u-42" and abs(link.expires_at - exp) < 1
    assert token_claims(link.token) == ("u-42", pytest.approx(exp))


@respx.mock
@pytest.mark.parametrize(("status", "body", "shown"), [
    (404, {"errors": [{"name": "Error", "msg": "We couldn't find this email."}]},
     "We couldn't find this email."),
    (401, {"errors": [{"name": "Error", "msg": "Incorrect password"}]}, "Incorrect password"),
    (500, {"errors": [{"name": "x", "msg": "Woops"}]}, "DOTS could not sign you in (HTTP 500)."),
])
async def test_dots_login_errors_are_readable(status, body, shown):
    respx.post("https://api.test/api/auth/login").mock(
        return_value=httpx.Response(status, json=body))
    with pytest.raises(DotsLoginError) as err:
        await dots_login(_settings(), "a@noorahealth.org", "pw")
    assert err.value.message == shown


# --------------------------------------------------------------------------- #
# Token store
# --------------------------------------------------------------------------- #
def test_store_returns_a_link_only_for_the_same_email_and_before_expiry():
    store = DotsTokenStore()
    store.put("g-alice", _link())
    assert store.get("g-alice", "ALICE@noorahealth.org") is not None
    assert store.get("g-alice", "bob@noorahealth.org") is None      # and it is dropped
    assert store.get("g-alice", "alice@noorahealth.org") is None
    store.put("g-alice", _link(days=0.5))                            # inside the 1-day margin
    assert store.get("g-alice", "alice@noorahealth.org") is None


def test_store_persists_encrypted_and_survives_a_restart(tmp_path):
    key = Fernet.generate_key().decode()
    path = tmp_path / "tokens.enc"
    link = _link()
    DotsTokenStore(key, str(path)).put("g-alice", link)

    raw = path.read_bytes()
    assert link.token.encode() not in raw and b"alice@" not in raw   # encrypted at rest
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert DotsTokenStore(key, str(path)).get("g-alice", link.email) == link
    # The wrong key does not crash the server; everyone just signs in again.
    assert DotsTokenStore(Fernet.generate_key().decode(), str(path)).get(
        "g-alice", link.email) is None


# --------------------------------------------------------------------------- #
# OAuth bridge: the DOTS step after Google
# --------------------------------------------------------------------------- #
class FakeAccounts(DotsAccounts):
    def __init__(self, password: str = "right") -> None:
        super().__init__(settings=_settings(), store=DotsTokenStore())
        self.password = password
        self.calls: list[tuple[str, str]] = []

    async def login(self, email: str, password: str) -> DotsLink:
        self.calls.append((email, password))
        if password != self.password:
            raise DotsLoginError("Incorrect password")
        return _link(email)


async def _google_done(accounts: FakeAccounts, identity: GoogleIdentity = ALICE):
    p = GoogleBridgeProvider(
        google_client_id="GID", google_client_secret="GSEC",
        callback_url="https://dots.mcp.noorahealth.org/auth/google/callback",
        resource_url=RES, dots_accounts=accounts, link_url=LINK_URL)
    client = OAuthClientInformationFull(client_id="c1", redirect_uris=[AnyUrl(CLAUDE_CB)])
    await p.register_client(client)
    url = await p.authorize(client, AuthorizationParams(
        state="client-state", scopes=[], code_challenge="chal", redirect_uri=AnyUrl(CLAUDE_CB),
        redirect_uri_provided_explicitly=True, resource=RES))

    async def fake(code):
        return identity
    p._exchange_google_code = fake
    location = await p.complete_google_login("gcode", parse_qs(urlparse(url).query)["state"][0])
    return p, client, location


async def test_google_login_goes_to_the_dots_page_and_mints_nothing_yet():
    p, _, location = await _google_done(FakeAccounts())
    assert location.startswith(LINK_URL + "?session=")
    session = parse_qs(urlparse(location).query)["session"][0]
    assert p.link_session_email(session) == "alice@noorahealth.org"
    assert not p._codes


async def test_wrong_password_shows_an_error_then_the_right_one_finishes_login():
    accounts = FakeAccounts()
    p, client, location = await _google_done(accounts)
    session = parse_qs(urlparse(location).query)["session"][0]

    wrong = await p.complete_dots_link(session, "nope", skip=False)
    assert wrong.redirect is None and wrong.error == "Incorrect password"
    assert not p._codes and accounts.store.get(ALICE.sub, ALICE.email) is None

    ok = await p.complete_dots_link(session, "right", skip=False)
    query = parse_qs(urlparse(ok.redirect).query)
    assert urlparse(ok.redirect).netloc == "claude.ai" and query["state"] == ["client-state"]
    assert (await p.load_authorization_code(client, query["code"][0])).subject == ALICE.sub
    assert accounts.store.get(ALICE.sub, ALICE.email) is not None
    # DOTS was asked about the Google email only.
    assert {email for email, _ in accounts.calls} == {"alice@noorahealth.org"}
    assert p.link_session_email(session) is None          # single use


async def test_skip_finishes_login_without_connecting():
    accounts = FakeAccounts()
    p, client, location = await _google_done(accounts)
    session = parse_qs(urlparse(location).query)["session"][0]
    out = await p.complete_dots_link(session, None, skip=True)
    assert "code" in parse_qs(urlparse(out.redirect).query)
    assert accounts.store.get(ALICE.sub, ALICE.email) is None and accounts.calls == []


async def test_too_many_wrong_passwords_end_the_page():
    p, _, location = await _google_done(FakeAccounts())
    session = parse_qs(urlparse(location).query)["session"][0]
    for _ in range(LINK_MAX_ATTEMPTS):
        out = await p.complete_dots_link(session, "nope", skip=False)
    assert "Too many tries" in out.error and p.link_session_email(session) is None
    late = await p.complete_dots_link(session, "right", skip=False)
    assert late.redirect is None and not p._codes


async def test_a_connected_person_skips_the_dots_page_next_time():
    accounts = FakeAccounts()
    accounts.store.put(ALICE.sub, _link())
    p, _, location = await _google_done(accounts)
    assert urlparse(location).netloc == "claude.ai" and p._codes


def test_link_page_escapes_and_never_echoes_a_password():
    page = render_link_page(email='a"<b>@noorahealth.org', session="s<1>", action="/auth/dots/link",
                            web_url="https://w", error="<script>x</script>")
    assert "<script>x" not in page and "&lt;script&gt;" in page
    assert 'value="s&lt;1&gt;"' in page and 'a&quot;&lt;b&gt;@' in page
    assert 'name="password" autocomplete="current-password"' in page
    assert 'name="password" value' not in page


# --------------------------------------------------------------------------- #
# Client: writes carry the person's token, reads the shared one
# --------------------------------------------------------------------------- #
@respx.mock
async def test_write_uses_the_persons_token_and_reads_stay_shared():
    write = respx.post("https://api.test/api/content/quickUpdateContent/subject/abc").mock(
        return_value=httpx.Response(200, json={"content": {"_id": "abc"}}))
    read = respx.post("https://api.test/api/discovery/getData").mock(
        return_value=httpx.Response(200, json={"data": []}))
    client = KmsClient(_settings())
    with using_write_token("ALICE-TOKEN"):
        await client.quick_update("subject", "abc", {"$set": {"main.title": "x"}})
        await client.get_data({"contentTypes": ["subject"]})
    await client.quick_update("subject", "abc", {"$set": {"main.title": "y"}})
    assert write.calls[0].request.headers["x-auth-token"] == "ALICE-TOKEN"
    assert read.calls[0].request.headers["x-auth-token"] == "SHARED"
    assert write.calls[1].request.headers["x-auth-token"] == "SHARED"


# --------------------------------------------------------------------------- #
# Server tools with per-user sign-in on
# --------------------------------------------------------------------------- #
@pytest.fixture
def dots_runtime(monkeypatch):
    from dots_kms_mcp.create_schema import load_create_schema

    accounts = DotsAccounts(settings=_settings(), store=DotsTokenStore())
    monkeypatch.setattr(server, "_settings", replace(
        server._settings, create_enabled=True, create_content_types=("*",),
        create_local_actor="tester@noorahealth.org", transport="stdio"))
    monkeypatch.setattr(server, "_create_registry", load_create_schema(None), raising=False)
    monkeypatch.setattr(server, "_client", MockKmsClient())
    monkeypatch.setattr(server, "_auth", None)
    monkeypatch.setattr(server, "_dots_accounts", accounts)
    return accounts


SUBJECT_DOC = {"main": {"title": "Ward Round Observation"}}


async def test_write_refused_until_the_dots_account_is_connected(dots_runtime):
    with pytest.raises(ValueError, match="not connected"):
        await server.create_and_publish_content("subject", SUBJECT_DOC, confirm_publish=True)
    with pytest.raises(ValueError, match="not connected"):
        await server.upload_media_from_urls(["https://example.org/a.pdf"], "pdf")

    dots_runtime.store.put("local", _link("tester@noorahealth.org"))
    created = await server.create_and_publish_content("subject", SUBJECT_DOC, confirm_publish=True)
    assert created["content"]["main"]["title"] == "Ward Round Observation"


async def test_write_sends_the_persons_token(dots_runtime, monkeypatch):
    link = _link("tester@noorahealth.org")
    dots_runtime.store.put("local", link)
    seen: list[str | None] = []
    mock = server._client
    original = mock.create_and_publish

    async def spy(content_type, document):
        from dots_kms_mcp.dots_accounts import current_write_token
        seen.append(current_write_token())
        return await original(content_type, document)
    monkeypatch.setattr(mock, "create_and_publish", spy)
    await server.create_and_publish_content("subject", SUBJECT_DOC, confirm_publish=True)
    assert seen == [link.token]


async def test_a_rejected_token_is_forgotten(dots_runtime, monkeypatch):
    dots_runtime.store.put("local", _link("tester@noorahealth.org"))

    async def rejected(content_type, document):
        raise KmsAuthError("Invalid Authentication Token", status_code=401)
    monkeypatch.setattr(server._client, "create_and_publish", rejected)
    with pytest.raises(ValueError, match="no longer accepts your sign-in"):
        await server.create_and_publish_content("subject", SUBJECT_DOC, confirm_publish=True)
    assert dots_runtime.store.get("local", "tester@noorahealth.org") is None


# --------------------------------------------------------------------------- #
# Settings
# --------------------------------------------------------------------------- #
def test_dots_login_needs_remote_oauth_and_a_store_path_for_a_key():
    _settings(dots_login=True, transport="streamable-http").validate_dots_login(True)
    with pytest.raises(ValueError, match="remote transport"):
        _settings(dots_login=True).validate_dots_login(False)
    with pytest.raises(ValueError, match="KMS_USER_TOKEN_STORE"):
        _settings(dots_login=True, transport="streamable-http",
                  user_token_key="k").validate_dots_login(True)
    _settings().validate_dots_login(False)                     # off: nothing required


async def test_results_say_whose_dots_account_writes(dots_runtime):
    """The model must not claim a shared account wrote when the person's own did."""
    preview = await server.preview_content_creation("subject", SUBJECT_DOC)
    assert preview["written_as"]["dots_account"] is None
    assert "not connected" in preview["written_as"]["note"]

    dots_runtime.store.put("local", _link("tester@noorahealth.org"))
    preview = await server.preview_content_creation("subject", SUBJECT_DOC)
    assert preview["written_as"]["contributor_recorded_by_dots"] == "tester@noorahealth.org"
    created = await server.create_and_publish_content("subject", SUBJECT_DOC, confirm_publish=True)
    assert created["written_as"]["dots_account"] == "tester@noorahealth.org"
    assert "attribution_warning" not in created
    assert "service account" not in server.create_and_publish_content.__doc__.split("written_as")[0][-200:]
