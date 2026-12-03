from collections import Counter, defaultdict
from statistics import mean

import pytest
from pydantic import ValidationError

from app.agents.population import PopulationGenerator
from app.agents.population_config import PopulationConfig
from app.contracts.schemas import AgentTemplate


def _gen(config, n=6000, role="participant", seed=4):
    return PopulationGenerator(config=config).generate([AgentTemplate(role=role, count=n)], seed)


def _by_segment(profiles):
    out = defaultdict(list)
    for p in profiles:
        out[p.attributes["segment"]].append(p)
    return out


def test_person_share_matches_segment_weights():
    ps = _gen("campus_open_day")
    share = {k: len(v) / len(ps) for k, v in _by_segment(ps).items()}
    assert share == pytest.approx({"student": 0.6, "accompanying_children": 0.3,
                                   "mobility_assistance": 0.1}, abs=0.03)


def test_segments_have_their_own_traits():
    seg = _by_segment(_gen("campus_open_day"))
    speed = {k: mean(p.attributes["walking_speed_mps"] for p in v) for k, v in seg.items()}
    groups = {k: mean(p.attributes["group_size"] for p in v) for k, v in seg.items()}
    assert speed["mobility_assistance"] < speed["accompanying_children"] < speed["student"]
    assert groups["accompanying_children"] > groups["student"]


def test_segment_matches_standalone_preset():
    """混合情境裡的族群參數要和單一族群 preset 一致。"""
    seg = PopulationConfig.preset("campus_open_day").roles["participant"].attributes_for("accompanying_children")
    fam = PopulationConfig.preset("accompanying_children").roles["participant"].attributes
    assert {k: v.model_dump() for k, v in seg.items()} == {k: v.model_dump() for k, v in fam.items()}


def test_groups_are_homogeneous():
    groups = defaultdict(set)
    for p in _gen("campus_open_day", n=2000):
        groups[p.attributes["group_id"]].add(p.attributes["segment"])
    assert all(len(s) == 1 for s in groups.values())


def test_segment_provenance_reflects_segment_params():
    seg = _by_segment(_gen("campus_open_day", n=500))
    senior = seg["mobility_assistance"][0].attributes["provenance"]
    student = seg["student"][0].attributes["provenance"]
    assert senior["walking_speed_mps"]["params"]["mean"] == 0.80
    assert student["walking_speed_mps"]["params"]["mean"] == 1.34
    assert senior["segment"]["value"] == "mobility_assistance"
    assert senior["segment"]["params"]["assigned_by"] == "group"


def test_reproducible_with_segments():
    a = [p.model_dump() for p in _gen("campus_open_day", n=200, seed=8)]
    b = [p.model_dump() for p in _gen("campus_open_day", n=200, seed=8)]
    assert a == b


def test_no_segment_attribute_without_segments():
    assert all("segment" not in p.attributes for p in _gen("conference", n=50))


def test_individual_segments_for_staff():
    cfg = PopulationConfig.preset("conference").with_overrides({"roles": {"staff": {"segments": {
        "professional": {"weight": 0.5},
        "volunteer": {"weight": 0.5, "attributes": {
            "experience_level": {"weights": {"novice": 0.8, "regular": 0.2, "senior": 0.0}}}},
    }}}})
    ps = _gen(cfg, n=2000, role="staff")
    seg = _by_segment(ps)
    assert len(seg["volunteer"]) / len(ps) == pytest.approx(0.5, abs=0.04)
    novice = {k: mean(p.attributes["experience_level"] == "novice" for p in v) for k, v in seg.items()}
    assert novice["volunteer"] > novice["professional"] + 0.3
    assert ps[0].attributes["provenance"]["segment"]["params"]["assigned_by"] == "individual"
    # 分隊不受分層影響
    assert ps[0].attributes["team_role"] == "lead" and ps[1].attributes["team_role"] == "member"


def test_segment_can_add_and_remove_attributes():
    cfg = PopulationConfig.preset("conference").with_overrides({"roles": {"participant": {"segments": {
        "vip": {"weight": 0.5, "attributes": {
            "info_seeking": None,
            "escort_needed": {"dist": "beta", "a": 8.0, "b": 2.0},
        }},
        "general": {"weight": 0.5},
    }}}})
    seg = _by_segment(_gen(cfg, n=400))
    vip, general = seg["vip"][0].attributes, seg["general"][0].attributes
    assert "escort_needed" in vip and "info_seeking" not in vip
    assert "info_seeking" in general and "escort_needed" not in general


@pytest.mark.parametrize("segments,match", [
    ({}, "segments"),
    ({"a": {"weight": 0}}, "weight"),
    ({"a": {"weight": 1, "attributes": {"walking_speed_mps": {"sd": None}}}}, "sd"),
    ({"a": {"weight": 1, "group_size_weights": {0: 1.0}}}, "人數"),
    # 對有組內相關的特徵換成 beta 分布
    ({"a": {"weight": 1, "attributes": {"walking_speed_mps": {"dist": "beta", "a": 2, "b": 2}}}},
     "組內相關"),
])
def test_invalid_segments_rejected(segments, match):
    with pytest.raises(ValidationError, match=match):
        PopulationConfig.preset("conference").with_overrides(
            {"roles": {"participant": {"segments": segments}}})
