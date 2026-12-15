"""Create, read back and update one record of EVERY creatable type on a NON-prod KMS.

Builds each document straight from the creation registry (the same contract
get_creation_template serves), filling every field the form would show, so this
exercises every component shape against the real API:

- every content type (reports, routineVisits, successStory, ...) and every tag type
  (subject, facility, country, ...);
- for types whose form changes with a choice (Learning Reports' Type of Report,
  Learning & Sharing Sessions' Type of Session, Routine Visits' Visit Type), one record
  per choice value, so each conditional section is created at least once;
- one PDF and one image uploaded by URL and attached to every file field.

Each record is then read back with getData (every field sent must be stored, choices
must keep their value) and updated in place (title + one text-like field).

Records are titled "[MCP smoke] ..." so they are easy to find and remove. Requests are
throttled to stay under the API's 60 requests/minute limit, so a full run takes several
minutes. Same .env as staging_write_smoke.py; refuses a prod host.

    uv run python scripts/staging_all_types_smoke.py              # everything
    uv run python scripts/staging_all_types_smoke.py reports      # only these types
"""

from __future__ import annotations

import asyncio
import os
import sys
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Any

from dotenv import load_dotenv

load_dotenv(override=False)
BASE = os.environ.get("KMS_BASE_URL", "")
if "prod" in BASE or not BASE:
    sys.exit(f"Refusing to run: KMS_BASE_URL={BASE!r} is not a staging host.")

from dots_kms_mcp import server  # noqa: E402

SAMPLE_PDF = "https://www.w3.org/WAI/ER/tests/xhtml/testfiles/resources/pdf/dummy.pdf"
SAMPLE_IMAGE = "https://www.w3.org/Icons/w3c_home.png"
REQUESTS_PER_MINUTE = 50
TEXT_LIKE = {"TextInput", "SubtitleInput", "URLInput"}


class Throttled:
    """Wraps the KMS client so all calls share one requests-per-minute budget."""

    def __init__(self, inner: Any, per_minute: int) -> None:
        self._inner, self._per_minute, self._stamps = inner, per_minute, deque()
        self.calls = 0

    async def _wait(self) -> None:
        while True:
            now = time.monotonic()
            while self._stamps and now - self._stamps[0] > 60:
                self._stamps.popleft()
            if len(self._stamps) < self._per_minute:
                self._stamps.append(now)
                self.calls += 1
                return
            await asyncio.sleep(60 - (now - self._stamps[0]) + 0.1)

    def __getattr__(self, name: str) -> Any:
        target = getattr(self._inner, name)

        async def call(*args: Any, **kwargs: Any) -> Any:
            await self._wait()
            return await target(*args, **kwargs)

        return call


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


class Tags:
    """Existing published tags to reference, kept geographically consistent."""

    def __init__(self) -> None:
        self._cache: dict[str, dict] = {}

    async def _first(self, collection: str, **find: Any) -> dict | None:
        resp = await server._client.get_data({
            "contentTypes": [collection],
            "findQuery": {"kp_published_status": "published",
                          "main.title": {"$not": {"$regex": r"^\[MCP smoke\]"}}, **find},
            "projection": {"_id": 1, "main.title": 1, "tagId": 1},
            "limit": 1, "countData": False,
        })
        return (resp.get("data") or [None])[0]

    async def ref(self, collection: str) -> dict:
        if collection not in self._cache:
            self._cache[collection] = await self._lookup(collection)
        return self._cache[collection]

    async def _lookup(self, collection: str) -> dict:
        if collection == "nooraUsers":
            resp = await server._client.get_data({
                "contentTypes": ["routineVisits"],
                "findQuery": {"tags.nooraUsers.data.0": {"$exists": True}},
                "projection": {"tags.nooraUsers": 1}, "limit": 1, "countData": False})
            item = resp["data"][0]["tags"]["nooraUsers"]["data"][0]
            return {"collectionId": "nooraUsers",
                    "data": [{"_id": item["_id"], "display": item["display"]}]}
        doc = None
        if collection == "country":
            doc = await self._first("country", **{"main.title": "Bangladesh"})
        elif collection == "states":
            country = (await self.ref("country"))["data"][0]["_id"]
            doc = await self._first("states", **{"tags.country.data._id": country})
        elif collection == "districts":
            state = (await self.ref("states"))["data"][0]["_id"]
            doc = await self._first("districts", **{"tags.states.data._id": state})
        elif collection == "facility":
            district = (await self.ref("districts"))["data"][0]["_id"]
            doc = await self._first("facility", **{"tags.districts.data._id": district})
        doc = doc or await self._first(collection)
        if doc is None:
            raise SystemExit(f"No published {collection} tag to reference on this tenant.")
        return {"collectionId": collection, "data": [
            {"_id": doc["_id"], "display": doc["main"]["title"], "tagId": doc["tagId"]}]}


def variants(schema: Any) -> list[tuple[str | None, str | None]]:
    """(controller path, option value) pairs: one record per distinct form layout.

    Radio controllers: every option. Checkbox controllers: one option per distinct set
    of fields it reveals. No controller: a single record.
    """
    controllers = {r.show_when.path for r in schema.fields.values() if r.show_when}
    if not controllers:
        return [(None, None)]
    if len(controllers) > 1:
        raise SystemExit(f"{schema.content_type}: more than one controlling field")
    path = controllers.pop()
    rule = schema.fields[path]
    options = [value for value, _ in rule.options]
    if rule.component == "RadioList":
        return [(path, value) for value in options]
    seen: dict[frozenset, str] = {}
    for value in options:
        revealed = frozenset(p for p, r in schema.fields.items()
                             if r.show_when and value in r.show_when.any_of)
        seen.setdefault(revealed, value)
    return [(path, value) for value in seen.values()]


async def build(schema: Any, controller: str | None, choice: str | None, title: str,
                tags: Tags, files: dict[str, list]) -> dict:
    today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    main: dict[str, Any] = {}
    tag_values: dict[str, Any] = {}
    for path, rule in schema.fields.items():
        if not rule.writable:
            continue
        if rule.show_when and choice not in rule.show_when.any_of:
            continue
        section, key = path.split(".", 1)
        comp = rule.component
        if path == "main.title":
            value: Any = title
        elif comp in ("TextInput", "SubtitleInput"):
            value = "MCP smoke text"
        elif comp == "URLInput":
            value = "https://example.org/mcp-smoke"
        elif comp == "NumberInput":
            value = 7
        elif comp == "DatePicker":
            value = today.isoformat().replace("+00:00", ".000Z")
        elif comp == "DateRangePicker":
            value = [(today - timedelta(days=30)).isoformat().replace("+00:00", ".000Z"),
                     today.isoformat().replace("+00:00", ".000Z")]
        elif comp == "RadioList":
            value = {"value": choice if path == controller else rule.options[0][0]}
        elif comp == "CheckboxList":
            value = [{"value": choice if path == controller else rule.options[0][0]}]
        elif comp in ("LexicalTextEditor", "SummaryInput"):
            value = rich(f"MCP smoke: {key}.")
        elif comp == "ImageInput":
            value = files["image"]
        elif comp == "PDFInput":
            value = files["pdf"]
        elif comp == "LinkEmbedWithInput":
            value = {"url": "https://example.org/mcp-smoke"}
        elif comp in ("TagsInputSingle", "TagsInputMulti"):
            value = await tags.ref(rule.collection_id)
        else:
            raise SystemExit(f"{schema.content_type}.{path}: no sample for {comp}")
        (main if section == "main" else tag_values)[key] = value
    return {"main": main, "tags": tag_values} if tag_values else {"main": main}


def stored_problems(sent: dict, stored: dict) -> list[str]:
    problems = []
    for section in ("main", "tags"):
        for key, value in (sent.get(section) or {}).items():
            got = (stored.get(section) or {}).get(key)
            if got in (None, "", [], {}):
                problems.append(f"{section}.{key} missing")
            elif isinstance(value, dict) and "value" in value and got.get("value") != value["value"]:
                problems.append(f"{section}.{key} choice {got.get('value')!r}")
    return problems


async def run_one(content_type: str, schema: Any, controller: str | None, choice: str | None,
                  stamp: str, tags: Tags, files: dict[str, list]) -> tuple[bool, str]:
    label = content_type + (f" [{choice}]" if choice else "")
    title = f"[MCP smoke] {label} {stamp}"
    document = await build(schema, controller, choice, title, tags, files)
    preview = await server.preview_content_creation(content_type, document)
    if preview["resolution"]["status"] != "ready":
        errs = "; ".join(f"{e['path']} {e['code']}" for e in preview["errors"])
        return False, f"{label}: preview {preview['resolution']['status']}: {errs}"
    created = await server.create_and_publish_content(content_type, document, confirm_publish=True)
    doc_id = created["content"]["_id"]

    back = await server._client.get_data({
        "contentTypes": [content_type], "findQuery": {"_id": doc_id},
        "projection": {"main": 1, "tags": 1, "kp_published_status": 1}, "limit": 1})
    stored = (back.get("data") or [{}])[0]
    problems = stored_problems(document, stored)
    if stored.get("kp_published_status") != "published":
        problems.append("not published")

    change: dict[str, Any] = {"main.title": title + " (updated)"}
    text_field = next((p for p, r in schema.fields.items()
                       if r.component in TEXT_LIKE and p in {f"main.{k}" for k in document["main"]}),
                      None)
    if text_field:
        change[text_field] = ("https://example.org/mcp-smoke-updated"
                              if schema.fields[text_field].component == "URLInput"
                              else "MCP smoke text (updated)")
    updated = await server.update_published_content(content_type, doc_id, change,
                                                    confirm_update=True)
    for path, value in change.items():
        if updated["content"]["main"].get(path.split(".", 1)[1]) != value:
            problems.append(f"update of {path} not applied")
    fields = len(document["main"]) + len(document.get("tags", {}))
    detail = f"{label}: {doc_id} ({fields} fields)"
    return not problems, detail + ("" if not problems else "  PROBLEMS: " + ", ".join(problems))


async def main() -> None:
    server._client = Throttled(server._client, REQUESTS_PER_MINUTE)
    registry = server._create_registry
    only = set(sys.argv[1:])
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    print(f"Target: {BASE}  run={stamp}  types={'all' if not only else sorted(only)}\n")

    pdf = await server.upload_media_from_urls([SAMPLE_PDF], "pdf")
    image = await server.upload_media_from_urls([SAMPLE_IMAGE], "image")
    if not (pdf["file_data"] and image["file_data"]):
        raise SystemExit(f"Upload failed: {pdf['failures']} {image['failures']}")
    files = {"pdf": pdf["file_data"], "image": image["file_data"]}
    print("[PASS] uploaded sample PDF and image\n")

    tags = Tags()
    results: list[tuple[bool, str]] = []
    ordered = sorted(registry.content_types.items(), key=lambda kv: (kv[1].kind, kv[0]))
    for content_type, schema in ordered:
        if only and content_type not in only:
            continue
        for controller, choice in variants(schema):
            try:
                ok, detail = await run_one(content_type, schema, controller, choice,
                                           stamp, tags, files)
            except Exception as exc:  # report and keep going
                ok, detail = False, f"{content_type} [{choice}]: {type(exc).__name__}: {exc}"
            results.append((ok, f"{schema.kind:7} {detail}"))
            print(f"[{'PASS' if ok else 'FAIL'}] {results[-1][1]}", flush=True)

    passed = sum(ok for ok, _ in results)
    print(f"\n{passed}/{len(results)} passed, {server._client.calls} API calls.")
    sys.exit(0 if passed == len(results) else 1)


if __name__ == "__main__":
    asyncio.run(main())
