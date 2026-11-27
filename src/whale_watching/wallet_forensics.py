"""
Wallet forensics for Polymarket crypto "Up or Down" markets.

Goal: take the public trade history of a wallet and test, with numbers, the
claims made about it (e.g. "accumulates both sides below $1, ~2.07c per pair",
"enters only when the model finds edge"). Everything in this module is PURE:
no network, no DB. The I/O lives in scripts/analyze_wallet.py.

Vocabulary
----------
fill      : one row from data-api /trades (one execution against one counterparty).
decision  : fills grouped by (conditionId, outcome, side, transactionHash). Proxy
            for "one order"; the public API exposes no order id. A tx can batch
            several orders and an order can fill across several txs, so this is an
            approximation, not ground truth.
pair      : 1 Up + 1 Down share of the same market. Settles at exactly $1
            (or can be merged back into $1 USDC before resolution).
residual  : Up shares - Down shares held at the end. Positive = Up bias.

Known blind spots (documented, not hidden)
------------------------------------------
- Fees are NOT in the data-api trade rows. Every edge number here is gross.
- Merges / redeems are not needed for P&L: holding a pair to resolution and
  merging it are worth the same $1. They are ignored.
- Coverage is whatever the API returned (see `coverage` in the summary). A wallet
  trading 80x/hour exhausts any page limit in days, not months.
"""
from __future__ import annotations

import math
import re
import statistics
from collections import Counter, defaultdict
from dataclasses import dataclass, field, asdict
from typing import Dict, Iterable, List, Optional, Tuple

# btc-updown-5m-1761300000 / eth-updown-15m-1761300900 ; ts = window START (unix s)
UPDOWN_SLUG_RE = re.compile(r"^(?P<asset>[a-z0-9]+)-updown-(?P<interval>\d+)m-(?P<ts>\d+)$")

UP = "up"
DOWN = "down"


# ----------------------------------------------------------------------------
# Normalisation
# ----------------------------------------------------------------------------

@dataclass(frozen=True)
class Fill:
    ts: int
    condition_id: str
    slug: str
    title: str
    outcome: str          # "up" | "down"
    side: str             # "BUY" | "SELL"
    price: float
    size: float           # shares
    tx: str
    asset_id: str = ""
    is_taker: Optional[bool] = None   # None = unknown (no maker/taker split fetched)

    @property
    def notional(self) -> float:
        return self.price * self.size


def parse_updown_slug(slug: str) -> Optional[Tuple[str, int, int]]:
    """Return (asset, interval_min, window_start_ts) or None."""
    m = UPDOWN_SLUG_RE.match(slug or "")
    if not m:
        return None
    return m.group("asset"), int(m.group("interval")), int(m.group("ts"))


def is_updown_market(slug: str, title: str) -> bool:
    if parse_updown_slug(slug):
        return True
    return "up or down" in (title or "").lower()


def normalize_trade(raw: dict) -> Optional[Fill]:
    """data-api /trades row -> Fill. Returns None for rows we can't use."""
    outcome = str(raw.get("outcome") or "").strip().lower()
    if outcome not in (UP, DOWN):
        return None
    side = str(raw.get("side") or "").upper()
    if side not in ("BUY", "SELL"):
        return None
    try:
        price = float(raw["price"])
        size = float(raw["size"])
        ts = int(float(raw["timestamp"]))
    except (KeyError, TypeError, ValueError):
        return None
    if size <= 0 or not (0.0 < price < 1.0 + 1e-9):
        return None
    slug = str(raw.get("slug") or raw.get("eventSlug") or "")
    title = str(raw.get("title") or "")
    if not is_updown_market(slug, title):
        return None
    return Fill(
        ts=ts,
        condition_id=str(raw.get("conditionId") or ""),
        slug=slug,
        title=title,
        outcome=outcome,
        side=side,
        price=price,
        size=size,
        tx=str(raw.get("transactionHash") or ""),
        asset_id=str(raw.get("asset") or ""),
    )


def _fill_key(raw: dict) -> Tuple[str, str, str, float, float]:
    """Identity used to match the same fill across two API queries."""
    return (
        str(raw.get("transactionHash") or ""),
        str(raw.get("asset") or ""),
        str(raw.get("side") or "").upper(),
        round(float(raw.get("size") or 0), 6),
        round(float(raw.get("price") or 0), 6),
    )


def tag_taker(all_rows: List[dict], taker_rows: List[dict]) -> List[Optional[bool]]:
    """Heuristic maker/taker split.

    `all_rows` = /trades?takerOnly=false ; `taker_rows` = /trades?takerOnly=true.
    A row of `all_rows` that also appears in `taker_rows` (same tx, asset, side,
    size, price) is tagged taker; the rest maker. Multiset matching so duplicate
    identical fills in one tx are counted correctly.
    Only meaningful when both queries cover the same time span.
    """
    pool = Counter(_fill_key(r) for r in taker_rows)
    out: List[Optional[bool]] = []
    for r in all_rows:
        k = _fill_key(r)
        if pool[k] > 0:
            pool[k] -= 1
            out.append(True)
        else:
            out.append(False)
    return out


def dedupe_rows(rows: Iterable[dict]) -> List[dict]:
    """Offset pagination over a live feed shifts when new trades arrive, so the
    same row can show up on two pages. Drop exact repeats.

    Trade-off: two genuinely identical fills (same tx, asset, side, size, price)
    collapse into one. Rare, and it biases size down slightly, never up.
    """
    seen = set()
    out = []
    for r in rows:
        k = _fill_key(r) + (str(r.get("timestamp")),)
        if k in seen:
            continue
        seen.add(k)
        out.append(r)
    return out


# ----------------------------------------------------------------------------
# Grouping
# ----------------------------------------------------------------------------

@dataclass
class Decision:
    condition_id: str
    outcome: str
    side: str
    tx: str
    ts: int
    size: float
    vwap: float
    n_fills: int
    taker_share: Optional[float]  # fraction of size filled as taker; None if unknown

    @property
    def notional(self) -> float:
        return self.size * self.vwap


def group_decisions(fills: List[Fill]) -> List[Decision]:
    buckets: Dict[Tuple[str, str, str, str], List[Fill]] = defaultdict(list)
    for f in fills:
        buckets[(f.condition_id, f.outcome, f.side, f.tx or f"ts{f.ts}")].append(f)
    out = []
    for (cid, outcome, side, tx), fs in buckets.items():
        size = sum(f.size for f in fs)
        vwap = sum(f.notional for f in fs) / size
        known = [f for f in fs if f.is_taker is not None]
        taker_share = (
            sum(f.size for f in known if f.is_taker) / sum(f.size for f in known)
            if known else None
        )
        out.append(Decision(cid, outcome, side, tx, min(f.ts for f in fs), size, vwap, len(fs), taker_share))
    out.sort(key=lambda d: d.ts)
    return out


# ----------------------------------------------------------------------------
# Per-market summary
# ----------------------------------------------------------------------------

@dataclass
class SideBook:
    bought: float = 0.0
    cost: float = 0.0
    sold: float = 0.0
    proceeds: float = 0.0
    first_buy_ts: Optional[int] = None

    @property
    def vwap_buy(self) -> Optional[float]:
        return self.cost / self.bought if self.bought > 0 else None

    @property
    def held(self) -> float:
        return self.bought - self.sold


@dataclass
class MarketSummary:
    condition_id: str
    slug: str
    title: str
    asset: Optional[str]
    interval_min: Optional[int]
    window_start: Optional[int]
    up: SideBook = field(default_factory=SideBook)
    down: SideBook = field(default_factory=SideBook)
    n_fills: int = 0
    n_decisions: int = 0
    taker_size: float = 0.0
    known_size: float = 0.0
    winner: Optional[str] = None   # "up" | "down" | None (unresolved / unknown)

    # --- derived -----------------------------------------------------------
    @property
    def two_sided(self) -> bool:
        return self.up.bought > 0 and self.down.bought > 0

    @property
    def pair_shares(self) -> float:
        return min(self.up.bought, self.down.bought)

    @property
    def pair_cost(self) -> Optional[float]:
        """VWAP(Up buys) + VWAP(Down buys). Approximation: assumes the paired
        shares were bought at each side's average price."""
        if not self.two_sided:
            return None
        return self.up.vwap_buy + self.down.vwap_buy

    @property
    def residual(self) -> float:
        return self.up.held - self.down.held

    @property
    def residual_side(self) -> Optional[str]:
        if abs(self.residual) < 1e-9:
            return None
        return UP if self.residual > 0 else DOWN

    @property
    def leg_delay_s(self) -> Optional[int]:
        if self.up.first_buy_ts is None or self.down.first_buy_ts is None:
            return None
        return abs(self.up.first_buy_ts - self.down.first_buy_ts)

    @property
    def first_entry_offset_s(self) -> Optional[int]:
        """Seconds from window start to the wallet's first buy."""
        firsts = [t for t in (self.up.first_buy_ts, self.down.first_buy_ts) if t is not None]
        if self.window_start is None or not firsts:
            return None
        return min(firsts) - self.window_start

    @property
    def total_cost(self) -> float:
        return self.up.cost + self.down.cost

    @property
    def taker_ratio(self) -> Optional[float]:
        return self.taker_size / self.known_size if self.known_size > 0 else None

    def pnl(self) -> Optional[float]:
        """Gross realised P&L if held to resolution. None if unresolved."""
        if self.winner is None:
            return None
        payout = self.up.held if self.winner == UP else self.down.held
        return payout + self.up.proceeds + self.down.proceeds - self.total_cost

    def pair_pnl(self) -> Optional[float]:
        pc = self.pair_cost
        if pc is None:
            return 0.0
        return self.pair_shares * (1.0 - pc)

    def to_row(self) -> dict:
        return {
            "condition_id": self.condition_id,
            "slug": self.slug,
            "asset": self.asset,
            "interval_min": self.interval_min,
            "window_start": self.window_start,
            "n_fills": self.n_fills,
            "n_decisions": self.n_decisions,
            "up_bought": round(self.up.bought, 4),
            "up_vwap": _r(self.up.vwap_buy),
            "down_bought": round(self.down.bought, 4),
            "down_vwap": _r(self.down.vwap_buy),
            "up_sold": round(self.up.sold, 4),
            "down_sold": round(self.down.sold, 4),
            "two_sided": self.two_sided,
            "pair_shares": round(self.pair_shares, 4),
            "pair_cost": _r(self.pair_cost),
            "residual": round(self.residual, 4),
            "residual_side": self.residual_side,
            "leg_delay_s": self.leg_delay_s,
            "first_entry_offset_s": self.first_entry_offset_s,
            "total_cost": round(self.total_cost, 4),
            "taker_ratio": _r(self.taker_ratio),
            "winner": self.winner,
            "pnl_gross": _r(self.pnl()),
        }


def _r(x: Optional[float], n: int = 4) -> Optional[float]:
    return None if x is None else round(x, n)


def build_markets(fills: List[Fill], decisions: List[Decision]) -> Dict[str, MarketSummary]:
    markets: Dict[str, MarketSummary] = {}
    for f in sorted(fills, key=lambda x: x.ts):
        m = markets.get(f.condition_id)
        if m is None:
            parsed = parse_updown_slug(f.slug)
            m = MarketSummary(
                condition_id=f.condition_id,
                slug=f.slug,
                title=f.title,
                asset=parsed[0] if parsed else None,
                interval_min=parsed[1] if parsed else None,
                window_start=parsed[2] if parsed else None,
            )
            markets[f.condition_id] = m
        book = m.up if f.outcome == UP else m.down
        if f.side == "BUY":
            book.bought += f.size
            book.cost += f.notional
            if book.first_buy_ts is None:
                book.first_buy_ts = f.ts
        else:
            book.sold += f.size
            book.proceeds += f.notional
        m.n_fills += 1
        if f.is_taker is not None:
            m.known_size += f.size
            if f.is_taker:
                m.taker_size += f.size
    for d in decisions:
        if d.condition_id in markets:
            markets[d.condition_id].n_decisions += 1
    return markets


def winner_from_gamma(market: dict) -> Optional[str]:
    """Return "up"/"down" for a cleanly resolved Gamma market, else None."""
    # Local import keeps this module importable without aiohttp installed.
    from .markets import is_resolved, parse_outcome_prices, parse_outcomes

    if not market or not is_resolved(market):
        return None
    outcomes = parse_outcomes(market) or []
    prices = parse_outcome_prices(market) or []
    for o, p in zip(outcomes, prices):
        if abs(p - 1.0) < 1e-3:
            o = o.strip().lower()
            return o if o in (UP, DOWN) else None
    return None


# ----------------------------------------------------------------------------
# Aggregate report
# ----------------------------------------------------------------------------

def _quantiles(xs: List[float]) -> Optional[dict]:
    if not xs:
        return None
    s = sorted(xs)

    def q(p: float) -> float:
        if len(s) == 1:
            return s[0]
        k = (len(s) - 1) * p
        lo, hi = math.floor(k), math.ceil(k)
        return s[lo] + (s[hi] - s[lo]) * (k - lo)

    return {
        "n": len(s),
        "p10": round(q(0.10), 4),
        "p25": round(q(0.25), 4),
        "median": round(q(0.50), 4),
        "p75": round(q(0.75), 4),
        "p90": round(q(0.90), 4),
        "mean": round(statistics.fmean(s), 4),
    }


def calibration(decisions: List[Decision], winners: Dict[str, Optional[str]],
                bucket: float = 0.05) -> List[dict]:
    """For BUY decisions in resolved markets: does the price paid under-estimate
    the win rate? edge = win_rate - avg_price (share-weighted). This is the test
    for a "fair value vs book" strategy: positive edge in a bucket means the
    wallet bought that outcome cheaper than its realised frequency."""
    agg: Dict[int, List[float]] = defaultdict(lambda: [0.0, 0.0, 0.0, 0])  # size, cost, won_size, n
    for d in decisions:
        if d.side != "BUY":
            continue
        w = winners.get(d.condition_id)
        if w is None:
            continue
        b = min(int(d.vwap / bucket), int(1 / bucket) - 1)
        a = agg[b]
        a[0] += d.size
        a[1] += d.notional
        a[2] += d.size if d.outcome == w else 0.0
        a[3] += 1
    rows = []
    for b in sorted(agg):
        size, cost, won, n = agg[b]
        avg_px = cost / size
        wr = won / size
        rows.append({
            "bucket": f"{b * bucket:.2f}-{(b + 1) * bucket:.2f}",
            "n_decisions": n,
            "shares": round(size, 2),
            "avg_price": round(avg_px, 4),
            "win_rate": round(wr, 4),
            "edge": round(wr - avg_px, 4),
            "gross_pnl": round(won - cost, 2),
        })
    return rows


def entry_timing(markets: Dict[str, MarketSummary]) -> List[dict]:
    """Distribution of first-entry offset as a fraction of the window length."""
    bins = [(0.0, 0.1), (0.1, 0.25), (0.25, 0.5), (0.5, 0.75), (0.75, 1.0), (1.0, math.inf)]
    counts = Counter()
    for m in markets.values():
        off = m.first_entry_offset_s
        if off is None or m.interval_min is None:
            continue
        frac = off / (m.interval_min * 60)
        if frac < 0:
            counts["<0 (before window)"] += 1
            continue
        for lo, hi in bins:
            if lo <= frac < hi:
                counts[f"{lo:.2f}-{hi:.2f}" if hi != math.inf else ">=1.00 (after close)"] += 1
                break
    total = sum(counts.values())
    return [{"window_fraction": k, "markets": v, "pct": round(v / total, 4)} for k, v in sorted(counts.items())] if total else []


def summarize(fills: List[Fill], decisions: List[Decision],
              markets: Dict[str, MarketSummary]) -> dict:
    ms = list(markets.values())
    two = [m for m in ms if m.two_sided]
    one = [m for m in ms if not m.two_sided and (m.up.bought > 0 or m.down.bought > 0)]
    resolved = [m for m in ms if m.winner is not None]

    pair_costs = [m.pair_cost for m in two]
    pair_w = sum(m.pair_shares for m in two)
    pair_cost_w = (sum(m.pair_cost * m.pair_shares for m in two) / pair_w) if pair_w else None

    res_with_residual = [m for m in resolved if m.residual_side]
    residual_hits = sum(1 for m in res_with_residual if m.residual_side == m.winner)

    pnl_total = sum(m.pnl() for m in resolved)
    pnl_pairs = sum(m.pair_pnl() for m in resolved)

    ts = [f.ts for f in fills]
    span_h = (max(ts) - min(ts)) / 3600 if len(ts) > 1 else 0.0
    buys = [d for d in decisions if d.side == "BUY"]

    known = [f for f in fills if f.is_taker is not None]
    taker_ratio = (
        sum(f.size for f in known if f.is_taker) / sum(f.size for f in known) if known else None
    )

    return {
        "coverage": {
            "fills": len(fills),
            "decisions": len(decisions),
            "markets": len(ms),
            "from_ts": min(ts) if ts else None,
            "to_ts": max(ts) if ts else None,
            "span_hours": round(span_h, 2),
            "intervals": dict(Counter(m.interval_min for m in ms)),
            "assets": dict(Counter(m.asset for m in ms)),
        },
        "activity": {
            "buy_decisions_per_hour": round(len(buys) / span_h, 2) if span_h else None,
            "markets_per_hour": round(len(ms) / span_h, 2) if span_h else None,
            "avg_buy_notional_usd": round(statistics.fmean(d.notional for d in buys), 2) if buys else None,
            "median_buy_notional_usd": round(statistics.median(d.notional for d in buys), 2) if buys else None,
            "markets_with_sells_pct": round(sum(1 for m in ms if m.up.sold or m.down.sold) / len(ms), 4) if ms else None,
        },
        "two_sided": {
            "markets_two_sided": len(two),
            "markets_one_sided": len(one),
            "two_sided_pct": round(len(two) / (len(two) + len(one)), 4) if (two or one) else None,
            "pair_cost_quantiles": _quantiles(pair_costs),
            "pair_cost_share_weighted": _r(pair_cost_w),
            "pair_edge_cents_share_weighted": _r((1 - pair_cost_w) * 100, 3) if pair_cost_w else None,
            "pairs_below_1_pct": round(sum(1 for c in pair_costs if c < 1) / len(pair_costs), 4) if pair_costs else None,
            "leg_delay_s_quantiles": _quantiles([m.leg_delay_s for m in two if m.leg_delay_s is not None]),
            "residual_abs_over_pairs": _quantiles([abs(m.residual) / m.pair_shares for m in two if m.pair_shares > 0]),
        },
        "directional": {
            "resolved_markets_with_residual": len(res_with_residual),
            "residual_hit_rate": round(residual_hits / len(res_with_residual), 4) if res_with_residual else None,
        },
        "pnl_gross_resolved": {
            "resolved_markets": len(resolved),
            "unresolved_markets": len(ms) - len(resolved),
            "total": round(pnl_total, 2),
            "from_pairs": round(pnl_pairs, 2),
            "from_residual_and_sells": round(pnl_total - pnl_pairs, 2),
            "win_markets_pct": round(sum(1 for m in resolved if m.pnl() > 0) / len(resolved), 4) if resolved else None,
            "note": "gross: fees not included in data-api rows",
        },
        "maker_taker": {
            "taker_ratio_by_size": _r(taker_ratio),
            "note": None if known else "not measured (run with --maker-split)",
        },
    }
