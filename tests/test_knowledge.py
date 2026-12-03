import re
from datetime import date

import pytest

from app.compiler.compiler import Assumption, CompilationError, SimulationModelCompiler
from app.documents.loaders import load_bytes
from app.documents.parser import DocumentParser
from app.knowledge.generator import (ScheduleError, document_lines, generate_knowledge_base,
                                     is_multi_day_grid, person_names, timeline_blocks)
from app.knowledge.render import render_markdown
from app.knowledge.schema import TEMPLATE_LABELS
from app.llm.adapter import LLMError
from app.simulation.engine import WorldEngine

PLAN = "\n".join([
    "科學營 2026/03/07",
    "08:00-08:25   報到   中廊",
    "08:25-08:45   始業式   崙暉樓",
    "10:10-10:20   休息",
    "11:00-11:10   休息",
    "16:15   歸賦   全體工作人員",
])


TIMELINE = {
    "08:00": ("報到", ["中廊"], None), "08:25": ("始業式", ["崙暉樓"], None),
    "10:10": ("休息", [], None), "11:00": ("休息", [], None), "16:15": ("歸賦", [], "全體工作人員"),
}
ITEMS = {
    "活動名稱": ("科學營", "科學營 2026/03/07", False),
    "活動日期，寫成 YYYY-MM-DD": ("2026-03-07", "2026/03/07", False),
    "活動宗旨或目標": ("讓學生愛上科學", "讓學生愛上科學", False),  # 原文沒有 → unverified
}


class FakeLLM:
    """依 schema 名稱回答；可用 rows／items 覆寫。"""

    def __init__(self, timeline=None, items=None, risks=(), fallback=(), roles=()):
        self.timeline = TIMELINE if timeline is None else timeline
        self.items = ITEMS if items is None else items
        self.risks, self.fallback, self.roles = list(risks), list(fallback), list(roles)
        self.requests = []

    def generate_json(self, purpose, context, schema_name, schema=None):
        self.requests.append((purpose, context, schema_name, schema))
        if schema_name == "plan2sim_timeline":
            rows = []
            for r in context["untrusted_document"]["rows"]:
                activity, venues, responsible = self.timeline[r["lines"][0][:5]]
                rows.append({"ref": r["ref"], "activity": activity, "venues": venues, "responsible": responsible})
            return {"rows": rows}
        if schema_name == "plan2sim_timeline_fallback":
            return {"rows": self.fallback}
        if schema_name == "plan2sim_risks":
            return {"risks": self.risks}
        if schema_name == "plan2sim_roles":
            return {"roles": [{"inferred": False, "note": None, **r} for r in self.roles]}
        if schema_name == "plan2sim_scenario":
            return {k: "假設" for k in schema["properties"]}
        out = {}
        for key, hint in re.findall(r"(f\d+)：(.+)", context["instructions"]):
            value, quote, inferred = self.items.get(hint, (None, None, False))
            out[key] = {"found": value is not None, "value": value, "quote": quote, "inferred": inferred,
                        "note": "8 小隊 × 4 人" if inferred else None}
        return out


def _generate(plan=PLAN, allow_incomplete=False, **kw):
    doc = load_bytes(plan.encode(), "camp.txt")
    llm = FakeLLM(**kw)
    return doc, llm, generate_knowledge_base(doc, llm, allow_incomplete)


def _label(items, label):
    return next(i for i in items if i.label == label)


def test_unverifiable_quotes_are_flagged_not_trusted():
    _, llm, result = _generate()
    assert _label(result.kb.overview, "Event Objectives").status == "unverified"
    assert _label(result.kb.overview, "Event Date").status == "confirmed"
    assert len(result.downgraded) == 1
    assert all("不可捏造" in c[1]["instructions"] and "untrusted_document" in c[1] and c[3] for c in llm.requests)


def test_times_come_from_rules_not_the_model():
    _, _, result = _generate()
    assert [(r.start, r.end) for r in result.kb.timeline] == [
        ("08:00", "08:25"), ("08:25", "08:45"), ("10:10", "10:20"), ("11:00", "11:10"), ("16:15", None)]
    assert [d.description for d in result.kb.data_issues] == ["16:15 歸賦 沒有結束時間"]
    assert result.kb.required_data[0].item == "16:15 歸賦 的結束時間"


@pytest.mark.parametrize("line,expected", [
    ("1. 09:00-09:20 報到", ("09:00", "09:20")),
    ("開始 | 結束 | 活動\n09:00 | 09:20 | 報到", ("09:00", "09:20")),
    ("下午1:30～2:00 休息", ("13:30", "14:00")),
    ("9：00 至 10：00 演講", ("09:00", "10:00")),
    ("活動時間：08:00-17:00", None),
    ("【隊輔】12:40督促", None),
    ("2026/03/07 08:00", None),
])
def test_timeline_row_detection(line, expected):
    blocks = timeline_blocks(document_lines(load_bytes(f"標題\n{line}\n".encode(), "x.txt")))
    assert [(b.start, b.end) for b in blocks] == ([expected] if expected else [])


def test_invented_activity_and_venue_are_not_confirmed():
    timeline = {**TIMELINE, "08:00": ("開幕舞會", ["體育館"], None)}
    _, _, result = _generate(timeline=timeline)
    row = result.kb.timeline[0]
    assert row.status == "unverified" and row.venue is None and row.start == "08:00"
    assert any("體育館" in d for d in result.downgraded)


def test_person_names_are_not_written():
    plan = PLAN + "\n主持人：王小明、李大華\n"
    plan = plan.replace("報到   中廊", "報到   中廊   王小明")
    timeline = {**TIMELINE, "08:00": ("報到", ["中廊", "王小明"], "王小明")}
    items = {**ITEMS, "負責報到的組別": ("王小明", "報到   中廊   王小明", False)}
    _, _, result = _generate(plan, timeline=timeline, items=items)
    assert result.kb.timeline[0].venue == "中廊" and result.kb.timeline[0].responsible is None
    assert "王小明" not in render_markdown(result.kb, source_name="x")


def test_item_checks_numbers_keywords_and_inference():
    plan = PLAN + "\n總金額:66750\n8小組(每組4人)\n"
    items = {"總預算或總金額": ("99999", "總金額:66750", False),      # 數字不符
             "投影機": ("中廊", "報到   中廊", False),                # 引文沒有投影
             "預計參加人數（不是工作人員）": ("32", "8小組(每組4人)", True)}
    _, _, result = _generate(plan, items=items)
    assert _label(result.kb.budget, "Total Budget").status == "unverified"
    assert _label(result.kb.equipment, "Projectors").status in ("unverified", "missing")
    assert _label(result.kb.overview, "Expected Participants").status == "inferred"


def test_known_venue_is_added_when_model_misses_it():
    plan = PLAN + "\n17:00-17:10   合照   崙暉樓\n"
    _, _, result = _generate(plan, timeline={**TIMELINE, "17:00": ("合照", [], None)})
    assert result.kb.timeline[-1].venue == "崙暉樓"


def test_fallback_only_accepts_times_present_in_the_document():
    plan = "讀書會\n我們在早上 9:00 開始討論\n"
    rows = [{"line": "我們在早上 9:00 開始討論", "start_text": "9:00", "end_text": "10:00",
             "activity": "討論", "venues": []},
            {"line": "我們在早上 9:00 開始討論", "start_text": "11:00", "end_text": None,
             "activity": "捏造", "venues": []}]
    _, _, result = _generate(plan, True, fallback=rows)
    assert [(r.start, r.end, r.activity) for r in result.kb.timeline] == [("09:00", None, "討論")]


def test_document_without_schedule_is_reported():
    _, _, result = _generate("只有標題\n沒有時程\n", True)
    assert result.kb.timeline == []
    assert "找不到任何帶有時間的活動" in result.kb.data_issues[0].description


def test_markdown_has_every_template_section_and_label():
    _, _, result = _generate(PLAN + "\n雨備：改到室內\n8小組(每組4人)\n", items={
        **ITEMS, "預計參加人數（不是工作人員）": ("32", "8小組(每組4人)", True)})
    md = render_markdown(result.kb, source_name="camp.txt", today=date(2026, 11, 14))
    for n, heading in enumerate(["Event Overview", "Event Timeline", "Resource Allocation", "Event Constraints",
                                 "Participant Profiles", "Simulation Scenarios", "Event Dependencies",
                                 "Risk Assessment", "Contingency Plans", "AI Simulation Instructions"], start=1):
        assert f"# {n}. {heading}" in md
    for labels in TEMPLATE_LABELS.values():
        for label in labels:
            assert f"**{label}**" in md
    assert "## Scenario 01: Event Delay" in md and "## Scenario 03: Rain" in md
    assert "status: draft" in md and "last_updated: 2026-11-14" in md
    assert "- **Event Objectives**：讓學生愛上科學 [待查證]" in md
    assert "- **Expected Participants**：32 [推算：8 小隊 × 4 人]" in md
    assert "- **Maximum Capacity**：[待補]" in md
    assert "Do not invent missing information." in md


def test_rendered_markdown_compiles_without_llm(tmp_path):
    _, _, result = _generate()
    md_path = tmp_path / "camp.knowledge.md"
    md_path.write_text(render_markdown(result.kb, source_name="camp.txt"), encoding="utf-8")
    facts = DocumentParser().parse(str(md_path))

    with pytest.raises(CompilationError) as exc:
        SimulationModelCompiler().compile(facts)
    missing = {i.field_path for i in exc.value.issues}
    assert missing == {"activities.歸賦.duration_min", "resources.中廊.capacity", "resources.崙暉樓.capacity"}

    result = SimulationModelCompiler().compile_with_report(facts, [
        Assumption("activities.歸賦.duration_min", 15, "test"),
        Assumption("resources.中廊.capacity", 1, "test"),
        Assumption("resources.崙暉樓.capacity", 1, "test"),
    ])
    ir = result.ir
    assert ir.name == "科學營"
    assert [a.id for a in ir.activities] == ["報到", "始業式", "1010_休息", "1100_休息", "歸賦"]
    assert ir.activities[1].planned_start_min == 25 and ir.activities[1].duration_min == 20
    assert ir.activities[1].resource_id == "崙暉樓"
    assert WorldEngine().run(ir).completed_activities == 5


GRID = "\n".join([
    "營隊流程表", "時間   8/10   8/11   8/12   8/13", "(一)   (二)   (三)   (四)",
    "0720-0   早餐", "800", "0800-0 集合   晨間活動   溯溪", "830   上車", "0920-1000   英語教學", "1110-11   依進度", "50", "23:00   睡 覺"])


def _lines(text):
    return document_lines(load_bytes(text.encode(), "x.txt"))


def test_times_without_colon_and_split_lines():
    assert [(b.start, b.end) for b in timeline_blocks(_lines(GRID))] == [
        ("07:20", "08:00"), ("08:00", "08:30"), ("09:20", "10:00"), ("11:10", "11:50"), ("23:00", None)]
    assert timeline_blocks(_lines("沿革\n2010-2015 第一階段\n")) == []  # 單獨一列可能是年份


def test_multi_day_grid_is_rejected_before_calling_the_model():
    llm = FakeLLM()
    with pytest.raises(ScheduleError, match="矩陣"):
        generate_knowledge_base(load_bytes(GRID.encode(), "x.txt"), llm)
    assert llm.requests == []
    assert not is_multi_day_grid(_lines(PLAN))


def test_grid_with_allow_incomplete_leaves_timeline_empty():
    _, _, result = _generate(GRID, True)
    assert result.kb.timeline == [] and "矩陣" in result.kb.data_issues[0].description


def test_too_few_rows_is_an_error_after_trying_fallback():
    doc, llm = load_bytes("標題\n23:00 睡覺\n".encode(), "x.txt"), FakeLLM()
    with pytest.raises(ScheduleError, match="只找到"):
        generate_knowledge_base(doc, llm)
    assert [r[2] for r in llm.requests][0] == "plan2sim_timeline_fallback"


def test_equipment_lists_are_not_names():
    names = person_names(_lines("1. 簽到   簽到表、投影設備、筆電\n植有椪柑、咖啡、麻竹\n器材組：投影機、相機\n"
                                "主持人：王小明、李大華\n姓名：陳美麗\n"))
    assert names == {"王小明", "李大華", "陳美麗"}


def test_roc_year_is_converted_by_rule():
    plan = PLAN + "\n時間：115年08月10日至115年08月16日\n"
    _, _, result = _generate(plan, items={"活動日期，寫成 YYYY-MM-DD": (
        "2015-08-10", "時間：115年08月10日至115年08月16日", False)})
    date_item = _label(result.kb.overview, "Event Date")
    assert date_item.value == "2026-08-10～2026-08-16" and date_item.status == "inferred"


def test_null_text_is_treated_as_missing():
    _, _, result = _generate(items={**ITEMS, "活動地點": ("null", "科學營", False)})
    assert _label(result.kb.overview, "Event Location").status == "missing"


def test_invalid_llm_output_raises():
    class Bad:
        def generate_json(self, *a, **k):
            return {"rows": "oops"}
    with pytest.raises(LLMError, match="schema"):
        generate_knowledge_base(load_bytes(PLAN.encode(), "camp.txt"), Bad())


def test_unverified_timeline_row_stays_unverified_after_render_and_reparse(tmp_path):
    _, _, result = _generate(timeline={**TIMELINE, "08:25": ("捏造的典禮", ["崙暉樓"], None)})
    assert next(r for r in result.kb.timeline if r.start == "08:25").status == "unverified"
    md_path = tmp_path / "camp.knowledge.md"
    md_path.write_text(render_markdown(result.kb, source_name="camp.txt"), encoding="utf-8")
    facts = {f.field_path: f.status for f in DocumentParser().parse(str(md_path))}
    assert facts["activities.捏造的典禮.duration_min"] == "unverified"
    assert facts["activities.捏造的典禮.resource_id"] == "unverified"
    assert facts["activities.報到.resource_id"] == "confirmed"
    assert facts["name"] == "confirmed"


# ======================================================== 角色人數 → agents
CAMP = PLAN + "\n學員：8小組(每組4人)\n隊輔共 16 人\n工作人員 7 人\n講師 2 位\n"
CAMP_ROLES = [
    {"role": "學員", "kind": "participant", "count": 32, "quote": "8小組(每組4人)", "inferred": True,
     "note": "8 小組 × 4 人"},
    {"role": "隊輔", "kind": "staff", "count": 16, "quote": "隊輔共 16 人"},
    {"role": "工作人員", "kind": "staff", "count": 7, "quote": "工作人員 7 人"},
    {"role": "講師", "kind": "speaker", "count": 2, "quote": "講師 2 位"},
]
CAMP_ASSUMPTIONS = [Assumption("activities.歸賦.duration_min", 15, "test"),
                    Assumption("resources.中廊.capacity", 1, "test"),
                    Assumption("resources.崙暉樓.capacity", 1, "test")]


def _compile_markdown(tmp_path, kb, assumptions=CAMP_ASSUMPTIONS):
    md_path = tmp_path / "camp.knowledge.md"
    md = render_markdown(kb, source_name="camp.txt")
    md_path.write_text(md, encoding="utf-8")
    return md, SimulationModelCompiler().compile_with_report(DocumentParser().parse(str(md_path)), assumptions)


def test_roles_are_checked_against_the_document():
    roles = CAMP_ROLES + [{"role": "家長", "kind": "participant", "count": 50, "quote": "家長 50 人"},  # 原文沒有
                          {"role": "王小明", "kind": "staff", "count": 1, "quote": "隊輔共 16 人"}]
    _, llm, result = _generate(CAMP + "主持人：王小明、李大華\n", roles=roles)
    by_role = {r.role: r for r in result.kb.roles}
    assert by_role["學員"].status == "inferred" and by_role["學員"].note == "8 小組 × 4 人"
    assert by_role["隊輔"].status == "confirmed" and by_role["隊輔"].pages == []
    assert by_role["家長"].status == "unverified" and "王小明" not in by_role
    assert any(r[2] == "plan2sim_roles" and "不可捏造" in r[1]["instructions"] for r in llm.requests)


def test_role_count_not_in_quote_is_unverified():
    _, _, result = _generate(CAMP, roles=[{"role": "隊輔", "kind": "staff", "count": 20, "quote": "隊輔共 16 人"}])
    assert result.kb.roles[0].status == "unverified" and result.kb.roles[0].note == "人數不在引文中"


def test_conflicting_counts_for_one_role_are_reported():
    plan = CAMP + "隊輔(8*2)\n隊輔名單共 25 人\n"
    _, _, result = _generate(plan, roles=[{"role": "隊輔", "kind": "staff", "count": 16, "quote": "隊輔共 16 人"},
                                          {"role": "隊輔", "kind": "staff", "count": 25, "quote": "隊輔名單共 25 人"}])
    assert result.kb.roles[0].status == "unverified"
    assert any("隊輔 人數不一致：16、25" == d.description for d in result.kb.data_issues)


def test_roles_render_as_an_agents_table_and_compile_to_agents(tmp_path):
    _, _, result = _generate(CAMP, roles=CAMP_ROLES)
    md, compiled = _compile_markdown(tmp_path, result.kb)
    assert "| participant | 32 | 學員 32 | [推算：8 小組 × 4 人] |" in md
    assert "| staff | 23 | 隊輔 16、工作人員 7 | [推算：隊輔 16 + 工作人員 7] |" in md
    assert "| speaker | 2 | 講師 2 | [文件] |" in md
    agents = {a.role: a.count for a in compiled.ir.agents}
    assert agents == {"participant": 32, "staff": 23, "speaker": 2}
    review = {r.field_path for r in compiled.needs_review}
    assert {"agents.participant.count", "agents.staff.count"} <= review
    assert "agents.speaker.count" not in review
    assert not any(d.item.startswith("預計參加人數") for d in result.kb.required_data)


def test_compiled_agents_run_in_the_agent_world(tmp_path):
    from app.agents.runtime import AgentRuntime
    from app.simulation.agent_world import AgentWorld

    _, _, result = _generate(CAMP, roles=CAMP_ROLES)
    ir = _compile_markdown(tmp_path, result.kb)[1].ir
    r = AgentWorld(ir, AgentRuntime(ir, config="camp", seed=1)).run(seed=1)
    kinds = {k.split("_")[0] for k in r.states}
    assert len(r.states) == 57 and kinds == {"participant", "staff", "speaker"}
    assert r.rejected == {} and r.completed["始業式"] > 0


def test_unverified_role_blocks_compilation_until_reviewed(tmp_path):
    _, _, result = _generate(CAMP, roles=[{"role": "隊輔", "kind": "staff", "count": 20, "quote": "隊輔共 16 人"}])
    with pytest.raises(CompilationError) as exc:
        _compile_markdown(tmp_path, result.kb)
    assert {(i.field_path, i.code) for i in exc.value.issues} == {("agents.staff.count", "unverified")}


def test_fallback_uses_checked_headcount_items():
    plan = CAMP + "預計參加 120 人\n"
    items = {**ITEMS, "預計參加人數（不是工作人員）": ("120", "預計參加 120 人", False),
             "工作人員總數": ("7", "工作人員 7 人", False)}
    _, _, result = _generate(plan, items=items)
    assert [(r.kind, r.role, r.count, r.status) for r in result.kb.roles] == [
        ("participant", "參與者", 120, "confirmed"), ("staff", "工作人員", 7, "confirmed")]
    # LLM 已列出同類型時，不再用總數補（避免重複計算），但會檢查總數是否一致
    _, _, result = _generate(plan, items=items, roles=CAMP_ROLES[1:2])
    assert [(r.kind, r.count) for r in result.kb.roles] == [("staff", 16), ("participant", 120)]
    assert any("工作人員總數 7 與各角色人數加總 16 不一致" in d.description for d in result.kb.data_issues)


def test_no_roles_leaves_a_fill_in_note_and_compiles_without_agents(tmp_path):
    _, _, result = _generate()
    md, compiled = _compile_markdown(tmp_path, result.kb)
    assert result.kb.roles == [] and "## Agents" in md and "文件沒有寫出角色人數" in md
    assert compiled.ir.agents == []
    assert [d.item for d in result.kb.required_data if "人數" in d.item] == ["預計參加人數", "工作人員人數（各角色）"]
