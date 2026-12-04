# Plan2Sim Backend — 活動模擬與風險決策平台後端

> **目前狀態：研究／教學起始框架，不是已完成的 Plan2Sim 產品。**
>
> 本 repository 已打通 API、資料庫、同步／非同步模擬與 CI 骨架，並有第一版的文件理解、模型編譯、Agent 行為、情境實驗、風險分析與最佳化。各模組都未經實測資料校準，前端整合與決策報告仍待實作。
>
> 本文件描述 **`Annie` 分支**的現況（已合併 main、Helen、JennieTien、Lele、modal 所有分支）。逐項改動見 [`docs/ANNIE_CHANGES.txt`](docs/ANNIE_CHANGES.txt)。

產品需求與長期設計以 [Plan2Sim 系統設計文件](https://docs.google.com/document/d/1-bWjf-o2V5uw3KFQVQRwwzUFUH72w_IFCWD_FKGQ6bg/edit) 為基礎。本 README 以 **repository 目前實際程式碼** 為準，將目標設計和已完成能力分開描述。

## 1. 專案目標

Plan2Sim 的完整目標是把活動企劃、時間表、場地、角色及資源資料轉換成可執行的 EventSim-IR，建立異質性 Agent 群體，執行可重現的活動模擬，並以 Baseline／Stress／Alternative 等情境比較風險與改善方案。

完整產品預期涵蓋：

- 文件匯入、結構化抽取、來源追溯與假設確認。
- EventSim-IR 編譯、靜態驗證與模型版本管理。
- 資源、時間、空間、資訊及角色行為的模擬。
- Participant、Staff、Leader 等 Agent 的異質性與局部觀察。
- Scenario、Monte Carlo、敏感度、風險與改善方案驗證。
- digiRunner API Gateway、權限、觀測、非同步工作與決策報告。

目前各模組只到第一版，多數尚未接上 API 與前端。請勿把 demo 結果視為真實活動預測，也不要把尚未校準的模擬頻率解讀為真實世界發生機率。

## 2. 完成度圖例

| 標記 | 定義 |
|---|---|
| ✅ 已完成 | 已有可執行程式及對應測試或明確操作路徑。 |
| 🟡 部分完成 | 已有契約、資料結構或最小流程，但未達產品需求。 |
| ⬜ 未完成 | 只有介面／TODO，或尚未建立。 |
| ⚠️ 待實測 | 已有設定或容器入口，但尚未完成端到端驗收。 |

## 3. 目前可運作的系統

### 3.1 FastAPI 應用與 API

✅ 已完成：

- FastAPI 應用啟動、CORS 設定與 `/api/v1` 路由註冊。
- Health API。
- 取得內建 demo EventSim-IR。
- 同步執行 demo 模擬。
- Project 建立與列表。
- Experiment 建立、排入 Celery、狀態與結果查詢。
- OpenAPI／Swagger UI 由 FastAPI 自動提供。

目前端點：

| Method | Path | 狀態 | 說明 |
|---|---|---:|---|
| `GET` | `/api/v1/health` | ✅ | 服務健康檢查。 |
| `GET` | `/api/v1/models/demo` | ✅ | 回傳內建的 EventSim-IR demo。 |
| `POST` | `/api/v1/simulations/demo/run` | ✅ | 同步執行教學 demo；不包含 Agent 行為。 |
| `POST` | `/api/v1/projects` | ✅ | 建立只含 `id`、`name`、`created_at` 的 Project。 |
| `GET` | `/api/v1/projects` | ✅ | 依建立時間列出 Project。 |
| `POST` | `/api/v1/experiments` | ✅ | 建立 Experiment 並呼叫 Celery task；回傳 HTTP 202。`seed` 須為 0～2³¹−1（資料庫 INTEGER 欄位），`/agent-runs`、`/studies` 相同。 |
| `GET` | `/api/v1/experiments/{id}` | ✅ | 查詢 `PENDING／RUNNING／DONE／FAILED` 與結果。 |
| `POST` | `/api/v1/documents/knowledge` | 🟡 | 企劃書 → 知識庫（呼叫 LLM）；見第 16 節。 |
| `POST` | `/api/v1/documents/compile` | ✅ | 知識庫 → EventSimIR（只用規則）；見第 16 節。 |
| `POST` | `/api/v1/agent-runs` | ✅ | 建立 Agent 世界執行（Celery）；回 HTTP 202。見「Agent 世界與情境研究 API」。 |
| `GET` | `/api/v1/agent-runs/{id}` | ✅ | 狀態與摘要（不含逐筆事件）。 |
| `GET` | `/api/v1/agent-runs/{id}/events` | ✅ | 逐筆事件，分頁，可依 `agent_id` 篩選。 |
| `GET` | `/api/v1/agent-runs/{id}/agents` | ✅ | 每位 Agent 的最終狀態，分頁；含 `role`（模型的角色名稱）、`behavior`、`group_id`。 |
| `POST` | `/api/v1/studies` | ✅ | 建立情境研究（情境、Monte Carlo、風險、最佳化；Celery）；回 HTTP 202。 |
| `GET` | `/api/v1/studies/{id}` | ✅ | 狀態與研究報告。 |

⬜ 尚未完成的主要 API：

- 文件、知識庫與 Assumption 的保存、編輯與核准（目前只在請求中處理，不寫入資料庫）。
- Model 版本管理。
- Agent 世界與情境研究的列表、取消、刪除與保存期限。
- Agent Template／Behavior Parameter 編輯。
- Scenario set、批次 run、事件重播與 KPI。
- 情境比較、Risk Finding、Recommendation 與報告匯出。
- Authentication、RBAC、project-level authorization 與 audit log。

### 3.2 EventSim-IR 與共用契約

🟡 已有的最小契約位於 `app/contracts/schemas.py`：

- `ResourceSpec`：資源 ID 與容量。
- `ActivitySpec`：預定開始時間、持續時間、資源與前置活動。
- `AgentTemplate`：角色、數量與行為模組名稱。
- `EventSimIR`：資源、活動及 Agent Template 的集合。
- `AgentProfile`、`AgentState`、`Observation`、`ActionProposal`。
- `EventLog`、`SimulationResult`、Experiment request／response。

目前 IR validator 已能拒絕：

- 重複的 resource ID 或 activity ID。
- 引用不存在的 resource。
- 引用不存在的前置 activity。
- activity 自我依賴或循環依賴。

尚未涵蓋：

- EventProject、Model／Scenario version、model hash 與 schema migration。
- 場地、通道、移動時間、可及性及空間容量圖。
- 工作窗口、持續時間分布、服務速率與資源替代規則。
- Assumption、unit、confidence、source pointer 與使用者核准狀態。
- Communication／Social Graph、完整 Action 白名單與權限規則。
- validation report、source mapping 與 model quality status。

### 3.3 WorldEngine 教學模擬

✅／🟡 `app/simulation/engine.py` 已有最小離散事件引擎：

- 使用 `heapq` 排程 `READY` 與 `DONE` 事件。
- 依模擬時間推進，不使用 wall-clock sleep。
- 檢查 activity 前置依賴。
- 依 resource capacity 決定可否開始。
- 釋放已完成 activity 使用的資源。
- 產生 `ACTIVITY_STARTED`／`ACTIVITY_FINISHED` EventLog。
- 回傳 makespan、完成數、事件與各 activity 延誤。
- 相同模型目前可得到一致的事件結果。

`app/simulation/agent_world.py` 是 Agent 世界（ADR-008，提案）：Agent 逐分鐘觀察、決策、驗證、執行。預設 `schedule="engine"` 由引擎決定活動時間；`schedule="agents"` 讓排隊與講者超時延後活動（雙向）。原本 `app/agents/sandbox.py` 的服務台隊伍、座位、DISPATCH、補報到與前置時間已整合進來。

目前限制：

- 引擎是教學用自訂 `heapq` scheduler，尚未使用需求文件規劃的 SimPy adapter。
- `seed` 目前保留在 API／結果中，但引擎尚未使用隨機行為。
- 只有 activity、dependency、duration 與 resource capacity。
- 沒有 Authoritative World State 的完整 entity／space／message／belief 狀態。
- 沒有排隊服務率、取消、恢復流程或空間路徑；移動只是固定距離除以步速，情境的注入事件整場有效。
- `WorldEngine` 本身不含 Agent。人龍、座位上限、`DISPATCH` 與 Agent 影響活動時間（`schedule="agents"`）在 Agent 世界（見 3.4 與「Agent 世界」）。`/simulations/demo/run` 與 `/experiments` 不含 Agent；要模擬 Agent 用 `/agent-runs`。
- EventLog 尚未持久化為可重播的 run event stream。

### 3.4 Agent 與人因行為

🟡 已完成第一版（詳見 [`docs/AGENTS.md`](docs/AGENTS.md)）：

- `PopulationGenerator`／`PopulationConfig`：可重現的人口，分布、小組、族群、角色都可設定；內建 `conference`、`camp`、`accompanying_children`、`mobility_assistance`、`campus_open_day`；需求型族群只調整步速與同行人數，不依身分假設個性（[研究界線](docs/RESEARCH_GUARDRAILS.md) 第 3 條）。
- 參與者決策參數可用設定調整；提早離開與休息依活動時長換算機率（`leave_rate_per_hour`／`rest_rate_per_hour`）。
- `sandbox.py`：所有 agent 走完整場活動的最小世界（Helen 的參考實作）；功能已整合進 `app/simulation/agent_world.py`，新功能請加在 Agent 世界。
- `ParticipantPolicy`、`StaffPolicy`、`ScheduledRolePolicy`（講者），由 `AgentRuntime` 依角色分派；支援中文角色名。
- `ActionValidator`：檢查 agent ID、目的地、活動狀態、是否在現場、離場後不可行動、資源。
- 行動欄位統一為 `payload.target`（ADR-007，提案）。
- `archetypes.py`：LLM 產生人物原型與興趣，存檔後以 seed 分配；興趣會影響平行活動的選擇。
- Agent 世界：抵達（含提早到的前置時間）、移動、報到服務台隊伍、座位上限、參加、休息、離場、小組跟隨 leader、隊長調度（DISPATCH）、補報到；可選擇讓 Agent 影響活動時間。

⬜ 尚未完成：

- Social Graph、Communication Graph、訊息的資訊延遲／誤解（目前只有隊長 `DISPATCH` 調度）。
- 空間與局部資訊；座位與服務時間只能由 `AgentWorld` 參數與人口特徵設定，尚未寫進 `EventSimIR`。
- 參與者離開與休息的每小時發生率已依活動時長換算（議程切得較細不會讓更多人離開），但數值仍是未校準的示意值。
- 參數資料來源、微觀校準、消融實驗、公平性與無障礙驗證。

### 3.5 MySQL 與資料持久化

✅ 已完成：

- SQLAlchemy 2 + PyMySQL 連線設定。
- MySQL idle connection 的 `pool_pre_ping` 與 `pool_recycle=3600`。
- `Project` table。
- `Experiment` table，保存 seed、model JSON、result JSON、status 與 error。
- Alembic migration 管理資料表結構（`app/migrations/`）；Docker Compose 會先執行 `migrate` 服務，再啟動 API 與 Worker。流程見 [`docs/MIGRATIONS.md`](docs/MIGRATIONS.md)。
- MySQL 8.4 Docker service 與 named volume。
- 測試中檢查 MySQL dialect DDL 及 JSON round-trip。

🟡／⬜ 尚未完成：

- 沒有 owner、permission、document、extraction、assumption、model、agent template、scenario、run、event log、metric、risk、recommendation 等正式資料表。
- 沒有 Object Storage／本機檔案儲存層保存原始文件與大型事件紀錄。
- 沒有資料保留期限、備份、加密、租戶隔離與刪除流程。
- 需求文件建議 PostgreSQL；本 repository 已透過 ADR 選擇 MySQL 8.4。若要改回 PostgreSQL，需先做 ADR、migration 與相容性測試。

### 3.6 Redis、Celery 與非同步 Experiment

✅ 已完成的最小流程：

1. `POST /api/v1/experiments` 將模型與 seed 寫入 MySQL。
2. API 呼叫 `run_experiment.delay(experiment_id)`。
3. Redis 作為 Celery broker／result backend。
4. Worker 將狀態改為 `RUNNING`。
5. Worker 驗證 EventSim-IR 並執行 `WorldEngine`。
6. 成功時寫入 `DONE` 與 result JSON；例外時寫入 `FAILED` 與 error。

⬜ 尚未完成：

- idempotency key、重試上限、dead-letter／失敗任務管理。
- 任務取消、逾時、priority、resource quota 與不同專案隔離。
- 以 Celery 執行批次情境與 Monte Carlo（目前為命令列）、worker 水平擴充與 queue routing。
- run-level table、progress、event stream、metrics 與 tracing。
- API／job／run 的 correlation ID。

## 4. 現況架構

```mermaid
flowchart LR
    Client[前端／curl／OpenAPI Client]
    Gateway[digiRunner<br/>選用且需手動註冊]
    API[FastAPI API]
    Redis[(Redis<br/>Celery broker/result)]
    Worker[Celery Worker]
    Engine[WorldEngine<br/>EventSim-IR]
    MySQL[(MySQL 8.4<br/>Project/Experiment)]
    Docs[documents／knowledge／compiler<br/>企劃書 → EventSim-IR]
    LLM[Modal GPU<br/>vLLM + Qwen<br/>Agent profile]
    Gemini[Google Gemini API<br/>文件解析]
    Agents[AgentRuntime + AgentWorld<br/>命令列]
    Study[experiments／risks／optimization<br/>命令列]

    Client -->|REST /api/v1| API
    Client -. optional proxy .-> Gateway
    Gateway -. manual route .-> API
    API -->|同步 demo| Engine
    API -->|Project/Experiment CRUD| MySQL
    API -. enqueue .-> Redis
    Redis -. Celery task .-> Worker
    Worker --> Engine
    Worker -->|狀態與結果| MySQL
    API --> Docs
    Docs -->|HTTP 文件解析| Gemini
    Docs -. IR 由使用者送到 experiments .-> API
    Agents -. 人物原型 .-> LLM
    Agents --> Engine
    Study --> Engine
```

重要邊界：

- 獨立前端只能透過 FastAPI／Gateway 存取後端，不直接連 MySQL 或 Redis。
- digiRunner 是 API Gateway，不是 database、queue、Agent runtime 或 WorldEngine。
- API 與 Worker 共用同一份 EventSim-IR／SimulationResult 契約及 WorldEngine 程式碼。
- Agent 世界、情境研究、風險與最佳化都有可執行的第一版，可從命令列或背景執行 API（`/agent-runs`、`/studies`）使用。

## 5. 對照完整需求的模組進度

| 模組 | 狀態 | 現在已有 | 主要缺口 |
|---|---:|---|---|
| M01 Document Ingestion | 🟡 | PDF／Word／Excel／CSV／Markdown 讀取、來源位置、檔案雜湊。 | OCR、PDF 表格線還原、多日矩陣課表、檔案保存與版本。 |
| M02 Document Understanding | 🟡 | `ModalLLMAdapter`（Qwen）、規則找時程、分題詢問、引文核對、注入隔離、呼叫紀錄。 | 固定欄位與風險的召回率偏低；只用兩份真實企劃書試過，其中一份讀不出來。 |
| M03 Assumption & Provenance | 🟡 | `EvidenceSpan`、status、`Assumption`、`needs_review`。 | 持久化、核准狀態、UI 與版本。 |
| M04 Model Compiler | 🟡 | `SimulationModelCompiler`、缺值／衝突檢查、source mapping、model hash。 | 完整 IR、一個活動多場地。 |
| M05 Model Validator | 🟡 | ID、resource reference、dependency、cycle、缺值與衝突報告。 | 空間、時序窗口、排班、權限、單位。 |
| M06 Agent Configuration | 🟡 | 人口設定、四種內建行為、角色對照、人物原型。 | 校準、由 API／IR 選設定、社交與通訊。 |
| M07 World Simulation | 🟡 | heapq DES、Agent 世界第一版、ActionValidator。 | Agent 與活動雙向影響、空間、訊息、重播。 |
| M08 Communication & Social | ⬜ | 小組 leader 的選擇傳給成員。 | Message Engine、Communication／Social Graph、傳播延遲。 |
| M09 Scenario & Experiment | 🟡 | Baseline／Stress／Alternative、Monte Carlo、共同亂數、成對比較。 | 敏感度分析、API 與批次工作、Agent 納入實驗。 |
| M10 Risk & Causal Analysis | 🟡 | KPI、延誤風險、因果候選鏈、反事實重跑、事件證據。 | 湧現風險、Agent 事件納入分析、實證。 |
| M11 Optimization | 🟡 | 容量最佳化（窮舉／貪婪）、預算、Pareto、獨立樣本驗證。 | OR-Tools、時程與人力最佳化。 |
| M12 Dashboard & Export | ⬜ | FastAPI `/docs`；前端為獨立 repository。 | Workspace、Inspector、Builder、Replay、Risk Dashboard、報告匯出。 |

## 6. digiRunner 整合狀態

🟡 已有：

- Compose 的 `gateway` profile 與 digiRunner Open Source image。
- 管理介面 port `127.0.0.1:31080`。
- `docs/DIGIRUNNER.md` 的手動 API 註冊流程。
- FastAPI health、demo model 與 experiment API 可作為代理目標。

⚠️ 尚未完成端到端驗收：

- Compose 不會自動建立 Proxy Path。
- 尚未證明 Gateway health proxy 已成功。
- API enable／disable、Auth／API key、RBAC、監控、correlation ID 尚未驗收。
- Rate limit、timeout、SSE／WebSocket 及 upload size 需依固定 image tag 實測。
- AI Gateway 是否能在選定的開源版本使用仍待核實。
- 尚未完成需求文件 G1–G7 的 Feature Verification Matrix。

啟動 Gateway：

```bash
docker compose --profile gateway up -d digirunner
```

管理介面通常位於 `http://localhost:31080/dgrv4/login`。完成初次登入後應立即修改預設密碼，並依 `docs/DIGIRUNNER.md` 將 Target 指向 Docker network 內的 `http://api:8000`。

## 7. 快速啟動

### 7.1 完整 Docker Compose

需求：Docker Desktop／Docker Engine 與 Compose plugin。

```bash
cp .env.example .env
docker compose up --build -d
```

Windows PowerShell：

```powershell
Copy-Item .env.example .env
docker compose up --build -d
```

服務位置：

| 服務 | 位址 | 備註 |
|---|---|---|
| FastAPI Swagger | `http://localhost:8000/docs` | API 文件與手動測試。 |
| FastAPI Health | `http://localhost:8000/api/v1/health` | 宿主機可直接存取。 |
| MySQL | `127.0.0.1:3307` | 宿主機連線；容器內使用 `mysql:3306`。 |
| Redis | compose internal network | 預設不映射宿主機 port。 |
| digiRunner | `http://localhost:31080/dgrv4/login` | 只有 `gateway` profile 啟動時提供。 |

快速檢查：

```bash
curl http://localhost:8000/api/v1/health
curl -X POST http://localhost:8000/api/v1/simulations/demo/run \
  -H 'Content-Type: application/json' \
  -d '{"seed":42}'
```

PowerShell：

```powershell
Invoke-RestMethod -Method Get -Uri http://localhost:8000/api/v1/health
Invoke-RestMethod -Method Post `
  -Uri http://localhost:8000/api/v1/simulations/demo/run `
  -ContentType application/json `
  -Body '{"seed":42}'
```

### 7.2 FastAPI 在本機、MySQL／Redis 在 Docker

```bash
docker compose up -d mysql redis
# 專案使用 Python 3.14（見 .python-version，與 Dockerfile、CI 相同）
python3.14 -m venv .venv
# 啟用虛擬環境後
pip install -r requirements.txt
```

設定環境變數：

```bash
export DATABASE_URL='mysql+pymysql://plan2sim:dev_change_me@127.0.0.1:3307/plan2sim?charset=utf8mb4'
export CELERY_BROKER_URL='redis://127.0.0.1:6379/0'
export CELERY_RESULT_BACKEND='redis://127.0.0.1:6379/1'
export CELERY_ALWAYS_EAGER=1
uvicorn app.main:app --reload
```

若要在本機使用真正的非同步 Worker，需提供可連線的 Redis，將 `CELERY_ALWAYS_EAGER` 設為 `0`，並另外啟動：

```bash
celery -A app.workers.celery_app worker --loglevel=info
```

### 7.3 Agent 整場模擬（不需要資料庫）

```bash
pip install -r requirements.txt
python -m app.agents.sandbox --config conference --seed 1         # demo 活動 + 預設人口，印出摘要
python -m app.agents.sandbox --config campus_open_day --seed 1    # 混合族群
python -m app.agents.sandbox --seed 1 --json                      # 完整 JSON 報告
```

摘要會列出每個活動預定與實際的開始／結束時間、人數、最長隊伍、參與者離開原因、工作人員求助與派遣次數，以及異常警告。以 demo 原設定（200 位參與者、8 名工作人員、seed 1）為例，在未校準的參數假設下，報到會從預定的 20 分鐘拖到 68 分鐘，後面所有活動跟著延後；把工作人員增加到 20 名後，報到在 21 分結束。營隊等全程參加的活動請用 `--config camp`，否則長時間累積下來會有很多人提早離開。座位上限、指定延誤、講者等情境的用法見 [`docs/AGENTS.md`](docs/AGENTS.md) 第 8 節。

## 8. 非同步 Experiment 範例

先取得 demo model：

```bash
curl http://localhost:8000/api/v1/models/demo
```

再把取得的模型放入 `POST /api/v1/experiments`：

```json
{
  "model": {
    "name": "example",
    "resources": [{"id": "room", "capacity": 1}],
    "activities": [
      {
        "id": "session",
        "planned_start_min": 0,
        "duration_min": 30,
        "resource_id": "room",
        "depends_on": []
      }
    ],
    "agents": []
  },
  "seed": 42
}
```

API 回傳 Experiment ID 後，以 `GET /api/v1/experiments/{id}` 輪詢。現在沒有 progress 百分比，也沒有 SSE／WebSocket 推播。

## 9. 測試與 CI

現有測試覆蓋：

- Health、demo model 與同步 demo API。
- activity dependency、resource capacity 與結果可重現性。
- EventSim-IR 循環依賴拒絕。
- Agent contract、人口、參與者／工作人員／排程行為、`AgentRuntime` 與 Agent 世界的不變量。
- 參與者決策參數設定與 Sandbox 整場模擬（無人卡住、不超過座位、沒報到不進場、所有人最後離開、可重現）。
- policy 與 `ActionValidator` 的整合。
- 文件讀取、知識庫生成、編譯與文件 API；LLM 一律用假回應。
- 情境、Monte Carlo、KPI、風險與最佳化。
- MySQL 8.4 DDL、connection recycle、Project persistence、Experiment JSON round-trip。

本機快速測試：

```bash
pip install -r requirements.txt
pytest -q
```

`tests/conftest.py` 在沒有設定 `DATABASE_URL` 時自動改用暫存 SQLite，並設 `CELERY_ALWAYS_EAGER=1`，所以不需要啟動 MySQL 或 Redis。要對 MySQL 跑測試時，自行設定 `DATABASE_URL` 即可（conftest 不會覆蓋）。

對 MySQL 跑完整測試（含 migration 測試的 MySQL 版本），可用一個用完即刪的容器，不影響 compose 的開發資料庫：

```bash
docker run -d --rm --name plan2sim-mysql-test -p 127.0.0.1:3399:3306 \
  -e MYSQL_ROOT_PASSWORD=ci_root_password -e MYSQL_DATABASE=plan2sim_ci \
  -e MYSQL_USER=plan2sim -e MYSQL_PASSWORD=ci_password mysql:8.4
# 等容器就緒（約 10 秒）後：
DATABASE_URL='mysql+pymysql://plan2sim:ci_password@127.0.0.1:3399/plan2sim_ci?charset=utf8mb4' \
MYSQL_ADMIN_URL='mysql+pymysql://root:ci_root_password@127.0.0.1:3399/?charset=utf8mb4' \
pytest -q
docker stop plan2sim-mysql-test
```

`MYSQL_ADMIN_URL` 是可建立資料庫的帳號；migration 測試用它建立並刪除自己的暫存資料庫。沒設定時這幾個測試會跳過。

資料表結構變更必須新增 Alembic migration，流程見 [`docs/MIGRATIONS.md`](docs/MIGRATIONS.md)。

若本機未安裝 Python，可在後端根目錄用 Docker 執行測試（macOS／Linux shell）：

```bash
# 暫存 SQLite 測試資料庫，容器退出後即移除
docker compose run --rm --no-deps \
  -v "$PWD/tests:/code/tests:ro" -v "$PWD/pytest.ini:/code/pytest.ini:ro" \
  -e DATABASE_URL=sqlite:////tmp/plan2sim-test.db -e CELERY_ALWAYS_EAGER=1 \
  api pytest -q tests

# MySQL 整合測試：先啟動上述後端服務；會在本機開發資料庫新增測試紀錄
docker compose run --rm --no-deps \
  -v "$PWD/tests:/code/tests:ro" -v "$PWD/pytest.ini:/code/pytest.ini:ro" \
  -e CELERY_ALWAYS_EAGER=1 api pytest -q tests
```

### 成對 Scenario 比較

Scenario 工具會以相同 seed 產生兩個替代情境：所有資源容量加 1，以及所有活動預定開始時間延後 5 分鐘。執行結果包含活動排程、資源容量、資源忙碌時間和尖峰同時使用量。容量變更必須讓每項資源容量至少為 1。`injected_events` 支援 `ACTIVITY_DELAY`、`DURATION_SCALE`、`CAPACITY_LOSS` 等事件，於執行前套用到模型，整場有效。

```python
from app.experiments.scenarios import Scenario, ScenarioGenerator, ScenarioRunner
from app.simulation.examples import demo_model

baseline = Scenario(name="demo", seed=42)
scenarios = ScenarioGenerator().generate(baseline)
results = ScenarioRunner().run(demo_model(), scenarios)

for result in results:
    print(f"情境：{result.scenario.name}")
    print(f"總工期：{result.simulation.makespan_min} 分鐘")
    print(f"資源容量：{result.resource_capacity}")
    print(f"資源忙碌時間：{result.resource_busy_min}")
    print(f"資源尖峰使用量：{result.resource_peak_concurrency}")
```

### Agent 行動驗證（ActionValidator）

Agent 只能提出 `ActionProposal`，不得直接修改世界狀態。`ActionValidator` 會檢查 Agent 身分、是否已離場、目的地可達性、是否在活動現場、活動前提與指定資源是否可用。行動目標統一放在 `payload["target"]`（ADR-007）：

```python
from app.contracts.schemas import ActionProposal, ActionType, AgentState
from app.simulation.action_validator import ActionValidationContext, ActionValidator

action = ActionProposal(
    agent_id="participant-1",
    action_type=ActionType.ATTEND,
    payload={"target": "keynote", "resource_id": "main_hall"},
)
state = AgentState(agent_id="participant-1", location="keynote")
context = ActionValidationContext(
    available_resources=frozenset({"main_hall"}),
    task_preconditions={"keynote": True},
)
is_valid = ActionValidator().validate(action, state, context)
```

`MOVE` 需在 context 提供 `accessible_destinations`；`JOIN`／`ATTEND` 需 Agent 位於 target 並提供 `task_preconditions`。缺少必要的世界資訊時，驗證會拒絕該行動（fail closed）。

### 情境、風險與最佳化研究

```bash
# demo 模型；輸出已存在時不會覆蓋，要覆蓋加 --overwrite
python -m app.experiments.study --seed 42 --replications 200 --out report.json

# 自己的 EventSimIR，並限制可增加的資源與預算
python -m app.experiments.study --model my_ir.json --out report.json \
  --constraints '{"max_added_capacity":{"room":2},"cost_per_unit":{"room":100},"budget":200}' \
  --goals '{"minimize":"total_delay_min"}'
```

- 隨機性在執行前抽樣活動時長（lognormal，**未校準**）；各情境用共同亂數，可成對比較。
- 延誤以原計畫的預定開始時間計算。
- 風險的因果鏈只是候選，反事實結果僅在本模型與假設下成立。
- 尚未包含 Agent 行為；注入事件整場有效，不支援中途變動。

### Agent 世界

```bash
python -m app.simulation.agent_world --seed 42
python -m app.simulation.agent_world --seed 42 --schedule agents --config campus_open_day
python -m app.simulation.agent_world --model my_ir.json --seed 42   # 模型必須有 agents
```

```python
from app.agents.runtime import AgentRuntime
from app.simulation.agent_world import AgentWorld

world = AgentWorld(model, AgentRuntime(model, config="conference", seed=42),
                   schedule="agents",              # 預設 "engine"：活動時間由 WorldEngine 決定
                   seats={"workshop_A": 60},        # 座位上限（預設不限）
                   grant_late_required=True)        # 是否受理遲到者補報到
result = world.run(seed=42)
```

| 項目 | `schedule="engine"`（預設，ADR-008） | `schedule="agents"` |
|---|---|---|
| 活動時間 | `WorldEngine` 決定（含資源互斥容量） | 世界自己決定：預定時間到、依賴結束、資源有空才開始 |
| 報到隊伍沒排完 | 照預定結束，沒排到的人請求補辦 | 延長到隊伍清空（最多 60 分鐘），後面的活動跟著延後 |
| 講者超時 | 不影響 | 加到活動長度 |

### Agent 世界與情境研究 API

兩者都比照 `/experiments`：`POST` 檢查參數後回 HTTP 202 與 `id`，由 Celery worker 執行，結果存在 `simulation_runs` 資料表（migration `0002`）；再以 `GET` 查詢 `PENDING／RUNNING／DONE／FAILED` 與結果。參數錯誤在建立時就回 422，不會等到背景執行才失敗。

```bash
# Agent 世界：body 是 EventSimIR（必須有 agents）加上選填參數
curl -X POST localhost:8000/api/v1/agent-runs -H 'content-type: application/json' -d '{
  "model": {...}, "seed": 42,
  "population": "conference",            # preset 名稱：conference、camp、accompanying_children、mobility_assistance、campus_open_day
                                         # 營隊等全程參加的活動用 camp，否則很多人會提早離開
  "population_overrides": null,          # 深層合併到 preset 的部分設定（同 PopulationConfig.with_overrides）
  "schedule": "engine",                  # 或 "agents"
  "seats": {"workshop_A": 60}, "service_activities": null, "grant_late_required": true,
  "generate_archetypes": null,           # 用 Qwen 產生人物原型，例如 {"event": "活動描述", "counts": {"participant": 6, "staff": 4}}
  "archetypes": null                     # 或沿用上一次結果的 result.archetypes.set（不呼叫 LLM），兩者擇一
}'
curl localhost:8000/api/v1/agent-runs/<id>                          # 摘要：人數、各活動參加、離場原因、警告…
curl 'localhost:8000/api/v1/agent-runs/<id>/events?offset=0&limit=500&agent_id=<agent>'
curl 'localhost:8000/api/v1/agent-runs/<id>/agents?offset=0&limit=500'

# 情境研究：同 python -m app.experiments.study 的參數
curl -X POST localhost:8000/api/v1/studies -H 'content-type: application/json' -d '{
  "model": {...}, "seed": 42, "replications": 200, "sigma": 0.2, "low": 0.5, "high": 2.0,
  "constraints": {"max_added_capacity": {"room": 2}, "cost_per_unit": {"room": 100}, "budget": 200},
  "goals": {"minimize": "total_delay_min"}
}'
curl localhost:8000/api/v1/studies/<id>
```

- 人口設定只接受 preset 名稱加 `population_overrides`，不接受檔案路徑（命令列的 `--config` 可以）。
- 人物原型（Agent profile）：`generate_archetypes` 在 worker 裡呼叫 Modal 上的 Qwen（需要 `LLM_BASE_URL`／`LLM_API_KEY`，
  冷啟動可能要數分鐘），每個角色一次呼叫；LLM 失敗時這筆執行標 `FAILED`。摘要的 `archetypes.set` 是產生的原型，
  下次放進 `archetypes` 即可重現同樣的分配。用了原型時 `/agents` 每位 Agent 多一個 `profile`（角色、原型名稱、goals）。
  goals 是給人看的描述，policy 只看得懂 interests（活動 id 或主題），所以原型通常不改變模擬結果。
- 規模上限：`MAX_AGENT_RUN_AGENTS`（預設 5000 人）、`MAX_STUDY_REPLICATIONS`（預設 1000 次）。5000 人約 5 秒、事件約 6 萬筆、明細約 10 MB。
- 逐筆事件與最終狀態整份存在一個 JSON 欄位，每次讀一頁都會載入整份；人數多時分頁較慢。
- 沒有授權，也沒有列表、取消、刪除與保存期限；結果含完整模型，請勿放入個資。
- 參數與命令列相同，都**未校準**，結果只在模型與假設下成立。

兩種模式共用：有工作人員時第一個時段是服務台（工作人員依 `service_time_mean_min` 服務排隊的人）、座位上限、隊長 DISPATCH 調度、補報到、提早到的前置時間（事件時間換算回原議程，可能是負數）。沒有空間與局部資訊。

CI 設定（`.github/workflows/ci.yml`，`main` 上目前被移到 `.archify/.github`，不會執行）包含：

1. SQLite／Celery eager 的 unit test job。
2. MySQL 8.4 service 的 integration test job。

尚未建立的測試：

- 真實 Redis／Celery worker 端到端測試。
- digiRunner proxy／auth／rate-limit smoke test。
- 呼叫真實 Modal 的自動化測試（目前為手動驗證）。
- 事件 replay test。
- performance、load、security 與 empirical validation。

SQLite 只用於快速測試，不是開發或正式儲存方案。

## 10. 與完整設計文件的已知差異

| 項目 | 設計文件目標 | 目前 repository |
|---|---|---|
| Repository | 建議 monorepo | 前後端分為獨立 repositories。 |
| Database | PostgreSQL + Object Storage | MySQL 8.4；尚無 Object Storage。 |
| Simulation clock | SimPy 主時鐘 | 自訂 `heapq` 教學引擎。 |
| Workers | Document／Model／Simulation／Analysis／Optimization 分工 | 單一 Celery simulation task。 |
| EventSim-IR | 完整 Project／Space／Event／Behavior／Assumption | 最小 Resource／Activity／AgentTemplate。 |
| Agents | 異質性、局部資訊、社交與行為模組 | 可設定人口、四種行為、第一版 Agent 世界；無社交與通訊。 |
| Experiments | Baseline／Stress／Alternative／Monte Carlo | 命令列已支援；API 仍是單一 model + seed。 |
| Risk／Optimization | KPI、風險鏈、對照驗證、OR-Tools | 命令列第一版，未用 OR-Tools，未接 API。 |
| API Gateway | 對外 API 治理、授權、觀測 | 選用容器及手動指南，未完成驗收。 |
| UI／Report | 7 個主要畫面、重播、比較與報告 | 本 repository 不含前端；後端尚無 report API。 |

這些差異不一定都是缺陷。例如 MySQL 與獨立 repositories 是目前 ADR 已採納的架構決策；若要改變，需先評估契約、migration、部署與團隊分工。

## 11. 建議開發順序

### Phase 1：完成可驗收的模型閉環

- 文件上傳與基本 PDF／Word／表格解析。
- EvidenceSpan、Assumption、source mapping 的持久化。
- `SimulationModelCompiler` 與擴充 EventSim-IR。
- validation report 與 model version；新資料表一律以 Alembic migration 新增。
- 一份真實校園活動資料可從文件走到可執行模型。

### Phase 2：擴充 World 與 Agent

- 導入 SimPy adapter 或明確保留 heapq 引擎的 ADR。
- 建立區域圖、移動、資源取得／釋放、事件重播。
- ✅ Participant／Staff policy、Synthetic Population、Action Validator 與第一版 Agent 世界（見 `docs/AGENTS.md`）。
- 局部 Observation、群組與 Communication Engine。

### Phase 3：完成情境、風險與比較

- Baseline／Stress／Alternative 與 Monte Carlo batch。
- Common Random Numbers、敏感度、KPI 與 paired comparison。
- RiskFinding evidence chain 與反事實驗證。
- Constraint optimizer 與重新模擬驗證。

### Phase 4：平台治理與產品化

- digiRunner G1–G7 驗收、Auth／RBAC、correlation ID 與 tracing。
- Object Storage、資料保留、備份、取消、retry、quota。
- 前端 Model Builder、Replay、Risk Dashboard、Decision Comparison。
- 報告匯出、效能／資安／實證校準與外部驗證。

每個 Phase 的完成條件應是可重跑的測試與 demo，不是只有類別、畫面或文件存在。

## 12. Repository 結構

```text
tpiA_backend/
├── app/
│   ├── agents/           # 人口、policy、AgentRuntime、人物原型、sandbox
│   ├── api/              # FastAPI routes（含 documents）
│   ├── compiler/         # 事實 → EventSimIR、缺值／衝突檢查
│   ├── contracts/        # EventSim-IR、Agent、Experiment 共用 schema
│   ├── core/             # 環境設定
│   ├── documents/        # 讀檔、規則／LLM 抽取、輸出
│   ├── experiments/      # 情境、Monte Carlo、KPI、study 命令列
│   ├── knowledge/        # 企劃書 → 知識庫
│   ├── llm/              # ModalLLMAdapter（OpenAI 相容 API）
│   ├── optimization/     # 容量最佳化
│   ├── risks/            # 風險與因果候選
│   ├── simulation/       # WorldEngine、ActionValidator、Agent 世界
│   ├── workers/          # Celery app 與 run_experiment task
│   ├── db.py             # SQLAlchemy engine、Project、Experiment
│   └── main.py           # FastAPI application entry point
├── modal_app/            # 在 Modal GPU 上部署 vLLM + Qwen
├── scripts/              # build_knowledge.py、try_compile.py
├── docs/                 # 契約、ADR、Agent、Modal、研究界線、分工、分支改動紀錄
├── tests/                # 單元與整合測試
├── .github/workflows/    # SQLite unit + MySQL integration CI
├── docker-compose.yml    # MySQL、Redis、API、Worker、選用 digiRunner
├── Dockerfile
└── requirements.txt
```

## 13. 前端串接

前端位於獨立 repository，開發環境可設定：

```text
NEXT_PUBLIC_API_BASE_URL=http://localhost:8000
```

後端預設：

```text
CORS_ORIGINS=http://localhost:3000
```

後端 OpenAPI (`/openapi.json`) 是目前跨 repository API 契約的 Source of Truth。Breaking change 需先更新契約、測試及前端，並依 `docs/DECISIONS.md` 提交 ADR。

## 14. 研究與安全界線

- 未經校準時，只能聲明「在指定模型與假設下」的結果。
- 不以性別、年齡、障礙等單一屬性推導性格、能力或行為。
- Agent／LLM 只能提出 ActionProposal，不能直接修改世界狀態或資源。
- 真實個資、企劃內部文件與密鑰不得提交 Git 或傳給未核准的模型。
- digiRunner 與應用層各自負責不同安全邊界；Gateway 不取代資料授權。
- 真實部署前必須更換 `.env` 範例密碼、使用 TLS、最小權限、密鑰輪替與映像掃描。
- `POST /api/v1/documents/knowledge` 會在 HTTP 請求內同步呼叫 LLM（單次呼叫 timeout 預設 600 秒），目前**有基本請求限制、沒有授權**。對外部署前必須確認：
  - **授權**：預定由 digiRunner Gateway 負責，尚未實作；呼叫端需經驗證，並能追溯是誰上傳、誰可讀取結果。
  - **請求限制**：已有第一版（`app/api/limits.py`）——全 API 同時最多 `KNOWLEDGE_MAX_CONCURRENT`（預設 2）個請求，每個來源 IP 每小時最多 `KNOWLEDGE_HOURLY_LIMIT`（預設 10）次，超過回 429 與 `Retry-After`，不排隊。計數在記憶體，只在單一 API 程序下正確、重啟歸零；經 Gateway 轉送時所有人共用 Gateway 的 IP 額度。授權完成後應改為依使用者計算，並加上 LLM 用量（token）上限。上傳大小只有應用層 20 MB 檢查。
  - **背景任務**：改為回傳 202 與任務 id，由 Celery worker 執行並提供狀態查詢（可比照 `/experiments`）、逾時、重試與取消；結果含企劃書原文，需訂保存期限。

更多細節請閱讀：

- `docs/AGENTS.md`
- `docs/ANNIE_CHANGES.txt`
- `docs/CONTRACTS.md`
- `docs/DECISIONS.md`
- `docs/DIGIRUNNER.md`
- `docs/MIGRATIONS.md`
- `docs/MODAL_LLM.md`
- `docs/RESEARCH_GUARDRAILS.md`
- `docs/ROADMAP.md`
- `docs/TEAM_HANDOFF.md`

## 15. 目前最重要的事實

現在可以展示的是：**一個有 API、MySQL、Redis/Celery 的後端；格式合適的單日企劃書可以經人工補值後編譯成模型並模擬，另可從命令列或 API 執行可重現的 Agent 世界、情境比較、風險與容量最佳化。**

現在還不能宣稱的是：**已能從任何真實企劃自動建立完整活動數位分身、模擬經校準的人因行為、發現可信的湧現風險，或自動提出並驗證最佳改善方案。**

## 16. 企劃書 → 知識庫 → 模擬模型（Document＋Compiler）

所有企劃書統一整理成 **Activity Knowledge Base** markdown，經人工檢查後再編譯成 `EventSimIR`，最後交給既有的 experiments API 模擬。

```text
企劃書（PDF／Word／Excel／CSV／Markdown／純文字）
   │  ① 以 LLM 整理（預設 Gemini，會把文件內容送到 Google；可改用 Modal 上的 Qwen）
   ▼
<檔名>.knowledge.md   ← 統一格式，給人檢查、可直接修改
<檔名>.knowledge.json ← 結構化資料＋LLM 原始輸出＋引文驗證紀錄
   │  ② 以規則編譯（不呼叫 LLM、結果可重現）
   ▼
EventSimIR ──③──▶ POST /api/v1/experiments
```

### LLM 設定

兩個 LLM 分工：**文件解析**（本節的 ①、`try_compile.py --llm`）用 Google Gemini，
**Agent profile**（人物原型，`app/agents/archetypes.py`）用 Modal 上的 Qwen。
程式裡分別用 `document_llm()`、`agent_llm()` 取得（`app/llm/adapter.py`）。

在 `.env` 加上（真正的金鑰只放 `.env`，不可 commit）：

```bash
# 文件解析：Google AI Studio 的金鑰。設 DOCUMENT_LLM_PROVIDER=modal 時文件解析也改用 Qwen
DOCUMENT_LLM_PROVIDER=gemini
GEMINI_API_KEY=你的 Gemini 金鑰
GEMINI_MODEL=gemini-3.5-flash
GEMINI_TIMEOUT_SECONDS=120
# Agent profile：Modal 上的 Qwen
LLM_BASE_URL=https://<你的 Modal 網址>/v1
LLM_API_KEY=與 Modal secret 相同的密碼
LLM_MODEL=Qwen/Qwen2.5-7B-Instruct
LLM_TIMEOUT_SECONDS=600
# 選填：保存每次 LLM 的輸入輸出供重播（內容含文件原文，該資料夾不可 commit）
LLM_LOG_DIR=
```

部署方式見 `docs/MODAL_LLM.md`。知識庫生成會分成約 14 次小呼叫：時程時間由規則找出，模型只判讀活動名稱（表頭標明活動欄時由規則直接取用）、地點與組別，其餘欄位分題詢問並逐項核對引文。

Docker Compose 會把這些變數傳進 api／worker 容器。在 Docker 外直接執行 Python 時，需先載入 `.env`，例如 `set -a; source .env; set +a`（`scripts/` 底下的腳本會自動讀取 `.env`）。

### 命令列使用

```bash
# ① 企劃書 → 知識庫（輸出檔已存在時不會覆蓋，要覆蓋請加 --overwrite）
python scripts/build_knowledge.py my_plan.pdf

# ② 知識庫 → EventSimIR → 模擬（同時輸出 <檔名>.extraction.json）
python scripts/try_compile.py my_plan.knowledge.md --default-capacity 1 \
  --assume "activities.歸賦.duration_min=15" --json my_plan.ir.json

# ③ 情境、風險與最佳化研究
python -m app.experiments.study --model my_plan.ir.json --out my_plan.report.json
```

- `--assume 欄位=值`：補上文件缺少的值，可重複使用
- `--allow-incomplete`：時程讀不出來或活動少於 2 個時仍繼續（預設會停止）
- `--no-infer-dependencies`：不推論單線時程的前置活動（見下方 API 說明）
- `--default-capacity N`：文件沒寫場地容量時，假設每個場地同時容納 N 個活動（僅供測試）
- 也可以直接對原始企劃書執行 `try_compile.py <檔案> --llm`，跳過知識庫步驟

### API

| 端點 | 用途 | 輸入（multipart/form-data） |
|---|---|---|
| `POST /api/v1/documents/knowledge` | 企劃書 → 知識庫（呼叫 LLM） | `file` |
| `POST /api/v1/documents/compile` | 知識庫 → EventSimIR（只用規則） | `file`、選填 `assumptions`（JSON 陣列） |

```bash
# ① 產生知識庫，回應中的 markdown 欄位即為知識庫全文
curl -F "file=@my_plan.pdf" http://localhost:8000/api/v1/documents/knowledge

# ② 編譯；缺值時回傳 422，detail.issues 列出所有問題
curl -F "file=@my_plan.knowledge.md" \
     -F 'assumptions=[{"field_path":"resources.崙暉樓.capacity","value":1,"rationale":"場地組確認"}]' \
     http://localhost:8000/api/v1/documents/compile
```

- compile 成功時回傳 `ir`、`model_hash`、`needs_review`（推論／估計／人工假設，需請使用者確認）、`warnings`、`report`。
- **前置活動推論**：文件沒寫任何前置活動、且時程是單線（依開始時間排序後不重疊）時，每個活動推論為依賴前一個活動（`inferred`，列在 `needs_review`），延誤會沿時程往後傳。時程有重疊時不推論，`warnings` 會有 `dependencies_not_inferred`；文件有寫前置活動時完全照文件。不成立的連結以 assumption 把 `activities.<id>.depends_on` 設為 `[]`；整個關掉用表單欄位 `infer_dependencies=false`。
- **休息吸收延誤**：名稱是「休息」「下課」「中場休息」「茶敘」的活動推論 `min_duration_min`＝原時長一半（`inferred`，未校準）：前面延誤時休息縮短，最短到這個值（ADR-009）。單一活動不縮短：assumption 把 `activities.<id>.min_duration_min` 設成和 `duration_min` 相同；整個關掉用表單欄位 `compress_breaks=false`。
- 將 `ir` 作為 `model` 送到 `POST /api/v1/experiments` 即可執行模擬。
- 錯誤碼：
  - 415：不支援的檔案格式
  - 413：檔案超過 20 MB
  - 400：空檔或 assumptions 格式錯誤
  - 422：編譯失敗，或時程讀不出來（多日矩陣課表、時段太少）
  - 503：未設定 LLM 網址或金鑰
  - 502：LLM 呼叫失敗
- knowledge 端點為同步處理，前端的 HTTP timeout 建議設定 600 秒以上（Modal 冷啟動）。

### 知識庫標記

| 標記 | 意義 |
|---|---|
| `[p.N]` | 企劃書第 N 頁明確寫出（confirmed） |
| `[推算：…]` | 由文件數字或名單推算，需人工確認（inferred） |
| `[待補]` | 文件未提供；編譯時必須以 assumption 補上 |
| `[待查證]` | LLM 給的引文在原文中找不到，需人工核對（unverified） |

標記（`Source` 欄，或寫在值後面）會傳到編譯結果：`[推算]` 最多為 inferred，`[待查證]` 為 unverified，重新解析不會變成 confirmed。只有 unverified 的值時編譯失敗（API 回 422，issue code 為 `unverified`，選填欄位也一樣）。處理方式：核對原文後把標記改成 `[p.N]`、刪除錯誤的列，或以 assumption 逐欄指定。

知識庫的時程表（`Start | End | Activity | Venue | …`）、Agents 表（`Role | Count | Includes | Source`）與場地表（`Venue | Usage | Capacity | …`）可直接被規則編譯器讀取。若人工修改，請保留這三張表的表頭。

**角色人數 → `agents`**：產生知識庫時，LLM 另外列出文件中的角色與人數（例如學員、隊輔、講師），每項都要核對引文；用算的（例如 8 小隊 × 4 人）標 `[推算]`，人數不在引文中標 `[待查證]`，同一角色有不同人數也標 `[待查證]` 並列入資料品質問題。LLM 沒列出參加者或工作人員時，退回使用已核對的 Expected Participants／Expected Attendance／Total Staff。Agents 表的 Role 是行為類型（participant、staff、speaker、security、volunteer），同類型的文件角色會加總（加總後標 `[推算]`），所以編譯出的 `agents` 可以直接給 `AgentRuntime` 使用。文件沒有人數時，Agents 表留白，模型不含 agents。

### 相關程式

```text
app/documents/   loaders（讀檔）、extractors（規則／LLM 抽取）、export（輸出 JSON）
app/knowledge/   schema（知識庫格式）、generator（LLM＋引文驗證）、render（輸出 markdown）
app/compiler/    fields（欄位路徑）、compiler（事實 → EventSimIR、缺值／衝突檢查）
app/llm/         adapter（文件解析用 Gemini、Agent profile 用 Modal Qwen；重試、token 紀錄、重播 log）
app/api/documents.py   上述兩個 API 端點
scripts/         build_knowledge.py、try_compile.py
```

### 測試

```bash
pytest -q
```

LLM 相關測試都使用假的回應，不會呼叫 Gemini 或 Modal，也不需要金鑰。

### 限制與注意事項

- **LLM 整理的結果必須人工檢查。** 引文驗證只確認摘錄的原文存在，不保證表格中每一欄都和原文一致（例如負責人、人數推算）。同一份文件每次執行的結果也可能略有不同。
- PDF 只讀文字層，不支援掃描檔（沒有 OCR）。
- 時程要是「每列一個活動」。多日、一欄一天的矩陣課表會直接報錯，不會呼叫 LLM。
- 固定欄位（人數、目的、器材）與風險常抓不到或標「待查證」；負責人只保留組別，不寫姓名。人名判斷靠規則，可能漏判。
- 角色人數由 LLM 判讀、程式核對引文；名單要數人頭的人數容易出錯，[推算] 的值都要人工確認。Agents 表以行為類型加總，同類型角色（例如隊輔與工作人員）在模擬中行為相同。
- `EventSimIR` 一個活動只能對應一個場地，因此「多個教室同時進行的闖關輪替」目前無法模擬；擴充需經全組契約審查（ADR）。
- 上傳的文件、知識庫和假設目前都不會存進資料庫。
- 企劃書通常含個資：依 `docs/RESEARCH_GUARDRAILS.md` 第 7 點，送到外部 LLM 前須取得團隊核准；企劃書及產生的 `*.knowledge.*`、`*.extraction.json` 不可 commit。

**不要把 `.env`、本機資料庫或密碼加入 Git。** 資料表結構由 Alembic migration 管理，見 [`docs/MIGRATIONS.md`](docs/MIGRATIONS.md)；正式權限機制仍是後續開發任務。
