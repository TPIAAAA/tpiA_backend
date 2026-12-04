import copy

import pytest

from app.agents.archetypes import (
    Archetype, ArchetypeError, ArchetypeSet, assign_goals, generate_archetypes, interest_choices, load_archetypes,
    load_or_generate,
)
from app.agents.population import PopulationGenerator
from app.agents.student_participant_policy import ParticipantPolicy
from app.contracts.schemas import AgentProfile, AgentState, AgentTemplate, Observation
from app.llm.adapter import LLMError
from app.simulation.examples import demo_model

COUNTS = {"participant": 3, "staff": 2}


def _items(prefix, n):
    extra = {"interests": ["lecture"]} if prefix == "參與" else {}
    return {"archetypes": [{"label": f"{prefix}類型{i}", "goals": [f"{prefix}目標{i}"], **extra} for i in range(n)]}


class FakeLLM:
    model = "fake"

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def generate_json(self, purpose, context, schema_name, schema=None):
        self.calls.append((purpose, context, schema_name, schema))
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return copy.deepcopy(r)


def _set():
    return generate_archetypes(FakeLLM(_items("參與", 3), _items("工作", 2)), "音樂會", COUNTS)


def test_one_call_per_role_with_schema():
    llm = FakeLLM(_items("參與", 3), _items("工作", 2))
    out = generate_archetypes(llm, "音樂會", COUNTS)
    assert [c[1]["role"] for c in llm.calls] == ["participant", "staff"]
    assert llm.calls[0][3]["properties"]["archetypes"]["minItems"] == 3
    assert {r: len(v) for r, v in out.archetypes.items()} == COUNTS
    assert out.model == "fake"


@pytest.mark.parametrize("bad", [
    _items("參與", 2),                                                  # 數量不足
    {"archetypes": [{"label": "同", "goals": ["一"], "interests": ["lecture"]}] * 3},              # 重複
    {"archetypes": [{"label": f"欢{i}", "goals": [f"目標{i}"], "interests": ["lecture"]} for i in range(3)]},  # 簡體字
    {"archetypes": [{"label": f"類{i}", "goals": [], "interests": ["lecture"]} for i in range(3)]},  # 沒有 goals
    {"wrong": []},
])
def test_retries_on_bad_content(bad):
    llm = FakeLLM(bad, _items("參與", 3))
    out = generate_archetypes(llm, "音樂會", {"participant": 3})
    assert len(out.archetypes["participant"]) == 3
    assert "previous_error" in llm.calls[1][1]


def test_gives_up_after_two_retries():
    llm = FakeLLM(*[_items("參與", 1)] * 3)
    with pytest.raises(ArchetypeError):
        generate_archetypes(llm, "音樂會", {"participant": 3})
    assert len(llm.calls) == 3


def test_connection_error_is_not_retried():
    llm = FakeLLM(LLMError("down"))
    with pytest.raises(LLMError):
        generate_archetypes(llm, "音樂會", {"participant": 3})
    assert len(llm.calls) == 1


def test_save_load_and_replay_without_llm(tmp_path):
    path = tmp_path / "a" / "set.json"
    first = load_or_generate(path, FakeLLM(_items("參與", 3), _items("工作", 2)), "音樂會", COUNTS)
    replay = load_or_generate(path, FakeLLM(), "音樂會", COUNTS)  # 沒有回應可用，呼叫就會失敗
    assert replay == first == load_archetypes(path)
    assert replay.digest == first.digest
    with pytest.raises(ArchetypeError):
        load_or_generate(path, FakeLLM(), "別的活動", COUNTS)
    with pytest.raises(ArchetypeError):
        load_or_generate(path, FakeLLM(), "音樂會", COUNTS, choices=["其他"])


def test_assign_is_reproducible_and_keeps_numeric_traits():
    s = _set()
    profiles = PopulationGenerator().generate(demo_model().agents, 42)
    before = [p.model_dump() for p in profiles]
    a = assign_goals(profiles, s, 7)
    b = assign_goals(profiles, s, 7)
    assert [x.model_dump() for x in a] == [x.model_dump() for x in b]
    assert [p.model_dump() for p in profiles] == before
    assert len(a) == 208 and all(x.goals for x in a)
    for x, p in zip(a, profiles):
        assert {k: v for k, v in x.attributes.items() if k != "archetype"} == p.attributes
        assert x.attributes["archetype"]["set_sha256"] == s.digest
        assert x.goals[0].startswith("參與" if x.role == "participant" else "工作")
    assert [x.goals for x in a] != [x.goals for x in assign_goals(profiles, s, 8)]


def test_assignment_is_stable_when_population_grows():
    s, gen = _set(), PopulationGenerator()
    small = assign_goals(gen.generate([AgentTemplate(role="staff", count=5)], 1), s, 1)
    large = assign_goals(gen.generate([AgentTemplate(role="staff", count=9)], 1), s, 1)
    assert [x.goals for x in small] == [x.goals for x in large[:5]]


def test_existing_goals_and_unknown_roles_untouched():
    ps = [AgentProfile(agent_id="p1", role="participant", goals=["原本"]),
          AgentProfile(agent_id="v1", role="volunteer")]
    assert assign_goals(ps, _set(), 1) == ps


def test_chinese_roles_get_goals():
    ps = PopulationGenerator().generate([AgentTemplate(role="參與者", count=2),
                                         AgentTemplate(role="工作人員", count=2)], 1)
    out = assign_goals(ps, _set(), 1)
    assert [x.goals[0][:2] for x in out] == ["參與", "參與", "工作", "工作"]


def test_interests_are_limited_to_choices_and_only_asked_for_participants():
    llm = FakeLLM({"archetypes": [{"label": "類", "goals": ["目標"], "interests": ["不在清單"]}]},
                  {"archetypes": [{"label": "類", "goals": ["目標"], "interests": ["社團介紹", "社團介紹"]}]},
                  {"archetypes": [{"label": "員", "goals": ["服務"]}]})
    out = generate_archetypes(llm, "迎新", {"participant": 1, "staff": 1}, choices=["社團介紹", "演講"])
    assert out.archetypes["participant"][0].interests == ["社團介紹"]
    assert len(llm.calls) == 3 and "choices" not in llm.calls[2][1]


def test_interest_choices_only_list_parallel_activities():
    assert interest_choices(demo_model()) == ["workshop_A", "workshop_B"]
    single = demo_model().model_copy(update={"activities": demo_model().activities[:2]})
    assert interest_choices(single) == ["lecture", "workshop", "social"]


def test_interests_change_participant_choices():
    profiles = PopulationGenerator().generate([AgentTemplate(role="參與者", count=200)], 1)
    policy = ParticipantPolicy.from_model(demo_model())
    done = {"completed": ["checkin", "keynote"], "started_activities": ["checkin", "keynote"],
            "finished_activities": ["checkin", "keynote"]}

    def share_b(interests):
        s = ArchetypeSet(event="e", archetypes={"participant": [
            Archetype(label="類", goals=["參加現場活動"], interests=interests)]})
        targets = [policy.decide(p, AgentState(agent_id=p.agent_id, location="keynote", beliefs=done),
                                 Observation(agent_id=p.agent_id, sim_time_min=50)).payload.get("target")
                   for p in assign_goals(profiles, s, 1)]
        chosen = [t for t in targets if t]
        return chosen.count("workshop_B") / len(chosen)

    assert 0.3 < share_b([]) < 0.7
    assert share_b(["workshop_B"]) > 0.95
