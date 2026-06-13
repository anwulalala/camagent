#!/usr/bin/env python3
"""Feishu event webhook that forwards approved prompts to Codex CLI."""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
ENV_PATH = ROOT / ".env"
STATE_DIR = ROOT / ".codex-lark-bridge"
PENDING_PATH = STATE_DIR / "pending.json"
DEFAULT_WORKDIR = ROOT


class BridgeError(RuntimeError):
    pass


def load_dotenv(path: Path = ENV_PATH) -> None:
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def required_env(name: str) -> str:
    value = env(name)
    if not value:
        raise BridgeError(f"Missing {name}. Add it to .env first.")
    return value


def base_url() -> str:
    return env("FEISHU_BASE_URL", "https://open.feishu.cn").rstrip("/")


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
        raise BridgeError(f"HTTP {exc.code} from {url}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise BridgeError(f"Could not reach {url}: {exc}") from exc
    return json.loads(payload) if payload else {}


def tenant_access_token() -> str:
    payload = request_json(
        "POST",
        "/open-apis/auth/v3/tenant_access_token/internal",
        body={"app_id": required_env("FEISHU_APP_ID"), "app_secret": required_env("FEISHU_APP_SECRET")},
    )
    token = payload.get("tenant_access_token")
    if not token:
        raise BridgeError(f"tenant_access_token missing in response: {payload}")
    return token


def allowed_open_ids() -> set[str]:
    raw = env("FEISHU_CODEX_ALLOWED_OPEN_IDS")
    return {part.strip() for part in raw.split(",") if part.strip()}


def assert_allowed(open_id: str) -> None:
    if env("FEISHU_CODEX_ALLOW_ALL_USERS").lower() == "true":
        return
    allowed = allowed_open_ids()
    if not allowed:
        raise BridgeError("FEISHU_CODEX_ALLOWED_OPEN_IDS is empty, so no Feishu user may run Codex yet.")
    if open_id not in allowed:
        raise BridgeError(f"User {open_id} is not allowed to control Codex.")


def verify_request(raw_body: bytes, headers: dict[str, str], payload: dict[str, Any]) -> None:
    verification_token = env("FEISHU_VERIFICATION_TOKEN")
    body_token = payload.get("token") or payload.get("header", {}).get("token")
    if verification_token and body_token and body_token != verification_token:
        raise BridgeError("Feishu verification token mismatch.")

    encrypt_key = env("FEISHU_ENCRYPT_KEY")
    if not encrypt_key:
        return

    timestamp = headers.get("x-lark-request-timestamp") or headers.get("x-feishu-request-timestamp")
    nonce = headers.get("x-lark-request-nonce") or headers.get("x-feishu-request-nonce")
    signature = headers.get("x-lark-signature") or headers.get("x-feishu-signature")
    if not timestamp or not nonce or not signature:
        raise BridgeError("Missing Feishu signature headers.")
    base = f"{timestamp}{nonce}{encrypt_key}".encode("utf-8") + raw_body
    expected = hmac.new(encrypt_key.encode("utf-8"), base, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature):
        raise BridgeError("Feishu signature mismatch.")


def extract_text_message(payload: dict[str, Any]) -> tuple[str, str, str] | None:
    event = payload.get("event") or {}
    message = event.get("message") or {}
    sender = event.get("sender") or {}
    message_id = message.get("message_id")
    open_id = sender.get("sender_id", {}).get("open_id") or sender.get("sender_id", {}).get("user_id")
    if not message_id or not open_id:
        return None
    if message.get("message_type") != "text":
        return message_id, open_id, ""
    try:
        content = json.loads(message.get("content") or "{}")
    except json.JSONDecodeError:
        content = {}
    return message_id, open_id, content.get("text", "")


def strip_bot_mentions(text: str) -> str:
    text = re.sub(r"@_user_\d+\s*", "", text)
    text = re.sub(r"@\S+\s*", "", text)
    return text.strip()


def parse_command(text: str) -> tuple[str, str | None]:
    text = strip_bot_mentions(text)
    if text in {"/codex help", "codex help", "帮助"}:
        return "help", None
    match = re.match(r"^(?:/codex|codex)\s+(.+)$", text, re.S | re.I)
    if match:
        return "run", match.group(1).strip()
    confirm = re.match(r"^(?:确认|confirm)\s+([a-f0-9]{8})$", text, re.I)
    if confirm:
        return "confirm", confirm.group(1).lower()
    return "ignore", None


def looks_write_intent(prompt: str) -> bool:
    patterns = [
        r"\b(fix|change|edit|write|create|delete|install|commit|push|deploy|修改|修复|改|写入|创建|删除|安装|提交|部署)\b",
        r"帮我(做|改|修|写|建|删)",
    ]
    return any(re.search(pattern, prompt, re.I) for pattern in patterns)


def load_pending() -> dict[str, Any]:
    if not PENDING_PATH.exists():
        return {}
    return json.loads(PENDING_PATH.read_text(encoding="utf-8"))


def save_pending(data: dict[str, Any]) -> None:
    STATE_DIR.mkdir(exist_ok=True)
    PENDING_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def put_pending(open_id: str, message_id: str, prompt: str) -> str:
    pending_id = hashlib.sha256(f"{open_id}:{message_id}:{prompt}:{time.time()}".encode()).hexdigest()[:8]
    data = load_pending()
    data[pending_id] = {
        "open_id": open_id,
        "message_id": message_id,
        "prompt": prompt,
        "created_at": int(time.time()),
    }
    save_pending(data)
    return pending_id


def pop_pending(open_id: str, pending_id: str) -> dict[str, Any]:
    data = load_pending()
    item = data.get(pending_id)
    if not item or item.get("open_id") != open_id:
        raise BridgeError(f"No pending Codex task found for {pending_id}.")
    if int(time.time()) - int(item.get("created_at", 0)) > 3600:
        del data[pending_id]
        save_pending(data)
        raise BridgeError(f"Pending task {pending_id} expired.")
    del data[pending_id]
    save_pending(data)
    return item


def reply_text(message_id: str, text: str) -> None:
    token = tenant_access_token()
    content = json.dumps({"text": clamp(text, 3500)}, ensure_ascii=False)
    payload = request_json(
        "POST",
        f"/open-apis/im/v1/messages/{message_id}/reply",
        token=token,
        body={"msg_type": "text", "content": content},
    )
    code = payload.get("code", 0)
    if code != 0:
        raise BridgeError(f"Feishu reply failed: {payload}")


def clamp(text: str, limit: int) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[: limit - 80].rstrip() + "\n\n...输出太长，已截断。"


def run_codex(prompt: str, write_mode: bool) -> str:
    workdir = Path(env("FEISHU_CODEX_WORKDIR", str(DEFAULT_WORKDIR))).expanduser().resolve()
    timeout = int(env("FEISHU_CODEX_TIMEOUT_SECONDS", "900"))
    codex_bin = env("CODEX_BIN", "codex")
    sandbox = "workspace-write" if write_mode else "read-only"
    full_prompt = (
        "你是从飞书机器人触发的 Codex。请完成用户请求，最后用中文给出简洁结果。"
        "如果缺少必要信息，请说明需要用户补充什么。用户请求：\n\n"
        f"{prompt}"
    )
    with tempfile.NamedTemporaryFile("w+", encoding="utf-8", delete=False) as out:
        output_path = out.name
    try:
        proc = subprocess.run(
            [
                codex_bin,
                "exec",
                "--cd",
                str(workdir),
                "--sandbox",
                sandbox,
                "--ask-for-approval",
                "never",
                "--skip-git-repo-check",
                "--output-last-message",
                output_path,
                full_prompt,
            ],
            cwd=str(workdir),
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
            check=False,
        )
        final = Path(output_path).read_text(encoding="utf-8", errors="replace").strip()
        if final:
            return final
        return clamp(proc.stdout or "Codex finished without output.", 3500)
    finally:
        Path(output_path).unlink(missing_ok=True)


def run_and_reply(message_id: str, prompt: str, write_mode: bool) -> None:
    try:
        result = run_codex(prompt, write_mode=write_mode)
    except Exception as exc:  # noqa: BLE001
        result = f"Codex 执行失败：{exc}"
    try:
        reply_text(message_id, result)
    except Exception as exc:  # noqa: BLE001
        print(f"Could not reply to Feishu: {exc}", file=sys.stderr)


def help_text() -> str:
    return (
        "用法：\n"
        "1. /codex 帮我看看这个项目现在是什么状态\n"
        "2. /codex 跑一下测试并总结结果\n"
        "3. /codex 修复 README 里的错别字\n\n"
        "默认安全规则：只读问题会直接执行；看起来会改文件/安装/提交/部署的任务，会先生成确认码。"
        "回复“确认 1234abcd”后才会执行。"
    )


def handle_event(payload: dict[str, Any]) -> None:
    extracted = extract_text_message(payload)
    if not extracted:
        return
    message_id, open_id, text = extracted
    action, value = parse_command(text)
    if action == "ignore":
        return
    assert_allowed(open_id)
    if action == "help":
        reply_text(message_id, help_text())
        return
    if action == "confirm" and value:
        item = pop_pending(open_id, value)
        reply_text(message_id, f"已确认，开始执行任务 {value}。")
        threading.Thread(target=run_and_reply, args=(message_id, item["prompt"], True), daemon=True).start()
        return
    if action == "run" and value:
        if looks_write_intent(value):
            pending_id = put_pending(open_id, message_id, value)
            reply_text(message_id, f"这个任务可能会修改文件或执行高风险操作。确认执行请回复：确认 {pending_id}")
            return
        reply_text(message_id, "收到，我用只读模式处理，完成后回复结果。")
        threading.Thread(target=run_and_reply, args=(message_id, value, False), daemon=True).start()


def handle_event_safely(payload: dict[str, Any]) -> None:
    extracted = extract_text_message(payload)
    try:
        handle_event(payload)
    except Exception as exc:  # noqa: BLE001
        print(f"Could not handle Feishu event: {exc}", file=sys.stderr)
        if extracted:
            message_id, _open_id, _text = extracted
            try:
                reply_text(message_id, f"飞书控制 Codex 失败：{exc}")
            except Exception as reply_exc:  # noqa: BLE001
                print(f"Could not send error reply to Feishu: {reply_exc}", file=sys.stderr)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"{self.address_string()} - {fmt % args}", file=sys.stderr)

    def do_POST(self) -> None:  # noqa: N802
        raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        try:
            payload = json.loads(raw.decode("utf-8"))
            verify_request(raw, {k.lower(): v for k, v in self.headers.items()}, payload)
            if "challenge" in payload:
                self.respond({"challenge": payload["challenge"]})
                return
            self.respond({"code": 0})
            threading.Thread(target=handle_event_safely, args=(payload,), daemon=True).start()
        except Exception as exc:  # noqa: BLE001
            self.respond({"code": 1, "msg": str(exc)}, status=400)

    def do_GET(self) -> None:  # noqa: N802
        self.respond({"ok": True, "service": "feishu-codex-bridge"})

    def respond(self, payload: dict[str, Any], status: int = 200) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run a local Feishu webhook bridge for Codex.")
    parser.add_argument("--host", default=env("FEISHU_CODEX_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(env("FEISHU_CODEX_PORT", "8787")))
    return parser


def main() -> int:
    load_dotenv()
    args = build_parser().parse_args()
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"Feishu Codex bridge listening on http://{args.host}:{args.port}")
    print("Use /codex help in Feishu after configuring the event callback URL.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
