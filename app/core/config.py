import os

DATABASE_URL = os.getenv("DATABASE_URL", "mysql+pymysql://plan2sim:dev_change_me@127.0.0.1:3307/plan2sim?charset=utf8mb4")
CELERY_BROKER_URL = os.getenv("CELERY_BROKER_URL", "redis://localhost:6379/0")
CELERY_RESULT_BACKEND = os.getenv("CELERY_RESULT_BACKEND", "redis://localhost:6379/1")
CELERY_ALWAYS_EAGER = os.getenv("CELERY_ALWAYS_EAGER", "0") == "1"
# Compose runs a one-shot migrate service, so api/worker set this to 0.
DB_AUTO_MIGRATE = os.getenv("DB_AUTO_MIGRATE", "1") == "1"
CORS_ORIGINS = [x.strip() for x in os.getenv("CORS_ORIGINS", "http://localhost:3000").split(",")]

# LLM（學生 A/C/E 共用）。金鑰只放 .env，不可 commit。
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "")  # 需包含 /v1
LLM_API_KEY = os.getenv("LLM_API_KEY", "")
LLM_MODEL = os.getenv("LLM_MODEL") or "Qwen/Qwen2.5-7B-Instruct"
LLM_TIMEOUT_SECONDS = float(os.getenv("LLM_TIMEOUT_SECONDS") or "600")
LLM_LOG_DIR = os.getenv("LLM_LOG_DIR") or None

# 文件解析（企劃書 → 知識庫）用 Gemini；Agent profile 用上面的 Modal Qwen。見 app/llm/adapter.py。
DOCUMENT_LLM_PROVIDER = (os.getenv("DOCUMENT_LLM_PROVIDER") or "gemini").strip().lower()  # gemini／modal
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
GEMINI_MODEL = os.getenv("GEMINI_MODEL") or "gemini-3.5-flash"
GEMINI_TIMEOUT_SECONDS = float(os.getenv("GEMINI_TIMEOUT_SECONDS") or "120")

# POST /api/v1/documents/knowledge 的請求限制（見 app/api/limits.py）
KNOWLEDGE_MAX_CONCURRENT = int(os.getenv("KNOWLEDGE_MAX_CONCURRENT") or "2")  # 全 API 同時處理數
KNOWLEDGE_HOURLY_LIMIT = int(os.getenv("KNOWLEDGE_HOURLY_LIMIT") or "10")  # 每個來源 IP 每小時次數

# Agent 世界與情境研究 API 的規模上限（見 app/runs.py）；超過時建立請求回 422
MAX_AGENT_RUN_AGENTS = int(os.getenv("MAX_AGENT_RUN_AGENTS") or "5000")  # 每次 Agent 世界的總人數
MAX_STUDY_REPLICATIONS = int(os.getenv("MAX_STUDY_REPLICATIONS") or "1000")  # 每個情境的 Monte Carlo 次數

# 背景任務的執行時間上限（秒）。超過軟上限時任務自己標 FAILED；硬上限是 worker 被強制終止的保險。
TASK_SOFT_TIME_LIMIT = int(os.getenv("TASK_SOFT_TIME_LIMIT") or "1800")
TASK_TIME_LIMIT = TASK_SOFT_TIME_LIMIT + 60
