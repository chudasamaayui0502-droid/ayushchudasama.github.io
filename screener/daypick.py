#!/usr/bin/env python3
"""The day's best intraday trade, picked at 9:21 AM: a stock to buy, never a short-sale.

Only stocks with futures and options (about 200): the largest and easiest to
trade.
(Today's F&O list is used for the whole test year, which flatters the test a
little: a stock often joins the list after a strong run.)

Every session, for each of them: 31 numbers per stock (the opening gap, the
first 5 minutes' move, range, volume and VWAP, the stock against the Nifty and
its own sector, and its daily chart: returns over 1-60 days, distance from its
20/50/200-day averages, RSI, volatility, 52-week high/low, ...). A ridge
regression, fitted on past sessions only, turns them into the expected move
from about 9:25 AM to 3:10 PM. The stock with the highest expected move is
bought. It is sold when the price falls 1.5% below its highest price since the
buy (a stop-loss that moves up with the price), else at 3:10 PM.

(Names like r15 are from the first version, which read 15 minutes.)

The honest test: a walk-forward over the last year of 5-minute prices (the
model is refitted every 21 sessions on earlier sessions only), at Rs 10,000 a
trade with Groww intraday charges and 0.05% slippage each way. The page shows
that record next to a live practice record that grows one session at a time.

The page computes the same numbers live at 9:21 from data/daypick.json
(stocks/picklogic.js; Node checks it against this file).
"""
from __future__ import annotations

import datetime as dt
import json
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

import daytrade as D
import screener as S

DAILY = ["ret1", "ret5", "ret20", "ret60", "d20", "d50", "d200", "rsi2", "rsi14", "atr", "pos", "rvold", "hi52", "lo52", "nr7"]
INTRA = ["gap", "r15", "rel15", "relgap", "sec15", "range15", "pos15", "rvol15", "vdev"]
INTER = ["r15xn", "gapxn", "r15xrv"]
MARKET = ["n_gap", "n_r15", "n_trend", "n_ret1"]
FEATURES = DAILY + INTRA + INTER + MARKET

UNIVERSE = 300            # at most this many of the F&O stocks, the most traded first (20-day median value, the evening before)
DECIDE_BARS = 1           # the 9:15 bar: the first 5 minutes
ENTRY_BAR = 1             # bought at the 9:20 bar's close (~9:25): the feed is about a minute behind, then you act
STOP = 0.015              # sold this far below the highest price since the buy
VALUE = 10_000.0          # Rs per trade for the record (charges are a bigger share of small trades)
ALPHA = 0.01              # ridge penalty
CLIP_Z = 5.0
CLIP_Y = 0.05
FIRST_TEST = 100          # sessions before the walk-forward's first test session
REFIT_EVERY = 21
MIN_TRAIN_ROWS = 1000      # stock-sessions needed before a test session can be picked
MIN_FIT_ROWS = 5000        # ... and for the weekly refit of the model the page uses
VOL_DAYS = 20             # sessions for the normal first-5-minute volume (at least 10)
MAX_PRICE, MIN_PRICE = 9000.0, 20.0   # one share must fit in Rs 10,000
MAX_GAP = 0.15
SCHEMA = 3                # 2: F&O stocks only; 3: buys only, at 9:25, with a trailing stop
EARLIER_LISTS = {1: "the 300 most traded stocks, to buy or short-sell", 2: "F&O stocks, to buy or short-sell"}   # what an older schema picked from
HISTORY_DAYS = 400        # calendar days of 5-minute prices for the weekly test (the feed keeps about a year)
RECENT_DAYS = 45          # on other evenings: enough sessions for the normal first-5-minute volume


# --------------------------------------------------------------------------
# Daily-chart numbers (known at each day's close)
# --------------------------------------------------------------------------

def weekdays_only(daily: D.Daily) -> D.Daily:
    """Drop weekend special sessions (Diwali's evening Muhurat trading): an
    hour of trading is not a normal 'yesterday'."""
    k = np.asarray(daily.dates.dayofweek < 5)
    return D.Daily(daily.dates[k], daily.symbols, *(a[k] for a in (daily.open, daily.high, daily.low, daily.close, daily.volume)))


def _sma(a, n):
    return pd.DataFrame(a).rolling(n, min_periods=n).mean().to_numpy()


def _wilder(a, n):
    return pd.DataFrame(a).ewm(alpha=1 / n, adjust=False, min_periods=n).mean().to_numpy()


def _shift(a, k):
    out = np.full_like(a, np.nan, dtype=float)
    out[k:] = a[:-k]
    return out


def daily_features(daily: D.Daily) -> dict:
    """{name: [day, stock]} for DAILY, plus 'turn20' (median traded value, 20 days)."""
    C, H, L, V = daily.close, daily.high, daily.low, daily.volume
    with np.errstate(invalid="ignore", divide="ignore"):
        pc = _shift(C, 1)
        tr = np.fmax(H - L, np.fmax(np.abs(H - pc), np.abs(L - pc)))
        d = np.diff(C, axis=0, prepend=np.nan)

        def rsi(n):
            g, lo = _wilder(np.clip(d, 0, None), n), _wilder(np.clip(-d, 0, None), n)
            return 100 - 100 / (1 + g / lo)

        rng = H - L
        out = {
            "ret1": C / pc - 1, "ret5": C / _shift(C, 5) - 1, "ret20": C / _shift(C, 20) - 1, "ret60": C / _shift(C, 60) - 1,
            "d20": C / _sma(C, 20) - 1, "d50": C / _sma(C, 50) - 1, "d200": C / _sma(C, 200) - 1,
            "rsi2": rsi(2), "rsi14": rsi(14), "atr": _wilder(tr, 14) / C,
            "pos": (C - L) / np.where(rng > 0, rng, np.nan),
            "rvold": V / _shift(_sma(V, 20), 1),
            "hi52": C / pd.DataFrame(H).rolling(252, min_periods=200).max().to_numpy() - 1,
            "lo52": C / pd.DataFrame(L).rolling(252, min_periods=200).min().to_numpy() - 1,
            "nr7": (rng <= pd.DataFrame(rng).rolling(7, min_periods=7).min().to_numpy()).astype(float),
        }
        out["turn20"] = pd.DataFrame(C * V).rolling(20, min_periods=15).median().to_numpy()
    out["nr7"] = np.where(np.isfinite(rng), out["nr7"], np.nan)
    return out


def market_daily(nifty: D.Daily) -> dict:
    """Nifty at each day's close: close, trend (+1 above its 20-day average, else -1), 1-day return."""
    c = nifty.close[:, 0]
    sma20 = _sma(nifty.close, 20)[:, 0]
    with np.errstate(invalid="ignore"):
        trend = np.where(np.isfinite(sma20), np.where(c > sma20, 1.0, -1.0), np.nan)
        ret1 = c / _shift(c[:, None], 1)[:, 0] - 1
    return {"close": c, "trend": trend, "ret1": ret1}


# --------------------------------------------------------------------------
# The first 15 minutes (shared rules; stocks/picklogic.js does the same)
# --------------------------------------------------------------------------

def first15(O, H, L, C, V):
    """[stock] open, close, high, low, volume and VWAP of the first DECIDE_BARS bars ([bar, stock] arrays)."""
    o, c = O[0], C[DECIDE_BARS - 1]
    with np.errstate(invalid="ignore", divide="ignore"):
        hi, lo = np.max(H[:DECIDE_BARS], axis=0), np.min(L[:DECIDE_BARS], axis=0)
        v = np.sum(V[:DECIDE_BARS], axis=0)
        tp = (H[:DECIDE_BARS] + L[:DECIDE_BARS] + C[:DECIDE_BARS]) / 3
        vwap = np.sum(tp * V[:DECIDE_BARS], axis=0) / np.where(v > 0, v, np.nan)
    return o, c, hi, lo, v, vwap


def sector_rel(r15, industry, n_r15):
    """r15 minus the average r15 of the other stocks in its industry (3+ stocks with a
    first move); the Nifty's move when there are fewer or no industry."""
    out = r15 - n_r15
    fin = np.isfinite(r15)
    for g in set(industry) - {""}:
        m = (industry == g) & fin
        k = int(m.sum())
        if k >= 3:
            tot = r15[m].sum()
            out[m] = r15[m] - (tot - r15[m]) / (k - 1)
    return out


def intraday_features(o, c, hi, lo, v, vwap, v15avg, pclose, atr, n_gap, n_r15, industry) -> dict:
    """{name: [stock]} for INTRA + INTER from the first 15 minutes."""
    with np.errstate(invalid="ignore", divide="ignore"):
        gap = o / pclose - 1
        r15 = c / o - 1
        f = {
            "gap": gap, "r15": r15, "rel15": r15 - n_r15, "relgap": gap - n_gap, "sec15": sector_rel(r15, industry, n_r15),
            "range15": (hi - lo) / pclose / atr, "pos15": (c - lo) / np.where(hi > lo, hi - lo, np.nan),
            "rvol15": np.log(v / v15avg), "vdev": c / vwap - 1,
        }
        f["r15xn"] = r15 * np.sign(n_r15)
        f["gapxn"] = gap * np.sign(n_gap)
        f["r15xrv"] = r15 * np.clip(f["rvol15"], -2, 3)
    return f


def normal_volume(w: np.ndarray) -> np.ndarray:
    """[stock] average first-minutes volume over the sessions in `w` ([session, stock]);
    NaN with fewer than 10 sessions."""
    if not len(w):
        return np.full(w.shape[1], np.nan)
    cnt = np.isfinite(w).sum(axis=0)
    tot = np.nansum(w, axis=0)
    return np.where(cnt >= 10, tot / np.maximum(cnt, 1), np.nan)


# --------------------------------------------------------------------------
# History: every stock-session as one row of numbers
# --------------------------------------------------------------------------

@dataclass
class History:
    dates: pd.DatetimeIndex
    symbols: list
    F: np.ndarray        # [session, stock, feature]
    ok: np.ndarray       # [session, stock] usable when deciding
    fwd: np.ndarray      # gross move from the entry bar's close to 3:10
    O: np.ndarray
    H: np.ndarray
    L: np.ndarray
    C: np.ndarray


def build_history(ip: D.Intraday, nifty_ip: D.Intraday, daily: D.Daily, nifty_daily: D.Daily, industry: dict) -> History:
    syms = list(ip.symbols)
    daily = weekdays_only(daily)
    nifty_daily = weekdays_only(nifty_daily)
    assert list(daily.symbols) == syms, "daily and 5-minute prices must list the stocks in the same order"
    ni = nifty_ip.dates.get_indexer(ip.dates)
    keep = (ni >= 0)
    keep[keep] &= np.isfinite(nifty_ip.O[ni[keep], 0, 0]) & np.isfinite(nifty_ip.C[ni[keep], DECIDE_BARS - 1, 0])
    dates = ip.dates[keep]
    O, H, L, C, V = (a[keep] for a in (ip.O, ip.H, ip.L, ip.C, ip.V))
    NO, NC = nifty_ip.O[ni[keep], :, 0], nifty_ip.C[ni[keep], :, 0]
    Dn, _, N = O.shape
    prev = daily.dates.searchsorted(dates) - 1
    nprev = nifty_daily.dates.searchsorted(dates) - 1
    good = (prev >= 0) & (nprev >= 0)
    df = daily_features(daily)
    mk = market_daily(nifty_daily)
    ind = np.array([industry.get(s, "") or "" for s in syms])
    # the normal first-5-minute volume: the average of the sessions before
    v15 = np.nansum(V[:, :DECIDE_BARS], axis=1)
    v15 = np.where(np.isfinite(O[:, 0]), v15, np.nan)
    v15avg = np.full_like(v15, np.nan)
    for t in range(Dn):
        v15avg[t] = normal_volume(v15[max(0, t - VOL_DAYS):t])
    F = np.full((Dn, N, len(FEATURES)), np.nan)
    ok = np.zeros((Dn, N), dtype=bool)
    for t in range(Dn):
        if not good[t]:
            continue
        p = prev[t]
        n_pc = mk["close"][nprev[t]]
        n_gap = NO[t, 0] / n_pc - 1
        n_r15 = NC[t, DECIDE_BARS - 1] / NO[t, 0] - 1
        turn = df["turn20"][p]
        uni = np.zeros(N, dtype=bool)
        order = np.argsort(-np.nan_to_num(turn, nan=-1.0), kind="stable")
        uni[order[:UNIVERSE]] = True
        uni &= np.isfinite(turn)
        o, c, hi, lo, v, vwap = first15(O[t], H[t], L[t], C[t], V[t])
        r15_u = np.where(uni, c / o - 1, np.nan)  # the sector average uses the day's universe only
        f = intraday_features(o, c, hi, lo, v, vwap, v15avg[t], daily.close[p], df["atr"][p], n_gap, n_r15, ind)
        f["sec15"] = sector_rel(r15_u, ind, n_r15)
        row = {**{k: df[k][p] for k in DAILY}, **f,
               "n_gap": np.full(N, n_gap), "n_r15": np.full(N, n_r15), "n_trend": np.full(N, mk["trend"][nprev[t]]),
               "n_ret1": np.full(N, mk["ret1"][nprev[t]])}
        F[t] = np.stack([row[k] for k in FEATURES], axis=-1)
        # trust the prices: yesterday's last 5-minute close matches the official close (no unadjusted
        # bonus/split between them), a sane gap, and one share fits in Rs 10,000
        if t > 0:
            last5 = D.last_finite(C[t - 1].T, axis=1)
            with np.errstate(invalid="ignore", divide="ignore"):
                agree = np.abs(last5 / daily.close[p] - 1) <= 0.02
        else:
            agree = np.zeros(N, dtype=bool)
        with np.errstate(invalid="ignore"):
            ok[t] = (uni & agree & np.isfinite(F[t]).all(axis=1) & (np.abs(f["gap"]) < MAX_GAP)
                     & (c <= MAX_PRICE) & (c >= MIN_PRICE) & np.isfinite(C[t, ENTRY_BAR]))
    with np.errstate(invalid="ignore", divide="ignore"):
        fwd = exit_prices(O, C) / C[:, ENTRY_BAR] - 1
    return History(dates, syms, F, ok, fwd, O, H, L, C)


def exit_prices(O, C):
    """[session, stock] the 3:10 PM price: that bar's open, or the last price before it."""
    xo = O[:, D.EXIT_BAR]
    return np.where(np.isfinite(xo), xo, D.last_finite(C[:, :D.EXIT_BAR].transpose(0, 2, 1), axis=2))


# --------------------------------------------------------------------------
# The model
# --------------------------------------------------------------------------

def fit(X: np.ndarray, y: np.ndarray, alpha: float = ALPHA) -> dict:
    mu, sd = X.mean(axis=0), X.std(axis=0)
    sd = np.where(sd > 0, sd, 1.0)
    Z = np.clip((X - mu) / sd, -CLIP_Z, CLIP_Z)
    yc = np.clip(y, -CLIP_Y, CLIP_Y)
    w = np.linalg.solve(Z.T @ Z + alpha * len(Z) * np.eye(Z.shape[1]), Z.T @ (yc - yc.mean()))
    return {"features": FEATURES, "mu": mu.tolist(), "sd": sd.tolist(), "w": w.tolist(), "b": float(yc.mean()), "clip": CLIP_Z}


def predict(model: dict, X: np.ndarray) -> np.ndarray:
    Z = np.clip((X - np.asarray(model["mu"])) / np.asarray(model["sd"]), -model["clip"], model["clip"])
    return Z @ np.asarray(model["w"]) + model["b"]


def pick_of(pred: np.ndarray) -> int | None:
    """The stock with the highest expected move. Buys only: never a short-sale."""
    return int(np.nanargmax(pred)) if np.isfinite(pred).any() else None


def simulate(h: History, t: int, s: int, stop: float = STOP, value: float = VALUE) -> dict:
    """Bought at the entry bar's close. From the next bar, sold when the price falls `stop`
    below the highest price since the buy (so the stop-loss moves up with the price, never
    down), else at 3:10 PM. A stop jumped over between bars fills at that bar's open."""
    e = h.C[t, ENTRY_BAR, s] * (1 + D.SLIPPAGE)
    sp = e * (1 - stop)
    px, kind, when = None, "3:10 PM", D.EXIT_BAR
    for b in range(ENTRY_BAR + 1, D.EXIT_BAR):
        lo, hi, o = h.L[t, b, s], h.H[t, b, s], h.O[t, b, s]
        if not np.isfinite(lo):
            continue
        if lo <= sp:
            px, kind, when = min(o, sp), "stop-loss" if sp < e else "trailing stop", b
            break
        sp = max(sp, hi * (1 - stop))
    if px is None:
        px = float(exit_prices(h.O[t:t + 1, :, s:s + 1], h.C[t:t + 1, :, s:s + 1])[0, 0])
    px *= (1 - D.SLIPPAGE)
    sh = float(D.shares_for(value, e))
    pnl = float(D.trade_pnl(sh, e, px, 1)) if sh >= 1 else 0.0
    return {"entry": float(e), "exit": float(px), "shares": sh, "pnl": pnl, "net": pnl / (sh * e) if sh >= 1 else 0.0,
            "gross": px / e - 1, "how": kind, "exit_time": D.bar_time(when)}


def random_day(h: History, t: int, stop: float = STOP) -> float:
    """What buying a random usable stock earns on average that session."""
    nets = [simulate(h, t, s, stop)["net"] for s in np.nonzero(h.ok[t])[0]]
    return float(np.mean(nets)) if nets else float("nan")


def session_pick(h: History, model: dict, t: int) -> dict | None:
    pred = np.full(len(h.symbols), np.nan)
    m = h.ok[t]
    if not m.any():
        return None
    pred[m] = predict(model, h.F[t][m])
    s = pick_of(pred)
    if s is None:
        return None
    order = np.argsort(-np.nan_to_num(pred, nan=-np.inf))[:5]
    r = simulate(h, t, s)
    return {"date": str(h.dates[t].date()), "sym": h.symbols[s], "side": 1, "pred": float(pred[s]), **r,
            "runners": [[h.symbols[k], float(pred[k])] for k in order[1:] if np.isfinite(pred[k])]}


def walk_forward(h: History, log=print) -> dict:
    """Refit every REFIT_EVERY sessions on all earlier sessions; pick and trade each session after."""
    days, rand = [], []
    for start in range(FIRST_TEST, len(h.dates), REFIT_EVERY):
        tr = h.ok.copy()
        tr[start:] = False
        if tr.sum() < MIN_TRAIN_ROWS:
            continue
        model = fit(h.F[tr], h.fwd[tr])
        for t in range(start, min(start + REFIT_EVERY, len(h.dates))):
            p = session_pick(h, model, t)
            if p:
                days.append(p)
                rand.append(random_day(h, t))
    if not days:
        return {"days": []}
    net = np.array([d["net"] for d in days])
    pnl = np.array([d["pnl"] for d in days])
    out = {"from": days[0]["date"], "to": days[-1]["date"], "sessions": len(days), "value": VALUE, "stop": STOP,
           "avg_net": float(net.mean()), "avg_gross": float(np.mean([d["gross"] for d in days])),
           "win_rate": float((pnl > 0).mean()), "total": float(pnl.sum()), "stops": int(sum(d["how"] == "stop-loss" for d in days)),
           "random_avg_net": float(np.nanmean(rand)), "random_total": float(np.nansum(rand) * VALUE),
           "best": max(days, key=lambda d: d["pnl"]), "worst": min(days, key=lambda d: d["pnl"]),
           "days": [[d["date"], d["sym"], d["side"], round(d["pnl"], 2), d["how"]] for d in days]}
    log(f"Daily pick walk-forward {out['from']} to {out['to']}: {out['sessions']} sessions, avg {out['avg_net']:+.3%} a trade "
        f"after charges (gross {out['avg_gross']:+.3%}), total Rs {out['total']:+,.0f} at Rs {VALUE:,.0f}; random picks {out['random_avg_net']:+.3%}")
    return out


# --------------------------------------------------------------------------
# What the page needs for the next session
# --------------------------------------------------------------------------

def next_inputs(h_daily: D.Daily, nifty_daily: D.Daily, ip: D.Intraday, industry: dict, skip: set) -> dict:
    """Per stock (tomorrow's universe): yesterday's close, ATR, normal first-5-minute
    volume, industry and the 15 daily numbers, as of the latest close."""
    daily = weekdays_only(h_daily)
    nd = weekdays_only(nifty_daily)
    df = daily_features(daily)
    mk = market_daily(nd)
    last = len(daily.dates) - 1
    turn = df["turn20"][last]
    order = [int(k) for k in np.argsort(-np.nan_to_num(turn, nan=-1.0), kind="stable") if np.isfinite(turn[k])][:UNIVERSE]
    # normal first-5-minute volume over the last sessions in the 5-minute data
    v15avg = {}
    if ip is not None and len(ip.dates):
        V, O = ip.V, ip.O
        v15 = np.where(np.isfinite(O[:, 0]), np.nansum(V[:, :DECIDE_BARS], axis=1), np.nan)[-VOL_DAYS:]
        avg = normal_volume(v15)
        v15avg = {s: float(avg[j]) for j, s in enumerate(ip.symbols) if np.isfinite(avg[j])}
    r = lambda x: None if x is None or not np.isfinite(x) else round(float(x), 6)
    stocks = []
    for k in order:
        s = daily.symbols[k]
        vals = [r(df[f][last, k]) for f in DAILY]
        stocks.append([s, r(daily.close[last, k]), r(df["atr"][last, k]), r(v15avg.get(s)), industry.get(s, "") or "", vals,
                       1 if s in skip else 0])
    return {"as_of": str(daily.dates[last].date()), "fields": ["sym", "pc", "atr", "v15avg", "industry", "daily", "skip"],
            "daily_names": DAILY,
            "stocks": stocks, "nifty": {"pc": r(mk["close"][-1]), "trend": r(mk["trend"][-1]), "ret1": r(mk["ret1"][-1])}}


def update(path: Path, full: bool, ip: D.Intraday | None, nifty_ip: D.Intraday | None, daily: D.Daily,
           nifty_daily: D.Daily | None, industry: dict, skip: set, fo: list | None = None, log=print) -> dict | None:
    """Full run: refit on the whole year and redo the walk-forward test. Every run:
    add the sessions not yet in the practice record (picked with the model as it
    was before them), and the next session's inputs. `fo`: the F&O stocks, the only
    ones picked from; without it, the list saved last time. A record made by an
    older method is kept apart, under "earlier"."""
    try:
        old = json.loads(path.read_text())
    except Exception:
        old = {}
    if old.get("schema") != SCHEMA:
        earlier = [{"list": EARLIER_LISTS.get(old.get("schema"), "an earlier list"), "record": old["record"]}] if old.get("record") else []
        old = {"earlier": old.get("earlier", []) + earlier}
    fo = sorted(fo or old.get("fo") or [])
    if not fo:
        log("Daily pick not updated: no F&O list.")
        return None
    if nifty_daily is None or ip is None or nifty_ip is None:
        log("Daily pick not updated: missing prices.")
        return None
    j = [k for k, x in enumerate(daily.symbols) if x in set(fo)]
    daily = D.Daily(daily.dates, [daily.symbols[k] for k in j],
                    *(a[:, j] for a in (daily.open, daily.high, daily.low, daily.close, daily.volume)))
    syms = [x for x in ip.symbols if x in set(daily.symbols)]
    if syms != list(ip.symbols):
        j = [ip.symbols.index(x) for x in syms]
        ip = D.Intraday(ip.dates, syms, *(a[:, :, j] for a in (ip.O, ip.H, ip.L, ip.C, ip.V)))
    sub = D.Daily(daily.dates, syms, *(a[:, [daily.symbols.index(s) for s in syms]]
                                       for a in (daily.open, daily.high, daily.low, daily.close, daily.volume)))
    h = build_history(ip, nifty_ip, sub, nifty_daily, industry)
    out = {"schema": SCHEMA, "generated_at": dt.datetime.now(S.IST).isoformat(timespec="minutes"),
           "features": FEATURES, "rules": {"list": "fo", "universe": UNIVERSE, "decide": D.bar_time(DECIDE_BARS), "entry": D.bar_time(ENTRY_BAR + 1), "side": "buy", "exit": D.bar_time(D.EXIT_BAR),
                                           "stop": STOP, "value": VALUE, "slippage": D.SLIPPAGE, "max_price": MAX_PRICE,
                                           "min_price": MIN_PRICE, "max_gap": MAX_GAP},
           "model": old.get("model"), "test": old.get("test"), "record": old.get("record", []),
           "earlier": old.get("earlier", []), "fo": fo}
    if full and h.ok.sum() >= MIN_FIT_ROWS:
        out["test"] = walk_forward(h, log)
        model = fit(h.F[h.ok], h.fwd[h.ok])
        model["trained"] = {"from": str(h.dates[0].date()), "to": str(h.dates[-1].date()), "rows": int(h.ok.sum())}
        out["model"] = model
    model = out["model"]
    if model:
        done = {r["date"] for r in out["record"]}
        for t in range(len(h.dates)):
            day = str(h.dates[t].date())
            # only sessions after the model's own data: the record never uses hindsight
            if day <= model["trained"]["to"] or day in done:
                continue
            p = session_pick(h, model, t)
            if p:
                out["record"].append({k: p[k] for k in ("date", "sym", "side", "pred", "entry", "exit", "shares", "pnl", "net", "how", "exit_time")})
        out["record"] = sorted(out["record"], key=lambda r: r["date"])[-250:]
    out["inputs"] = next_inputs(daily, nifty_daily, ip, industry, skip)
    return out
