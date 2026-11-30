from statistics import mean

import pytest
from pydantic import ValidationError

from app.agents.population import PopulationGenerator
from app.agents.population_config import PRESETS, PopulationConfig
from app.contracts.schemas import AgentTemplate

PARTICIPANTS = [AgentTemplate(role="participant", count=3000)]


def _attr(profiles, name):
    return [p.attributes[name] for p in profiles]


@pytest.mark.parametrize("name", sorted(PRESETS))
def test_presets_are_valid_and_generate(name):
    out = PopulationGenerator(config=name).generate(
        [AgentTemplate(role="participant", count=20), AgentTemplate(role="staff", count=4)], 1)
    assert len(out) == 24
    assert out[0].attributes["population_meta"]["config"] == name


def test_presets_produce_different_populations():
    conf = PopulationGenerator(config="conference").generate(PARTICIPANTS, 7)
    fam = PopulationGenerator(config="family").generate(PARTICIPANTS, 7)
    senior = PopulationGenerator(config="senior").generate(PARTICIPANTS, 7)
    assert mean(_attr(fam, "walking_speed_mps")) < mean(_attr(conf, "walking_speed_mps")) - 0.15
    assert mean(_attr(senior, "walking_speed_mps")) < mean(_attr(conf, "walking_speed_mps")) - 0.3
    assert mean(_attr(fam, "group_size")) > mean(_attr(conf, "group_size"))
    assert mean(_attr(senior, "arrival_offset_min")) < mean(_attr(conf, "arrival_offset_min")) - 5


def test_same_config_and_seed_reproducible():
    a = PopulationGenerator(config="family").generate(PARTICIPANTS[:1], 3)
    b = PopulationGenerator(config=PopulationConfig.preset("family")).generate(PARTICIPANTS[:1], 3)
    assert [p.model_dump() for p in a] == [p.model_dump() for p in b]


def test_overrides_change_values_and_provenance():
    base = PopulationConfig.preset("conference")
    cfg = base.with_overrides(
        {"roles": {"participant": {"attributes": {"walking_speed_mps": {"mean": 1.0}}}}},
        name="slow_crowd")
    out = PopulationGenerator(config=cfg).generate(PARTICIPANTS, 2)
    assert abs(mean(_attr(out, "walking_speed_mps")) - 1.0) < 0.03
    prov = out[0].attributes["provenance"]["walking_speed_mps"]
    assert prov["params"]["mean"] == 1.0 and prov["params"]["sd"] == 0.20
    meta = out[0].attributes["population_meta"]
    assert meta["config"] == "slow_crowd" and meta["config_fingerprint"] != base.fingerprint()
    # 原本的 preset 不受影響
    assert PopulationConfig.preset("conference").roles["participant"].attributes[
        "walking_speed_mps"].mean == 1.34


def test_weight_tables_are_replaced_not_merged():
    cfg = PopulationConfig.preset("conference").with_overrides({"group_size_weights": {2: 1.0}})
    assert cfg.group_size_weights == {2: 1.0}
    out = PopulationGenerator(config=cfg).generate([AgentTemplate(role="participant", count=10)], 0)
    assert set(_attr(out, "group_size")) == {2}


def test_json_file_roundtrip(tmp_path):
    path = tmp_path / "event.json"
    PopulationConfig.preset("senior").to_file(path)
    from_file = PopulationGenerator(config=str(path)).generate(PARTICIPANTS[:1], 5)
    from_preset = PopulationGenerator(config="senior").generate(PARTICIPANTS[:1], 5)
    assert [p.model_dump() for p in from_file] == [p.model_dump() for p in from_preset]


def test_custom_role_from_config():
    cfg = PopulationConfig.preset("conference").with_overrides({
        "roles": {"speaker": {"attributes": {
            "walking_speed_mps": {"dist": "normal", "mean": 1.3, "sd": 0.1, "clip": [0.6, 2.0]},
            "talk_overrun_min": {"dist": "lognormal", "median": 3.0, "sigma": 0.6, "round": 1},
        }}},
        "role_aliases": {"講者": "speaker"},
    })
    out = PopulationGenerator(config=cfg, strict_roles=True).generate(
        [AgentTemplate(role="講者", count=2)], 0)
    assert [p.agent_id for p in out] == ["speaker_0001", "speaker_0002"]
    assert "talk_overrun_min" in out[0].attributes
    assert out[0].attributes["population_meta"]["role_kind"] == "speaker"


def test_source_and_calibrated_flow_into_provenance():
    cfg = PopulationConfig.preset("conference").with_overrides(
        {"calibrated": True, "source": "2026 校園活動實測"})
    out = PopulationGenerator(config=cfg).generate([AgentTemplate(role="staff", count=1)], 0)
    prov = out[0].attributes["provenance"]["walking_speed_mps"]
    assert prov["calibrated"] is True and prov["source"] == "2026 校園活動實測"


def test_topics_parameter_still_overrides_config():
    out = PopulationGenerator(topics=("rock", "pop")).generate(
        [AgentTemplate(role="participant", count=1)], 0)
    assert set(out[0].attributes["topic_preferences"]) == {"rock", "pop"}


@pytest.mark.parametrize("overrides,match", [
    ({"roles": {"participant": {"attributes": {"walking_speed_mps": {"sd": None}}}}}, "sd"),
    ({"group_member_corr": {"info_seeking": 0.5}}, "beta"),
    ({"role_aliases": {"講者": "speaker"}}, "speaker"),
    ({"group_member_corr": {"walking_speed_mps": 1.5}}, "0~1"),
    ({"group_size_weights": {0: 1.0}}, "人數"),
    ({"roles": {"staff": {"attributes": {"experience_level": None}}}}, "median_by"),
])
def test_invalid_config_rejected(overrides, match):
    with pytest.raises(ValidationError, match=match):
        PopulationConfig.preset("conference").with_overrides(overrides)


def test_unknown_preset_or_missing_file():
    with pytest.raises(ValueError):
        PopulationConfig.preset("concert")
    with pytest.raises(FileNotFoundError):
        PopulationGenerator(config="no_such_file.json")
