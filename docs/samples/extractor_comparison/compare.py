"""比較「有 extractor」與「沒有 extractor」兩種做法，輸入是同一份去識別化知識庫。

在專案根目錄執行（不呼叫 LLM）：
    PYTHONPATH=. python docs/samples/extractor_comparison/compare.py
"""
import json
import sys
from collections import Counter
from pathlib import Path

from app.compiler.compiler import Assumption, CompilationError, SimulationModelCompiler
from app.compiler.fields import make_path
from app.documents.extractors import parse_clock
from app.documents.loaders import load_bytes
from app.documents.parser import DocumentParser, EvidenceSpan, ExtractedFact
from app.knowledge.render import render_markdown
from app.knowledge.schema import KnowledgeBase

HERE = Path(__file__).resolve().parent
SAMPLE = HERE.parent / "qwen_knowledge_sample.json"


def with_extractor(kb: KnowledgeBase) -> list[ExtractedFact]:
    """目前的做法：知識庫 → Markdown → 規則抽取器 → 事實。"""
    md = render_markdown(kb, source_name="sample")
    return DocumentParser().parse_document(load_bytes(md.encode("utf-8"), "sample.md"))


def without_extractor(kb: KnowledgeBase) -> list[ExtractedFact]:
    """試作：知識庫的結構化資料直接轉成事實，不經過 Markdown 與抽取器。"""
    def span(text, pages, locator):
        return EvidenceSpan("sample", pages[0] if pages else None, text, locator)

    facts = [ExtractedFact("name", kb.title, span(kb.title, [], "title"), "confirmed")]
    origin = min(parse_clock(r.start) for r in kb.timeline if r.start)
    names = Counter(r.activity for r in kb.timeline)
    for n, r in enumerate(kb.timeline):
        aid = r.activity if names[r.activity] == 1 else f"{r.start.replace(':', '')}_{r.activity}"
        src = span(f"{r.start} {r.activity}", r.pages, f"timeline[{n}]")
        status = "unverified" if r.status == "unverified" else "inferred"
        start, end = parse_clock(r.start), parse_clock(r.end) if r.end else None
        facts.append(ExtractedFact(make_path("activities", aid, "planned_start_min"), start - origin, src, status))
        facts.append(ExtractedFact(make_path("activities", aid, "duration_min"),
                                   None if end is None else end - start, src,
                                   "missing" if end is None else status))
        if r.venue:
            facts.append(ExtractedFact(make_path("activities", aid, "resource_id"), r.venue, src, r.status))
    for n, v in enumerate(kb.venues):
        facts.append(ExtractedFact(make_path("resources", v.name, "capacity"), v.capacity,
                                   span(v.name, v.pages, f"venues[{n}]"),
                                   "missing" if v.capacity is None else v.status))
    return facts


def build(method: str, facts: list[ExtractedFact]) -> dict:
    compiler = SimulationModelCompiler()
    issues = []
    try:
        compiler.compile_with_report(facts)
    except CompilationError as exc:
        issues = exc.issues
    assumptions = [Assumption(i.field_path, 15 if i.field_path.endswith("duration_min") else 1, "示範用假設值")
                   for i in issues if i.code in ("missing", "marked_missing")]
    result = compiler.compile_with_report(facts, assumptions)
    return {
        "method": method,
        "fact_count": len(facts),
        "status_count": dict(Counter(f.status for f in facts)),
        "first_compile_issues": [{"field_path": i.field_path, "code": i.code} for i in issues],
        "assumptions": [{"field_path": a.field_path, "value": a.value, "rationale": a.rationale} for a in assumptions],
        "needs_review_count": len(result.needs_review),
        "model_hash": result.model_hash,
        "facts": [{"field_path": f.field_path, "value": f.value, "status": f.status,
                   "source": {"page": f.source.page, "text": f.source.source_text, "locator": f.source.locator}}
                  for f in facts],
        "ir": result.ir.model_dump(mode="json"),
    }


def main() -> int:
    kb = KnowledgeBase.model_validate(json.loads(SAMPLE.read_text(encoding="utf-8"))["knowledge_base"])
    for name, method, facts in (
            ("with_extractor.json", "知識庫 → Markdown → 規則抽取器 → 事實 → 編譯器", with_extractor(kb)),
            ("without_extractor.json", "知識庫 → 事實 → 編譯器（試作，尚未用於產品）", without_extractor(kb))):
        out = build(method, facts)
        (HERE / name).write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(name, out["fact_count"], out["status_count"], "缺值", len(out["first_compile_issues"]),
              "活動", len(out["ir"]["activities"]), "資源", len(out["ir"]["resources"]), out["model_hash"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
