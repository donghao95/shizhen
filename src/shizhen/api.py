"""FastAPI 应用装配。

- ``create_app()``：显式工厂，构建 service 并装配路由/中间件（有磁盘副作用）。
- ``build_asgi_app()``：create_app + 飞牛统一网关前缀挂载（修无尾斜杠 307）。
- 模块级 ``app``：**惰性**。只有 ``uvicorn shizhen.api:app`` 取属性时才构建，
  ``import shizhen.api`` 本身零副作用（P3-3）。
"""
from __future__ import annotations

import hmac
import os
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.applications import ASGIApp
from starlette.types import Receive, Scope, Send

from . import paths
from .internals.fnos_access import AuthorizationUnavailable
from .internals.store_access import DirectoryAccessDenied
from .logging_utils import get_logger
from .routes import ALL_ROUTERS
from .routes.media import feed_router
from .service import build_service

# 访问控制：三种模式，按优先级选择，保证"部署到飞牛"和"本地/Windows 直接跑"都能用。
#
# 1. 设置了 SHIZHEN_PROXY_TOKEN  → 要求请求头 x-vs-proxy-token 与之匹配
#    （通用反代场景：令牌由 nginx/Caddy 注入，客户端拿不到）
# 2. 设置了 SHIZHEN_REQUIRE_GATEWAY=1 → 要求携带飞牛统一网关注入的 X-Trim-Userid
#    （飞牛 fnOS 场景）
# 3. 都没设置 → 放行，但启动时打印醒目警告
#    （本机 / Windows 直接用 .bat 启动的场景）
#
# 注意：在飞牛上应用监听的是 Unix Socket，网络层根本不可达，只有统一网关能连上，
# 因此这里的校验属于纵深防御，而不是唯一防线。
PROXY_TOKEN_HEADER = "x-vs-proxy-token"
PROXY_TOKEN_ENV = "SHIZHEN_PROXY_TOKEN"
REQUIRE_GATEWAY_ENV = "SHIZHEN_REQUIRE_GATEWAY"
GATEWAY_USER_HEADER = "x-trim-userid"
GATEWAY_OWNER_ENV = "SHIZHEN_ALLOWED_USERID"
# 飞牛统一网关模式下，应用要挂载到的前缀（例如 /app/shizhen）
GATEWAY_PREFIX_ENV = "SHIZHEN_GATEWAY_PREFIX"
BROWSER_REQUEST_HEADER = "x-shizhen-request"


def create_app(project_root: Path | None = None, *, enable_feed: bool | None = None) -> FastAPI:
    project_root = paths.resolve_project_root(project_root)
    static_dir = paths.static_dir()
    service = build_service(project_root, enable_feed=enable_feed)
    logger = get_logger("api")

    if not os.environ.get(PROXY_TOKEN_ENV, "").strip() and os.environ.get(
        REQUIRE_GATEWAY_ENV, ""
    ).strip() != "1":
        logger.warning(
            "未配置 %s 也未设置 %s=1：应用层不做访问控制，"
            "请确认只在本机或内网使用；若要暴露到公网，必须配置其中一项。",
            PROXY_TOKEN_ENV,
            REQUIRE_GATEWAY_ENV,
        )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        yield
        try:
            service.close()
        except Exception:
            logger.exception("service close on shutdown failed")

    app = FastAPI(title="Video Sorter", lifespan=lifespan)
    app.state.service = service

    # 前端未构建（新克隆）时不挂 StaticFiles——它会在构造时直接抛错导致整个应用起不来；
    # 后端 API 仍可用，/ 返回可读提示
    if (static_dir / "index.html").is_file():
        app.mount("/static", StaticFiles(directory=static_dir), name="static")
    else:
        logger.warning(
            "frontend not built: %s missing; run `npm run build` in frontend/ (API still works)",
            static_dir / "index.html",
        )

    def load_index_html() -> str | None:
        """每次请求现读 index.html。

        构建产物文件名带内容哈希，一旦把 HTML 缓存到进程内存，重新 build 后
        旧 HTML 会引用已删除的 assets/*.js，页面直接白屏（必须重启才能恢复）。
        单用户场景下每次读一个小文件的开销可以忽略。
        """
        path = static_dir / "index.html"
        if not path.is_file():
            return None
        try:
            return path.read_text(encoding="utf-8")
        except OSError:
            logger.exception("read index.html failed")
            return None

    # 业务错误（RuntimeError/OSError）统一 400，路由里不再逐个 try/except；
    # 显式 HTTPException（404/500）不受影响。
    @app.exception_handler(RuntimeError)
    async def _runtime_error_handler(request: Request, exc: RuntimeError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.exception_handler(DirectoryAccessDenied)
    async def _directory_access_error(request: Request, exc: DirectoryAccessDenied) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=403)

    @app.exception_handler(AuthorizationUnavailable)
    async def _authorization_error(request: Request, exc: AuthorizationUnavailable) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=503)

    @app.exception_handler(OSError)
    async def _os_error_handler(request: Request, exc: OSError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.middleware("http")
    async def require_trusted_caller(request: Request, call_next):
        """限制只有可信的前置层能调用本服务。

        三种模式见文件顶部说明。关键是**不能**简单地"没配就拒绝"——
        那会让本机/Windows 上直接启动的场景整个不可用（所有请求 503）。

        校验范围只限 `/api/`：首页与静态资源本身不含敏感数据，
        真正需要保护的是 API。

        注意：在飞牛统一网关下应用被挂载到前缀（如 /app/shizhen），
        `request.url.path` 是带前缀的全路径，所以要先扣除 root_path 再判断。
        """
        route_path = request.url.path
        root_path = (request.scope.get("root_path") or "").rstrip("/")
        if root_path and route_path.startswith(root_path):
            route_path = route_path[len(root_path):] or "/"

        if not route_path.startswith("/api/"):
            return await call_next(request)

        # 飞牛 /app/ 转发使用 $host，会丢掉端口；App 隧道还可能改写主机名。
        # Sec-Fetch-Site 是浏览器控制的头，同源证明不依赖反代后的 Host。
        # 不提供 Fetch Metadata 的浏览器用自定义头兜底：跨源 JS 添加此头
        # 必须先过 CORS 预检，本应用不启用 CORS，也不能让反代开放 CORS。
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            origin = request.headers.get("origin")
            fetch_site = request.headers.get("sec-fetch-site", "").strip().lower()
            if fetch_site == "cross-site" or (fetch_site == "same-site" and not origin):
                return JSONResponse({"detail": "拒绝跨站操作请求"}, status_code=403)
            if origin:
                try:
                    parsed = urlsplit(origin)
                    valid_origin = (
                        parsed.scheme in {"http", "https"}
                        and bool(parsed.hostname)
                        and parsed.port != 0
                        and parsed.username is None
                        and not parsed.path
                        and not parsed.query
                        and not parsed.fragment
                    )
                    matches = valid_origin and (
                        fetch_site == "same-origin"
                        or (not fetch_site and request.headers.get(BROWSER_REQUEST_HEADER) == "1")
                    )
                    if valid_origin and not matches:
                        expected_origin = urlsplit("//" + request.headers.get("host", ""))
                        default_port = 443 if parsed.scheme == "https" else 80
                        matches = (
                            parsed.hostname == expected_origin.hostname
                            and (parsed.port or default_port) == (expected_origin.port or default_port)
                        )
                except ValueError:
                    matches = False
                if not matches:
                    return JSONResponse({"detail": "拒绝跨站操作请求"}, status_code=403)

        if service.fnos_store:
            uid = os.environ.get(GATEWAY_OWNER_ENV, "")
            if (os.environ.get(REQUIRE_GATEWAY_ENV) != "1" or not uid or not uid.isascii() or not uid.isdigit()
                    or request.headers.get(GATEWAY_USER_HEADER) != uid):
                return JSONResponse({"detail": "仅拾帧绑定的 NAS 账号可以访问"}, status_code=403)
            return await call_next(request)

        expected = os.environ.get(PROXY_TOKEN_ENV, "").strip()
        if expected:
            provided = request.headers.get(PROXY_TOKEN_HEADER, "")
            if not provided or not hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
                return JSONResponse({"detail": "未授权"}, status_code=403)
            return await call_next(request)

        if os.environ.get(REQUIRE_GATEWAY_ENV, "").strip() == "1":
            user_id = request.headers.get(GATEWAY_USER_HEADER, "").strip()
            owner_id = os.environ.get(GATEWAY_OWNER_ENV, "").strip()
            if not user_id or (owner_id and user_id != owner_id):
                return JSONResponse(
                    {"detail": "未授权：请求未经过飞牛统一网关"}, status_code=403
                )
            return await call_next(request)

        return await call_next(request)

    @app.middleware("http")
    async def log_requests(request: Request, call_next):
        started_at = time.perf_counter()
        req_id = (request.headers.get("x-req-id") or "").strip()[:24]
        try:
            response = await call_next(request)
        except Exception:
            duration_ms = (time.perf_counter() - started_at) * 1000
            logger.exception(
                "request failed: %s %s rid=%s (%.1f ms)",
                request.method,
                request.url.path,
                req_id or "-",
                duration_ms,
            )
            raise

        if service.fnos_store and request.url.path.removeprefix(request.scope.get("root_path", "")).startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        duration_ms = (time.perf_counter() - started_at) * 1000
        path = request.url.path
        interesting = (
            "/probe-meta" in path
            or path.endswith("/api/videos/all")
            or path.endswith("/api/state")
            or path.endswith("/api/action/archive")
            or path.endswith("/api/action/delete")
            or "/api/action/" in path
            or "/api/debug/export-log" in path
            or duration_ms >= 300
        )
        # 请求完成行一律 DEBUG：正常请求由业务代码按需记日志（recent=True），
        # 这里只保留慢请求 WARNING 与失败 ERROR，避免刷爆日志（P2-6 复核）
        log = logger.debug
        log(
            "request completed: %s %s rid=%s -> %s (%.1f ms)",
            request.method,
            path,
            req_id or "-",
            response.status_code,
            duration_ms,
        )
        if interesting and duration_ms >= 500:
            logger.warning(
                "slow request: %s %s rid=%s -> %s (%.1f ms)",
                request.method,
                path,
                req_id or "-",
                response.status_code,
                duration_ms,
            )
        return response

    @app.get("/", response_class=HTMLResponse)
    def index() -> HTMLResponse:
        html = load_index_html()
        if html is None:
            return HTMLResponse(
                "<h1>拾帧后端已启动</h1><p>前端未构建：在 frontend/ 下执行 "
                "<code>npm install &amp;&amp; npm run build</code>。</p>",
                status_code=503,
            )
        # 网关前缀 + 无尾斜杠 URL：相对路径 static/ 会解析到 /app/static/（404）。
        # 注入 <base href="/app/<name>/">，让 static/、api/ 始终相对前缀根。
        prefix = os.environ.get(GATEWAY_PREFIX_ENV, "").strip().rstrip("/")
        if prefix and "<base " not in html:
            base_tag = f'<base href="{prefix}/">'
            # <base> 必须出现在所有相对 URL 之前，插到 <head> 开头
            head_open = "<head>"
            if head_open in html:
                html = html.replace(head_open, head_open + "\n    " + base_tag, 1)
            elif "</head>" in html:
                html = html.replace("</head>", "  " + base_tag + "\n  </head>", 1)
            else:
                html = base_tag + html
        return HTMLResponse(html)

    for router in ALL_ROUTERS:
        app.include_router(router)
    if service.feed_enabled:
        app.include_router(feed_router)

    return app


def build_asgi_app() -> ASGIApp:
    """构建可部署的 ASGI 应用：create_app + 飞牛统一网关前缀挂载。

    在飞牛统一网关下，请求会带着声明的 gatewayPrefix 进来（例如 /app/shizhen），
    且网关不剥前缀。所以这里把整个应用挂到该前缀下。
    本机 / Windows 不设该变量，应用照旧挂在根路径。
    """
    inner = create_app()
    prefix = os.environ.get(GATEWAY_PREFIX_ENV, "").strip().rstrip("/")
    if not prefix:
        return inner

    from starlette.applications import Starlette
    from starlette.routing import Mount

    # Mount 不会转发子应用的 lifespan；必须由外层显式进入，否则网关模式
    # 退出时 service.close() 不执行，媒体子进程和操作快照无法正常收尾。
    @asynccontextmanager
    async def mounted_lifespan(_app: Any) -> AsyncIterator[None]:
        async with inner.router.lifespan_context(inner):
            yield

    mounted = Starlette(routes=[Mount(prefix, app=inner)], lifespan=mounted_lifespan)

    # Starlette Mount 对无尾斜杠路径会发 307 Location: http://<host>/.../。
    # 飞牛 App 隧道（office.app.5ddd.com）跟不了这个外跳，点图标会 connection refused。
    # 改为在 ASGI 层内部改写路径，不产生 HTTP 重定向。
    async def _normalize_prefix_slash(scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") == "http":
            path = scope.get("path") or ""
            if path == prefix:
                scope = dict(scope)
                scope["path"] = prefix + "/"
                raw = scope.get("raw_path")
                if raw is not None:
                    scope["raw_path"] = (prefix + "/").encode("ascii")
        await mounted(scope, receive, send)

    return _normalize_prefix_slash


_asgi_app: ASGIApp | None = None


def __getattr__(name: str) -> Any:
    # 惰性构建：`import shizhen.api` 零副作用；`uvicorn shizhen.api:app`
    # 取属性时才创建（P3-3：import 时不再 create_app + purge trash）。
    global _asgi_app
    if name == "app":
        if _asgi_app is None:
            _asgi_app = build_asgi_app()
        return _asgi_app
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
