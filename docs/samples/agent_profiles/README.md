# Agent profile 範例（單日科學營）

[`profiles_seed42.json`](profiles_seed42.json) 有 64 個**虛擬人物**，不含真實姓名。

| 角色 | 人數 | 依據 |
|---|---|---|
| 學員 | 32 | 企劃書：8 小組，每組 4 人 |
| 隊輔 | 25 | 企劃書小隊名單，各隊 3、3、3、3、4、3、3、3 人 |
| 工作人員 | 7 | 企劃書名單的其餘人員 |

企劃書另寫「隊輔(8*2)」，與名單的 25 人不一致，這裡依名單，尚待確認。

## 哪些不是來自企劃書

- 步速、意願、耐心、抵達時間等：`conference` 的假設分布，未校準。
- 隊長：程式指定。
- `goals`：[`archetypes.json`](archetypes.json) 的 15 種原型，由 Qwen2.5-7B 產生後依 seed 隨機分配，部分不是這個營隊的職務。
- `goals` 目前幾乎不影響模擬：行為程式不讀文字目標，興趣只在有平行活動時有作用，這份企劃沒有平行活動。

## 重跑

在專案根目錄執行，不呼叫 LLM，同一份原型與 seed 會得到相同結果：

```bash
PYTHONPATH=. python docs/samples/agent_profiles/export.py
```
