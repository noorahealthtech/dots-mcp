"""Validate content creation payloads against the explicit creation registry."""

from __future__ import annotations

import copy
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable
from urllib.parse import urlparse

from .create_schema import ContentCreateSchema, CreateSchemaRegistry, FieldRule
from .getdata_client import KmsClientProtocol

MEDIA_REQUIRED_KEYS = {
    "name",
    "bucket",
    "contentType",
    "size",
    "publicUrl",
    "originalFilename",
    "mediaHost",
}


@dataclass(frozen=True)
class ValidationIssue:
    path: str
    code: str
    message: str


@dataclass(frozen=True)
class ValidationResult:
    valid: bool
    commit_ready: bool
    document: dict[str, Any]
    errors: tuple[ValidationIssue, ...]
    warnings: tuple[ValidationIssue, ...]


def _issue(path: str, code: str, message: str) -> ValidationIssue:
    return ValidationIssue(path=path, code=code, message=message)


def _field_values(document: dict[str, Any]) -> dict[str, Any]:
    values: dict[str, Any] = {}
    for prefix in ("main", "tags"):
        section = document.get(prefix)
        if section is None:
            continue
        if not isinstance(section, dict):
            values[prefix] = section
            continue
        for key, value in section.items():
            values[f"{prefix}.{key}"] = value
    for key, value in document.items():
        if key not in {"main", "tags"}:
            values[key] = value
    return values


def _missing(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    return isinstance(value, (list, dict, tuple)) and not value


def _valid_url(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    parsed = urlparse(value)
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def _parse_date(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed


def _validate_text(path: str, value: Any, rule: FieldRule) -> list[ValidationIssue]:
    if isinstance(value, str):
        return []
    return [_issue(path, "invalid_text", f"{rule.component} requires a string")]


def _validate_url(path: str, value: Any, rule: FieldRule) -> list[ValidationIssue]:
    if _valid_url(value):
        return []
    return [_issue(path, "invalid_url", "URLInput requires an http or https URL")]


def _validate_number(path: str, value: Any, rule: FieldRule) -> list[ValidationIssue]:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return []
    return [_issue(path, "invalid_number", "NumberInput requires a JSON number")]


def _validate_date(path: str, value: Any, rule: FieldRule) -> list[ValidationIssue]:
    if _parse_date(value) is not None:
        return []
    return [
        _issue(
            path,
            "invalid_date",
            "DatePicker requires a timezone-bearing ISO 8601 date-time",
        )
    ]


def _validate_date_range(
    path: str, value: Any, rule: FieldRule
) -> list[ValidationIssue]:
    if not isinstance(value, list) or len(value) != 2:
        return [
            _issue(
                path,
                "invalid_date_range",
                "DateRangePicker requires exactly two date-times",
            )
        ]
    start, end = (_parse_date(item) for item in value)
    if start is None or end is None:
        return [
            _issue(
                path,
                "invalid_date_range",
                "DateRangePicker requires timezone-bearing ISO 8601 date-times",
            )
        ]
    if start > end:
        return [
            _issue(
                path,
                "reversed_date_range",
                "DateRangePicker start must not be after end",
            )
        ]
    return []


def _choice_value(value: Any) -> str | None:
    """The option key of a choice object; ``display`` is optional (filled in later)."""
    if not isinstance(value, dict) or not set(value) <= {"value", "display", "reactKey"}:
        return None
    choice_value = value.get("value")
    display = value.get("display", "")
    if not isinstance(choice_value, str) or not isinstance(display, str):
        return None
    return choice_value


def _validate_choices(
    path: str, items: list[Any], rule: FieldRule
) -> list[ValidationIssue]:
    parsed = [_choice_value(item) for item in items]
    if any(item is None for item in parsed):
        return [
            _issue(
                path,
                "invalid_choice_shape",
                f"{rule.component} choices are objects with a string value "
                "(and optionally its display label)",
            )
        ]
    if not rule.options:
        return [
            _issue(
                path,
                "choice_options_unconfigured",
                f"Legal options for {rule.component} are not configured",
            )
        ]
    legal = {value for value, _ in rule.options}
    unknown = [item for item in parsed if item not in legal]
    if unknown:
        return [
            _issue(
                path,
                "unknown_choice",
                f"{', '.join(map(str, unknown))} is not a legal value; choose from "
                + ", ".join(f"{v} ({d.strip()})" for v, d in rule.options),
            )
        ]
    return []


def _canonical_choices(value: Any, rule: FieldRule) -> Any:
    """Rewrite valid choice objects to the template's exact ``{value, display}``.

    Template labels sometimes carry trailing spaces ("Needs Finding "); the stored
    option must match the template exactly or the platform shows an unknown option.
    """
    labels = dict(rule.options)
    if isinstance(value, dict):
        return {"value": value["value"], "display": labels[value["value"]]}
    return [{"value": item["value"], "display": labels[item["value"]]} for item in value]


def _validate_radio(path: str, value: Any, rule: FieldRule) -> list[ValidationIssue]:
    if not isinstance(value, dict):
        return [
            _issue(path, "invalid_choice_shape", "RadioList requires one choice object")
        ]
    return _validate_choices(path, [value], rule)


def _validate_checkbox(
    path: str, value: Any, rule: FieldRule
) -> list[ValidationIssue]:
    if not isinstance(value, list):
        return [
            _issue(
                path,
                "invalid_choice_shape",
                "CheckboxList requires an array of choice objects",
            )
        ]
    return _validate_choices(path, value, rule)


# Tag collections that are user profiles rather than content types. The platform
# stores them as {_id, display: <person's name>} with no tagId, and they are looked up
# through the users endpoint rather than getData.
PROFILE_TAG_COLLECTIONS = {"nooraUsers"}


def _tag_schema_issue(path: str, rule: FieldRule) -> ValidationIssue | None:
    expected_cardinality = (
        "single" if rule.component == "TagsInputSingle" else "multi"
    )
    if not isinstance(rule.collection_id, str) or not rule.collection_id.strip():
        return _issue(
            path,
            "invalid_tag_schema",
            f"{rule.component} requires a non-empty registry collection_id",
        )
    if rule.cardinality != expected_cardinality:
        return _issue(
            path,
            "invalid_tag_schema",
            f"{rule.component} requires {expected_cardinality} cardinality",
        )
    return None


def _validate_tag(path: str, value: Any, rule: FieldRule) -> list[ValidationIssue]:
    if not isinstance(value, dict) or not isinstance(value.get("data"), list):
        return [_issue(path, "invalid_tag", f"{rule.component} requires a tag object")]
    if value.get("collectionId") != rule.collection_id:
        return [
            _issue(
                path,
                "tag_collection_mismatch",
                f"collectionId must be {rule.collection_id}",
            )
        ]
    data = value["data"]
    if rule.cardinality == "single" and len(data) != 1:
        return [
            _issue(path, "invalid_tag_count", "TagsInputSingle requires one tag")
        ]
    is_profile = rule.collection_id in PROFILE_TAG_COLLECTIONS
    keys = ("_id", "display") if is_profile else ("_id", "display", "tagId")
    issues: list[ValidationIssue] = []
    for index, item in enumerate(data):
        item_path = f"{path}.data[{index}]"
        if not isinstance(item, dict) or any(
            not isinstance(item.get(key), str) or not item[key] for key in keys
        ):
            issues.append(
                _issue(
                    item_path,
                    "invalid_tag",
                    "A person tag requires non-empty _id and display (their name)"
                    if is_profile
                    else "Tag requires non-empty _id, display, and tagId strings",
                )
            )
    return issues


def _collect_lexical_text(node: Any) -> str | None:
    if not isinstance(node, dict):
        return None
    if "text" in node:
        return node["text"] if isinstance(node["text"], str) else None
    children = node.get("children", [])
    if not isinstance(children, list):
        return None
    parts: list[str] = []
    for child in children:
        text = _collect_lexical_text(child)
        if text is None:
            return None
        parts.append(text)
    return "".join(parts)


def _normalize_text(value: str) -> str:
    return " ".join(value.split())


def _validate_rich_text(
    path: str, value: Any, rule: FieldRule
) -> list[ValidationIssue]:
    if (
        not isinstance(value, dict)
        or value.get("isLexical") is not True
        or not isinstance(value.get("allText"), str)
        or not isinstance(value.get("editorState"), dict)
    ):
        return [
            _issue(
                path,
                "invalid_rich_text",
                f"{rule.component} requires {{isLexical: true, allText, editorState}}",
            )
        ]
    root = value["editorState"].get("root")
    if not isinstance(root, dict) or not isinstance(root.get("children"), list):
        return [_issue(path, "invalid_lexical_root", "Lexical root is malformed")]
    blocks: list[str] = []
    for child in root["children"]:
        text = _collect_lexical_text(child)
        if text is None:
            return [_issue(path, "invalid_lexical_root", "Lexical root is malformed")]
        blocks.append(text)
    extracted = _normalize_text(" ".join(blocks))
    if extracted != _normalize_text(value["allText"]):
        return [
            _issue(
                path,
                "rich_text_mismatch",
                "allText must agree with the Lexical editor text",
            )
        ]
    return []


def _validate_media(path: str, value: Any, rule: FieldRule) -> list[ValidationIssue]:
    if not isinstance(value, list):
        return [_issue(path, "invalid_media", f"{rule.component} requires an array")]
    issues: list[ValidationIssue] = []
    for index, item in enumerate(value):
        if not isinstance(item, dict) or not MEDIA_REQUIRED_KEYS.issubset(item):
            issues.append(
                _issue(
                    f"{path}[{index}]",
                    "invalid_media",
                    "Media entry is missing successful-upload fields",
                )
            )
    return issues


def _validate_link(path: str, value: Any, rule: FieldRule) -> list[ValidationIssue]:
    if isinstance(value, dict) and _valid_url(value.get("url")):
        return []
    return [
        _issue(
            path,
            "invalid_link",
            "LinkEmbedWithInput requires an object with an http or https url",
        )
    ]


def _validate_non_writable(
    path: str, value: Any, rule: FieldRule
) -> list[ValidationIssue]:
    return [_issue(path, "not_writable", f"{rule.component} cannot be supplied")]


ComponentValidator = Callable[[str, Any, FieldRule], list[ValidationIssue]]

COMPONENT_VALIDATORS: dict[str, ComponentValidator] = {
    "TitleInput": _validate_text,
    "TextInput": _validate_text,
    "SubtitleInput": _validate_text,
    "SummaryInput": _validate_rich_text,
    "URLInput": _validate_url,
    "NumberInput": _validate_number,
    "DatePicker": _validate_date,
    "DateRangePicker": _validate_date_range,
    "RadioList": _validate_radio,
    "CheckboxList": _validate_checkbox,
    "TagsInputSingle": _validate_tag,
    "TagsInputMulti": _validate_tag,
    "LexicalTextEditor": _validate_rich_text,
    "PDFInput": _validate_media,
    "ImageInput": _validate_media,
    "LinkEmbedWithInput": _validate_link,
    "StaticRichText": _validate_non_writable,
    "Repeater": _validate_non_writable,
}


def _schema_coverage_issue(schema: ContentCreateSchema) -> ValidationIssue:
    missing = ", ".join(schema.missing_contract) or "unspecified contract details"
    return _issue(
        "content_type",
        "schema_incomplete",
        f"{schema.content_type} is not commit-ready: {missing}",
    )


async def _verify_tags(
    references: dict[str, list[tuple[str, dict[str, Any]]]],
    client: KmsClientProtocol,
) -> list[ValidationIssue]:
    issues: list[ValidationIssue] = []
    for collection_id, collection_references in references.items():
        ids = list(dict.fromkeys(item["_id"] for _, item in collection_references))
        is_profile = collection_id in PROFILE_TAG_COLLECTIONS
        if is_profile:
            documents: Any = await client.get_users(collection_id, ids)
        else:
            response = await client.get_data(
                {
                    "contentTypes": [collection_id],
                    "findQuery": {"_id": {"$in": ids}},
                    "projection": {"_id": 1, "main.title": 1, "tagId": 1},
                    "limit": len(ids),
                    "countData": False,
                }
            )
            documents = response.get("data") if isinstance(response, dict) else None
        by_id = {
            document.get("_id"): document
            for document in documents or []
            if isinstance(document, dict) and isinstance(document.get("_id"), str)
        }
        for path, requested in collection_references:
            stored = by_id.get(requested["_id"])
            if stored is None:
                issues.append(
                    _issue(
                        path,
                        "tag_not_found",
                        f"No {collection_id} tag has _id {requested['_id']}; look it up "
                        "with resolve_tag or search_knowledge",
                    )
                )
                continue
            if is_profile:
                stored_title = stored.get("name")
                stored_tag_id = requested.get("tagId")  # people have no slug
            else:
                main = stored.get("main")
                stored_title = main.get("title") if isinstance(main, dict) else None
                stored_tag_id = stored.get("tagId")
            if stored_title != requested["display"]:
                issues.append(
                    _issue(
                        path,
                        "tag_display_mismatch",
                        f"display must be the stored title {stored_title!r}",
                    )
                )
            if stored_tag_id != requested.get("tagId"):
                issues.append(
                    _issue(
                        path,
                        "tag_id_mismatch",
                        f"tagId must be the stored tagId {stored_tag_id!r}",
                    )
                )
    return issues


def _escape_regex(text: str) -> str:
    return "".join("\\" + ch if ch in ".^$*+?()[]{}|\\/" else ch for ch in text)


async def _existing_tags_with_title(
    content_type: str, title: str, client: KmsClientProtocol
) -> list[dict[str, Any]]:
    """Published tags in ``content_type`` whose title equals ``title`` (any case).

    The platform derives ``tagId`` from the title and rejects a second published tag
    with the same tagId (E11000), so a near-identical title is a real collision.
    """
    response = await client.get_data(
        {
            "contentTypes": [content_type],
            "findQuery": {
                "main.title": {"$regex": f"^\\s*{_escape_regex(title.strip())}\\s*$",
                               "$options": "i"},
                "kp_published_status": "published",
            },
            "projection": {"_id": 1, "main.title": 1, "tagId": 1},
            "limit": 5,
            "countData": False,
        }
    )
    documents = response.get("data") if isinstance(response, dict) else None
    return [doc for doc in documents or [] if isinstance(doc, dict)]


def _choice_values(value: Any) -> set[str]:
    if isinstance(value, dict) and isinstance(value.get("value"), str):
        return {value["value"]}
    if isinstance(value, list):
        return {
            item["value"]
            for item in value
            if isinstance(item, dict) and isinstance(item.get("value"), str)
        }
    return set()


def _is_visible(rule: FieldRule, values: dict[str, Any]) -> bool:
    if rule.show_when is None:
        return True
    return bool(_choice_values(values.get(rule.show_when.path)) & set(rule.show_when.any_of))


def _check_field(
    path: str,
    value: Any,
    schema: ContentCreateSchema,
    invalid_tag_paths: set[str],
    errors: list[ValidationIssue],
    tag_references: dict[str, list[tuple[str, dict[str, Any]]]],
) -> Any:
    """Validate one supplied field; returns the (possibly canonicalised) value."""
    if path.split(".", 1)[0] not in {"main", "tags"}:
        errors.append(_issue(path, "unknown_path", "Only main.* and tags.* fields can be sent"))
        return value
    rule = schema.fields.get(path)
    if rule is None:
        errors.append(
            _issue(
                path,
                "unknown_path",
                f"{schema.content_type} has no field {path}; see get_creation_template",
            )
        )
        return value
    if path in invalid_tag_paths:
        return value
    if not rule.writable:
        errors.append(_issue(path, "not_writable", f"{rule.component} cannot be supplied"))
        return value
    validator = COMPONENT_VALIDATORS.get(rule.component)
    if validator is None:
        errors.append(
            _issue(path, "unsupported_component", f"No validator exists for {rule.component}")
        )
        return value
    component_issues = validator(path, value, rule)
    errors.extend(component_issues)
    if component_issues:
        return value
    if rule.component in {"RadioList", "CheckboxList"}:
        return _canonical_choices(value, rule)
    if rule.component in {"TagsInputSingle", "TagsInputMulti"}:
        if rule.collection_id in PROFILE_TAG_COLLECTIONS:
            value = {
                "collectionId": value["collectionId"],
                "data": [{"_id": i["_id"], "display": i["display"]} for i in value["data"]],
            }
        for index, item in enumerate(value["data"]):
            tag_references.setdefault(rule.collection_id or "", []).append(
                (f"{path}.data[{index}]", item)
            )
    return value


def _tag_schema_issues(schema: ContentCreateSchema) -> tuple[list[ValidationIssue], set[str]]:
    errors: list[ValidationIssue] = []
    invalid: set[str] = set()
    for path, rule in schema.fields.items():
        if rule.component not in {"TagsInputSingle", "TagsInputMulti"}:
            continue
        issue = _tag_schema_issue(path, rule)
        if issue is not None:
            errors.append(issue)
            invalid.add(path)
    return errors, invalid


def _set_value(document: dict[str, Any], path: str, value: Any) -> None:
    section, _, key = path.partition(".")
    if key and isinstance(document.get(section), dict):
        document[section][key] = value


def _unknown_type(content_type: str) -> ValidationIssue:
    return _issue(
        "content_type",
        "unknown_content_type",
        f"No creation schema is configured for {content_type}",
    )


async def validate_create_document(
    content_type: str,
    document: dict[str, Any],
    registry: CreateSchemaRegistry,
    client: KmsClientProtocol,
    require_commit_ready: bool = False,
) -> ValidationResult:
    """Validate and verify a candidate without mutating caller-owned data."""
    candidate = copy.deepcopy(document)
    schema = registry.content_types.get(content_type)
    if schema is None:
        return ValidationResult(False, False, candidate, (_unknown_type(content_type),), ())

    errors: list[ValidationIssue] = []
    warnings: list[ValidationIssue] = []
    if not schema.commit_ready:
        coverage_issue = _schema_coverage_issue(schema)
        if require_commit_ready:
            errors.append(coverage_issue)
        else:
            warnings.append(coverage_issue)

    schema_errors, invalid_tag_paths = _tag_schema_issues(schema)
    errors.extend(schema_errors)

    values = _field_values(candidate)
    tag_references: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    for path, value in values.items():
        fixed = _check_field(path, value, schema, invalid_tag_paths, errors, tag_references)
        if fixed is not value:
            _set_value(candidate, path, fixed)
            values[path] = fixed

    for path, rule in schema.fields.items():
        visible = _is_visible(rule, values)
        supplied = path in values and not _missing(values[path])
        if rule.required and visible and not supplied:
            errors.append(_issue(path, "required", "Required field is missing or empty"))
        if supplied and not visible and rule.show_when is not None:
            errors.append(
                _issue(
                    path,
                    "field_hidden",
                    f"Only shown when {rule.show_when.path} is one of "
                    f"{', '.join(rule.show_when.any_of)}; remove it",
                )
            )

    for requirement in schema.conditional_requirements:
        if values.get(requirement.path) != requirement.equals:
            continue
        for required_path in requirement.require:
            if required_path not in values or _missing(values[required_path]):
                errors.append(
                    _issue(
                        required_path,
                        "conditionally_required",
                        f"Field is required when {requirement.path} matches",
                    )
                )

    if not errors:
        errors.extend(await _verify_tags(tag_references, client))
    title = values.get("main.title")
    if not errors and schema.kind == "tag" and isinstance(title, str):
        existing = await _existing_tags_with_title(content_type, title, client)
        if existing:
            ref = existing[0]
            errors.append(
                _issue(
                    "main.title",
                    "tag_exists",
                    f"A published {content_type} tag already exists with this title: "
                    f"_id={ref.get('_id')}, display={(ref.get('main') or {}).get('title')!r}, "
                    f"tagId={ref.get('tagId')!r}. Reuse it instead of creating a duplicate.",
                )
            )
    valid = not errors
    return ValidationResult(
        valid=valid,
        commit_ready=valid and schema.commit_ready,
        document=candidate,
        errors=tuple(errors),
        warnings=tuple(warnings),
    )


async def validate_update(
    content_type: str,
    content_id: str,
    set_fields: dict[str, Any],
    registry: CreateSchemaRegistry,
    client: KmsClientProtocol,
    require_commit_ready: bool = False,
) -> ValidationResult:
    """Validate a quickUpdateContent ``$set`` against the registry and the stored doc.

    Each key is a full dot path (``main.title``, ``tags.facility``). A value of None
    clears an optional field. The document must exist and be published, because the
    API only updates published documents in place.
    """
    candidate = copy.deepcopy(set_fields) if isinstance(set_fields, dict) else set_fields
    schema = registry.content_types.get(content_type)
    if schema is None:
        return ValidationResult(False, False, {"$set": candidate}, (_unknown_type(content_type),), ())
    if not isinstance(candidate, dict) or not candidate:
        issue = _issue("$set", "empty_update", "Name at least one field to change")
        return ValidationResult(False, False, {"$set": candidate}, (issue,), ())

    errors: list[ValidationIssue] = []
    warnings: list[ValidationIssue] = []
    if not schema.commit_ready:
        # Same fail-closed rule as creates: an unconfirmed field contract may preview,
        # never write.
        coverage_issue = _schema_coverage_issue(schema)
        if require_commit_ready:
            errors.append(coverage_issue)
        else:
            warnings.append(coverage_issue)
    schema_errors, invalid_tag_paths = _tag_schema_issues(schema)
    errors.extend(schema_errors)
    tag_references: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    for path, value in list(candidate.items()):
        rule = schema.fields.get(path)
        if value is None:
            if rule is None:
                errors.append(_issue(path, "unknown_path", f"{content_type} has no field {path}"))
            elif rule.required:
                errors.append(_issue(path, "required", "A required field cannot be cleared"))
            elif not rule.writable:
                errors.append(_issue(path, "not_writable", f"{rule.component} cannot be supplied"))
            continue
        if rule is not None and rule.required and _missing(value):
            errors.append(_issue(path, "required", "A required field cannot be emptied"))
            continue
        fixed = _check_field(path, value, schema, invalid_tag_paths, errors, tag_references)
        candidate[path] = fixed

    if not errors:
        response = await client.get_data(
            {
                "contentTypes": [content_type],
                "findQuery": {"_id": content_id},
                "projection": {"_id": 1, "main.title": 1, "kp_published_status": 1},
                "limit": 1,
                "countData": False,
            }
        )
        documents = response.get("data") if isinstance(response, dict) else None
        stored = documents[0] if documents else None
        if not isinstance(stored, dict):
            errors.append(
                _issue("content_id", "content_not_found", f"No {content_type} has _id {content_id}")
            )
        elif stored.get("kp_published_status") != "published":
            errors.append(
                _issue(
                    "content_id",
                    "not_published",
                    "Only published documents can be updated "
                    f"(status is {stored.get('kp_published_status')!r})",
                )
            )
    if not errors:
        errors.extend(await _verify_tags(tag_references, client))
    valid = not errors
    return ValidationResult(
        valid=valid,
        commit_ready=valid and schema.commit_ready,
        document={"$set": candidate},
        errors=tuple(errors),
        warnings=tuple(warnings),
    )
