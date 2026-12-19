import json

import pandas as pd
import pytest

from research.forward_experiment import compare, execute
from research.forward_validation import decay, run, split_rows, windows
from src.daily_report import value_lines
from src.factor_health import parse_condition_profiles, profile_monthly
from src.review_triggers import factor_health_triggers


def test_original_and_expanded_lines_remain_independent():
    cfg = {"paper_ab_filtered_strategy": {"c_strategy": {"condition_profiles": [
        {"conditions": [{"column": "bucket", "operator": "in", "values": ["1", "2"]}]}]}}}
    assert parse_condition_profiles(cfg, original=True)["C"] == []
    assert parse_condition_profiles(cfg)["C"] == [[("bucket", ["1", "2"])]]
    item = dict(line=0, months_below=2, triggered=True, value=-.02, as_of="202607", samples=80)
    health = {"A": dict(item, expanded=dict(item))}
    assert [t.key for t in factor_health_triggers(health)] == ["factor_health:A", "factor_expanded:A"]
    health["A"]["triggered"] = False
    assert [t.key for t in factor_health_triggers(health)] == ["factor_expanded:A"]
    assert any("A含补位" in line for line in value_lines({"health": health}))


def test_horizon_and_expiry_are_paired():
    def sample(day, ret):
        return pd.DataFrame(dict(trade_date=["20260105"]*4, exit_date=[day]*4,
                                 C=[2, 3, 3, 0], ret=ret))
    frames = {2: sample("20260107", [.1, 1, 1, .02]), 3: sample("20260108", [-.9, .2, .3, .05])}
    early = profile_monthly(frames, "C", cutoff="20260107").iloc[0]
    assert early.n == 1 and early.edge == pytest.approx(.08)
    later = profile_monthly(frames, "C").iloc[0]
    assert later.n == 3 and later.edge == pytest.approx((.08 + .15 + .25) / 3)


def test_crossing_labels_never_enter_training():
    rows = pd.DataFrame(dict(action_date=["20221228", "20221230", "20230103", "20230331"],
                             exit_date=["20221229", "20230103", "20230104", "20230403"]))
    train, test, cut, pending = split_rows(rows, "20200101", "20230101", "20230331")
    assert (cut, pending) == (1, 1)
    assert train.index.tolist() == [0] and test.index.tolist() == [2]
    folds = list(windows("20200101", "20230415"))
    assert folds == [("20200101", "20230101", "20230331", False), ("20200401", "20230401", "20230415", True)]


def test_resample_by_month_and_reject_sparse_data():
    earlier = pd.DataFrame(dict(action_date=[f"2022{m:02}01" for m in range(1, 7)]*5, leg="A",
                                exit_date="20221201", ret=.1))
    later = earlier.assign(ret=-.1)
    assert decay(earlier, later, 55)["upper4"] == pytest.approx(-.2)
    assert decay(earlier.iloc[1:], later, 55)["status"] == "样本不足"


@pytest.fixture
def example(tmp_path):
    paths = {key: tmp_path/key for key in ("calendar", "trades", "nav", "factors", "parameters")}
    days = pd.bdate_range("20191231", "20240415").strftime("%Y%m%d")
    pd.DataFrame(dict(cal_date=days, is_open=1)).to_csv(paths["calendar"], index=False)
    pd.DataFrame(dict(day=days, nav=[1.0]*(len(days)-1)+[.82])).to_csv(paths["nav"], index=False)
    paths["parameters"].write_text("{}", encoding="utf-8")
    t = pd.DataFrame(dict(leg=list("ACML"), action_date="20230105", exit_date="20230106"))
    t.assign(ts_code=list("1234"), ret=.03, weight=.2).to_csv(paths["trades"], index=False)
    t.assign(hit=.03, control=.01, factor="同日对照").to_csv(paths["factors"], index=False)
    plan = dict(start="20200101", end="20240415", seed=7, capital=10000, dataset_as_of="20240415",
                hypothesis="稳定", model="minute", source_commit="0"*40, prior_use="使用过",
                rules_frozen=None, thresholds_frozen=None, first_validation=None, live_since=None,
                costs="归档已扣费")
    return paths, plan


def test_registration_is_reproducible_and_does_not_overwrite(example, tmp_path):
    p, spec = example
    a, b = tmp_path/"one", tmp_path/"two"
    for folder in (a, b):
        stamp = execute("register", folder, p, spec)
        assert execute("run", folder, p, spec) == execute("verify", folder, p, spec) == stamp
        with pytest.raises(FileExistsError):
            execute("run", folder, p, spec)
    assert compare(a, b) == {}
    data = pd.read_csv(a/"summary.csv")
    assert data.iloc[0].drawdown == pytest.approx(.18)
    assert data.iloc[0].multiple == pytest.approx(.82)
    assert data.iloc[0].n == 4
    with pytest.raises(ValueError, match="登记"):
        execute("verify", a, p, dict(spec, seed=2))
    (a/"folds.csv").write_text("changed", encoding="utf-8")
    with pytest.raises(ValueError, match="独立复算"):
        execute("verify", a, p, spec)
    with pytest.raises(ValueError, match="摘要"):
        compare(a, b)
    p["parameters"].write_text(json.dumps({"x": 1}), encoding="utf-8")
    with pytest.raises(ValueError, match="登记"):
        execute("verify", b, p, spec)


@pytest.mark.parametrize("fault", ["gap", "same_day", "nan", "duplicate", "future", "missing", "nav"])
def test_bad_inputs_are_refused(example, fault):
    p, spec = example
    key = "nav" if fault in ("gap", "nav") else "factors"
    data = pd.read_csv(p[key], dtype=str)
    if fault in ("gap", "missing"):
        data = data.iloc[1:]
    elif fault == "same_day":
        data["exit_date"] = data.action_date
    elif fault == "nan":
        data["control"] = "inf"
    elif fault == "duplicate":
        data = pd.concat([data, data])
    elif fault == "future":
        data["signal_date"] = data.exit_date
    else:
        data.loc[2, "nav"] = "0"
    data.to_csv(p[key], index=False)
    with pytest.raises(ValueError):
        run(p, spec)
