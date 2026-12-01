"""依單日營隊企劃書的人數與小隊編制產生 profile 範例（虛擬人物，不含真實姓名）。

在專案根目錄執行；使用已存檔的 archetypes.json，不呼叫 LLM：
    PYTHONPATH=. python docs/samples/agent_profiles/export.py
"""
import json
from collections import Counter
from pathlib import Path

from app.agents.archetypes import assign_goals, load_archetypes
from app.agents.population_config import PopulationConfig
from app.agents.runtime import AgentRuntime
from app.contracts.schemas import EventSimIR

HERE = Path(__file__).resolve().parent
SEED = 42
TEAM_COUNSELORS = [3, 3, 3, 3, 4, 3, 3, 3]  # 企劃書名單上各小隊的隊輔人數
AGENTS = [{"role": "學員", "count": 32}, {"role": "隊輔", "count": sum(TEAM_COUNSELORS)},
          {"role": "工作人員", "count": 7}]
CONFIG = PopulationConfig.preset("conference").with_overrides({
    "description": "依企劃書的單日科學營：8 小隊，每隊 4 人。",
    "role_aliases": {"學員": "participant", "隊輔": "staff"},
    "group_size_weights": {4: 1.0}}, name="my_plan_camp")


def main() -> None:
    sample = json.loads((HERE.parent / "extractor_comparison" / "with_extractor.json").read_text(encoding="utf-8"))
    model = EventSimIR.model_validate({**sample["ir"], "agents": AGENTS})
    profiles = AgentRuntime(model, config=CONFIG, seed=SEED).generate_population(SEED, strict_roles=True)
    archetypes = load_archetypes(HERE / "archetypes.json")
    profiles = assign_goals(profiles, archetypes, SEED, CONFIG)

    # 學員的小隊依小組；隊輔依企劃書各隊人數，每隊第一位當隊長是程式假設
    groups = list(dict.fromkeys(p.attributes["group_id"] for p in profiles if p.role == "學員"))
    team_of = iter([t for t, n in enumerate(TEAM_COUNSELORS, 1) for _ in range(n)])
    seen: set[int] = set()
    for p in profiles:
        a = p.attributes
        if p.role == "學員":
            a["camp_team"] = groups.index(a["group_id"]) + 1
        elif p.role == "隊輔":
            t = next(team_of)
            a["camp_team"], a["team_id"] = t, f"counselor_team_{t:02d}"
            a["team_role"] = "member" if t in seen else "lead"
            a["provenance"]["team_id"] = {"distribution": "from_plan", "params": {"sizes": TEAM_COUNSELORS},
                                          "source": "企劃書小隊名單人數；隊長為程式假設"}
            seen.add(t)
    out = {"note": "虛擬人物；人數與小隊編制來自企劃書，數值特徵為未校準的假設分布，goals 為 LLM 產生。",
           "seed": SEED, "config": CONFIG.name, "counts": dict(Counter(p.role for p in profiles)),
           "archetypes_model": archetypes.model, "profiles": [p.model_dump(mode="json") for p in profiles]}
    (HERE / "profiles_seed42.json").write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(out["counts"])


if __name__ == "__main__":
    main()
