from collections import defaultdict
from statistics import mean, pstdev

import pytest

from app.agents.population import PopulationGenerator
from app.contracts.schemas import AgentTemplate
from app.simulation.examples import demo_model


def _gen(seed=42):
    return PopulationGenerator().generate(demo_model().agents, seed)


def test_counts_roles_and_unique_ids():
    profiles = _gen()
    assert len(profiles) == 208
    assert sum(p.role == "participant" for p in profiles) == 200
    assert sum(p.role == "staff" for p in profiles) == 8
    ids = [p.agent_id for p in profiles]
    assert len(set(ids)) == len(ids)


def test_same_seed_is_reproducible():
    a = [p.model_dump() for p in _gen(7)]
    b = [p.model_dump() for p in _gen(7)]
    assert a == b


def test_different_seed_changes_traits():
    a = [p.attributes["walking_speed_mps"] for p in _gen(1)]
    b = [p.attributes["walking_speed_mps"] for p in _gen(2)]
    assert a != b


def test_adding_other_role_does_not_change_existing_agents():
    gen = PopulationGenerator()
    base = gen.generate([AgentTemplate(role="staff", count=5)], 3)
    with pytest.warns(UserWarning, match="volunteer"):
        more = gen.generate([AgentTemplate(role="staff", count=5),
                             AgentTemplate(role="volunteer", count=10)], 3)
    assert [p.model_dump() for p in base] == [p.model_dump() for p in more[:5]]


def test_zero_count_and_repeated_role():
    gen = PopulationGenerator()
    out = gen.generate([AgentTemplate(role="participant", count=0),
                        AgentTemplate(role="participant", count=3),
                        AgentTemplate(role="participant", count=2)], 0)
    assert [p.agent_id for p in out] == [f"participant_{i:04d}" for i in range(1, 6)]


def test_roles_with_same_slug_keep_unique_ids():
    out = PopulationGenerator().generate([AgentTemplate(role="Staff", count=1),
                                          AgentTemplate(role="staff", count=1)], 0)
    assert [p.agent_id for p in out] == ["staff_0001", "staff_0002"]
    assert [p.role for p in out] == ["Staff", "staff"]


def test_attribute_ranges():
    for p in _gen():
        a = p.attributes
        assert 0.6 <= a["walking_speed_mps"] <= 2.0
        assert "provenance" in a and "population_meta" in a
        if p.role == "participant":
            assert 0.05 <= a["participation_willingness"] <= 0.98
            assert -30 <= a["arrival_offset_min"] <= 30
            assert 1 <= a["patience_min"] <= 60
            assert 0 <= a["info_seeking"] <= 1
            assert sum(a["topic_preferences"].values()) == pytest.approx(1.0, abs=0.01)
        else:
            assert a["experience_level"] in {"novice", "regular", "senior"}
            assert 0.5 <= a["service_time_mean_min"] <= 10


def test_population_statistics_are_plausible():
    speeds = [p.attributes["walking_speed_mps"] for p in _gen() if p.role == "participant"]
    assert 1.2 < mean(speeds) < 1.5
    assert 0.1 < pstdev(speeds) < 0.3


def test_groups_are_consistent_and_correlated():
    profiles = [p for p in PopulationGenerator().generate(
        [AgentTemplate(role="participant", count=2000)], 11)]
    groups = defaultdict(list)
    for p in profiles:
        groups[p.attributes["group_id"]].append(p)
    for members in groups.values():
        assert all(m.attributes["group_size"] == len(members) for m in members)
        roles = [m.attributes["group_role"] for m in members]
        assert roles.count("leader") == (1 if len(members) > 1 else 0)
    # 組內抵達時間差異應遠小於全體差異
    overall = pstdev(p.attributes["arrival_offset_min"] for p in profiles)
    within = mean(pstdev(m.attributes["arrival_offset_min"] for m in ms)
                  for ms in groups.values() if len(ms) > 1)
    assert within < overall * 0.6
