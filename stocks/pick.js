'use strict';

// The day's best intraday trade: picked live at about 9:31 AM from the first
// 15 minutes of the F&O stocks (PickLogic, the same rules as
// screener/daypick.py), then followed every minute until 3:10 PM.
(() => {
  const PL = window.PickLogic, LL = window.LiveLogic;
  const FEED = 'https://priceapi.moneycontrol.com/techCharts/indianMarket';
  const KEY = 'pick.today';
  let G, DP;
  const st = { timer: null, busy: false, msg: '', progress: null, day: null, prevDay: null, sess: null, follow: null, at: null, started: false };
  const $ = sel => document.querySelector(sel);
  const nowSec = () => Math.floor(Date.now() / 1000);

  function clock() {
    const t = nowSec(), d = new Date((t + LL.IST) * 1000);
    return { day: d.toISOString().slice(0, 10), min: LL.istMinute(t), weekend: [0, 6].includes(d.getUTCDay()), time: d.toISOString().slice(11, 16) };
  }
  async function getJSON(url, ms = 15000) {
    const ctl = new AbortController(), timer = setTimeout(() => ctl.abort(), ms);
    try {
      const r = await fetch(url, { signal: ctl.signal, cache: 'no-store' });
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      return await r.json();
    } finally { clearTimeout(timer); }
  }
  const histUrl = (kind, sym, from, count) =>
    `${FEED}/${kind}/history?symbol=${encodeURIComponent(sym)}&resolution=5&from=${from}&to=${nowSec()}&countback=${count}&currencyCode=INR`;
  const store = {
    get() { try { const v = JSON.parse(localStorage.getItem(KEY)); return v && v.day ? v : null; } catch { return null; } },
    set(v) { try { localStorage.setItem(KEY, JSON.stringify(v)); } catch { /* private mode */ } },
  };
  const nameOf = sym => window.ScanUI?.nameOf?.(sym) || G.TD?.stocks?.[sym]?.name || sym;
  const word = side => (side > 0 ? 'BUY' : 'SHORT-SELL');
  const pctTxt = x => G.spct(x, 2);
  const rules = () => DP.rules;
  const listTxt = () => `${DP.inputs?.stocks?.length || ''} ${DP.rules.list === 'fo' ? 'F&amp;O stocks (large companies with futures and options, the easiest to buy and short-sell)' : 'most traded stocks'}`.trim();

  // The sessions in the Nifty's 5-minute feed: the latest one and the one before (the feed's
  // made-up bar on days with no session is dropped by LiveLogic.bars).
  async function sessions() {
    const feed = await getJSON(histUrl('index', 'in;NSX', nowSec() - 6 * 86400, 600));
    const days = LL.byDay(LL.bars(feed, true));
    if (!days.length) return null;
    const day = days[days.length - 1][0];
    return { day, prev: days.length > 1 ? days[days.length - 2][0] : null, nifty: PL.slots(feed, day) };
  }

  // Score all stocks once the first 15 minutes are final (a bar after 9:25 exists for the Nifty)
  async function makePick(s) {
    const inp = DP.inputs, f = inp.fields, from = Math.floor(Date.parse(`${s.day}T09:00:00+05:30`) / 1000);
    const syms = inp.stocks.map(r => r[f.indexOf('sym')]);
    const sess = {};
    let i = 0, done = 0, failed = 0;
    st.progress = { done: 0, of: syms.length };
    render();
    await Promise.all(Array.from({ length: 8 }, async () => {
      while (i < syms.length) {
        const sym = syms[i++];
        try { sess[sym] = PL.slots(await getJSON(histUrl('stock', sym, from, 100)), s.day); } catch { failed++; }
        done++;
        if (done % 25 === 0) { st.progress = { done, of: syms.length }; render(); }
      }
    }));
    st.progress = null;
    if (failed > 0.3 * syms.length) { st.msg = `Only ${syms.length - failed} of ${syms.length} charts came back; trying again in a minute.`; return null; }
    const res = PL.score(inp, DP.model, rules(), sess, s.nifty);
    if (!res || !res.pick) { st.msg = 'Not enough stocks had their first 15 minutes of prices; trying again in a minute.'; return null; }
    const p = res.pick;
    const v = { day: s.day, sym: p.sym, side: p.side, pred: p.pred, price: p.price, counted: res.counted, at: clock().time,
      runners: res.ranked.slice(1, 6).map(x => [x.sym, x.pred]) };
    store.set(v);
    window.DayUI?.notify?.([{ key: `${s.day}|pick|new`, title: `Today's pick: ${word(v.side)} ${v.sym}`,
      body: `Practice trade. Stop-loss ${(rules().stop * 100).toFixed(1)}%, out by 3:10 PM. See the Live tab.` }]);
    return v;
  }

  async function followPick(v) {
    const from = Math.floor(Date.parse(`${v.day}T09:00:00+05:30`) / 1000);
    const s = PL.slots(await getJSON(histUrl('stock', v.sym, from, 100)), v.day);
    const c = clock();
    const final = c.day !== v.day || c.min >= 15 * 60 + 31;
    const r = PL.follow(s, v.side, rules().stop, final, rules().value);
    if (r.state === 'stop' || r.state === 'time') {
      window.DayUI?.notify?.([{ key: `${v.day}|pick|${r.state}`, title: r.state === 'stop' ? `Stop-loss hit: ${v.sym}` : `3:10 PM: close ${v.sym}`,
        body: r.state === 'stop' ? `Your practice pick reached its stop-loss at ${r.exitTime}. ${v.side > 0 ? 'Sell' : 'Buy back'} now if your order didn't fill.`
          : `${v.side > 0 ? 'Sell' : 'Buy back'} now: intraday trades must be closed before Groww's 3:20 PM square-off.` }]);
    }
    return r;
  }

  async function tick() {
    if (st.busy || !DP?.model || !DP?.inputs) return;
    st.busy = true;
    st.msg = '';
    try {
      const s = await sessions();
      st.sess = s;
      const c = clock();
      if (s) {
        const today = s.day === c.day;
        const saved = store.get();
        const ready = s.nifty.c[PL.DECIDE_BARS] != null || !today || c.min >= 15 * 60 + 30;  // the 9:25 bar is final
        if (saved && saved.day === s.day) {
          st.follow = await followPick(saved);
        } else if (DP.inputs.as_of === s.prev && ready) {
          const v = await makePick(s);
          if (v) st.follow = await followPick(v);
        } else {
          st.follow = null;
        }
      }
      st.at = c.time;
    } catch (err) {
      st.msg = `The live price feed didn't answer (${err.message}); trying again in a minute.`;
    } finally {
      st.busy = false;
    }
    render();
  }

  function schedule() {
    clearTimeout(st.timer);
    st.timer = null;
    if (!st.started) return;
    const active = !document.hidden && G.currentTab() === 'live';
    if (!active && !window.DayUI?.alertsOn?.()) return;
    const c = clock();
    if (c.weekend || c.min < 9 * 60 + 14 || c.min > 15 * 60 + 35) return;
    const wait = c.min < 9 * 60 + 31 ? Math.max(10, (9 * 60 + 31 - c.min) * 60 - (nowSec() % 60) + 10) : 70 - (nowSec() % 60);
    st.timer = setTimeout(async () => { await tick(); schedule(); }, wait * 1000);
  }

  // ---- drawing ----
  function testLine() {
    const t = DP.test;
    if (!t || !t.sessions) return '<p class="muted">The test of this method runs with the next weekly update.</p>';
    return `<p>Tested on the past year, the way you would have used it (the model only knew the months before each day; ${G.inr(t.value)} a trade,
      Groww charges): <b>${t.sessions}</b> days, <b class="${G.cls(t.avg_net)}">${pctTxt(t.avg_net)}</b> a trade on average (${pctTxt(t.avg_gross)} before charges),
      <b class="${G.cls(t.total)}">${G.signedInr(t.total)}</b> in total, ${G.pct(t.win_rate, 0)} of days made money.
      Picking a random stock instead: ${pctTxt(t.random_avg_net)} a trade (${G.signedInr(t.random_total)}).</p>`;
  }
  // days, days that made money, total, and the total without the single best day (one lucky day isn't skill)
  function tally(r) {
    const total = r.reduce((a, x) => a + x.pnl, 0);
    return { n: r.length, won: r.filter(x => x.pnl > 0).length, total, rest: total - Math.max(0, ...r.map(x => x.pnl)) };
  }
  const restTxt = t => (t.n > 1 && t.total > 0 ? ` (<b class="${G.cls(t.rest)}">${G.signedInr(t.rest)}</b> without its best day)` : '');
  function earlierLine() {
    return (DP.earlier || []).filter(e => e.record?.length).map(e => {
      const t = tally(e.record), r = e.record;
      return `<p class="muted"><small>Before that it picked from ${G.esc(e.list)}: ${G.fmtDay(r[0].date)} to ${G.fmtDay(r[r.length - 1].date)}, ${t.n} days, ${t.won} made money,
        ${G.signedInr(t.total)} in total${restTxt(t)}. It now picks only F&amp;O stocks, so its record started again.</small></p>`;
    }).join('');
  }
  function recordLine() {
    const r = DP.record || [];
    if (!r.length) return `<p class="muted">Its practice record starts with the next trading day.</p>${earlierLine()}`;
    const t = tally(r), tot = t.total, won = t.won;
    const last = r[r.length - 1];
    return `<p>Practice record since ${G.fmtDay(r[0].date)}: <b>${r.length}</b> day${r.length === 1 ? '' : 's'}, ${won} made money,
      <b class="${G.cls(tot)}">${G.signedInr(tot)}</b> in total${restTxt(t)} at ${G.inr(DP.rules.value)} a trade. Latest (${G.fmtDay(last.date)}):
      ${word(last.side).toLowerCase()} ${G.esc(last.sym)}, <span class="${G.cls(last.pnl)}">${G.signedInr(last.pnl)}</span> (${last.how}).</p>${earlierLine()}`;
  }
  // a real recommendation only after a profitable test and 40+ days whose profit doesn't hang on one day
  const practice = () => !(DP.test?.avg_net > 0) || (DP.record || []).length < 40 || tally(DP.record).rest <= 0;

  function pickCard() {
    const v = store.get(), s = st.sess, c = clock(), r = st.follow;
    const live = v && s && v.day === s.day && v.day === c.day;
    if (!live) {
      // a pick from an earlier session: its result, then when the next one comes
      const past = v && s && v.day === s.day && r ? `<p>${G.fmtDay(v.day)}'s pick: ${word(v.side).toLowerCase()} <b>${G.esc(v.sym)}</b>${r.state === 'stop' || r.state === 'time'
        ? ` → ${r.state === 'stop' ? `stop-loss at ${r.exitTime}` : 'closed at 3:10 PM'}, <b class="${G.cls(r.pnl)}">${G.signedInr(r.pnl, 0)}</b> after charges` : ''}.</p>` : '';
      const holiday = !c.weekend && c.min > 9 * 60 + 25 && s && s.day !== c.day;  // no session today
      const when = c.weekend || holiday || c.min > 15 * 60 + 30 ? 'the next trading day' : 'today';
      // stale: older than the session before today (after the evening update they are for tomorrow: fine)
      const stale = s && s.day === c.day && DP.inputs.as_of < s.prev;
      return `${past}${holiday ? '<p>No trading today (a market holiday?).</p>' : ''}<h2>Picked at about 9:31 AM ${when}</h2>
        ${stale ? `<p class="error">Last night's numbers are from ${G.fmtDay(DP.inputs.as_of)}, not the session before today, so today's pick can't be made.</p>`
          : `<p>At 9:31 the page reads the first 15 minutes of the ${listTxt()}, works out ${DP.features.length} numbers for each,
            and picks the one the model expects to move most by 3:10 PM, up (buy) or down (short-sell). Keep this tab open, or turn alerts on.</p>`}
        ${st.progress ? `<p class="num">Reading charts… ${st.progress.done} of ${st.progress.of}</p>` : ''}`;
    }
    const sharesTxt = r && r.shares >= 1 ? `${r.shares} share${r.shares > 1 ? 's' : ''}` : `${Math.floor(DP.rules.value / v.price)} shares`;
    // after 9:35 the stop is measured from the 9:35 price, as in the test; before, from the latest price
    const ref = r && r.now ? r.now : v.price;
    const stopPx = r && r.stopPx ? r.stopPx : ref * (1 - v.side * DP.rules.stop);
    const stateTxt = !r ? '' : r.state === 'waiting' ? 'Waiting for the 9:35 price.'
      : r.state === 'open' ? `In the trade. Now <b class="num">${G.inr(r.now, 2)}</b>${r.pnl != null ? ` · <b class="${G.cls(r.pnl)}">${G.signedInr(r.pnl, 0)}</b> after charges if bought at 9:35 (${G.inr(r.entry, 2)})` : ''}.`
        : r.state === 'stop' ? `<b class="down">Stop-loss hit at ${r.exitTime}</b> (${G.inr(r.px, 2)}): <b class="${G.cls(r.pnl)}">${G.signedInr(r.pnl, 0)}</b> after charges.`
          : `<b>Closed at 3:10 PM</b> (${G.inr(r.px, 2)}): <b class="${G.cls(r.pnl)}">${G.signedInr(r.pnl, 0)}</b> after charges.`;
    return `<div class="pick-big ${v.side > 0 ? 'buy' : 'short'}">
        <span class="badge ${v.side > 0 ? 'good' : 'bad'}">${word(v.side)}</span>
        <b class="pick-sym">${G.esc(v.sym)}</b><small>${G.esc(nameOf(v.sym))}</small></div>
      <p>Picked at ${v.at} from ${v.counted} stocks. The model expects about <b>${pctTxt(v.pred)}</b> by 3:10 PM (a guess; often wrong).</p>
      ${r && (r.state === 'stop' || r.state === 'time') ? '' : `<ol class="steps">
        <li>${v.side > 0 ? 'Buy' : 'Short-sell (sell first)'} as an <b>Intraday</b> order around <b class="num">${G.inr(ref, 2)}</b>; for ${G.inr(DP.rules.value)}: about ${sharesTxt}.</li>
        <li>Stop-loss ${(DP.rules.stop * 100).toFixed(1)}%: about <b class="num">${G.inr(stopPx, 2)}</b>${r && r.stopPx ? ' (from the 9:35 price, as in the test)' : ''}.</li>
        <li>${v.side > 0 ? 'Sell' : 'Buy back'} by <b>3:10 PM</b> if the stop isn't hit.</li>
      </ol>`}
      <p class="num">${stateTxt}</p>
      <div class="btn-row"><button type="button" class="btn small" data-chart="${G.esc(v.sym)}" data-tf="5">Live chart</button></div>
      ${v.runners?.length ? `<p class="muted"><small>Next best: ${v.runners.map(([sym, p]) => `${G.esc(sym)} ${p > 0 ? '▲' : '▼'}${G.pct(Math.abs(p), 2)}`).join(' · ')}</small></p>` : ''}`;
  }

  function render() {
    if (!DP) return;
    const box = $('#dayPick');
    if (box && st.started) {
      box.innerHTML = !DP.model || !DP.inputs
        ? `<div class="card"><span class="label">Today's best intraday trade</span><p>The model is trained with the next weekly update.</p></div>`
        : `<div class="card pick-card">
          <span class="label">Today's best intraday trade${practice() ? ' · practice' : ''}</span>
          ${practice() ? '<p class="warn-inline"><small><b>Practice only: follow it on paper, not with money.</b> In its test it lost money after charges; it becomes a real recommendation only if its live record turns profitable over many weeks.</small></p>' : ''}
          ${pickCard()}
          ${st.msg ? `<p class="error">${G.esc(st.msg)}</p>` : ''}
          <details><summary>How good is it?</summary>${testLine()}${recordLine()}
            <p class="muted"><small>${DP.features.length} numbers per stock: the opening gap; the first 15 minutes' move, range, volume (against its normal) and VWAP;
            the move against the Nifty and against its own sector; and its daily chart (1-60 day returns, distance from the 20/50/200-day averages, RSI,
            volatility, 52-week high and low). A ridge regression weighs them, refitted every week on the past year.</small></p></details>
        </div>`;
    }
    const sum = $('#dayPickSummary');
    if (sum) {
      sum.innerHTML = !DP.model ? '' : `<div class="card"><span class="label">Best trade of the day${practice() ? ' · practice' : ''}</span>
        <p>Every trading day at about 9:31 AM, the <b>Live</b> tab picks one intraday trade from the ${listTxt()}
          and follows it until 3:10 PM.</p>
        ${testLine()}${recordLine()}
        <div class="btn-row"><button type="button" class="btn small" data-goto-live>Open the Live tab</button></div></div>`;
    }
  }

  function start() {
    if (!DP) return;
    if (!st.started) {
      st.started = true;
      document.addEventListener('visibilitychange', () => { if (!document.hidden && G.currentTab() === 'live') tick().then(schedule); else schedule(); });
    }
    render();
    tick().then(schedule);
  }

  function init(helpers, dp) {
    G = helpers;
    DP = dp;
    render();
    document.body.addEventListener('click', e => {
      if (e.target.closest('[data-goto-live]')) G.showTab('live', true);
    });
  }

  window.PickUI = { init, start, render, stop: () => { if (!window.DayUI?.alertsOn?.()) { clearTimeout(st.timer); st.timer = null; } } };
})();
