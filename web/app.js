/* 股基盯盘 · 前端逻辑（无框架、无外部依赖） */
const $ = id => document.getElementById(id);

const state = {
  watch: [], cur: null, quote: null, extra: null, moneyflow: null, fund: null,
  chartTab: 'minute', bars: [], minute: null, navSeries: [], navRange: '1y',
  analysis: null, refreshSec: 8, timer: null, tick: 0, hover: null, rank: 'up',
  llmBusy: false, gold: [], side: 'stock',
  hot: { stock: [], fund: [] }, hotStockMetric: 'd5', hotFundMetric: '1m',
};

const COLORS = { up: '#f0554a', down: '#2fa37a', flat: '#9a8f84', line: '#ff7a6b',
  ma5: '#f5b041', ma10: '#3fbf9f', ma20: '#8f7cf0', grid: '#f3ece2', axis: '#b8ab9c' };

/* ---------------- 工具 ---------------- */
const isNum = v => v !== null && v !== undefined && v !== '' && !isNaN(v);
const fmt = (v, d = 2) => isNum(v) ? Number(v).toFixed(d) : '--';
const fmtPct = (v, d = 2) => isNum(v) ? (v > 0 ? '+' : '') + Number(v).toFixed(d) + '%' : '--';
const cls = v => !isNum(v) ? 'flat' : (v > 0 ? 'up' : v < 0 ? 'down' : 'flat');
const curSym = m => m === 'HK' ? 'HK$' : m === 'US' ? '$' : '¥';
const esc = s => String(s == null ? '' : s).replace(/[&<>"]/g, c =>
  ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));

function marketLabel(m) {
  return { SH: '沪A', SZ: '深A', BJ: '京A', HK: '港股', US: '美股', OF: '场外基金', GOLD: '贵金属' }[m] || m || '--';
}

const isGoldUid = uid => !!uid && uid.startsWith('g_');

function fmtTime(t) {
  if (!t) return '--';
  if (/^\d{14}$/.test(t)) {
    return `${t.slice(0, 4)}-${t.slice(4, 6)}-${t.slice(6, 8)} ${t.slice(8, 10)}:${t.slice(10, 12)}`;
  }
  return String(t).replace(/\//g, '-');
}

function fmtAmount(v, market) {
  if (!isNum(v)) return '--';
  const x = (market === 'SH' || market === 'SZ' || market === 'BJ') ? v * 10000 : v;
  if (x >= 1e8) return (x / 1e8).toFixed(2) + '亿';
  if (x >= 1e4) return (x / 1e4).toFixed(2) + '万';
  return x.toFixed(0);
}

function fmtVol(v, market) {
  if (!isNum(v)) return '--';
  const unit = (market === 'SH' || market === 'SZ' || market === 'BJ' || market === 'GOLD') ? '手' : '股';
  if (v >= 1e8) return (v / 1e8).toFixed(2) + '亿' + unit;
  if (v >= 1e4) return (v / 1e4).toFixed(1) + '万' + unit;
  return v.toFixed(0) + unit;
}

function fmtMv(v) { return isNum(v) ? (v >= 10000 ? (v / 10000).toFixed(2) + '万亿' : v.toFixed(0) + '亿') : '--'; }

/* ---------------- 访问口令（线上版） ---------------- */
const PASS_KEY = 'gjdp_pass_v1';
let passAsking = null;

function askPass(msg) {
  if (passAsking) return passAsking;
  passAsking = new Promise(resolve => {
    const box = $('passGate');
    if (!box) return resolve(false);
    $('passMsg').textContent = msg || '这个页面需要访问口令';
    $('passInput').value = '';
    box.classList.remove('hidden');
    $('passInput').focus();
    const done = ok => {
      box.classList.add('hidden');
      passAsking = null;
      resolve(ok);
    };
    $('passOk').onclick = async () => {
      const v = $('passInput').value.trim();
      if (!v) return;
      try {
        const r = await fetch('/api/auth', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ password: v }),
        });
        const j = await r.json();
        if (j && j.ok) {
          localStorage.setItem(PASS_KEY, v);
          done(true);
        } else {
          $('passMsg').textContent = (j && j.error) || '口令不对，再试一次';
        }
      } catch (e) {
        $('passMsg').textContent = '连不上服务，稍后再试';
      }
    };
    $('passInput').onkeydown = e => { if (e.key === 'Enter') $('passOk').click(); };
  });
  return passAsking;
}

async function api(path, opts, retried) {
  const o = Object.assign({}, opts || {});
  o.headers = Object.assign({}, (opts && opts.headers) || {});
  const pass = localStorage.getItem(PASS_KEY) || '';
  if (pass) o.headers['X-Site-Pass'] = pass;
  const r = await fetch(path, o);
  let j;
  try { j = await r.json(); } catch (e) { throw new Error('服务返回异常'); }
  if (r.status === 401 && !retried) {
    const ok = await askPass(j && j.error);
    if (ok) return api(path, opts, true);
    throw new Error('需要访问口令');
  }
  if (j && j.ok === false) throw new Error(j.error || '接口出错');
  return j;
}

let toastTimer = null;
function toast(msg) {
  const t = $('toast');
  t.textContent = msg;
  t.classList.remove('hidden');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => t.classList.add('hidden'), 2200);
}

function setStatus(ok, msg) {
  const dot = $('statusDot');
  dot.className = 'status-dot ' + (ok ? 'ok' : 'err');
  const d = new Date();
  const p = n => String(n).padStart(2, '0');
  $('statusText').textContent = ok
    ? `已更新 ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`
    : ('连接失败 ' + (msg || ''));
}

/* ---------------- 自选 ---------------- */
const WL_KEY = 'gjdp_watch_v1';

function loadWatch() {
  try {
    const a = JSON.parse(localStorage.getItem(WL_KEY) || '[]');
    if (Array.isArray(a) && a.length) return a;
  } catch (e) { /* ignore */ }
  return [
    { uid: 'sh600519', name: '贵州茅台', code: '600519', market: 'SH' },
    { uid: 'sh510300', name: '沪深300ETF', code: '510300', market: 'SH' },
    { uid: 'hk00700', name: '腾讯控股', code: '00700', market: 'HK' },
    { uid: 'usAAPL', name: '苹果', code: 'AAPL', market: 'US' },
    { uid: 'of005827', name: '易方达蓝筹精选', code: '005827', market: 'OF' },
  ];
}

function saveWatch() {
  try { localStorage.setItem(WL_KEY, JSON.stringify(state.watch)); } catch (e) { /* ignore */ }
}

function inWatch(uid) { return state.watch.some(w => w.uid === uid); }

function watchItemHtml(w) {
  const pct = isNum(w.est_pct) && w.market === 'OF' ? w.est_pct : w.pct;
  return `<li class="watch-item ${w.uid === state.cur ? 'active' : ''}" data-uid="${w.uid}">
    <div class="wi-main">
      <div class="wi-name">${esc(w.name)}</div>
      <div class="wi-code">${esc(w.code || '')} · ${marketLabel(w.market)}</div>
    </div>
    <div class="wi-right">
      <div class="wi-price ${cls(pct)}">${fmt(w.price, w.market === 'OF' ? 4 : 2)}</div>
      <div class="wi-pct ${cls(pct)}">${fmtPct(pct)}</div>
    </div>
    <button class="wi-del" data-del="${w.uid}" title="删除">×</button>
  </li>`;
}

function renderWatch() {
  const stocks = state.watch.filter(w => !(w.uid || '').startsWith('of'));
  const funds = state.watch.filter(w => (w.uid || '').startsWith('of'));
  const fill = (id, arr, hint) => {
    const ul = $(id);
    if (!ul) return;
    ul.innerHTML = arr.length ? arr.map(watchItemHtml).join('')
      : `<li class="side-hint mini">${hint}</li>`;
  };
  fill('stockList', stocks, '还没有自选股票，搜一个再点「+ 自选」');
  fill('fundList', funds, '还没有自选基金，搜基金代码再点「+ 自选」');
  const cs = $('cntStock'), cf = $('cntFund');
  if (cs) cs.textContent = stocks.length;
  if (cf) cf.textContent = funds.length;
}

/* ---------------- 近期强势（发现标的） ---------------- */
const HOT_LABEL = {
  stock: { d5: '近5日', d20: '近20日', d60: '近60日' },
  fund: { '1m': '近1月', '3m': '近3月', '1y': '近1年' },
};

async function loadHot(kind) {
  const ul = $(kind === 'stock' ? 'hotStockList' : 'hotFundList');
  if (!ul) return;
  const metric = kind === 'stock' ? state.hotStockMetric : state.hotFundMetric;
  try {
    const j = await api(`/api/hot?kind=${kind}&metric=${encodeURIComponent(metric)}`);
    state.hot[kind] = j.items || [];
    renderHot(kind);
  } catch (e) {
    ul.innerHTML = '<li class="side-hint mini">加载失败：' + esc(e.message) + '</li>';
  }
}

function renderHot(kind) {
  const ul = $(kind === 'stock' ? 'hotStockList' : 'hotFundList');
  if (!ul) return;
  const items = state.hot[kind] || [];
  const metric = kind === 'stock' ? state.hotStockMetric : state.hotFundMetric;
  const label = HOT_LABEL[kind][metric];
  if (!items.length) { ul.innerHTML = '<li class="side-hint mini">暂无数据</li>'; return; }
  const isFund = kind === 'fund';
  ul.innerHTML = `<li class="hot-head"><span>名称 / 现价</span><span>${label}涨幅</span></li>` +
    items.map((x, i) => `
    <li class="watch-item hot-item ${x.uid === state.cur ? 'active' : ''}" data-uid="${x.uid}">
      <div class="wi-main">
        <div class="wi-name">${i + 1}. ${esc(x.name)}</div>
        <div class="wi-code">${esc(x.code)}${isFund
          ? (isNum(x.ret3m) ? ' · 近3月 ' + fmtPct(x.ret3m) : '')
          : (isNum(x.pct) ? ' · 今日 ' + fmtPct(x.pct) : '')}</div>
      </div>
      <div class="wi-right">
        <div class="wi-price">${isFund ? fmt(x.nav, 4) : fmt(x.price)}</div>
        <div class="wi-pct ${cls(x.ret)}">${fmtPct(x.ret)}</div>
      </div>
    </li>`).join('');
}

/* ---------------- 黄金 ---------------- */
async function loadGold() {
  const ul = $('goldList');
  try {
    const j = await api('/api/gold');
    state.gold = j.items || [];
    renderGold();
  } catch (e) {
    ul.innerHTML = '<li class="side-hint">加载失败：' + esc(e.message) + '</li>';
  }
}

function renderGold() {
  const ul = $('goldList');
  const items = state.gold || [];
  if (!items.length) { ul.innerHTML = '<li class="side-hint">暂无数据</li>'; return; }
  ul.innerHTML = items.map(g => `
    <li class="watch-item ${g.uid === state.cur ? 'active' : ''}" data-uid="${g.uid}">
      <div class="wi-main">
        <div class="wi-name">${esc(g.name)}</div>
        <div class="wi-code">${esc(g.code || '')} · ${esc(g.unit || '')}</div>
      </div>
      <div class="wi-right">
        <div class="wi-price ${cls(g.pct)}">${fmt(g.price, 2)}</div>
        <div class="wi-pct ${cls(g.pct)}">${fmtPct(g.pct)}</div>
      </div>
    </li>`).join('');
}

async function refreshWatchQuotes() {
  if (!state.watch.length) return;
  const j = await api('/api/quotes?uids=' + encodeURIComponent(state.watch.map(w => w.uid).join(',')));
  const map = {};
  (j.items || []).forEach(it => { map[it.uid] = it; });
  state.watch.forEach(w => {
    const q = map[w.uid];
    if (!q) return;
    w.price = q.price; w.pct = q.pct; w.est_pct = q.est_pct; w.market = q.market || w.market;
    w.code = q.code || w.code;
    if (q.name) w.name = q.name;
  });
  saveWatch();
  renderWatch();
}

function toggleWatch() {
  const uid = state.cur;
  if (!uid) return;
  const i = state.watch.findIndex(w => w.uid === uid);
  if (i >= 0) {
    state.watch.splice(i, 1);
    toast('已从自选移除');
  } else {
    const q = state.quote || {};
    const f = state.fund || {};
    const name = (state.cur && state.cur.startsWith('of')) ? f.name : q.name;
    const code = uid.startsWith('of') ? uid.slice(2) : (q.code || uid.slice(2));
    const market = uid.startsWith('of') ? 'OF' : (q.market || uid.slice(0, 2).toUpperCase());
    state.watch.push({ uid, name: name || code, code, market, price: q.price, pct: q.pct });
    toast('已加入自选');
  }
  saveWatch();
  renderWatch();
  renderWatchBtn();
}

function renderWatchBtn() {
  const b = $('btnWatch');
  const on = inWatch(state.cur);
  b.textContent = on ? '已在自选' : '+ 自选';
  b.classList.toggle('on', on);
}

/* ---------------- 指数 ---------------- */
async function loadIndices() {
  const j = await api('/api/indices');
  $('indexBar').innerHTML = (j.items || []).map(x => `
    <div class="index-chip ${x.uid === state.cur ? 'active' : ''}" data-uid="${x.uid}" title="点击查看 ${esc(x.name)} 的详情、K线和 AI 分析">
      <span class="ic-name">${esc(x.name)}</span>
      <span class="ic-price ${cls(x.pct)}">${fmt(x.price, 2)}</span>
      <span class="ic-pct ${cls(x.pct)}">${fmtPct(x.pct)}</span>
    </div>`).join('');
}

function markIndexActive() {
  document.querySelectorAll('#indexBar .index-chip').forEach(el =>
    el.classList.toggle('active', el.dataset.uid === state.cur));
}

/* ---------------- 搜索 ---------------- */
let searchTimer = null;
function bindSearch() {
  const inp = $('searchInput'), drop = $('searchDrop');
  const hide = () => drop.classList.add('hidden');
  inp.addEventListener('input', () => {
    clearTimeout(searchTimer);
    const k = inp.value.trim();
    if (!k) { hide(); return; }
    searchTimer = setTimeout(async () => {
      try {
        const j = await api('/api/search?key=' + encodeURIComponent(k));
        const items = j.items || [];
        if (!items.length) { drop.innerHTML = '<div class="search-empty">没找到，换个关键词试试</div>'; }
        else {
          drop.innerHTML = items.map(it => `
            <div class="search-item" data-uid="${it.uid}" data-name="${esc(it.name)}"
                 data-code="${esc(it.code)}" data-market="${it.market}">
              <span class="si-name">${esc(it.name)}</span>
              <span class="si-code">${esc(it.code)}</span>
              <span class="tag ${it.kind === 'fund' ? '' : 'gray'}">${marketLabel(it.market)}</span>
            </div>`).join('');
        }
        drop.classList.remove('hidden');
      } catch (e) { hide(); }
    }, 280);
  });
  inp.addEventListener('keydown', e => {
    if (e.key === 'Enter') {
      const first = drop.querySelector('.search-item');
      if (first && !drop.classList.contains('hidden')) first.click();
    } else if (e.key === 'Escape') hide();
  });
  drop.addEventListener('click', e => {
    const it = e.target.closest('.search-item');
    if (!it) return;
    hide();
    inp.value = '';
    select(it.dataset.uid, { name: it.dataset.name, code: it.dataset.code, market: it.dataset.market });
  });
  document.addEventListener('click', e => {
    if (!e.target.closest('.search-wrap')) hide();
  });
}

/* ---------------- 选择与加载 ---------------- */
/* 选中标的时自动切到对应板块 */
function syncSideTab(uid) {
  const side = isGoldUid(uid) ? 'gold' : (uid && uid.startsWith('of') ? 'fund' : 'stock');
  if (state.side === side) return;
  const b = document.querySelector(`.side-tab[data-side="${side}"]`);
  if (b) b.click();
}

async function select(uid, info) {
  state.cur = uid;
  state.hover = null;
  state.analysis = null;
  state.userPicked = false;
  state.chartTab = 'minute';
  state.noMinute = false;
  if (isGoldUid(uid)) { state.chartTab = 'day'; state.noMinute = true; }
  state.perf = null;
  state.fundRetried = false;
  syncSideTab(uid);
  markIndexActive();
  renderHot('stock');
  renderHot('fund');
  $('aiBody').innerHTML = '<div class="empty">正在计算评分…</div>';
  renderWatch();
  renderWatchBtn();
  try {
    await refreshCurrent(true);
  } catch (e) {
    toast('加载失败：' + e.message);
  }
  runAnalysis();
}

async function refreshCurrent(full) {
  const uid = state.cur;
  if (!uid) return;
  if (uid.startsWith('of')) {
    if (full || !state.fund) {
      state.fund = await api('/api/fund?code=' + uid.slice(2));
      state.navSeries = state.fund.nav || [];
      renderFund();
      setChartTabs();
      drawChart();
      // 线上版有 3 秒超时：第一次可能只拿到部分数据，后台补齐后自动再拉一次
      if (state.fund.partial && !state.fundRetried) {
        state.fundRetried = true;
        setTimeout(() => { if (state.cur === uid) refreshCurrent(true).catch(() => {}); }, 1800);
      }
    } else {
      const j = await api('/api/quotes?uids=' + uid);
      if (j.items && j.items[0]) { state.fund.quote = j.items[0]; renderFundHeader(); }
    }
  } else {
    const j = await api('/api/detail?uid=' + encodeURIComponent(uid));
    state.quote = j.quote || {};
    state.extra = j.extra || {};
    state.moneyflow = j.moneyflow || null;
    state.perf = j.perf || null;
    renderStockHeader();
    renderStockPanels();
    if (full) {
      // 未开盘时默认看日K，避免一片空白
      if (state.quote.pre_open && !state.userPicked) state.chartTab = 'day';
      setChartTabs();
      await loadChart();
    }
  }
}

async function loadChart() {
  const uid = state.cur;
  if (!uid) return;
  if (uid.startsWith('of')) { drawChart(); return; }
  if (state.chartTab === 'minute') {
    try {
      const j = await api('/api/minute?uid=' + encodeURIComponent(uid));
      if (j.supported) {
        state.minute = (j.points && j.points.length > 1) ? j : null;
        drawChart();
        return;
      }
      state.chartTab = 'day';   // 美股没有分时数据
      state.noMinute = true;
      setChartTabs();
    } catch (e) { /* 落到 K 线 */ }
  }
  const j = await api(`/api/kline?uid=${encodeURIComponent(uid)}&period=${state.chartTab}&count=160`);
  state.bars = j.bars || [];
  drawChart();
}

/* ---------------- 行情头 ---------------- */
function gridHtml(items) {
  return items.filter(x => x).map(([k, v, c]) =>
    `<div class="qg-item"><span class="qg-label">${k}</span><span class="qg-value ${c || ''}">${v}</span></div>`
  ).join('');
}

function renderGoldHeader() {
  const q = state.quote || {};
  $('qName').textContent = q.name || '--';
  $('qCode').textContent = q.code || '';
  const tag = $('qMarket');
  tag.textContent = '贵金属' + (q.unit ? ' · ' + q.unit : '');
  tag.className = 'tag gold';
  $('qTime').textContent = '行情时间：' + fmtTime(q.time);
  const price = $('qPrice');
  price.textContent = fmt(q.price, 2);
  price.className = 'quote-price ' + cls(q.pct);
  const ch = $('qChange');
  ch.textContent = `${isNum(q.change) ? (q.change > 0 ? '+' : '') + fmt(q.change) : '--'}  ${fmtPct(q.pct)}`;
  ch.className = 'quote-change ' + cls(q.pct);
  const b1 = (q.bids || [])[0] || [], a1 = (q.asks || [])[0] || [];
  $('qGrid').innerHTML = gridHtml([
    ['计价单位', esc(q.unit || '--')],
    ['今开', fmt(q.open), cls(q.open && q.prev ? q.open - q.prev : null)],
    ['最高', fmt(q.high), cls(q.high && q.prev ? q.high - q.prev : null)],
    ['最低', fmt(q.low), cls(q.low && q.prev ? q.low - q.prev : null)],
    ['昨收 / 昨结', fmt(q.prev)],
    ['买一', fmt(b1[0])],
    ['卖一', fmt(a1[0])],
    ['成交量', fmtVol(q.volume, 'GOLD')],
    ['持仓量', fmtVol(q.open_interest, 'GOLD')],
    ['结算价', fmt(q.settle)],
  ]);
  renderWatchBtn();
}

function renderStockHeader() {
  const q = state.quote || {};
  const m = q.market || (state.cur || '').slice(0, 2).toUpperCase();
  if (m === 'GOLD' || isGoldUid(state.cur)) return renderGoldHeader();
  const isIdx = q.kind === 'index';
  $('qName').textContent = q.name || '--';
  $('qCode').textContent = q.code || '';
  const tag = $('qMarket');
  tag.textContent = (isIdx ? '指数' : marketLabel(m)) + (q.pre_open ? ' · 未开盘' : '');
  tag.className = 'tag' + (q.pre_open ? ' gray' : '');
  $('qTime').textContent = '行情时间：' + fmtTime(q.time);
  const price = $('qPrice');
  price.textContent = fmt(q.price, 2);
  price.className = 'quote-price ' + cls(q.pct);
  const ch = $('qChange');
  ch.textContent = `${isNum(q.change) ? (q.change > 0 ? '+' : '') + fmt(q.change) : '--'}  ${fmtPct(q.pct)}`;
  ch.className = 'quote-change ' + cls(q.pct);

  const cur = curSym(m);
  const z = x => (q.pre_open && (x === 0 || x == null)) ? null : x;
  const p = state.perf || {};
  $('qGrid').innerHTML = gridHtml(isIdx ? [
    ['今开', fmt(z(q.open)), cls(q.open && q.prev ? q.open - q.prev : null)],
    ['最高', fmt(z(q.high)), cls(q.high && q.prev ? q.high - q.prev : null)],
    ['最低', fmt(z(q.low)), cls(q.low && q.prev ? q.low - q.prev : null)],
    ['昨收', fmt(q.prev)],
    ['成交量', fmtVol(z(q.volume), m)],
    ['成交额', fmtAmount(z(q.amount), m) + (m === 'HK' || m === 'US' ? ' ' + (q.currency || '') : '')],
    ['振幅', isNum(z(q.amp)) ? fmt(z(q.amp)) + '%' : '--'],
    isNum(z(q.turnover)) && z(q.turnover) > 0 ? ['换手率', fmt(z(q.turnover)) + '%'] : null,
    ['量比', fmt(z(q.vol_ratio))],
    ['指数市盈率', isNum(q.pe) && q.pe > 0 ? fmt(q.pe) : '--'],
    q.total_mv > 0 ? ['总市值', fmtMv(q.total_mv)] : null,
    q.float_mv > 0 ? ['流通市值', fmtMv(q.float_mv)] : null,
    ['近5日', fmtPct(p.ret5), cls(p.ret5)],
    ['近20日', fmtPct(p.ret20), cls(p.ret20)],
    ['近60日', fmtPct(p.ret60), cls(p.ret60)],
    ['近一年最高', fmt(p.hi250)],
    ['近一年最低', fmt(p.lo250)],
    ['一年位置', isNum(p.pos250) ? p.pos250.toFixed(0) + '% 分位' : '--'],
  ] : [
    ['今开', fmt(z(q.open)), cls(q.open && q.prev ? q.open - q.prev : null)],
    ['最高', fmt(z(q.high)), cls(q.high && q.prev ? q.high - q.prev : null)],
    ['最低', fmt(z(q.low)), cls(q.low && q.prev ? q.low - q.prev : null)],
    ['昨收', fmt(q.prev)],
    ['成交量', fmtVol(z(q.volume), m)],
    ['成交额', fmtAmount(z(q.amount), m) + (m === 'HK' || m === 'US' ? ' ' + (q.currency || '') : '')],
    ['换手率', isNum(z(q.turnover)) ? fmt(z(q.turnover)) + '%' : '--'],
    ['振幅', isNum(z(q.amp)) ? fmt(z(q.amp)) + '%' : '--'],
    ['量比', fmt(z(q.vol_ratio))],
    ['市盈率TTM', isNum(q.pe) ? fmt(q.pe) : '--'],
    ['市净率', isNum(q.pb) ? fmt(q.pb) : '--'],
    ['总市值', fmtMv(q.total_mv)],
    ['流通市值', fmtMv(q.float_mv)],
    ['涨停价', fmt(q.limit_up)],
    ['跌停价', fmt(q.limit_down)],
    q.w52h ? ['52周最高', fmt(q.w52h)] : null,
    q.w52l ? ['52周最低', fmt(q.w52l)] : null,
  ]);
  renderWatchBtn();
}

function renderFundHeader() {
  const f = state.fund || {};
  const q = f.quote || {};
  const d = f.detail || {};
  $('qName').textContent = f.name || '--';
  $('qCode').textContent = f.code || '';
  const tag = $('qMarket');
  tag.textContent = '场外基金';
  tag.className = 'tag';
  const estTxt = isNum(q.est_pct)
    ? `盘中估值 ${fmtPct(q.est_pct)}（${esc(q.est_time || '实时')}）`
    : (f.est_from_holdings && isNum(f.est_from_holdings.pct)
      ? `按持仓估算 ${fmtPct(f.est_from_holdings.pct)}` : '暂无盘中估值');
  $('qTime').textContent = `净值日期：${esc(q.nav_date || '--')} · ${estTxt}`;
  const price = $('qPrice');
  price.textContent = fmt(q.price, 4);
  price.className = 'quote-price ' + cls(q.pct);
  const ch = $('qChange');
  ch.textContent = '日涨跌 ' + fmtPct(q.pct);
  ch.className = 'quote-change ' + cls(q.pct);

  const scale = d.scale ? (d.scale / 1e8).toFixed(2) + ' 亿元' : '--';
  const alloc = f.alloc || {};
  const pos = (alloc['股票占净比'] || [])[alloc['股票占净比'] ? alloc['股票占净比'].length - 1 : 0];
  const eh = f.est_from_holdings;
  const estPct = isNum(q.est_pct) ? q.est_pct : (eh && isNum(eh.pct) ? eh.pct : null);
  const estNav = isNum(q.est_nav) ? q.est_nav
    : (estPct != null && isNum(q.price) ? q.price * (1 + estPct / 100) : null);
  const estTag = isNum(q.est_pct) ? '' : '（按持仓估算）';
  $('qGrid').innerHTML = gridHtml([
    ['单位净值', fmt(q.price, 4)],
    ['累计净值', fmt(q.acc_nav, 4)],
    ['盘中估算净值' + estTag, fmt(estNav, 4), cls(estPct)],
    ['估算涨跌' + estTag, fmtPct(estPct), cls(estPct)],
    ['基金类型', esc(d.type || '--')],
    ['最新规模', scale + (d.scale_date ? '（' + esc(d.scale_date) + '）' : '')],
    ['成立日期', esc(d.estab_date || '--')],
    ['基金经理', esc(d.manager || '--')],
    ['股票仓位', isNum(pos) ? fmt(pos, 1) + '%' : '--'],
    ['管理费', esc(d.mgmt_fee || '--')],
    ['托管费', esc(d.trust_fee || '--')],
    ['业绩基准', esc((d.bench || '--').slice(0, 26))],
  ]);
  renderWatchBtn();
}

function renderFund() {
  renderFundHeader();
  const f = state.fund || {};
  // 阶段涨幅
  $('titleA').textContent = '阶段涨幅';
  const rows = (f.period || []).filter(p => p.label !== '成立来');
  $('bodyA').innerHTML = rows.length ? `<table class="tbl">
    <tr><th>阶段</th><th>本基金</th><th>同类平均</th><th>沪深300</th><th>同类排名</th></tr>
    ${rows.map(p => `<tr>
      <td>${esc(p.label)}</td>
      <td class="${cls(p.syl)}">${fmtPct(p.syl)}</td>
      <td class="${cls(p.avg)}">${fmtPct(p.avg)}</td>
      <td class="${cls(p.hs300)}">${fmtPct(p.hs300)}</td>
      <td>${p.rank && p.sc ? p.rank + '/' + p.sc : '--'}</td>
    </tr>`).join('')}
  </table>` : '<div class="tbl-empty">暂无阶段涨幅数据</div>';

  // 持仓
  $('titleB').textContent = '前十大持仓（实时）';
  const hs = f.holdings || [];
  $('bodyB').innerHTML = hs.length ? `<table class="tbl">
    <tr><th>名称</th><th>占净值</th><th>现价</th><th>涨跌</th></tr>
    ${hs.map(h => {
      const uid = uidFromSecid(h.secid);
      return `<tr class="${uid ? 'clickable' : ''}" ${uid ? `data-goto="${uid}"` : ''}>
        <td>${esc(h.name)} <span style="color:#9a8f84;font-size:11px">${esc(h.code)}</span></td>
        <td>${isNum(h.weight) ? h.weight.toFixed(2) + '%' : '--'}</td>
        <td>${fmt(h.price)}</td>
        <td class="${cls(h.pct)}">${fmtPct(h.pct)}</td>
      </tr>`;
    }).join('')}
  </table>` : '<div class="tbl-empty">暂无持仓数据</div>';
}

function uidFromSecid(secid) {
  if (!secid || secid.indexOf('.') < 0) return null;
  const [m, code] = secid.split('.');
  if (m === '1') return 'sh' + code;
  if (m === '0') return (['43', '82', '83', '87', '92'].includes(code.slice(0, 2)) || code[0] === '4')
    ? 'bj' + code : 'sz' + code;
  if (m === '116') return 'hk' + code.padStart(5, '0');
  if (['105', '106', '107'].includes(m)) return 'us' + code.toUpperCase();
  return null;
}

/* ---------------- 明细面板（股票） ---------------- */
function renderStockPanels() {
  const q = state.quote || {};
  const m = q.market || (state.cur || '').slice(0, 2).toUpperCase();
  if (m === 'GOLD' || isGoldUid(state.cur)) return renderGoldPanels();
  if (q.kind === 'index') return renderIndexPanels();
  // 五档
  $('titleA').textContent = '五档盘口';
  const rows = [];
  const asks = (q.asks || []).slice().reverse();
  const bids = q.bids || [];
  const hasBook = !q.pre_open && (asks.some(a => isNum(a[0])) || bids.some(b => isNum(b[0])));
  if (q.pre_open) {
    $('bodyA').innerHTML = '<div class="tbl-empty">尚未开盘，暂无盘口数据（开盘后自动刷新）</div>';
  } else if (hasBook) {
    asks.forEach((a, i) => rows.push(['卖' + (5 - i), a[0], a[1]]));
    rows.push(null);
    bids.forEach((b, i) => rows.push(['买' + (i + 1), b[0], b[1]]));
    $('bodyA').innerHTML = rows.map(r => {
      if (!r) return '<div class="book-sep"></div>';
      const c = cls(isNum(r[1]) && isNum(q.prev) ? r[1] - q.prev : null);
      return `<div class="book-row"><span class="bk-label">${r[0]}</span>
        <span class="bk-price ${c}">${fmt(r[1])}</span>
        <span class="bk-vol">${isNum(r[2]) ? fmt(r[2], 0) : '--'}</span></div>`;
    }).join('');
  } else {
    $('titleA').textContent = '关键价位';
    $('bodyA').innerHTML = `<div class="tbl-empty">该市场不提供五档盘口</div>
      <div class="book-row"><span class="bk-label">均价</span><span class="bk-price">${fmt(q.avg)}</span></div>
      <div class="book-row"><span class="bk-label">52周高</span><span class="bk-price">${fmt(q.w52h)}</span></div>
      <div class="book-row"><span class="bk-label">52周低</span><span class="bk-price">${fmt(q.w52l)}</span></div>`;
  }

  // 资金流
  $('titleB').textContent = '资金流向';
  const mf = state.moneyflow;
  if (mf && mf.available) {
    const items = [['主力净流入', mf.main, mf.main_pct], ['超大单', mf.super, mf.super_pct],
      ['大单', mf.big, mf.big_pct], ['中单', mf.mid, mf.mid_pct], ['小单', mf.small, mf.small_pct]];
    const maxAbs = Math.max(...items.map(i => Math.abs(i[1] || 0)), 1);
    const note = mf.date ? `<div class="tbl-empty" style="margin-top:8px">数据日期：${esc(mf.date)}${mf.source === 'sina' ? '（备用数据源，盘中可能滞后一天）' : ''}</div>` : '';
    $('bodyB').innerHTML = items.map(([n, v, p]) => {
      const w = Math.min(100, Math.abs(v || 0) / maxAbs * 100);
      const c = v > 0 ? COLORS.up : COLORS.down;
      return `<div class="flow-row"><span class="flow-name">${n}</span>
        <span class="flow-bar"><i style="width:${w}%;background:${c}"></i></span>
        <span class="flow-val ${cls(v)}">${(v / 1e8).toFixed(2)}亿${isNum(p) && p ? ' (' + fmt(p, 1) + '%)' : ''}</span></div>`;
    }).join('') + note;
  } else {
    $('bodyB').innerHTML = '<div class="tbl-empty">暂时拿不到资金流数据（数据源限流或非交易时段），稍后自动重试</div>';
  }
}

function renderIndexPanels() {
  const q = state.quote || {};
  const p = state.perf || {};
  $('titleA').textContent = '区间表现';
  const rows = [['近5日', p.ret5], ['近20日', p.ret20], ['近60日', p.ret60], ['近120日', p.ret120]];
  const line = (label, val, c) => `<div class="book-row"><span class="bk-label">${label}</span>
      <span class="bk-price ${c || ''}">${val}</span></div>`;
  $('bodyA').innerHTML = rows.map(([n, v]) => line(n, fmtPct(v), cls(v))).join('') +
    '<div class="book-sep"></div>' +
    line('一年最高', fmt(p.hi250)) +
    line('一年最低', fmt(p.lo250)) +
    line('一年位置', isNum(p.pos250) ? p.pos250.toFixed(0) + '% 分位' : '--') +
    '<div class="tbl-empty" style="margin-top:8px">指数没有买卖盘口，这里给的是区间涨跌和一年位置</div>';

  $('titleB').textContent = '资金流向（成分股合计）';
  const mf = state.moneyflow;
  if (mf && mf.available) {
    const items = [['主力净流入', mf.main, mf.main_pct], ['超大单', mf.super, mf.super_pct],
      ['大单', mf.big, mf.big_pct], ['中单', mf.mid, mf.mid_pct], ['小单', mf.small, mf.small_pct]];
    const maxAbs = Math.max(...items.map(i => Math.abs(i[1] || 0)), 1);
    $('bodyB').innerHTML = items.map(([n, v, pc]) => {
      const w = Math.min(100, Math.abs(v || 0) / maxAbs * 100);
      const c = v > 0 ? COLORS.up : COLORS.down;
      return `<div class="flow-row"><span class="flow-name">${n}</span>
        <span class="flow-bar"><i style="width:${w}%;background:${c}"></i></span>
        <span class="flow-val ${cls(v)}">${(v / 1e8).toFixed(2)}亿${isNum(pc) && pc ? ' (' + fmt(pc, 1) + '%)' : ''}</span></div>`;
    }).join('') + '<div class="tbl-empty" style="margin-top:8px">指数本身不能买卖，这是它成分股的资金合计</div>';
  } else {
    $('bodyB').innerHTML = '<div class="tbl-empty">该指数暂无资金流数据（数据源只覆盖部分指数），AI 分析里的资金面按量能判断</div>';
  }
}

function renderGoldPanels() {
  const q = state.quote || {};
  const b1 = (q.bids || [])[0] || [], a1 = (q.asks || [])[0] || [];
  const c = v => cls(isNum(v) && isNum(q.prev) ? v - q.prev : null);
  $('titleA').textContent = '买卖盘口';
  $('bodyA').innerHTML = (isNum(a1[0]) || isNum(b1[0])) ? `
    <div class="book-row"><span class="bk-label">卖一</span>
      <span class="bk-price ${c(a1[0])}">${fmt(a1[0])}</span>
      <span class="bk-vol">${isNum(a1[1]) ? fmt(a1[1], 0) : '--'}</span></div>
    <div class="book-sep"></div>
    <div class="book-row"><span class="bk-label">买一</span>
      <span class="bk-price ${c(b1[0])}">${fmt(b1[0])}</span>
      <span class="bk-vol">${isNum(b1[1]) ? fmt(b1[1], 0) : '--'}</span></div>
    <div class="tbl-empty" style="margin-top:10px">贵金属只有一档买卖报价</div>`
    : '<div class="tbl-empty">该品种暂无买卖报价</div>';

  $('titleB').textContent = '品种信息';
  $('bodyB').innerHTML = `
    <div class="book-row"><span class="bk-label">计价单位</span><span class="bk-price">${esc(q.unit || '--')}</span></div>
    <div class="book-row"><span class="bk-label">昨收/昨结</span><span class="bk-price">${fmt(q.prev)}</span></div>
    <div class="book-row"><span class="bk-label">持仓量</span><span class="bk-price">${fmtVol(q.open_interest, 'GOLD')}</span></div>
    <div class="book-row"><span class="bk-label">结算价</span><span class="bk-price">${fmt(q.settle)}</span></div>
    <div class="tbl-empty" style="margin-top:10px">贵金属没有主力资金流数据，AI 分析里的资金面按量能与波动判断</div>`;
}

/* ---------------- 图表 ---------------- */
function setChartTabs() {
  const box = $('chartTabs');
  const isFund = state.cur && state.cur.startsWith('of');
  const tabs = isFund
    ? [['6m', '近半年'], ['1y', '近一年'], ['all', '成立以来']]
    : [['minute', '分时'], ['day', '日K'], ['week', '周K'], ['month', '月K']];
  if (isFund) state.navRange = state.navRange || '1y';
  const cur = isFund ? state.navRange : state.chartTab;
  box.innerHTML = tabs.map(([k, label]) =>
    `<button class="chart-tab ${k === cur ? 'active' : ''}" data-tab="${k}">${label}</button>`
  ).join('') + '<span class="chart-legend" id="chartLegend"></span>';
}

function setupCanvas() {
  const c = $('chart');
  const box = c.parentElement;
  const dpr = window.devicePixelRatio || 1;
  const w = box.clientWidth, h = box.clientHeight;
  c.width = Math.round(w * dpr);
  c.height = Math.round(h * dpr);
  const ctx = c.getContext('2d');
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, w, h);
  return { ctx, w, h };
}

function smaArr(vals, n) {
  const out = new Array(vals.length).fill(null);
  let s = 0;
  for (let i = 0; i < vals.length; i++) {
    s += vals[i];
    if (i >= n) s -= vals[i - n];
    if (i >= n - 1) out[i] = s / n;
  }
  return out;
}

function drawChart() {
  const { ctx, w, h } = setupCanvas();
  const legend = $('chartLegend');
  if (legend) legend.innerHTML = '';
  if (!state.cur) return;
  if (state.cur.startsWith('of')) return drawNav(ctx, w, h);
  if (state.chartTab === 'minute') {
    if (state.minute && state.minute.points.length > 1) return drawMinute(ctx, w, h);
    ctx.fillStyle = COLORS.axis; ctx.font = '13px sans-serif'; ctx.textAlign = 'center';
    ctx.fillText('尚未开盘，暂无分时数据（开盘后自动显示）', w / 2, h / 2);
    hideTip();
    return;
  }
  return drawKline(ctx, w, h);
}

function axisLayout(w, h, withVol, padR) {
  const padL = 8, padT = 12, padB = 24;
  const volH = withVol ? Math.round(h * 0.2) : 0;
  const mainH = h - padT - padB - volH - (withVol ? 8 : 0);
  return { padL, padR: padR || 64, padT, padB, volH, mainH, plotW: w - padL - (padR || 64) };
}

function drawGrid(ctx, L, w, lo, hi, fmtFn) {
  ctx.strokeStyle = COLORS.grid;
  ctx.fillStyle = COLORS.axis;
  ctx.font = '11px sans-serif';
  ctx.lineWidth = 1;
  const n = 4;
  for (let i = 0; i <= n; i++) {
    const y = L.padT + L.mainH * i / n;
    ctx.beginPath(); ctx.moveTo(L.padL, y); ctx.lineTo(L.padL + L.plotW, y); ctx.stroke();
    const v = hi - (hi - lo) * i / n;
    ctx.textAlign = 'left';
    ctx.fillText(fmtFn(v), L.padL + L.plotW + 6, y + 4);
  }
}

/* 价格轴上下留白：绝不让坐标轴出现负数（价格不可能为负） */
function padRange(lo, hi, ratio) {
  const padv = (hi - lo) * ratio || (Math.abs(hi) * 0.01) || 1;
  let l = lo - padv, h = hi + padv;
  if (lo > 0) {
    const floor = lo * 0.97;          // 下界最多比最低价低 3%
    if (l < floor) l = floor;
  }
  return [l, h];
}

/* 横轴标签：左右两端按边界对齐，避免被画布裁掉 */
function drawXLabels(ctx, L, h, items) {
  ctx.fillStyle = COLORS.axis;
  ctx.font = '11px sans-serif';
  const right = L.padL + L.plotW + 2;
  items.forEach(({ x, text }) => {
    if (!text) return;
    const tw = ctx.measureText(text).width;
    if (x - tw / 2 < 2) { ctx.textAlign = 'left'; ctx.fillText(text, 2, h - 8); }
    else if (x + tw / 2 > right) { ctx.textAlign = 'right'; ctx.fillText(text, right, h - 8); }
    else { ctx.textAlign = 'center'; ctx.fillText(text, x, h - 8); }
  });
}

function xLabels(n, step, L, textOf) {
  const out = [];
  const every = Math.max(1, Math.round(n / 7));
  for (let i = 0; i < n; i += every) {
    out.push({ x: L.padL + step * (i + 0.5), text: textOf(i) });
  }
  return out;
}

/* 日K标"月-日"，周/月K标"年-月"，一眼能看出周期 */
function dateLabel(d, tab) {
  if (!d) return '';
  if (tab === 'week' || tab === 'month') return d.slice(2, 7);
  return d.slice(5);
}

const TAB_NAME = { minute: '分时', day: '日K', week: '周K', month: '月K' };

function rangeCaption(kind, n, first, last) {
  return `<span class="chart-range">${kind} · ${n} 根 · ${first} → ${last}</span>`;
}

function drawKline(ctx, w, h) {
  const bars = state.bars || [];
  const legend = $('chartLegend');
  if (legend) {
    legend.innerHTML = `<span><i style="background:${COLORS.ma5}"></i>MA5</span>
      <span><i style="background:${COLORS.ma10}"></i>MA10</span>
      <span><i style="background:${COLORS.ma20}"></i>MA20</span>`;
  }
  if (!bars.length) {
    ctx.fillStyle = COLORS.axis; ctx.font = '13px sans-serif'; ctx.textAlign = 'center';
    ctx.fillText('暂无K线数据', w / 2, h / 2);
    return;
  }
  const L = axisLayout(w, h, true);
  const n = bars.length;
  const closes = bars.map(b => b.c);
  const ma5 = smaArr(closes, 5), ma10 = smaArr(closes, 10), ma20 = smaArr(closes, 20);
  let lo = Infinity, hi = -Infinity, vmax = 0;
  bars.forEach((b, i) => {
    lo = Math.min(lo, b.l); hi = Math.max(hi, b.h);
    vmax = Math.max(vmax, b.v || 0);
    [ma5[i], ma10[i], ma20[i]].forEach(v => { if (v != null) { lo = Math.min(lo, v); hi = Math.max(hi, v); } });
  });
  [lo, hi] = padRange(lo, hi, 0.04);
  if (legend) {
    legend.innerHTML += rangeCaption(TAB_NAME[state.chartTab] || 'K线', n, bars[0].d, bars[n - 1].d);
  }
  const yOf = v => L.padT + (hi - v) / (hi - lo) * L.mainH;
  const step = L.plotW / n;
  const cw = Math.max(1.5, Math.min(14, step * 0.68));

  drawGrid(ctx, L, w, lo, hi, v => v.toFixed(v > 100 ? 1 : 2));

  // K 线
  bars.forEach((b, i) => {
    const x = L.padL + step * (i + 0.5);
    const c = b.c >= b.o ? COLORS.up : COLORS.down;
    ctx.strokeStyle = c; ctx.fillStyle = c; ctx.lineWidth = 1;
    ctx.beginPath(); ctx.moveTo(x, yOf(b.h)); ctx.lineTo(x, yOf(b.l)); ctx.stroke();
    const y1 = yOf(Math.max(b.o, b.c)), y2 = yOf(Math.min(b.o, b.c));
    ctx.fillRect(x - cw / 2, y1, cw, Math.max(1, y2 - y1));
  });
  // 均线
  [[ma5, COLORS.ma5], [ma10, COLORS.ma10], [ma20, COLORS.ma20]].forEach(([arr, col]) => {
    ctx.strokeStyle = col; ctx.lineWidth = 1.4; ctx.beginPath();
    let started = false;
    arr.forEach((v, i) => {
      if (v == null) return;
      const x = L.padL + step * (i + 0.5), y = yOf(v);
      if (!started) { ctx.moveTo(x, y); started = true; } else ctx.lineTo(x, y);
    });
    ctx.stroke();
  });
  // 成交量
  const vy0 = L.padT + L.mainH + 8;
  bars.forEach((b, i) => {
    const x = L.padL + step * (i + 0.5);
    const vh = vmax ? (b.v || 0) / vmax * L.volH : 0;
    ctx.fillStyle = b.c >= b.o ? 'rgba(240,85,74,.55)' : 'rgba(47,163,122,.55)';
    ctx.fillRect(x - cw / 2, vy0 + L.volH - vh, cw, vh);
  });
  ctx.strokeStyle = COLORS.grid;
  ctx.beginPath(); ctx.moveTo(L.padL, vy0); ctx.lineTo(L.padL + L.plotW, vy0); ctx.stroke();

  // 日期
  drawXLabels(ctx, L, h, xLabels(n, step, L, i => dateLabel(bars[i].d, state.chartTab)));
  // 十字线
  if (state.hover != null && state.hover < n) {
    const i = state.hover, b = bars[i];
    const x = L.padL + step * (i + 0.5), y = yOf(b.c);
    ctx.strokeStyle = '#c9bcae'; ctx.setLineDash([4, 4]);
    ctx.beginPath(); ctx.moveTo(x, L.padT); ctx.lineTo(x, vy0 + L.volH); ctx.stroke();
    ctx.beginPath(); ctx.moveTo(L.padL, y); ctx.lineTo(L.padL + L.plotW, y); ctx.stroke();
    ctx.setLineDash([]);
    const p = b.c >= b.o ? COLORS.up : COLORS.down;
    const pct = i > 0 ? (b.c / bars[i - 1].c - 1) * 100 : null;
    showTip(x, y, w, `<b>${b.d}</b><br>开 ${fmt(b.o)}　高 ${fmt(b.h)}<br>低 ${fmt(b.l)}　收 <span style="color:${p}">${fmt(b.c)}</span>
      ${pct != null ? '（' + fmtPct(pct) + '）' : ''}<br>量 ${fmtVol(b.v, state.quote ? state.quote.market : '')}
      ${ma5[i] ? '<br>MA5 ' + fmt(ma5[i]) : ''}${ma20[i] ? '　MA20 ' + fmt(ma20[i]) : ''}`);
  } else hideTip();
}

function drawMinute(ctx, w, h) {
  const pts = state.minute.points;
  const prev = state.minute.prev || (state.quote && state.quote.prev) || pts[0].p;
  const legend = $('chartLegend');
  if (legend) {
    legend.innerHTML = `<span><i style="background:${COLORS.line}"></i>价格</span>
      <span><i style="background:${COLORS.ma5}"></i>均价</span>`;
  }
  const L = axisLayout(w, h, true, 96);
  const n = pts.length;
  let lo = Infinity, hi = -Infinity, vmax = 0;
  pts.forEach((p, i) => {
    lo = Math.min(lo, p.p); hi = Math.max(hi, p.p);
    if (p.avg != null) { lo = Math.min(lo, p.avg); hi = Math.max(hi, p.avg); }
    const dv = i ? (p.v || 0) - (pts[i - 1].v || 0) : (p.v || 0);
    vmax = Math.max(vmax, dv);
  });
  lo = Math.min(lo, prev); hi = Math.max(hi, prev);
  [lo, hi] = padRange(lo, hi, 0.06);
  const yOf = v => L.padT + (hi - v) / (hi - lo) * L.mainH;
  const step = L.plotW / n;
  const xOf = i => L.padL + step * (i + 0.5);

  drawGrid(ctx, L, w, lo, hi, v => {
    const p = (v / prev - 1) * 100;
    return `${v.toFixed(2)}  ${p >= 0 ? '+' : ''}${p.toFixed(2)}%`;
  });

  // 昨收线
  ctx.strokeStyle = '#c9bcae'; ctx.setLineDash([4, 4]);
  ctx.beginPath(); ctx.moveTo(L.padL, yOf(prev)); ctx.lineTo(L.padL + L.plotW, yOf(prev)); ctx.stroke();
  ctx.setLineDash([]);

  // 价格线 + 渐变
  ctx.beginPath();
  pts.forEach((p, i) => { const x = xOf(i), y = yOf(p.p); i ? ctx.lineTo(x, y) : ctx.moveTo(x, y); });
  ctx.strokeStyle = COLORS.line; ctx.lineWidth = 1.8; ctx.stroke();
  ctx.lineTo(xOf(n - 1), L.padT + L.mainH); ctx.lineTo(xOf(0), L.padT + L.mainH); ctx.closePath();
  const g = ctx.createLinearGradient(0, L.padT, 0, L.padT + L.mainH);
  g.addColorStop(0, 'rgba(255,122,107,.28)'); g.addColorStop(1, 'rgba(255,122,107,0)');
  ctx.fillStyle = g; ctx.fill();

  // 均价线
  ctx.beginPath(); let st = false;
  pts.forEach((p, i) => {
    if (p.avg == null) return;
    const x = xOf(i), y = yOf(p.avg);
    if (!st) { ctx.moveTo(x, y); st = true; } else ctx.lineTo(x, y);
  });
  ctx.strokeStyle = COLORS.ma5; ctx.lineWidth = 1.2; ctx.stroke();

  // 成交量
  const vy0 = L.padT + L.mainH + 8;
  pts.forEach((p, i) => {
    const dv = i ? (p.v || 0) - (pts[i - 1].v || 0) : (p.v || 0);
    const vh = vmax ? Math.max(0, dv) / vmax * L.volH : 0;
    const up = p.p >= (i ? pts[i - 1].p : prev);
    ctx.fillStyle = up ? 'rgba(240,85,74,.55)' : 'rgba(47,163,122,.55)';
    ctx.fillRect(xOf(i) - Math.max(1, step * 0.6) / 2, vy0 + L.volH - vh, Math.max(1, step * 0.6), vh);
  });
  ctx.strokeStyle = COLORS.grid;
  ctx.beginPath(); ctx.moveTo(L.padL, vy0); ctx.lineTo(L.padL + L.plotW, vy0); ctx.stroke();

  ctx.fillStyle = COLORS.axis; ctx.font = '11px sans-serif'; ctx.textAlign = 'center';
  drawXLabels(ctx, L, h, xLabels(n, step, L, i => pts[i].t));
  if (legend) {
    legend.innerHTML += `<span class="chart-range">分时 · ${n} 个点 · ${pts[0].t} → ${pts[n - 1].t}</span>`;
  }

  if (state.hover != null && state.hover < n) {
    const i = state.hover, p = pts[i];
    const x = xOf(i), y = yOf(p.p);
    ctx.strokeStyle = '#c9bcae'; ctx.setLineDash([4, 4]);
    ctx.beginPath(); ctx.moveTo(x, L.padT); ctx.lineTo(x, vy0 + L.volH); ctx.stroke();
    ctx.beginPath(); ctx.moveTo(L.padL, y); ctx.lineTo(L.padL + L.plotW, y); ctx.stroke();
    ctx.setLineDash([]);
    const pct = (p.p / prev - 1) * 100;
    const dv = i ? (p.v || 0) - (pts[i - 1].v || 0) : (p.v || 0);
    showTip(x, y, w, `<b>${p.t}</b><br>价 <span style="color:${pct >= 0 ? '#ff8a80' : '#7fd8b8'}">${fmt(p.p)}</span>（${fmtPct(pct)}）
      <br>均价 ${fmt(p.avg)}<br>量 ${fmtVol(dv, state.quote ? state.quote.market : '')}`);
  } else hideTip();
}

function drawNav(ctx, w, h) {
  let series = state.navSeries || [];
  const legend = $('chartLegend');
  if (legend) legend.innerHTML = `<span><i style="background:${COLORS.line}"></i>单位净值</span>
    <span><i style="background:${COLORS.ma20}"></i>MA20</span>`;
  if (!series.length) {
    ctx.fillStyle = COLORS.axis; ctx.font = '13px sans-serif'; ctx.textAlign = 'center';
    ctx.fillText('暂无净值数据', w / 2, h / 2);
    return;
  }
  const total = series.length;
  const cut = state.navRange === '6m' ? 120 : state.navRange === '1y' ? 250 : total;
  const data = series.slice(Math.max(0, total - cut));
  const L = axisLayout(w, h, false);
  const n = data.length;
  const vals = data.map(d => d.nav);
  const ma20 = smaArr(vals, 20);
  let lo = Math.min(...vals), hi = Math.max(...vals);
  ma20.forEach(v => { if (v != null) { lo = Math.min(lo, v); hi = Math.max(hi, v); } });
  [lo, hi] = padRange(lo, hi, 0.06);
  const yOf = v => L.padT + (hi - v) / (hi - lo) * L.mainH;
  const step = L.plotW / n;
  const xOf = i => L.padL + step * (i + 0.5);

  drawGrid(ctx, L, w, lo, hi, v => v.toFixed(4));

  ctx.beginPath();
  data.forEach((d, i) => { const x = xOf(i), y = yOf(d.nav); i ? ctx.lineTo(x, y) : ctx.moveTo(x, y); });
  ctx.strokeStyle = COLORS.line; ctx.lineWidth = 1.8; ctx.stroke();
  ctx.lineTo(xOf(n - 1), L.padT + L.mainH); ctx.lineTo(xOf(0), L.padT + L.mainH); ctx.closePath();
  const g = ctx.createLinearGradient(0, L.padT, 0, L.padT + L.mainH);
  g.addColorStop(0, 'rgba(255,122,107,.25)'); g.addColorStop(1, 'rgba(255,122,107,0)');
  ctx.fillStyle = g; ctx.fill();

  ctx.beginPath(); let st = false;
  ma20.forEach((v, i) => {
    if (v == null) return;
    const x = xOf(i), y = yOf(v);
    if (!st) { ctx.moveTo(x, y); st = true; } else ctx.lineTo(x, y);
  });
  ctx.strokeStyle = COLORS.ma20; ctx.lineWidth = 1.2; ctx.stroke();

  ctx.fillStyle = COLORS.axis; ctx.font = '11px sans-serif'; ctx.textAlign = 'center';
  drawXLabels(ctx, L, h, xLabels(n, step, L, i => dateLabel(data[i].d, 'day')));
  if (legend) {
    legend.innerHTML += `<span class="chart-range">净值 · ${n} 个交易日 · ${data[0].d} → ${data[n - 1].d}</span>`;
  }

  if (state.hover != null && state.hover < n) {
    const i = state.hover, d = data[i];
    const x = xOf(i), y = yOf(d.nav);
    ctx.strokeStyle = '#c9bcae'; ctx.setLineDash([4, 4]);
    ctx.beginPath(); ctx.moveTo(x, L.padT); ctx.lineTo(x, L.padT + L.mainH); ctx.stroke();
    ctx.beginPath(); ctx.moveTo(L.padL, y); ctx.lineTo(L.padL + L.plotW, y); ctx.stroke();
    ctx.setLineDash([]);
    showTip(x, y, w, `<b>${d.d}</b><br>净值 ${fmt(d.nav, 4)}<br>日涨跌 ${fmtPct(d.pct)}
      ${d.acc ? '<br>累计 ' + fmt(d.acc, 4) : ''}${ma20[i] ? '<br>MA20 ' + fmt(ma20[i], 4) : ''}`);
  } else hideTip();
}

function showTip(x, y, w, html) {
  const t = $('tooltip');
  t.innerHTML = html;
  t.classList.remove('hidden');
  const tw = t.offsetWidth || 170;
  let left = x + 14;
  if (left + tw > w - 6) left = x - tw - 14;
  t.style.left = Math.max(4, left) + 'px';
  t.style.top = Math.max(4, y - 20) + 'px';
}

function hideTip() { $('tooltip').classList.add('hidden'); }

function bindChart() {
  const c = $('chart');
  const idxFromEvent = e => {
    const r = c.getBoundingClientRect();
    const isFund = state.cur && state.cur.startsWith('of');
    const isMin = !isFund && state.chartTab === 'minute' && state.minute;
    const L = axisLayout(r.width, r.height, !isFund, isMin ? 96 : 64);
    const x = e.clientX - r.left - L.padL;
    let n;
    if (isFund) {
      const total = (state.navSeries || []).length;
      const cut = state.navRange === '6m' ? 120 : state.navRange === '1y' ? 250 : total;
      n = Math.min(total, cut);
    } else if (isMin) n = state.minute.points.length;
    else n = (state.bars || []).length;
    if (!n) return null;
    const i = Math.floor(x / (L.plotW / n));
    return Math.max(0, Math.min(n - 1, i));
  };
  c.addEventListener('mousemove', e => { state.hover = idxFromEvent(e); drawChart(); });
  c.addEventListener('mouseleave', () => { state.hover = null; drawChart(); });
  let rt = null;
  window.addEventListener('resize', () => {
    clearTimeout(rt);
    rt = setTimeout(drawChart, 120);
  });
  $('chartTabs').addEventListener('click', async e => {
    const b = e.target.closest('.chart-tab');
    if (!b) return;
    const tab = b.dataset.tab;
    if (state.cur && state.cur.startsWith('of')) {
      state.navRange = tab;
      setChartTabs();
      drawChart();
    } else {
      state.userPicked = true;
      state.chartTab = tab;
      state.hover = null;
      setChartTabs();
      try { await loadChart(); } catch (err) { toast('图表加载失败：' + err.message); }
    }
  });
}

/* ---------------- AI 面板 ---------------- */
function scoreColor(s) {
  if (s >= 70) return '#f0554a';
  if (s >= 58) return '#3fbf9f';
  if (s >= 45) return '#f5b041';
  return '#9aa3ad';
}

function renderAI(a) {
  const C = 2 * Math.PI * 48;
  const col = scoreColor(a.score);
  const toneCls = { good: 'tone-good', ok: 'tone-ok', mid: 'tone-mid', bad: 'tone-bad' }[a.tone] || 'tone-mid';
  const dims = (a.dimensions || []).map(d => `
    <div class="dim-row">
      <span class="dim-name">${esc(d.name)}</span>
      <span class="dim-bar"><i style="width:${d.score}%;background:${scoreColor(d.score)}"></i></span>
      <span class="dim-score" style="color:${scoreColor(d.score)}">${d.score}</span>
      <span class="dim-weight">${d.weight}%</span>
    </div>`).join('');
  const bullets = (a.bullets || []).map(b => `<li>${esc(b)}</li>`).join('');
  const risks = (a.risks || []).map(b => `<li>${esc(b)}</li>`).join('');
  $('aiBody').innerHTML = `
    <div class="gauge-wrap">
      <div class="gauge">
        <svg width="112" height="112" viewBox="0 0 112 112">
          <circle cx="56" cy="56" r="48" fill="none" stroke="#f3ece2" stroke-width="10"/>
          <circle cx="56" cy="56" r="48" fill="none" stroke="${col}" stroke-width="10"
            stroke-linecap="round" stroke-dasharray="${(a.score / 100 * C).toFixed(1)} ${C.toFixed(1)}"/>
        </svg>
        <div class="g-score"><span class="g-num" style="color:${col}">${a.score}</span><span class="g-label">综合评分</span></div>
      </div>
      <div class="verdict">
        <span class="v-level ${toneCls}">${esc(a.level)}</span>
        <div class="v-text">${esc(a.conclusion)}</div>
      </div>
    </div>
    <div class="dims">${dims}</div>
    ${bullets ? `<div class="ai-sub"><span class="dot" style="background:#3fbf9f"></span>积极信号</div><ul class="ai-list">${bullets}</ul>` : ''}
    ${risks ? `<div class="ai-sub"><span class="dot" style="background:#f0554a"></span>风险提示</div><ul class="ai-list">${risks}</ul>` : ''}
    <div class="ai-actions">
      <button class="btn primary" id="btnLLM">AI 深度解读</button>
    </div>
    <div class="ask-row">
      <input id="askInput" type="text" placeholder="追问，例如：现在适合定投吗？">
      <button class="btn small" id="btnAsk">发送</button>
    </div>
    <div id="llmBox" class="llm-box hidden"></div>
    <div class="disclaimer">${esc(a.disclaimer || '')}</div>`;
  $('btnLLM').addEventListener('click', () => askLLM(''));
  $('btnAsk').addEventListener('click', () => askLLM($('askInput').value));
  $('askInput').addEventListener('keydown', e => { if (e.key === 'Enter') askLLM($('askInput').value); });
}

async function runAnalysis() {
  if (!state.cur) return;
  try {
    const a = await api('/api/analyze?uid=' + encodeURIComponent(state.cur));
    state.analysis = a;
    renderAI(a);
  } catch (e) {
    $('aiBody').innerHTML = `<div class="empty">分析失败：${esc(e.message)}</div>`;
  }
}

async function askLLM(question) {
  if (state.llmBusy || !state.cur) return;
  const box = $('llmBox');
  if (!box) return;
  state.llmBusy = true;
  box.className = 'llm-box loading';
  box.textContent = '正在请大模型分析，约需 5～20 秒…';
  try {
    const j = await api('/api/ai', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ uid: state.cur, question: question || '' }),
    });
    box.className = 'llm-box';
    box.textContent = j.text + '\n\n' + (j.disclaimer || '');
  } catch (e) {
    box.className = 'llm-box';
    box.textContent = '⚠️ ' + e.message + '\n\n如果还没配置大模型，可点右上角「设置」填入 DeepSeek 或豆包的 API Key；不填也能用上方的量化评分。';
  } finally {
    state.llmBusy = false;
  }
}

/* ---------------- 设置 ---------------- */
async function loadConfig() {
  try {
    const j = await api('/api/config');
    state.refreshSec = j.refresh_seconds || 8;
    $('cfgRefresh').value = state.refreshSec;
    const sel = $('cfgPreset');
    sel.innerHTML = (j.presets || []).map(p => `<option value="${p.id}">${esc(p.name)}</option>`).join('') +
      '<option value="custom">自定义</option>';
    const ai = j.ai || {};
    $('cfgBase').value = ai.base_url || '';
    $('cfgModel').value = ai.model || '';
    $('cfgKey').value = '';
    $('cfgKeyHint').textContent = ai.has_key ? '当前已配置：' + ai.key_masked + '（留空则保持不变）' : '还没有配置 Key';
    sel.dataset.presets = JSON.stringify(j.presets || []);
    const match = (j.presets || []).find(p => p.base_url === ai.base_url);
    sel.value = match ? match.id : 'custom';
    if (j.readonly) {
      $('cfgKeyHint').textContent = '线上版：AI 配置由服务端环境变量管理，页面上不能改';
      ['cfgPreset', 'cfgBase', 'cfgModel', 'cfgKey', 'cfgSave'].forEach(id => { $(id).disabled = true; });
    }
  } catch (e) { /* ignore */ }
}

function bindSettings() {
  $('btnSetting').addEventListener('click', async () => {
    await loadConfig();
    $('settingMask').classList.remove('hidden');
  });
  $('cfgCancel').addEventListener('click', () => $('settingMask').classList.add('hidden'));
  $('settingMask').addEventListener('click', e => { if (e.target.id === 'settingMask') $('settingMask').classList.add('hidden'); });
  $('cfgPreset').addEventListener('change', e => {
    const presets = JSON.parse(e.target.dataset.presets || '[]');
    const p = presets.find(x => x.id === e.target.value);
    if (p) { $('cfgBase').value = p.base_url; $('cfgModel').value = p.model; }
  });
  $('cfgSave').addEventListener('click', async () => {
    const body = {
      refresh_seconds: Number($('cfgRefresh').value) || 8,
      base_url: $('cfgBase').value.trim(),
      model: $('cfgModel').value.trim(),
    };
    const key = $('cfgKey').value.trim();
    if (key) body.api_key = key;
    try {
      const j = await api('/api/config', {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
      });
      state.refreshSec = j.refresh_seconds || 8;
      startPolling();
      $('settingMask').classList.add('hidden');
      toast('设置已保存');
    } catch (e) { toast('保存失败：' + e.message); }
  });
}

/* ---------------- 事件绑定 ---------------- */
function bindEvents() {
  bindSearch();
  bindChart();
  bindSettings();
  const onListClick = e => {
    const del = e.target.closest('[data-del]');
    if (del) {
      e.stopPropagation();
      state.watch = state.watch.filter(w => w.uid !== del.dataset.del);
      saveWatch(); renderWatch(); renderWatchBtn();
      return;
    }
    const li = e.target.closest('.watch-item');
    if (li) select(li.dataset.uid);
  };
  $('stockList').addEventListener('click', onListClick);
  $('fundList').addEventListener('click', onListClick);
  $('goldList').addEventListener('click', e => {
    const li = e.target.closest('.watch-item');
    if (li) select(li.dataset.uid);
  });
  $('indexBar').addEventListener('click', e => {
    const chip = e.target.closest('.index-chip');
    if (chip && chip.dataset.uid) select(chip.dataset.uid);
  });
  ['hotStockList', 'hotFundList'].forEach(id => {
    const el = $(id);
    if (!el) return;
    el.addEventListener('click', e => {
      const li = e.target.closest('.watch-item');
      if (li) select(li.dataset.uid);
    });
  });
  [['hotStockTabs', 'stock'], ['hotFundTabs', 'fund']].forEach(([id, kind]) => {
    const box = $(id);
    if (!box) return;
    box.addEventListener('click', e => {
      const b = e.target.closest('.mini-tab');
      if (!b) return;
      box.querySelectorAll('.mini-tab').forEach(x => x.classList.remove('active'));
      b.classList.add('active');
      if (kind === 'stock') state.hotStockMetric = b.dataset.m;
      else state.hotFundMetric = b.dataset.m;
      loadHot(kind);
    });
  });
  document.querySelectorAll('.side-tab').forEach(b => b.addEventListener('click', () => {
    document.querySelectorAll('.side-tab').forEach(x => x.classList.remove('active'));
    b.classList.add('active');
    const side = b.dataset.side;
    state.side = side;
    $('sideStock').classList.toggle('hidden', side !== 'stock');
    $('sideFund').classList.toggle('hidden', side !== 'fund');
    $('sideGold').classList.toggle('hidden', side !== 'gold');
    if (side === 'gold') loadGold();
  }));
  $('btnWatch').addEventListener('click', toggleWatch);
  $('btnAnalyze').addEventListener('click', runAnalysis);
  $('bodyB').addEventListener('click', e => {
    const tr = e.target.closest('[data-goto]');
    if (tr) select(tr.dataset.goto);
  });
}

/* ---------------- 轮询 ---------------- */
function startPolling() {
  clearInterval(state.timer);
  state.timer = setInterval(tick, state.refreshSec * 1000);
}

async function tick() {
  state.tick++;
  try {
    await refreshWatchQuotes();
    await refreshCurrent(false);
    if (state.side === 'gold') await loadGold();
    if (state.tick % Math.max(1, Math.round(90 / state.refreshSec)) === 0) {
      loadHot('stock');
      loadHot('fund');
    }
    if (state.tick % 3 === 0) await loadIndices();
    // 开盘后自动切回分时
    if (state.cur && !state.cur.startsWith('of') && !state.userPicked && !state.noMinute
      && state.chartTab === 'day' && state.quote && !state.quote.pre_open) {
      state.chartTab = 'minute';
      setChartTabs();
      await loadChart();
    }
    const chartEvery = Math.max(1, Math.round(30 / state.refreshSec));
    if (state.tick % chartEvery === 0 && state.cur && !state.cur.startsWith('of')) await loadChart();
    if (state.tick % Math.max(1, Math.round(60 / state.refreshSec)) === 0 && state.cur && state.cur.startsWith('of')) {
      await refreshCurrent(true);
    }
    setStatus(true);
  } catch (e) {
    setStatus(false, e.message);
  }
}

async function init() {
  // 线上版：先问一次口令，避免整页先报错再弹窗
  try {
    const h = await fetch('/api/health').then(r => r.json());
    if (h && h.need_pass && !(localStorage.getItem(PASS_KEY) || '')) {
      const ok = await askPass('这个页面需要访问口令');
      if (!ok) { setStatus(false, '需要访问口令'); return; }
    }
  } catch (e) { /* 本地版没有这个接口也不影响 */ }
  state.watch = loadWatch();
  renderWatch();
  bindEvents();
  setChartTabs();
  loadConfig();
  loadHot('stock');
  loadHot('fund');
  try {
    await loadIndices();
    await refreshWatchQuotes();
    setStatus(true);
  } catch (e) { setStatus(false, e.message); }
  const first = state.watch[0];
  const params = new URLSearchParams(location.search);
  const want = params.get('uid');
  const tab = params.get('tab');
  const sideParam = params.get('side');
  if (sideParam && ['stock', 'fund', 'gold'].includes(sideParam)) {
    const b = document.querySelector(`.side-tab[data-side="${sideParam}"]`);
    if (b) b.click();
  }
  if (want) {
    await select(want);
    if (tab) {
      state.userPicked = true;
      state.chartTab = tab;
      setChartTabs();
      try { await loadChart(); } catch (e) { /* ignore */ }
    }
  } else if (first) await select(first.uid);
  startPolling();
}

init();
