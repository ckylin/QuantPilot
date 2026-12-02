"""P2-4 — 成分股/ST/行业/上市状态历史回放。"""

from __future__ import annotations

from app.data.market_structure import (
    industry_at,
    is_st_at,
    record_symbol_status,
    record_universe_changes,
    symbol_status_at,
    universe_members_at,
)


def test_universe_membership_point_in_time(tmp_path) -> None:
    root = tmp_path / "lake"
    record_universe_changes(root, "2024-01-02", [
        {"index": "csi300", "symbol": "SH600000", "action": "add"},
        {"index": "csi300", "symbol": "SH600001", "action": "add"},
    ])
    record_universe_changes(root, "2024-01-03", [
        {"index": "csi300", "symbol": "SH600000", "action": "remove"},
    ])

    assert universe_members_at(root, "csi300", "2024-01-01") == set()
    assert universe_members_at(root, "csi300", "2024-01-02") == {
        "SH600000", "SH600001"
    }
    assert universe_members_at(root, "csi300", "2024-01-03") == {"SH600001"}


def test_status_history_point_in_time(tmp_path) -> None:
    root = tmp_path / "lake"
    record_symbol_status(root, "2024-01-02", [
        {"symbol": "SH600000", "is_st": False, "industry": "银行", "listed": True},
    ])
    record_symbol_status(root, "2024-01-03", [
        {"symbol": "SH600000", "is_st": True, "industry": "银行", "listed": True},
    ])

    assert is_st_at(root, "2024-01-02", "SH600000") is False
    assert is_st_at(root, "2024-01-03", "SH600000") is True
    assert industry_at(root, "2024-01-04", "SH600000") == "银行"
    assert len(symbol_status_at(root, "2024-01-04")) == 1
