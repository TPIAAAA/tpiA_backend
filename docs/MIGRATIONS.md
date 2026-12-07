# 資料庫 Migration（Alembic）

資料表結構一律由 Alembic migration 管理，不再使用 `Base.metadata.create_all()`。

## 檔案位置

| 檔案 | 用途 |
|---|---|
| `alembic.ini` | Alembic CLI 設定；不含資料庫網址，網址一律讀 `DATABASE_URL` |
| `app/migrations/env.py` | 以 `app.db.Base.metadata` 為目標結構 |
| `app/migrations/versions/` | 每個 migration 一個檔案；`0001` 是原本 `create_all()` 的結構，`0002` 新增 `simulation_runs`（Agent 世界與情境研究） |
| `app/migrate.py` | `python -m app.migrate`：升級到最新版，並接管舊資料庫 |

## 執行方式

- **Docker Compose**：`migrate` 服務會先執行 `python -m app.migrate`，成功後才啟動 `api` 與 `worker`。兩者設定 `DB_AUTO_MIGRATE=0`，不會自行改結構。
- **本機 uvicorn／pytest**：`DB_AUTO_MIGRATE` 預設為 `1`，API 啟動時自動升級。
- MySQL 上以 `GET_LOCK('plan2sim_migrate')` 避免多個程序同時 migrate。

## 既有資料庫

由舊版 `create_all()` 建立的資料庫有 `projects`、`experiments`，但沒有 `alembic_version`。第一次執行時會標記為 `0001`（stamp），不重建資料表，既有資料保留。之後依正常流程升級。

## 修改資料表

1. 修改 `app/db.py` 的 SQLAlchemy model。
2. 產生 migration（需能連到已升級至最新版的資料庫）：
   ```bash
   DATABASE_URL='mysql+pymysql://plan2sim:dev_change_me@127.0.0.1:3307/plan2sim?charset=utf8mb4' \
     alembic revision --autogenerate -m "describe change"
   ```
3. **逐行檢查**產生的檔案：autogenerate 不會偵測欄位改名，也不會搬移資料；需要時手動補 `op.execute()`。必須寫 `downgrade()`。
4. 執行 `pytest`。`test_models_match_migrations_on_configured_database` 會比對 model 與 migration；忘記寫 migration 時測試會失敗。CI 會分別在 SQLite 與 MySQL 8.4 執行。
5. 正式環境升級前先備份資料庫。

回復上一版：`alembic downgrade -1`（會刪除該版新增的資料，僅在確認後執行）。
