"""POST /api/v1/documents/knowledge 的請求限制（app/api/limits.py）。"""
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.api.documents import get_llm
from app.api.limits import WINDOW_SECONDS, RateLimiter, get_knowledge_limiter
from app.llm.adapter import LLMError
from app.main import app
from tests.test_knowledge import PLAN, FakeLLM

URL = "/api/v1/documents/knowledge"
PLAN_FILE = {"file": ("camp.txt", PLAN.encode(), "text/plain")}


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def _use(limiter, slot):
    with limiter.slot(slot):
        pass


# ---------------------------------------------------------------- RateLimiter


def test_hourly_limit_blocks_then_frees_after_window():
    clock = FakeClock()
    limiter = RateLimiter(max_concurrent=5, hourly_limit=2, clock=clock)
    _use(limiter, "a")
    clock.now += 600
    _use(limiter, "a")

    with pytest.raises(HTTPException) as exc:
        _use(limiter, "a")
    assert exc.value.status_code == 429
    assert exc.value.headers["Retry-After"] == str(WINDOW_SECONDS - 600)

    clock.now += WINDOW_SECONDS - 600  # 第一次請求滑出視窗
    _use(limiter, "a")


def test_hourly_limit_is_per_client():
    limiter = RateLimiter(max_concurrent=5, hourly_limit=1)
    _use(limiter, "a")
    _use(limiter, "b")
    with pytest.raises(HTTPException):
        _use(limiter, "a")


def test_concurrency_limit_and_release_after_error():
    limiter = RateLimiter(max_concurrent=1, hourly_limit=10)
    with limiter.slot("a"):
        with pytest.raises(HTTPException) as exc:
            _use(limiter, "b")
        assert exc.value.status_code == 429
        assert "處理中" in exc.value.detail

    with pytest.raises(RuntimeError):
        with limiter.slot("a"):
            raise RuntimeError("LLM 爆了")
    _use(limiter, "b")  # 例外後名額有釋放


def test_busy_rejection_does_not_use_hourly_quota():
    limiter = RateLimiter(max_concurrent=1, hourly_limit=1)
    with limiter.slot("a"):
        with pytest.raises(HTTPException):
            _use(limiter, "b")
    _use(limiter, "b")  # b 被拒那次沒有計次


@pytest.mark.parametrize("concurrent,hourly", [(0, 1), (1, 0)])
def test_limits_must_be_positive(concurrent, hourly):
    with pytest.raises(ValueError):
        RateLimiter(concurrent, hourly)


# ---------------------------------------------------------------- API


@pytest.fixture
def limited():
    """回傳 (client, limiter)；limiter 每小時 2 次、同時 1 個。"""
    limiter = RateLimiter(max_concurrent=1, hourly_limit=2)
    app.dependency_overrides[get_knowledge_limiter] = lambda: limiter
    app.dependency_overrides[get_llm] = lambda: FakeLLM()
    with TestClient(app) as c:
        yield c, limiter
    app.dependency_overrides.clear()


def test_api_returns_429_with_retry_after_when_hourly_limit_reached(limited):
    client, _ = limited
    assert client.post(URL, files=PLAN_FILE).status_code == 200
    assert client.post(URL, files=PLAN_FILE).status_code == 200
    r = client.post(URL, files=PLAN_FILE)
    assert r.status_code == 429
    assert "每小時最多 2 次" in r.json()["detail"]
    assert 0 < int(r.headers["Retry-After"]) <= WINDOW_SECONDS


def test_api_returns_429_when_busy(limited):
    client, limiter = limited
    with limiter.slot("someone-else"):
        r = client.post(URL, files=PLAN_FILE)
    assert r.status_code == 429
    assert r.headers["Retry-After"] == "30"
    assert client.post(URL, files=PLAN_FILE).status_code == 200  # 對方完成後可以處理


def test_rejected_upload_is_not_counted(limited):
    client, _ = limited
    bad = {"file": ("plan.exe", b"x", "application/octet-stream")}
    for _ in range(3):
        assert client.post(URL, files=bad).status_code == 415
    assert client.post(URL, files=PLAN_FILE).status_code == 200


def test_llm_failure_is_counted(limited):
    client, _ = limited

    class Broken:
        def generate_json(self, *a, **k):
            raise LLMError("LLM API 錯誤 503：busy")

    app.dependency_overrides[get_llm] = lambda: Broken()
    assert client.post(URL, files=PLAN_FILE).status_code == 502
    assert client.post(URL, files=PLAN_FILE).status_code == 502
    assert client.post(URL, files=PLAN_FILE).status_code == 429


def test_cors_exposes_retry_after(limited):
    client, _ = limited
    r = client.post(URL, files={"file": ("plan.exe", b"x", "application/octet-stream")},
                    headers={"Origin": "http://localhost:3000"})
    assert "retry-after" in r.headers["access-control-expose-headers"].lower()
