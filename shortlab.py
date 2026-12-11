"""Short-term lab: market-neutral relative-strength test on about 3 years of history.

Runs once in GitHub Actions (.github/workflows/shortlab.yml); it does not touch the bot, the app or their data.

Idea: every few hours rank the top coins by their recent return, then hold the strongest K long and the weakest K
short in equal amounts (momentum), or the opposite (reversal: losers bounce, winners fade). Long and short are the
same size, so a market that rises or falls as a whole changes little: the result comes from coin selection.

Rules
* Data: OKX USDT perpetual swaps that were already listed about 3 years ago (crypto only), top N of those by
  24h volume today, 4h candles, about 3 years back.
* At the close of bar t: signal = return over the last L bars (L*4h). From bar t+1 on, hold +0.5/K on each of the
  top K and -0.5/K on each of the bottom K (gross exposure 1). Weights are kept until the next rebalance (H bars).
* Cost: every change of weight pays FEE_SIDE (0.06% = OKX taker fee plus slippage) of the amount traded.
  Funding fees are left out (they largely cancel between the long and the short side, but not exactly).
* No look-ahead: the signal uses closes up to bar t only, the position earns from bar t+1.
* Checks: every version on the older half and the newer half; the version that was best on the older half is then
  reported on the newer half only (a test it was not chosen on). Benchmarks: hold BTC, hold all coins equally.
* Known bias: the coins are today's top 30, so coins that collapsed and left the list are missing (survivorship).
"""
import json
import os
import time
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import requests

OKX = "https://www.okx.com/api/v5"
N_COINS = int(os.getenv("SL_COINS", "30"))
DAYS = int(os.getenv("SL_DAYS", "1100"))          # about 3 years
OUT = os.getenv("SL_DIR", "shortlab_out")
BAR_H = 4
FEE_SIDE = 0.0006
K = 5
LOOKBACKS = {"4h": 1, "24h": 6, "3d": 18, "7d": 42}
REBALANCE = {"4h": 1, "12h": 3, "24h": 6}
MODES = ("momentum", "reversal")
EXCLUDE = {"USDC", "FDUSD", "TUSD", "DAI", "USDE", "BUSD", "USDP"}
BARS_PER_YEAR = 365 * 24 / BAR_H


# ---------------------------------------------------------------- data
def okx(path, params, tries=4):
    for k in range(tries):
        try:
            r = requests.get(OKX + path, params=params, timeout=20)
            if r.status_code == 200:
                return r.json().get("data") or []
            if r.status_code == 429:
                time.sleep(2 + 2 * k)
                continue
        except Exception:
            pass
        time.sleep(1 + k)
    return []


def listed_before(days):
    """USDT swaps that already traded `days` days ago. This leaves out the new stock, gold, oil and pre-IPO
    contracts OKX added in 2025-2026 (first run on Dec 12 picked NVDA, QQQ, XAU, CL, ANTHROPIC... and only
    14 months of history), so the test is on real crypto coins over the full period."""
    cutoff = (time.time() - days * 86400) * 1000
    keep = set()
    for i in okx("/public/instruments", {"instType": "SWAP"}):
        try:
            if i.get("instId", "").endswith("-USDT-SWAP") and int(i.get("listTime") or 0) <= cutoff:
                keep.add(i["instId"])
        except Exception:
            pass
    return keep


def top_coins(n):
    old = listed_before(DAYS)
    out = []
    for t in okx("/market/tickers", {"instType": "SWAP"}):
        inst = t.get("instId", "")
        base = inst.split("-")[0]
        if not inst.endswith("-USDT-SWAP") or base in EXCLUDE or inst not in old:
            continue
        try:
            out.append((float(t["volCcy24h"]) * float(t["last"]), base))
        except Exception:
            pass
    out.sort(reverse=True)
    return [b for _, b in out[:n]]


def history(coin, days):
    """Closed 4h candles, oldest first: Series of close prices indexed by UTC time."""
    start = int((time.time() - days * 86400) * 1000)
    rows, after = [], None
    while True:
        q = {"instId": f"{coin}-USDT-SWAP", "bar": "4H", "limit": "100"}
        if after:
            q["after"] = after
        data = okx("/market/history-candles", q)
        time.sleep(0.11)                                   # inside 20 requests / 2 s
        if not data:
            break
        rows += [x for x in data if len(x) < 9 or str(x[8]) == "1"]
        oldest = min(int(x[0]) for x in data)
        if oldest <= start or len(data) < 100:
            break
        after = str(oldest)
    if not rows:
        return None
    s = pd.Series({int(x[0]): float(x[4]) for x in rows}).sort_index()
    s = s[s.index >= start]
    s.index = pd.to_datetime(s.index, unit="ms", utc=True)
    return s


# ---------------------------------------------------------------- backtest
def run(close, lookback, rebalance, mode, k=K, fee=FEE_SIDE):
    """Bar-by-bar net returns (index = the bar whose return is earned) and the cost per bar."""
    ret = close.pct_change()
    sig = close / close.shift(lookback) - 1
    if mode == "reversal":
        sig = -sig
    n = len(close)
    cols = close.columns
    w = pd.Series(0.0, index=cols)
    gross, cost = np.zeros(n), np.zeros(n)
    R = ret.values
    S = sig.values
    for t in range(lookback, n - 1):
        if (t - lookback) % rebalance == 0:
            s = S[t]
            ok = ~np.isnan(s) & ~np.isnan(R[t + 1])
            if ok.sum() >= 2 * k + 2:
                order = np.argsort(np.where(ok, s, np.nan))           # NaN last
                valid = order[: ok.sum()]
                nw = np.zeros(len(cols))
                nw[valid[-k:]] = 0.5 / k                                  # strongest signal: long
                nw[valid[:k]] = -0.5 / k                                  # weakest: short
            else:
                nw = np.zeros(len(cols))
            cost[t + 1] = np.abs(nw - w.values).sum() * fee
            w = pd.Series(nw, index=cols)
        r = R[t + 1]
        gross[t + 1] = np.nansum(w.values * np.nan_to_num(r))
    net = pd.Series(gross - cost, index=close.index)
    return net.iloc[lookback + 1:], pd.Series(cost, index=close.index).iloc[lookback + 1:]


def stats(r, btc=None):
    if len(r) < 10:
        return {}
    eq = (1 + r).cumprod()
    yrs = len(r) / BARS_PER_YEAR
    sd = r.std() * np.sqrt(BARS_PER_YEAR)
    months = (1 + r).groupby(r.index.strftime("%Y-%m")).prod() - 1
    out = {
        "total_pct": round((eq.iloc[-1] - 1) * 100, 1),
        "per_year_pct": round((eq.iloc[-1] ** (1 / yrs) - 1) * 100, 1) if eq.iloc[-1] > 0 else -100.0,
        "sharpe": round(r.mean() * BARS_PER_YEAR / sd, 2) if sd > 0 else 0.0,
        "max_drawdown_pct": round((eq / eq.cummax() - 1).min() * 100, 1),
        "months_positive": f"{int((months > 0).sum())}/{len(months)}",
    }
    if btc is not None:
        b = btc.reindex(r.index)
        m = b.notna()
        out["corr_with_btc"] = round(float(np.corrcoef(r[m], b[m])[0, 1]), 2) if m.sum() > 10 else None
    return out


def main():
    t0 = time.time()
    os.makedirs(OUT, exist_ok=True)
    coins = top_coins(N_COINS)
    if "BTC" not in coins:
        coins = ["BTC"] + coins
    series, missing = {}, []
    for c in coins:
        s = history(c, DAYS)
        if s is None or len(s) < 500:
            missing.append(c)
            continue
        series[c] = s
        print(f"{c}: {len(s)} bars from {s.index[0]:%Y-%m-%d}")
    close = pd.DataFrame(series).sort_index()
    close = close[close.notna().sum(axis=1) >= 2 * K + 2]
    btc = close["BTC"].pct_change()
    half = close.index[len(close) // 2]
    rows = []
    for mode in MODES:
        for ln, lb in LOOKBACKS.items():
            for hn, rb in REBALANCE.items():
                net, cost = run(close, lb, rb, mode)
                row = {"mode": mode, "lookback": ln, "rebalance": hn,
                       "fees_pct_per_year": round(cost.sum() / (len(cost) / BARS_PER_YEAR) * 100, 1)}
                for part, r in (("all", net), ("older", net[net.index < half]), ("newer", net[net.index >= half])):
                    for kk, v in stats(r, btc).items():
                        row[f"{part}_{kk}"] = v
                yrs = (1 + net).groupby(net.index.year).prod() - 1
                row["by_year_pct"] = {int(y): round(v * 100, 1) for y, v in yrs.items()}
                rows.append(row)
    res = pd.DataFrame(rows)
    best = res.sort_values("older_sharpe", ascending=False).iloc[0]
    both = res[(res["older_total_pct"] > 0) & (res["newer_total_pct"] > 0)]
    hold_btc = btc.dropna()
    hold_all = close.pct_change().mean(axis=1).dropna()
    summary = {
        "updated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "coins": list(close.columns), "missing": missing,
        "from": f"{close.index[0]:%Y-%m-%d}", "to": f"{close.index[-1]:%Y-%m-%d}", "split": f"{half:%Y-%m-%d}",
        "bars": len(close), "fee_side_pct": FEE_SIDE * 100, "k": K,
        "versions": len(res), "versions_positive_both_halves": int(len(both)),
        "best_on_older_half": {
            "version": f"{best['mode']} {best['lookback']} lookback, rebalance {best['rebalance']}",
            "older": {k[6:]: best[k] for k in res.columns if k.startswith("older_")},
            "newer_untouched": {k[6:]: best[k] for k in res.columns if k.startswith("newer_")},
        },
        "benchmarks": {"hold_btc": stats(hold_btc), "hold_all_coins_equally": stats(hold_all)},
        "seconds": round(time.time() - t0),
    }
    res.to_csv(os.path.join(OUT, "shortlab_results.csv"), index=False)
    with open(os.path.join(OUT, "shortlab_summary.json"), "w") as f:
        json.dump(summary, f, indent=1, default=str)
    print(json.dumps(summary, indent=1, default=str))


if __name__ == "__main__":
    main()
