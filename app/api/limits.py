"""呼叫 LLM 的端點的請求限制（目前只用在 POST /api/v1/documents/knowledge）。

每次請求都會用到 Modal GPU；Modal 沒設容器上限，同時大量請求會多開 GPU、增加費用。
這裡做兩層限制，超過時回 HTTP 429（含 Retry-After），不排隊：

- 併發：整個 API 同時最多 ``max_concurrent`` 個 LLM 請求。
- 頻率：每個來源 IP 在最近一小時內最多 ``hourly_limit`` 次（滑動視窗）。

檔案通過讀取檢查後才計次（格式錯誤、過大、空檔不算）；之後的結果都算，
包括讀不到時程（422）與 LLM 失敗（仍可能已用到 GPU）。

限制：計數放在記憶體，只在單一 API 程序下正確（目前 Dockerfile 的 uvicorn 沒有開多個 worker），
重啟後歸零。經 digiRunner 等 Gateway 轉送時來源 IP 會變成 Gateway，所有人共用同一個額度。
授權尚未實作，預定由 Gateway 負責。
"""
from __future__ import annotations

import math
import threading
import time
from collections import defaultdict, deque
from contextlib import contextmanager
from typing import Callable, Iterator

from fastapi import HTTPException

from app.core import config

WINDOW_SECONDS = 3600
BUSY_RETRY_AFTER_SECONDS = 30


class RateLimiter:
    def __init__(self, max_concurrent: int, hourly_limit: int,
                 clock: Callable[[], float] = time.monotonic) -> None:
        if max_concurrent < 1 or hourly_limit < 1:
            raise ValueError("max_concurrent 與 hourly_limit 都必須 >= 1")
        self.max_concurrent = max_concurrent
        self.hourly_limit = hourly_limit
        self._clock = clock
        self._lock = threading.Lock()  # 端點是同步函式，在 threadpool 的多個執行緒中執行
        self._active = 0
        self._history: dict[str, deque[float]] = defaultdict(deque)

    @contextmanager
    def slot(self, client: str) -> Iterator[None]:
        """取得一個執行名額；超過限制時丟出 HTTP 429。離開時釋放併發名額。"""
        with self._lock:
            now = self._clock()
            history = self._history[client]
            while history and history[0] <= now - WINDOW_SECONDS:
                history.popleft()
            if len(history) >= self.hourly_limit:
                retry = math.ceil(history[0] + WINDOW_SECONDS - now)
                raise HTTPException(429, detail=f"請求太頻繁：每小時最多 {self.hourly_limit} 次，"
                                                f"請 {retry} 秒後再試",
                                    headers={"Retry-After": str(max(retry, 1))})
            if self._active >= self.max_concurrent:
                raise HTTPException(429, detail=f"目前已有 {self.max_concurrent} 個文件在處理中，請稍後再試",
                                    headers={"Retry-After": str(BUSY_RETRY_AFTER_SECONDS)})
            self._active += 1
            history.append(now)
        try:
            yield
        finally:
            with self._lock:
                self._active -= 1


_knowledge_limiter = RateLimiter(config.KNOWLEDGE_MAX_CONCURRENT, config.KNOWLEDGE_HOURLY_LIMIT)


def get_knowledge_limiter() -> RateLimiter:
    """可在測試中以 app.dependency_overrides 換成新的 RateLimiter。"""
    return _knowledge_limiter
