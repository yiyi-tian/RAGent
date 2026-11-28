"""压测和黑盒测试使用的HTTP客户端；不依赖C端编解码。"""

import asyncio
import json
from typing import Any

LIMIT = 1024 * 1024
ROUTES = {
    1: "/v1/chat",
    2: "/v1/rag",
    3: "/v1/cmd",
    4: "/v1/agent",
    7: "/v1/session",
    200: "/health",
}
TASK_ROUTES = {5: "results", 6: "cancel", 8: "heartbeat", 9: "question"}
KINDS = {
    100: "response",
    101: "error",
    102: "command_proposal",
    103: "session_ready",
    104: "task_status",
    105: "question_response",
    106: "whitelist_proposal",
    201: "health",
}


def frame(kind=1, request_id=1, body=None):
    if body is None:
        body = b'{"query":"hello"}'
    if kind in KINDS:
        payload = json.loads(body)
        payload["request_id"] = str(request_id)
        payload["kind"] = KINDS[kind]
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
        status = 400 if kind == 101 else 200
        start = f"HTTP/1.1 {status} Response\r\n"
    else:
        path = ROUTES.get(kind, f"/unsupported/{kind}")
        if kind in TASK_ROUTES:
            path = f"/v1/tasks/{request_id}/{TASK_ROUTES[kind]}"
        method = "GET" if kind == 200 else "POST"
        if kind == 200:
            body = b""
        start = f"{method} {path} HTTP/1.1\r\nHost: localhost\r\n"
        start += f"Ragent-Request-Id: {request_id}\r\n"
    headers = (
        start
        + "Content-Type: application/json\r\n"
        + f"Content-Length: {len(body)}\r\nConnection: keep-alive\r\n\r\n"
    )
    return headers.encode() + body


def parse_head(raw):
    lines = raw.decode("ascii").split("\r\n")
    headers = {}
    for line in lines[1:]:
        if not line:
            continue
        name, value = line.split(":", 1)
        name = name.lower()
        if name in headers:
            raise ValueError("重复HTTP头部")
        headers[name] = value.strip()
    length = int(headers.get("content-length", "0"))
    if not 0 <= length <= LIMIT:
        raise ValueError("HTTP消息体过长")
    return lines[0], headers, length


def decode(start, headers, raw):
    if start.startswith("HTTP/"):
        body = json.loads(raw)
        if not isinstance(body, dict):
            raise ValueError("HTTP载荷必须是JSON对象")
        kind_name = body.pop("kind", None)
        identity_text = body.pop("request_id", None)
        if not isinstance(identity_text, str) or not identity_text.isdecimal():
            raise ValueError("HTTP响应ID非法")
        identity = int(identity_text)
        kinds = {value: key for key, value in KINDS.items()}
        if not isinstance(kind_name, str) or kind_name not in kinds:
            raise ValueError("HTTP响应类型非法")
        kind = kinds[kind_name]
        status = int(start.split()[1])
        if (status >= 400) != (kind == 101):
            raise ValueError("HTTP状态和业务类型不一致")
    else:
        _, path, _ = start.split()
        identity = int(headers.get("ragent-request-id", "0"))
        if path.startswith("/v1/tasks/"):
            _, _, _, task_id, action = path.split("/")
            identity = int(task_id)
            kind = next(key for key, value in TASK_ROUTES.items() if value == action)
        else:
            kind = next(key for key, value in ROUTES.items() if value == path)
        body = json.loads(raw) if raw else {}
    if not isinstance(body, dict):
        raise ValueError("HTTP载荷必须是JSON对象")
    return kind, identity, body


def receive(connection):
    """直接读取Socket或文件流；不超读下一条响应。"""
    read = getattr(connection, "recv", None) or connection.read
    raw = bytearray()
    while not raw.endswith(b"\r\n\r\n"):
        part = read(1)
        if not part:
            raise ConnectionError("HTTP头部未完整接收")
        raw.extend(part)
        if len(raw) > 16384:
            raise ValueError("HTTP头部过长")
    start, headers, length = parse_head(raw)
    body = bytearray()
    while len(body) < length:
        part = read(length - len(body))
        if not part:
            raise ConnectionError("HTTP消息体未完整接收")
        body.extend(part)
    return decode(start, headers, body)


async def read_http_message(
    reader: asyncio.StreamReader,
) -> tuple[str, dict[str, str], bytes]:
    raw = await reader.readuntil(b"\r\n\r\n")
    if len(raw) > 16384:
        raise ValueError("HTTP头部过长")
    start, headers, length = parse_head(raw)
    return start, headers, await reader.readexactly(length)


async def receive_async(reader: asyncio.StreamReader) -> tuple[int, int, dict[str, Any]]:
    start, headers, raw = await read_http_message(reader)
    return decode(start, headers, raw)


async def exchange(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    kind: int,
    identity: int,
    payload: dict,
) -> tuple[int, dict[str, Any]]:
    writer.write(frame(kind, identity, json.dumps(payload).encode()))
    await writer.drain()
    returned_kind, returned_id, body = await receive_async(reader)
    if returned_id != identity:
        raise ValueError("HTTP响应ID不匹配")
    return returned_kind, body
