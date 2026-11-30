"""内部 HTTP 入口。"""

import argparse
import asyncio
from contextlib import AsyncExitStack
import logging
import math
import os

from aiohttp import web
import uvloop
from rag.services import ServiceError
from .agent import MockModel
from .model import DeepSeekModel
from .limits import model_call_limit
from .telemetry import TrackedModel, model_metadata, telemetry_middleware
from .retrieval import create_retriever


def create_app(
    retriever=None,
    model=None,
    timeout=10,
    client_commands=False,
):
    model_call_limit()
    tracked_model = TrackedModel(model if model is not None else MockModel())

    async def health(request):
        return web.json_response({"alive": True, "model_info": model_metadata(model)})

    async def ready(request):
        commands = "client" if client_commands else "mock"
        status = {
            "ready": True,
            "model": "mock" if model is None else "configured",
            "cloud_checked": False,
            "retrieval": "mock" if retriever is None else "qdrant",
            "commands": commands,
        }
        if retriever is not None:
            check = getattr(retriever, "check_ready", None)
            if check is None:
                status["ready"] = False
                status["retrieval"] = "not_checked"
            else:
                try:
                    await asyncio.wait_for(check(), 2.5)
                except (ServiceError, TimeoutError) as error:
                    logging.getLogger(__name__).warning("检索就绪检查失败: %s", error)
                    status["ready"] = False
                    status["retrieval"] = "unavailable"
        return web.json_response(status, status=200 if status["ready"] else 503)

    app = web.Application(client_max_size=1024 * 1024, middlewares=[telemetry_middleware(model)])
    app.router.add_get("/health", health)
    app.router.add_get("/ready", ready)
    from .tasks import install_task_route

    install_task_route(app, tracked_model, retriever, timeout)
    return app


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9001)
    parser.add_argument("--retrieval", choices=("mock", "qdrant"), default="mock")
    parser.add_argument("--model", choices=("mock", "deepseek"), default="mock")
    parser.add_argument("--request-timeout", type=float, default=120)
    parser.add_argument("--workers", type=int, default=os.environ.get("RAGENT_AGENT_WORKERS", "1"))
    args = parser.parse_args()
    try:
        model_call_limit()
    except ValueError as error:
        parser.error(str(error))
    if not math.isfinite(args.request_timeout) or args.request_timeout <= 0:
        parser.error("请求总时限必须是有限正数")
    if not 1 <= args.workers <= 4:
        parser.error("工作进程数必须为1至4")
    if args.workers > 1:
        from .workers import supervise

        options = {
            "workers": args.workers,
            "model": args.model,
            "retrieval": args.retrieval,
            "timeout": args.request_timeout,
            "commands": "client",
            "model_concurrency": int(os.environ.get("RAGENT_MODEL_CONCURRENCY", "32")),
            "retrieval_workers": int(os.environ.get("RAGENT_RETRIEVAL_WORKERS", "8")),
        }
        supervise(args.host, args.port, options)
        return
    retriever = create_retriever() if args.retrieval == "qdrant" else None
    try:
        model = DeepSeekModel() if args.model == "deepseek" else None
    except Exception:
        if retriever is not None:
            uvloop.run(retriever.close())
        raise
    app = create_app(retriever, model, args.request_timeout, client_commands=True)

    async def close_resources(app):
        async with AsyncExitStack() as resources:
            for resource in (retriever, model):
                if resource is not None:
                    resources.push_async_callback(resource.close)

    app.on_cleanup.append(close_resources)
    web.run_app(
        app,
        host=args.host,
        port=args.port,
        handler_cancellation=True,
        loop=uvloop.new_event_loop(),
    )


if __name__ == "__main__":
    main()
