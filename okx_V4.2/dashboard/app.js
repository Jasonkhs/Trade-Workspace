const $ = selector => document.querySelector(selector);
const canvas = $('canvas');
const ctx = canvas.getContext('2d');
const palette = {green:'#2dd4aa', red:'#ff687c', blue:'#72aaff', gold:'#efbd61', gray:'#95a2b6'};
const fmt = (n, digits = 2) => Number(n).toLocaleString('en-US', {
  minimumFractionDigits:digits, maximumFractionDigits:digits
});
const signed = (n, digits = 4) => (n > 0 ? '+' : '') + fmt(n, digits);
const tone = n => n > 0 ? 'green' : n < 0 ? 'red' : '';
const date = ms => new Date(ms + 28800000).toISOString().slice(5,19).replace('T',' ');
const text = (selector, value) => { $(selector).textContent = value; };
const numeric = value => {
  if (typeof value === 'number') return Number.isFinite(value) ? value : null;
  if (typeof value === 'string' && value.trim() !== '') {
    const parsed = Number(value);
    return Number.isFinite(parsed) ? parsed : null;
  }
  return null;
};
const amount = (value, digits = 2) => numeric(value) === null ? '—' :
  numeric(value).toLocaleString('en-US', {minimumFractionDigits:digits, maximumFractionDigits:8});
const RUNNER_STATES = ['frozen','recent','stale','observe','unknown'];
const PROTECTION_STATES = ['matched','missing','mismatch','unknown','flat'];
const FUNDING_STATES = ['consistent','difference','unknown','flat'];
let runner = null, runnerBusy = false, runnerAgeBase = null, runnerFetchedAt = 0;
let quoteState = 'loading', quoteTime = null, quoteCheckedAt = 0;
let data, busy = false, period = '15m', showLines = true, count = 76, offset = 0;
let localHistory = null;
let cursor, drag, scale;
let priceLines = [];

function metric(target, name, value, color = '') {
  const term = document.createElement('dt');
  const amount = document.createElement('dd');
  term.textContent = name;
  amount.textContent = value;
  amount.className = color;
  $(target).append(term,amount);
}

const clock = ms => numeric(ms) === null ? '—' : date(numeric(ms));
const quoteClock = ms => numeric(ms) === null ? '—' : date(numeric(ms)).slice(6,11);
const hourClock = ms => numeric(ms) === null ? '—' : date(numeric(ms)).slice(0,8) + ':00';

function ageText(seconds) {
  const value = numeric(seconds);
  if (value === null || value < 0) return '—';
  const total = Math.max(0, Math.floor(value));
  if (total < 60) return total + ' 秒';
  if (total < 3600) {
    const minutes = Math.floor(total / 60);
    const rest = total % 60;
    return minutes + ' 分' + (rest ? ' ' + rest + ' 秒' : '');
  }
  if (total < 86400) return Math.floor(total / 3600) + ' 小时';
  return Math.floor(total / 86400) + ' 天';
}

function frozenText(reason) {
  if (reason === 'demo_loop_repeated_errors') return '连续三轮轮询失败，已暂停自动交易。';
  if (reason === 'demo_loop_safety_stop') return '安全停机，已暂停自动交易。';
  if (reason === 'demo_daily_loss_limit') return '触及日亏损限额，已暂停自动交易。';
  if (reason === 'other') return '已暂停自动交易，原因待核。';
  return '已暂停自动交易，原因未提供。';
}

function frozenShort(reason) {
  if (reason === 'demo_loop_repeated_errors') return '连续三轮轮询失败';
  if (reason === 'demo_loop_safety_stop') return '安全停机';
  if (reason === 'demo_daily_loss_limit') return '触及日亏损限额';
  return reason ? '原因待核' : '原因未提供';
}

function signalText(r) {
  if (!r) return '—';
  const parts = [];
  const signal = numeric(r.signal);
  if (signal === 1) parts.push('多');
  else if (signal === -1) parts.push('空');
  else if (signal === 0) parts.push('观望');
  if (r.action === 'opened') parts.push('开仓');
  else if (r.action === 'closed') parts.push('平仓');
  else if (r.action === 'hold') parts.push('无操作');
  const bar = numeric(r.bar_ts_ms);
  if (bar !== null) parts.push(hourClock(bar));
  return parts.length ? parts.join(' · ') : '—';
}

function runnerState(r) {
  if (!r) return 'unknown';
  if (r.blocked === true) return 'frozen';
  const state = typeof r.state === 'string' ? r.state.toLowerCase() : '';
  return RUNNER_STATES.includes(state) ? state : 'unknown';
}

function currentRunnerAge() {
  if (runnerAgeBase === null) return null;
  const elapsed = runnerFetchedAt ? Math.max(0, (performance.now() - runnerFetchedAt) / 1000) : 0;
  return runnerAgeBase + elapsed;
}

function renderRunnerFacts(r) {
  const last = r ? numeric(r.last_cycle_ms) : null;
  text('#runner-success', last === null || last > Date.now() + 2000 ? '—' : clock(last));
  text('#runner-age', ageText(currentRunnerAge()));
  text('#runner-signal', signalText(r));
  const frozen = r ? numeric(r.frozen_at_ms) : null;
  text('#runner-frozen', frozen === null || frozen > Date.now() + 2000 ? '—' : clock(frozen));
  const pending = r ? numeric(r.unknown_intents) : null;
  const show = pending !== null && pending > 0;
  $('#runner-unknown-fact').hidden = !show;
  text('#runner-unknown', show ? Math.trunc(pending) + ' 笔' : '—');
}

function applyRunnerStatus(tagText, tone, robotText, headlineText, state) {
  const tag = $('#runner-tag');
  tag.textContent = tagText;
  tag.dataset.tone = tone;
  text('#runner-headline', headlineText);
  const robot = $('#robot');
  robot.textContent = robotText;
  robot.dataset.tone = tone;
  $('#runner').dataset.state = state;
}

function renderRunner(r, failed = false) {
  if (failed) {
    const prior = r;
    const priorState = runnerState(prior);
    const priorFrozen = Boolean(prior) && (priorState === 'frozen' || prior.blocked === true);
    const headline = priorFrozen
      ? '运行状态暂不可用；上次为冻结（' + frozenShort(prior.reason) + '）。'
      : '运行状态暂不可用。';
    applyRunnerStatus('状态未知', 'muted', '自动执行状态未知', headline, 'unknown');
    renderRunnerFacts(prior);
    return;
  }
  const state = runnerState(r);
  if (state === 'frozen') {
    applyRunnerStatus('需人工复核', 'danger', '自动执行已冻结', frozenText(r.reason), 'frozen');
  } else if (state === 'recent') {
    applyRunnerStatus('近期轮询', 'ok', '自动执行近期有轮询',
      '近期有成功轮询；不代表进程存活或交易获准。', 'recent');
  } else if (state === 'stale') {
    const stale = numeric(r.stale_seconds);
    const threshold = stale === null ? 180 : Math.round(stale);
    applyRunnerStatus('轮询超时', 'warn', '自动执行轮询超时',
      '超过 ' + threshold + ' 秒无成功轮询。', 'stale');
  } else if (state === 'observe') {
    applyRunnerStatus('观察模式', 'warn', '自动执行仅观察',
      '观察模式，只记录不下单。', 'observe');
  } else {
    applyRunnerStatus('状态未知', 'muted', '自动执行状态未知', '运行状态不明确。', 'unknown');
  }
  renderRunnerFacts(r);
}

function renderQuote() {
  const el = $('#status');
  if (quoteState === 'none') {
    el.textContent = '行情暂不可用';
    el.className = 'red';
  } else if (quoteState === 'old') {
    el.textContent = '行情旧快照';
    el.className = 'gold';
  } else if (quoteState === 'ok') {
    el.textContent = quoteTime === null ? '行情 —' : '行情 ' + quoteClock(quoteTime);
    el.className = 'green';
  } else {
    el.textContent = '行情读取中';
    el.className = '';
  }
}

function probeLeg(prefix, leg) {
  const row = leg && typeof leg === 'object' ? leg : null;
  text(prefix + '-contracts', row && numeric(row.contracts) !== null ? amount(row.contracts) + ' 张' : '—');
  text(prefix + '-notional', row && numeric(row.notional) !== null ? amount(row.notional) + ' USDT' : '—');
  const leverage = row ? numeric(row.leverage) : null;
  text(prefix + '-leverage', leverage !== null ? leverage + '×' : row ? '拒绝' : '—');
  text(prefix + '-margin', row && numeric(row.initial_margin) !== null ? amount(row.initial_margin) + ' USDT' : '—');
}

function renderProbe(position) {
  const probe = data ? data.probe : null;
  const usable = probe !== null && typeof probe === 'object' && !Array.isArray(probe);
  const tag = $('#probe-tag');
  $('#probe-grid').hidden = !usable;
  $('#probe-unavailable').hidden = usable;
  if (!usable) {
    tag.textContent = '全仓试算不可用';
    tag.dataset.tone = 'muted';
    return;
  }
  const blocked = probe.blocked === true;
  tag.textContent = blocked ? '全仓试算阻断' : probe.blocked === false ? '全仓试算未阻断' : '全仓试算待核';
  tag.dataset.tone = blocked ? 'danger' : probe.blocked === false ? 'ok' : 'warn';
  const cross = numeric(probe.cross_leverage);
  text('#probe-cross', cross !== null ? cross + '×' : '—');
  const available = numeric(probe.available);
  text('#probe-available', available !== null ? amount(available) + ' USDT' : '—');
  const tier = numeric(probe.tier_cap);
  text('#probe-tier', tier !== null ? tier + '×' : '—');
  text('#probe-position', position
    ? position.leverage + '× · ' + (position.mode === 'isolated' ? '逐仓' : '全仓')
    : '无持仓');
  probeLeg('#probe-regular', probe.regular);
  probeLeg('#probe-reduced', probe.reduced);
  const list = $('#probe-reasons');
  list.replaceChildren();
  const reasons = Array.isArray(probe.reasons)
    ? probe.reasons.filter(reason => typeof reason === 'string' && reason.trim()) : [];
  if (!reasons.length) {
    const row = document.createElement('li');
    row.className = 'muted';
    row.textContent = blocked ? '未提供全仓试算阻断原因' : '全仓试算无阻断原因';
    list.append(row);
  } else {
    for (const reason of reasons) {
      const row = document.createElement('li');
      row.textContent = reason;
      list.append(row);
    }
  }
}

function setHistoryMode(active) {
  for (const selector of ['#live-account', '#periods', '.legend', '#probe']) {
    $(selector).hidden = active;
  }
  for (const selector of ['#history-account', '#history-period', '#history-key']) {
    $(selector).hidden = !active;
  }
  text('#price-kind', active ? '历史收盘价' : '标记价');
}

function renderHistory(history) {
  const latest = history.fills[0];
  const until = date(history.until);
  setHistoryMode(true);
  text('#price', fmt(history.candles.at(-1)[4]));
  text('#size', '截至 ' + until + ' · 北京时间');
  text('#stamp', '本地历史截至 ' + until);
  $('#last-fill').replaceChildren();
  priceLines = [];
  if (latest) {
    const [time, side, size, price, fee] = latest;
    metric('#last-fill', '成交时间', date(time));
    metric('#last-fill', '方向', side === 'buy' ? '买入' : '卖出', side === 'buy' ? 'green' : 'red');
    metric('#last-fill', '成交价', fmt(price) + ' USDT', 'blue');
    metric('#last-fill', '数量', amount(size) + ' 张');
    metric('#last-fill', '手续费', fmt(fee, 6) + ' USDT');
    if (time >= history.candles[0][0] && time < history.until && numeric(price) > 0) {
      priceLines.push({title:'成交', price:Number(price), color:'blue'});
    }
  } else {
    text('#last-fill', '暂无成交');
  }
  $('#history-key').hidden = !priceLines.length;
  $('#levels').disabled = !priceLines.length;
  renderFills(history.fills);
  reset();
}

function render() {
  setHistoryMode(false);
  $('#levels').disabled = false;
  const p = data.position;
  text('#price', fmt(data.mark));
  text('#stamp', '更新于 ' + date(data.time));
  text('#side', p ? (p.size > 0 ? '多仓' : '空仓') + ' ' + p.leverage + '×' : '空仓');
  $('#side').className = p ? tone(p.size) : '';
  text('#size', p ? (p.mode === 'isolated' ? '逐仓' : '全仓') + ' · ' +
       Math.abs(p.size) + ' 张 / ' + p.btc + ' BTC' : '');
  const friction = p ? p.fee + p.funding : null;
  text('#pos-mode', p ? (p.mode === 'isolated' ? '逐仓' : '全仓') : '无持仓');
  text('#pos-leverage', p ? p.leverage + '×' : '—');
  text('#pos-friction', p ? signed(friction, 6) + ' USDT' : '—');
  $('#pos-friction').className = p ? tone(friction) : '';
  text('#net', p ? signed(p.net) : '—');
  $('#net').className = p ? tone(p.net) : '';
  $('#costs').replaceChildren();
  $('#lines').replaceChildren();
  $('details').hidden = !p;
  priceLines = [];
  text('#distance', p ? '按标记价估算，已扣预计平仓费' : '当前没有持仓');
  if (p) {
    const paid = p.fee + p.funding;
    metric('#costs','浮动盈亏',signed(p.gross),tone(p.gross));
    metric('#costs','成交手续费',signed(p.fee,6),tone(p.fee));
    metric('#costs','交易所资金费',signed(p.funding,6),tone(p.funding));
    const check = data.funding_check && typeof data.funding_check === 'object' ? data.funding_check : null;
    const checkState = check && FUNDING_STATES.includes(check.state) ? check.state : 'unknown';
    const localFunding = check ? numeric(check.local) : null;
    const delta = check ? numeric(check.delta) : null;
    let checkValue = '未核对', checkTone = '';
    if (checkState === 'difference') {
      checkValue = delta === null ? '有差异' : signed(delta,6);
      checkTone = 'gold';
    } else if (checkState === 'consistent') {
      checkValue = '一致';
      checkTone = 'green';
    } else if (checkState === 'flat') {
      checkValue = '无持仓';
    }
    metric('#costs','资金费差额', checkValue, checkTone);
    metric('#costs','已发生摩擦净额',signed(paid,6),tone(paid));
    if (p.other) metric('#costs','其他已实现盈亏',signed(p.other,6));
    metric('#costs','预计平仓费',signed(-p.exitFee,6));
    const localNote = localFunding === null ? '' : '本次本地入账 ' + signed(localFunding,6) + ' USDT。';
    text('#formula','已发生摩擦净额 = 手续费收支 + 交易所资金费，负数为支出。预计净盈亏 = 浮动盈亏 + 仓位已实现盈亏（含上述收支）− 预计平仓费。平仓按标记价和吃单费率 ' +
      fmt(p.rate * 100,3) + '% 估算。保本价取自 OKX。入场滑点已反映在成交价中，未另计未来滑点。资金费差额 = 交易所同期资金费 − 本地入账；' +
      localNote + '仅做核验，不加入盈亏。');
    priceLines.push({title:'开仓', price:p.entry, color:'blue'});
    metric('#lines','开仓均价',fmt(p.entry),'blue');
    if (p.breakeven) {
      priceLines.push({title:'保本',price:p.breakeven,color:'gold'});
      const gap = (data.mark - p.breakeven) * Math.sign(p.size);
      text('#distance',(gap >= 0 ? '已越过保本价 ' : '距保本还差 ') + fmt(Math.abs(gap)) + ' USDT / BTC');
    }
    metric('#lines','扣费保本价',p.breakeven ? fmt(p.breakeven) : '暂无','gold');
  }
  for (const [kind,label,color] of [['tp','止盈','green'],['sl','止损','red']]) {
    const rows = p ? p.levels.filter(l => l.kind === kind) : [];
    text('#'+kind, label + (p && !rows.length ? '未设置' : ''));
    if (!rows.length) metric('#lines',label,p ? '未设置' : '—');
    for (const level of rows) {
      metric('#lines',label + '触发价',fmt(level.price),color);
      priceLines.push({title:label,price:level.price,color});
    }
  }
  const protection = data.protection && typeof data.protection === 'object' ? data.protection : null;
  const protectionState = protection && PROTECTION_STATES.includes(protection.state) ? protection.state : 'unknown';
  const covered = protection ? numeric(protection.contracts) : null;
  let coverage = '未核对', coverageTone = '';
  if (protectionState === 'matched') {
    coverage = (covered === null ? '' : fmt(covered,2) + ' 张 · ') + '标记价触发';
    coverageTone = 'green';
  } else if (protectionState === 'missing') {
    coverage = '缺失';
    coverageTone = 'red';
  } else if (protectionState === 'mismatch') {
    coverage = '不一致' + (covered === null ? '' : ' · ' + fmt(covered,2) + ' 张');
    coverageTone = 'red';
  } else if (protectionState === 'flat') {
    coverage = '无持仓';
  }
  metric('#lines','止损覆盖', coverage, coverageTone);
  priceLines.push({title:'标记',price:data.mark,color:'green'});
  renderFills(data.fills);
  renderProbe(p);
  draw();
}

function renderFills(fills) {
  $('tbody').replaceChildren();
  text('#count','本地账本 · 最近 ' + fills.length + ' 笔');
  for (const [time,side,size,price,fee,pnl] of fills) {
    const row = $('tbody').insertRow();
    const buy = side === 'buy';
    for (const v of [date(time),buy?'买入':'卖出',fmt(price),size,fmt(fee,6),signed(Number(pnl))]) {
      row.insertCell().textContent = v;
    }
    row.cells[1].className = buy ? 'green' : 'red';
  }
}

function segment(x,y,x2,y2,color,dashes=[]) {
  ctx.strokeStyle = color;
  ctx.setLineDash(dashes);
  ctx.beginPath();
  ctx.moveTo(x,y);
  ctx.lineTo(x2,y2);
  ctx.stroke();
  ctx.setLineDash([]);
}

function label(value,x,y,color,align='left') {
  ctx.fillStyle = color;
  ctx.textAlign = align;
  ctx.fillText(value,x,y);
}

function draw() {
  const series = data || localHistory;
  if (!series) return;
  const w = canvas.clientWidth, h = canvas.clientHeight;
  const ratio = window.devicePixelRatio || 1;
  canvas.width = w*ratio;
  canvas.height = h*ratio;
  ctx.scale(ratio,ratio);
  ctx.font = '12px "Segoe UI","Microsoft YaHei",sans-serif';
  ctx.textBaseline = 'middle';
  const right = w - (w<500 ? 97 : 114);
  const bottom = h-30, axis = bottom - Math.round(h*.16);
  const n = Math.min(count,series.candles.length);
  offset = Math.max(0,Math.min(offset,series.candles.length-n));
  const end = series.candles.length-offset;
  const bars = series.candles.slice(end-n,end);
  const step = (right-18)/n;
  const x = i => 10 + (i+.5)*step;
  const lines = priceLines.filter(l => showLines || l.title==='标记');
  const low = Math.min(...bars.map(b=>b[3]),...lines.map(l=>l.price));
  const high = Math.max(...bars.map(b=>b[2]),...lines.map(l=>l.price));
  const span = Math.max(1,high-low);
  const y = p => 26 + (high-p)/span*(axis-57);
  const vol = Math.max(1,...bars.map(b=>b[5]));
  const interval = Math.ceil(n/Math.max(2,Math.floor(right/105)));
  const gray = palette.gray;
  for (let i=0;i<n;i++) {
    if ((end-n+i)%interval !== 0 || x(i)<30 || x(i)>right-25) continue;
    segment(x(i),10,x(i),bottom,'#1f2734');
    const stamp = date(bars[i][0]);
    label(series.duration>=3600000 ? stamp.slice(0,5) + (series.duration<86400000 ? stamp.slice(5,8)+'时':'') :
      stamp.slice(6,11),x(i),bottom+15,gray,'center');
  }
  const ticks = [];
  const raw = span/6;
  const power = Math.pow(10,Math.floor(Math.log10(raw)));
  const tick = [1,2,2.5,5,10].find(k=>k*power>=raw)*power;
  for(let v=Math.ceil(low/tick)*tick; v<=high; v+=tick) {
    segment(10,y(v),right,y(v),'#242e3d');
    ticks.push(v);
  }
  segment(10,axis,right,axis,'#293242');
  const width = Math.max(1,step*.68);
  const fill = localHistory?.fills[0];
  const trade = data?.position || (fill && priceLines.length ? {
    opened:fill[0], entry:Number(fill[3]), size:fill[1] === 'buy' ? 1 : -1
  } : null);
  bars.forEach(([t,o,hi,lo,c,volume],i)=>{
    const color = c>=o ? palette.green : palette.red;
    const center = Math.round(x(i))+.5;
    segment(center,y(hi),center,y(lo),color);
    ctx.fillStyle = color;
    ctx.fillRect(center-width/2,Math.min(y(o),y(c)),width,Math.max(1,Math.abs(y(o)-y(c))));
    const height = volume/vol*(bottom-axis-12);
    ctx.fillStyle = color+'66';
    ctx.fillRect(center-width/2,bottom-height,width,height);
    if (trade && trade.opened>=t && trade.opened<t+series.duration) {
      const py = y(trade.entry);
      ctx.fillStyle = palette.blue;
      ctx.beginPath();
      ctx.arc(center,py,5,0,2*Math.PI);
      ctx.fill();
      const dir = trade.size>0 ? 1 : -1;
      segment(center,py,center,py+dir*18,palette.blue);
      label(dir>0?'买入':'卖出',Math.min(right-16,Math.max(18,center)),py+dir*27,palette.blue,'center');
    }
  });
  const ordered = lines.slice().sort((a,b)=>b.price-a.price);
  let prev = -12;
  for (const line of ordered) {
    line.at = Math.max(prev+23,y(line.price));
    prev = line.at;
  }
  let next = axis+10;
  for(const line of ordered.reverse()){
    line.at = Math.min(line.at,next-23);
    next = line.at;
    const color = palette[line.color];
    segment(10,y(line.price),right-8,y(line.price),color+'ad',[5,4]);
    segment(right-8,y(line.price),right,line.at,color);
    ctx.fillStyle = color;
    ctx.beginPath();
    ctx.roundRect(right,line.at-10,w-right-5,20,3);
    ctx.fill();
    label(line.title+' '+fmt(line.price),right+(w-right-5)/2,line.at,'#08121b','center');
  }
  for (const v of ticks) if (ordered.every(l=>Math.abs(l.at-y(v))>18))
    label(fmt(v,0),w-14,y(v),gray,'right');
  const idx = cursor ? Math.max(0,Math.min(n-1,Math.floor((cursor.x-10)/step))) : n-1;
  const [t,o,hi,lo,c,volume] = bars[idx];
  $('#ohlc').replaceChildren();
  for(const [k,v] of [['开',o],['高',hi],['低',lo],['收',c]]) {
    const item = document.createElement('span');
    const number = document.createElement('b');
    number.className = tone(c-o);
    number.textContent = fmt(v);
    item.append(k+' ',number);
    $('#ohlc').append(item);
  }
  label('成交量  '+fmt(volume)+' 张',14,axis+11,gray);
  if(cursor && cursor.x<=right && !drag) {
    segment(x(idx),8,x(idx),bottom,'#9aaabe',[3,4]);
    const tx = Math.max(48,Math.min(x(idx),right-48));
    ctx.fillStyle = '#344054';
    ctx.fillRect(tx-46,bottom,92,27);
    label(date(t).slice(0,11),tx,bottom+14,'white','center');
    if(cursor.y<axis) {
      segment(10,cursor.y,right,cursor.y,'#9aaabe',[3,4]);
      ctx.fillStyle = '#344054';
      const crowded = ordered.some(line => Math.abs(line.at-cursor.y)<22);
      const edge = crowded ? right-12 : w-10;
      ctx.fillRect(edge-75,cursor.y-10,82,20);
      label(fmt(high-(cursor.y-26)*span/(axis-57)),edge,cursor.y,'white','right');
    }
  }
  scale = step;
}

function reset() {
  count = canvas.clientWidth < 550 ? 36 : 76;
  offset = 0;
  cursor = null;
  draw();
}
canvas.onwheel = e => {
  e.preventDefault();
  count = Math.min(200,Math.max(15,count+Math.sign(e.deltaY)*6));
  draw();
};
canvas.onpointerdown = e => {
  canvas.setPointerCapture(e.pointerId);
  drag = {x:e.clientX,offset};
};
canvas.onpointermove = e => {
  cursor = {x:e.offsetX,y:e.offsetY};
  if(drag && scale) offset = drag.offset+Math.round((e.clientX-drag.x)/scale);
  draw();
};
canvas.onpointerup = canvas.onpointercancel = () => {drag=null;draw()};
canvas.onpointerleave = () => {cursor=null;draw()};
$('#reset').onclick = reset;
$('#levels').onclick = () => {
  showLines = !showLines;
  $('#levels').setAttribute('aria-pressed',showLines);
  draw();
};
new ResizeObserver(draw).observe(canvas);

async function refreshRunner() {
  if (runnerBusy) return;
  runnerBusy = true;
  try {
    const res = await fetch('/api/runner', {cache:'no-store', signal:AbortSignal.timeout(8000)});
    if (!res.ok) throw Error();
    const payload = await res.json();
    const candidate = payload && typeof payload === 'object'
      ? (payload.state !== undefined ? payload : (payload.data || payload.runner)) : null;
    if (!candidate || typeof candidate !== 'object') throw Error('runner payload');
    runner = candidate;
    const age = numeric(candidate.age_seconds);
    runnerAgeBase = age !== null && age >= 0 ? age : null;
    const last = numeric(candidate.last_cycle_ms);
    if (runnerAgeBase === null && last !== null) {
      const deltaMs = Date.now() - last;
      if (deltaMs >= 0) runnerAgeBase = deltaMs / 1000;
    }
    runnerFetchedAt = performance.now();
    renderRunner(candidate, false);
  } catch {
    renderRunner(runner, true);
  } finally {
    runnerBusy = false;
  }
}

async function refresh() {
  if (busy) return;
  const requested = period;
  let failure = 'OKX Demo 数据暂不可用。';
  busy = true;
  try {
    const res = await fetch('/api/'+requested,{signal:AbortSignal.timeout(25000)});
    if (!res.ok) {
      const detail = await res.json().catch(() => null);
      if (detail?.error === 'dns') failure = '无法解析 OKX 域名，请检查网络连接。';
      if (detail?.error === 'timeout') failure = 'OKX Demo 请求超时。';
      throw Error();
    }
    const updated = await res.json();
    if (period !== requested) return;
    const changed = data?.bar !== period;
    data = updated;
    localHistory = null;
    if (changed) reset();
    render();
    quoteState = 'ok';
    quoteTime = data.time;
    quoteCheckedAt = Date.now();
    renderQuote();
    $('#warning').hidden = $('#loading').hidden = true;
  } catch {
    if (!data && !localHistory) {
      try {
        const response = await fetch('/api/history', {cache:'no-store', signal:AbortSignal.timeout(5000)});
        const history = response.ok ? await response.json() : null;
        if (history?.source === 'local_history' && history.bar === '1H' && history.candles?.length) {
          localHistory = history;
          renderHistory(history);
        }
      } catch {
        localHistory = null;
      }
    }
    quoteState = data ? 'old' : 'none';
    renderQuote();
    $('#warning').hidden = false;
    const context = data ? '正在显示上次成功快照，请核对更新时间。'
      : localHistory ? '当前仅显示本地历史。' : '';
    text('#warning', failure + context + '每 15 秒自动重试。');
    $('#loading').hidden = true;
    if(data && period===requested) select(data.bar);
  } finally {
    busy = false;
    if(period!==requested && period!==data?.bar) refresh();
  }
}
function select(value) {
  period=value;
  document.querySelectorAll('[data-bar]').forEach(b=>b.classList.toggle('active',b.dataset.bar===period));
}
$('#periods').onclick = e => {
  if(!e.target.dataset.bar) return;
  select(e.target.dataset.bar);
  $('#loading').hidden = false;
  refresh();
};
$('#refresh').onclick = () => {
  refresh();
  refreshRunner();
};
refreshRunner();
refresh();
setInterval(refresh,15000);
setInterval(refreshRunner,15000);
setInterval(() => {
  if (runnerAgeBase !== null) text('#runner-age', ageText(currentRunnerAge()));
  if (quoteState === 'ok' && Date.now() - quoteCheckedAt > 45000) {
    quoteState = 'old';
    renderQuote();
  }
}, 5000);
