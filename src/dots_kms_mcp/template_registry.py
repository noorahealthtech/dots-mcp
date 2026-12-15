"""Build the content-creation registry from the platform's own templates.

The KMS web app renders every create form from ``GET /api/tpl/getAllTpls``. Each
template is a nested tree of blocks; every input block carries ``comp`` (the component
type), ``valuePath`` (where its value lives), ``isRequired`` and, for choice fields,
``props.options``. Blocks (or whole sections) can carry ``displayConditions``, which
make a field visible only when a choice field holds one of a set of values.

This module turns that tree into the registry format read by ``create_schema.py`` so
the registry tracks the live templates instead of being curated by hand. It has two
stages, so either can be tested on its own:

1. ``extract_template_fields(templates)`` — raw ``getAllTpls`` array -> per content
   type summary ``{seg, fields: [{path, comp, req?, options?, tagType?, showWhen?}]}``.
2. ``build_registry(summary, version)`` — summary -> registry JSON object.
"""

from __future__ import annotations

from typing import Any

# Template segments we can write to: "publishing" = content records,
# "collections" = tag types (country, subject, facility, ...).
SEGMENT_KINDS = {"publishing": "content", "collections": "tag"}

TAG_COMPONENTS = {"TagsInputSingle": "single", "TagsInputMulti": "multi"}
# Components that hold no value and must never be sent.
NON_WRITABLE_COMPONENTS = {"StaticRichText"}


def _condition(raw: Any) -> dict[str, Any] | None:
    """Translate one ``displayConditions`` list into ``{path, anyOf}``.

    Only the shape the templates actually use is supported: a single
    ``SOME_EXACT`` condition on ``<choiceField>.value``. Anything else returns None
    and the caller records it as unsupported rather than guessing.
    """
    if not isinstance(raw, list) or not raw:
        return None
    if len(raw) != 1 or not isinstance(raw[0], dict):
        return {"unsupported": True}
    cond = raw[0]
    value_path = cond.get("valuePath")
    values = cond.get("value")
    if (
        cond.get("operator") != "SOME_EXACT"
        or not isinstance(value_path, str)
        or not value_path.endswith(".value")
        or not isinstance(values, list)
    ):
        return {"unsupported": True}
    return {"path": value_path[: -len(".value")], "anyOf": [str(v) for v in values]}


def _walk(node: Any, inherited: dict[str, Any] | None, out: list[dict[str, Any]]) -> None:
    if isinstance(node, list):
        for item in node:
            _walk(item, inherited, out)
        return
    if not isinstance(node, dict):
        return

    own = _condition(node.get("displayConditions"))
    show_when = own or inherited

    comp = node.get("comp")
    value_path = node.get("valuePath")
    if isinstance(comp, str) and isinstance(value_path, str) and value_path:
        props = node.get("props") if isinstance(node.get("props"), dict) else {}
        field: dict[str, Any] = {"path": value_path, "comp": comp}
        if node.get("isRequired") or props.get("isRequired"):
            field["req"] = True
        options = props.get("options", node.get("options"))
        if isinstance(options, list):
            field["options"] = [
                f"{opt.get('value')}={opt.get('display')}"
                for opt in options
                if isinstance(opt, dict) and isinstance(opt.get("value"), str)
            ]
        if comp in TAG_COMPONENTS:
            field["tagType"] = value_path.split(".", 1)[1] if "." in value_path else None
        if show_when:
            field["showWhen"] = show_when
        out.append(field)

    for key, value in node.items():
        if key == "displayConditions":
            continue
        _walk(value, show_when, out)


def extract_template_fields(templates: list[dict[str, Any]]) -> dict[str, Any]:
    """Raw ``getAllTpls`` response -> ``{contentType: {seg, fields}}``."""
    summary: dict[str, Any] = {}
    for template in templates:
        if not isinstance(template, dict):
            continue
        general = template.get("general") if isinstance(template.get("general"), dict) else {}
        segment = general.get("segment")
        content_type = template.get("kp_content_type")
        if segment not in SEGMENT_KINDS or not isinstance(content_type, str):
            continue
        fields: list[dict[str, Any]] = []
        _walk(template.get("kp_templates"), None, fields)
        # A path can appear twice (e.g. a display-only title block); keep the first.
        seen: set[str] = set()
        unique = []
        for field in fields:
            if field["path"] in seen:
                continue
            seen.add(field["path"])
            unique.append(field)
        summary[content_type] = {"seg": segment, "fields": unique}
    return summary


def _parse_option(raw: str) -> dict[str, str]:
    value, _, display = raw.partition("=")
    return {"value": value, "display": display}


def build_registry(summary: dict[str, Any], version: str) -> dict[str, Any]:
    """Summary -> registry JSON (the shape ``create_schema.load_create_schema`` reads)."""
    content_types: dict[str, Any] = {}
    for content_type, entry in sorted(summary.items()):
        kind = SEGMENT_KINDS.get(entry.get("seg"))
        if kind is None:
            continue
        missing: list[str] = []
        fields: dict[str, Any] = {}
        for raw in entry.get("fields", []):
            path = raw["path"]
            if not path.startswith(("main.", "tags.")):
                missing.append(f"unsupported_path:{path}")
                continue
            comp = raw["comp"]
            rule: dict[str, Any] = {
                "component": comp,
                "required": bool(raw.get("req")) and comp not in NON_WRITABLE_COMPONENTS,
                "writable": comp not in NON_WRITABLE_COMPONENTS,
            }
            if comp in TAG_COMPONENTS:
                rule["cardinality"] = TAG_COMPONENTS[comp]
                rule["collection_id"] = raw.get("tagType") or path.split(".", 1)[1]
            if comp in ("RadioList", "CheckboxList"):
                rule["options"] = [_parse_option(o) for o in raw.get("options", [])]
                if not rule["options"]:
                    missing.append(f"choice_options:{path}")
            show_when = raw.get("showWhen")
            if isinstance(show_when, dict):
                if show_when.get("unsupported"):
                    missing.append(f"display_condition:{path}")
                else:
                    rule["show_when"] = {
                        "path": show_when["path"],
                        "any_of": list(show_when["anyOf"]),
                    }
            fields[path] = rule
        title = fields.get("main.title")
        if title is not None:
            # The API never generates a title; it is always required on create.
            title["required"] = True
        else:
            missing.append("title_field")
        for path, rule in fields.items():
            cond = rule.get("show_when")
            if cond and cond["path"] not in fields:
                missing.append(f"display_condition_target:{path}")
        content_types[content_type] = {
            "kind": kind,
            "commit_ready": not missing,
            "missing_contract": missing,
            "fields": fields,
            "conditional_requirements": [],
        }
    return {"version": version, "content_types": content_types}
