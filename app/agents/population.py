"""學生 C：synthetic population generator，與人因資料校準。

設計重點
--------
1. 只使用共用的 AgentTemplate / AgentProfile，不新增 API 欄位；
   所有人口特徵放在 AgentProfile.attributes。
2. 參數可設定：分布、小組人數、組內相關、角色對照都來自 PopulationConfig
   （見 app/agents/population_config.py）。內建 preset：conference（預設）、accompanying_children、
   mobility_assistance、campus_open_day；
   也可以讀 JSON 檔，或在 preset 上覆蓋部分值。不同主題的活動不用改程式。
3. 可重現：所有亂數由 (seed, 用途標籤) 經 SHA-256 推導出獨立的 random.Random，
   不使用 Python 內建 hash()（每次執行會被隨機化）。
   - 相同 templates + seed + 設定 → 完全相同的輸出。
   - 每個 agent 有自己的 RNG，增加其他角色的人數不會改變既有 agent 的特徵。
4. 群體關係：grouping="groups" 的角色（預設為參與者）分成結伴小組，同組成員共享小組因子；
   group_member_corr 是「同組任兩位成員之間」的相關係數，負荷量取 sqrt(rho)。
   grouping="teams" 的角色（預設為工作人員）依序分隊。
5. 角色對照：role 透過設定的 role_aliases 對應到角色（支援中文、大小寫、複數），
   agent_id 前綴使用對應後的角色名稱（例如「參與者」→ participant_0001）。
   不認得的角色使用設定中的 generic 特徵並發出警告；strict_roles=True 時直接報錯。
6. 來源追蹤：attributes["provenance"] 由設定自動產生（分布、參數、範圍、相關性、是否校準），
   attributes["population_meta"] 記錄 generator 版本、設定名稱與雜湊、seed、template 來源。
"""
from __future__ import annotations

import hashlib
import math
import random
import re
import warnings
from typing import Any

from app.agents.population_config import Z_DISTS, AttrSpec, PopulationConfig, RoleSpec
from app.contracts.schemas import AgentTemplate, AgentProfile

GENERATOR_VERSION = "population-v3"

# 預設設定（conference）的值，保留給舊程式與測試引用
_DEFAULT = PopulationConfig.preset("conference")
GROUP_SIZE_WEIGHTS: dict[int, float] = dict(_DEFAULT.group_size_weights)
GROUP_RHO: dict[str, float] = dict(_DEFAULT.group_member_corr)
STAFF_TEAM_SIZE = _DEFAULT.team_size
DEFAULT_TOPICS = tuple(_DEFAULT.topics)
ROLE_ALIASES: dict[str, str] = dict(_DEFAULT.role_aliases)


def _rng(*parts: Any) -> random.Random:
    """由任意標籤穩定推導出獨立的 RNG（跨程序、跨平台可重現）。"""
    key = "|".join(str(p) for p in parts).encode("utf-8")
    return random.Random(int.from_bytes(hashlib.sha256(key).digest()[:8], "big"))


def _clip(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


def _mix(shared_z: float, own_z: float, member_corr: float) -> float:
    """組合小組與個人標準常態變數，結果仍為 N(0,1)。

    負荷量取 sqrt(member_corr)，使同組任兩位成員之間的相關係數 = member_corr。
    """
    return math.sqrt(member_corr) * shared_z + math.sqrt(1.0 - member_corr) * own_z


def _normal_cdf(z: float) -> float:
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def _slug(role: str) -> str:
    s = re.sub(r"[^0-9a-zA-Z]+", "_", role.strip().lower()).strip("_")
    return s or "agent"


def resolve_role(role: str, config: PopulationConfig | None = None) -> tuple[str | None, str]:
    """回傳 (角色 key 或 None, agent_id 前綴)。"""
    kind = (config or _DEFAULT).resolve_role(role)
    return kind, (_slug(kind) if kind else _slug(role))


def _sample(spec: AttrSpec, rng: random.Random, topics: list[str], so_far: dict[str, Any],
            shared_z: float | None = None, corr: float = 0.0) -> Any:
    """依 AttrSpec 產生一個值。z 類分布可帶入小組因子 shared_z。"""
    if spec.dist in Z_DISTS:
        own = rng.gauss(0, 1)
        z = _mix(shared_z, own, corr) if (shared_z is not None and corr > 0) else own
        if spec.dist == "normal":
            value = spec.mean + spec.sd * z
        elif spec.dist == "lognormal":
            if spec.median_by:
                ref, table = next(iter(spec.median_by.items()))
                median = table[so_far[ref]]
            else:
                median = spec.median
            value = math.exp(math.log(median) + spec.sigma * z)
        else:  # probit：映射到 clip 範圍（預設 0~1）
            lo, hi = spec.clip or (0.0, 1.0)
            value = lo + (hi - lo) * _normal_cdf(spec.shift + z)
    elif spec.dist == "beta":
        value = rng.betavariate(spec.a, spec.b)
    elif spec.dist == "categorical":
        return rng.choices(list(spec.weights), list(spec.weights.values()))[0]
    else:  # dirichlet
        raw = [rng.gammavariate(spec.alpha, 1.0) for _ in topics]
        total = sum(raw)
        return {t: round(v / total, spec.round) for t, v in zip(topics, raw)}
    if spec.clip is not None:
        value = _clip(value, *spec.clip)
    return round(value, spec.round)


class PopulationGenerator:
    def __init__(
        self,
        topics: tuple[str, ...] | list[str] | None = None,
        strict_roles: bool = False,
        config: PopulationConfig | str = "conference",
    ):
        """
        config：PopulationConfig、preset 名稱（例如 conference、campus_open_day）或 JSON 檔路徑。
        topics：覆蓋設定中的主題類別（保留舊參數）。
        """
        cfg = config if isinstance(config, PopulationConfig) else PopulationConfig.load(config)
        if topics is not None:
            if not topics:
                raise ValueError("topics 不可為空")
            cfg = cfg.with_overrides({"topics": list(topics)}, name=cfg.name)
        self.config = cfg
        self.topics = tuple(cfg.topics)
        self.strict_roles = strict_roles
        self._fingerprint = cfg.fingerprint()

    # ------------------------------------------------------------------ API
    def generate(self, templates: list[AgentTemplate], seed: int) -> list[AgentProfile]:
        profiles: list[AgentProfile] = []
        role_counters: dict[str, int] = {}  # 同一角色出現在多個 template 時延續編號
        used_ids: set[str] = set()

        for t_index, template in enumerate(templates):
            kind, prefix = resolve_role(template.role, self.config)
            if kind is None:
                msg = (f"不認得的角色 {template.role!r}：只會產生 generic 特徵；"
                       f"可加到設定的 role_aliases 或 roles")
                if self.strict_roles:
                    raise ValueError(msg)
                warnings.warn(msg, stacklevel=2)
            start = role_counters.get(prefix, 0)
            role_counters[prefix] = start + template.count
            ids = [f"{prefix}_{start + i + 1:04d}" for i in range(template.count)]
            for agent_id in ids:
                if agent_id in used_ids:  # 保險：前綴與編號理論上不會重複
                    raise ValueError(f"agent_id 衝突：{agent_id}")
                used_ids.add(agent_id)

            role_spec = self.config.roles[kind] if kind else self.config.generic
            profiles.extend(self._build(template, role_spec, kind, prefix, ids, seed, t_index))
        return profiles

    # ------------------------------------------------------------ 內部
    def _meta(self, template: AgentTemplate, kind: str | None, seed: int, t_index: int) -> dict[str, Any]:
        return {
            "generator": GENERATOR_VERSION,
            "config": self.config.name,
            "config_fingerprint": self._fingerprint,
            "seed": seed,
            "template_index": t_index,
            "template_role": template.role,
            "role_kind": kind or "generic",
            "behavior_modules": list(template.behavior_modules),
        }

    def _provenance(self, role_spec: RoleSpec, kind: str | None,
                    segment: str | None = None) -> dict[str, dict[str, Any]]:
        cfg = self.config
        out: dict[str, dict[str, Any]] = {}
        for name, spec in role_spec.attributes_for(segment).items():
            entry: dict[str, Any] = {"distribution": spec.dist, "params": spec.params(),
                                     "calibrated": cfg.calibrated}
            if spec.clip is not None:
                entry["clip"] = list(spec.clip)
            if spec.dist == "dirichlet":
                entry["params"]["topics"] = list(cfg.topics)
            if spec.median_by:
                entry["depends_on"] = list(spec.median_by)
            if role_spec.grouping == "groups" and name in cfg.group_member_corr:
                entry["group_member_corr"] = cfg.group_member_corr[name]
            if spec.note:
                entry["note"] = spec.note
            if cfg.source:
                entry["source"] = cfg.source
            out[name] = entry
        if role_spec.grouping == "groups":
            sizes = cfg.group_size_weights_for(kind, segment) if kind else cfg.group_size_weights
            out["group_id"] = {"distribution": "categorical_group_sizes",
                               "params": {"weights": dict(sizes)},
                               "calibrated": cfg.calibrated}
        elif role_spec.grouping == "teams":
            out["team_id"] = {"distribution": "sequential", "params": {"team_size": cfg.team_size}}
        if segment is not None:
            out["segment"] = {
                "distribution": "categorical",
                "params": {"weights": role_spec.segment_weights(),
                           "assigned_by": "group" if role_spec.grouping == "groups" else "individual"},
                "value": segment,
                "description": role_spec.segments[segment].description,
                "calibrated": cfg.calibrated,
            }
        return out

    def _assign_groups(self, n: int, seed: int, prefix: str, t_index: int,
                       kind: str | None, role_spec: RoleSpec) -> list[tuple[int, int, str | None]]:
        """回傳每位 agent 的 (group_index, group_size, segment)。只依 seed、人數與設定決定。

        有族群分層時，先為每個小組抽族群（依人數比例校正過的比例），再依該族群的小組人數分布抽人數。
        沒有分層時不會多抽亂數，結果與沒有族群功能時相同。
        """
        cfg = self.config
        rng = _rng(seed, "groups", prefix, t_index)
        seg_w = cfg.group_segment_weights(kind) if (kind and role_spec.segments) else None
        out: list[tuple[int, int, str | None]] = []
        g = 0
        while len(out) < n:
            segment = rng.choices(list(seg_w), list(seg_w.values()))[0] if seg_w else None
            weights = cfg.group_size_weights_for(kind, segment) if kind else cfg.group_size_weights
            size = min(rng.choices(list(weights), list(weights.values()))[0], n - len(out))
            out.extend((g, size, segment) for _ in range(size))
            g += 1
        return out

    def _build(self, template, role_spec: RoleSpec, kind, prefix, ids, seed, t_index) -> list[AgentProfile]:
        cfg = self.config
        meta = self._meta(template, kind, seed, t_index)
        provenance_cache: dict[str | None, dict] = {}
        grouped = role_spec.grouping == "groups"
        corr = cfg.group_member_corr if grouped else {}
        groups = (self._assign_groups(len(ids), seed, prefix, t_index, kind, role_spec)
                  if grouped else [])
        seg_weights = role_spec.segment_weights()
        group_latent: dict[int, dict[str, float]] = {}
        seen_in_group: dict[int, int] = {}

        profiles = []
        for i, agent_id in enumerate(ids):
            rng = _rng(seed, "agent", agent_id)
            shared: dict[str, float] = {}
            extra: dict[str, Any] = {}
            segment: str | None = None
            if grouped:
                g, g_size, segment = groups[i]
                if g not in group_latent:
                    grng = _rng(seed, "group_latent", prefix, t_index, g)
                    group_latent[g] = {k: grng.gauss(0, 1) for k in corr}
                if g_size > 1:
                    shared = group_latent[g]
                position = seen_in_group.get(g, 0)
                seen_in_group[g] = position + 1
                extra = {"group_id": f"{prefix}_g{t_index}_{g:04d}", "group_size": g_size,
                         "group_role": "solo" if g_size == 1 else ("leader" if position == 0 else "member")}
            elif role_spec.grouping == "teams":
                team = i // cfg.team_size
                extra = {"team_id": f"{prefix}_t{t_index}_{team:02d}",
                         "team_role": "lead" if i % cfg.team_size == 0 else "member"}

            if seg_weights and not grouped:  # 個人層級分層：用獨立亂數，不影響特徵的亂數序列
                srng = _rng(seed, "segment", agent_id)
                segment = srng.choices(list(seg_weights), list(seg_weights.values()))[0]

            attributes: dict[str, Any] = {}
            for name, spec in role_spec.attributes_for(segment).items():
                attributes[name] = _sample(spec, rng, cfg.topics, attributes,
                                           shared.get(name), corr.get(name, 0.0))
            if segment is not None:
                attributes["segment"] = segment
            attributes.update(extra)
            if segment not in provenance_cache:
                provenance_cache[segment] = self._provenance(role_spec, kind, segment)
            attributes["population_meta"] = meta
            attributes["provenance"] = provenance_cache[segment]
            profiles.append(AgentProfile(agent_id=agent_id, role=template.role, attributes=attributes))
        return profiles
