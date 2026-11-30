// The day's best intraday trade at 9:30 AM: the same numbers and rules as
// screener/daypick.py, for live 5-minute prices. No page code here, so Node can
// check it against Python (screener/test_daypick.py).
(function (root, factory) {
  const api = factory(typeof module === 'object' && module.exports ? require('./daylogic.js') : root.DayLogic);
  if (typeof module === 'object' && module.exports) module.exports = api;
  else root.PickLogic = api;
})(typeof self !== 'undefined' ? self : this, function (DL) {
  'use strict';

  const DECIDE_BARS = 3, ENTRY_BAR = 3;   // decide on 9:15-9:29, buy at the 9:30 bar's close (~9:35)
  const OPEN = 9 * 60 + 15, N_BARS = 76, IST = 19800;

  // One session's 5-minute slots with volume, like daytrade.to_sessions: bars on the
  // 5-minute grid from 9:15, positive prices, high/low widened to hold open and close.
  function slots(feed, day) {
    const s = { o: Array(N_BARS).fill(null), h: Array(N_BARS).fill(null), l: Array(N_BARS).fill(null), c: Array(N_BARS).fill(null), v: Array(N_BARS).fill(null) };
    if (!feed || !Array.isArray(feed.t)) return s;
    for (let i = 0; i < feed.t.length; i++) {
      const t = +feed.t[i];
      if (new Date((t + IST) * 1000).toISOString().slice(0, 10) !== day) continue;
      const m = Math.floor(((t + IST) % 86400) / 60);
      if (m < OPEN || (m - OPEN) % 5) continue;
      const b = (m - OPEN) / 5;
      if (b >= N_BARS) continue;
      const o = +feed.o[i], h = +feed.h[i], l = +feed.l[i], c = +feed.c[i];
      if (!(o > 0 && h > 0 && l > 0 && c > 0)) continue;
      s.o[b] = o; s.h[b] = Math.max(h, o, c); s.l[b] = Math.min(l, o, c); s.c[b] = c;
      s.v[b] = Math.max(0, +(feed.v ? feed.v[i] : 0) || 0);
    }
    return s;
  }

  // The first 15 minutes; null unless all three bars are there.
  function first15(s) {
    for (let b = 0; b < DECIDE_BARS; b++) if (s.o[b] == null || s.v[b] == null) return null;
    const o = s.o[0], c = s.c[DECIDE_BARS - 1];
    let hi = -Infinity, lo = Infinity, v = 0, pv = 0;
    for (let b = 0; b < DECIDE_BARS; b++) {
      hi = Math.max(hi, s.h[b]); lo = Math.min(lo, s.l[b]); v += s.v[b];
      pv += (s.h[b] + s.l[b] + s.c[b]) / 3 * s.v[b];
    }
    return { o, c, hi, lo, v, vwap: v > 0 ? pv / v : NaN };
  }

  const num = x => (x == null ? NaN : +x);
  const clip = (x, a, b) => Math.min(b, Math.max(a, x));

  // Score every stock. inputs: data/daypick.json "inputs"; model: its "model";
  // sess: {symbol: slots(...)} for today; nifty: slots for the Nifty 50.
  function score(inputs, model, rules, sess, nifty) {
    const f = inputs.fields, at = k => f.indexOf(k);
    const n15 = nifty && nifty.o[0] != null && nifty.c[DECIDE_BARS - 1] != null ? { o: nifty.o[0], c: nifty.c[DECIDE_BARS - 1] } : null;
    if (!n15 || !(inputs.nifty && inputs.nifty.pc > 0)) return null;
    const nGap = n15.o / inputs.nifty.pc - 1, nR15 = n15.c / n15.o - 1;
    const rows = inputs.stocks.map(r => {
      const sym = r[at('sym')], q = sess[sym] ? first15(sess[sym]) : null;
      return { sym, r, q, r15: q ? q.c / q.o - 1 : NaN, industry: r[at('industry')] || '' };
    });
    // the move against the other stocks of its industry (3 or more with a 15-minute move)
    const groups = {};
    for (const x of rows) if (x.industry && isFinite(x.r15)) (groups[x.industry] = groups[x.industry] || []).push(x);
    for (const x of rows) {
      const g = x.industry && groups[x.industry];
      x.sec15 = g && g.length >= 3 && isFinite(x.r15)
        ? x.r15 - (g.reduce((a, y) => a + y.r15, 0) - x.r15) / (g.length - 1) : x.r15 - nR15;
    }
    const out = [];
    for (const x of rows) {
      const r = x.r, q = x.q, pc = num(r[at('pc')]), atr = num(r[at('atr')]), v15avg = num(r[at('v15avg')]);
      const daily = r[at('daily')].map(num);
      let feats = null, price = NaN, gap = NaN;
      if (q) {
        gap = q.o / pc - 1;
        const r15 = x.r15, rvol = Math.log(q.v / v15avg);
        const intra = {
          gap, r15, rel15: r15 - nR15, relgap: gap - nGap, sec15: x.sec15,
          range15: (q.hi - q.lo) / pc / atr, pos15: q.hi > q.lo ? (q.c - q.lo) / (q.hi - q.lo) : NaN,
          rvol15: rvol, vdev: q.c / q.vwap - 1,
        };
        intra.r15xn = r15 * Math.sign(nR15);
        intra.gapxn = gap * Math.sign(nGap);
        intra.r15xrv = r15 * clip(rvol, -2, 3);
        const market = { n_gap: nGap, n_r15: nR15, n_trend: num(inputs.nifty.trend), n_ret1: num(inputs.nifty.ret1) };
        const names = inputs.daily_names || DAILY_NAMES;
        const named = { ...Object.fromEntries(names.map((k, i) => [k, daily[i]])), ...intra, ...market };
        feats = model.features.map(k => (k in named ? named[k] : NaN));
        price = q.c;
      }
      const ok = !!feats && feats.every(v => isFinite(v)) && Math.abs(gap) < rules.max_gap
        && price <= rules.max_price && price >= rules.min_price && !r[at('skip')];
      let pred = NaN;
      if (ok) {
        pred = model.b;
        for (let i = 0; i < feats.length; i++) pred += clip((feats[i] - model.mu[i]) / model.sd[i], -model.clip, model.clip) * model.w[i];
      }
      out.push({ sym: x.sym, ok, pred, price, gap, x: feats });
    }
    const good = out.filter(o => o.ok).sort((a, b) => Math.abs(b.pred) - Math.abs(a.pred) || (a.sym < b.sym ? -1 : 1));
    const pick = good.length ? { ...good[0], side: good[0].pred > 0 ? 1 : -1 } : null;
    return { rows: out, ranked: good, pick, nGap, nR15, counted: good.length };
  }
  const DAILY_NAMES = ['ret1', 'ret5', 'ret20', 'ret60', 'd20', 'd50', 'd200', 'rsi2', 'rsi14', 'atr', 'pos', 'rvold', 'hi52', 'lo52', 'nr7'];

  // Follow the trade like the test: in at the 9:30 bar's close, stop-loss from the
  // next bar (a level jumped over fills at that bar's open), out at 3:10 PM.
  function follow(s, side, stop, final = false, value = 10000) {
    let last = -1;
    for (let b = N_BARS - 1; b >= 0; b--) if (s.c[b] != null) { last = b; break; }
    const out = { last, now: last >= 0 ? s.c[last] : null };
    // the 9:30 bar is finished once a later bar exists (or the session is over)
    if (s.c[ENTRY_BAR] == null || (last <= ENTRY_BAR && !final)) return { ...out, state: 'waiting' };
    const e = s.c[ENTRY_BAR] * (1 + DL.SLIPPAGE * side);
    const sp = e * (1 - side * stop);
    const done = (px, b, state) => {
      const p = px * (1 - DL.SLIPPAGE * side), sh = DL.sharesFor(value, e);
      return { ...out, state, entry: e, stopPx: sp, px: p, exitTime: DL.barTime(b), shares: sh, pnl: sh >= 1 ? DL.tradePnl(sh, e, p, side) : 0 };
    };
    for (let b = ENTRY_BAR + 1; b < DL.EXIT_BAR && b <= last; b++) {
      if (s.l[b] == null) continue;
      if ((side > 0 && s.l[b] <= sp) || (side < 0 && s.h[b] >= sp)) {
        const o = s.o[b];
        return done((side > 0 && o < sp) || (side < 0 && o > sp) ? o : sp, b, 'stop');
      }
    }
    if (s.o[DL.EXIT_BAR] != null) return done(s.o[DL.EXIT_BAR], DL.EXIT_BAR, 'time');
    if (final) {
      for (let b = DL.EXIT_BAR - 1; b >= 0; b--) if (s.c[b] != null) return done(s.c[b], DL.EXIT_BAR, 'time');
    }
    const sh = DL.sharesFor(value, e);
    return { ...out, state: 'open', entry: e, stopPx: sp, shares: sh, pnl: sh >= 1 && out.now ? DL.tradePnl(sh, e, out.now * (1 - DL.SLIPPAGE * side), side) : null };
  }

  return { DECIDE_BARS, ENTRY_BAR, DAILY_NAMES, slots, first15, score, follow };
});
