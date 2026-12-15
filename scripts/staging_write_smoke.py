"""End-to-end check of the write tools against a NON-production KMS (staging).

Drives the same tool functions the MCP server exposes, through the local-actor path:

    1. get_creation_template            (registry is loaded and creation enabled)
    2. create a Subject tag              (createAndPublishContent on a tag type)
    3. preview the same title again      (must report tag_exists)
    4. upload a public PDF by URL        (uploadMediaToGCS, URL mode)
    5. create a Routine Visit            (real tags + the uploaded PDF + rich text)
    6. update the Routine Visit          (quickUpdateContent)
    7. rename the Subject tag            (quickUpdateContent on a tag)
    8. read both back with getData       (the writes are really there)

Every record it creates is titled "[MCP smoke] ..." so it is easy to find and remove.

Needs in .env: KMS_AUTH_TOKEN, KMS_TENANT, KMS_BASE_URL (a staging host),
KMS_CREATE_ENABLED=1, KMS_CREATE_CONTENT_TYPES=*, KMS_CREATE_LOCAL_ACTOR=<you@...>.

    uv run python scripts/staging_write_smoke.py
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import datetime, timezone

from dotenv import load_dotenv

load_dotenv(override=False)
BASE = os.environ.get("KMS_BASE_URL", "")
if "prod" in BASE or not BASE:
    sys.exit(f"Refusing to run: KMS_BASE_URL={BASE!r} is not a staging host.")

from dots_kms_mcp import server  # noqa: E402  (reads settings on import)

SAMPLE_PDF = "https://www.w3.org/WAI/ER/tests/xhtml/testfiles/resources/pdf/dummy.pdf"


def rich(text: str) -> dict:
    return {
        "isLexical": True,
        "allText": text,
        "editorState": {"root": {
            "type": "root", "version": 1, "direction": "ltr", "format": "", "indent": 0,
            "children": [{
                "type": "paragraph", "version": 1, "direction": "ltr", "format": "",
                "indent": 0,
                "children": [{"type": "text", "version": 1, "detail": 0, "format": 0,
                              "mode": "normal", "style": "", "text": text}],
            }],
        }},
    }


def step(n: int, label: str, ok: bool, detail: object = "") -> None:
    mark = "PASS" if ok else "FAIL"
    print(f"[{mark}] {n}. {label}" + (f"  {detail}" if detail != "" else ""))
    if not ok:
        raise SystemExit(1)


async def first_tag(tag_type: str, **find) -> dict:
    """An existing published tag of ``tag_type`` as a {_id, display, tagId} reference."""
    resp = await server._client.get_data({
        "contentTypes": [tag_type],
        "findQuery": {"kp_published_status": "published", **find},
        "projection": {"_id": 1, "main.title": 1, "tagId": 1, "tags": 1},
        "limit": 1, "countData": False,
    })
    doc = (resp.get("data") or [None])[0]
    if not doc:
        raise SystemExit(f"No published {tag_type} tag on this tenant to test with.")
    return doc


def ref(collection: str, doc: dict) -> dict:
    return {"collectionId": collection, "data": [
        {"_id": doc["_id"], "display": doc["main"]["title"], "tagId": doc["tagId"]}]}


async def main() -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    print(f"Target: {BASE}  tenant={os.environ.get('KMS_TENANT')}  run={stamp}\n")

    listing = await server.get_creation_template()
    types = {e["content_type"] for e in listing["content_types"]}
    step(1, "get_creation_template", {"routineVisits", "subject"} <= types,
         f"{len(types)} creatable types")

    tag_title = f"[MCP smoke] Subject {stamp}"
    tag_doc = {"main": {"title": tag_title, "desc": rich("Created by the MCP staging smoke test.")}}
    preview = await server.preview_content_creation("subject", tag_doc)
    assert preview["resolution"]["status"] == "ready", json.dumps(preview, indent=1)[:2000]
    created_tag = await server.create_and_publish_content("subject", tag_doc, confirm_publish=True)
    tag = created_tag["content"]
    step(2, "create Subject tag", tag.get("kp_published_status") == "published",
         f"_id={tag['_id']} tagId={tag.get('tagId')}")

    dup = await server.preview_content_creation("subject", {"main": {"title": tag_title.upper()}})
    codes = [e["code"] for e in dup["errors"]]
    step(3, "duplicate tag is caught in preview", codes == ["tag_exists"], codes)

    upload = await server.upload_media_from_urls([SAMPLE_PDF], "pdf")
    step(4, "upload PDF by URL", len(upload["file_data"]) == 1 and not upload["failures"],
         upload["file_data"][0].get("publicUrl") if upload["file_data"] else upload["failures"])

    country = await first_tag("country", **{"main.title": "Bangladesh"})
    state = await first_tag("states", **{"tags.country.data._id": country["_id"]})
    district = await first_tag("districts", **{"tags.states.data._id": state["_id"]})
    stakeholder = await first_tag("stakeholder")
    # A person to tag: reuse one already tagged on an existing record.
    tagged = await server._client.get_data({
        "contentTypes": ["routineVisits"],
        "findQuery": {"tags.nooraUsers.data.0": {"$exists": True}},
        "projection": {"tags.nooraUsers": 1}, "limit": 1, "countData": False})
    person = ((tagged.get("data") or [{}])[0].get("tags", {}).get("nooraUsers", {})
              .get("data") or [None])[0]
    visit = {
        "main": {
            "title": f"[MCP smoke] Facility visit {stamp}",
            "date": datetime.now(timezone.utc).strftime("%Y-%m-%dT00:00:00.000Z"),
            "visitType": [{"value": "facilityVisit"}],
            "author": "MCP smoke test",
            "observationsUpdatesFromTheVisit": rich("Smoke-test observations."),
            "uploadPdf": upload["file_data"],
        },
        "tags": {
            "country": ref("country", country),
            "states": ref("states", state),
            "districts": ref("districts", district),
            "stakeholder": ref("stakeholder", stakeholder),
            "subject": {"collectionId": "subject", "data": [
                {"_id": tag["_id"], "display": tag["main"]["title"], "tagId": tag["tagId"]}]},
        },
    }
    if person:
        visit["tags"]["nooraUsers"] = {"collectionId": "nooraUsers", "data": [
            {"_id": person["_id"], "display": person["display"]}]}
    preview = await server.preview_content_creation("routineVisits", visit)
    assert preview["resolution"]["status"] == "ready", json.dumps(preview, indent=1)[:3000]
    created = await server.create_and_publish_content("routineVisits", visit, confirm_publish=True)
    rv = created["content"]
    step(5, "create Routine Visit (tags + person + PDF + rich text)",
         rv.get("kp_published_status") == "published", f"_id={rv['_id']}  {rv.get('source_url')}")

    change = {"main.author": "MCP smoke test (edited)",
              "main.nextSteps": rich("Follow up next month.")}
    up_preview = await server.preview_content_update("routineVisits", rv["_id"], change)
    assert up_preview["valid"], up_preview
    updated = await server.update_published_content(
        "routineVisits", rv["_id"], change, confirm_update=True)
    step(6, "update Routine Visit",
         updated["content"]["main"].get("author") == "MCP smoke test (edited)")

    renamed = await server.update_published_content(
        "subject", tag["_id"], {"main.title": tag_title + " (renamed)"}, confirm_update=True)
    step(7, "rename Subject tag", renamed["content"]["main"]["title"].endswith("(renamed)"))

    back = await server._client.get_data({
        "contentTypes": ["routineVisits"], "findQuery": {"_id": rv["_id"]},
        "projection": {"main": 1, "tags": 1, "kp_published_status": 1}, "limit": 1})
    doc = (back.get("data") or [{}])[0]
    ok = (doc.get("main", {}).get("author") == "MCP smoke test (edited)"
          and doc.get("main", {}).get("nextSteps", {}).get("allText") == "Follow up next month."
          and doc.get("main", {}).get("uploadPdf", [{}])[0].get("publicUrl")
          == upload["file_data"][0]["publicUrl"]
          and doc.get("tags", {}).get("subject", {}).get("data", [{}])[0].get("_id") == tag["_id"]
          and (not person or doc["tags"]["nooraUsers"]["data"][0]["_id"] == person["_id"]))
    step(8, "read back via getData", ok)

    print("\nCreated on staging (titles start with '[MCP smoke]'):")
    print(f"  subject        {tag['_id']}")
    print(f"  routineVisits  {rv['_id']}  {rv.get('source_url')}")


if __name__ == "__main__":
    asyncio.run(main())
