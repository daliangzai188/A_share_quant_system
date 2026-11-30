from __future__ import annotations

import pandas as pd
import pytest
import requests

from scripts import strategy_l_eastmoney as eastmoney
from src.strategy_l import canonical_board, seat_metrics

_DAY = "20261130"
_ISO_DAY = "2026-11-30"
_REASON = "日振幅值达到15%的前5只证券"
_THREE_DAY_REASON = "连续三个交易日内，涨幅偏离值累计达到20%的证券"


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


def _board(report_id, code, reason=_REASON):
    return {"TRADE_ID": report_id, "SECUCODE": code, "TRADE_DATE": _ISO_DAY + " 00:00:00", "EXPLANATION": reason,
            "SECURITY_NAME_ABBR": "标的" + code, "ACCUM_AMOUNT": 1_000_000,
            "BILLBOARD_BUY_AMT": 115, "BILLBOARD_SELL_AMT": 27, "BILLBOARD_DEAL_AMT": 142,
            "BUY_SEAT_NEW": "13***", "SELL_SEAT_NEW": "13***"}


def _seat(board, department, name, buy, sell):
    return {"TRADE_ID": str(board["TRADE_ID"]), "SECUCODE": board["SECUCODE"], "TRADE_DATE": board["TRADE_DATE"],
            "EXPLANATION": board["EXPLANATION"], "OPERATEDEPT_CODE": department, "OPERATEDEPT_NAME": name,
            "BUY": buy, "SELL": sell}


@pytest.fixture
def service(monkeypatch):
    boards = [_board(11, "600000.SH"), _board(12, "000001.SZ"), _board(13, "920300.BJ")]
    buyers, sellers = [], []
    for board in boards:
        shared = _seat(board, "0", "机构专用", 70, 7)
        buyers.extend([shared, _seat(board, "110", "买方营业部", 40, None)])
        sellers.extend([shared.copy(), _seat(board, "112", "卖方营业部", 5, 20)])
    sheets = {eastmoney._BOARD_REPORT: boards, eastmoney._BUY_REPORT: buyers, eastmoney._SELL_REPORT: sellers}
    alterations = {}
    calls = []
    monkeypatch.setattr(eastmoney, "_PAGE_SIZE", 2)

    def get(url, *, params, headers, timeout):
        assert url == "https://datacenter-web.eastmoney.com/api/data/v1/get"
        assert params["filter"] == f"(TRADE_DATE='{_ISO_DAY}')"
        assert headers["Referer"] == "https://data.eastmoney.com/"
        assert 0 < timeout[0] <= 3 and 0 < timeout[1] <= 8
        kind, page, page_size = params["reportName"], params["pageNumber"], params["pageSize"]
        calls.append((kind, page))
        rows = sheets[kind]
        payload = {"success": True, "result": {"count": len(rows), "pages": (len(rows) + 1) // 2,
                                                  "data": rows[(page - 1) * page_size:page * page_size]}}
        if (kind, page) in alterations:
            payload = alterations[(kind, page)](payload)
        return FakeResponse(payload)

    monkeypatch.setattr(eastmoney.requests, "get", get)
    return sheets, calls, alterations


def test_fetch_lhb_validates_all_pages_and_keeps_cross_side_overlap(service):
    _, calls, _ = service
    board, seats = eastmoney.fetch_lhb(_DAY)
    assert calls == ([(eastmoney._BOARD_REPORT, p) for p in (1, 2)]
                     + [(eastmoney._BUY_REPORT, p) for p in (1, 2, 3)]
                     + [(eastmoney._SELL_REPORT, p) for p in (1, 2, 3)])
    assert board["ts_code"].tolist() == ["600000.SH", "000001.SZ", "920300.BJ"]
    assert set(board["trade_date"]) == {_DAY} and set(seats["trade_date"]) == {_DAY}
    assert set(seats["side"]) == {"0", "1"}
    assert len(seats) == 12
    assert board["net_amount"].tolist() == [88.0, 88.0, 88.0]
    assert pd.isna(seats.loc[seats["exalter"].eq("买方营业部"), "sell"]).all()
    assert seat_metrics(seats)["named_sell"].tolist() == [1.0, 1.0, 1.0]


def test_accepts_single_day_precedence_and_ignores_non_strategy_orphan(service):
    sheets, _, _ = service
    three_day = _board(14, "600000.SH", _THREE_DAY_REASON)
    _, first, last = sheets[eastmoney._BOARD_REPORT]
    sheets[eastmoney._BOARD_REPORT][:] = [three_day, *sheets[eastmoney._BOARD_REPORT]]
    orphan = _board(15, "688038.SH", "连续10个交易日内收盘价格跌幅偏离值累计达到-50%的证券")
    sheets[eastmoney._SELL_REPORT].append(_seat(orphan, "402", "营业部甲", 0, 5))
    board, seats = eastmoney.fetch_lhb(_DAY)
    assert set(board["ts_code"]) == {"600000.SH", first["SECUCODE"], last["SECUCODE"]}
    assert canonical_board(board).set_index("ts_code").at["600000.SH", "reason"] == _REASON
    assert "688038.SH" not in set(seats["ts_code"])


def test_rejects_early_partial_seats_when_both_sides_still_have_records(service):
    sheets, _, _ = service
    # 沪市买榜尚缺一条独立买席。卖榜还在、买榜也有一条，因此仅检查买卖表非空会误判。
    sheets[eastmoney._BUY_REPORT].pop(1)
    sheets[eastmoney._BOARD_REPORT][0]["BUY_SEAT_NEW"] = "1****"
    with pytest.raises(eastmoney.EastmoneyLhbError, match="席位金额与公告汇总不符"):
        eastmoney.fetch_lhb(_DAY)


def test_rejects_missing_reported_buy_seat_even_when_other_side_keeps_its_amount(service):
    sheets, _, _ = service
    sheets[eastmoney._BUY_REPORT].pop(0)
    with pytest.raises(eastmoney.EastmoneyLhbError, match="买卖席位记录不完整"):
        eastmoney.fetch_lhb(_DAY)


def test_preserves_published_negative_net_amount(service):
    sheets, _, _ = service
    sheets[eastmoney._BOARD_REPORT][0]["BILLBOARD_NET_AMT"] = -28.25
    board, _ = eastmoney.fetch_lhb(_DAY)
    assert board["net_amount"].tolist() == [-28.25, 88.0, 88.0]


@pytest.mark.parametrize("report", [eastmoney._BUY_REPORT, eastmoney._SELL_REPORT])
def test_rejects_a_board_missing_all_of_one_side(service, report):
    sheets, _, _ = service
    sheets[report][:] = sheets[report][2:]
    with pytest.raises(eastmoney.EastmoneyLhbError, match="买卖席位记录不完整"):
        eastmoney.fetch_lhb(_DAY)


@pytest.mark.parametrize("index,code", [(0, "600000.SH"), (1, "000001.SZ"), (2, "920300.BJ")])
def test_rejects_missing_market_unverifiable_from_other_markets(service, index, code):
    sheets, _, _ = service
    sheets[eastmoney._BOARD_REPORT].pop(index)
    for report in (eastmoney._BUY_REPORT, eastmoney._SELL_REPORT):
        sheets[report][:] = [row for row in sheets[report] if row["SECUCODE"] != code]
    with pytest.raises(eastmoney.EastmoneyLhbError, match="缺少可核验的市场覆盖：" + code[-2:]):
        eastmoney.fetch_lhb(_DAY)


def test_rejects_seat_when_report_code_or_reason_does_not_match(service):
    sheets, _, _ = service
    sheets[eastmoney._SELL_REPORT][0]["EXPLANATION"] = _THREE_DAY_REASON
    with pytest.raises(eastmoney.EastmoneyLhbError, match="证券代码或原因不一致"):
        eastmoney.fetch_lhb(_DAY)


def test_rejects_unexpected_eligible_orphan_seat(service):
    sheets, _, _ = service
    orphan = _board(16, "688038.SH")
    sheets[eastmoney._SELL_REPORT].append(_seat(orphan, "402", "营业部甲", 0, 5))
    with pytest.raises(eastmoney.EastmoneyLhbError, match="缺少对应的单日或三日公告"):
        eastmoney.fetch_lhb(_DAY)


def test_rejects_duplicate_board_id_on_different_pages(service):
    sheets, _, _ = service
    sheets[eastmoney._BOARD_REPORT].append(sheets[eastmoney._BOARD_REPORT][0].copy())
    with pytest.raises(eastmoney.EastmoneyLhbError, match="重复公告编号"):
        eastmoney.fetch_lhb(_DAY)


def test_rejects_duplicate_normalized_board_join_key(service):
    sheets, _, _ = service
    sheets[eastmoney._BOARD_REPORT].append(_board(16, "600000.SH"))
    with pytest.raises(eastmoney.EastmoneyLhbError, match="同一上榜原因关联多条公告"):
        eastmoney.fetch_lhb(_DAY)


def test_rejects_duplicate_seat_on_different_pages(service):
    sheets, _, _ = service
    sheets[eastmoney._BUY_REPORT].append(sheets[eastmoney._BUY_REPORT][0].copy())
    with pytest.raises(eastmoney.EastmoneyLhbError, match="同侧席位有重复记录"):
        eastmoney.fetch_lhb(_DAY)


def test_rejects_other_day_even_if_report_count_matches(service):
    sheets, _, _ = service
    sheets[eastmoney._SELL_REPORT][0]["TRADE_DATE"] = "2026-11-27 00:00:00"
    with pytest.raises(eastmoney.EastmoneyLhbError, match="非目标交易日"):
        eastmoney.fetch_lhb(_DAY)


def test_rejects_changed_count_between_pages(service):
    _, _, alterations = service

    def change_second_page(payload):
        payload["result"]["count"] += 1
        return payload

    alterations[(eastmoney._BOARD_REPORT, 2)] = change_second_page
    with pytest.raises(eastmoney.EastmoneyLhbError, match="分页总数发生变化"):
        eastmoney.fetch_lhb(_DAY)


def test_rejects_short_page_with_valid_count(service):
    _, _, alterations = service

    def drop_row(payload):
        payload["result"]["data"].pop()
        return payload

    alterations[(eastmoney._BOARD_REPORT, 1)] = drop_row
    with pytest.raises(eastmoney.EastmoneyLhbError, match="第1页记录不完整"):
        eastmoney.fetch_lhb(_DAY)


def test_rejects_excessive_page_metadata(service, monkeypatch):
    _, calls, _ = service
    monkeypatch.setattr(eastmoney, "_MAX_PAGES", 1)
    with pytest.raises(eastmoney.EastmoneyLhbError, match="页数或记录总数无效"):
        eastmoney.fetch_lhb(_DAY)
    assert calls == [(eastmoney._BOARD_REPORT, 1)]


def test_wraps_request_failure_without_using_message(monkeypatch):
    def timeout(*args, **kwargs):
        raise requests.Timeout("debug-only request detail")

    monkeypatch.setattr(eastmoney.requests, "get", timeout)
    with pytest.raises(eastmoney.EastmoneyLhbError, match="请求失败（Timeout）") as failure:
        eastmoney.fetch_lhb(_DAY)
    assert "debug-only" not in str(failure.value)


@pytest.mark.parametrize("trade_date", ["2026-11-30", "20260230", "20261131", 20261130])
def test_rejects_invalid_trade_date_before_request(monkeypatch, trade_date):
    def not_called(*args, **kwargs):
        raise AssertionError("无效日期不应发请求")

    monkeypatch.setattr(eastmoney.requests, "get", not_called)
    with pytest.raises(eastmoney.EastmoneyLhbError, match="日期"):
        eastmoney.fetch_lhb(trade_date)
