"""One-time upload links: files from the person's own device, sent to DOTS as them.

Covers: the link tools (ownership, waiting/uploaded/expired), the upload page (form,
size and count limits, single use, expiry), the files reaching DOTS with the person's
own token in multipart mode, and the client's multipart request shape.
"""

from __future__ import annotations

import json
import time
from dataclasses import replace

import httpx
import pytest
import respx
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from dots_kms_mcp import server, upload_links
from dots_kms_mcp.audit import CreateActor
from dots_kms_mcp.dots_accounts import DotsAccounts, DotsLink, DotsTokenStore, current_write_token
from dots_kms_mcp.getdata_client import KmsClient
from dots_kms_mcp.mock_client import MockKmsClient
from dots_kms_mcp.settings import Settings

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 64


def _settings(**kw) -> Settings:
    base = dict(token="SHARED", tenant="nkms", base_url="https://api.test", web_url="https://w",
                mock=False, schema_path=None, timeout=5.0)
    base.update(kw)
    return Settings(**base)


class RecordingClient(MockKmsClient):
    def __init__(self) -> None:
        super().__init__()
        self.uploads: list[tuple[dict, list, str | None]] = []

    async def upload_media_files(self, configs, files):
        self.uploads.append((configs, files, current_write_token()))
        return await super().upload_media_files(configs, files)


@pytest.fixture
def runtime(monkeypatch):
    """Remote-mode server with per-user DOTS sign-in, a linked actor and a mock client."""
    actor = CreateActor(subject="g-alice", email="alice@noorahealth.org")
    store = DotsTokenStore()
    store.put(actor.subject, DotsLink(email=actor.email, token="ALICE-TOKEN", user_id="u1",
                                      expires_at=time.time() + 50 * 86400))
    client = RecordingClient()
    monkeypatch.setattr(server, "_settings", replace(
        server._settings, create_enabled=True, create_content_types=("*",),
        transport="streamable-http"))
    monkeypatch.setattr(server, "_client", client)
    monkeypatch.setattr(server, "_dots_accounts", DotsAccounts(settings=_settings(), store=store))
    monkeypatch.setattr(server, "_upload_links", upload_links.UploadLinkStore())
    monkeypatch.setattr(server, "_require_create_actor", lambda: actor)
    monkeypatch.setenv("KMS_PUBLIC_URL", "https://dots.mcp.noorahealth.org")
    app = Starlette(routes=[Route(server.UPLOAD_PATH, server._upload_page, methods=["GET", "POST"])])
    return client, TestClient(app), actor


def _path(url: str) -> str:
    return url.split("noorahealth.org", 1)[1]


async def test_link_then_upload_then_collect(runtime):
    client, web, _ = runtime
    link = await server.create_upload_link("image", purpose="Visit photos <24 March>")
    assert link["upload_url"].startswith("https://dots.mcp.noorahealth.org/upload/")
    assert (await server.get_uploaded_files(link["upload_id"]))["status"] == "waiting"

    page = web.get(_path(link["upload_url"]))
    assert page.status_code == 200 and 'enctype="multipart/form-data"' in page.text
    assert "Visit photos &lt;24 March&gt;" in page.text
    assert 'accept="image/jpeg,image/png,image/webp"' in page.text
    assert page.headers["cache-control"] == "no-store"

    done = web.post(_path(link["upload_url"]), files=[
        ("files", ("ward 1.png", PNG, "image/png")),
        ("files", ("../../etc/notes.txt", b"hello", "text/plain")),
    ])
    assert done.status_code == 200 and "Uploaded 1 file" in done.text
    configs, files, token = client.uploads[0]
    assert configs == {"folderName": "images", "mediaType": "image"}
    assert token == "ALICE-TOKEN"                                  # sent as the person
    assert [f[0] for f in files] == ["ward 1.png", "notes.txt"]    # path parts stripped

    got = await server.get_uploaded_files(link["upload_id"])
    assert got["status"] == "uploaded"
    assert [fd["originalFilename"] for fd in got["file_data"]] == ["ward 1.png"]
    assert got["failures"] == [{"file_name": "notes.txt", "message": "general_invalidFileFormat"}]

    # Single use: the page now only shows the result; a second post uploads nothing.
    again = web.post(_path(link["upload_url"]), files=[("files", ("b.png", PNG, "image/png"))])
    assert "Uploaded 1 file" in again.text and len(client.uploads) == 1


async def test_all_files_rejected_keeps_the_link_open(runtime):
    client, web, _ = runtime
    link = await server.create_upload_link("image")
    bad = web.post(_path(link["upload_url"]), files=[("files", ("a.txt", b"x", "text/plain"))])
    assert bad.status_code == 400 and "None of the files were accepted" in bad.text
    assert (await server.get_uploaded_files(link["upload_id"]))["status"] == "waiting"
    ok = web.post(_path(link["upload_url"]), files=[("files", ("a.png", PNG, "image/png"))])
    assert ok.status_code == 200


async def test_limits_and_bad_links(runtime, monkeypatch):
    client, web, _ = runtime
    monkeypatch.setattr(server, "MAX_FILE_BYTES", 10)
    link = await server.create_upload_link("image")
    big = web.post(_path(link["upload_url"]), files=[("files", ("big.png", PNG, "image/png"))])
    assert big.status_code == 400 and "larger than" in big.text and not client.uploads

    too_many = web.post(_path(link["upload_url"]), files=[
        ("files", (f"{i}.png", b"x", "image/png")) for i in range(server.MAX_FILES + 1)])
    assert too_many.status_code == 400 and not client.uploads

    empty = web.post(_path(link["upload_url"]), files=[("files", ("e.png", b"", "image/png"))])
    assert empty.status_code == 400 and "is empty" in empty.text and not client.uploads

    assert web.get("/upload/not-a-real-link").status_code == 404
    server._upload_links.get(link["upload_id"]).expires_at = time.time() - 1
    assert web.get(_path(link["upload_url"])).status_code == 410
    assert (await server.get_uploaded_files(link["upload_id"]))["status"] == "expired"


async def test_only_the_requester_can_collect(runtime, monkeypatch):
    link = await server.create_upload_link("pdf")
    monkeypatch.setattr(server, "_require_create_actor",
                        lambda: CreateActor(subject="g-bob", email="bob@noorahealth.org"))
    with pytest.raises(ValueError, match="Unknown upload link"):
        await server.get_uploaded_files(link["upload_id"])


async def test_no_link_without_a_connected_dots_account(runtime):
    _, _, actor = runtime
    server._dots_accounts.store.drop(actor.subject)
    with pytest.raises(ValueError, match="not connected"):
        await server.create_upload_link("image")


async def test_disconnected_after_link_creation_uploads_nothing(runtime):
    client, web, actor = runtime
    link = await server.create_upload_link("image")
    server._dots_accounts.store.drop(actor.subject)
    out = web.post(_path(link["upload_url"]), files=[("files", ("a.png", PNG, "image/png"))])
    assert out.status_code == 400 and "not connected" in out.text and not client.uploads


async def test_upload_link_needs_the_remote_connector(runtime, monkeypatch):
    monkeypatch.setattr(server, "_settings", replace(server._settings, transport="stdio"))
    with pytest.raises(ValueError, match="remote connector"):
        await server.create_upload_link("image")


@respx.mock
async def test_client_sends_files_as_multipart_with_configs_query():
    route = respx.post("https://api.test/api/media/uploadMediaToGCS").mock(
        return_value=httpx.Response(200, json=[{"status": "success", "fileData": {"name": "x"}}]))
    result = await KmsClient(_settings()).upload_media_files(
        {"folderName": "images", "mediaType": "image"}, [("a.png", PNG, "image/png")])
    request = route.calls.last.request
    assert request.headers["content-type"].startswith("multipart/form-data; boundary=")
    assert json.loads(request.url.params["configs"]) == {"folderName": "images", "mediaType": "image"}
    assert b'filename="a.png"' in request.content and PNG in request.content
    assert result == [{"status": "success", "fileData": {"name": "x"}}]
