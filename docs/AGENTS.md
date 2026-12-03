# Agent 人口模型與行為策略

這份文件說明 `app/agents/` 裡已實作的模組，以及引擎要怎麼接上它們：

| 模組 | 檔案 | 做什麼 |
|---|---|---|
| Agent 入口 | [runtime.py](../app/agents/runtime.py) | `AgentRuntime`：依角色把 `decide()` 分派給對應的 policy，引擎只要呼叫它 |
| 人口產生器 | [population.py](../app/agents/population.py) | 依 `AgentTemplate` 產生可重現的 `AgentProfile` |
| 人口設定 | [population_config.py](../app/agents/population_config.py) | 分布參數、小組人數、族群、角色與其行為；內建 conference / camp / accompanying_children / mobility_assistance / campus_open_day |
| 參與者策略 | [student_participant_policy.py](../app/agents/student_participant_policy.py) | 參與者每個時間點要做什麼（FSM + utility） |
| 工作人員策略 | [staff_policy.py](../app/agents/staff_policy.py) | 工作人員、保全、志工的 SOP、求助與調度 |
| 排程型角色策略 | [scheduled_policy.py](../app/agents/scheduled_policy.py) | 講者、表演者：提早到場、上場、結束後離開 |
| 共用議程工具 | [agenda.py](../app/agents/agenda.py) | 時段分組、依賴排序、活動實際狀態判斷 |
| 簡易模擬迴圈 | [sandbox.py](../app/agents/sandbox.py) | 讓所有 agent 一起走完整場活動，驗證整體行為；也是引擎約定的參考實作 |

> **已接上引擎：** `app/simulation/agent_world.py` 依第 7 節更新 `AgentState`，並整合了 sandbox 的服務台隊伍、座位、DISPATCH、補報到與前置時間。預設 `schedule="engine"`（單向，見 ADR-008）；`schedule="agents"` 讓排隊與講者超時延後活動。sandbox 保留作參考實作，新功能請加在 Agent 世界。`/api/v1` 的模擬端點仍只跑活動，不含 Agent。

共用 schema（`app/contracts/schemas.py`）**沒有修改**，所有新資料都放在既有欄位裡：`AgentProfile.attributes`、`AgentState.beliefs`、`ActionProposal.payload`。

## 1. 快速使用

```python
from app.agents.runtime import AgentRuntime
from app.contracts.schemas import AgentState, Observation
from app.simulation.examples import demo_model

model = demo_model()
runtime = AgentRuntime(model, config="conference", seed=42)
profiles = runtime.generate_population()          # 200 參與者 + 8 工作人員

p = profiles[0]
action = runtime.decide(
    p,
    AgentState(agent_id=p.agent_id),
    Observation(agent_id=p.agent_id, sim_time_min=0),
)
print(action.action_type, action.payload["reason"], action.payload["behavior"])
```

`AgentRuntime` 會依每個人的角色找到對應的 policy（見第 6 節）。也可以直接使用個別的 policy，例如 `ParticipantPolicy.from_model(model, seed=42)`。

所有 policy 都是**無狀態**的：只根據輸入的 profile、state、observation 提出一個 `ActionProposal`，不會修改任何輸入。真正的狀態由引擎維護。

## 2. 人口產生器 `PopulationGenerator`

```python
PopulationGenerator(config="conference", topics=None, strict_roles=False)
    .generate(templates: list[AgentTemplate], seed: int) -> list[AgentProfile]
```

所有參數（分布、小組人數、組內相關、角色對照）都來自**人口設定** `PopulationConfig`，不同主題的活動只要換設定、不用改程式，詳見 [2.5 人口設定](#25-人口設定)。以下 2.2–2.4 列的是預設設定 `conference` 的值。

### 2.1 基本規則

- 每個 template 依 `count` 產生對應數量的 profile。
- `agent_id` 格式為 `participant_0001`、`staff_0001`。同一角色出現在多個 template 時，編號會接續，不會重複。
- **可重現**：亂數由 `(seed, 用途, agent_id)` 經 SHA-256 推導，不使用 Python 內建的 `hash()`（每次執行結果都會不同）。
  - 相同 templates + seed → 完全相同的輸出。
  - 每個 agent 有自己的亂數，增加其他角色的人數不會改變既有 agent 的特徵。

### 2.2 角色對照

`role` 會先經過設定中的 `role_aliases` 對照表（不分大小寫，支援中文和複數）：

| 標準角色 | 可用的 role 寫法 |
|---|---|
| `participant` | participant(s)、attendee(s)、student(s)、audience、visitor(s)、參與者、參加者、與會者、學生、觀眾、聽眾、來賓、訪客 |
| `staff` | staff、staffs、staff member(s)、worker(s)、工作人員、職員 |
| `speaker` | speaker(s)、lecturer(s)、presenter(s)、performer(s)、講者、講師、主講人、表演者 |
| `security` | security、security guard(s)、guard(s)、保全、警衛 |
| `volunteer` | volunteer(s)、志工、義工 |

- `agent_id` 前綴使用標準角色，例如 `role="參與者"` → `participant_0001`；`AgentProfile.role` 保留原本的字串。
- 不認得的角色（例如 `吉祥物`）只會產生設定中 `generic` 的特徵（預設是步速和參與意願），並發出 `UserWarning`。要讓它們有完整特徵，請在設定的 `role_aliases` 對應到既有角色，或在 `roles` 新增一種角色（見 2.5）。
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

**講者、保全、志工**

| 角色 | 特徵 | 和工作人員的差異 |
|---|---|---|
| `speaker` | `walking_speed_mps`、`arrive_before_min`（開始前幾分鐘到場，平均 15）、`talk_overrun_min`（超時分鐘數，中位數 2） | 不分隊 |
| `security` | 和工作人員相同的四項特徵，並分隊 | 資深比例較高、處理一件事較快（中位數 1.5 / 1.0 / 0.8 分）、反應度較高 Beta(6, 2) |
| `volunteer` | 和工作人員相同的四項特徵，並分隊 | 70% 新手、沒有資深、服務較慢（中位數 3.5 / 2.5 分）、反應度 Beta(4, 3) |

**所有角色都有**

- `population_meta`：產生器版本（目前 `population-v3`）、設定名稱 `config`、設定雜湊 `config_fingerprint`、seed、來源 template、`role_kind`、`behavior_modules`。
- `provenance`：由設定自動產生，記錄每個特徵用的分布、參數、範圍、組內相關係數、`calibrated`，以及設定有填時的 `source`。因為直接從設定產生，內容一定和實際使用的參數一致。

### 2.4 小組內的相關性

同組成員共享一個小組因子，讓下列特徵在組內相近。`GROUP_RHO` 是**同組任兩位成員之間**的相關係數：

| 特徵 | 相關係數 | 理由 |
|---|---|---|
| `walking_speed_mps` | 0.6 | 結伴同行，速度相近 |
| `participation_willingness` | 0.4 | 朋友間興趣相近 |
| `arrival_offset_min` | 0.9 | 通常一起抵達 |

實作上，個人與小組因子的負荷量取 √rho，這樣成員之間的相關係數才會等於 rho。

### 2.5 人口設定

設定定義在 [population_config.py](../app/agents/population_config.py)。有三種取得方式：

```python
from app.agents.population import PopulationGenerator
from app.agents.population_config import PopulationConfig

# 1. 內建 preset
gen = PopulationGenerator(config="campus_open_day")

# 2. JSON 檔（可先從 preset 匯出再修改）
PopulationConfig.preset("conference").to_file("configs/my_event.json")
gen = PopulationGenerator(config="configs/my_event.json")

# 3. 在 preset 上只改幾個值
cfg = PopulationConfig.preset("conference").with_overrides(
    {"roles": {"participant": {"attributes": {"walking_speed_mps": {"mean": 1.2}}}}},
    name="rainy_day",
)
gen = PopulationGenerator(config=cfg)
```

**內建 preset**（都是示意值，`calibrated: False`）

| preset | 適用情境 | 和 conference 的主要差異 |
|---|---|---|
| `conference`（預設） | 研討會、講座、校園活動 | — |
| `camp` | 營隊等全程參加的活動 | 極少提早離開（`leave_rate_per_hour: 0.001`），不會自行休息或因等太久離開；另外認得「小隊員、隊員、學員、營員」（參與者）和「隊輔、小隊輔、輔導員」（工作人員） |
| `accompanying_children` | 帶小孩同行 | 步速 1.10 m/s（配合小孩或推嬰兒車）、3–4 人一組最多、同行者的步速與抵達時間更一致 |
| `mobility_assistance` | 需要行動協助 | 步速 0.80 m/s（使用助行器、輪椅或行動較不便）、多半有一位同行者 |
| `campus_open_day` | 校園開放日（混合族群） | 參與者分成學生 60%、帶小孩同行 30%、需要行動協助 10%，見 [2.6 族群分層](#26-族群分層) |

> **依需求建模，不依身分。** 依 [研究界線](RESEARCH_GUARDRAILS.md) 第 3 條，preset 和族群用「需求」命名（帶小孩同行、需要行動協助），只調整可及性與情境需求，例如步速、同行人數、是否一起行動；**不會**依年齡、性別、障礙等身分去假設耐心、發問傾向、守不守時或參與意願。任何年齡的人都可能有這些需求。新增 preset 或族群時請遵守同樣原則，`test_population_config.py` 有一個測試會檢查內建的需求型 preset 沒有改變這些個性特徵。

**設定的欄位**

| 欄位 | 說明 |
|---|---|
| `name` / `description` | 設定名稱與說明，名稱會寫進 `population_meta.config` |
| `calibrated` / `source` | 是否已校準、參數來源；會寫進每個特徵的 `provenance` |
| `topics` | 主題偏好的類別 |
| `roles` | 每種角色要產生哪些特徵（`attributes`）、分組方式 `grouping`（`groups` 結伴小組、`teams` 依序分隊，或不分組），以及族群分層 `segments`（見 2.6） |
| `generic` | 不認得的角色用這組特徵 |
| `role_aliases` | role 的各種寫法 → `roles` 的 key |
| `group_size_weights` | 小組人數 → 比例 |
| `group_member_corr` | 同組任兩人之間的相關係數（只能用在 normal / lognormal / probit 分布） |
| `team_size` | 每隊人數 |

**特徵分布**（`roles.<角色>.attributes.<特徵>`）

| `dist` | 必要參數 | 說明 |
|---|---|---|
| `normal` | `mean`、`sd` | 常態分布 |
| `lognormal` | `sigma`，加上 `median` 或 `median_by` | 對數常態。`median_by` 讓中位數依前面的類別特徵決定，例如依 `experience_level` |
| `probit` | `shift` | 輸出 = lo + (hi − lo) × Φ(shift + z)，`clip` 指定 (lo, hi)，預設 0–1 |
| `beta` | `a`、`b` | Beta 分布（0–1） |
| `categorical` | `weights` | 依比例抽一個類別 |
| `dirichlet` | `alpha` | 對 `topics` 產生總和為 1 的偏好 |

共用選項：`clip`（上下限）、`round`（小數位數，預設 3）、`note`（說明，會寫進 provenance）。

**覆蓋規則**

- `with_overrides` 是深層合併：只寫要改的值，其他沿用。
- 比例表 `group_size_weights`、`weights`、`median_by` 會**整份取代**，不和原本的合併。
- 值設成 `None` 代表刪除該欄位。
- 設定不合法時（缺參數、相關係數超出 0–1、對 beta 分布設組內相關、對照到不存在的角色等），會在載入時就丟出 `ValidationError`。
- 不認得的欄位（打錯字，例如 `atributes`、分布寫成 `distribution`）也會丟出 `ValidationError`，不會被默默忽略；`behavior_params` 的錯字在建立 `AgentRuntime` 時檢查。

**新增角色**：不用改程式，在設定裡加一個角色，連同它的特徵和行為。範例見 [6.2 新增角色](#62-只改設定就新增角色)。

**可重現**：相同的設定 + templates + seed 一定得到相同結果。設定內容改變時，`config_fingerprint` 也會跟著變，可以用它確認兩次模擬用的是不是同一份參數。

### 2.6 族群分層

同一個角色裡可以混合多個族群，每個族群有自己的特徵參數和小組人數分布。在角色底下加 `segments`：

```python
cfg = PopulationConfig.preset("conference").with_overrides({"roles": {"participant": {"segments": {
    "student": {"weight": 0.7},                                   # 沿用角色的基本特徵
    "parent":  {"weight": 0.3, "description": "帶小孩的家長",
                "attributes": {"walking_speed_mps": {"mean": 1.1}, # 只寫要改的參數
                               "patience_min": {"median": 7.0}},
                "group_size_weights": {2: 0.3, 3: 0.4, 4: 0.3}},
}}}})
```

| 欄位 | 說明 |
|---|---|
| `weight` | 此族群佔該角色**人數**的比例，會自動正規化 |
| `description` | 族群說明，會寫進 provenance |
| `attributes` | 對角色基本特徵的覆蓋，只寫要改的參數；也可以新增特徵，或設 `None` 拿掉某個特徵 |
| `group_size_weights` | 此族群的小組人數分布，沒寫就用全域的 |

**怎麼分配族群**

- **有結伴小組的角色（`grouping: "groups"`，例如參與者）**：以「小組」為單位分配，同一組的人一定屬於同一個族群（例如一家人都是 parent 族群）。
  - 族群的小組人數可能不同（家庭的小組較大）。如果直接依 `weight` 抽小組，大小組族群的人數會超過設定。所以抽小組時會用 `weight ÷ 該族群平均小組人數`，讓最後的**人數比例**符合 `weight`。
- **其他角色（例如工作人員）**：以個人為單位分配，分隊方式不受影響。

**產生的資料**

- 每個 profile 多一個 `attributes["segment"]`，值是族群名稱。
- `provenance` 依族群分別產生，記錄該族群實際使用的參數，另有一筆 `segment`，列出族群比例、分配方式（`group` / `individual`）和說明。
- `group_member_corr`（組內相關係數）是全角色共用的，不能依族群設定。

**不設定 `segments` 時**，產生的結果和設定雜湊都和沒有族群功能時完全相同。

內建的 `campus_open_day` preset 是一個完整範例。它的 accompanying_children 和 mobility_assistance 族群參數直接取自同名的 preset，所以兩邊的數值一定一致。用 6000 人實測的結果：

| 族群 | 人數比例 | 步速 (m/s) | 耐心 (分) | 抵達 (分) | 平均小組人數 |
|---|---|---|---|---|---|
| student | 60.1% | 1.33 | 11.3 | −5.3 | 2.8 |
| accompanying_children | 28.8% | 1.11 | 11.4 | −4.9 | 3.6 |
| mobility_assistance | 11.0% | 0.78 | 11.5 | −4.8 | 2.1 |

三個族群的耐心和抵達時間都相同（差異只是抽樣誤差），因為需求型族群只調整步速與同行人數。

## 3. 參與者策略 `ParticipantPolicy`

```python
ParticipantPolicy(activities, activity_topics=None, required_activities=None, seed=0, **決策參數)
ParticipantPolicy.from_model(model, **kwargs)
```

- `activity_topics`：指定活動的主題，例如 `{"workshop_B": "social"}`。沒指定時依活動 id 推測（含 workshop → workshop；keynote/lecture/talk/session → lecture；social/lunch/break → social）。
- `required_activities`：必要活動，預設為議程第一個時段（demo 中是 `checkin`）。
- `group_assignments`：`{活動 id: [小隊]}`，只有列出的小隊會去這個活動，用在營隊分組闖關這類「每隊去指定關卡」的議程。
  小隊寫編號（同一角色內依分組順序，從 1 起算，對應 `group_id` 最後一段 + 1）或完整的 `group_id`。
  同時段有指派給自己小隊的活動時直接去那裡（`reason = group_assignment`），排隊久了也不會換到別隊的關卡；
  沒列出的活動不受限制；同時段的活動都指派給別隊時，這個時段直接跳過。
  小隊編號要和真實小隊對上，人口的小組人數要和小隊人數一致，例如 `group_size_weights: {4: 1.0}`。
  API 透過 `population_overrides` 傳入：

  ```json
  {"population": "camp",
   "population_overrides": {"group_size_weights": {"4": 1.0},
     "roles": {"participant": {"behavior_params": {
       "group_assignments": {"時段一A關 1vs2": [1, 2], "時段一B關 3vs4": [3, 4]}}}}},
   "seats": {"時段一A關 1vs2": 8, "時段一B關 3vs4": 8}}
  ```
- 決策參數：見 [3.4](#34-可調整的決策參數)。

### 3.1 決策流程（依序檢查）

| 順序 | 情況 | 行動 | `reason` |
|---|---|---|---|
| 1 | 已離場 | WAIT | `already_left` |
| 2 | 還沒到抵達時間 | WAIT | `not_arrived` |
| 3 | 正在參加活動 | ATTEND | `attending` |
| 4 | 休息中 | REST | `resting` |
| 5 | 必要活動還沒完成 | MOVE / JOIN 必要活動 | `required_first` |
| 5a | 必要活動實際已結束、此人沒完成 | 先 ASK 一次（`request: "late_required"`，以 `late_requested` 判斷，與排隊詢問的 `asked_about` 無關），之後 LEAVE | `required_closed_ask` → `required_closed` |
| 6 | 沒有剩下的活動 | LEAVE | `agenda_finished` |
| 7 | 正在排隊 | 見 3.2 | |
| 8 | 剛完成一個活動 | 依參與意願與活動時長，可能 LEAVE 或 REST（見 3.4） | `low_willingness` / `short_break` |
| 9 | 選下一個活動 | MOVE，到了就 JOIN | 見下 |

選擇平行活動（例如 workshop_A / workshop_B）時：

- 正在前往或排隊的目標會繼續（`continue_goal`）。
- 小組成員跟著 leader 的選擇（`follow_group`，讀 `beliefs["group_target"]`）。
- 其他人計算 utility，選最高的（`best_utility`）：

  ```
  utility = 主題偏好 + goal_bonus − wait_penalty × 感知等候分鐘 / patience_min + 小擾動
  ```

  `AgentProfile.goals` 可放活動 id 或主題，符合就加分。

### 3.2 排隊時

等候時間從「開始排隊」和「活動**預定**開始」兩者較晚的那一刻起算：活動還沒到預定時間就先去排，不會消耗耐心；超過預定時間還沒輪到，才開始算。

| 情況 | 行動 | `reason` |
|---|---|---|
| 等候時間 ≤ `patience_min`，且沒有抽到離開 | WAIT | `queuing` |
| 超過耐心或抽到離開，且平行活動少等超過 `switch_margin_min`（預設 2 分鐘） | MOVE 到該活動 | `switch_queue` |
| 超過耐心，依 `info_seeking` 機率（每個活動只問一次） | ASK | `impatient_ask` |
| 超過耐心，但是必要活動 | WAIT（不會離開） | `impatient_but_required` |
| 抽到離開（見下方公式），且不是必要活動 | LEAVE | `impatient_leave` |
| 其他 | WAIT | `impatient_but_staying` |

**因等候離開的機率**從 0 開始，隨等候時間連續增加；耐心越高，累加越慢：

```
P(等候 w 分鐘內離開) = 1 − exp(−impatient_leave_scale × (1 − 參與意願) × w ÷ patience_min)
```

每人每個活動只抽一個固定亂數，累積機率超過它時離開，所以結果不受 tick 頻率影響。這個公式和倍率都是未校準的假設。

### 3.3 可重現與可追溯

- 隨機決定以 `(policy seed, agent_id, 決策點)` 產生亂數。同一個決策點不管引擎問幾次，答案都一樣，不受 tick 頻率影響。
- 每個 `ActionProposal.payload` 都有 `reason`、`sim_time_min` 和 `trace`（當時用到的數值），目標活動放在 `target`。

### 3.4 可調整的決策參數

可用建構子參數指定，或寫在設定的 `roles.participant.behavior_params`。超出範圍或名稱打錯，會在建立 `AgentRuntime` 時報錯。

| 參數 | 預設 | 說明 |
|---|---|---|
| `leave_rate_per_hour` | 0.3 | 提早離開的每小時發生率；0 代表不會因意願低而離開 |
| `rest_rate_per_hour` | 0.3 | 自行休息的每小時發生率；0 代表不會自行休息 |
| `rest_duration_min` | [5, 15] | 休息分鐘數的範圍 |
| `impatient_leave_scale` | 1.0 | 因等候離開的累加速度倍率（≥ 0，見 3.2）；0 代表不會因等候離開 |
| `wait_penalty` | 0.5 | 選活動時，等候時間的權重 |
| `choice_noise` | 0.05 | 選活動時的個人隨機擾動 |
| `goal_bonus` | 0.5 | 活動符合 `goals` 時的加分 |
| `switch_margin_min` | 2 | 另一個選項要少等超過這麼多分鐘才換隊 |

**離開與休息的機率**：每完成一個活動，依該活動的**預定時長**換算一次：

```
p = 1 − exp(−每小時發生率 × (1 − 參與意願) × 活動小時數)
```

所以總時長相同時，累積的離開機率和活動切成幾段無關。但**長時間的活動累積起來仍然很高**：用預設的 0.3，14 小時的活動大部分人都會離開。全程參加的活動請用 `camp`，或自行調低：

```python
cfg = PopulationConfig.preset("conference").with_overrides(
    {"roles": {"participant": {"behavior_params": {"leave_rate_per_hour": 0.02}}}})
```

**`camp` 的 0.001 怎麼來的**：依「每場提早離開不超過 5%」選定。32 人、約 8 小時的營隊，單場超過 5%（2 人以上）的機率約 0.4%；機率會隨時數增加，14 小時約 1.2%、24 小時約 3.2%，多日營隊要再調低。這只是上限條件，`calibrated` 仍是 `False`。要完全不會提早離開，設成 0。

## 4. 工作人員策略 `StaffPolicy`

```python
StaffPolicy(activities, shift_end_min=None, overload_wait_min=10, break_after_min=90, stations=None)
StaffPolicy.from_model(model, **kwargs)
```

完全確定性，沒有隨機成分。內建的保全、志工也是用這個 policy，只是參數不同（見第 6 節）。

- `stations`：只在這些站點輪值，例如保全只守主會場；`None` 代表所有活動。收到調度訊息時，仍然可以被調到其他站點。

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

## 5. 排程型角色策略 `ScheduledRolePolicy`

給講者、表演者這類「有固定負責活動」的角色使用。

```python
ScheduledRolePolicy(activities, assigned=None, assignment="round_robin", arrive_before_min=15)
ScheduledRolePolicy.from_model(model, **kwargs)
```

依議程順序處理每個分配到、還沒結束的活動：

| 順序 | 情況 | 行動 | `reason` |
|---|---|---|---|
| 1 | 已離場 | WAIT | `already_left` |
| 2 | 分配到的活動都結束了 | LEAVE | `schedule_done` |
| 3 | 離活動開始還早（早於 `arrive_before_min`） | WAIT | `before_call_time` |
| 4 | 不在活動地點 | MOVE | `go_to_assignment` |
| 5 | 在地點、活動還沒開始 | WAIT | `standby` |
| 6 | 活動進行中 | ATTEND | `on_stage` |

**分配方式**

- 如果 profile 有 `attributes["assigned_activities"]`（活動 id 的 list），就以它為準。
- 否則依 `assignment`：
  - `round_robin`：依編號輪流分配一個活動，講者 1 → 第 1 個、講者 2 → 第 2 個……
  - `all`：負責所有活動。
- `assigned` 是可分配的活動，預設是議程中的**所有**活動，所以 demo 的講者 1 會被分到 checkin。實際使用時，請在設定的 `behavior_params.activities` 指定講者負責的活動，例如 `["keynote", "workshop_A", "workshop_B"]`。

**其他規則**

- 到場時間用 profile 的 `arrive_before_min`，沒有的話才用 policy 的預設值。
- 活動開始和結束以引擎回報的實際狀態為準，跟其他 policy 一樣。
- `talk_overrun_min`（超時）是給引擎用的：policy 只會持續 ATTEND，活動實際何時結束由引擎決定。

## 6. `AgentRuntime`：依角色分派行為

```python
AgentRuntime(model, config="conference", seed=0)
    .generate_population(seed=None, strict_roles=False) -> list[AgentProfile]
    .decide(profile, state, observation) -> ActionProposal
    .policy_for(profile) -> AgentPolicy
```

`AgentRuntime` 是引擎呼叫 Agent 的單一入口：

- 依 profile 的角色（`population_meta.role_kind`）找到對應的 policy 並呼叫它。
- 回傳的 `payload` 會多一個 `behavior`，記錄是哪種行為做出的決定。
- **建立時就檢查**所有角色的行為名稱和參數，設定寫錯會立刻報錯，不會等到模擬跑到一半才失敗。

### 6.1 行為類型

每個角色在人口設定裡用 `behavior` 指定行為、`behavior_params` 指定參數：

| `behavior` | policy | 可用參數 |
|---|---|---|
| `participant` | `ParticipantPolicy` | `activity_topics`、`required_activities`、`group_assignments`，以及 3.4 節的決策參數 |
| `staff` | `StaffPolicy` | `shift_end_min`、`overload_wait_min`、`break_after_min`、`stations` |
| `scheduled` | `ScheduledRolePolicy` | `activities`、`assignment`、`arrive_before_min` |
| `idle` | `NoOpPolicy` | 無，永遠 WAIT |

沒寫 `behavior` 時，`participant` 和 `staff` 角色用同名的行為，其他角色用 `idle`。

**內建角色的行為**

| 角色 | 行為 | 參數 |
|---|---|---|
| `participant` | `participant` | — |
| `staff` | `staff` | — |
| `speaker` | `scheduled` | `assignment: "round_robin"` |
| `security` | `staff` | `overload_wait_min: 8`（較早求援） |
| `volunteer` | `staff` | `break_after_min: 60`（較早休息） |
| 不認得的角色 | `idle` | — |

### 6.2 只改設定就新增角色

例如新增「引導員」：用工作人員的行為，只守工作坊，等候 5 分鐘就求助：

```python
cfg = PopulationConfig.preset("conference").with_overrides({
    "roles": {"usher": {
        "grouping": "teams",
        "attributes": {"walking_speed_mps": {"dist": "normal", "mean": 1.4, "sd": 0.1}},
        "behavior": "staff",
        "behavior_params": {"stations": ["workshop_A", "workshop_B"], "overload_wait_min": 5},
    }},
    "role_aliases": {"引導員": "usher"},
})
runtime = AgentRuntime(model, config=cfg)
```

調整既有角色也一樣，例如讓保全只守 keynote：

```python
cfg = PopulationConfig.preset("conference").with_overrides(
    {"roles": {"security": {"behavior_params": {"stations": ["keynote"]}}}})
```

### 6.3 需要全新行為時

如果既有的四種行為都不適用，才需要寫程式。寫一個有 `decide()` 的 policy，再註冊成新的行為名稱，之後設定裡就能用這個名稱：

```python
from app.agents.runtime import register_behavior

register_behavior("wanderer", lambda model, params, seed: WandererPolicy(**params))
```

`factory(model, params, seed)` 會收到活動模型、設定中的 `behavior_params` 和 seed。同名的行為不能重複註冊，除非傳 `replace=True`。

## 7. 與引擎的約定（接上 `WorldEngine` 前必讀）

### 7.1 `AgentState.status`

| 值 | 意義 |
|---|---|
| `IDLE` | 尚未抵達（`location` 為 `None`），或剛完成活動、在決定下一步 |
| `MOVING` | 正在前往 `active_goal` |
| `QUEUING` | 已在 `active_goal` 排隊／等候開始 |
| `ATTENDING` | 參與者：正在參加活動；工作人員：值勤中 |
| `RESTING` | 休息中 |
| `LEFT` | 已離開 |

`location` 是目前所在的活動 id，`active_goal` 是目前的目標活動（工作人員則是負責的站點）。

### 7.2 引擎要寫入的 `AgentState.beliefs`

| key | 型別 | 誰用 | 何時更新 |
|---|---|---|---|
| `started_activities` | list[str] | 全部 | 活動實際開始時 |
| `finished_activities` | list[str] | 全部 | 活動實際結束時 |
| `completed` | list[str] | 參與者 | 此人參加完一個活動時（依完成順序） |
| `queue_since_min` | float | 參與者 | 開始排隊時 |
| `rest_until` | float | 兩者 | 執行 REST 時，取 `payload.trace.until_min` |
| `rest_after` | str | 參與者 | 執行 REST 時，取 `payload.trace.after_activity` |
| `rests_taken` | int | 工作人員 | 每次休息 +1 |
| `on_duty_since_min` | float | 工作人員 | 開始值勤時 |
| `asked_about` | str | 參與者 | 執行 ASK 時，取 `payload.target` |
| `late_requested` | str | 參與者 | 執行 ASK 且 `payload.trace.request == "late_required"` 時，取 `payload.target`；若受理補辦，另把該活動加進 `completed` |
| `escalated_about` | str | 工作人員 | 執行 ASK 時，取 `payload.target` |
| `group_target` | str | 參與者 | 小組 leader 選定活動後，寫給同組成員 |
| `dispatched_to` | str | 工作人員 | 收到 DISPATCH 訊息後 |

> **活動實際狀態很重要。** 有 `started_activities` / `finished_activities` 時，所有 policy 一律以實際狀態為準；沒有時才退回用預定時間推估。活動延遲時，只有提供實際狀態才會判斷正確。

`Observation.perceived_waits` 的 key 是活動 id，值是感知到的等候分鐘數。

> **時鐘要從第一個活動之前開始。** 共用 schema 規定 `Observation.sim_time_min ≥ 0`，但參與者可能提早到（`arrival_offset_min` 為負）。如果第一個活動排在第 0 分鐘，提早到的時間就無法表示。引擎可以像 sandbox 一樣，把議程整體往後平移一段前置時間，讓時鐘從 0 開始。

### 7.3 時段與依賴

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

## 8. 簡易模擬迴圈 `Sandbox`

[sandbox.py](../app/agents/sandbox.py) 是一個依第 7 節約定運作的最小世界，讓所有 agent 一起從頭到尾走完一場活動。它**不是** `WorldEngine`，也不取代它。用途：

1. **驗證整體行為**：抓出單元測試抓不到的問題，例如大家同時擠向同一處、狀態卡住、某條規則從沒觸發。
2. **引擎的參考實作**：負責 `WorldEngine` 的組員可以對照它，看每種行動要怎麼更新 `AgentState`。

### 8.1 使用方式

```powershell
python -m app.agents.sandbox --config campus_open_day --seed 1          # 印出摘要
python -m app.agents.sandbox --config conference --seed 1 --json        # 完整 JSON
```

```python
from app.agents.sandbox import Sandbox

result = Sandbox(
    model,                                   # EventSimIR，人數取自 model.agents
    config="conference", seed=1,
    seats={"workshop_A": 60},                # 座位上限（預設不限）
    delays={"keynote": 20},                  # 指定活動額外延後幾分鐘
    grant_late_required=True,                # 是否受理遲到者補報到
).run()
print(result.summary())
```

### 8.2 世界怎麼運作

每 1 分鐘一個 tick，依序：更新活動開始／結束 → 報到櫃台服務 → 移動抵達 → 每個 agent 透過 `AgentRuntime` 決策並套用行動。

| 項目 | 規則 |
|---|---|
| 活動開始 | 預定時間（加上 `delays`）到了，且所有 `depends_on` 都已結束 |
| service 活動（預設為必要活動，如報到） | 排隊，由在場 ATTENDING 的工作人員服務，每人每分鐘服務 1 / `service_time_mean_min` 位。預定結束後，要等隊伍清空才關閉，最多延長 60 分鐘，所以後面的活動會跟著延後 |
| session 活動（其他） | 排隊等開始；開始時依座位入場，額滿的人繼續排；有人離開就遞補；結束時完成 |
| 講者超時 | 活動開始時在場講者的 `talk_overrun_min`，會加到活動長度 |
| 移動 | 時間 = 60 公尺 ÷ 步速 |
| 感知等候 | 所有人都看得到全場的等候時間（沒有局部資訊） |
| 總控 | 隊長的 `backup` 會從別隊派最閒的一隊過去，`dispatch` 會派隊長自己這隊；同一隊 15 分鐘內不重複派遣。補報到請求預設直接受理 |
| 時鐘 | 議程整體往後平移 45 分鐘，讓提早到的人也落在 `sim_time_min ≥ 0`；報告中的時間已換算回原本議程的時間 |

不處理 `resources` 的互斥容量，那是教學引擎 `WorldEngine` 的部分。

`dt` 必須是大於 0 的有限數值，`max_minutes` 也必須有限。同一個 `Sandbox` 可以重複 `run()`，每次都從全新的狀態開始。`run(profiles=[])` 代表沒有任何 agent；不傳 `profiles` 才會依 `model.agents` 產生人口。

### 8.3 報告內容

- 每個活動：預定和實際的開始／結束時間、延誤、人數、最長隊伍、額滿時排不進去的人數、報到平均排隊時間、講者超時。
- 參與者：完成必要活動的人數、平均參加幾個活動、詢問和休息次數、離開原因；有族群時，也分族群統計。
- 工作人員：求助、增援、調度的次數，派遣次數，休息次數。
- `action_counts`：每種「行為 / 行動 / 理由」的次數，可以確認每條規則有沒有被觸發。
- `timeline`：每 10 分鐘的快照，包括各狀態人數、隊伍長度、在場人數。
- `warnings`：異常狀況，包括有人卡住 60 分鐘以上、行動目標不存在、不在現場卻要求加入、沒報到就參加活動、模擬結束時還有活動沒結束或有人沒離開。

### 8.4 用 sandbox 找到並修正的問題

| 問題 | 修正 |
|---|---|
| 提早去排 keynote 的人，活動還沒到預定時間就已經不耐煩 | 耐心改從「預定開始」之後才起算（見 3.2） |
| 排報到時不耐煩問過一次（`asked_about`），報到結束後就不會再請求補辦，直接離開 | 補辦請求改看獨立的 `late_requested` |
| `Observation.sim_time_min` 不能為負，提早到的時間無法表示 | 時鐘從第一個活動之前開始（見第 7 節） |
| 營隊有 19 個活動，每完成一個就抽一次離開，大部分人中途離場（組員回報） | 改成每小時發生率、參數可設定，並新增 `camp` preset（見 3.4） |

### 8.5 demo 的實測結果

200 位參與者，seed 1：

| 情境 | 報到（預定 0–20） | keynote（預定 15–45） | 因等太久離開 | 平均參加活動數 |
|---|---|---|---|---|
| demo 原設定：8 名工作人員 | 0–68，平均排隊 29.7 分 | 68–98 | 119 人 | 1.74 |
| 20 名工作人員 | 0–21，平均排隊 12.0 分 | 21–51 | 33 人 | 2.57 |

在這組**未校準**的服務時間假設下，8 名工作人員會讓報到多拖 48 分鐘，延誤再傳到後面所有活動。這是單一 seed 的模型結果，不能直接當成真實活動的人力結論。

## 9. LLM 連線

`app/llm/adapter.py` 的 `StudentLLMAdapter` 已能呼叫部署在 Modal 上的 Qwen 模型，設定與部署步驟見 [MODAL_LLM.md](MODAL_LLM.md)。

這裡做的一個修正：Modal 對超過約 150 秒的請求（例如 GPU 冷啟動）會回 `303` 轉址，adapter 現在會自動跟隨（`follow_redirects=True`），不然冷啟動時一定會失敗。

目前所有 policy **都沒有使用 LLM**，全部是規則式決策。

## 10. 測試

```powershell
python -m pytest tests/test_population.py tests/test_population_config.py tests/test_population_segments.py tests/test_participant_policy.py tests/test_participant_params.py tests/test_staff_policy.py tests/test_agent_review_fixes.py tests/test_agent_runtime.py tests/test_sandbox.py -q
```

| 測試檔 | 涵蓋內容 |
|---|---|
| `test_population.py` | 人數、ID 不重複、可重現、數值範圍、分組 |
| `test_population_config.py` | preset、JSON 檔、覆蓋設定、自訂角色、設定驗證 |
| `test_population_segments.py` | 族群人數比例、各族群特徵、同組同族群、個人層級分層、族群設定驗證 |
| `test_participant_policy.py` | 參與者各種決策情境、可重現、不修改輸入 |
| `test_participant_params.py` | 每小時離開模型、決策參數設定與驗證、營隊全員留到最後 |
| `test_staff_policy.py` | 輪值、求助、調度權限、休息、下班 |
| `test_agent_review_fixes.py` | 活動延遲、遲到與報到、depends_on、時段重疊、中文角色名、組內相關係數、隊長增援、goals |
| `test_agent_runtime.py` | 依角色分派、講者行為、保全限定站點、只改設定新增角色、行為設定驗證、註冊自訂行為 |
| `test_sandbox.py` | 整場模擬：不變量、可重現、延誤傳遞、座位上限、講者超時、遲到補報到、混合族群、參數驗證、重複執行、空的人口，以及 sandbox 找到的 policy 問題 |

## 11. 已知限制與待辦

- **參數未校準**：所有分布和決策門檻都是暫定值，`provenance` 標示 `calibrated: False`。校準後可以存成新的設定檔，並填上 `calibrated: true` 和 `source`。
- **部分行為門檻還寫死在程式裡**：參與者的決策參數、工作人員的過載門檻和值勤多久後休息、下班時間、講者的到場時間，都可以用 `behavior_params` 設定；但工作人員每次休息的長度、可休息的等候門檻（3 分鐘）還是程式裡的常數。
- **離開機率用預定時長計算**：活動實際延長或縮短時，不會跟著調整。
- **講者預設會被分到所有活動**：`scheduled` 行為沒指定 `activities` 時，可分配的是議程中的所有活動，包含報到。實際使用時要記得指定。
- **超時要由引擎處理**：講者的 `talk_overrun_min` 只是人口特徵，要由引擎據此延後活動的實際結束時間才會有效果（sandbox 已示範做法）。
- **sandbox 是簡化的世界**：沒有空間動線、沒有局部資訊（所有人都看得到全場等候時間），總控的派遣規則也很簡單。它用來驗證 agent 行為和約定，不能當作真實活動的預測。
- **全新的行為還是要寫程式**：只改設定能組合出的行為，只限於四種內建行為加上參數；完全不同的決策邏輯要寫 policy 再用 `register_behavior()` 註冊。
- **同一組裡不能混合族群**：族群以小組為單位分配，所以「一位家長帶一個小孩」這種組內不同族群的情況，目前只能用整組同一個族群來近似。
- **行為策略還不看族群**：policy 讀的是步速、耐心等特徵，不會直接依 `segment` 改變決策規則。
- **選設定不經過 API**：`AgentTemplate` 沒有欄位可以指定設定，目前要在建立 `PopulationGenerator` 時傳入。若要從 API 或 IR 選設定，需要修改共用 schema 並經全組審查。
- **goals 沒有自動產生**：policy 會讀 `goals`，但產生器不會填，因為 `AgentTemplate` 沒有活動資訊。需要決定由情境設定還是其他模組指定。
- **Agent 世界沒有空間與局部資訊**：`agent_world.py` 已有 DISPATCH、補報到、服務台隊伍與座位，但地點就是活動 id、任兩地距離固定，所有人都看得到全場等候時間。
- **下班不含收場時間**：活動延遲並在預定下班時間之後才結束時，工作人員會在活動結束後立刻離開。
- 產生亂數的 `_rng` 目前放在 `population.py`，被 `student_participant_policy.py` 共用。之後可以搬到共用工具模組。
