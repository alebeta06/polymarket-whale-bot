"""Pure tests for wallet_forensics (no network)."""
import json

import pytest

from src.whale_watching import wallet_forensics as wf

W0 = 1_761_300_000  # window start of a 5m market
CID = "0xcond1"
SLUG = f"btc-updown-5m-{W0}"


def row(outcome, side, price, size, ts, tx="0xt1", cid=CID, slug=SLUG, asset=None):
    return {
        "conditionId": cid, "slug": slug, "title": "Bitcoin Up or Down - test",
        "outcome": outcome, "side": side, "price": price, "size": size,
        "timestamp": ts, "transactionHash": tx, "asset": asset or f"{cid}-{outcome}",
    }


def run(rows, winners=None, taker_rows=None):
    tags = wf.tag_taker(rows, taker_rows) if taker_rows is not None else None
    fills = []
    for i, r in enumerate(rows):
        f = wf.normalize_trade(r)
        if f is None:
            continue
        if tags is not None:
            import dataclasses
            f = dataclasses.replace(f, is_taker=tags[i])
        fills.append(f)
    decisions = wf.group_decisions(fills)
    markets = wf.build_markets(fills, decisions)
    for cid, w in (winners or {}).items():
        markets[cid].winner = w
    return fills, decisions, markets


# --- parsing ---------------------------------------------------------------

def test_parse_updown_slug():
    assert wf.parse_updown_slug("eth-updown-15m-1761300900") == ("eth", 15, 1761300900)
    assert wf.parse_updown_slug("will-trump-win") is None


def test_normalize_filters_non_updown_and_bad_rows():
    assert wf.normalize_trade(row("Up", "BUY", 0.5, 10, W0)) is not None
    assert wf.normalize_trade(row("Yes", "BUY", 0.5, 10, W0)) is None
    assert wf.normalize_trade(row("Up", "BUY", 0.5, 0, W0)) is None
    other = row("Up", "BUY", 0.5, 10, W0, slug="nba-finals")
    other["title"] = "NBA Finals"
    assert wf.normalize_trade(other) is None
    # title fallback for legacy hourly slugs
    legacy = row("Down", "BUY", 0.4, 5, W0, slug="bitcoin-up-or-down-july-12-9am-et")
    assert wf.normalize_trade(legacy).outcome == "down"


# --- grouping ----------------------------------------------------------------

def test_fills_same_tx_group_into_one_decision_with_vwap():
    rows = [row("Up", "BUY", 0.40, 10, W0 + 5), row("Up", "BUY", 0.50, 30, W0 + 5)]
    _, decisions, _ = run(rows)
    assert len(decisions) == 1
    assert decisions[0].size == 40
    assert decisions[0].vwap == pytest.approx((4 + 15) / 40)


# --- the x-MoneyForWhiskas pattern: complete sets + residual ----------------

def test_complete_set_with_up_residual():
    rows = [
        row("Up", "BUY", 0.48, 144, W0 + 10, tx="a"),
        row("Down", "BUY", 0.50, 100, W0 + 40, tx="b"),
    ]
    _, _, markets = run(rows, winners={CID: "down"})
    m = markets[CID]
    assert m.two_sided
    assert m.pair_shares == 100
    assert m.pair_cost == pytest.approx(0.98)
    assert m.residual == 44 and m.residual_side == "up"
    assert m.leg_delay_s == 30
    assert m.first_entry_offset_s == 10
    # Down wins: 100 * $1 - (144*0.48 + 100*0.50) = 100 - 119.12
    assert m.pnl() == pytest.approx(-19.12)
    assert m.pair_pnl() == pytest.approx(2.0)


def test_sells_reduce_held_and_add_proceeds():
    rows = [
        row("Up", "BUY", 0.40, 100, W0 + 1, tx="a"),
        row("Up", "SELL", 0.70, 40, W0 + 100, tx="b"),
    ]
    _, _, markets = run(rows, winners={CID: "up"})
    m = markets[CID]
    assert m.up.held == 60
    # 60*1 + 40*0.70 - 100*0.40 = 48
    assert m.pnl() == pytest.approx(48.0)


def test_unresolved_market_has_no_pnl():
    _, _, markets = run([row("Up", "BUY", 0.5, 10, W0)])
    assert markets[CID].pnl() is None


# --- summary --------------------------------------------------------------------

def test_summary_pair_edge_and_residual_hit_rate():
    rows, winners = [], {}
    for i in range(4):
        cid, w0 = f"0xc{i}", W0 + 300 * i
        slug = f"btc-updown-5m-{w0}"
        rows += [
            row("Up", "BUY", 0.49, 120, w0 + 3, tx=f"u{i}", cid=cid, slug=slug),
            row("Down", "BUY", 0.49, 100, w0 + 8, tx=f"d{i}", cid=cid, slug=slug),
        ]
        winners[cid] = "up" if i < 3 else "down"
    fills, decisions, markets = run(rows, winners)
    s = wf.summarize(fills, decisions, markets)
    assert s["two_sided"]["markets_two_sided"] == 4
    assert s["two_sided"]["pair_cost_share_weighted"] == pytest.approx(0.98)
    assert s["two_sided"]["pair_edge_cents_share_weighted"] == pytest.approx(2.0)
    assert s["directional"]["residual_hit_rate"] == pytest.approx(0.75)
    p = s["pnl_gross_resolved"]
    assert p["total"] == pytest.approx(p["from_pairs"] + p["from_residual_and_sells"])
    json.dumps(s)  # must be serialisable


def test_calibration_edge_sign():
    rows, winners = [], {}
    # Buys at ~0.55 that win 3/4 of the time -> positive edge in 0.55-0.60 bucket
    for i in range(4):
        cid = f"0xk{i}"
        rows.append(row("Up", "BUY", 0.56, 10, W0 + 300 * i, tx=f"k{i}", cid=cid,
                        slug=f"btc-updown-5m-{W0 + 300 * i}"))
        winners[cid] = "up" if i < 3 else "down"
    _, decisions, _ = run(rows, winners)
    calib = wf.calibration(decisions, winners)
    assert len(calib) == 1
    assert calib[0]["bucket"] == "0.55-0.60"
    assert calib[0]["win_rate"] == pytest.approx(0.75)
    assert calib[0]["edge"] == pytest.approx(0.19)


def test_entry_timing_buckets():
    rows = [row("Up", "BUY", 0.5, 10, W0 + 20)]  # 20s / 300s = 0.067
    _, _, markets = run(rows)
    t = wf.entry_timing(markets)
    assert t == [{"window_fraction": "0.00-0.10", "markets": 1, "pct": 1.0}]


# --- maker / taker -----------------------------------------------------------

def test_tag_taker_multiset_matching():
    a = row("Up", "BUY", 0.5, 10, W0, tx="x")
    b = row("Up", "BUY", 0.5, 10, W0, tx="x")   # identical second fill in same tx
    c = row("Down", "BUY", 0.4, 7, W0, tx="y")
    tags = wf.tag_taker([a, b, c], [dict(a)])
    assert tags == [True, False, False]


def test_taker_ratio_flows_into_summary():
    rows = [row("Up", "BUY", 0.5, 30, W0, tx="x"), row("Down", "BUY", 0.45, 10, W0 + 5, tx="y")]
    fills, decisions, markets = run(rows, taker_rows=[dict(rows[1])])
    s = wf.summarize(fills, decisions, markets)
    assert s["maker_taker"]["taker_ratio_by_size"] == pytest.approx(0.25)


def test_dedupe_rows_drops_cross_page_repeats():
    a = row("Up", "BUY", 0.5, 10, W0)
    assert len(wf.dedupe_rows([a, dict(a), row("Up", "BUY", 0.5, 11, W0)])) == 2


# --- gamma winner -------------------------------------------------------------

def test_winner_from_gamma():
    resolved = {"closed": True, "outcomes": '["Up","Down"]', "outcomePrices": '["0","1"]'}
    assert wf.winner_from_gamma(resolved) == "down"
    disputed = {"closed": True, "outcomes": '["Up","Down"]', "outcomePrices": '["0.6","0.4"]'}
    assert wf.winner_from_gamma(disputed) is None
    assert wf.winner_from_gamma(None) is None
