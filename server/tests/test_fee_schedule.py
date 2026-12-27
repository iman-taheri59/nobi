"""The fee schedule is configurable per market, and it is charged per market.

Nobitex charges a per-leg fee that depends on the quote market (تومانی/IRT vs
تتری/USDT) and on maker vs taker. The repository used to charge one flat 0.2 %
for everything, which overstated the USDT book by 35 % and understated the toman
book by 25 % — a backtest and a broker that disagree about the fee produce a
profit factor nobody can reproduce.

The published schedule moves with the account's 30-day volume, but **the tier is
not a setting here**: the operator sets the four rates directly
(`NBX_FEE_USDT_TAKER` and friends). These tests pin the transcribed table (as
reference), the four live rates, the override precedence, the input validation,
and the two places that actually charge the fee (the journal resolver and the
paper broker).
"""
from __future__ import annotations

import inspect
import sqlite3
from pathlib import Path

import pandas as pd
import pytest

import fees
import journal
import paper_trading


@pytest.fixture(autouse=True)
def _restore_fee_state():
    """Every test gets the import-time schedule back, whatever it configured."""
    fees.reset()
    yield
    fees.reset()


def test_the_published_schedule_is_transcribed_exactly():
    table = fees.published_schedule()
    assert table["base"] == {"USDT": {"maker": 0.0010, "taker": 0.0013},
                            "IRT": {"maker": 0.0025, "taker": 0.0025}}
    assert table["vip6"] == {"USDT": {"maker": 0.00060, "taker": 0.00090},
                             "IRT": {"maker": 0.00080, "taker": 0.00135}}
    # A higher volume tier never costs more, on either book.
    for market in fees.MARKETS:
        for role in fees.ROLES:
            rates = [row[market][role] for row in table.values()]
            assert rates == sorted(rates, reverse=True)


def test_the_defaults_are_the_published_base_row():
    assert fees.PUBLISHED["base"] == fees.DEFAULTS
    assert fees.per_leg("USDT") == pytest.approx(0.0013)
    assert fees.per_leg("IRT") == pytest.approx(0.0025)
    assert fees.per_leg(fees.DEFAULT_MARKET) == pytest.approx(fees.FEE_PCT)


def test_the_out_of_box_rates_are_exactly_the_published_base_tier():
    """Nothing configured ⇒ the base tier, not an old flat 0.2 % per leg."""
    base = fees.PUBLISHED["base"]
    assert fees.rates() == base
    assert fees.per_leg("USDT", "maker") == pytest.approx(0.0010)   # 0.10 %
    assert fees.per_leg("USDT", "taker") == pytest.approx(0.0013)   # 0.13 %
    assert fees.per_leg("IRT", "maker") == pytest.approx(0.0025)    # 0.25 %
    assert fees.per_leg("IRT", "taker") == pytest.approx(0.0025)    # 0.25 %
    # Every charge point agrees with that row.
    assert base["USDT"]["taker"] == pytest.approx(fees.FEE_PCT)
    journal_default = journal.FEE_ROUND_TRIP_PCT
    assert journal_default == pytest.approx(0.26)
    assert base["USDT"]["taker"] == pytest.approx(paper_trading.FEE_PCT)
    assert settings_view_fee()["values"]["rates"] == base


def settings_view_fee():
    import settings_view

    return settings_view.fee_schedule()


def test_the_journal_fallback_is_the_base_tier_then_follows_the_rates():
    """A row with no explicit fee is charged the configured USDT round trip."""
    import inspect

    src = inspect.getsource(journal.simulate_long)
    assert "fees.round_trip_pct()" in src          # live value, not a snapshot
    journal_default = journal.FEE_ROUND_TRIP_PCT
    assert journal_default == pytest.approx(fees.round_trip_pct())
    fees.configure(overrides={"USDT_TAKER": 0.0011})
    assert fees.round_trip_pct() == pytest.approx(0.22)   # both legs are taker


def test_the_two_markets_are_not_charged_the_same():
    assert fees.round_trip_pct("USDT") == pytest.approx(0.26)
    assert fees.round_trip_pct("IRT") == pytest.approx(0.50)
    # Maker entries are cheaper on the USDT book, equal on the toman book.
    assert fees.round_trip_pct("USDT", entry_role="maker", exit_role="taker") == pytest.approx(0.23)
    assert fees.round_trip_pct("IRT", entry_role="maker", exit_role="taker") == pytest.approx(0.50)


def test_there_is_no_tier_knob():
    """The tier is the exchange's business; only the rates are ours."""
    params = inspect.signature(fees.configure).parameters
    assert "tier" not in params
    assert "verified" not in params
    described = fees.describe()
    assert "tier" not in described
    assert "tier_verified" not in described
    # Nothing in the public surface names a tier, and the published table is
    # reachable only as reference data.
    assert set(described["env"]) == {"NBX_FEE_USDT_TAKER", "NBX_FEE_USDT_MAKER",
                                     "NBX_FEE_IRT_TAKER", "NBX_FEE_IRT_MAKER"}
    assert fees.published_schedule()["vip6"]["USDT"]["taker"] == pytest.approx(0.0009)


def test_all_four_rates_start_defaulted_and_clearing_them_says_so():
    assert fees.defaulted() == ["IRT_MAKER", "IRT_TAKER", "USDT_MAKER", "USDT_TAKER"]
    assert fees.FEE_ACCOUNT_TIER_VERIFIED is False
    assert fees.FEE_SOURCE.endswith(":defaults")

    fees.configure(overrides={"USDT_TAKER": 0.0011})
    # Only that cell stops being a default; the other three still are, because the
    # operator has not written their rates down yet.
    assert fees.defaulted() == ["IRT_MAKER", "IRT_TAKER", "USDT_MAKER"]

    fees.configure(overrides={"USDT_TAKER": 0.0011, "USDT_MAKER": 0.0009,
                              "IRT_TAKER": 0.0019, "IRT_MAKER": 0.0015})
    assert fees.defaulted() == []
    assert fees.FEE_ACCOUNT_TIER_VERIFIED is True
    assert fees.FEE_SOURCE.endswith(":custom")


def test_a_single_cell_override_moves_only_that_cell():
    fees.configure(overrides={"USDT_TAKER": 0.0005})
    assert fees.per_leg("USDT") == pytest.approx(0.0005)
    assert fees.per_leg("USDT", "maker") == pytest.approx(0.0010)   # untouched
    assert fees.per_leg("IRT") == pytest.approx(0.0025)             # untouched
    assert "USDT_TAKER" in fees.describe()["overrides"]


def test_configure_merges_and_reset_clears(monkeypatch):
    monkeypatch.delenv("NBX_FEE_USDT_TAKER", raising=False)
    fees.configure(overrides={"USDT_TAKER": 0.0010})
    fees.configure(overrides={"IRT_TAKER": 0.0019})
    assert fees.per_leg("USDT") == pytest.approx(0.0010)   # the first override survives
    assert fees.per_leg("IRT") == pytest.approx(0.0019)
    fees.reset()
    assert fees.per_leg("USDT") == pytest.approx(0.0013)
    assert fees.per_leg("IRT") == pytest.approx(0.0025)


def test_the_environment_sets_the_rates_and_reset_rereads_it(monkeypatch):
    monkeypatch.setenv("NBX_FEE_USDT_TAKER", "0.0011")
    monkeypatch.setenv("NBX_FEE_IRT_MAKER", "0.0015")
    fees.reset()
    assert fees.per_leg("USDT") == pytest.approx(0.0011)
    assert fees.per_leg("IRT", "maker") == pytest.approx(0.0015)
    assert "IRT_MAKER" not in fees.defaulted()
    assert "USDT_MAKER" in fees.defaulted()


@pytest.mark.parametrize("bad", ["0.5", "-0.001", "abc", "1e9", "nan", "inf"])
def test_an_impossible_rate_is_refused_and_the_previous_one_kept(bad):
    before = fees.per_leg("USDT")
    fees.configure(overrides={"USDT_TAKER": bad})
    assert fees.per_leg("USDT") == pytest.approx(before)


@pytest.mark.parametrize("bad", ["0.5", "-0.001", "abc"])
def test_an_impossible_environment_rate_keeps_the_default(monkeypatch, bad):
    monkeypatch.setenv("NBX_FEE_IRT_TAKER", bad)
    fees.reset()
    assert fees.per_leg("IRT") == pytest.approx(0.0025)


def test_an_unknown_market_or_role_override_is_ignored():
    fees.configure(overrides={"XRP_TAKER": 0.001, "USDT_TIER": 0.001})
    assert fees.per_leg("USDT") == pytest.approx(0.0013)
    assert fees.per_leg("IRT") == pytest.approx(0.0025)


def test_the_paper_broker_charges_the_market_of_the_symbol(monkeypatch):
    monkeypatch.setattr(paper_trading, "FEE_PCT", fees.FEE_PCT, raising=True)
    assert paper_trading._fee_pct("BTCUSDT") == pytest.approx(0.0013)
    assert paper_trading._fee_pct("BTCIRT") == pytest.approx(0.0025)
    fees.configure(overrides={"IRT_TAKER": 0.0019})
    assert paper_trading._fee_pct("BTCIRT") == pytest.approx(0.0019)


def test_a_module_level_override_still_wins(monkeypatch):
    """The what-if and zero-fee scenarios patch the module constant."""
    monkeypatch.setattr(paper_trading, "FEE_PCT", 0.0)
    assert paper_trading._fee_pct("BTCIRT") == 0.0
    assert paper_trading._fee_pct("BTCUSDT") == 0.0


def test_the_broker_falls_back_to_the_configured_rate_when_the_default_moves(monkeypatch):
    """`paper_trading.FEE_PCT` is only an override when it differs from `fees`."""
    fees.configure(overrides={"USDT_TAKER": 0.0011})
    monkeypatch.setattr(paper_trading, "FEE_PCT", fees.FEE_PCT, raising=True)
    assert paper_trading._fee_pct("BTCUSDT") == pytest.approx(0.0011)


def _df(n=400, start=1_700_000_000, px=100.0):
    return pd.DataFrame([{"t": pd.Timestamp(start + i * 900, unit="s"), "o": px,
                          "h": px * 1.004, "l": px * 0.996, "c": px, "v": 1.0}
                         for i in range(n)])


def test_the_journal_charges_the_market_of_the_row():
    df = _df()
    usdt = journal.simulate_long(df, 10, 100.0, 0.5, 4, fee_pct=fees.round_trip_pct("USDT"))
    irt = journal.simulate_long(df, 10, 100.0, 0.5, 4, fee_pct=fees.round_trip_pct("IRT"))
    assert usdt is not None and irt is not None
    assert usdt["fee_pct"] == pytest.approx(0.26)
    assert irt["fee_pct"] == pytest.approx(0.50)
    # Gross is untouched by the fee; only the net columns move.
    assert usdt["r_multiple"] == pytest.approx(irt["r_multiple"])
    assert irt["r_net"] < usdt["r_net"]
    # Stop distance is 1 % of entry, so the fee in R is fee%/1 %.
    assert usdt["r_net"] == pytest.approx(usdt["r_multiple"] - 0.26, abs=1e-6)
    assert irt["r_net"] == pytest.approx(irt["r_multiple"] - 0.50, abs=1e-6)


def test_the_resolver_stamps_each_symbol_with_its_own_market(tmp_path):
    conn = journal.connect(tmp_path / "j.db")
    df = _df()
    ts0 = 1_700_000_000 + 11 * 900
    rows = []
    for symbol in ("AAAUSDT", "BBBIRT"):
        row = journal.make_row({"symbol": symbol, "tf": "15m", "direction": "LONG", "score": 70,
                                "liquidity_score": 60, "composite": 70, "lastClose": 100.0,
                                "risk": {"atr": 0.5}}, ts0, origin="live", source="test")
        assert row is not None
        rows.append(row)
    journal.insert_rows(conn, rows)
    journal.resolve_symbol(conn, "AAAUSDT", "15m", df)
    journal.resolve_symbol(conn, "BBBIRT", "15m", df)
    stored = dict(conn.execute(
        "SELECT s.symbol, o.fee_pct FROM signal_outcomes o "
        "JOIN signal_log s ON s.id=o.signal_id WHERE o.horizon_key='H1'"))
    assert stored["AAAUSDT"] == pytest.approx(0.26)
    assert stored["BBBIRT"] == pytest.approx(0.50)


def test_the_performance_page_shows_the_per_market_split():
    """The split is only reporting if the operator can see it."""
    html = (Path(__file__).resolve().parents[2] / "index.html").read_text(encoding="utf-8")
    assert 'id="pExpSub"' in html
    assert "perfMeta.byMarket=d.by_market" in html
    assert "exp_net" in html                       # the number rendered, not exp_gross


def _resolved_pair(tmp_path):
    """One resolved H2 row per market, through the real resolver."""
    conn = journal.connect(tmp_path / "j.db")
    df = _df()
    ts0 = 1_700_000_000 + 11 * 900
    rows = []
    for symbol in ("AAAUSDT", "BBBIRT"):
        row = journal.make_row({"symbol": symbol, "tf": "15m", "direction": "LONG", "score": 70,
                                "liquidity_score": 60, "composite": 70, "lastClose": 100.0,
                                "risk": {"atr": 0.5}}, ts0, origin="live", source="test")
        assert row is not None
        rows.append(row)
    journal.insert_rows(conn, rows)
    journal.resolve_symbol(conn, "AAAUSDT", "15m", df)
    journal.resolve_symbol(conn, "BBBIRT", "15m", df)
    return conn


def test_the_summary_reports_the_kpis_split_by_market(tmp_path):
    block = journal.summary(_resolved_pair(tmp_path))["by_market"]
    assert set(block) == {"USDT", "IRT"}
    assert block["USDT"]["fee_pct_in_force"] == pytest.approx(0.26)
    assert block["IRT"]["fee_pct_in_force"] == pytest.approx(0.50)
    # Each row is charged its own market, so the net is gross minus that market's
    # fee in R (stop distance is 1 % of entry).
    assert block["USDT"]["exp_net"] == pytest.approx(block["USDT"]["exp_gross"] - 0.26, abs=1e-3)
    assert block["IRT"]["exp_net"] == pytest.approx(block["IRT"]["exp_gross"] - 0.50, abs=1e-3)
    assert block["IRT"]["exp_net"] < block["USDT"]["exp_net"]
    # The stored fee per market is the one in force (no mixed basis on new rows).
    assert list(block["USDT"]["fee_pct_seen"]) == ["0.26"]
    assert list(block["IRT"]["fee_pct_seen"]) == ["0.5"]
    assert block["USDT"]["coverage"] == pytest.approx(1.0)
    assert block["USDT"]["n_net"] == block["USDT"]["n"] == 1


def test_the_summary_says_which_fee_each_row_was_charged(tmp_path):
    """R‑29: rows written under the old flat 0.4 % stay visible as a mixed basis."""
    conn = _resolved_pair(tmp_path)
    conn.row_factory = sqlite3.Row
    conn.execute("UPDATE signal_outcomes SET fee_pct=0.4, r_net = r_multiple - 0.37")
    conn.commit()
    block = journal.summary(conn)["by_market"]
    assert "0.4" in block["USDT"]["fee_pct_seen"]
    assert "0.4" in block["IRT"]["fee_pct_seen"]


def test_the_settings_view_publishes_the_rates_without_writing_them():
    import settings_view

    block = settings_view.fee_schedule()
    assert block["values"]["rates"]["USDT"]["taker"] == pytest.approx(0.0013)
    assert block["values"]["round_trip_pct"] == {"USDT": 0.26, "IRT": 0.5}
    assert block["values"]["default_market"] == "USDT"
    assert block["pricing_url"].startswith("https://nobitex.ir/pricing")
    assert "NBX_FEE_USDT_TAKER" in block["env"]
    assert not any("TIER" in name for name in block["env"])
    assert block["defaulted"] == ["IRT_MAKER", "IRT_TAKER", "USDT_MAKER", "USDT_TAKER"]
    assert block["source"]

    fees.configure(overrides={"USDT_TAKER": 0.0011})
    assert settings_view.fee_schedule()["values"]["rates"]["USDT"]["taker"] == pytest.approx(0.0011)
    assert settings_view.fee_schedule()["defaulted"] == ["IRT_MAKER", "IRT_TAKER", "USDT_MAKER"]
