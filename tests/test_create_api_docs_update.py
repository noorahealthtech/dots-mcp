"""Coverage for the write surface added from the updated API documentation.

- registry generation from the platform templates (show_when, tag kinds)
- conditional fields, choice canonicalisation, rich text in ``editorState``
- tag creation duplicate check, quickUpdateContent validation
- the update / upload / template tools, and local-actor settings
"""

from __future__ import annotations

import copy
from dataclasses import replace

import pytest

from dots_kms_mcp import server
from dots_kms_mcp.create_schema import _parse_registry, load_create_schema
from dots_kms_mcp.create_validation import validate_create_document, validate_update
from dots_kms_mcp.mock_client import MockKmsClient
from dots_kms_mcp.settings import Settings
from dots_kms_mcp.template_registry import build_registry, extract_template_fields

COUNTRY = {"_id": "c1", "display": "Bangladesh", "tagId": "bangladesh"}
SUBJECT = {"_id": "s1", "display": "Supportive Supervision", "tagId": "supportive_supervision"}


def _rich(text: str = "Hello") -> dict:
    return {
        "isLexical": True,
        "allText": text,
        "editorState": {
            "root": {
                "type": "root",
                "children": [{"type": "paragraph", "children": [{"type": "text", "text": text}]}],
            }
        },
    }


# --------------------------------------------------------------------------- #
# Template -> registry
# --------------------------------------------------------------------------- #
RAW_TEMPLATES = [
    {
        "kp_content_type": "reports",
        "general": {"segment": "publishing"},
        "kp_templates": {
            "intro": {"configs": {"inputs": {"title": {
                "comp": "TitleInput", "valuePath": "main.title", "isRequired": True}}}},
            "body": {"blocks": [
                {"comp": "RadioList", "valuePath": "main.typeOfReport", "isRequired": True,
                 "props": {"options": [{"value": "coCreation", "display": "Co-Creation "},
                                       {"value": "feedbackTesting", "display": "Feedback Testing"}]}},
                {"comp": "TagsInputSingle", "valuePath": "tags.country", "isRequired": True},
                {"displayConditions": [{"valuePath": "main.typeOfReport.value",
                                        "operator": "SOME_EXACT", "value": ["coCreation"]}],
                 "section": [{"comp": "NumberInput", "valuePath": "main.numberOfParticipants",
                              "isRequired": True}]},
                {"comp": "StaticRichText", "valuePath": "main.note", "isRequired": True},
            ]},
        },
    },
    {"kp_content_type": "subject", "general": {"segment": "collections"},
     "kp_templates": [{"comp": "TitleInput", "valuePath": "main.title", "isRequired": True},
                      {"comp": "LexicalTextEditor", "valuePath": "main.desc"}]},
    {"kp_content_type": "nooraUsers", "general": {}, "kp_templates": {}},
]


def test_extract_and_build_registry_from_templates():
    summary = extract_template_fields(RAW_TEMPLATES)
    assert set(summary) == {"reports", "subject"}
    raw = build_registry(summary, "test")
    registry = _parse_registry(raw)

    reports = registry.content_types["reports"]
    assert reports.kind == "content" and reports.commit_ready
    assert reports.fields["main.typeOfReport"].options == (
        ("coCreation", "Co-Creation "), ("feedbackTesting", "Feedback Testing"))
    participants = reports.fields["main.numberOfParticipants"]
    assert participants.show_when.path == "main.typeOfReport"
    assert participants.show_when.any_of == ("coCreation",)
    assert reports.fields["tags.country"].collection_id == "country"
    static = reports.fields["main.note"]
    assert static.writable is False and static.required is False
    assert registry.content_types["subject"].kind == "tag"


def test_unsupported_display_condition_is_not_commit_ready():
    summary = {"reports": {"seg": "publishing", "fields": [
        {"path": "main.title", "comp": "TitleInput", "req": True},
        {"path": "main.x", "comp": "TextInput", "showWhen": {"unsupported": True}},
    ]}}
    entry = build_registry(summary, "t")["content_types"]["reports"]
    assert entry["commit_ready"] is False
    assert "display_condition:main.x" in entry["missing_contract"]


# --------------------------------------------------------------------------- #
# Validation against the packaged (template-generated) registry
# --------------------------------------------------------------------------- #
class TagClient:
    """get_data double: answers tag lookups, duplicate-title probes and doc lookups."""

    def __init__(self, existing_titles=(), stored=None):
        self.tags = {
            "c1": {"_id": "c1", "main": {"title": "Bangladesh"}, "tagId": "bangladesh"},
            "st1": {"_id": "st1", "main": {"title": "Barisal"}, "tagId": "barisal"},
            "d1": {"_id": "d1", "main": {"title": "Pirojpur"}, "tagId": "pirojpur"},
            "s1": {"_id": "s1", "main": {"title": "Supportive Supervision"},
                   "tagId": "supportive_supervision"},
            "k1": {"_id": "k1", "main": {"title": "UHFPO"}, "tagId": "uhfpo"},
            "t1": {"_id": "t1", "main": {"title": "Implementation"}, "tagId": "implementation"},
        }
        self.users = {"u1": {"_id": "u1", "name": "Asha Rao"}}
        self.existing_titles = existing_titles
        self.stored = stored or {}
        self.calls = []

    async def get_users(self, profile_type, ids):
        self.calls.append({"get_users": profile_type, "ids": list(ids)})
        return [self.users[i] for i in ids if i in self.users]

    async def get_data(self, configs):
        self.calls.append(copy.deepcopy(configs))
        find = configs.get("findQuery", {})
        if "main.title" in find:
            return {"data": [{"_id": "dup1", "main": {"title": t}, "tagId": "dup"}
                             for t in self.existing_titles]}
        if isinstance(find.get("_id"), str):
            doc = self.stored.get(find["_id"])
            return {"data": [doc] if doc else []}
        return {"data": [self.tags[i] for i in find["_id"]["$in"] if i in self.tags]}


def _tag(collection, *ids):
    client = TagClient()
    return {"collectionId": collection, "data": [
        {"_id": i, "display": client.tags[i]["main"]["title"], "tagId": client.tags[i]["tagId"]}
        for i in ids]}


def _routine_visit(**main_overrides):
    main = {
        "title": "12-08-2026 - Facility visit - Pirojpur",
        "date": "2026-08-11T18:00:00.000Z",
        "visitType": [{"value": "facilityVisit"}],
        "author": "John Doe",
        "observationsUpdatesFromTheVisit": _rich("All good"),
    }
    main.update(main_overrides)
    return {
        "main": main,
        "tags": {
            "country": _tag("country", "c1"),
            "states": _tag("states", "st1"),
            "districts": _tag("districts", "d1"),
            "stakeholder": _tag("stakeholder", "k1"),
        },
    }


@pytest.fixture
def registry():
    return load_create_schema(None)


async def test_routine_visit_is_valid_and_choice_display_is_filled(registry):
    result = await validate_create_document(
        "routineVisits", _routine_visit(), registry, TagClient(), require_commit_ready=True
    )
    assert result.errors == ()
    assert result.commit_ready is True
    assert result.document["main"]["visitType"] == [
        {"value": "facilityVisit", "display": "Facility visit"}]


async def test_hidden_field_is_rejected_and_shown_field_is_allowed(registry):
    hidden = await validate_create_document(
        "routineVisits", _routine_visit(attendees=_rich("A, B")), registry, TagClient())
    assert ("main.attendees", "field_hidden") in {(i.path, i.code) for i in hidden.errors}

    shown = await validate_create_document(
        "routineVisits",
        _routine_visit(visitType=[{"value": "newLaunch"}], attendees=_rich("A, B")),
        registry, TagClient())
    assert shown.errors == ()


async def test_conditionally_required_fields_follow_the_choice(registry):
    document = {
        "main": {
            "title": "Co-creation workshop",
            "typeOfReport": {"value": "coCreation"},
            "dateOfCompletionActivity": "2026-08-11T18:00:00.000Z",
            "titleOfTheReport": "Workshop",
            "attachALinkToTheDocument": "https://example.org/doc",
            "uploadDocumentInPDFFormat": [],
            "uploadImagesRelatedToTheActivity": [],
        },
        "tags": {"country": _tag("country", "c1")},
    }
    result = await validate_create_document("reports", document, registry, TagClient())
    required = {i.path for i in result.errors if i.code == "required"}
    # Shown for coCreation and required:
    assert {"main.numberOfParticipants", "main.sessionActivityObjective",
            "main.keyTakeawaysFindings"} <= required
    # Hidden for coCreation, so not required:
    assert "main.typeOfFeedbackTestingReport" not in required
    assert "main.giveASummary" not in required
    assert "tags.teams" not in required
    # Display label keeps the template's exact text (trailing space included).
    assert result.document["main"]["typeOfReport"]["display"] == "Co-Creation / Workshop "


async def test_unknown_choice_lists_the_legal_values(registry):
    result = await validate_create_document(
        "routineVisits", _routine_visit(visitType=[{"value": "picnic"}]), registry, TagClient())
    issue = next(i for i in result.errors if i.code == "unknown_choice")
    assert "facilityVisit (Facility visit)" in issue.message


async def test_summary_input_is_rich_text(registry):
    schema = registry.content_types["trainingReports"]
    assert schema.fields["main.sessionActivityObjective"].component == "SummaryInput"
    plain = await validate_create_document(
        "trainingReports", {"main": {"title": "T", "sessionActivityObjective": "text"}},
        registry, TagClient())
    assert "invalid_rich_text" in {i.code for i in plain.errors}


async def test_tag_creation_reports_existing_tag(registry):
    client = TagClient(existing_titles=["Supportive Supervision"])
    result = await validate_create_document(
        "subject", {"main": {"title": "supportive supervision"}}, registry, client)
    assert [i.code for i in result.errors] == ["tag_exists"]
    assert "dup1" in result.errors[0].message
    probe = client.calls[-1]
    assert probe["contentTypes"] == ["subject"]
    assert probe["findQuery"]["kp_published_status"] == "published"


async def test_new_tag_with_parent_tags_is_valid(registry):
    client = TagClient()
    result = await validate_create_document(
        "facility",
        {"main": {"title": "UHFWC Pirojpur Sadar", "facilityShortName": "UHFWC"},
         "tags": {"country": _tag("country", "c1"), "states": _tag("states", "st1"),
                  "districts": _tag("districts", "d1")}},
        registry, client, require_commit_ready=True)
    assert result.errors == ()


async def test_noora_users_are_verified_as_profiles(registry):
    client = TagClient()
    document = _routine_visit()
    document["tags"]["nooraUsers"] = {"collectionId": "nooraUsers", "data": [
        {"_id": "u1", "display": "Asha Rao", "tagId": "ignored"}]}
    result = await validate_create_document("routineVisits", document, registry, client)
    assert result.errors == ()
    assert {"get_users": "nooraUsers", "ids": ["u1"]} in client.calls
    # Stored the way the platform stores people: no tagId.
    assert result.document["tags"]["nooraUsers"]["data"] == [{"_id": "u1", "display": "Asha Rao"}]

    unknown = copy.deepcopy(document)
    unknown["tags"]["nooraUsers"]["data"] = [{"_id": "zz", "display": "Nobody"}]
    bad = await validate_create_document("routineVisits", unknown, registry, client)
    assert [i.code for i in bad.errors] == ["tag_not_found"]


# --------------------------------------------------------------------------- #
# quickUpdateContent validation
# --------------------------------------------------------------------------- #
PUBLISHED = {"_id": "doc1", "main": {"title": "Old"}, "kp_published_status": "published"}


async def test_update_valid_set(registry):
    client = TagClient(stored={"doc1": PUBLISHED})
    result = await validate_update(
        "routineVisits", "doc1",
        {"main.author": "Jane", "tags.subject": _tag("subject", "s1"), "main.nextSteps": None},
        registry, client)
    assert result.errors == ()
    assert result.document == {"$set": {
        "main.author": "Jane", "tags.subject": _tag("subject", "s1"), "main.nextSteps": None}}


@pytest.mark.parametrize(("set_fields", "code"), [
    ({}, "empty_update"),
    ({"main.nope": "x"}, "unknown_path"),
    ({"main.author": None}, "required"),
    ({"main.author": ""}, "required"),
    ({"meta.kp_contributed_by": "x"}, "unknown_path"),
    ({"main.date": "yesterday"}, "invalid_date"),
])
async def test_update_rejections(registry, set_fields, code):
    client = TagClient(stored={"doc1": PUBLISHED})
    result = await validate_update("routineVisits", "doc1", set_fields, registry, client)
    assert code in {i.code for i in result.errors}


async def test_update_requires_existing_published_document(registry):
    missing = await validate_update(
        "routineVisits", "nope", {"main.author": "J"}, registry, TagClient())
    assert [i.code for i in missing.errors] == ["content_not_found"]
    draft = await validate_update(
        "routineVisits", "doc1", {"main.author": "J"}, registry,
        TagClient(stored={"doc1": {**PUBLISHED, "kp_published_status": "draft"}}))
    assert [i.code for i in draft.errors] == ["not_published"]


# --------------------------------------------------------------------------- #
# Tools (local actor, mock client)
# --------------------------------------------------------------------------- #
@pytest.fixture
def local_runtime(monkeypatch, registry):
    client = MockKmsClient()
    monkeypatch.setattr(server, "_settings", replace(
        server._settings, create_enabled=True, create_content_types=("*",),
        create_local_actor="tester@noorahealth.org", transport="stdio"))
    monkeypatch.setattr(server, "_create_registry", registry, raising=False)
    monkeypatch.setattr(server, "_client", client)
    monkeypatch.setattr(server, "_auth", None)
    return client


async def test_get_creation_template_lists_and_describes(local_runtime):
    listing = await server.get_creation_template()
    kinds = {e["content_type"]: e["kind"] for e in listing["content_types"]}
    assert kinds["routineVisits"] == "content" and kinds["subject"] == "tag"

    detail = await server.get_creation_template("reports")
    field = detail["fields"]["main.keyTakeaways"]
    assert field["only_when"] == {"field": "main.typeOfReport", "is_one_of": ["feedbackTesting"]}
    assert {"value": "coCreation", "display": "Co-Creation / Workshop"} in \
        detail["fields"]["main.typeOfReport"]["options"]


async def test_create_then_update_round_trip_with_local_actor(local_runtime, capsys):
    created = await server.create_and_publish_content(
        "subject", {"main": {"title": "Ward Round Observation", "desc": _rich("Notes")}},
        confirm_publish=True)
    doc_id = created["content"]["_id"]
    assert created["actor"] == {"email": "tester@noorahealth.org"}

    preview = await server.preview_content_update("subject", doc_id, {"main.title": "Ward Rounds"})
    assert preview["valid"] is True and preview["resolution"]["status"] == "ready"

    with pytest.raises(ValueError, match="confirm_update=True"):
        await server.update_published_content("subject", doc_id, {"main.title": "X"})

    updated = await server.update_published_content(
        "subject", doc_id, {"main.title": "Ward Rounds"}, confirm_update=True)
    assert updated["content"]["main"]["title"] == "Ward Rounds"
    audit = capsys.readouterr().err
    assert '"event":"content_create"' in audit and '"event":"content_update"' in audit
    assert '"google_email":"tester@noorahealth.org"' in audit


async def test_update_refused_for_a_type_that_is_not_commit_ready(local_runtime, monkeypatch,
                                                                  registry):
    """A provisional contract may preview an update but never write one (like creates)."""
    created = await server.create_and_publish_content(
        "subject", {"main": {"title": "Ward Round Observation", "desc": _rich("Notes")}},
        confirm_publish=True)
    doc_id = created["content"]["_id"]
    provisional = replace(registry, content_types={
        **registry.content_types,
        "subject": replace(registry.content_types["subject"], commit_ready=False,
                           missing_contract=("field_contract_unconfirmed",)),
    })
    monkeypatch.setattr(server, "_create_registry", provisional)

    preview = await server.preview_content_update("subject", doc_id, {"main.title": "Renamed"})
    assert preview["valid"] is True and preview["commit_ready"] is False
    assert preview["resolution"]["status"] == "preview_only"

    with pytest.raises(ValueError):
        await server.update_published_content(
            "subject", doc_id, {"main.title": "Renamed"}, confirm_update=True)
    stored = await local_runtime.get_data({"contentTypes": ["subject"],
                                           "findQuery": {"_id": doc_id}})
    assert stored["data"][0]["main"]["title"] == "Ward Round Observation"


async def test_upload_media_from_urls(local_runtime):
    result = await server.upload_media_from_urls(
        ["https://example.org/report.pdf", "https://example.org/notes.txt"], "pdf")
    assert len(result["file_data"]) == 1
    assert result["file_data"][0]["originalFilename"] == "report.pdf"
    assert result["failures"] == [{"url": "https://example.org/notes.txt",
                                   "message": "general_invalidFileFormat",
                                   "file_name": "notes.txt"}]
    with pytest.raises(ValueError, match="media_type"):
        await server.upload_media_from_urls(["https://example.org/a.pdf"], "doc")
    with pytest.raises(ValueError, match="http"):
        await server.upload_media_from_urls(["file:///etc/passwd"], "pdf")


# --------------------------------------------------------------------------- #
# Settings
# --------------------------------------------------------------------------- #
def _settings(**kw):
    base = dict(token="t", tenant="nkms", base_url="https://api.test", web_url="https://w",
                mock=False, schema_path=None, timeout=5.0, create_enabled=True,
                create_content_types=("routineVisits",))
    base.update(kw)
    return Settings(**base)


def test_local_actor_allows_stdio_writes_only():
    _settings(create_local_actor="me@noorahealth.org").validate_create_runtime(False)
    with pytest.raises(ValueError, match="only for local stdio"):
        _settings(create_local_actor="me@noorahealth.org",
                  transport="streamable-http").validate_create_runtime(True)
    with pytest.raises(ValueError, match="email"):
        _settings(create_local_actor="me").validate_create_runtime(False)
    with pytest.raises(ValueError, match="streamable-http"):
        _settings().validate_create_runtime(False)


def test_write_urls_and_wildcard_allowlist():
    s = _settings(create_content_types=("*",))
    assert s.quick_update_url("subject", "abc") == \
        "https://api.test/api/content/quickUpdateContent/subject/abc"
    assert s.upload_media_url == "https://api.test/api/media/uploadMediaToGCS"
    assert s.create_allows("anything")
    assert not _settings().create_allows("subject")


# --------------------------------------------------------------------------- #
# HTTP client (respx)
# --------------------------------------------------------------------------- #
import json as _json  # noqa: E402

import httpx  # noqa: E402
import respx  # noqa: E402

from dots_kms_mcp.errors import KmsApiError, KmsAuthError  # noqa: E402
from dots_kms_mcp.getdata_client import KmsClient  # noqa: E402


@respx.mock
async def test_client_quick_update_posts_set_body():
    route = respx.post("https://api.test/api/content/quickUpdateContent/subject/abc").mock(
        return_value=httpx.Response(200, json={"content": {"_id": "abc"}}))
    result = await KmsClient(_settings()).quick_update(
        "subject", "abc", {"$set": {"main.title": "New"}})
    assert result == {"content": {"_id": "abc"}}
    request = route.calls.last.request
    assert _json.loads(request.content) == {"$set": {"main.title": "New"}}
    assert request.headers["tenant"] == "nkms"


@respx.mock
async def test_client_quick_update_surfaces_not_authorized():
    respx.post("https://api.test/api/content/quickUpdateContent/routineVisits/x").mock(
        return_value=httpx.Response(401, json={"errors": [
            {"name": "Error", "msg": "You are not authorized to Update this data"}]}))
    with pytest.raises(KmsAuthError) as info:
        await KmsClient(_settings()).quick_update("routineVisits", "x", {"$set": {}})
    assert "not authorized" in str(info.value.errors)


@respx.mock
async def test_client_upload_media_sends_configs_query_and_urls():
    route = respx.post("https://api.test/api/media/uploadMediaToGCS").mock(
        return_value=httpx.Response(200, json=[
            {"status": "success", "fileData": {"publicUrl": "https://x/y.pdf"}},
            {"status": "error", "message": "general_invalidFileFormat", "fileName": "a.txt"}]))
    results = await KmsClient(_settings()).upload_media(
        {"folderName": "pdfs", "mediaType": "pdf"}, ["https://e.org/y.pdf", "https://e.org/a.txt"])
    assert [r["status"] for r in results] == ["success", "error"]
    request = route.calls.last.request
    assert _json.loads(request.url.params["configs"]) == {"folderName": "pdfs", "mediaType": "pdf"}
    assert _json.loads(request.content) == {"urls": ["https://e.org/y.pdf", "https://e.org/a.txt"]}


@respx.mock
async def test_client_upload_media_all_failed_raises():
    respx.post("https://api.test/api/media/uploadMediaToGCS").mock(
        return_value=httpx.Response(500, json={"errors": [
            {"name": "Error", "msg": "Invalid file format in notes.txt"}]}))
    with pytest.raises(KmsApiError):
        await KmsClient(_settings()).upload_media({"folderName": "pdfs"}, ["https://e.org/notes.txt"])


@respx.mock
async def test_client_get_users_returns_only_id_and_name():
    route = respx.get("https://api.test/api/users/getAllUsers").mock(
        return_value=httpx.Response(200, json={"data": [
            {"_id": "u1", "name": "Asha", "forceUpdatePassword": False, "userProfile": {}}],
            "count": 1}))
    users = await KmsClient(_settings()).get_users("nooraUsers", ["u1"])
    assert users == [{"_id": "u1", "name": "Asha"}]
    params = route.calls.last.request.url.params
    assert _json.loads(params["findQuery"]) == {"profileType": "nooraUsers", "_id": {"$in": ["u1"]}}
