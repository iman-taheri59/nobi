"""The fee schedule is configurable per market, and it is charged per market.

Nobitex charges a per-leg fee that depends on the quote market (تومانی/IRT vs
تتری/USDT), on maker vs taker, and on the account's 30-day volume tier. The
repository used to charge one flat 0.2 % for everything, which overstated the
USDT book by 35 % and understated the toman book by 25 % — a backtest and a
broker that disagree about the fee produce a profit factor nobody can reproduce.

These tests pin the transcribed schedule, the override precedence, the input
validation, and the two places that actually charge it (the journal resolver and
the paper broker).
"""
from __future__ import annotations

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
    table = fees.tier_table()
    assert tuple(table) == fees.TIER_NAMES
    assert table["base"] == {"USDT": {"maker": 0.0010, "taker": 0.0013},
                             "IRT": {"maker": 0.0025, "taker": 0.0025}}
    assert table["vip6"] == {"USDT": {"maker": 0.00060, "taker": 0.00090},
                             "IRT": {"maker": 0.00080, "taker": 0.00135}}
    # Monotone in the tier: a higher volume tier never costs more.
    for market in fees.MARKETS:
        for role in fees.ROLES:
            rates = [table[tier][market][role] for tier in fees.TIER_NAMES]
            assert rates == sorted(rates, reverse=True)


def test_the_two_markets_are_not_charged_the_same():
    fees.configure(tier="base", overrides={})
    assert fees.per_leg("USDT") == pytest.approx(0.0013)
    assert fees.per_leg("IRT") == pytest.approx(0.0025)
    assert fees.round_trip_pct("USDT") == pytest.approx(0.26)
    assert fees.round_trip_pct("IRT") == pytest.approx(0.50)
    # Maker entries are cheaper on the USDT book, equal on the toman book.
    assert fees.round_trip_pct("USDT", entry_role="maker", exit_role="taker") == pytest.approx(0.23)
    assert fees.round_trip_pct("IRT", entry_role="maker", exit_role="taker") == pytest.approx(0.50)


def test_the_tier_moves_every_cell_at_once():
    fees.configure(tier="vip2", overrides={})
    assert fees.per_leg("USDT") == pytest.approx(0.0011)
    assert fees.per_leg("IRT") == pytest.approx(0.0019)
    assert "tier=vip2" in fees.FEE_SOURCE
    assert fees.describe()["tier"] == "vip2"


def test_a_single_cell_override_wins_over_the_tier_row():
    fees.configure(tier="base", overrides={"USDT_TAKER": 0.0005})
    assert fees.per_leg("USDT") == pytest.approx(0.0005)
    assert fees.per_leg("USDT", "maker") == pytest.approx(0.0010)   # untouched
    assert fees.per_leg("IRT") == pytest.approx(0.0025)             # untouched
    assert "USDT_TAKER" in fees.FEE_SOURCE


@pytest.mark.parametrize("bad", ["0.5", "-0.001", "abc", "1e9"])
def test_an_impossible_rate_is_refused_and_the_previous_one_kept(bad):
    before = fees.per_leg("USDT")
    fees.configure(overrides={"USDT_TAKER": bad})
    assert fees.per_leg("USDT") == pytest.approx(before)


def test_an_unknown_tier_keeps_the_current_one():
    fees.configure(tier="vip3", overrides={})
    fees.configure(tier="platinum")
    assert fees.describe()["tier"] == "vip3"


def test_verification_is_reported_not_assumed():
    fees.configure(verified=False)
    assert fees.describe()["tier_verified"] is False
    assert "unverified" in fees.FEE_SOURCE
    fees.configure(verified=True)
    assert fees.describe()["tier_verified"] is True
    assert "unverified" not in fees.FEE_SOURCE


@pytest.mark.parametrize("symbol,contract,expected", [
    ("BTCIRT", None, "IRT"),
    ("BTCUSDT", None, "USDT"),
    ("ETHIRT", None, "IRT"),
    ("TON", None, "USDT"),          # unknown suffix falls back to the USDT book
    ("BTCIRT", "USDT", "USDT"),     # the stored contract wins when it names a market
    (None, None, "USDT"),
])
def test_market_of_reads_the_symbol_then_the_contract(symbol, contract, expected):
    assert fees.market_of(symbol, contract) == expected


def test_per_leg_follows_the_symbol_so_a_call_site_needs_no_market():
    assert fees.per_leg(symbol="BTCIRT") == pytest.approx(fees.per_leg("IRT"))
    assert fees.per_leg(symbol="AAAUSDT") == pytest.approx(fees.per_leg("USDT"))


def test_the_paper_broker_charges_the_market_of_the_symbol(monkeypatch):
    monkeypatch.setattr(paper_trading, "FEE_PCT", fees.FEE_PCT, raising=True)
    assert paper_trading._fee_pct("BTCUSDT") == pytest.approx(0.0013)
    assert paper_trading._fee_pct("BTCIRT") == pytest.approx(0.0025)


def test_a_module_level_override_still_wins(monkeypatch):
    """The what-if and zero-fee scenarios patch the module constant."""
    monkeypatch.setattr(paper_trading, "FEE_PCT", 0.0)
    assert paper_trading._fee_pct("BTCIRT") == 0.0
    assert paper_trading._fee_pct("BTCUSDT") == 0.0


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


def test_the_settings_view_publishes_the_schedule_without_writing_it():
    import settings_view

    block = settings_view.fee_schedule()
    assert block["values"]["tier"] in fees.TIER_NAMES
    assert block["values"]["rates"]["USDT"]["taker"] == pytest.approx(0.0013)
    assert block["pricing_url"].startswith("https://nobitex.ir/pricing")
    assert "NBX_FEE_TIER" in block["env"]
    assert block["source"]
