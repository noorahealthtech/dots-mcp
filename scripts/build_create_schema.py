"""Regenerate the content-creation registry from the platform's templates.

Live (reads KMS_AUTH_TOKEN / KMS_TENANT / KMS_BASE_URL from the env or .env):

    uv run python scripts/build_create_schema.py --out src/dots_kms_mcp/data/kms_create_schema.default.json

From a saved summary or raw template dump (no network):

    uv run python scripts/build_create_schema.py --from-summary tmp/summary.json --out ...
    uv run python scripts/build_create_schema.py --from-templates tmp/getAllTpls.json --out ...

The templates are the same ones the web app renders its create forms from
(GET /api/tpl/getAllTpls), so the registry's required fields, choice options and
display conditions match what a person filling the form would see.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

import httpx

from dots_kms_mcp.settings import Settings
from dots_kms_mcp.template_registry import build_registry, extract_template_fields

TEMPLATES_PATH = "/api/tpl/getAllTpls"


def _fetch_templates(settings: Settings) -> list:
    if not (settings.token and settings.tenant):
        sys.exit("KMS_AUTH_TOKEN and KMS_TENANT are required to fetch templates live.")
    response = httpx.get(
        settings.base_url.rstrip("/") + TEMPLATES_PATH,
        headers={"x-auth-token": settings.token, "tenant": settings.tenant},
        timeout=settings.timeout,
    )
    if response.status_code != 200:
        sys.exit(f"getAllTpls failed with HTTP {response.status_code}: {response.text[:300]}")
    data = response.json()
    if not isinstance(data, list):
        sys.exit("getAllTpls returned an unexpected shape (expected an array).")
    return data


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--from-summary", help="summary JSON ({type: {seg, fields}})")
    source.add_argument("--from-templates", help="raw getAllTpls JSON array")
    parser.add_argument("--out", required=True, help="where to write the registry JSON")
    parser.add_argument("--version", default=date.today().isoformat())
    args = parser.parse_args()

    if args.from_summary:
        summary = json.loads(Path(args.from_summary).read_text(encoding="utf-8"))
    else:
        if args.from_templates:
            templates = json.loads(Path(args.from_templates).read_text(encoding="utf-8"))
        else:
            templates = _fetch_templates(Settings.from_env())
        summary = extract_template_fields(templates)

    registry = build_registry(summary, args.version)
    Path(args.out).write_text(
        json.dumps(registry, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    for content_type, entry in registry["content_types"].items():
        state = "ready" if entry["commit_ready"] else f"NOT ready: {entry['missing_contract']}"
        print(f"{entry['kind']:7} {content_type:32} {len(entry['fields']):3} fields  {state}",
              file=sys.stderr)


if __name__ == "__main__":
    main()
