"""學生 C：synthetic population generator，與人因資料校準。

設計重點
--------
1. 只使用共用的 AgentTemplate / AgentProfile，不新增 API 欄位；
   所有人口特徵放在 AgentProfile.attributes。
2. 可重現：所有亂數由 (seed, 用途標籤) 經 SHA-256 推導出獨立的 random.Random，
   不使用 Python 內建 hash()（每次執行會被隨機化）。
   - 相同 templates + seed → 完全相同的輸出。
   - 每個 agent 有自己的 RNG，增加其他角色的人數不會改變既有 agent 的特徵。
3. 群體關係：參與者分成 1~5 人小組，同組成員共享一個潛在因子，
   使移動速度、參與意願、抵達時間在組內相關。
   GROUP_RHO 是「同組任兩位成員之間」的相關係數；個人與小組因子的負荷量為 sqrt(rho)。
   工作人員依序分隊。
4. 角色對照：role 透過 ROLE_ALIASES 對應到 participant / staff（支援中文、大小寫、複數），
   agent_id 前綴使用對應後的標準名稱（例如「參與者」→ participant_0001）。
   不認得的角色會產生只有步速與參與意願的一般 profile 並發出警告；
   PopulationGenerator(strict_roles=True) 時改為直接報錯。
5. 來源追蹤：attributes["provenance"] 記錄每個特徵的分布、參數與相關性，
   attributes["population_meta"] 記錄 generator 版本、seed 與 template 來源。

注意：分布參數目前是「合理預設值」，尚未用實測人因資料校準，
provenance 中會標示 calibrated=False。
"""
from __future__ import annotations

import hashlib
import math
import random
import re
import warnings
from typing import Any

from app.contracts.schemas import AgentTemplate, AgentProfile

GENERATOR_VERSION = "population-v2"

# 參與者小組人數分布（1 = 單獨參加）
GROUP_SIZE_WEIGHTS: dict[int, float] = {1: 0.40, 2: 0.30, 3: 0.15, 4: 0.10, 5: 0.05}

# 同組任兩位成員在各特徵上的相關係數（0 = 完全獨立，1 = 完全相同）
GROUP_RHO: dict[str, float] = {
    "walking_speed_mps": 0.6,         # 結伴同行，速度相近
    "participation_willingness": 0.4,  # 朋友間興趣相近
    "arrival_offset_min": 0.9,         # 通常一起抵達
}

STAFF_TEAM_SIZE = 4
DEFAULT_TOPICS = ("lecture", "workshop", "social")

# role 字串（正規化成小寫、去空白後）→ 標準角色
ROLE_ALIASES: dict[str, str] = {
    **{k: "participant" for k in (
        "participant", "participants", "attendee", "attendees", "student", "students",
        "audience", "visitor", "visitors",
        "參與者", "參加者", "與會者", "學生", "觀眾", "聽眾", "來賓", "訪客")},
    **{k: "staff" for k in (
        "staff", "staffs", "staff member", "staff members", "worker", "workers",
        "工作人員", "職員")},
}


def _rng(*parts: Any) -> random.Random:
    """由任意標籤穩定推導出獨立的 RNG（跨程序、跨平台可重現）。"""
    key = "|".join(str(p) for p in parts).encode("utf-8")
    return random.Random(int.from_bytes(hashlib.sha256(key).digest()[:8], "big"))


def _clip(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


def _mix(shared_z: float, own_z: float, member_corr: float) -> float:
    """組合小組與個人標準常態變數，結果仍為 N(0,1)。

    負荷量取 sqrt(member_corr)，使同組任兩位成員之間的相關係數 = member_corr
    （個人與小組因子的相關則是 sqrt(member_corr)）。
    """
    return math.sqrt(member_corr) * shared_z + math.sqrt(1.0 - member_corr) * own_z


def _normal_cdf(z: float) -> float:
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def _slug(role: str) -> str:
    s = re.sub(r"[^0-9a-zA-Z]+", "_", role.strip().lower()).strip("_")
    return s or "agent"


def resolve_role(role: str) -> tuple[str | None, str]:
    """回傳 (標準角色 或 None, agent_id 前綴)。"""
    key = re.sub(r"[\s_\-]+", " ", role.strip().lower())
    kind = ROLE_ALIASES.get(key)
    return kind, (kind or _slug(role))


class PopulationGenerator:
    def __init__(self, topics: tuple[str, ...] | list[str] = DEFAULT_TOPICS,
                 strict_roles: bool = False):
        if not topics:
            raise ValueError("topics 不可為空")
        self.topics = tuple(topics)
        self.strict_roles = strict_roles

    # ------------------------------------------------------------------ API
    def generate(self, templates: list[AgentTemplate], seed: int) -> list[AgentProfile]:
        profiles: list[AgentProfile] = []
        role_counters: dict[str, int] = {}  # 同一 role 出現在多個 template 時延續編號
        used_ids: set[str] = set()

        for t_index, template in enumerate(templates):
            kind, prefix = resolve_role(template.role)
            if kind is None:
                msg = (f"不認得的角色 {template.role!r}：只會產生步速與參與意願；"
                       f"可加到 ROLE_ALIASES")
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

            if kind == "participant":
                built = self._participants(template, ids, seed, t_index)
            elif kind == "staff":
                built = self._staff(template, ids, seed, t_index)
            else:
                built = self._generic(template, ids, seed, t_index)
            profiles.extend(built)
        return profiles

    # ------------------------------------------------------------ 共用部分
    def _meta(self, template: AgentTemplate, seed: int, t_index: int) -> dict[str, Any]:
        return {
            "generator": GENERATOR_VERSION,
            "seed": seed,
            "template_index": t_index,
            "template_role": template.role,
            "role_kind": resolve_role(template.role)[0] or "generic",
            "behavior_modules": list(template.behavior_modules),
        }

    @staticmethod
    def _walking_speed(z: float, mean: float, sd: float) -> float:
        return round(_clip(mean + sd * z, 0.6, 2.0), 3)

    # ------------------------------------------------------------ 參與者
    def _assign_groups(self, n: int, seed: int, slug: str, t_index: int) -> list[tuple[int, int]]:
        """回傳每位 agent 的 (group_index, group_size)。只依 seed 與人數決定。"""
        rng = _rng(seed, "groups", slug, t_index)
        sizes, weights = list(GROUP_SIZE_WEIGHTS), list(GROUP_SIZE_WEIGHTS.values())
        out: list[tuple[int, int]] = []
        g = 0
        while len(out) < n:
            size = min(rng.choices(sizes, weights)[0], n - len(out))
            out.extend((g, size) for _ in range(size))
            g += 1
        return out

    def _participants(self, template, ids, seed, t_index) -> list[AgentProfile]:
        slug = resolve_role(template.role)[1]
        groups = self._assign_groups(len(ids), seed, slug, t_index)
        group_latent: dict[int, dict[str, float]] = {}
        seen_in_group: dict[int, int] = {}
        meta = self._meta(template, seed, t_index)
        provenance = self._participant_provenance()

        profiles = []
        for agent_id, (g, g_size) in zip(ids, groups):
            if g not in group_latent:
                grng = _rng(seed, "group_latent", slug, t_index, g)
                group_latent[g] = {k: grng.gauss(0, 1) for k in GROUP_RHO}
            shared = group_latent[g]
            position = seen_in_group.get(g, 0)
            seen_in_group[g] = position + 1

            rng = _rng(seed, "agent", agent_id)
            rho = GROUP_RHO if g_size > 1 else {k: 0.0 for k in GROUP_RHO}

            z_speed = _mix(shared["walking_speed_mps"], rng.gauss(0, 1), rho["walking_speed_mps"])
            z_will = _mix(shared["participation_willingness"], rng.gauss(0, 1),
                          rho["participation_willingness"])
            z_arr = _mix(shared["arrival_offset_min"], rng.gauss(0, 1), rho["arrival_offset_min"])

            # 興趣偏好：Dirichlet(2,...) 以 gamma 取樣後正規化
            raw = [rng.gammavariate(2.0, 1.0) for _ in self.topics]
            total = sum(raw)
            prefs = {t: round(v / total, 3) for t, v in zip(self.topics, raw)}

            attributes = {
                "walking_speed_mps": self._walking_speed(z_speed, 1.34, 0.20),
                # 以常態 CDF 映射到 (0,1)，再壓縮到 [0.05, 0.98]，平均約 0.68
                "participation_willingness": round(
                    _clip(0.05 + 0.93 * _normal_cdf(0.45 + z_will), 0.05, 0.98), 3),
                "arrival_offset_min": round(_clip(-5.0 + 10.0 * z_arr, -30.0, 30.0), 2),
                "patience_min": round(_clip(rng.lognormvariate(math.log(10.0), 0.5), 1.0, 60.0), 2),
                "info_seeking": round(rng.betavariate(2.0, 5.0), 3),
                "topic_preferences": prefs,
                "group_id": f"{slug}_g{t_index}_{g:04d}",
                "group_size": g_size,
                "group_role": "solo" if g_size == 1 else ("leader" if position == 0 else "member"),
                "population_meta": meta,
                "provenance": provenance,
            }
            profiles.append(AgentProfile(agent_id=agent_id, role=template.role, attributes=attributes))
        return profiles

    def _participant_provenance(self) -> dict[str, dict[str, Any]]:
        def p(dist: str, params: dict, **extra) -> dict[str, Any]:
            return {"distribution": dist, "params": params, "calibrated": False, **extra}
        return {
            "walking_speed_mps": p("normal", {"mean": 1.34, "sd": 0.20}, clip=[0.6, 2.0],
                                   group_member_corr=GROUP_RHO["walking_speed_mps"]),
            "participation_willingness": p("probit_normal", {"shift": 0.45, "scale": [0.05, 0.98]},
                                           group_member_corr=GROUP_RHO["participation_willingness"]),
            "arrival_offset_min": p("normal", {"mean": -5.0, "sd": 10.0}, clip=[-30.0, 30.0],
                                    group_member_corr=GROUP_RHO["arrival_offset_min"],
                                    note="相對活動預定開始時間；負值代表提早"),
            "patience_min": p("lognormal", {"median": 10.0, "sigma": 0.5}, clip=[1.0, 60.0],
                              note="可容忍的最長等候時間"),
            "info_seeking": p("beta", {"a": 2.0, "b": 5.0}, note="遇到問題時詢問的傾向"),
            "topic_preferences": p("dirichlet", {"alpha": 2.0, "topics": list(self.topics)}),
            "group_id": p("categorical_group_sizes", {"weights": dict(GROUP_SIZE_WEIGHTS)}),
        }

    # ------------------------------------------------------------ 工作人員
    _EXPERIENCE = ("novice", "regular", "senior")
    _EXPERIENCE_WEIGHTS = (0.3, 0.5, 0.2)
    _SERVICE_MEDIAN = {"novice": 3.0, "regular": 2.0, "senior": 1.5}  # 每位服務分鐘數中位數

    def _staff(self, template, ids, seed, t_index) -> list[AgentProfile]:
        slug = resolve_role(template.role)[1]
        meta = self._meta(template, seed, t_index)
        provenance = {
            "walking_speed_mps": {"distribution": "normal", "params": {"mean": 1.40, "sd": 0.15},
                                  "clip": [0.6, 2.0], "calibrated": False},
            "experience_level": {"distribution": "categorical",
                                 "params": dict(zip(self._EXPERIENCE, self._EXPERIENCE_WEIGHTS)),
                                 "calibrated": False},
            "service_time_mean_min": {"distribution": "lognormal",
                                      "params": {"median_by_experience": dict(self._SERVICE_MEDIAN),
                                                 "sigma": 0.25},
                                      "clip": [0.5, 10.0], "depends_on": ["experience_level"],
                                      "calibrated": False},
            "responsiveness": {"distribution": "beta", "params": {"a": 5.0, "b": 2.0},
                               "calibrated": False},
            "team_id": {"distribution": "sequential", "params": {"team_size": STAFF_TEAM_SIZE}},
        }
        profiles = []
        for i, agent_id in enumerate(ids):
            rng = _rng(seed, "agent", agent_id)
            exp = rng.choices(self._EXPERIENCE, self._EXPERIENCE_WEIGHTS)[0]
            service = rng.lognormvariate(math.log(self._SERVICE_MEDIAN[exp]), 0.25)
            team = i // STAFF_TEAM_SIZE
            attributes = {
                "walking_speed_mps": self._walking_speed(rng.gauss(0, 1), 1.40, 0.15),
                "experience_level": exp,
                "service_time_mean_min": round(_clip(service, 0.5, 10.0), 2),
                "responsiveness": round(rng.betavariate(5.0, 2.0), 3),
                "team_id": f"{slug}_t{t_index}_{team:02d}",
                "team_role": "lead" if i % STAFF_TEAM_SIZE == 0 else "member",
                "population_meta": meta,
                "provenance": provenance,
            }
            profiles.append(AgentProfile(agent_id=agent_id, role=template.role, attributes=attributes))
        return profiles

    # ------------------------------------------------------------ 其他角色
    def _generic(self, template, ids, seed, t_index) -> list[AgentProfile]:
        meta = self._meta(template, seed, t_index)
        provenance = {
            "walking_speed_mps": {"distribution": "normal", "params": {"mean": 1.34, "sd": 0.20},
                                  "clip": [0.6, 2.0], "calibrated": False},
            "participation_willingness": {"distribution": "beta", "params": {"a": 4.0, "b": 2.0},
                                          "calibrated": False},
        }
        profiles = []
        for agent_id in ids:
            rng = _rng(seed, "agent", agent_id)
            attributes = {
                "walking_speed_mps": self._walking_speed(rng.gauss(0, 1), 1.34, 0.20),
                "participation_willingness": round(rng.betavariate(4.0, 2.0), 3),
                "population_meta": meta,
                "provenance": provenance,
            }
            profiles.append(AgentProfile(agent_id=agent_id, role=template.role, attributes=attributes))
        return profiles
