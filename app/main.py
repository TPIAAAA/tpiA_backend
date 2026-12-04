import logging
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from app.api.routes import router
from app.api.documents import router as documents_router
from app.api.runs import router as runs_router
from app.core.config import CORS_ORIGINS, DB_AUTO_MIGRATE
from app.db import init_db


@asynccontextmanager
async def lifespan(app: FastAPI):
    if DB_AUTO_MIGRATE:
        init_db()
    yield


app = FastAPI(title="Plan2Sim API (Starter)", version="0.1.0", lifespan=lifespan)
logger = logging.getLogger("plan2sim")


# 未預期的錯誤也回 JSON。必須在 CORS 之前加入（成為內層），回應才帶得到 CORS 標頭；
# 用 exception_handler(Exception) 的話會落在最外層的 ServerErrorMiddleware，沒有 CORS 標頭。
@app.middleware("http")
async def unexpected_errors(request: Request, call_next):
    try:
        return await call_next(request)
    except Exception as exc:
        logger.exception("Unhandled error on %s %s", request.method, request.url.path)
        return JSONResponse(status_code=500,
                            content={"detail": f"伺服器內部錯誤（{type(exc).__name__}），請稍後再試或回報。"})


app.add_middleware(CORSMiddleware, allow_origins=CORS_ORIGINS,
                   allow_methods=["GET", "POST", "PUT", "OPTIONS"], allow_headers=["*"],
                   expose_headers=["Retry-After"])  # 讓前端讀得到 429 的等待秒數
app.include_router(router)
app.include_router(documents_router)
app.include_router(runs_router)
