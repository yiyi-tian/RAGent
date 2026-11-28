"""压测客户端共享的HTTP往返与分位数算法，不加载业务服务。"""

import asyncio
import json
import math
import socket
from tools.http_protocol import frame, parse_head, decode


def percentile(values, fraction):
    """按 nearest-rank 计算样本分位数。"""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(len(ordered) * fraction) - 1)]


async def connect_socket(port):
    """调用者持有返回的非阻塞Socket，并负责关闭；连接失败或取消时内部回收。"""
    connection = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    connected = False
    try:
        connection.setblocking(False)
        connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        await asyncio.get_running_loop().sock_connect(connection, ("127.0.0.1", port))
        connected = True
        return connection
    finally:
        if not connected:
            connection.close()


async def socket_exchange(connection, kind, identity, payload):
    """单请求交换并校验HTTP边界；调用者保证同一Socket没有其他读取者。"""
    loop = asyncio.get_running_loop()
    body = b"{}" if payload == {} else json.dumps(payload, separators=(",", ":")).encode()
    await loop.sock_sendall(connection, frame(kind, identity, body))

    async def receive_exact(length):
        data = bytearray()
        while len(data) < length:
            part = await loop.sock_recv(connection, length - len(data))
            if not part:
                raise ConnectionError("HTTP响应未完整接收")
            data.extend(part)
        return data

    head = bytearray()
    while not head.endswith(b"\r\n\r\n"):
        head.extend(await receive_exact(1))
        if len(head) > 16384:
            raise ValueError("HTTP头部过长")
    start, headers, length = parse_head(head)
    returned_kind, returned_id, result = decode(start, headers, await receive_exact(length))
    if returned_id != identity:
        raise ValueError("HTTP响应ID不匹配")
    return returned_kind, result
