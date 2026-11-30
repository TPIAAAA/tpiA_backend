"""用 LLM 產生人物原型（label、goals、interests），再以 seed 分配給 PopulationGenerator 的 profile。

數值特徵與分組一律由 PopulationGenerator 產生；LLM 只提供文字目標與興趣。
- goals 是給人看的中文描述，policy 看不懂。
- interests 只能從 choices（主題或活動 id）中選，分配時附加在 profile.goals 後面，
  ParticipantPolicy 會對符合的活動加分（見 docs/AGENTS.md）。
角色以 PopulationConfig 的對照為準，所以「參與者」「工作人員」等寫法都能分配到。
LLM 即使帶 seed 也不保證重現，所以原型必須存檔，重跑實驗時讀檔：
同一份原型檔 + 同一個 seed + 同一組 profile → 完全相同的分配結果。
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Annotated, Any, Iterable, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError, create_model

from app.agents.agenda import build_slots
from app.agents.population import DEFAULT_TOPICS, _rng
from app.agents.population_config import PopulationConfig
from app.contracts.schemas import AgentProfile, EventSimIR
from app.llm.adapter import StructuredLLM

ARCHETYPE_VERSION = "archetype-v2"
DEFAULT_COUNTS = {"participant": 10, "staff": 5}
MAX_RETRIES = 2
MAX_INTERESTS = 2
INTEREST_ROLES = {"participant"}  # 只有參與者會自己選活動

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)]


class ArchetypeError(RuntimeError):
    pass


class Archetype(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: Text
    goals: list[Text] = Field(min_length=1, max_length=3)
    interests: list[str] = Field(default_factory=list, max_length=MAX_INTERESTS)


class ArchetypeSet(BaseModel):
    version: str = ARCHETYPE_VERSION
    event: str
    choices: list[str] = Field(default_factory=list)  # interests 可選的主題與活動 id
    model: str | None = None
    archetypes: dict[str, list[Archetype]]

    @property
    def digest(self) -> str:
        data = json.dumps(self.model_dump(mode="json"), ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(data.encode("utf-8")).hexdigest()


def interest_choices(model: EventSimIR, topics: Iterable[str] = DEFAULT_TOPICS) -> list[str]:
    """有平行選項的活動 id；都沒有時退回主題。

    只有一個選項的時段（例如報到）選了也沒有作用。活動 id 是中文時 policy 猜不出主題，所以用 id。"""
    ids = [aid for slot in build_slots(model.activities) if len(slot.ids) > 1 for aid in slot.ids]
    return list(dict.fromkeys(ids or topics))


def _response_model(count: int, choices: list[str]) -> type[BaseModel]:
    item = create_model("ArchetypeItem", __config__=ConfigDict(extra="forbid"),
                        label=(Text, ...), goals=(list[Text], Field(min_length=1, max_length=3)),
                        **({"interests": (list[Literal[tuple(choices)]],
                                          Field(min_length=1, max_length=MAX_INTERESTS))} if choices else {}))
    return create_model("ArchetypeList", __config__=ConfigDict(extra="forbid"),
                        archetypes=(list[item], Field(min_length=count, max_length=count)))


def _non_traditional_chars(text: str) -> list[str]:
    """找出 Big5（cp950）沒有的漢字，用來擋下大多數簡體字；兩岸共用字形無法分辨。"""
    out = []
    for ch in text:
        if "一" <= ch <= "鿿":
            try:
                ch.encode("cp950")
            except UnicodeEncodeError:
                out.append(ch)
    return out


def _check_content(items: list[Archetype]) -> None:
    labels = [a.label for a in items]
    if len(set(labels)) != len(labels):
        raise ValueError("label 重複")
    goals = [tuple(a.goals) for a in items]
    if len(set(goals)) != len(goals):
        raise ValueError("goals 重複")
    bad = [ch for a in items for t in (a.label, *a.goals) for ch in _non_traditional_chars(t)]
    if bad:
        raise ValueError(f"含有非繁體字：{''.join(dict.fromkeys(bad))}")


def _generate_role(llm: StructuredLLM, event: str, role: str, count: int,
                   choices: list[str]) -> list[Archetype]:
    model = _response_model(count, choices)
    who = {"participant": "參加活動的觀眾／參與者（不是工作人員）",
           "staff": "活動的工作人員（不是觀眾）"}.get(role, role)
    purpose = (
        f"為活動產生 {count} 種彼此明顯不同的人物原型，全部都是{who}。"
        "label 是人物類型（例如「攝影愛好者」），不可使用人名，也不可重複；"
        "goals 是 1 到 3 個具體、符合該類型的目標。全部使用繁體中文，不可出現簡體字。"
    )
    if choices:
        purpose += (f"interests 從 choices 選 1 到 {MAX_INTERESTS} 個最符合該類型的項目，照抄、不可重複；"
                    "不同類型的選擇應該有差異。")
    context: dict[str, Any] = {"event": event, "role": role, **({"choices": choices} if choices else {})}
    errors: list[str] = []
    for _ in range(MAX_RETRIES + 1):
        # 連線失敗等 LLMError 直接往外丟；這裡只重試「內容不合格」
        raw = llm.generate_json(purpose, context, "ArchetypeList", schema=model.model_json_schema())
        try:
            items = [Archetype.model_validate(a.model_dump()) for a in model.model_validate(raw).archetypes]
            for a in items:
                a.interests = list(dict.fromkeys(a.interests))
            _check_content(items)
            return items
        except (ValidationError, ValueError) as exc:
            errors.append(str(exc))
            context = {**context, "previous_error": str(exc)[:300]}
    raise ArchetypeError(f"{role} 原型重試 {MAX_RETRIES} 次仍不合格：{errors[-1]}")


def generate_archetypes(llm: StructuredLLM, event: str,
                        counts: dict[str, int] | None = None,
                        choices: Iterable[str] = DEFAULT_TOPICS) -> ArchetypeSet:
    """choices：參與者可選的主題或活動 id（可用 interest_choices(model) 產生）。
    每個角色各呼叫一次 LLM（混在一起問時，模型無法維持指定的角色人數）。"""
    counts = DEFAULT_COUNTS if counts is None else counts
    if not counts or any(n < 1 for n in counts.values()):
        raise ValueError("counts 不可為空，且每個角色至少要 1 種原型")
    choices = list(dict.fromkeys(choices))
    return ArchetypeSet(
        event=event,
        choices=choices,
        model=getattr(llm, "model", None),
        archetypes={role: _generate_role(llm, event, role, n, choices if role in INTEREST_ROLES else [])
                    for role, n in counts.items()},
    )


def save_archetypes(archetypes: ArchetypeSet, path: str | Path) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(archetypes.model_dump_json(indent=2), encoding="utf-8")
    os.replace(tmp, path)


def load_archetypes(path: str | Path) -> ArchetypeSet:
    return ArchetypeSet.model_validate_json(Path(path).read_text(encoding="utf-8"))


def load_or_generate(path: str | Path, llm: StructuredLLM, event: str,
                     counts: dict[str, int] | None = None,
                     choices: Iterable[str] = DEFAULT_TOPICS) -> ArchetypeSet:
    """有存檔就重播，沒有才呼叫 LLM。存檔屬於別的活動時報錯，不會默默覆蓋。"""
    if Path(path).exists():
        saved = load_archetypes(path)
        wanted = DEFAULT_COUNTS if counts is None else counts
        if (saved.event != event or saved.choices != list(dict.fromkeys(choices))
                or {r: len(v) for r, v in saved.archetypes.items()} != wanted):
            raise ArchetypeError(f"{path} 的活動、可選項目或原型數量與這次要求不同，請換檔名或先移除舊檔")
        return saved
    result = generate_archetypes(llm, event, counts, choices)
    save_archetypes(result, path)
    return result


def assign_goals(profiles: list[AgentProfile], archetypes: ArchetypeSet, seed: int,
                 config: PopulationConfig | None = None) -> list[AgentProfile]:
    """回傳新的 profile，不修改輸入。已有 goals 或沒有對應原型的角色維持原樣。
    config 應與產生人口時相同（預設 conference），用來解析角色名稱。"""
    digest = archetypes.digest
    config = config or PopulationConfig.preset("conference")
    out = []
    for p in profiles:
        options = archetypes.archetypes.get(_role_key(p, config) or "")
        if p.goals or not options:
            out.append(p.model_copy(deep=True))
            continue
        chosen = _rng(seed, "archetype", p.agent_id).choice(options)
        attributes = {**p.model_copy(deep=True).attributes, "archetype": {
            "label": chosen.label, "interests": list(chosen.interests), "version": archetypes.version, "model": archetypes.model,
            "set_sha256": digest, "seed": seed,
        }}
        out.append(p.model_copy(update={"goals": [*chosen.goals, *chosen.interests], "attributes": attributes}))
    return out


def _role_key(profile: AgentProfile, config: PopulationConfig) -> str | None:
    kind = profile.attributes.get("population_meta", {}).get("role_kind")
    return kind if kind and kind != "generic" else config.resolve_role(profile.role)
