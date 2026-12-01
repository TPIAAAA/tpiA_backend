# Agent profile 範例

[`profiles_seed42.json`](profiles_seed42.json) 是程式產生的 61 個虛擬人物：參與者 32、工作人員 29。**不是真實人員**，不含姓名，也沒有呼叫 LLM。

| 項目 | 內容 |
|---|---|
| seed | 42（同一個 seed 與設定會得到相同結果） |
| 人口設定 | `conference`（一般會議，不是營隊設定） |
| `goals` | 空的：沒有套用 LLM 人物原型 |
| 數值分布 | 暫定值，未用實測資料校準 |
| 人數 | 示範用假設值，未核對 |

每個 profile 的 `attributes.provenance` 記錄各特徵使用的分布與參數；欄位意義見 [`docs/AGENTS.md`](../../AGENTS.md)。

重跑（在專案根目錄）：

```bash
PYTHONPATH=. python docs/samples/agent_profiles/export.py
```
