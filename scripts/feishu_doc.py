#!/usr/bin/env python3
"""Small Feishu/Lark docx updater with no third-party dependencies."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
ENV_PATH = ROOT / ".env"


BLOCK_TEXT = 2
BLOCK_HEADING_1 = 3
BLOCK_HEADING_2 = 4
BLOCK_HEADING_3 = 5
BLOCK_HEADING_4 = 6
BLOCK_HEADING_5 = 7
BLOCK_HEADING_6 = 8
BLOCK_BULLET = 12
BLOCK_ORDERED = 13
BLOCK_CODE = 14
BLOCK_QUOTE = 15


class FeishuError(RuntimeError):
    pass


def load_dotenv(path: Path = ENV_PATH) -> None:
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key.strip(), value)


def env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise FeishuError(f"Missing {name}. Copy .env.example to .env and fill it in.")
    return value


def base_url() -> str:
    return os.environ.get("FEISHU_BASE_URL", "https://open.feishu.cn").rstrip("/")


def request_json(method: str, path: str, token: str | None = None, body: Any = None) -> Any:
    url = f"{base_url()}{path}"
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json; charset=utf-8"}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            payload = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise FeishuError(f"HTTP {exc.code} from {url}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise FeishuError(f"Could not reach {url}: {exc}") from exc

    if not payload:
        return {}
    parsed = json.loads(payload)
    code = parsed.get("code", 0)
    if code != 0:
        raise FeishuError(f"Feishu API error {code}: {parsed.get('msg') or parsed}")
    return parsed


def tenant_access_token() -> str:
    payload = request_json(
        "POST",
        "/open-apis/auth/v3/tenant_access_token/internal",
        body={"app_id": env("FEISHU_APP_ID"), "app_secret": env("FEISHU_APP_SECRET")},
    )
    token = payload.get("tenant_access_token")
    if not token:
        raise FeishuError(f"tenant_access_token missing in response: {payload}")
    return token


def document_id_from_url(value: str) -> str | None:
    value = value.strip()
    match = re.search(r"/docx/([A-Za-z0-9]+)", value)
    if match:
        return match.group(1)
    match = re.search(r"/docs/([A-Za-z0-9]+)", value)
    if match:
        raise FeishuError("This looks like an old Docs URL. Please convert it to a docx document or use a docx URL.")
    if re.fullmatch(r"[A-Za-z0-9]+", value):
        return value
    return None


def wiki_token_from_url(value: str) -> str | None:
    match = re.search(r"/wiki/([A-Za-z0-9]+)", value.strip())
    return match.group(1) if match else None


def wiki_node(token: str, value: str) -> dict[str, Any] | None:
    wiki_token = wiki_token_from_url(value)
    if not wiki_token:
        return None
    query = urllib.parse.urlencode({"token": wiki_token})
    payload = request_json("GET", f"/open-apis/wiki/v2/spaces/get_node?{query}", token=token)
    return payload.get("data", {}).get("node", {})


def document_id(token: str, value: str) -> str:
    doc_id = document_id_from_url(value)
    if doc_id:
        return doc_id

    node = wiki_node(token, value)
    if node:
        obj_type = node.get("obj_type")
        obj_token = node.get("obj_token")
        if obj_type and obj_type != "docx":
            raise FeishuError(f"This Wiki node is a {obj_type!r}, not a docx document.")
        if not obj_token:
            raise FeishuError(f"Could not find obj_token in Wiki node response: {payload}")
        return obj_token

    raise FeishuError("Could not find a document id. Pass a docx URL like https://xxx.feishu.cn/docx/xxxx.")


def bitable_location(token: str, value: str) -> tuple[str, str | None, str | None]:
    parsed = urllib.parse.urlparse(value.strip())
    params = urllib.parse.parse_qs(parsed.query)
    table_id = params.get("table", [None])[0]
    view_id = params.get("view", [None])[0]

    bitable_match = re.search(r"/base/([A-Za-z0-9]+)", value)
    if bitable_match:
        return bitable_match.group(1), table_id, view_id

    node = wiki_node(token, value)
    if node:
        if node.get("obj_type") != "bitable":
            raise FeishuError(f"This Wiki node is a {node.get('obj_type')!r}, not a bitable.")
        app_token = node.get("obj_token")
        if not app_token:
            raise FeishuError(f"Could not find obj_token in Wiki node response: {node}")
        return app_token, table_id, view_id

    if re.fullmatch(r"[A-Za-z0-9]+", value.strip()):
        return value.strip(), table_id, view_id

    raise FeishuError("Could not find a bitable app token. Pass a Wiki/Base URL.")


def text_block(content: str, block_type: int = BLOCK_TEXT) -> dict[str, Any]:
    return {
        "block_type": block_type,
        "text": {
            "elements": [
                {
                    "text_run": {
                        "content": content,
                        "text_element_style": {},
                    }
                }
            ],
            "style": {},
        },
    }


def markdown_to_blocks(markdown: str) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    paragraph: list[str] = []
    in_code = False
    code_lines: list[str] = []

    def flush_paragraph() -> None:
        if paragraph:
            blocks.append(text_block(" ".join(part.strip() for part in paragraph).strip()))
            paragraph.clear()

    for raw in markdown.splitlines():
        line = raw.rstrip()
        if line.strip().startswith("```"):
            if in_code:
                blocks.append(text_block("\n".join(code_lines), BLOCK_CODE))
                code_lines.clear()
                in_code = False
            else:
                flush_paragraph()
                in_code = True
            continue

        if in_code:
            code_lines.append(line)
            continue

        stripped = line.strip()
        if not stripped:
            flush_paragraph()
            continue

        heading = re.match(r"^(#{1,6})\s+(.+)$", stripped)
        if heading:
            flush_paragraph()
            level = len(heading.group(1))
            blocks.append(text_block(heading.group(2).strip(), BLOCK_HEADING_1 + level - 1))
            continue

        bullet = re.match(r"^[-*+]\s+(.+)$", stripped)
        if bullet:
            flush_paragraph()
            blocks.append(text_block(bullet.group(1).strip(), BLOCK_BULLET))
            continue

        ordered = re.match(r"^\d+[.)]\s+(.+)$", stripped)
        if ordered:
            flush_paragraph()
            blocks.append(text_block(ordered.group(1).strip(), BLOCK_ORDERED))
            continue

        quote = re.match(r"^>\s?(.+)$", stripped)
        if quote:
            flush_paragraph()
            blocks.append(text_block(quote.group(1).strip(), BLOCK_QUOTE))
            continue

        paragraph.append(stripped)

    if in_code:
        blocks.append(text_block("\n".join(code_lines), BLOCK_CODE))
    flush_paragraph()
    return blocks


def list_blocks(token: str, doc_id: str) -> list[dict[str, Any]]:
    page_token = ""
    blocks: list[dict[str, Any]] = []
    while True:
        query = urllib.parse.urlencode(
            {
                "document_revision_id": -1,
                "page_size": 500,
                **({"page_token": page_token} if page_token else {}),
            }
        )
        payload = request_json("GET", f"/open-apis/docx/v1/documents/{doc_id}/blocks?{query}", token=token)
        data = payload.get("data", {})
        blocks.extend(data.get("items", []))
        if not data.get("has_more"):
            return blocks
        page_token = data.get("page_token", "")


def create_children(token: str, doc_id: str, parent_block_id: str, children: list[dict[str, Any]]) -> None:
    if not children:
        return
    request_json(
        "POST",
        f"/open-apis/docx/v1/documents/{doc_id}/blocks/{parent_block_id}/children",
        token=token,
        body={"children": children},
    )


def delete_children(token: str, doc_id: str, parent_block_id: str, start_index: int, end_index: int) -> None:
    request_json(
        "DELETE",
        f"/open-apis/docx/v1/documents/{doc_id}/blocks/{parent_block_id}/children/batch_delete",
        token=token,
        body={"start_index": start_index, "end_index": end_index},
    )


def list_bitable_fields(token: str, app_token: str, table_id: str) -> list[dict[str, Any]]:
    fields: list[dict[str, Any]] = []
    page_token = ""
    while True:
        query = urllib.parse.urlencode(
            {
                "page_size": 100,
                **({"page_token": page_token} if page_token else {}),
            }
        )
        payload = request_json(
            "GET",
            f"/open-apis/bitable/v1/apps/{app_token}/tables/{table_id}/fields?{query}",
            token=token,
        )
        data = payload.get("data", {})
        fields.extend(data.get("items", []))
        if not data.get("has_more"):
            return fields
        page_token = data.get("page_token", "")


def list_bitable_tables(token: str, app_token: str) -> list[dict[str, Any]]:
    tables: list[dict[str, Any]] = []
    page_token = ""
    while True:
        query = urllib.parse.urlencode(
            {
                "page_size": 100,
                **({"page_token": page_token} if page_token else {}),
            }
        )
        payload = request_json("GET", f"/open-apis/bitable/v1/apps/{app_token}/tables?{query}", token=token)
        data = payload.get("data", {})
        tables.extend(data.get("items", []))
        if not data.get("has_more"):
            return tables
        page_token = data.get("page_token", "")


def create_bitable_record(token: str, app_token: str, table_id: str, fields: dict[str, Any]) -> dict[str, Any]:
    payload = request_json(
        "POST",
        f"/open-apis/bitable/v1/apps/{app_token}/tables/{table_id}/records",
        token=token,
        body={"fields": fields},
    )
    return payload.get("data", {}).get("record", {})


def create_bitable_text_field(token: str, app_token: str, table_id: str, field_name: str) -> dict[str, Any]:
    payload = request_json(
        "POST",
        f"/open-apis/bitable/v1/apps/{app_token}/tables/{table_id}/fields",
        token=token,
        body={"field_name": field_name, "type": 1},
    )
    return payload.get("data", {}).get("field", {})


def root_block(blocks: list[dict[str, Any]], doc_id: str) -> dict[str, Any]:
    for block in blocks:
        if block.get("block_type") == 1:
            return block
    for block in blocks:
        if block.get("block_id") == doc_id:
            return block
    raise FeishuError("Could not identify the document root block.")


def read_markdown(path: str) -> str:
    return Path(path).read_text(encoding="utf-8")


def cmd_auth_test(_args: argparse.Namespace) -> None:
    token = tenant_access_token()
    print(f"OK: tenant_access_token acquired ({len(token)} chars).")


def cmd_blocks(args: argparse.Namespace) -> None:
    token = tenant_access_token()
    doc_id = document_id(token, args.doc)
    blocks = list_blocks(token, doc_id)
    for block in blocks:
        text = ""
        elements = block.get("text", {}).get("elements", [])
        if elements and "text_run" in elements[0]:
            text = elements[0]["text_run"].get("content", "")
        print(f"{block.get('block_id')}  type={block.get('block_type')}  children={len(block.get('children', []))}  {text[:80]}")


def cmd_append(args: argparse.Namespace) -> None:
    token = tenant_access_token()
    doc_id = document_id(token, args.doc)
    blocks = markdown_to_blocks(read_markdown(args.from_file))
    create_children(token, doc_id, args.parent or doc_id, blocks)
    print(f"OK: appended {len(blocks)} block(s).")


def cmd_replace(args: argparse.Namespace) -> None:
    if not args.yes:
        raise FeishuError("Refusing to replace without --yes.")
    token = tenant_access_token()
    doc_id = document_id(token, args.doc)
    existing = list_blocks(token, doc_id)
    root = root_block(existing, doc_id)
    children = root.get("children", [])
    if children:
        delete_children(token, doc_id, root.get("block_id", doc_id), 0, len(children))
    new_blocks = markdown_to_blocks(read_markdown(args.from_file))
    create_children(token, doc_id, root.get("block_id", doc_id), new_blocks)
    print(f"OK: replaced document body with {len(new_blocks)} block(s).")


def cmd_bitable_tables(args: argparse.Namespace) -> None:
    token = tenant_access_token()
    app_token, table_id, view_id = bitable_location(token, args.url)
    print(f"app_token={app_token}")
    if table_id:
        print(f"table_id={table_id}")
    if view_id:
        print(f"view_id={view_id}")
    for table in list_bitable_tables(token, app_token):
        print(f"{table.get('table_id')}  {table.get('name')}")


def cmd_bitable_fields(args: argparse.Namespace) -> None:
    token = tenant_access_token()
    app_token, table_id, view_id = bitable_location(token, args.url)
    if not table_id:
        raise FeishuError("No table id found. Open a specific table view and copy the URL with table=...")
    print(f"app_token={app_token}")
    print(f"table_id={table_id}")
    if view_id:
        print(f"view_id={view_id}")
    for field in list_bitable_fields(token, app_token, table_id):
        print(f"{field.get('field_name')}  id={field.get('field_id')}  type={field.get('type')}")


def cmd_bitable_add(args: argparse.Namespace) -> None:
    token = tenant_access_token()
    app_token, table_id, _view_id = bitable_location(token, args.url)
    if not table_id:
        raise FeishuError("No table id found. Open a specific table view and copy the URL with table=...")
    fields = json.loads(Path(args.fields_json).read_text(encoding="utf-8"))
    if not isinstance(fields, dict):
        raise FeishuError("Fields JSON must be an object, for example {\"公司\":\"OpenAI\"}.")
    record = create_bitable_record(token, app_token, table_id, fields)
    print(f"OK: created record {record.get('record_id')}")


def cmd_bitable_create_text_fields(args: argparse.Namespace) -> None:
    token = tenant_access_token()
    app_token, table_id, _view_id = bitable_location(token, args.url)
    if not table_id:
        raise FeishuError("No table id found. Open a specific table view and copy the URL with table=...")
    existing = {field.get("field_name") for field in list_bitable_fields(token, app_token, table_id)}
    for field_name in args.names:
        if field_name in existing:
            print(f"SKIP: {field_name}")
            continue
        field = create_bitable_text_field(token, app_token, table_id, field_name)
        print(f"OK: {field.get('field_name') or field_name} id={field.get('field_id')}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Update Feishu/Lark docx documents.")
    sub = parser.add_subparsers(required=True)

    auth = sub.add_parser("auth-test", help="Validate app credentials.")
    auth.set_defaults(func=cmd_auth_test)

    blocks = sub.add_parser("blocks", help="List document blocks.")
    blocks.add_argument("--doc", required=True, help="Feishu docx URL or document id.")
    blocks.set_defaults(func=cmd_blocks)

    append = sub.add_parser("append", help="Append Markdown content to a document.")
    append.add_argument("--doc", required=True, help="Feishu docx URL or document id.")
    append.add_argument("--from", dest="from_file", required=True, help="Markdown file to append.")
    append.add_argument("--parent", help="Optional parent block id. Defaults to document root.")
    append.set_defaults(func=cmd_append)

    replace = sub.add_parser("replace", help="Replace all root children with Markdown content.")
    replace.add_argument("--doc", required=True, help="Feishu docx URL or document id.")
    replace.add_argument("--from", dest="from_file", required=True, help="Markdown file to write.")
    replace.add_argument("--yes", action="store_true", help="Confirm destructive replacement.")
    replace.set_defaults(func=cmd_replace)

    tables = sub.add_parser("bitable-tables", help="List tables in a Bitable app.")
    tables.add_argument("--url", required=True, help="Feishu Wiki/Base URL.")
    tables.set_defaults(func=cmd_bitable_tables)

    fields = sub.add_parser("bitable-fields", help="List fields in a Bitable table.")
    fields.add_argument("--url", required=True, help="Feishu Wiki/Base URL containing table=...")
    fields.set_defaults(func=cmd_bitable_fields)

    add_record = sub.add_parser("bitable-add", help="Add one Bitable record from a JSON object.")
    add_record.add_argument("--url", required=True, help="Feishu Wiki/Base URL containing table=...")
    add_record.add_argument("--fields-json", required=True, help="Path to a JSON object keyed by field names.")
    add_record.set_defaults(func=cmd_bitable_add)

    create_fields = sub.add_parser("bitable-create-text-fields", help="Create text fields if they do not exist.")
    create_fields.add_argument("--url", required=True, help="Feishu Wiki/Base URL containing table=...")
    create_fields.add_argument("names", nargs="+", help="Field names to create.")
    create_fields.set_defaults(func=cmd_bitable_create_text_fields)
    return parser


def main() -> int:
    load_dotenv()
    parser = build_parser()
    args = parser.parse_args()
    try:
        args.func(args)
        return 0
    except FeishuError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
