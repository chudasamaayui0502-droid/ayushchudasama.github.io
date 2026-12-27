"""Tests for the day's best intraday trade. Run: python -m pytest screener -q"""
import datetime as dt
import json
import shutil
import subprocess
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

import daypick as P
import daytrade as D

FAR = dt.datetime(2030, 1, 1, tzinfo=dt.timezone(dt.timedelta(hours=5, minutes=30)))


def world(n=40, n_daily=320, n_sess=70, seed=3):
    """Made-up stocks: daily bars, and for the last n_sess days 5-minute bars whose
    daily bar is exactly their sum (so yesterday's 5-minute close = the official close)."""
    rng = np.random.default_rng(seed)
    days = pd.bdate_range("2025-01-01", periods=n_daily)
    sess = days[-n_sess:]
    times = [pd.Timedelta(minutes=9 * 60 + 15 + 5 * b) for b in range(D.N_BARS)]

    def one(price, vol, drift):
        daily, five = [], []
        p = price
        for d in days:
            if d in sess:
                o = p * np.exp(rng.normal(0, 0.008))
                path = o * np.exp(np.cumsum(rng.normal(drift, 0.003, D.N_BARS)))
                opens = np.r_[o, path[:-1]]
                hi = np.maximum(opens, path) * (1 + rng.uniform(0, 0.002, D.N_BARS))
                lo = np.minimum(opens, path) * (1 - rng.uniform(0, 0.002, D.N_BARS))
                v = rng.uniform(0.5, 1.5, D.N_BARS) * vol / D.N_BARS
                five += [(d + tm, opens[b], hi[b], lo[b], path[b], v[b]) for b, tm in enumerate(times)]
                daily.append((d, opens[0], hi.max(), lo.min(), path[-1], v.sum()))
                p = path[-1]
            else:
                c = p * np.exp(rng.normal(drift * 20, 0.015))
                o = p * np.exp(rng.normal(0, 0.005))
                daily.append((d, o, max(o, c) * 1.01, min(o, c) * 0.99, c, vol * rng.uniform(0.7, 1.3)))
                p = c
        mk = lambda rows: pd.DataFrame(rows, columns=["t", "o", "h", "l", "c", "v"]).set_index("t")
        return mk(daily), mk(five)

    syms = [f"S{k:02d}" for k in range(n)]
    daily, five = {}, {}
    for k, s in enumerate(syms):
        daily[s], five[s] = one(50 + 40 * k, 1e6 * (1 + k % 7), rng.normal(0, 0.0004))
    nd, n5 = one(20000, 1e9, 0.0001)
    ind = {s: ["Banks", "IT", "Auto", "Pharma", ""][k % 5] for k, s in enumerate(syms)}
    ip = D.to_sessions(five, now=FAR)
    nip = D.to_sessions({"NIFTY": n5}, now=FAR)
    return ip, nip, D.to_daily(daily, list(ip.symbols), now=FAR), D.to_daily({"NIFTY": nd}, ["NIFTY"], now=FAR), ind, five, n5


@pytest.fixture(scope="module")
def w():
    return world()


def cut(ip, nip, daily, nd, k):
    """The same world without its last k sessions."""
    ip2 = D.Intraday(ip.dates[:-k], ip.symbols, *(a[:-k] for a in (ip.O, ip.H, ip.L, ip.C, ip.V)))
    nip2 = D.Intraday(nip.dates[:-k], nip.symbols, *(a[:-k] for a in (nip.O, nip.H, nip.L, nip.C, nip.V)))
    dl2 = D.Daily(daily.dates[:-k], daily.symbols, *(a[:-k] for a in (daily.open, daily.high, daily.low, daily.close, daily.volume)))
    nd2 = D.Daily(nd.dates[:-k], nd.symbols, *(a[:-k] for a in (nd.open, nd.high, nd.low, nd.close, nd.volume)))
    return ip2, nip2, dl2, nd2


def test_history_uses_only_the_first_15_minutes_and_earlier_days(w):
    ip, nip, daily, nd, ind, *_ = w
    h = P.build_history(ip, nip, daily, nd, ind)
    assert h.ok.sum() > 0.8 * h.ok.size - 40 * 30  # most stock-sessions are usable (the first ~20 lack the volume normal)
    t = len(h.dates) - 10
    # scramble everything after 9:30 on session t and all later sessions
    ip2 = D.Intraday(ip.dates, ip.symbols, *(a.copy() for a in (ip.O, ip.H, ip.L, ip.C, ip.V)))
    rng = np.random.default_rng(9)
    for a in (ip2.O, ip2.H, ip2.L, ip2.C):
        a[t, P.DECIDE_BARS:] *= rng.uniform(0.8, 1.2, a[t, P.DECIDE_BARS:].shape)
        a[t + 1:] *= rng.uniform(0.8, 1.2, a[t + 1:].shape)
    ip2.V[t + 1:] *= 3
    dl2 = D.Daily(daily.dates, daily.symbols, daily.open, daily.high, daily.low, daily.close.copy(), daily.volume)
    dl2.close[-9:] *= 1.3  # later official closes
    h2 = P.build_history(ip2, nip, dl2, nd, ind)
    same = lambda a, b: np.array_equal(a, b, equal_nan=True)
    assert same(h.F[:t + 1], h2.F[:t + 1])


def test_sector_move_is_against_the_other_stocks_of_its_industry():
    r15 = np.array([0.01, 0.02, 0.03, 0.05, np.nan, 0.04, -0.01])
    ind = np.array(["A", "A", "A", "B", "A", "B", ""])
    out = P.sector_rel(r15, ind, 0.002)
    assert out[0] == pytest.approx(0.01 - 0.025) and out[2] == pytest.approx(0.03 - 0.015)
    assert out[3] == pytest.approx(0.05 - 0.002)  # only 2 stocks in B: against the Nifty
    assert out[6] == pytest.approx(-0.01 - 0.002) and np.isnan(out[4])


def test_trade_rules_stop_gap_through_and_3_10(w):
    ip, nip, daily, nd, ind, *_ = w
    h = P.build_history(ip, nip, daily, nd, ind)
    t, s = len(h.dates) - 1, 0
    for a in (h.O, h.H, h.L, h.C):
        a[t, :, s] = 100.0
    e = 100 * (1 + D.SLIPPAGE)
    r = P.simulate(h, t, s, +1)
    assert r["how"] == "3:10 PM" and r["exit"] == pytest.approx(100 * (1 - D.SLIPPAGE))
    sh = float(D.shares_for(P.VALUE, e))
    assert r["shares"] == sh and r["pnl"] == pytest.approx(float(D.trade_pnl(sh, e, r["exit"], 1)))
    h.L[t, 20, s] = 98.0  # touches the 1.5% stop
    r = P.simulate(h, t, s, +1)
    assert r["how"] == "stop-loss" and r["exit_time"] == D.bar_time(20)
    assert r["exit"] == pytest.approx(e * (1 - P.STOP) * (1 - D.SLIPPAGE))
    h.O[t, 20, s] = 97.0  # opened below the stop: filled at the open
    assert P.simulate(h, t, s, +1)["exit"] == pytest.approx(97.0 * (1 - D.SLIPPAGE))
    h.H[t, 30, s] = 103.0
    r = P.simulate(h, t, s, -1)  # a short-sale stops out when the price rises 1.5%
    assert r["how"] == "stop-loss" and r["exit_time"] == D.bar_time(30)


def test_walk_forward_fits_only_on_earlier_sessions(w, monkeypatch):
    ip, nip, daily, nd, ind, *_ = w
    h = P.build_history(ip, nip, daily, nd, ind)
    monkeypatch.setattr(P, "FIRST_TEST", 40)
    monkeypatch.setattr(P, "REFIT_EVERY", 10)
    seen = []
    real = P.fit
    monkeypatch.setattr(P, "fit", lambda X, y, alpha=P.ALPHA: seen.append(X.copy()) or real(X, y, alpha))
    out = P.walk_forward(h, log=lambda *a: None)
    starts = [s for s in range(40, len(h.dates), 10) if h.ok[:s].sum() >= P.MIN_TRAIN_ROWS]
    assert len(starts) >= 2 and len(seen) == len(starts)
    for X, start in zip(seen, starts):
        assert np.array_equal(X, h.F[:start][h.ok[:start]])
    assert out["sessions"] == len(h.dates) - starts[0] and out["days"][0][0] == str(h.dates[starts[0]].date())
    json.dumps(out)


def test_practice_record_never_uses_hindsight_and_keeps_old_entries(w, tmp_path, monkeypatch):
    ip, nip, daily, nd, ind, *_ = w
    monkeypatch.setattr(P, "FIRST_TEST", 40)
    monkeypatch.setattr(P, "MIN_FIT_ROWS", 500)
    path = tmp_path / "daypick.json"
    trained = P.update(path, True, *cut(ip, nip, daily, nd, 5)[:2], cut(ip, nip, daily, nd, 5)[2], cut(ip, nip, daily, nd, 5)[3],
                       ind, set(), fo=list(ip.symbols), log=lambda *a: None)
    assert trained["record"] == [] and trained["model"]["trained"]["to"] == str(ip.dates[-6].date())
    path.write_text(json.dumps(trained))
    later = P.update(path, False, ip, nip, daily, nd, ind, {"S01"}, log=lambda *a: None)
    days = [r["date"] for r in later["record"]]
    assert days == [str(d.date()) for d in ip.dates[-5:]]
    assert later["model"] == trained["model"] and later["test"] == trained["test"]  # not refitted on a normal evening
    h = P.build_history(ip, nip, daily, nd, ind)
    p = P.session_pick(h, trained["model"], len(h.dates) - 1)
    assert later["record"][-1]["sym"] == p["sym"] and later["record"][-1]["pnl"] == pytest.approx(p["pnl"])
    # a later evening keeps what was written
    old = json.loads(json.dumps(later))
    old["record"][0]["pnl"] = 123.0
    path.write_text(json.dumps(old))
    again = P.update(path, False, ip, nip, daily, nd, ind, set(), log=lambda *a: None)
    assert again["record"][0]["pnl"] == 123.0 and len(again["record"]) == 5
    inp = later["inputs"]
    assert inp["as_of"] == str(daily.dates[-1].date()) and len(inp["stocks"]) == 40
    assert {r[0] for r in inp["stocks"] if r[-1]} == {"S01"}
    json.dumps(later, allow_nan=False)


def test_picks_only_fo_stocks_and_keeps_the_earlier_record_apart(w, tmp_path, monkeypatch):
    ip, nip, daily, nd, ind, *_ = w
    monkeypatch.setattr(P, "FIRST_TEST", 40)
    monkeypatch.setattr(P, "MIN_FIT_ROWS", 500)
    path, quiet = tmp_path / "daypick.json", lambda *a: None
    c = cut(ip, nip, daily, nd, 3)
    row = {"date": "2026-12-22", "sym": "S39", "side": -1, "pnl": 1853.0}
    path.write_text(json.dumps({"schema": 1, "model": {"old": 1}, "test": {"old": 1}, "record": [row]}))
    assert P.update(path, True, *c, ind, set(), fo=[], log=quiet) is None  # no list at all: leave the page as it is
    fo = [s for s in ip.symbols if int(s[1:]) < 30]
    out = json.loads(json.dumps(P.update(path, True, *c, ind, set(), fo=fo + ["NOTLISTED"], log=quiet), allow_nan=False))
    assert out["earlier"] == [{"list": "the 300 most traded stocks", "record": [row]}] and out["record"] == []
    assert "old" not in out["model"] and "old" not in out["test"]  # the old method's model and test are gone
    assert {r[0] for r in out["inputs"]["stocks"]} == set(fo) and {d[1] for d in out["test"]["days"]} <= set(fo)
    assert out["model"]["trained"]["rows"] <= len(fo) * len(c[0].dates)
    path.write_text(json.dumps(out))
    later = P.update(path, False, ip, nip, daily, nd, ind, set(), fo=[], log=quiet)  # NSE down: last night's list
    assert later["fo"] == out["fo"] and len(later["record"]) == 3 and {r["sym"] for r in later["record"]} <= set(fo)
    assert later["earlier"] == out["earlier"]


NODE = shutil.which("node")
STOCKS = Path(__file__).resolve().parent.parent / "stocks"


def feed(df: pd.DataFrame, day) -> dict:
    """A day's 5-minute bars as the chart feed sends them."""
    x = df[df.index.normalize() == day]
    t = [int(pd.Timestamp(i).tz_localize("Asia/Kolkata").timestamp()) for i in x.index]
    return {"s": "ok", "t": t, **{k: x[k].round(4).tolist() for k in "ohlcv"}}


@pytest.mark.skipif(NODE is None, reason="needs Node.js")
def test_page_scores_and_follows_like_the_engine(w, tmp_path):
    ip, nip, daily, nd, ind, five, n5 = w
    h = P.build_history(ip, nip, daily, nd, ind)
    t = len(h.dates) - 1
    model = P.fit(h.F[:t][h.ok[:t]], h.fwd[:t][h.ok[:t]])
    # what the page gets: last night's inputs, and today's 5-minute bars (rounded like the feed)
    ipc, _, dlc, ndc = cut(ip, nip, daily, nd, 1)
    inputs = json.loads(json.dumps(P.next_inputs(dlc, ndc, ipc, ind, set())))
    day = h.dates[t]
    feeds = {s: feed(five[s], day) for s in ip.symbols}
    nfeed = feed(n5, day)
    rules = {"max_gap": P.MAX_GAP, "max_price": P.MAX_PRICE, "min_price": P.MIN_PRICE}
    script = tmp_path / "t.js"
    script.write_text(f"""
      const PL = require({json.dumps(str(STOCKS / 'picklogic.js'))});
      const day = {json.dumps(str(day.date()))};
      const feeds = {json.dumps(feeds)}, nifty = PL.slots({json.dumps(nfeed)}, day);
      const sess = Object.fromEntries(Object.entries(feeds).map(([k, f]) => [k, PL.slots(f, day)]));
      const r = PL.score({json.dumps(inputs)}, {json.dumps(model)}, {json.dumps(rules)}, sess, nifty);
      const f = PL.follow(sess[r.pick.sym], r.pick.side, {P.STOP}, true, {P.VALUE});
      console.log(JSON.stringify({{preds: Object.fromEntries(r.rows.filter(x => x.ok).map(x => [x.sym, x.pred])), pick: r.pick.sym, side: r.pick.side,
        follow: {{state: f.state, pnl: f.pnl, time: f.exitTime}}}}));
    """)
    out = json.loads(subprocess.run([NODE, str(script)], capture_output=True, text=True, check=True).stdout)
    py = {}
    m = h.ok[t]
    for s, p in zip(np.array(h.symbols)[m], P.predict(model, h.F[t][m])):
        py[s] = p
    assert set(out["preds"]) == set(py) and len(py) > 20
    for s, p in py.items():
        assert out["preds"][s] == pytest.approx(p, abs=2e-5)
    pk = P.session_pick(h, model, t)
    assert out["pick"] == pk["sym"] and out["side"] == pk["side"]
    assert out["follow"]["pnl"] == pytest.approx(pk["pnl"], abs=0.05)
    assert out["follow"]["state"] == ("stop" if pk["how"] == "stop-loss" else "time") and out["follow"]["time"] == pk["exit_time"]
