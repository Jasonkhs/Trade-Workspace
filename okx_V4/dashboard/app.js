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
let data, busy = false, period = '15m', showLines = true, count = 76, offset = 0;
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

function render() {
  const p = data.position;
  text('#robot', data.blocked ? '自动交易已冻结' : '开仓锁未触发');
  text('#price', fmt(data.mark));
  text('#stamp', '更新于 ' + date(data.time));
  text('#side', p ? (p.size > 0 ? '多仓' : '空仓') + ' ' + p.leverage + '×' : '空仓');
  $('#side').className = p ? tone(p.size) : '';
  text('#size', p ? (p.mode === 'isolated' ? '逐仓' : '全仓') + ' · ' +
       Math.abs(p.size) + ' 张 / ' + p.btc + ' BTC' : '');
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
    metric('#costs','资金费收支',signed(p.funding,6),tone(p.funding));
    metric('#costs','已发生摩擦净额',signed(paid,6),tone(paid));
    if (p.other) metric('#costs','其他已实现盈亏',signed(p.other,6));
    metric('#costs','预计平仓费',signed(-p.exitFee,6));
    text('#formula','已发生摩擦净额 = 手续费收支 + 资金费收支，负数为支出。预计净盈亏 = 浮动盈亏 + 仓位已实现盈亏（含上述收支）− 预计平仓费。平仓按标记价和吃单费率 ' +
      fmt(p.rate * 100,3) + '% 估算。保本价取自 OKX。入场滑点已反映在成交价中，未另计未来滑点。');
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
  priceLines.push({title:'标记',price:data.mark,color:'green'});
  $('tbody').replaceChildren();
  text('#count','本地账本 · 最近 ' + data.fills.length + ' 笔');
  for (const [time,side,size,price,fee,pnl] of data.fills) {
    const row = $('tbody').insertRow();
    const buy = side === 'buy';
    for (const v of [date(time),buy?'买入':'卖出',fmt(price),size,fmt(fee,6),signed(Number(pnl))]) {
      row.insertCell().textContent = v;
    }
    row.cells[1].className = buy ? 'green' : 'red';
  }
  draw();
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
  if (!data) return;
  const w = canvas.clientWidth, h = canvas.clientHeight;
  const ratio = window.devicePixelRatio || 1;
  canvas.width = w*ratio;
  canvas.height = h*ratio;
  ctx.scale(ratio,ratio);
  ctx.font = '12px "Segoe UI","Microsoft YaHei",sans-serif';
  ctx.textBaseline = 'middle';
  const right = w - (w<500 ? 97 : 114);
  const bottom = h-30, axis = bottom - Math.round(h*.16);
  const n = Math.min(count,data.candles.length);
  offset = Math.max(0,Math.min(offset,data.candles.length-n));
  const end = data.candles.length-offset;
  const bars = data.candles.slice(end-n,end);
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
    label(data.duration>=3600000 ? stamp.slice(0,5) + (data.duration<86400000 ? stamp.slice(5,8)+'时':'') :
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
  bars.forEach(([t,o,hi,lo,c,volume],i)=>{
    const color = c>=o ? palette.green : palette.red;
    const center = Math.round(x(i))+.5;
    segment(center,y(hi),center,y(lo),color);
    ctx.fillStyle = color;
    ctx.fillRect(center-width/2,Math.min(y(o),y(c)),width,Math.max(1,Math.abs(y(o)-y(c))));
    const height = volume/vol*(bottom-axis-12);
    ctx.fillStyle = color+'66';
    ctx.fillRect(center-width/2,bottom-height,width,height);
    if (data.position && data.position.opened>=t && data.position.opened<t+data.duration) {
      const py = y(data.position.entry);
      ctx.fillStyle = palette.blue;
      ctx.beginPath();
      ctx.arc(center,py,5,0,2*Math.PI);
      ctx.fill();
      const dir = data.position.size>0 ? 1 : -1;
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

async function refresh() {
  if (busy) return;
  const requested = period;
  busy = true;
  $('#refresh').disabled = true;
  try {
    const res = await fetch('/api/'+requested,{signal:AbortSignal.timeout(25000)});
    if(!res.ok) throw Error();
    const updated = await res.json();
    if (period !== requested) return;
    const changed = data?.bar !== period;
    data = updated;
    if (changed) reset();
    render();
    $('#warning').hidden = $('#loading').hidden = true;
    text('#status','行情在线');
    $('#status').className = 'green';
  } catch {
    $('#warning').hidden = false;
    text('#warning',data ? '刷新失败，当前显示上次成功快照，请核对更新时间。' : '暂时无法取得模拟账户数据，正在自动重试。');
    $('#status').className = 'red';
    text('#status','连接异常');
    $('#loading').hidden = true;
    if(data && period===requested) select(data.bar);
  } finally {
    $('#refresh').disabled = false;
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
$('#refresh').onclick = refresh;
refresh();
setInterval(refresh,15000);
