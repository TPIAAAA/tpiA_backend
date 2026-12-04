# Architecture Decision Records (ADR)

重大架構變更、資料契約修改、Gateway 調整均需在 PR 裡附上 ADR。

- 決策編號、日期、負責人、背景與取捨
- 受影響的端點、Schema、測試與回退計畫

## 已採納的決策

- ADR-001：前後端分為 `plan2sim-frontend` 與 `plan2sim-backend` 兩個獨立 Git repository。
- ADR-002：後端使用 MySQL 8.4 + SQLAlchemy 2 + PyMySQL；Redis 僅用於工作佇列。
- ADR-003：Agent 僅提交 ActionProposal，由 World Engine 驗證，禁止直接修改世界狀態。
- ADR-004：digiRunner 為 API Gateway，不是 World Engine；API 需依選定版本手動註冊。
- ADR-005：教學 Demo 暫採 heapq 事件時鐘；學生可透過 adapter 評估 SimPy，但須維持契約相容。
- ADR-006：跨 repo 合約由後端 FastAPI OpenAPI 作為 Source of Truth；任何破壞式修改需協調前端。
- ADR-007（提案，2026-11-30，待 B、C 審查）：`ActionProposal.payload` 統一用 `target` 表示行動對象的活動 id。
  - 背景：policy 送 `target`，ActionValidator 讀 `destination`／`activity_id`，兩邊測試各自通過，但所有 `MOVE`／`JOIN`／`ATTEND` 都被拒絕。
  - 取捨：選 `target` 是因為三個 policy 與 `docs/AGENTS.md` 已使用，只需改驗證器；不同時支援兩套欄位，避免意義不一致。
  - 影響：`app/simulation/action_validator.py` 與其測試；共用 Pydantic schema、API 端點不變。驗證器另要求已離場者只能 `WAIT`、`JOIN`／`ATTEND` 必須在現場。
  - 回退：還原 `action_validator.py` 與測試。
- ADR-008（提案，2026-11-30，待 B、C 審查）：Agent 第一版以 `app/simulation/agent_world.py` 疊在 `WorldEngine` 之上，單向（Agent 跟著活動走，不影響活動時間）。
  - 取捨：不改 `WorldEngine`、`SimulationResult` 與 API；雙向影響、每人容量、服務時間、空間需擴充 `EventSimIR`，留待另一份 ADR。
  - 回退：移除該檔案，不影響既有模擬。
  - 補充（2026-12-03）：`app/agents/sandbox.py` 的規則（服務台隊伍、座位、DISPATCH、補報到、前置時間）整合進 `agent_world.py`。單向仍是預設；另加選用的 `schedule="agents"`（雙向：服務台延長、講者超時、依賴與資源互斥由世界判斷），不改 `WorldEngine`、`SimulationResult` 與共用 schema。補報到改為預設受理，與 sandbox 一致。
- ADR-009（提案，2026-12-04，待 B、D 審查）：`ActivitySpec` 加選填 `min_duration_min`，晚開始的活動可縮短（休息吸收延誤）。
  - 背景：實際企劃書串成依賴鏈後，休息是固定長度，任何超時都一路傳到最後（baseline total_delay 約 850 分）；實務上工作人員會縮短休息趕進度。
  - 取捨：只加一個選填欄位，`None` 代表固定時長，既有模型與 API 行為不變；`WorldEngine` 與 Agent 世界 `schedule="agents"` 共用 `effective_duration()`。編譯器只對名稱明確是休息的活動推論（時長一半，未校準，inferred）。午餐等不自動壓縮。
  - 影響：`app/contracts/schemas.py`、`app/simulation/engine.py`、`app/simulation/agent_world.py`、`app/compiler/`、`POST /documents/compile`（新表單欄位 `compress_breaks`）。OpenAPI 只多一個選填欄位，前端不需改。沒設定時 `model_hash` 不變。
  - 回退：移除欄位與 `effective_duration()`；已存的模型 JSON 若含 `min_duration_min` 需先刪掉該鍵。

