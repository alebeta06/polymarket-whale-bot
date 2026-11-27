#!/usr/bin/env python
"""Forensic analysis of a Polymarket wallet trading crypto "Up or Down" markets.

Tests claims like "buys both sides below $1 (~2c per pair)" or "enters only with
modelled edge" against the wallet's public trade history. Read-only: no keys,
no orders, no capital.

Usage:
    PYTHONPATH=. python scripts/analyze_wallet.py 0xabc...            # by address
    PYTHONPATH=. python scripts/analyze_wallet.py @antsaslyku         # best-effort lookup
    PYTHONPATH=. python scripts/analyze_wallet.py 0xabc... --maker-split --max-fills 20000

Outputs (in data/forensics/<label>/):
    raw_trades.json      raw API rows (so you can re-run analysis offline)
    markets.csv          one row per market
    calibration.csv      win rate vs price paid, per price bucket
    summary.json         aggregate numbers

Offline re-run on saved data:
    PYTHONPATH=. python scripts/analyze_wallet.py --from-raw data/forensics/<label>/raw_trades.json
"""
import argparse
import dataclasses
import asyncio
import csv
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.whale_watching import wallet_forensics as wf  # noqa: E402

PAGE = 500


async def fetch_all(api, address: str, taker_only: bool, max_fills: int) -> List[dict]:
    rows: List[dict] = []
    cursor = None
    while len(rows) < max_fills:
        res = await api.get_user_trades_page(address, limit=PAGE, cursor=cursor, taker_only=taker_only)
        if res is None:
            print(f"  ! paginación detenida tras {len(rows)} filas (error o tope del servidor)")
            break
        page, cursor = res
        if not page:
            break
        rows.extend(page)
        print(f"  {'taker' if taker_only else 'all  '} fills: {len(rows)}", end="\r", flush=True)
        if not cursor:
            break
        await asyncio.sleep(0.25)
    print()
    return wf.dedupe_rows(rows)[:max_fills]


async def fetch(target: str, maker_split: bool, max_fills: int) -> Tuple[str, List[dict], Optional[List[dict]]]:
    from src.whale_watching.data_api import PolymarketDataAPI

    api = PolymarketDataAPI()
    try:
        address = target.lower()
        if not address.startswith("0x"):
            resolved = await api.resolve_username(target)
            if not resolved:
                sys.exit(f"No pude resolver '{target}'. Copia la dirección 0x desde su perfil de Polymarket.")
            print(f"{target} -> {resolved}")
            address = resolved
        print(f"Descargando trades de {address} (takerOnly=false)…")
        all_rows = await fetch_all(api, address, taker_only=False, max_fills=max_fills)
        taker_rows = None
        if maker_split:
            print("Descargando solo-taker para separar maker/taker…")
            taker_rows = await fetch_all(api, address, taker_only=True, max_fills=max_fills)
        return address, all_rows, taker_rows
    finally:
        await api.close()


async def fetch_winners(condition_ids: List[str]) -> Dict[str, Optional[str]]:
    from src.whale_watching.markets import MarketsAPI

    api = MarketsAPI()
    try:
        markets = await api.get_markets(condition_ids)
    finally:
        await api.close()
    return {cid: wf.winner_from_gamma(markets.get(cid)) for cid in condition_ids}


def clip_to_common_span(all_rows: List[dict], taker_rows: List[dict]) -> List[dict]:
    """Taker-only history reaches further back for the same page budget. Only the
    overlapping span gives a fair maker/taker split."""
    if not all_rows or not taker_rows:
        return taker_rows
    lo = min(int(float(r["timestamp"])) for r in all_rows)
    return [r for r in taker_rows if int(float(r["timestamp"])) >= lo]


def analyse(all_rows: List[dict], taker_rows: Optional[List[dict]],
            winners: Optional[Dict[str, Optional[str]]] = None):
    tags = wf.tag_taker(all_rows, clip_to_common_span(all_rows, taker_rows)) if taker_rows is not None else None
    fills = []
    for i, r in enumerate(all_rows):
        f = wf.normalize_trade(r)
        if f is None:
            continue
        if tags is not None:
            f = dataclasses.replace(f, is_taker=tags[i])
        fills.append(f)
    decisions = wf.group_decisions(fills)
    markets = wf.build_markets(fills, decisions)
    return fills, decisions, markets


def write_csv(path: Path, rows: List[dict]) -> None:
    if not rows:
        path.write_text("")
        return
    with path.open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)


def fmt_ts(ts: Optional[int]) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if ts else "-"


def print_report(label: str, s: dict, calib: List[dict], timing: List[dict]) -> None:
    c, a, t, d, p, mt = (s[k] for k in ("coverage", "activity", "two_sided", "directional", "pnl_gross_resolved", "maker_taker"))
    print("\n" + "=" * 72)
    print(f" {label}")
    print("=" * 72)
    print(f"Cobertura: {c['fills']} fills · {c['decisions']} decisiones · {c['markets']} mercados")
    print(f"           {fmt_ts(c['from_ts'])} → {fmt_ts(c['to_ts'])}  ({c['span_hours']} h)")
    print(f"           intervalos {c['intervals']} · activos {c['assets']}")
    print(f"\nActividad: {a['buy_decisions_per_hour']} compras/h · {a['markets_per_hour']} mercados/h")
    print(f"           ticket medio ${a['avg_buy_notional_usd']} (mediana ${a['median_buy_notional_usd']})")
    print(f"           mercados con ventas: {a['markets_with_sells_pct']}")
    print(f"\nDos lados: {t['markets_two_sided']} mercados two-sided / {t['markets_one_sided']} one-sided ({t['two_sided_pct']})")
    print(f"           coste por par (ponderado): {t['pair_cost_share_weighted']}  → edge {t['pair_edge_cents_share_weighted']}¢ bruto")
    print(f"           cuantiles coste/par: {t['pair_cost_quantiles']}")
    print(f"           pares < $1: {t['pairs_below_1_pct']}")
    print(f"           delay entre lados (s): {t['leg_delay_s_quantiles']}")
    print(f"           |residual|/pares: {t['residual_abs_over_pairs']}")
    print(f"\nDireccional: acierto del residual {d['residual_hit_rate']} sobre {d['resolved_markets_with_residual']} mercados")
    print(f"\nPnL bruto ({p['resolved_markets']} resueltos, {p['unresolved_markets']} sin resolver):")
    print(f"           total ${p['total']} = pares ${p['from_pairs']} + residual/ventas ${p['from_residual_and_sells']}")
    print(f"           mercados ganadores: {p['win_markets_pct']}   ({p['note']})")
    print(f"\nMaker/taker: ratio taker por tamaño = {mt['taker_ratio_by_size']} {mt['note'] or ''}")
    if timing:
        print("\nPrimera entrada (fracción de la ventana):")
        for r in timing:
            print(f"   {r['window_fraction']:>22}  {r['markets']:>6}  {r['pct']:.1%}")
    if calib:
        print("\nCalibración (BUY en mercados resueltos):")
        print(f"   {'precio':>11} {'n':>6} {'avg_px':>7} {'win%':>7} {'edge':>7} {'pnl$':>10}")
        for r in calib:
            print(f"   {r['bucket']:>11} {r['n_decisions']:>6} {r['avg_price']:>7.3f} {r['win_rate']:>7.3f} {r['edge']:>+7.3f} {r['gross_pnl']:>10.2f}")
    print()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("target", nargs="?", help="0x address o @username")
    ap.add_argument("--max-fills", type=int, default=20000)
    ap.add_argument("--maker-split", action="store_true", help="segunda descarga takerOnly=true para estimar maker vs taker")
    ap.add_argument("--from-raw", type=Path, help="reanalizar un raw_trades.json guardado (sin red, salvo resolución de mercados)")
    ap.add_argument("--no-resolve", action="store_true", help="no consultar Gamma para ganadores (sin PnL/calibración)")
    ap.add_argument("--out", type=Path, default=ROOT / "data" / "forensics")
    args = ap.parse_args()

    if args.from_raw:
        raw = json.loads(args.from_raw.read_text())
        label = raw.get("label", args.from_raw.parent.name)
        all_rows, taker_rows = raw["all"], raw.get("taker")
        outdir = args.from_raw.parent
    else:
        if not args.target:
            ap.error("target requerido (o --from-raw)")
        address, all_rows, taker_rows = asyncio.run(fetch(args.target, args.maker_split, args.max_fills))
        label = args.target.lstrip("@") if not args.target.startswith("0x") else address[:10]
        outdir = args.out / label
        outdir.mkdir(parents=True, exist_ok=True)
        (outdir / "raw_trades.json").write_text(json.dumps(
            {"label": label, "address": address, "fetched_at": int(datetime.now(timezone.utc).timestamp()),
             "all": all_rows, "taker": taker_rows}))

    fills, decisions, markets = analyse(all_rows, taker_rows)
    if not fills:
        sys.exit(f"{len(all_rows)} filas descargadas, 0 en mercados Up/Down. ¿Dirección correcta?")

    winners: Dict[str, Optional[str]] = {}
    if not args.no_resolve:
        print(f"Resolviendo {len(markets)} mercados en Gamma…")
        winners = asyncio.run(fetch_winners(list(markets)))
        for cid, w in winners.items():
            markets[cid].winner = w

    summary = wf.summarize(fills, decisions, markets)
    calib = wf.calibration(decisions, winners)
    timing = wf.entry_timing(markets)

    write_csv(outdir / "markets.csv", [m.to_row() for m in sorted(markets.values(), key=lambda m: m.window_start or 0)])
    write_csv(outdir / "calibration.csv", calib)
    (outdir / "summary.json").write_text(json.dumps({"summary": summary, "entry_timing": timing}, indent=2))

    print_report(label, summary, calib, timing)
    print(f"Archivos en {outdir}")


if __name__ == "__main__":
    main()
