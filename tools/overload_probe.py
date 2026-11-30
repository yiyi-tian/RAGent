"""独立进程运行过载客户端，避免检索计算占用客户端事件循环。"""

from tools.http_protocol import frame, receive_async
import asyncio
import json
import sys
import time

from tools.performance_common import connect_socket, percentile, socket_exchange


async def probe(settings):
    port = settings["port"]
    count = settings["count"]
    rows = []
    connections = []
    driver = settings.get("client_io", "stream")

    async def request(identity):
        writer = None
        connection = None
        started = time.monotonic()
        try:
            if driver == "socket":
                if settings.get("preconnect"):
                    connection = connections[identity - 1]
                else:
                    connection = await connect_socket(port)
                connected = time.monotonic()
                sent = time.monotonic()
                kind, payload = await socket_exchange(
                    connection, 2, identity, {"query": settings["query"]}
                )
                if kind != 101:
                    raise ValueError("过载探测收到非法响应类型")
            else:
                if settings.get("preconnect"):
                    reader, writer = connections[identity - 1]
                else:
                    reader, writer = await asyncio.open_connection("127.0.0.1", port)
                connected = time.monotonic()
                body = json.dumps({"query": settings["query"]}).encode()
                writer.write(frame(4, identity, body))
                await writer.drain()
                sent = time.monotonic()
                kind, returned, payload = await receive_async(reader)
                if kind != 101 or returned != identity:
                    raise ValueError("过载探测收到非法HTTP响应")
            rows.append(
                {
                    "code": payload["code"],
                    "seconds": time.monotonic() - started,
                    "connect_s": connected - started,
                    "reply_s": time.monotonic() - sent,
                }
            )
        except (OSError, ValueError, asyncio.IncompleteReadError) as error:
            rows.append({"code": type(error).__name__, "seconds": time.monotonic() - started})
        finally:
            if connection is not None:
                connection.close()
            if writer is not None:
                writer.close()
                try:
                    await writer.wait_closed()
                except OSError:
                    pass

    tasks = []
    try:
        if settings.get("preconnect"):
            for _ in range(count):
                if driver == "socket":
                    connections.append(await connect_socket(port))
                else:
                    connections.append(await asyncio.open_connection("127.0.0.1", port))
        tasks = [asyncio.create_task(request(i)) for i in range(1, count + 1)]
        await asyncio.sleep(4)
        started = time.monotonic()
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(frame(200, 999999, b"{}"))
            await writer.drain()
            kind, returned, payload = await asyncio.wait_for(receive_async(reader), 3)
            if (kind, returned) != (201, 999999):
                raise ValueError("HTTP健康响应错误")
            ping_seconds = time.monotonic() - started
        finally:
            writer.close()
            await writer.wait_closed()
        rejected = [r["seconds"] for r in rows if r["code"] == "SERVER_BUSY"]
        return {
            "clients": count,
            "probe": "overload",
            "client_process": "separate",
            "client_io": driver,
            "preconnected": bool(settings.get("preconnect")),
            "ping_ok": True,
            "ping_seconds": ping_seconds,
            "reject_p95_s": percentile(rejected, 0.95),
            "reject_connect_p95_s": percentile(
                [r["connect_s"] for r in rows if r["code"] == "SERVER_BUSY"], 0.95
            ),
            "reject_reply_p95_s": percentile(
                [r["reply_s"] for r in rows if r["code"] == "SERVER_BUSY"], 0.95
            ),
            "rejected": len(rejected),
            "other_errors": [r for r in rows if r["code"] != "SERVER_BUSY"],
            "abandoned_after_probe": count - len(rows),
        }
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if driver == "socket":
            for connection in connections:
                connection.close()
        else:
            for _, writer in connections:
                writer.close()
            await asyncio.gather(*(w.wait_closed() for _, w in connections), return_exceptions=True)


if __name__ == "__main__":
    print(json.dumps(asyncio.run(probe(json.load(sys.stdin)))))
