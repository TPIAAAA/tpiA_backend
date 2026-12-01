"""匯出 Agent profile 範例（程式抽樣的虛擬人物，不呼叫 LLM）。

在專案根目錄執行：
    PYTHONPATH=. python docs/samples/agent_profiles/export.py
"""
import json
from collections import Counter
from pathlib import Path

from app.agents.runtime import AgentRuntime
from app.contracts.schemas import EventSimIR

HERE = Path(__file__).resolve().parent
SEED = 42
AGENTS = [{"role": "參與者", "count": 32}, {"role": "工作人員", "count": 29}]  # 示範用假設人數


def main() -> None:
    sample = json.loads((HERE.parent / "extractor_comparison" / "with_extractor.json").read_text(encoding="utf-8"))
    model = EventSimIR.model_validate({**sample["ir"], "agents": AGENTS})
    runtime = AgentRuntime(model)
    profiles = runtime.generate_population(SEED)
    meta = profiles[0].attributes["population_meta"]
    out = {
        "note": "程式依機率分布抽樣的虛擬人物，不是真實人員；參數未校準，人數為示範用假設值。",
        "seed": SEED,
        "generator": meta["generator"],
        "config": meta["config"],
        "config_fingerprint": meta["config_fingerprint"],
        "counts": dict(Counter(p.role for p in profiles)),
        "profiles": [p.model_dump(mode="json") for p in profiles],
    }
    (HERE / "profiles_seed42.json").write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(out["counts"], out["generator"], out["config"])


if __name__ == "__main__":
    main()
