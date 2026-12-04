"""學生 A：抽取結果 -> IR；不得自動把未知值冒充確定事實。

規則：
1. 每個欄位依 status 優先序挑值：confirmed > inferred > estimated > unverified；``missing`` 不提供值。
   只有 unverified（知識庫標 [待查證]）的值時編譯失敗，選填欄位也一樣，不會默默用預設值代替。
2. 同一優先序出現不同值 → 衝突，編譯失敗（不替使用者選）。
3. 必填欄位（name、資源容量、活動開始／時長、角色人數）沒有值時，
   只能由使用者明確提供的 ``Assumption`` 補上，否則編譯失敗並列出全部缺漏。
4. 選填欄位（活動資源、前置活動、行為模組）沒有值時用空值預設，並在報告中標示。
5. 文件沒有寫任何前置活動、且時程是單線（依開始時間排序後不重疊）時，
   每個活動推論為依賴前一個活動（inferred，列入 needs_review）；有重疊時不推論並給 warning。
   可用 ``SimulationModelCompiler(infer_sequential_dependencies=False)`` 關閉。
5b. 名稱是休息的活動（「休息」「下課」「中場休息」）沒有指定 min_duration_min 時，推論可壓縮到原本的一半
   （inferred，列入 needs_review）：前面延誤時縮短休息趕回進度。``compress_breaks=False`` 關閉。
6. 每個 IR 欄位都留下 provenance（來源 EvidenceSpan 或 Assumption 理由），
   以及 model_hash，方便實驗重現與 UI 顯示「哪些值還需要人工確認」。

``compile()`` 維持原介面回傳 ``EventSimIR``；需要報告時用 ``compile_with_report()``。
EventSimIR 只加了選填的 ``ActivitySpec.min_duration_min``（ADR-009）。
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field

from pydantic import ValidationError

from app.compiler.fields import (OPTIONAL_DEFAULTS, REQUIRED_FIELDS, FIELD_TYPES, FieldRef,
                                 coerce_value, make_path, parse_path)
from app.contracts.schemas import EventSimIR
from app.documents.parser import EvidenceSpan, ExtractedFact

STATUS_RANK = {"confirmed": 0, "inferred": 1, "estimated": 2, "unverified": 3}
# 活動 id 是「HHMM_名稱」或名稱本身；名稱是這些字時視為休息
BREAK_NAME = re.compile(r"^(?:\d{3,4}_)?(?:休息|下課|中場休息|休息時間|茶敘|break)$", re.I)
BREAK_MIN_RATIO = 0.5  # 未校準：休息最多縮短一半


@dataclass(frozen=True)
class Assumption:
    """人工提供的假設值：補缺漏或覆蓋衝突。rationale 必填，會進入 provenance。"""
    field_path: str
    value: object
    rationale: str
    author: str | None = None

    def __post_init__(self):
        if not self.rationale.strip():
            raise ValueError("Assumption 必須寫明理由")


@dataclass
class FieldResolution:
    field_path: str
    value: object
    origin: str  # fact / assumption / default / inferred_rule（編譯器依規則推論）
    status: str  # confirmed / inferred / estimated / assumed / default
    sources: list[EvidenceSpan] = field(default_factory=list)
    rationale: str | None = None


@dataclass
class CompilationIssue:
    field_path: str
    code: str  # missing / marked_missing / conflict / invalid_value / unknown_field / undefined_reference / ir_invalid / superseded / overridden / unverified / dependencies_not_inferred
    message: str
    sources: list[EvidenceSpan] = field(default_factory=list)


class CompilationError(ValueError):
    def __init__(self, issues: list[CompilationIssue]):
        self.issues = issues
        lines = "\n".join(f"- [{i.code}] {i.field_path}: {i.message}" for i in issues)
        super().__init__(f"模型編譯失敗，共 {len(issues)} 個問題：\n{lines}")


@dataclass
class CompilationResult:
    ir: EventSimIR
    model_hash: str
    resolutions: dict[str, FieldResolution]
    warnings: list[CompilationIssue]

    @property
    def needs_review(self) -> list[FieldResolution]:
        """不是文件明確寫出的值：推論、估計、人工假設。UI 應請使用者確認。"""
        return [r for r in self.resolutions.values() if r.status in ("inferred", "estimated", "assumed")]


class SimulationModelCompiler:
    def __init__(self, infer_sequential_dependencies: bool = True, compress_breaks: bool = True):
        """infer_sequential_dependencies：見 ``_infer_sequence``；False 時完全照文件，不推論依賴。
        compress_breaks：見 ``_infer_break_compression``；False 時休息是固定時長。"""
        self.infer_sequential_dependencies = infer_sequential_dependencies
        self.compress_breaks = compress_breaks

    def compile(self, facts: list[ExtractedFact]) -> EventSimIR:
        return self.compile_with_report(facts).ir

    def compile_with_report(self, facts: list[ExtractedFact],
                            assumptions: list[Assumption] | None = None) -> CompilationResult:
        errors: list[CompilationIssue] = []
        warnings: list[CompilationIssue] = []

        grouped = self._group_facts(facts, errors, warnings)
        assumed = self._index_assumptions(assumptions or [], errors)

        # 實體出現順序：依 fact／assumption 第一次提到的順序，維持可重現
        entities: dict[str, dict[str, None]] = {k: {} for k in FIELD_TYPES}
        for ref in [r for r, _ in grouped.values()] + [r for r, _ in assumed.values()]:
            if ref.kind is not None:
                entities[ref.kind].setdefault(ref.entity_id, None)

        resolutions: dict[str, FieldResolution] = {}

        def resolve(ref: FieldRef, required: bool, default=None):
            path = ref.path
            ref_facts = grouped.get(path, (ref, []))[1]
            if path in assumed:
                a = assumed[path][1]
                if any(f.status != "missing" for f, _ in ref_facts):
                    warnings.append(CompilationIssue(path, "overridden",
                                                     f"文件值被人工假設覆蓋（理由：{a.rationale}）",
                                                     [f.source for f, _ in ref_facts]))
                resolutions[path] = FieldResolution(path, a.value, "assumption", "assumed",
                                                    rationale=a.rationale)
                return a.value
            picked = self._pick(path, ref_facts, errors, warnings)
            if picked is not None:
                resolutions[path] = picked
                return picked.value
            if required:
                marked = [f for f, _ in ref_facts if f.status == "missing"]
                if any(e.field_path == path for e in errors):
                    pass  # 已回報更具體的問題（衝突、待查證、值不合法）
                elif marked:
                    errors.append(CompilationIssue(path, "marked_missing",
                                                   "文件標示待定或無法解析，請補上 Assumption",
                                                   [f.source for f in marked]))
                else:
                    errors.append(CompilationIssue(path, "missing", "文件中找不到此必填欄位，請補上 Assumption"))
                return None
            resolutions[path] = FieldResolution(path, default, "default", "default")
            return default

        ir: dict = {"name": resolve(FieldRef(None, None, "name"), required=True)}

        # 活動先解析，才能知道被引用的資源
        activities = []
        for aid in entities["activities"]:
            item = {"id": aid}
            for attr in FIELD_TYPES["activities"]:
                item[attr] = resolve(FieldRef("activities", aid, attr),
                                     required=attr in REQUIRED_FIELDS["activities"],
                                     default=OPTIONAL_DEFAULTS["activities"].get(attr))
            activities.append(item)
            if item["resource_id"]:
                entities["resources"].setdefault(item["resource_id"], None)
            for dep in item["depends_on"] or []:
                if dep not in entities["activities"]:
                    errors.append(CompilationIssue(make_path("activities", aid, "depends_on"),
                                                   "undefined_reference", f"前置活動 {dep!r} 未在文件中定義",
                                                   self._sources(resolutions, make_path("activities", aid, "depends_on"))))

        resources = []
        for rid in entities["resources"]:
            resources.append({"id": rid, "capacity": resolve(FieldRef("resources", rid, "capacity"), required=True)})

        agents = []
        for role in entities["agents"]:
            agents.append({
                "role": role,
                "count": resolve(FieldRef("agents", role, "count"), required=True),
                "behavior_modules": resolve(FieldRef("agents", role, "behavior_modules"), required=False,
                                            default=OPTIONAL_DEFAULTS["agents"]["behavior_modules"]),
            })

        if errors:
            raise CompilationError(errors)

        if self.infer_sequential_dependencies:
            self._infer_sequence(activities, resolutions, warnings)
        if self.compress_breaks:
            self._infer_break_compression(activities, resolutions)

        ir.update(resources=resources, activities=activities, agents=agents)
        try:
            model = EventSimIR.model_validate(ir)
        except ValidationError as exc:
            raise CompilationError([
                CompilationIssue(".".join(str(p) for p in e["loc"]) or "ir", "ir_invalid", e["msg"])
                for e in exc.errors()
            ]) from exc

        return CompilationResult(ir=model, model_hash=model_hash(model),
                                 resolutions=resolutions, warnings=warnings)

    # ------------------------------------------------------------ internals

    @staticmethod
    def _group_facts(facts, errors, warnings) -> dict[str, tuple[FieldRef, list[tuple[ExtractedFact, object]]]]:
        grouped: dict[str, tuple[FieldRef, list]] = {}
        for f in facts:
            try:
                ref = parse_path(f.field_path)
            except ValueError as exc:
                warnings.append(CompilationIssue(f.field_path, "unknown_field", str(exc), [f.source]))
                continue
            value = None
            if f.status != "missing":
                try:
                    value = coerce_value(ref.value_type, f.value)
                except ValueError as exc:
                    errors.append(CompilationIssue(f.field_path, "invalid_value",
                                                   f"{exc}（取得 {f.value!r}）", [f.source]))
                    continue
            grouped.setdefault(ref.path, (ref, []))[1].append((f, value))
        return grouped

    @staticmethod
    def _index_assumptions(assumptions: list[Assumption], errors) -> dict[str, tuple[FieldRef, Assumption]]:
        out = {}
        for a in assumptions:
            try:
                ref = parse_path(a.field_path)
                value = coerce_value(ref.value_type, a.value)
            except ValueError as exc:
                errors.append(CompilationIssue(a.field_path, "invalid_value", f"Assumption：{exc}"))
                continue
            if ref.path in out:
                errors.append(CompilationIssue(ref.path, "conflict", "同一欄位有多個 Assumption"))
                continue
            out[ref.path] = (ref, Assumption(a.field_path, value, a.rationale, a.author))
        return out

    @staticmethod
    def _pick(path, ref_facts, errors, warnings) -> FieldResolution | None:
        candidates = [(f, v) for f, v in ref_facts if f.status in STATUS_RANK]
        if not candidates:
            return None
        best_rank = min(STATUS_RANK[f.status] for f, _ in candidates)
        best = [(f, v) for f, v in candidates if STATUS_RANK[f.status] == best_rank]
        distinct = {_canonical(v) for _, v in best}
        if len(distinct) > 1:
            errors.append(CompilationIssue(path, "conflict",
                                           "來源之間數值不一致：" + "、".join(sorted(distinct)) + "；請以 Assumption 指定",
                                           [f.source for f, _ in best]))
            return None
        value = best[0][1]
        lower = [(f, v) for f, v in candidates if STATUS_RANK[f.status] > best_rank and _canonical(v) != _canonical(value)]
        if lower:
            warnings.append(CompilationIssue(path, "superseded",
                                             f"較低可信度的不同數值被忽略：{', '.join(_canonical(v) for _, v in lower)}",
                                             [f.source for f, _ in lower]))
        if best[0][0].status == "unverified":
            errors.append(CompilationIssue(path, "unverified",
                                           f"值 {_canonical(value)} 標示待查證，不可直接採用；請對照原文後把標記改成 [p.N]、"
                                           "刪除該列，或以 Assumption 指定",
                                           [f.source for f, _ in best]))
            return None
        return FieldResolution(path, value, "fact", best[0][0].status,
                               sources=_dedupe([f.source for f, _ in best]))

    @staticmethod
    def _infer_sequence(activities: list[dict], resolutions: dict[str, FieldResolution],
                        warnings: list[CompilationIssue]) -> None:
        """單線時程：每個活動依賴前一個活動（標 inferred，需人工確認）。

        企劃書的時程表通常是「全體依序進行」，但不會寫前置活動；沒有依賴時，
        延誤只會在同場地的活動之間傳遞，前一段晚結束、下一段仍照預定時間開始（同一批人同時在兩處）。

        只在下列條件都成立時推論：
        - 文件沒有任何前置活動（有寫就完全照文件，不混用）；
        - 依預定開始時間排序後，每個活動都在前一個結束時或之後才開始（有重疊代表平行進行，不是單線）。
        已由 Assumption 指定 depends_on 的活動不會被改動，例如以 ``depends_on=[]`` 切斷單一連結。
        """
        if len(activities) < 2:
            return
        dep_res = {a["id"]: resolutions[make_path("activities", a["id"], "depends_on")] for a in activities}
        if any(r.origin == "fact" for r in dep_res.values()):
            return
        ordered = sorted(activities, key=lambda a: a["planned_start_min"])  # 穩定排序：同時開始時保持文件順序
        overlaps = [(prev["id"], cur["id"]) for prev, cur in zip(ordered, ordered[1:])
                    if cur["planned_start_min"] < prev["planned_start_min"] + prev["duration_min"] - 1e-9]
        if overlaps:
            warnings.append(CompilationIssue(
                "activities", "dependencies_not_inferred",
                "時程有重疊的活動（" + "、".join(f"{a} 與 {b}" for a, b in overlaps[:3])
                + ("…" if len(overlaps) > 3 else "") + "），不是單線流程，未自動推論前置活動；"
                "延誤只會在同場地的活動之間傳遞，需要時請以 Assumption 指定 depends_on"))
            return
        for prev, cur in zip(ordered, ordered[1:]):
            path = make_path("activities", cur["id"], "depends_on")
            if dep_res[cur["id"]].origin != "default":
                continue  # Assumption 指定的值優先
            cur["depends_on"] = [prev["id"]]
            resolutions[path] = FieldResolution(
                path, [prev["id"]], "inferred_rule", "inferred",
                sources=_dedupe(resolutions[make_path("activities", prev["id"], "planned_start_min")].sources
                                + resolutions[make_path("activities", cur["id"], "planned_start_min")].sources),
                rationale=f"單線時程：{prev['id']} 結束後才開始（編譯器推論；"
                          f"不成立時以 Assumption 把 {path} 設為 []）")

    @staticmethod
    def _infer_break_compression(activities: list[dict], resolutions: dict[str, FieldResolution]) -> None:
        """休息時段晚開始時縮短（最短一半），讓後面的活動盡量照原訂時間。

        企劃書的休息常是「緩衝」：前一段超時，工作人員會縮短休息讓下一段準時開始。
        沒有這條規則時，休息是固定長度，延誤會一路傳到最後。只用在名稱明確是休息的活動；
        文件或 Assumption 已給 min_duration_min 時不改（設成和 duration_min 相同即可關閉單一活動）。
        """
        for a in activities:
            path = make_path("activities", a["id"], "min_duration_min")
            if not BREAK_NAME.match(a["id"]) or resolutions[path].origin != "default":
                continue
            value = round(a["duration_min"] * BREAK_MIN_RATIO, 3)
            a["min_duration_min"] = value
            resolutions[path] = FieldResolution(
                path, value, "inferred_rule", "inferred",
                sources=list(resolutions[make_path("activities", a["id"], "duration_min")].sources),
                rationale=f"休息時段：前面延誤時最多縮短一半（{a['duration_min']:g} → {value:g} 分；未校準，"
                          f"編譯器推論；不壓縮時以 Assumption 把 {path} 設為 {a['duration_min']:g}）")

    @staticmethod
    def _sources(resolutions, path) -> list[EvidenceSpan]:
        r = resolutions.get(path)
        return list(r.sources) if r else []


def model_hash(model: EventSimIR) -> str:
    data = model.model_dump(mode="json")
    for a in data["activities"]:  # 沒設定可壓縮時長的模型，hash 與加入這個欄位前相同（ADR-009）
        if a.get("min_duration_min") is None:
            a.pop("min_duration_min", None)
    payload = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _canonical(value) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False)


def _dedupe(spans: list[EvidenceSpan]) -> list[EvidenceSpan]:
    return list(dict.fromkeys(spans))
