"""人口設定：把分布參數、小組人數、角色對照從程式碼搬到可替換的設定。

同一套 PopulationGenerator 可以用在不同主題的活動：每個情境選一份設定
（內建 preset、JSON 檔，或在 preset 上覆蓋部分值），不需要改程式。

    PopulationConfig.preset("campus_open_day")
    PopulationConfig.from_file("configs/my_event.json")
    PopulationConfig.preset("conference").with_overrides(
        {"roles": {"participant": {"attributes": {"walking_speed_mps": {"mean": 1.2}}}}})

內建 preset 的數值都是「示意值」，尚未用實測資料校準（calibrated=False）。
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
from pathlib import Path
from typing import Any, Literal

from pydantic import (
    BaseModel, ConfigDict, Field, PrivateAttr, ValidationError, field_validator, model_validator,
)

# 設定的每一層都拒絕不認得的欄位：覆蓋（with_overrides）或設定檔打錯字時直接報錯，
# 不會被默默忽略而照預設值執行（behavior_params 由 AgentRuntime 檢查）。
_STRICT = ConfigDict(extra="forbid")

# 以標準常態 z 為基礎的分布，可以做組內相關
Z_DISTS = {"normal", "lognormal", "probit"}

_REQUIRED_PARAMS: dict[str, tuple[str, ...]] = {
    "normal": ("mean", "sd"),
    "lognormal": ("sigma",),       # 另需 median 或 median_by
    "probit": ("shift",),
    "beta": ("a", "b"),
    "categorical": ("weights",),
    "dirichlet": ("alpha",),
}


def normalize_role(role: str) -> str:
    return re.sub(r"[\s_\-]+", " ", role.strip().lower())


class AttrSpec(BaseModel):
    """一個特徵怎麼產生。"""
    model_config = _STRICT

    dist: Literal["normal", "lognormal", "probit", "beta", "categorical", "dirichlet"]
    mean: float | None = None
    sd: float | None = Field(default=None, gt=0)
    median: float | None = Field(default=None, gt=0)
    sigma: float | None = Field(default=None, gt=0)
    shift: float | None = None                 # probit：lo + (hi - lo) × Φ(shift + z)
    a: float | None = Field(default=None, gt=0)
    b: float | None = Field(default=None, gt=0)
    weights: dict[str, float] | None = None    # categorical
    alpha: float | None = Field(default=None, gt=0)  # dirichlet，類別取 config.topics
    # lognormal 的中位數依「前面已產生的類別特徵」決定，例如 {"experience_level": {"novice": 3.0}}
    median_by: dict[str, dict[str, float]] | None = None
    clip: tuple[float, float] | None = None    # probit 時代表輸出範圍 (lo, hi)
    round: int = Field(default=3, ge=0)
    note: str | None = None

    @model_validator(mode="after")
    def _check(self):
        missing = [p for p in _REQUIRED_PARAMS[self.dist] if getattr(self, p) is None]
        if missing:
            raise ValueError(f"{self.dist} 分布缺少參數：{missing}")
        if self.dist == "lognormal" and (self.median is None) == (self.median_by is None):
            raise ValueError("lognormal 需要 median 或 median_by 其中一個")
        if self.median_by is not None and len(self.median_by) != 1:
            raise ValueError("median_by 只能依一個特徵")
        if self.weights is not None:
            if not self.weights or any(w < 0 for w in self.weights.values()) or sum(self.weights.values()) <= 0:
                raise ValueError("weights 需為非負且總和 > 0")
        if self.clip is not None and self.clip[0] > self.clip[1]:
            raise ValueError("clip 下限不可大於上限")
        return self

    def params(self) -> dict[str, Any]:
        """給 provenance 用：只列出有設定的參數。"""
        skip = {"dist", "clip", "round", "note"}
        return {k: v for k, v in self.model_dump().items() if k not in skip and v is not None}


def _check_attr_order(attrs: dict[str, AttrSpec], where: str) -> None:
    """依順序產生，median_by 只能參照前面的 categorical 特徵。"""
    seen: list[str] = []
    for name, spec in attrs.items():
        if spec.median_by:
            ref = next(iter(spec.median_by))
            if ref not in seen:
                raise ValueError(f"{where}：{name} 的 median_by 參照 {ref}，但它不在前面")
            ref_spec = attrs[ref]
            if ref_spec.dist != "categorical":
                raise ValueError(f"{where}：{name} 的 median_by 只能參照 categorical 特徵")
            if set(ref_spec.weights) - set(spec.median_by[ref]):
                raise ValueError(f"{where}：{name} 的 median_by 缺少部分 {ref} 類別")
        seen.append(name)


def _mean_size(weights: dict[int, float]) -> float:
    return sum(k * w for k, w in weights.items()) / sum(weights.values())


def _check_size_weights(weights: dict[int, float], where: str) -> None:
    if not weights or any(k < 1 for k in weights):
        raise ValueError(f"{where}：group_size_weights 的人數需 ≥ 1")
    if any(w < 0 for w in weights.values()) or sum(weights.values()) <= 0:
        raise ValueError(f"{where}：group_size_weights 需為非負且總和 > 0")


class SegmentSpec(BaseModel):
    """角色裡的一個族群，例如參與者中的「學生」「帶小孩同行」「需要行動協助」。"""
    model_config = _STRICT

    weight: float = Field(gt=0)        # 此族群佔該角色「人數」的比例（會自動正規化）
    description: str = ""
    # 對角色基本特徵的覆蓋（只寫要改的參數）；也可以新增特徵，或設 None 刪除
    attributes: dict[str, dict[str, Any] | None] = Field(default_factory=dict)
    group_size_weights: dict[int, float] | None = None  # 此族群的小組人數分布（預設用全域）


class RoleSpec(BaseModel):
    """一種角色會產生哪些特徵（依順序產生，median_by 只能參照前面的特徵）。"""
    model_config = _STRICT

    attributes: dict[str, AttrSpec]
    grouping: Literal["groups", "teams"] | None = None  # groups：結伴小組；teams：依序分隊
    # 族群分層：grouping="groups" 時以小組為單位分配（同組同族群），否則以個人為單位
    segments: dict[str, SegmentSpec] | None = None
    # 行為：participant / staff / scheduled / idle，或用 register_behavior() 註冊的名稱。
    # None 時依角色名稱推定（participant → participant、staff → staff、其他 → idle）。
    # 名稱與參數在建立 AgentRuntime 時檢查（見 app/agents/runtime.py）。
    behavior: str | None = None
    behavior_params: dict[str, Any] = Field(default_factory=dict)

    _resolved: dict[str, dict[str, AttrSpec]] = PrivateAttr(default_factory=dict)

    @model_validator(mode="after")
    def _check(self):
        _check_attr_order(self.attributes, "attributes")
        self._resolved = {}
        if self.segments is not None:
            if not self.segments:
                raise ValueError("segments 不可為空；不分層請省略或設為 None")
            base = {k: v.model_dump() for k, v in self.attributes.items()}
            for seg_name, seg in self.segments.items():
                merged = _deep_merge(copy.deepcopy(base), seg.attributes)
                try:
                    attrs = {k: AttrSpec.model_validate(v) for k, v in merged.items()}
                except ValidationError as exc:
                    raise ValueError(f"族群 {seg_name!r} 的特徵設定不合法：{exc}") from exc
                _check_attr_order(attrs, f"族群 {seg_name!r}")
                if seg.group_size_weights is not None:
                    _check_size_weights(seg.group_size_weights, f"族群 {seg_name!r}")
                self._resolved[seg_name] = attrs
        return self

    def attributes_for(self, segment: str | None) -> dict[str, AttrSpec]:
        """某個族群實際使用的特徵設定（基本特徵 + 族群覆蓋）。"""
        return self._resolved[segment] if segment is not None else self.attributes

    def attribute_sets(self) -> dict[str | None, dict[str, AttrSpec]]:
        if self.segments is None:
            return {None: self.attributes}
        return dict(self._resolved)

    def segment_weights(self) -> dict[str, float]:
        return {k: s.weight for k, s in (self.segments or {}).items()}


class PopulationConfig(BaseModel):
    model_config = _STRICT

    name: str
    description: str = ""
    calibrated: bool = False
    source: str | None = None                       # 參數來源（文獻、實測資料）
    topics: list[str] = Field(min_length=1)
    roles: dict[str, RoleSpec]
    generic: RoleSpec                               # 不認得的角色用這組
    role_aliases: dict[str, str] = Field(default_factory=dict)  # role 寫法 → roles 的 key
    group_size_weights: dict[int, float]            # 小組人數 → 比例
    group_member_corr: dict[str, float] = Field(default_factory=dict)  # 同組任兩人之間的相關係數
    team_size: int = Field(default=4, ge=1)

    @field_validator("role_aliases")
    @classmethod
    def _normalize_aliases(cls, v: dict[str, str]) -> dict[str, str]:
        return {normalize_role(k): val for k, val in v.items()}

    @model_validator(mode="after")
    def _check(self):
        for alias, role in self.role_aliases.items():
            if role not in self.roles:
                raise ValueError(f"role_aliases[{alias!r}] 指向不存在的角色 {role!r}")
        _check_size_weights(self.group_size_weights, "全域")
        for attr, corr in self.group_member_corr.items():
            if not 0.0 <= corr <= 1.0:
                raise ValueError(f"group_member_corr[{attr!r}] 需在 0~1")
            for rname, role in self.roles.items():
                if role.grouping != "groups":
                    continue
                for seg, attrs in role.attribute_sets().items():
                    where = f"角色 {rname!r}" + (f" 族群 {seg!r}" if seg else "")
                    spec = attrs.get(attr)
                    if spec is None:
                        raise ValueError(f"group_member_corr 的 {attr!r} 不是{where}的特徵")
                    if spec.dist not in Z_DISTS:
                        raise ValueError(f"{where}的 {attr!r} 是 {spec.dist} 分布，不能設定組內相關"
                                         f"（只支援 {sorted(Z_DISTS)}）")
        return self

    def group_size_weights_for(self, role: str, segment: str | None) -> dict[int, float]:
        seg = (self.roles[role].segments or {}).get(segment) if segment else None
        return seg.group_size_weights if seg and seg.group_size_weights else self.group_size_weights

    def group_segment_weights(self, role: str) -> dict[str, float]:
        """以「小組」抽族群時用的比例：族群人數比例 ÷ 該族群平均小組人數，
        使抽出來的「人數」比例符合 SegmentSpec.weight。"""
        return {seg: w / _mean_size(self.group_size_weights_for(role, seg))
                for seg, w in self.roles[role].segment_weights().items()}

    # ------------------------------------------------------------ 取得設定
    @classmethod
    def preset(cls, name: str) -> "PopulationConfig":
        if name not in PRESETS:
            raise ValueError(f"沒有 preset {name!r}，可用：{sorted(PRESETS)}")
        return cls.model_validate(copy.deepcopy(PRESETS[name]))

    @classmethod
    def from_file(cls, path: str | Path) -> "PopulationConfig":
        return cls.model_validate_json(Path(path).read_text(encoding="utf-8"))

    @classmethod
    def load(cls, name_or_path: str | Path) -> "PopulationConfig":
        """preset 名稱或 JSON 檔路徑。"""
        if isinstance(name_or_path, str) and name_or_path in PRESETS:
            return cls.preset(name_or_path)
        return cls.from_file(name_or_path)

    def with_overrides(self, overrides: dict[str, Any], name: str | None = None) -> "PopulationConfig":
        """深層合併部分設定；None 值代表刪除該 key。"""
        # 都轉成 JSON 形式（dict key 一律字串），避免 1 與 "1" 同時存在
        data = _deep_merge(self.model_dump(mode="json"), json.loads(json.dumps(overrides)))
        data["name"] = name or f"{self.name}+override"
        return PopulationConfig.model_validate(data)

    def to_file(self, path: str | Path) -> None:
        Path(path).write_text(self.model_dump_json(indent=2), encoding="utf-8")

    # ------------------------------------------------------------ 查詢
    def behavior_of(self, role_key: str | None) -> tuple[str, dict[str, Any]]:
        """角色的 (行為名稱, 行為參數)；不認得的角色用 generic 的設定。"""
        spec = self.roles[role_key] if role_key in self.roles else self.generic
        if spec.behavior:
            return spec.behavior, dict(spec.behavior_params)
        default = role_key if role_key in ("participant", "staff") else "idle"
        return default, dict(spec.behavior_params)

    def resolve_role(self, role: str) -> str | None:
        key = normalize_role(role)
        if key in self.role_aliases:
            return self.role_aliases[key]
        return key if key in self.roles else None

    def fingerprint(self) -> str:
        """設定內容的雜湊，寫進 population_meta 以追蹤用了哪一版參數。"""
        data = self.model_dump(mode="json")
        # 沒有用到的新欄位不列出，讓加入族群／行為功能前後、同樣內容的設定雜湊不變
        for role in [*data["roles"].values(), data["generic"]]:
            for key, empty in (("segments", None), ("behavior", None), ("behavior_params", {})):
                if role.get(key, empty) == empty:
                    role.pop(key, None)
        raw = json.dumps(data, sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


# 這些是「比例表」，覆蓋時整份取代，不和原本的合併（否則刪不掉舊類別）
_REPLACE_KEYS = {"group_size_weights", "weights", "median_by"}


def _deep_merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in over.items():
        if v is None:
            out.pop(k, None)
        elif k not in _REPLACE_KEYS and isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


# ================================================================ 內建 preset
_PARTICIPANT_ALIASES = [
    "participant", "participants", "attendee", "attendees", "student", "students",
    "audience", "visitor", "visitors",
    "參與者", "參加者", "與會者", "學生", "觀眾", "聽眾", "來賓", "訪客",
]
_STAFF_ALIASES = [
    "staff", "staffs", "staff member", "staff members", "worker", "workers", "工作人員", "職員",
]
_SPEAKER_ALIASES = [
    "speaker", "speakers", "lecturer", "lecturers", "presenter", "presenters",
    "performer", "performers", "講者", "講師", "主講人", "表演者",
]
_SECURITY_ALIASES = ["security", "security guard", "security guards", "guard", "guards", "保全", "警衛"]
_VOLUNTEER_ALIASES = ["volunteer", "volunteers", "志工", "義工"]

_CONFERENCE: dict[str, Any] = {
    "name": "conference",
    "description": "研討會／講座／校園活動：以一般成年人為主，多數單獨或 2 人同行。",
    "calibrated": False,
    "source": None,
    "topics": ["lecture", "workshop", "social"],
    "role_aliases": {**{a: "participant" for a in _PARTICIPANT_ALIASES},
                     **{a: "staff" for a in _STAFF_ALIASES},
                     **{a: "speaker" for a in _SPEAKER_ALIASES},
                     **{a: "security" for a in _SECURITY_ALIASES},
                     **{a: "volunteer" for a in _VOLUNTEER_ALIASES}},
    "group_size_weights": {1: 0.40, 2: 0.30, 3: 0.15, 4: 0.10, 5: 0.05},
    "group_member_corr": {
        "walking_speed_mps": 0.6,         # 結伴同行，速度相近
        "participation_willingness": 0.4,  # 朋友間興趣相近
        "arrival_offset_min": 0.9,         # 通常一起抵達
    },
    "team_size": 4,
    "roles": {
        "participant": {
            "grouping": "groups",
            "attributes": {
                "walking_speed_mps": {"dist": "normal", "mean": 1.34, "sd": 0.20, "clip": [0.6, 2.0]},
                "participation_willingness": {"dist": "probit", "shift": 0.45, "clip": [0.05, 0.98]},
                "arrival_offset_min": {"dist": "normal", "mean": -5.0, "sd": 10.0, "clip": [-30.0, 30.0],
                                       "round": 2, "note": "相對第一個活動開始時間；負值代表提早"},
                "patience_min": {"dist": "lognormal", "median": 10.0, "sigma": 0.5, "clip": [1.0, 60.0],
                                 "round": 2, "note": "可容忍的最長等候時間"},
                "info_seeking": {"dist": "beta", "a": 2.0, "b": 5.0, "note": "遇到問題時詢問的傾向"},
                "topic_preferences": {"dist": "dirichlet", "alpha": 2.0},
            },
            "behavior": "participant",
        },
        "staff": {
            "grouping": "teams",
            "attributes": {
                "walking_speed_mps": {"dist": "normal", "mean": 1.40, "sd": 0.15, "clip": [0.6, 2.0]},
                "experience_level": {"dist": "categorical",
                                     "weights": {"novice": 0.3, "regular": 0.5, "senior": 0.2}},
                "service_time_mean_min": {"dist": "lognormal", "sigma": 0.25, "clip": [0.5, 10.0],
                                          "round": 2, "note": "服務一位參與者的平均分鐘數",
                                          "median_by": {"experience_level":
                                                        {"novice": 3.0, "regular": 2.0, "senior": 1.5}}},
                "responsiveness": {"dist": "beta", "a": 5.0, "b": 2.0},
            },
            "behavior": "staff",
        },
        "speaker": {
            "attributes": {
                "walking_speed_mps": {"dist": "normal", "mean": 1.30, "sd": 0.15, "clip": [0.6, 2.0]},
                "arrive_before_min": {"dist": "normal", "mean": 15.0, "sd": 5.0, "clip": [0.0, 45.0],
                                      "round": 1, "note": "在負責的活動開始前幾分鐘到場待命"},
                "talk_overrun_min": {"dist": "lognormal", "median": 2.0, "sigma": 0.6, "clip": [0.0, 20.0],
                                     "round": 1, "note": "超時分鐘數；供引擎決定活動實際結束時間"},
            },
            "behavior": "scheduled",
            "behavior_params": {"assignment": "round_robin"},
        },
        "security": {
            "grouping": "teams",
            "attributes": {
                "walking_speed_mps": {"dist": "normal", "mean": 1.40, "sd": 0.15, "clip": [0.6, 2.0]},
                "experience_level": {"dist": "categorical",
                                     "weights": {"novice": 0.2, "regular": 0.5, "senior": 0.3}},
                "service_time_mean_min": {"dist": "lognormal", "sigma": 0.25, "clip": [0.3, 5.0],
                                          "round": 2, "note": "處理一件事（查驗、指引）的平均分鐘數",
                                          "median_by": {"experience_level":
                                                        {"novice": 1.5, "regular": 1.0, "senior": 0.8}}},
                "responsiveness": {"dist": "beta", "a": 6.0, "b": 2.0},
            },
            "behavior": "staff",
            "behavior_params": {"overload_wait_min": 8.0},
        },
        "volunteer": {
            "grouping": "teams",
            "attributes": {
                "walking_speed_mps": {"dist": "normal", "mean": 1.35, "sd": 0.20, "clip": [0.6, 2.0]},
                "experience_level": {"dist": "categorical",
                                     "weights": {"novice": 0.7, "regular": 0.3, "senior": 0.0}},
                "service_time_mean_min": {"dist": "lognormal", "sigma": 0.3, "clip": [0.5, 12.0],
                                          "round": 2, "note": "服務一位參與者的平均分鐘數",
                                          "median_by": {"experience_level":
                                                        {"novice": 3.5, "regular": 2.5, "senior": 2.0}}},
                "responsiveness": {"dist": "beta", "a": 4.0, "b": 3.0},
            },
            "behavior": "staff",
            "behavior_params": {"break_after_min": 60.0},
        },
    },
    "generic": {
        "attributes": {
            "walking_speed_mps": {"dist": "normal", "mean": 1.34, "sd": 0.20, "clip": [0.6, 2.0]},
            "participation_willingness": {"dist": "beta", "a": 4.0, "b": 2.0},
        },
        "behavior": "idle",
    },
}


def _derive(base: dict, overrides: dict) -> dict:
    return _deep_merge(copy.deepcopy(base), overrides)


# 依「需求」而非年齡、性別、障礙等身分建模（docs/RESEARCH_GUARDRAILS.md 第 3 條）：
# 只調整可及性與情境需求（步速、同行人數、是否一起行動），不依身分假設耐心、發問、守時等個性。
# 任何年齡的人都可能有這些需求。

_ACCOMPANYING_CHILDREN = _derive(_CONFERENCE, {
    "name": "accompanying_children",
    "description": "帶小孩同行：配合小孩或推嬰兒車，步行較慢；多為 3~4 人一起行動。",
    "group_size_weights": {1: 0.05, 2: 0.20, 3: 0.35, 4: 0.30, 5: 0.10},
    # 同行者一起移動、一起抵達，所以步速與抵達時間的組內相關更高
    "group_member_corr": {"walking_speed_mps": 0.8, "participation_willingness": 0.4,
                          "arrival_offset_min": 0.95},
    "roles": {"participant": {"attributes": {
        "walking_speed_mps": {"mean": 1.10, "sd": 0.25, "clip": [0.4, 1.8],
                              "note": "配合小孩或推嬰兒車的步速（示意值）"},
    }}},
})

_MOBILITY_ASSISTANCE = _derive(_CONFERENCE, {
    "name": "mobility_assistance",
    "description": "需要行動協助：使用助行器、輪椅或行動較不便，步行較慢；常有一位同行者協助。",
    "group_size_weights": {1: 0.30, 2: 0.55, 3: 0.15},
    "roles": {"participant": {"attributes": {
        "walking_speed_mps": {"mean": 0.80, "sd": 0.20, "clip": [0.3, 1.4],
                              "note": "需要行動協助時的步速（示意值）"},
    }}},
})

def _segment_from(preset: dict, weight: float, description: str) -> dict[str, Any]:
    """把某個 preset 的參與者差異轉成族群設定，讓混合情境和單一族群 preset 的數值一致。"""
    base_attrs = _CONFERENCE["roles"]["participant"]["attributes"]
    attrs = preset["roles"]["participant"]["attributes"]
    diff = {}
    for name, spec in attrs.items():
        changed = {k: v for k, v in spec.items() if base_attrs.get(name, {}).get(k) != v}
        if changed:
            diff[name] = changed
    return {"weight": weight, "description": description, "attributes": diff,
            "group_size_weights": dict(preset["group_size_weights"])}


_CAMPUS_OPEN_DAY = _derive(_CONFERENCE, {
    "name": "campus_open_day",
    "description": "校園開放日：學生、帶小孩同行、需要行動協助的參與者混合（依人數 60% / 30% / 10%）。",
    "roles": {"participant": {"segments": {
        "student": {"weight": 0.6, "description": "學生，多單獨或與同學同行",
                    "group_size_weights": {1: 0.30, 2: 0.35, 3: 0.20, 4: 0.10, 5: 0.05}},
        "accompanying_children": _segment_from(_ACCOMPANYING_CHILDREN, 0.3, "帶小孩同行"),
        "mobility_assistance": _segment_from(_MOBILITY_ASSISTANCE, 0.1, "需要行動協助"),
    }}},
})

_CAMP = _derive(_CONFERENCE, {
    "name": "camp",
    "description": "營隊：學員幾乎全程參加，極少提早離開，不會因等候而離開，休息由議程安排。",
    "role_aliases": {**{a: "participant" for a in (
                        "camper", "campers", "隊員", "小隊員", "學員", "營員", "營隊學員")},
                     **{a: "staff" for a in ("counselor", "counselors", "隊輔", "小隊輔", "輔導員")}},
    "roles": {"participant": {"behavior_params": {
        # 依使用者提供的條件「每場提早離開 ≤ 5%」選定：32 人、約 8 小時的營隊，
        # 單場超過 5%（2 人以上）的機率約 0.4%。只有上限，不足以估計確切值，不算已校準。
        "leave_rate_per_hour": 0.001,
        "rest_rate_per_hour": 0.0,       # 休息排在議程裡，不會自行脫隊休息
        "impatient_leave_scale": 0.0,    # 等候久也不會離營
    }}},
})

PRESETS: dict[str, dict[str, Any]] = {
    "conference": _CONFERENCE,
    "camp": _CAMP,
    "accompanying_children": _ACCOMPANYING_CHILDREN,
    "mobility_assistance": _MOBILITY_ASSISTANCE,
    "campus_open_day": _CAMPUS_OPEN_DAY,
}
