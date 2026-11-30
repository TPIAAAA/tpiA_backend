# Agent 人口模型與行為策略

這份文件說明 `app/agents/` 裡已實作的三個部分，以及引擎要怎麼接上它們：

| 模組 | 檔案 | 做什麼 |
|---|---|---|
| 人口產生器 | [population.py](../app/agents/population.py) | 依 `AgentTemplate` 產生可重現的 `AgentProfile` |
| 參與者策略 | [student_participant_policy.py](../app/agents/student_participant_policy.py) | 參與者每個時間點要做什麼（FSM + utility） |
| 工作人員策略 | [staff_policy.py](../app/agents/staff_policy.py) | 工作人員的 SOP、求助與調度 |
| 共用議程工具 | [agenda.py](../app/agents/agenda.py) | 時段分組、依賴排序、活動實際狀態判斷 |

> ⚠️ **目前還沒接進 `WorldEngine`。** 三個模組都能獨立使用和測試，但引擎還不會呼叫 policy，也還不會更新 `AgentState`。接上之前要先照第 5 節的約定實作狀態更新。

共用 schema（`app/contracts/schemas.py`）**沒有修改**，所有新資料都放在既有欄位裡：`AgentProfile.attributes`、`AgentState.beliefs`、`ActionProposal.payload`。

## 1. 快速使用

```python
from app.agents.population import PopulationGenerator
from app.agents.student_participant_policy import ParticipantPolicy
from app.agents.staff_policy import StaffPolicy
from app.contracts.schemas import AgentState, Observation
from app.simulation.examples import demo_model

model = demo_model()
profiles = PopulationGenerator().generate(model.agents, seed=42)   # 200 參與者 + 8 工作人員

participant_policy = ParticipantPolicy.from_model(model, seed=42)
staff_policy = StaffPolicy.from_model(model)

p = profiles[0]
action = participant_policy.decide(
    p,
    AgentState(agent_id=p.agent_id),
    Observation(agent_id=p.agent_id, sim_time_min=0),
)
print(action.action_type, action.payload["reason"])
```

兩個 policy 都是**無狀態**的：只根據輸入的 profile、state、observation 提出一個 `ActionProposal`，不會修改任何輸入。真正的狀態由引擎維護。

## 2. 人口產生器 `PopulationGenerator`

```python
PopulationGenerator(topics=("lecture", "workshop", "social"), strict_roles=False)
    .generate(templates: list[AgentTemplate], seed: int) -> list[AgentProfile]
```

### 2.1 基本規則

- 每個 template 依 `count` 產生對應數量的 profile。
- `agent_id` 格式為 `participant_0001`、`staff_0001`。同一角色出現在多個 template 時，編號會接續，不會重複。
- **可重現**：亂數由 `(seed, 用途, agent_id)` 經 SHA-256 推導，不使用 Python 內建的 `hash()`（每次執行結果都會不同）。
  - 相同 templates + seed → 完全相同的輸出。
  - 每個 agent 有自己的亂數，增加其他角色的人數不會改變既有 agent 的特徵。

### 2.2 角色對照

`role` 會先經過 `ROLE_ALIASES` 對照表（不分大小寫，支援中文和複數）：

| 標準角色 | 可用的 role 寫法 |
|---|---|
| `participant` | participant(s)、attendee(s)、student(s)、audience、visitor(s)、參與者、參加者、與會者、學生、觀眾、聽眾、來賓、訪客 |
| `staff` | staff、staffs、staff member(s)、worker(s)、工作人員、職員 |

- `agent_id` 前綴使用標準角色，例如 `role="參與者"` → `participant_0001`；`AgentProfile.role` 保留原本的字串。
- 不認得的角色（例如 `volunteer`、`志工`）只會產生步速和參與意願，並發出 `UserWarning`。要讓它們有完整特徵，請加進 `ROLE_ALIASES`。
- `strict_roles=True` 時，不認得的角色直接丟出 `ValueError`。

### 2.3 產生的特徵（`AgentProfile.attributes`）

**參與者**

| 欄位 | 意義 | 分布（暫定值） |
|---|---|---|
| `walking_speed_mps` | 步行速度（m/s） | 常態 平均 1.34、標準差 0.20，限制在 0.6–2.0 |
| `participation_willingness` | 參與意願（0–1），影響提早離開和休息 | 平均約 0.68，範圍 0.05–0.98 |
| `arrival_offset_min` | 相對第一個活動開始時間的抵達分鐘數，負值代表提早 | 常態 平均 −5、標準差 10，限制在 ±30 |
| `patience_min` | 可容忍的最長等候分鐘數 | 對數常態 中位數 10，範圍 1–60 |
| `info_seeking` | 遇到問題時詢問工作人員的傾向（0–1） | Beta(2, 5) |
| `topic_preferences` | 對 lecture / workshop / social 的偏好，總和為 1 | Dirichlet(2) |
| `group_id` / `group_size` / `group_role` | 所屬小組、小組人數、`solo` / `leader` / `member` | 小組人數 1–5 人，比例 40/30/15/10/5% |

**工作人員**

| 欄位 | 意義 | 分布（暫定值） |
|---|---|---|
| `walking_speed_mps` | 步行速度 | 常態 平均 1.40、標準差 0.15 |
| `experience_level` | `novice` / `regular` / `senior` | 30% / 50% / 20% |
| `service_time_mean_min` | 服務一位參與者的平均分鐘數 | 依資歷，中位數 3.0 / 2.0 / 1.5 |
| `responsiveness` | 反應度（0–1），越高越早求助 | Beta(5, 2) |
| `team_id` / `team_role` | 所屬隊伍（每 4 人一隊）、`lead` / `member` | 依序分配 |

**所有角色都有**

- `population_meta`：產生器版本（目前 `population-v2`）、seed、來源 template、`role_kind`、`behavior_modules`。
- `provenance`：每個特徵用的分布、參數、範圍、組內相關係數，以及 `calibrated: False`。

### 2.4 小組內的相關性

同組成員共享一個小組因子，讓下列特徵在組內相近。`GROUP_RHO` 是**同組任兩位成員之間**的相關係數：

| 特徵 | 相關係數 | 理由 |
|---|---|---|
| `walking_speed_mps` | 0.6 | 結伴同行，速度相近 |
| `participation_willingness` | 0.4 | 朋友間興趣相近 |
| `arrival_offset_min` | 0.9 | 通常一起抵達 |

實作上，個人與小組因子的負荷量取 √rho，這樣成員之間的相關係數才會等於 rho。

## 3. 參與者策略 `ParticipantPolicy`

```python
ParticipantPolicy(activities, activity_topics=None, required_activities=None, seed=0)
ParticipantPolicy.from_model(model, **kwargs)
```

- `activity_topics`：指定活動的主題，例如 `{"workshop_B": "social"}`。沒指定時依活動 id 推測（含 workshop → workshop；keynote/lecture/talk/session → lecture；social/lunch/break → social）。
- `required_activities`：必要活動，預設為議程第一個時段（demo 中是 `checkin`）。

### 3.1 決策流程（依序檢查）

| 順序 | 情況 | 行動 | `reason` |
|---|---|---|---|
| 1 | 已離場 | WAIT | `already_left` |
| 2 | 還沒到抵達時間 | WAIT | `not_arrived` |
| 3 | 正在參加活動 | ATTEND | `attending` |
| 4 | 休息中 | REST | `resting` |
| 5 | 必要活動還沒完成 | MOVE / JOIN 必要活動 | `required_first` |
| 5a | 必要活動實際已結束、此人沒完成 | 先 ASK 一次（`request: "late_required"`），之後 LEAVE | `required_closed_ask` → `required_closed` |
| 6 | 沒有剩下的活動 | LEAVE | `agenda_finished` |
| 7 | 正在排隊 | 見 3.2 | |
| 8 | 剛完成一個活動 | 依參與意願可能 LEAVE 或 REST 5–15 分鐘 | `low_willingness` / `short_break` |
| 9 | 選下一個活動 | MOVE，到了就 JOIN | 見下 |

選擇平行活動（例如 workshop_A / workshop_B）時：

- 正在前往或排隊的目標會繼續（`continue_goal`）。
- 小組成員跟著 leader 的選擇（`follow_group`，讀 `beliefs["group_target"]`）。
- 其他人計算 utility，選最高的（`best_utility`）：

  ```
  utility = 主題偏好 + goals 加分(0.5) − 0.5 × 感知等候分鐘 / patience_min + 小擾動
  ```

  `AgentProfile.goals` 可放活動 id 或主題，符合就加分。

### 3.2 排隊時

| 情況 | 行動 | `reason` |
|---|---|---|
| 等候時間 ≤ `patience_min` | WAIT | `queuing` |
| 超過耐心，且平行活動至少少等 2 分鐘 | MOVE 到該活動 | `switch_queue` |
| 超過耐心，依 `info_seeking` 機率（每個活動只問一次） | ASK | `impatient_ask` |
| 超過耐心，但是必要活動 | WAIT（不會離開） | `impatient_but_required` |
| 超過耐心，依 1 − 參與意願 的機率 | LEAVE | `impatient_leave` |
| 其他 | WAIT | `impatient_but_staying` |

### 3.3 可重現與可追溯

- 隨機決定以 `(policy seed, agent_id, 決策點)` 產生亂數。同一個決策點不管引擎問幾次，答案都一樣，不受 tick 頻率影響。
- 每個 `ActionProposal.payload` 都有 `reason`、`sim_time_min` 和 `trace`（當時用到的數值），目標活動放在 `target`。

## 4. 工作人員策略 `StaffPolicy`

```python
StaffPolicy(activities, shift_end_min=None, overload_wait_min=10, break_after_min=90)
StaffPolicy.from_model(model, **kwargs)
```

完全確定性，沒有隨機成分。

| 順序 | 情況 | 行動 | `reason` |
|---|---|---|---|
| 1 | 已離場 | WAIT | `already_left` |
| 2 | 到了下班時間，且所有活動都已實際結束 | LEAVE | `shift_over` |
| 3 | 休息中 | REST | `on_break` |
| 4 | 收到調度訊息，或先前被調度的站點還沒結束 | 前往該站點 | `dispatched` |
| 5 | 輪值：平均分到**所有進行中**的站點；都沒有時分到下一個時段 | MOVE | `rotation` |
| 6 | 隊長：自己站點等候 > 10 分 | ASK（`request: "backup"`） | `lead_request_backup` |
| 7 | 隊長：其他站點比自己的擠很多 | ASK（`request: "dispatch"`） | `dispatch_support` |
| 8 | 隊員：自己站點等候 > 10 × (1.5 − responsiveness) 分 | ASK（`request: "help"`） | `request_help` |
| 9 | 值勤 ≥ 90 分、站點等候 < 3 分、還沒休息過 | REST 15 分鐘 | `scheduled_break` |
| 10 | 其他 | ATTEND（服務） | `serving` |

- 每種 ASK 對同一個站點只發一次（讀 `beliefs["escalated_about"]`）。
- **只有隊長能發出 backup / dispatch。**
- 調度訊息格式：`Observation.messages` 中的 `"DISPATCH <agent_id 或 team_id> <站點>"`。
- 下班時間預設為最後一個時段結束後 15 分鐘。活動延遲時，不會在活動還在進行時下班。
- 共用的 `ActionType` 沒有 DISPATCH，所以求助、增援、調度都用 ASK，再用 `payload.trace.request` 區分。若要新增正式的行動類型，需要修改共用 schema 並經全組審查。

## 5. 與引擎的約定（接上 `WorldEngine` 前必讀）

### 5.1 `AgentState.status`

| 值 | 意義 |
|---|---|
| `IDLE` | 尚未抵達（`location` 為 `None`），或剛完成活動、在決定下一步 |
| `MOVING` | 正在前往 `active_goal` |
| `QUEUING` | 已在 `active_goal` 排隊／等候開始 |
| `ATTENDING` | 參與者：正在參加活動；工作人員：值勤中 |
| `RESTING` | 休息中 |
| `LEFT` | 已離開 |

`location` 是目前所在的活動 id，`active_goal` 是目前的目標活動（工作人員則是負責的站點）。

### 5.2 引擎要寫入的 `AgentState.beliefs`

| key | 型別 | 誰用 | 何時更新 |
|---|---|---|---|
| `started_activities` | list[str] | 兩者 | 活動實際開始時 |
| `finished_activities` | list[str] | 兩者 | 活動實際結束時 |
| `completed` | list[str] | 參與者 | 此人參加完一個活動時（依完成順序） |
| `queue_since_min` | float | 參與者 | 開始排隊時 |
| `rest_until` | float | 兩者 | 執行 REST 時，取 `payload.trace.until_min` |
| `rest_after` | str | 參與者 | 執行 REST 時，取 `payload.trace.after_activity` |
| `rests_taken` | int | 工作人員 | 每次休息 +1 |
| `on_duty_since_min` | float | 工作人員 | 開始值勤時 |
| `asked_about` | str | 參與者 | 執行 ASK 時，取 `payload.target` |
| `escalated_about` | str | 工作人員 | 執行 ASK 時，取 `payload.target` |
| `group_target` | str | 參與者 | 小組 leader 選定活動後，寫給同組成員 |
| `dispatched_to` | str | 工作人員 | 收到 DISPATCH 訊息後 |

> **活動實際狀態很重要。** 有 `started_activities` / `finished_activities` 時，兩個 policy 一律以實際狀態為準；沒有時才退回用預定時間推估。活動延遲時，只有提供實際狀態才會判斷正確。

`Observation.perceived_waits` 的 key 是活動 id，值是感知到的等候分鐘數。

### 5.3 時段與依賴

`agenda.build_slots()` 依「最早可能開始時間」把活動分成時段：

```
最早可能開始 = max(預定開始, 所有前置活動的最早結束)
```

同一時段的活動代表「擇一參加」。有 `depends_on` 關係的活動一定在不同時段，不會被當成二選一。以 demo 為例：

| 時段 | 活動 |
|---|---|
| 0–20 | checkin |
| 20–50 | keynote |
| 50–75 | workshop_A、workshop_B（擇一） |

## 6. LLM 連線

`app/llm/adapter.py` 的 `StudentLLMAdapter` 已能呼叫部署在 Modal 上的 Qwen 模型，設定與部署步驟見 [MODAL_LLM.md](MODAL_LLM.md)。

這裡做的一個修正：Modal 對超過約 150 秒的請求（例如 GPU 冷啟動）會回 `303` 轉址，adapter 現在會自動跟隨（`follow_redirects=True`），不然冷啟動時一定會失敗。

目前兩個 policy **都沒有使用 LLM**，全部是規則式決策。

## 7. 測試

```powershell
python -m pytest tests/test_population.py tests/test_participant_policy.py tests/test_staff_policy.py tests/test_agent_review_fixes.py -q
```

| 測試檔 | 涵蓋內容 |
|---|---|
| `test_population.py` | 人數、ID 不重複、可重現、數值範圍、分組 |
| `test_participant_policy.py` | 參與者各種決策情境、可重現、不修改輸入 |
| `test_staff_policy.py` | 輪值、求助、調度權限、休息、下班 |
| `test_agent_review_fixes.py` | 活動延遲、遲到與報到、depends_on、時段重疊、中文角色名、組內相關係數、隊長增援、goals |

## 8. 已知限制與待辦

- **參數未校準**：所有分布和決策門檻都是暫定值，`provenance` 標示 `calibrated: False`，需要補上實測資料或文獻來源。
- **goals 沒有自動產生**：policy 會讀 `goals`，但產生器不會填，因為 `AgentTemplate` 沒有活動資訊。需要決定由情境設定還是其他模組指定。
- **還沒接上引擎**：需要負責 `WorldEngine` 的組員依第 5 節實作狀態更新與訊息轉送。
- **下班不含收場時間**：活動延遲並在預定下班時間之後才結束時，工作人員會在活動結束後立刻離開。
- 產生亂數的 `_rng` 目前放在 `population.py`，被 `student_participant_policy.py` 共用。之後可以搬到共用工具模組。
