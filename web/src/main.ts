import * as echarts from 'echarts/core';
import { LineChart } from 'echarts/charts';
import { GridComponent, TooltipComponent, DataZoomComponent, AriaComponent } from 'echarts/components';
import { CanvasRenderer } from 'echarts/renderers';
import type { Instrument, Index, Point, Row } from './types';
import './style.css';

echarts.use([LineChart, GridComponent, TooltipComponent, DataZoomComponent, AriaComponent, CanvasRenderer]);

const $ = <T extends HTMLElement = HTMLElement>(id: string) => document.getElementById(id) as T;
const qualityLabels: Record<string,string> = {
  low_units: '발행좌수 확인 필요', provider_conflict: '공급처 불일치', timing_mismatch: '분할 반영 확인 필요',
  identity_conflict: '종목 식별 확인 필요', split_consistent: '분할 변동 관찰', insufficient_evidence: '변동 검토 필요', corrected: '정정됨'
};
const matchesReview = (row: Row, mode: string) => {
  switch (mode) {
    case '': return true;
    case 'review': return Boolean(row.history_close || row.provider_factor || (row.quality && !['corrected', 'split_consistent'].includes(row.quality)));
    case 'price': return row.history_close !== undefined;
    case 'two': return Number(row.provider_factor) >= 2;
    case 'ten': return Number(row.provider_factor) >= 10;
    default: return row.quality === mode;
  }
};
const escape = (value: unknown) => String(value).replace(/[&<>"']/g, c => ({
  '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
}[c]!));
const number = new Intl.NumberFormat('ko-KR');
const usd = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD', maximumFractionDigits: 2 });
const cap = (value: number) => value >= 1e12 ? `$${(value / 1e12).toFixed(2)}조` : `$${(value / 1e8).toFixed(1)}억`;
const comparisonCounts = [10, 20, 30, 40, 50];
const maxComparisons = comparisonCounts.at(-1)!;
const palette = ['#82ecc3', '#8db9ff', '#ddb0ff', '#f6c67e', '#ed9fab', '#83dbea', '#bed989', '#adadff', '#f4a87a', '#76cab5',
  '#f0e68c', '#63a9ef', '#f18fd1', '#a7d9bc', '#c4c9f1', '#e2ae87', '#9ce4f2', '#d9dcad', '#c599dd', '#ffb8bb'];
const lineTypes = ['solid', 'dashed', 'dotted'] as const;
const styleSlots = new Map<string, number>();
const color = (id: string) => palette[(styleSlots.get(id) ?? Array.from(id).reduce((n, c) => (n * 31 + c.charCodeAt(0)) >>> 0, 0)) % palette.length];
const lineType = (id: string) => lineTypes[Math.floor((styleSlots.get(id) ?? 0) / palette.length)];
const instrumentLabel = (item: Instrument) => `${item.name} (${item.tickers.at(-1)})`;

$('app').innerHTML = `
  <header class="header shell">
    <a class="brand" href="./" aria-label="MarketCap 홈"><span class="brand-icon" aria-hidden="true"><i></i><i></i><i></i></span>MarketCap<span class="brand-dot">.</span></a>
    <span class="header-tag">US EQUITY OBSERVATORY</span>
    <div class="schedule"><span class="pulse"></span> 화–토 09:00 KST 갱신 예약</div>
  </header>
  <main class="shell">
    <div id="notice" class="notice" role="status" hidden></div>
    <details id="held-omissions" hidden><summary></summary><p></p></details>
    <details id="omissions" hidden><summary></summary><p></p></details>
    <section class="hero">
      <div><div class="eyebrow">매일 기록하는 시장의 순서</div><h1>종목의 가치,<br class="mobile-break"> 순위의 변화.</h1><p class="hero-copy">미국 본장 종가로 살펴보는 종목 시가총액과 일별 순위 기록</p></div>
      <div class="asof"><span class="label">미국 기준 거래일</span><strong id="asof-date">—</strong><span id="updated-at">데이터를 불러오는 중입니다</span></div>
    </section>
    <div id="session-switch" role="group" aria-label="순위 기준 선택" hidden>
      <button id="confirmed" type="button" aria-pressed="false">최근 확정 순위</button>
      <button id="intraday" type="button" aria-pressed="false">장중 잠정 순위</button>
    </div>
    <section class="stats" aria-label="시장 요약">
      <div><span class="label">기록된 종목</span><strong id="stat-companies">—</strong><small>티커별 독립 순위</small></div>
      <div><span class="label">대상 종목 시가총액 합계</span><strong id="stat-cap">—</strong><small id="price-basis">USD · 본장 종가 기준</small></div>
      <div><span class="label">순위 기록 거래일</span><strong id="stat-days">—</strong><small id="history-range">일별 기록을 준비하고 있습니다</small></div>
    </section>
    <section class="panel chart-panel" aria-labelledby="chart-heading">
      <div class="section-top"><div><div class="eyebrow">RANK HISTORY</div><h2 id="chart-heading">순위의 흐름</h2><p class="muted">위로 갈수록 높은 순위입니다. 종목을 선택해 흐름을 비교하세요.</p></div>
        <div class="controls"><label>비교 종목<select id="top" disabled>${comparisonCounts.map(count => `<option value="${count}">상위 ${count}개</option>`).join('')}</select></label><label>조회 기간<select id="period" disabled><option value="1">1개월</option><option value="3" selected>3개월</option><option value="12">1년</option><option value="all">전체</option></select></label></div></div>
      <div id="selected" class="chips" aria-label="비교 중인 종목"></div>
      <p class="chart-hint">종목 이름에 마우스를 올리거나 키보드로 초점을 맞추면 해당 선이 강조됩니다.</p>
      <p id="recalc-hint" class="chart-hint" hidden></p>
      <p id="gap-hint" class="chart-hint" hidden></p>
      <div id="chart" aria-describedby="gap-hint recalc-hint" role="img" aria-label="종목별 거래일 순위 변화 그래프"></div>
      <div id="chart-empty" class="chart-empty">첫 거래일 데이터가 준비되면 순위 변화가 표시됩니다.</div>
      <div class="chart-foot"><span id="chart-count">종목별 이력을 누적합니다</span><span>순위 · 낮은 숫자가 상위</span></div>
    </section>
    <section class="panel table-panel" aria-labelledby="table-heading">
      <div class="section-top"><div><div class="eyebrow">DAILY RANKING</div><h2 id="table-heading">시가총액 순위</h2></div><div class="table-tools"><label class="search-label"><span class="sr-only">종목명 또는 티커 검색</span><input id="search" type="search" placeholder="종목명 또는 티커 검색" disabled /></label><label><span class="sr-only">거래일 선택</span><select id="date" disabled><option>거래일 선택</option></select></label><a id="download" class="download" hidden>최신 종가 CSV ↗</a></div></div>
      <div id="review-panel" hidden>
        <label>검토 항목 <select id="review-filter" aria-label="검토 항목"></select></label>
        <span id="review-note"></span>
      </div>
      <div class="table-scroll"><table><thead><tr><th scope="col">순위</th><th scope="col">종목 / 티커</th><th id="price-heading" scope="col" class="numeric">본장 종가</th><th scope="col" class="numeric">시가총액</th><th scope="col" class="numeric">순위 변동</th><th scope="col"><span class="sr-only">그래프 비교</span></th></tr></thead><tbody id="rows"><tr><td colspan="6" class="empty-cell">데이터를 불러오는 중입니다.</td></tr></tbody></table></div>
      <div class="table-foot"><span id="table-count">—</span><button id="more" hidden>더 보기</button><span>변동은 직전 미국 거래일 대비</span></div>
    </section>
    <p id="close-history" hidden><span id="close-history-summary"></span> <a id="close-history-download" class="download">전체 종목 종가 이력 CSV ↗</a></p>
    <details class="method"><summary>데이터와 순위 산정 기준</summary><p id="method-text">종목별 시가총액을 비교하며, 같은 회사의 주식 클래스도 티커별로 따로 기록합니다.</p><p>각 티커의 가격 × 해당 티커의 발행 주식수(ADR·ETF는 예탁증권·상장좌수)로 계산합니다. 회사 전체 환산 시총이나 펀드 전체 순자산을 대신 사용하지 않습니다. 같은 회사라도 티커를 합치지 않습니다. 공개 데이터의 확인 가능한 종목 범위에 따른 순위이며, 순위는 반올림 표시 전 값으로 계산합니다.</p><p>휴장일에는 마지막 거래일을 유지합니다. 데이터가 없는 거래일은 선을 연결하지 않습니다. 과거 종가는 별도 CSV로 제공하며, 당시 발행수가 확인되지 않는 시가총액·순위는 복원하지 않습니다. 예약 실행이 지연될 수 있으며, 갱신 시각은 실제 수집 완료 시각입니다.</p></details>
  </main>
  <footer class="shell footer"><span>MarketCap. <span class="muted">매일의 시장을 기록합니다.</span></span><span id="source">REGULAR SESSION CLOSE · USD</span></footer>
`;

let index: Index;
let rows: Row[] = [];
let selected = new Set<string>();
let pageSize = 50;
let displayedDate = '';
let baseNotice = '';
let dayNotice = '';
let dayRequest = 0;
let chartRequest = 0;
const history = new Map<string, Record<string, Point>>();
const chart = echarts.init($('chart'), undefined, { renderer: 'canvas' });
new ResizeObserver(() => chart.resize()).observe($('chart'));

async function json<T>(path: string): Promise<T> {
  const response = await fetch(`./data/${path}`, { cache: 'no-cache' });
  if (!response.ok) throw new Error(`Data request failed (${response.status})`);
  return await response.json() as T;
}

function notice(message: string) {
  const fullMessage = [baseNotice, dayNotice, message].filter(Boolean).join(' ');
  $('notice').textContent = fullMessage;
  $('notice').hidden = !fullMessage;
}

function change(row: Row): string {
  if (row.change_state === 'returning') return '<span class="delta">재등장</span>';
  if (row.change_state === 'new') return '<span class="delta new">NEW</span>';
  if (row.rank_change === null) return '<span class="delta flat" title="직전 거래일 비교 데이터 없음">—</span>';
  if (row.rank_change === 0) return '<span class="delta flat">–</span>';
  return `<span class="delta ${row.rank_change > 0 ? 'up' : 'down'}">${row.rank_change > 0 ? '↑' : '↓'} ${Math.abs(row.rank_change)}</span>`;
}

function renderTable() {
  // Keep a selected ticker's style stable, with a unique color/pattern pair for every selection.
  for (const id of styleSlots.keys()) if (!selected.has(id)) styleSlots.delete(id);
  const used = new Set(styleSlots.values());
  for (const id of selected) {
    if (styleSlots.has(id)) continue;
    let slot = 0;
    while (used.has(slot)) slot++;
    styleSlots.set(id, slot);
    used.add(slot);
  }
  const query = $<HTMLInputElement>('search').value.trim().toLocaleLowerCase();
  const choice = $<HTMLSelectElement>('review-filter').value;
  const filtered = rows.filter(r => matchesReview(r, choice) && `${r.company_name} ${r.prices.map(p => p.ticker).join(' ')}`.toLocaleLowerCase().includes(query));
  $('rows').innerHTML = filtered.slice(0, pageSize).map(r => `
    <tr class="${selected.has(r.instrument_id) ? 'is-selected' : ''}">
      <td class="rank">${r.rank.toString().padStart(2, '0')}</td>
      <td><div class="company-cell"><span class="avatar" style="--company-color:${color(r.instrument_id)}">${escape(r.company_name.slice(0, 1))}</span><span><strong>${escape(r.company_name)}</strong>${r.quality ? '<span class="quality-flag">' + escape(qualityLabels[r.quality] ?? '검토 필요') + (r.provider_factor ? ' · 공급처 차이 ' + Number(r.provider_factor).toLocaleString('ko-KR', {maximumFractionDigits: 2}) + '배' : '') + '</span>' : ''}${r.history_close ? '<span class="quality-flag">종가 이력 차이 · CSV $' + escape(r.history_close) + '</span>' : ''}<span class="tickers">${escape(r.ticker)} · ${r.security_type === 'CS' ? '보통주' : escape(r.security_type)}</span></span></div></td>
      <td class="numeric prices">${r.prices.map(p => `<div>${r.prices.length > 1 ? `<small>${escape(p.ticker)}</small> ` : ''}${usd.format(p.close)}${p.carried ? ` <small>${p.carried === 'quote' ? '이전 시세' : '이전 발행수'}</small>` : ''}${p.quoted_at ? ` <small>${escape(new Date(p.quoted_at).toLocaleTimeString('ko-KR', { timeZone: 'America/New_York', hour12: false }))} ET</small>` : ''}${p.quote_date && p.quote_date !== displayedDate ? ` <small>(${escape(p.quote_date)} 최종 체결)</small>` : ''}</div>`).join('')}</td>
      <td class="numeric market-cap" title="${usd.format(r.market_cap_usd)} · 발행수 ${number.format(Number(r.shares_outstanding))} · ${escape(r.shares_source)}">${cap(r.market_cap_usd)}</td><td class="numeric">${change(r)}</td>
      <td><button class="compare ${selected.has(r.instrument_id) ? 'active' : ''}" data-company="${escape(r.instrument_id)}" aria-label="${escape(r.company_name)} (${escape(r.ticker)}) 비교" aria-pressed="${selected.has(r.instrument_id)}">${selected.has(r.instrument_id) ? '✓' : '+'}</button></td>
    </tr>`).join('') || '<tr><td colspan="6" class="empty-cell">검색 결과가 없습니다.</td></tr>';
  $('table-count').textContent = `${number.format(filtered.length)}개 종목 중 ${Math.min(pageSize, filtered.length)}개 표시`;
  $('more').hidden = pageSize >= filtered.length;
}

function renderChips() {
  $('selected').innerHTML = [...selected].map(id => {
    const company = index.instruments.find(c => c.id === id)!;
    return `<button class="chip" data-company="${escape(id)}" style="--company-color:${color(id)};--line-type:${lineType(id)}" title="${escape(instrumentLabel(company))}" aria-label="${escape(instrumentLabel(company))} 비교 해제"><i aria-hidden="true"></i><span class="chip-label">${escape(instrumentLabel(company))}</span><span aria-hidden="true">×</span></button>`;
  }).join('');
}

async function renderChart() {
  const request = ++chartRequest;
  renderChips();
  const companies = [...selected].map(id => index.instruments.find(c => c.id === id)!);
  try {
    await Promise.all(companies.map(async c => {
      if (!history.has(c.id)) history.set(c.id, await json<Record<string, Point>>(`instruments/${c.history_file}`));
    }));
    if (request !== chartRequest) return;
    const end = displayedDate;
    const period = $<HTMLSelectElement>('period').value;
    const start = new Date(`${end}T12:00:00Z`);
    if (period !== 'all') start.setUTCMonth(start.getUTCMonth() - Number(period));
    const lower = period === 'all' ? '' : start.toISOString().slice(0, 10);
    const dates = index.axis_dates.filter(d => d <= end && d >= lower);
    const recalculated = index.recalculated ?? {};
    const ranked = new Set([...(index.closed_dates ?? index.dates), ...Object.keys(recalculated)]);
    const count = dates.filter(day => recalculated[day]).length;
    $('recalc-hint').hidden = !count || !companies.length;
    $('recalc-hint').textContent = `◆ 재계산 ${count}거래일 · 당일 종가에 직전 확정 발행주식 수·ETF 좌수를 곱해 순위를 계산했습니다.`;
    // Only bridge market-wide gaps bounded by two confirmed sessions in view.
    const gaps: [string, string][] = [];
    let previous = -1;
    dates.forEach((day, i) => {
      if (!ranked.has(day)) return;
      if (previous >= 0 && i > previous + 1) gaps.push([dates[previous], day]);
      previous = i;
    });
    const bridges = companies.flatMap(c => {
      const points = history.get(c.id)!;
      const data = gaps.flatMap(([from, to]) => {
        if (!points[from] || !points[to]) return [];
        // A null separator keeps unrelated gaps and missing listings disconnected.
        return [[from, points[from].rank], [to, points[to].rank], [to, null]];
      });
      return data.length ? [{
        id: 'gap:' + c.id, type: 'line', data, showSymbol: false, silent: true,
        tooltip: { show: false, trigger: 'none' }, connectNulls: false, animation: false,
        lineStyle: { color: color(c.id), width: 2, type: [4, 3], opacity: 0.72 },
        emphasis: { lineStyle: { width: 4, opacity: 1 } },
      }] : [];
    });
    $('gap-hint').hidden = !bridges.length;
    $('gap-hint').textContent = '옅은 점선은 순위 미확정 기간의 앞뒤 확정 순위를 연결합니다. 해당 기간의 실제 순위는 알 수 없습니다.';
    $('chart-empty').hidden = companies.length > 0 && dates.length > 0;
    $('chart-empty').textContent = dates.length ? '순위표의 + 버튼으로 비교할 종목을 선택하세요.' : index.price_dates?.length ? `종가 ${index.price_dates.length}거래일은 CSV로 제공됩니다. 당시 발행수가 확인되는 시가총액·순위부터 그래프에 기록합니다.` : '장중·잠정 순위는 이력에서 제외됩니다. 첫 장 마감 후 종가 기록을 시작합니다.';
    $('chart-count').textContent = `${companies.length}개 종목 · ${dates.length}개 거래일`;
    $('chart').style.setProperty('--comparison-height', companies.length > 20 && dates.length ? `${80 + companies.length * 12}px` : '');
    chart.resize();
    const fontFamily = getComputedStyle($('chart')).fontFamily;
    chart.setOption({
      animation: companies.length <= 20 && !matchMedia('(prefers-reduced-motion: reduce)').matches,
      animationDuration: 250, animationDurationUpdate: 250, backgroundColor: 'transparent',
      textStyle: { fontFamily },
      aria: { enabled: true, label: { description: '미국 거래일별 종목 시가총액 순위. 1위가 가장 위에 표시됩니다.' } },
      grid: { top: 22, left: 12, right: 20, bottom: 58, containLabel: true },
      tooltip: { trigger: 'axis', backgroundColor: '#182231', borderColor: '#344153', textStyle: { color: '#e7edf5', fontFamily },
        confine: true, enterable: true, hideDelay: 350, className: 'rank-tooltip', formatter: (params: unknown) => {
          const entries = params as { axisValue: string; seriesId: string; color: string }[];
          if (!entries.length) return '';
          const day = entries[0].axisValue;
          if (!ranked.has(day)) return `<strong>${escape(day)} · 순위 미확정</strong>`;
          const basis = recalculated[day];
          const sorted = [...entries].sort((a, b) => (history.get(a.seriesId)?.[day]?.rank ?? Infinity) - (history.get(b.seriesId)?.[day]?.rank ?? Infinity));
          return `<strong>${escape(day)} · ${basis ? '재계산' : '미국 거래일'}</strong>${basis ? '<div>발행 수 기준일 ' + escape(basis) + '</div>' : ''}<div class="tooltip-list" tabindex="0" role="region" aria-label="거래일별 종목 순위 상세">` + sorted.map(entry => {
            const point = history.get(entry.seriesId)?.[day];
            const company = index.instruments.find(c => c.id === entry.seriesId);
            return point && company ? `<div class="chart-tooltip"><div class="tooltip-heading"><i style="--company-color:${color(entry.seriesId)};--line-type:${lineType(entry.seriesId)}" aria-hidden="true"></i><span>${escape(instrumentLabel(company))}</span><b>${point.rank}위</b></div><small>${cap(point.market_cap_usd)} · ${point.prices.map(p => `${escape(p.ticker)} ${usd.format(p.close)}`).join(' / ')}</small></div>` : '';
          }).join('') + '</div>';
        } },
      xAxis: { type: 'category', data: dates, boundaryGap: false, axisLine: { lineStyle: { color: '#2b3543' } },
        axisTick: { show: false }, axisLabel: { color: '#8998aa', formatter: (d: string) => d.slice(5).replace('-', '.') } },
      yAxis: { type: 'value', inverse: true, min: 1, minInterval: 1, splitNumber: companies.length > 20 ? 10 : 5,
        axisLabel: { color: '#8998aa', formatter: '{value}위' }, splitLine: { lineStyle: { color: '#202c3b', type: 'dashed' } } },
      dataZoom: [{ type: 'inside', filterMode: 'none' }, { type: 'slider', height: 14, bottom: 8, borderColor: 'transparent',
        backgroundColor: '#111c29', fillerColor: '#82ecc319', handleStyle: { color: '#6b9c8d' }, textStyle: { color: '#8998aa' } }],
      series: [...companies.map(c => ({ id: c.id, name: instrumentLabel(c), type: 'line', smooth: false, connectNulls: false,
        showSymbol: dates.length === 1 || count > 0, showAllSymbol: true, symbolSize: 5, lineStyle: { width: companies.length > 20 ? 1.6 : 2.2, type: lineType(c.id) }, itemStyle: { color: color(c.id) },
        emphasis: { focus: 'series', lineStyle: { width: 4 } },
        data: dates.map(d => {
          const point = history.get(c.id)?.[d];
          if (!ranked.has(d) || !point || point.shares_as_of !== recalculated[d]) return null;
          if (recalculated[d]) return { value: point.rank, symbol: 'diamond', symbolSize: 7 };
          return count && dates.length > 1 ? { value: point.rank, symbol: 'none' } : point.rank;
        }) })), ...bridges],
    }, true);
  } catch {
    if (request === chartRequest) notice('일부 종목의 순위 이력을 불러오지 못했습니다. 잠시 후 다시 시도해 주세요.');
  }
}

const reasonNames: Record<string, string> = {
  missing_prior_units: '직전 확정 발행 수 없음', missing_close: '당일 종가 없음',
  price_conflict: '종가 불일치', wrong_date: '거래일 불일치', late_quote: '마감 시각 초과', invalid_shares: '발행주식 수 오류',
  instrument_type_mismatch: '상품 유형 불일치', exchange_mismatch: '거래소 불일치',
  identity_conflict: '종목 식별 불일치', missing_name: '종목명 누락', unquoted: '시세 미수신', left_directory: '대상 명부에서 제외', other: '기타 검증 실패',
};

function showOmissions(id: string, label: string, omissions: Record<string, string>) {
  const groups = new Map<string, string[]>();
  for (const [ticker, reason] of Object.entries(omissions)) {
    if (!groups.has(reason)) groups.set(reason, []);
    groups.get(reason)!.push(ticker);
  }
  const details = $<HTMLDetailsElement>(id);
  details.hidden = !groups.size;
  details.open = false;
  details.querySelector('summary')!.textContent = label + ' ' + number.format(Object.keys(omissions).length) + '개 · 사유 보기';
  details.querySelector('p')!.textContent = [...groups].map(([reason, ts]) =>
    (reasonNames[reason] ?? reason) + ' (' + ts.length + '개) · ' + ts.join(', ')).join('\n');
}

async function loadDay(resetSelection = false) {
  const request = ++dayRequest;
  try {
    const day = $<HTMLSelectElement>('date').value;
    const result = await json<{ shares_as_of?: string; comparison_day?: string | null; rows: Row[]; omissions?: Record<string, string>; coverage?: Partial<Index['coverage']> }>(`days/${day}.json`);
    if (request !== dayRequest) return;
    const basis = index.recalculated?.[day];
    if (basis !== result.shares_as_of) throw new Error('Mismatched share basis');
    rows = result.rows;
    displayedDate = day;
    showOmissions('omissions', day + ' 순위 제외', result.omissions ?? {});
    const provisional = day === index.provisional_date;
    $('intraday').setAttribute('aria-pressed', String(provisional));
    $('confirmed').setAttribute('aria-pressed', String(day === index.closed_dates?.at(-1)));
    if (index.confirmed_file && index.provisional_date) {
      const link = $<HTMLAnchorElement>('download');
      link.hidden = !provisional && day !== index.closed_dates?.at(-1);
      link.download = provisional ? 'latest-rankings.csv' : 'confirmed-rankings.csv';
      link.href = './data/' + link.download;
      link.textContent = provisional ? '장중·잠정 순위 CSV ↗' : '확정 순위 CSV ↗';
      const stamp = provisional ? index.provisional_at : index.status.last_success_at;
      $('updated-at').textContent = stamp ? new Date(stamp).toLocaleString('ko-KR', { timeZone: 'Asia/Seoul' }) + ' KST 수집' : '';
    }
    const coverage = result.coverage ?? (day === index.dates.at(-1) ? index.coverage : undefined);
    const dayMessages = [];
    if (basis) dayMessages.push(`${day} 종가와 ${basis} 확정 발행 수로 ${number.format(rows.length)}종목을 재계산했습니다. 이후 수량 변동은 반영되지 않습니다.`);
    const flagged = rows.filter(r => matchesReview(r, 'review')).length;
    const filter = $<HTMLSelectElement>('review-filter');
    const categories = { '': '전체', review: '검토 필요', price: '종가 이력 차이', two: '공급처 차이 2배 이상', ten: '공급처 차이 10배 이상', ...qualityLabels };
    filter.replaceChildren();
    for (const [key, label] of Object.entries(categories)) {
      const count = rows.filter(r => matchesReview(r,key)).length;
      if (count) filter.add(new Option(label + ' (' + number.format(count) + ')', key));
    }
    filter.value = '';
    $('review-panel').hidden = filter.length < 2;
    $('review-note').textContent = rows.some(r => r.provider_factor)
      ? '같은 수집 자료에서 Yahoo와 TradingView의 발행 수를 비교했습니다. 수량 단위나 반영 시점에 따라 차이가 날 수 있습니다.'
      : '표시는 선택한 거래일의 기록을 기준으로 합니다.';
    if (flagged) dayMessages.push('검토 표시 ' + number.format(flagged) + '개 · 급변이나 자료 불일치가 감지됐으며 오류 여부는 미확정입니다.');
    const differentCloses = rows.filter(r => r.history_close).length;
    if (differentCloses) dayMessages.push('순위 산정에 쓴 종가와 별도 종가 CSV 값이 다른 종목은 ' + number.format(differentCloses) + '개입니다. 두 원본을 모두 보존했습니다.');
    if (result.comparison_day) dayMessages.push('순위 변동 기준일 ' + result.comparison_day + (index.recalculated?.[result.comparison_day] ? ' (재계산).' : '.'));
    if (rows.some(r => r.change_state === 'gap')) dayMessages.push('직전 거래일 순위가 없어 순위 변동을 계산하지 않았습니다.');
    if (coverage?.directory_eligible) {
      dayMessages.push(day + ' 대상 ' + number.format(coverage.directory_eligible) + '개 중 ' + number.format(rows.length) + '개를 순위에 포함했습니다. 반영률 ' + (100 * rows.length / coverage.directory_eligible).toFixed(2) + '%.');
      if (coverage.by_type) dayMessages.push(Object.entries(coverage.by_type).map(([kind, value]) =>
        (kind === 'CS' ? '보통주' : kind) + ' ' + number.format(value.ranked) + '개').join(' · '));
      if (coverage.is_partial) dayMessages.push('일부 종목의 가격 또는 발행주식 수를 확인하지 못했습니다.');
      const carried = Object.keys(coverage.carried_intraday ?? {}).length;
      if (carried) dayMessages.push(`같은 장의 이전 수집값을 사용한 ${number.format(carried)}개 종목은 표에 구분해 표시합니다.`);
      if (coverage.stale_quote_tickers?.length) dayMessages.push('이전 날짜 시세를 사용한 ' + number.format(coverage.stale_quote_tickers.length) + '개 종목은 마지막 체결일을 표시합니다.');
    }
    dayNotice = dayMessages.join(' ');
    $('price-heading').textContent = provisional ? '장중 가격 (잠정)' : '본장 종가';
    $('price-basis').textContent = provisional ? 'USD · 장중·잠정 기준' : 'USD · 본장 종가 기준';
    $('table-heading').textContent = basis ? '시가총액 순위 · 재계산' : provisional ? '시가총액 순위 · 장중·잠정' : '시가총액 순위';
    notice(provisional ? '장중·잠정 데이터입니다. 실시간 스트리밍이 아닌 수집 시점의 값이며, 종가·시가총액은 장 마감까지 바뀔 수 있습니다. 종가 이력에는 포함하지 않습니다.' : '');
    pageSize = 50;
    if (resetSelection) selected = new Set(rows.slice(0, Number($<HTMLSelectElement>('top').value)).map(r => r.instrument_id));
    $('asof-date').textContent = day.replaceAll('-', '.') + (basis ? ' · 재계산' : '');
    $('stat-companies').textContent = number.format(rows.length);
    $('stat-cap').textContent = cap(rows.reduce((sum, r) => sum + r.market_cap_usd, 0));
    renderTable();
    await renderChart();
  } catch {
    if (request === dayRequest) {
      if (displayedDate) $<HTMLSelectElement>('date').value = displayedDate;
      notice('선택한 거래일의 데이터를 불러오지 못했습니다. 이전 화면을 유지합니다.');
    }
  }
}

function toggle(id: string) {
  if (selected.has(id)) selected.delete(id);
  else if (selected.size < maxComparisons) selected.add(id);
  else { notice(`한 번에 최대 ${maxComparisons}개 종목을 비교할 수 있습니다. 선택한 종목을 해제한 뒤 추가하세요.`); return; }
  renderTable();
  void renderChart();
}

$('rows').addEventListener('click', event => {
  const target = (event.target as HTMLElement).closest<HTMLButtonElement>('[data-company]');
  if (target?.dataset.company) toggle(target.dataset.company);
});
$('selected').addEventListener('click', event => {
  const target = (event.target as HTMLElement).closest<HTMLButtonElement>('[data-company]');
  if (target?.dataset.company) toggle(target.dataset.company);
});
for (const eventName of ['pointerover', 'focusin']) $('selected').addEventListener(eventName, event => {
  const target = (event.target as HTMLElement).closest<HTMLButtonElement>('[data-company]');
  if (!target?.dataset.company) return;
  chart.dispatchAction({ type: 'downplay' });
  chart.dispatchAction({ type: 'highlight', seriesId: [target.dataset.company, 'gap:' + target.dataset.company] });
});
for (const eventName of ['pointerleave', 'focusout']) $('selected').addEventListener(eventName, () => {
  chart.dispatchAction({ type: 'downplay' });
});
$('review-filter').addEventListener('change', () => { pageSize = 50; renderTable(); });
$('search').addEventListener('input', () => { pageSize = 50; renderTable(); });
$('more').addEventListener('click', () => { pageSize += 50; renderTable(); });
$('date').addEventListener('change', () => void loadDay());
$('period').addEventListener('change', () => void renderChart());
$('top').addEventListener('change', () => {
  selected = new Set(rows.slice(0, Number($<HTMLSelectElement>('top').value)).map(r => r.instrument_id));
  renderTable();
  void renderChart();
});

async function boot() {
  try {
    index = await json<Index>('index.json');
    if (index.schema_version !== 2) throw new Error('Unsupported data format');
    const priceDates = index.price_dates ?? [];
    if (priceDates.length && index.close_history_file) {
      $('close-history').hidden = false;
      $('close-history-summary').textContent = `종가 ${priceDates.length}거래일 · ${priceDates[0]} — ${priceDates.at(-1)}. 과거 시총·순위 미확인 종목도 종가는 포함합니다.`;
      const historyDownload = $<HTMLAnchorElement>('close-history-download');
      historyDownload.href = './data/close-history.csv';
      historyDownload.download = 'close-history.csv';
    }
    if (!index.dates.length) { showEmpty(); return; }
    const latest = index.dates.at(-1)!;
    const recalculated = Object.keys(index.recalculated ?? {});
    $<HTMLSelectElement>('date').innerHTML = [...index.dates, ...recalculated].sort().reverse().map(d => `<option value="${escape(d)}">${escape(d)}${index.recalculated?.[d] ? ' · 재계산' : d === index.provisional_date ? ' · 장중·잠정' : ''}</option>`).join('');
    for (const id of ['date', 'search', 'top', 'period']) ($<HTMLInputElement>(id)).disabled = false;
    const closedDates = index.closed_dates ?? index.dates;
    if (index.provisional_date && closedDates.length) {
      $('session-switch').hidden = false;
      for (const [id, label, day] of [['confirmed', '최근 확정', closedDates.at(-1)!], ['intraday', '장중 잠정', index.provisional_date]]) {
        $(id).textContent = label + ' · ' + day;
        $(id).onclick = () => { $<HTMLSelectElement>('date').value = day; void loadDay(); };
      }
    }
    $('stat-days').textContent = number.format(closedDates.length);
    $('history-range').textContent = closedDates.length ? `${closedDates[0]} — ${closedDates.at(-1)}` : priceDates.length ? `종가 ${priceDates.length}거래일 별도 보관 · 순위 원본 확인 대기` : '첫 장 마감 후 종가 기록 시작';
    const collectedAt = index.provisional_at ?? index.status.last_success_at;
    $('updated-at').textContent = collectedAt ? `${new Intl.DateTimeFormat('ko-KR', {
      timeZone: 'Asia/Seoul', dateStyle: 'short', timeStyle: 'short',
    }).format(new Date(collectedAt))} KST 수집` : '갱신 시각 확인 중';
    $('method-text').textContent = `${index.scope}. ${index.method}.`;
    if (!index.is_demo) $('method-text').textContent += ' 가격: Yahoo Finance, 티커별 발행수: TradingView 우선·Yahoo 보완, 한국어 이름·ADR 분류 보완: 한투 공개 종목 명부. 한투 앱과 시세·발행수 갱신 시점이 달라 순위가 다를 수 있습니다.';
    $('source').textContent = `${index.is_demo ? 'FICTIONAL DEMO' : 'YAHOO · TRADINGVIEW · KIS 명부'} · USD`;
    const messages = [];
    const closedSet = new Set(closedDates);
    const gaps = index.axis_dates.filter(d => closedDates.length && d >= closedDates[0] && d <= closedDates.at(-1)! && !closedSet.has(d) && !index.recalculated?.[d]);
    if (recalculated.length) messages.push('재계산 ' + recalculated.length + '거래일 · 당일 종가 × 직전 확정 발행 수.');
    if (gaps.length) {
      const withPrices = gaps.filter(d => priceDates.includes(d));
      messages.push('순위 미확정 ' + gaps.length + '거래일 · ' + gaps.join(', ') + '. 이 중 종가만 보관한 날은 ' + withPrices.length + '일입니다.');
    }
    if (index.is_demo) messages.push('데모 미리보기 — 가상 종목과 합성 데이터입니다. 실제 주가·시가총액이 아닙니다.');
    if (Object.values(index.close_status?.price_conflicts ?? {}).some(items => items.length))
      messages.push('종가가 일치하지 않는 종목은 기존 검증값을 유지했습니다.');
    if (index.status.state === 'error') messages.push('최근 갱신에 실패하여 마지막 정상 데이터를 표시합니다.');
    if (index.close_status?.state === 'error') messages.push('최근 종가 수집에 실패하여 이전에 확인된 종가 이력을 유지합니다.');
    if (Object.values(index.close_status?.missing_counts_by_date ?? {}).some(count => count > 0)) messages.push('일부 종목·거래일의 종가가 제공되지 않아 종가 CSV에는 확인된 값만 포함합니다.');
    if (index.status.state === 'incomplete') messages.push('일부 과거 거래일의 원본이 없어 이력에 빈 구간이 있습니다. 확인된 거래일만 표시합니다.');
    if (index.status.held_date && index.status.continuity) {
      const check = index.status.continuity;
      const reason = check.reason === 'missing_evidence' ? '당일 검증 원본 부족' : '기존 대상 종목 ' + check.eligible_missing + '개 미확인';
      messages.push(index.status.held_date + ' 순위 확정 보류 · ' + reason + '. 최근 확정 거래일 ' + (closedDates.at(-1) ?? '없음') + '.');
      if (check.eligible_prior && check.eligible_missing !== null && check.hold_missing_ratio) {
        const rate = (100 * check.eligible_missing / check.eligible_prior).toFixed(2);
        const limit = Number((100 * check.hold_missing_ratio).toFixed(4));
        messages.push(`누락률 ${rate}% · 확정 기준 ${limit}% 미만` +
          (check.required_recoveries ? ` · 최소 ${number.format(check.required_recoveries)}개 추가 확인 필요` : ''));
      }
      if ((index.status.unresolved_holds?.length ?? 0) > 1)
        messages.push('미해결 보류 거래일 · ' + index.status.unresolved_holds!.join(', '));
      if (check.missing_top.length) messages.push('누락된 상위 종목 · ' + check.missing_top.join(', '));
      const continuing = Object.entries(check.missing).filter(([, reason]) => reason !== 'left_directory');
      const departed = Object.keys(check.missing).length - continuing.length;
      if (departed) messages.push(`명부에서 제외된 ${departed}개 종목은 누락률 계산에서 제외했습니다.`);
      showOmissions('held-omissions', index.status.held_date + ' 직전 확정 순위 대비 누락', Object.fromEntries(continuing));
    }
    if (index.status.expected_trade_date && latest < index.status.expected_trade_date)
      messages.push(`아직 ${index.status.expected_trade_date} 거래일 데이터가 준비되지 않았습니다.`);
    if (!index.is_demo && index.status.attempted_at && Date.now() - Date.parse(index.status.attempted_at) > 4 * 86400000)
      messages.push('최근 갱신 확인이 오래되었습니다. 표시된 기준 거래일을 확인해 주세요.');
    baseNotice = messages.join(' ');
    notice('');
    const download = $<HTMLAnchorElement>('download');
    download.textContent = index.provisional_date ? '장중·잠정 순위 CSV ↗' : '최신 순위 CSV ↗';
    download.href = './data/latest-rankings.csv'; download.download = 'latest-rankings.csv'; download.hidden = false;
    await loadDay(true);
  } catch {
    showEmpty();
    notice('데이터를 불러올 수 없습니다. 첫 수집이 완료되었는지 확인하거나 잠시 후 다시 방문해 주세요.');
  }
}

function showEmpty() {
  $('updated-at').textContent = '아직 수집된 거래일이 없습니다';
  $('rows').innerHTML = '<tr><td colspan="6" class="empty-cell">첫 거래일 데이터가 준비되면 종목별 순위가 표시됩니다.</td></tr>';
  $('stat-days').textContent = '0';
}

void boot();
