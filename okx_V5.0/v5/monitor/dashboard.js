/* 离线回放界面。只操作已核验 HTML 与数值序列，不读取其他文件。 */
(() => {
  "use strict";
  const all = (selector, root = document) => Array.from(root.querySelectorAll(selector));
  const one = (selector, root = document) => root.querySelector(selector);
  const tabs = all('[role="tab"]');
  const panels = all('[role="tabpanel"]');

  function activateTab(name, focusTab = false) {
    const active = tabs.find(tab => tab.dataset.go === name);
    if (!active) return;
    tabs.forEach(tab => {
      tab.setAttribute("aria-selected", String(tab === active));
      tab.tabIndex = tab === active ? 0 : -1;
    });
    panels.forEach(panel => { panel.hidden = panel.id !== name; });
    if (focusTab) active.focus({preventScroll:true});
    active.scrollIntoView({inline:"nearest", block:"nearest"});
    window.scrollTo(0, 0);
    if (name === "overview") drawChart();
  }

  tabs.forEach((tab, index) => tab.addEventListener("keydown", event => {
    const count = tabs.length;
    const choice = {
      ArrowLeft:(index - 1 + count) % count,
      ArrowRight:(index + 1) % count,
      Home:0,
      End:count - 1
    }[event.key];
    if (typeof choice !== "number") return;
    event.preventDefault();
    activateTab(tabs[choice].dataset.go, true);
  }));

  all("[data-go]").forEach(button => button.addEventListener("click", () => {
    activateTab(button.dataset.go, button.getAttribute("role") !== "tab");
  }));

  const filters = new Map();
  all(".filterable").forEach(section => {
    const selectors = all("[data-filter]", section);
    const search = one('input[type="search"]', section);
    const output = one("output", section);
    const rows = all(".filter-row", section);
    const empty = one(".filtered-empty", section);
    // 仅索引现有脱敏文本。用户输入从不参与选择器、HTML 解析或正则表达式。
    let index = null;
    function update() {
      const query = search ? search.value.trim().toLowerCase() : "";
      if (query && !index) index = rows.map(row => row.textContent.toLowerCase());
      let count = 0;
      rows.forEach((row, i) => {
        const match = selectors.every(select =>
          !select.value || row.dataset[select.dataset.filter] === select.value);
        row.hidden = !match || (!!query && !index[i].includes(query));
        if (!row.hidden) count++;
      });
      empty.hidden = count !== 0;
      output.textContent = count + " / " + rows.length + " 条";
    }
    function reset(decision = "") {
      selectors.forEach(select => {
        select.value = select.dataset.filter === "decisionId" ? decision : "";
      });
      if (search) search.value = "";
      update();
    }
    selectors.forEach(select => select.addEventListener("change", update));
    if (search) search.addEventListener("input", update);
    one(".reset", section).addEventListener("click", () => reset());
    filters.set(section.closest('[role="tabpanel"]').id, reset);
    update();
  });

  function followDecision(name, id) {
    if (!filters.has(name)) return;
    filters.get(name)(id);
    activateTab(name, true);
    if (name === "decisions") {
      const row = all(".decision-item").find(item => item.dataset.decisionId === id);
      if (row && !row.hidden) {
        row.open = true;
        one("summary", row).focus({preventScroll:true});
      }
    }
  }
  all("[data-decision]").forEach(button => button.addEventListener("click", () => {
    followDecision("decisions", button.dataset.decision);
  }));
  all("[data-events-for]").forEach(button => button.addEventListener("click", () => {
    followDecision("events", button.dataset.eventsFor);
  }));

  const plots = JSON.parse(one("#plot-data").textContent);
  const svg = one("#chart");
  const host = one("#chart-host");
  const info = one("#chart-info");
  const caption = one("#chart-caption");
  const buttons = all("[data-chart]");
  const standard = ["#70e3c4", "#ff948f", "#88b7ff"];
  let palette = standard;
  const namespace = "http://www.w3.org/2000/svg";
  let current = 0;
  let selected = null;
  let plot = null;
  function shape(parent, tag, attrs, text) {
    const node = document.createElementNS(namespace, tag);
    Object.entries(attrs).forEach(([key,value]) => node.setAttribute(key, String(value)));
    if (text !== undefined) node.textContent = text;
    parent.appendChild(node);
    return node;
  }
  function add(parent, tag, className, text) {
    const node = document.createElement(tag);
    node.className = className;
    if (text !== undefined) node.textContent = text;
    parent.appendChild(node);
    return node;
  }
  function amount(value) {
    if (value === null || value === undefined || value === "") return null;
    const number = Number(value);
    return Number.isFinite(number) ? number : null;
  }
  function clock(value, showDay = false, showMs = false) {
    const date = new Date(value);
    if (!Number.isFinite(date.getTime())) return "—";
    const iso = date.toISOString();
    const end = showMs && date.getUTCMilliseconds() ? 23 : 19;
    return iso.slice(showDay ? 5 : 11, end).replace("T", " ");
  }
  function format(value, digits = 2, trim = false) {
    if (value === null) return "—";
    if (Math.abs(value) >= 1e10 || (value !== 0 && Math.abs(value) < 1e-8)) {
      return value.toExponential(3);
    }
    return value.toLocaleString("en-US", {
      minimumFractionDigits:trim ? 2 : digits,
      maximumFractionDigits:digits
    });
  }
  function highlight(index) {
    if (!plot) return;
    const {data, x, y, top, bottom, cursor} = plot;
    const point = data.points[index];
    if (!point) return;
    selected = index;
    cursor.replaceChildren();
    info.replaceChildren();
    const px = x(index);
    shape(cursor, "line", {x1:px, y1:top, x2:px, y2:bottom, class:"pointer"});
    data.labels.forEach((label, series) => {
      const value = amount(point.values[series]);
      const chip = add(info, "span", data.pending ? "tentative" : "");
      add(chip, "i", "key k" + series);
      chip.appendChild(document.createTextNode(label));
      add(chip, "strong", "", format(value, 8, true));
      if (value === null) return;
      shape(cursor, "circle", {cx:px, cy:y(value), r:6.5, fill:palette[series], opacity:.18});
      shape(cursor, "circle", {cx:px, cy:y(value), r:4, fill:palette[series], stroke:"#121b27", "stroke-width":1.5});
    });
    const name = point.name ? point.name + " · " : "";
    const stamp = name + clock(point.at, true, true) + " UTC";
    add(info, "time", "", stamp);
    svg.setAttribute("aria-label", data.name + "，" + info.textContent + "。按左右键查看相邻记录");
    caption.textContent = data.source + " · 第 " + (index + 1) + " / " + data.points.length + " 条 · 按记录顺序";
  }

  function drawSeries(data, series, x, y, bottom) {
    const color = palette[series];
    let run = [];
    function finish() {
      if (!run.length) return;
      const line = run.map((p,i) => (i ? "L" : "M") + p[0] + " " + p[1]).join(" ");
      if (data.labels.length === 1 && run.length > 1) {
        const start = run[0][0];
        const end = run[run.length - 1][0];
        shape(svg, "path", {d:line + " L" + end + " " + bottom + " L" + start + " " + bottom + " Z", fill:"url(#area-fill)"});
      }
      shape(svg, "path", {d:line, fill:"none", stroke:color, "stroke-width":2.2, "stroke-linejoin":"round", "stroke-linecap":"round"});
      if (run.length < 36) run.forEach(([cx, cy]) =>
        shape(svg, "circle", {cx, cy, r:3.3, stroke:color, "stroke-width":1.7, fill:"#121b27"}));
      run = [];
    }
    data.points.forEach((point,i) => {
      const value = amount(point.values[series]);
      // 缺失的盘口绝不补零，也不让折线跨过缺口。
      if (value === null) finish();
      else run.push([x(i), y(value)]);
    });
    finish();
  }

  function drawChart() {
    const width = host.clientWidth;
    const height = host.clientHeight;
    if (!width || !height) return;
    svg.setAttribute("viewBox", "0 0 " + width + " " + height);
    svg.setAttribute("tabindex", "0");
    svg.replaceChildren();
    info.replaceChildren();
    plot = null;
    const data = plots[current];
    palette = data.pending ? ["#f5c175"] : standard;
    const count = data.points.length;
    let low = Infinity, high = -Infinity;
    data.points.forEach(point => point.values.forEach(raw => {
      const value = amount(raw);
      if (value === null) return;
      low = Math.min(low, value);
      high = Math.max(high, value);
    }));
    if (low > high) {
      shape(svg, "text", {x:width/2, y:height/2, class:"chart-empty", "text-anchor":"middle"}, "暂无可核验数据");
      svg.setAttribute("aria-label", data.name + "暂无可核验数据");
      caption.textContent = "缺失值未填补";
      return;
    }
    const spread = high - low;
    const pad = spread ? spread * .15 : Math.max(Math.abs(high) * .0001, .02);
    low -= pad;
    high += pad;
    const ticks = 4;
    const step = (high - low) / ticks;
    const digits = Math.min(8, Math.max(2, Math.ceil(-Math.log10(step))));
    const labels = Array.from({length:ticks+1}, (_,i) => format(high - step*i, digits));
    const left = Math.min(width * .37, 19 + Math.max(...labels.map(value => value.length)) * 7.4);
    const right = width - 12;
    const top = 15;
    const bottom = height - 33;
    const x = i => count === 1 ? (left + right) / 2 : left + (right-left)*i/(count-1);
    const y = v => bottom - (bottom-top)*(v-low)/(high-low);
    const defs = shape(svg,"defs",{});
    const fill = shape(defs,"linearGradient",{id:"area-fill", x1:0, x2:0, y1:0, y2:1});
    shape(fill,"stop",{offset:"0%", "stop-color":palette[0], "stop-opacity":.25});
    shape(fill,"stop",{offset:"100%", "stop-color":palette[0], "stop-opacity":.012});
    labels.forEach((label,i) => {
      const py = top + i*(bottom-top)/ticks;
      shape(svg,"line",{x1:left, y1:py, x2:right, y2:py, class:"axis"});
      shape(svg,"text",{x:left-12, y:py+4, "text-anchor":"end"},label);
    });
    const acrossDays = clock(data.points[0].at,true).slice(0,5) !== clock(data.points[count-1].at,true).slice(0,5);
    const steps = Math.min(count, 6, Math.max(2, Math.floor((right-left) / (acrossDays ? 125 : 86))));
    for (let i = 0; i < steps; i++) {
      const index = steps === 1 ? 0 : Math.round(i*(count-1)/(steps-1));
      const anchor = steps === 1 ? "middle" : i === 0 ? "start" : i === steps-1 ? "end" : "middle";
      shape(svg,"text",{x:x(index), y:height-7, "text-anchor":anchor},clock(data.points[index].at, acrossDays));
    }
    data.labels.forEach((_, series) => drawSeries(data,series,x,y,bottom));
    plot = {data, x, y, top, bottom, left, right, cursor:shape(svg,"g",{"pointer-events":"none"})};
    highlight(selected === null ? count-1 : Math.min(selected,count-1));
  }

  svg.addEventListener("pointermove", event => {
    if (!plot) return;
    const {left, right, data} = plot;
    const offset = event.clientX - svg.getBoundingClientRect().left;
    const ratio = Math.min(1, Math.max(0, (offset-left)/(right-left)));
    const index = Math.round(ratio*(data.points.length-1));
    if (index !== selected) highlight(index);
  });
  svg.addEventListener("keydown", event => {
    if (!plot) return;
    const last = plot.data.points.length-1;
    const next = {ArrowLeft:selected-1, ArrowRight:selected+1, Home:0, End:last}[event.key];
    if (typeof next !== "number") return;
    event.preventDefault();
    highlight(Math.max(0,Math.min(last,next)));
  });
  buttons.forEach((button,i) => button.addEventListener("click", () => {
    current = i;
    selected = null;
    buttons.forEach(tab => tab.setAttribute("aria-pressed", String(tab === button)));
    drawChart();
  }));
  if ("ResizeObserver" in window) new ResizeObserver(drawChart).observe(host);
  else window.addEventListener("resize",drawChart);
  drawChart();
})();
