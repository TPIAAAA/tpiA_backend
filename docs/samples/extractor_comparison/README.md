# 有 extractor 與沒有 extractor 的比較

輸入都是 [`../qwen_knowledge_sample.json`](../qwen_knowledge_sample.json)（Qwen 產生、已去識別化的單日營隊知識庫）。

| 檔案 | 做法 |
|---|---|
| [`with_extractor.json`](with_extractor.json) | 目前的做法：知識庫 → Markdown → 規則抽取器 → 事實 → 編譯器 |
| [`without_extractor.json`](without_extractor.json) | 試作：知識庫 → 事實 → 編譯器，不經過 Markdown 與抽取器 |
| [`compare.py`](compare.py) | 產生上面兩個檔案，不呼叫 LLM |

「沒有 extractor」仍會先轉成事實（`facts`），省掉的是 Markdown 與表格解析。

## 結果

| 項目 | 有 extractor | 沒有 extractor |
|---|---|---|
| 事實數 | 50 | 50 |
| 可信度 | confirmed 9、inferred 37、missing 4 | 相同 |
| 第一次編譯的缺值 | 4 | 4（相同欄位） |
| 補值後的活動／資源 | 19／3 | 19／3 |
| `ir`、`model_hash` | 相同 | 相同 |
| 來源位置 | 知識庫 Markdown 的行號 | 原企劃書頁碼（50 筆中 49 筆） |

在這份樣本上，兩種做法得到完全相同的模型。

## 差異

| 情況 | 有 extractor | 沒有 extractor |
|---|---|---|
| 人工修改 Markdown 後重新編譯 | 可以 | 不行，需另做結構化編輯 |
| 直接讀表格格式的 CSV | 可以，不需 LLM | 不行 |
| Markdown 表頭被改名 | 讀不到該欄，且不會報錯 | 不受影響 |

表頭改名的實測：`Activity` 改成「節目」，活動由 19 個變 0 個；`Venue` 改成「活動場所」，資源由 3 個變 0 個。補值後編譯仍然成功。

直接用規則抽取器讀這份企劃書的 PDF（不經過知識庫）只得到 1 筆事實、0 個活動，所以 PDF 仍需要先產生知識庫。

## 限制

- 只有一份樣本，其他文件未必相同。
- 示範用假設值（時長 15 分鐘、容量 1）只為了讓編譯通過，見各檔案的 `assumptions`。
- 樣本沒有引文，「沒有 extractor」的來源文字是由時間與活動名稱組成，不是企劃書原文。

## 重跑

在專案根目錄執行：

```bash
PYTHONPATH=. python docs/samples/extractor_comparison/compare.py
```
