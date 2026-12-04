"""測試預設環境：沒有設定 DATABASE_URL 時改用暫存 SQLite，讓本機不開 MySQL 也能直接跑 pytest。

必須在任何 app 模組被 import 之前執行（app/db.py 在 import 時就建立 engine），
所以寫在模組最上層，而不是 fixture。

已設定 DATABASE_URL 時不會覆蓋，例如 CI 的 mysql-integration job，
或本機要測 MySQL：DATABASE_URL=mysql+pymysql://... pytest
"""
import os
import shutil
import tempfile

_tmp_dir = None
if "DATABASE_URL" not in os.environ:
    _tmp_dir = tempfile.mkdtemp(prefix="plan2sim-test-")
    os.environ["DATABASE_URL"] = f"sqlite:///{os.path.join(_tmp_dir, 'test.db')}"
# 不需要 Redis：Celery task 在同一個行程內直接執行
os.environ.setdefault("CELERY_ALWAYS_EAGER", "1")


def pytest_unconfigure(config):
    if _tmp_dir:
        shutil.rmtree(_tmp_dir, ignore_errors=True)
