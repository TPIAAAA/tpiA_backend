from contextlib import asynccontextmanager
from fastapi import FastAPI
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
app.add_middleware(CORSMiddleware, allow_origins=CORS_ORIGINS,
                   allow_methods=["GET", "POST", "PUT", "OPTIONS"], allow_headers=["*"],
                   expose_headers=["Retry-After"])  # 讓前端讀得到 429 的等待秒數
app.include_router(router)
app.include_router(documents_router)
app.include_router(runs_router)
