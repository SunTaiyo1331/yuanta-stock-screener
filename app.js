let cachedData = null;
let activeTab = 'market';

// 分離管理大盤圖表與個股圖表，切換頁籤時正確 dispose 防止記憶體洩漏
const marketCharts = new Map();
const stockCharts = new Map();
const pendingStockHistories = new Map();
let stockChartObserver = null;
let currentStockQuery = '';
let currentStockSort = 'symbol_asc';
let resizeTimer = null;

const VALID_TABS = ['market', 'tea', 'moon', 'etf', 'fifty'];

document.addEventListener('DOMContentLoaded', () => {
    const searchEl = document.getElementById('stock-search-input');
    const sortEl = document.getElementById('stock-sort-select');
    if (searchEl) {
        searchEl.addEventListener('input', (e) => {
            currentStockQuery = (e.target.value || '').trim().toLowerCase();
            if (activeTab !== 'market' && activeTab !== 'etf') {
                renderFilteredStocks(activeTab);
            }
        });
    }
    if (sortEl) {
        sortEl.addEventListener('change', (e) => {
            currentStockSort = e.target.value || 'symbol_asc';
            if (activeTab !== 'market' && activeTab !== 'etf') {
                renderFilteredStocks(activeTab);
            }
        });
    }

    window.addEventListener('hashchange', () => {
        if (!cachedData) return;
        const hashTab = location.hash.replace('#', '');
        const target = VALID_TABS.includes(hashTab) ? hashTab : 'market';
        if (target !== activeTab) {
            switchTab(target, false);
        }
    });

    fetchStockData();
});

function escapeHtml(str) {
    if (str === null || str === undefined) return '';
    return String(str)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
}

function disposeChartMap(map) {
    map.forEach((chart) => {
        try {
            if (chart && !chart.isDisposed()) {
                chart.dispose();
            }
        } catch (e) {
            // ignore
        }
    });
    map.clear();
}

function clearStockChartQueue() {
    if (stockChartObserver) {
        stockChartObserver.disconnect();
        stockChartObserver = null;
    }
    pendingStockHistories.clear();
    disposeChartMap(stockCharts);
}

function getTaipeiDateInfo() {
    const now = new Date();
    const parts = new Intl.DateTimeFormat('en-CA', {
        timeZone: 'Asia/Taipei',
        year: 'numeric',
        month: '2-digit',
        day: '2-digit',
        weekday: 'short'
    }).formatToParts(now);

    const map = {};
    parts.forEach(p => { map[p.type] = p.value; });
    const todayStr = `${map.year}-${map.month}-${map.day}`;
    const isWeekend = map.weekday === 'Sat' || map.weekday === 'Sun';
    return { todayStr, isWeekend };
}

function getUpdateStatus() {
    const updatedAt = (cachedData && cachedData.updated_at) ? cachedData.updated_at : '';
    const updatedDate = updatedAt ? updatedAt.substring(0, 10) : '';
    const { todayStr, isWeekend } = getTaipeiDateInfo();
    let diffDays = 0;
    if (updatedDate) {
        const d1 = new Date(todayStr + 'T00:00:00Z');
        const d2 = new Date(updatedDate + 'T00:00:00Z');
        diffDays = Math.round((d1 - d2) / 86400000);
    }
    const isUpdatedToday = updatedDate === todayStr;
    // 週末若最後更新在週五 (1~2 天內)，屬正常休市而非過期
    const isRecentWeekend = isWeekend && diffDays >= 1 && diffDays <= 2;
    return { updatedAt, updatedDate, todayStr, diffDays, isUpdatedToday, isWeekend, isRecentWeekend };
}

function buildUpdateBadgeHtml(dataDate) {
    const { updatedAt, todayStr, diffDays, isUpdatedToday, isRecentWeekend } = getUpdateStatus();
    if (!updatedAt) return '';

    const safeUpdatedAt = escapeHtml(updatedAt);
    const safeDataDate = dataDate ? escapeHtml(dataDate) : '';
    const isStaleDataDate = dataDate && dataDate < todayStr && !isRecentWeekend;

    const dataDateHtml = safeDataDate
        ? `<span class="ml-2 pl-2 border-l border-white/15 ${isStaleDataDate ? 'text-amber-300' : 'text-ink-soft'}">行情基準日：<b class="font-mono">${safeDataDate}</b></span>`
        : '';

    if (isUpdatedToday) {
        return `<div class="inline-flex items-center flex-wrap gap-y-1 px-3 py-1.5 rounded-lg bg-emerald-500/10 border border-emerald-500/30 text-xs font-mono text-emerald-300 shadow-sm">
            <span class="w-2 h-2 rounded-full bg-emerald-400 mr-2 animate-pulse"></span>
            <span>今日已更新：<b>${safeUpdatedAt}</b></span>
            ${dataDateHtml}
        </div>`;
    }
    if (isRecentWeekend) {
        return `<div class="inline-flex items-center flex-wrap gap-y-1 px-3 py-1.5 rounded-lg bg-sky-500/10 border border-sky-500/30 text-xs font-mono text-sky-300 shadow-sm">
            <span class="mr-1.5">📅 週末休市</span>
            <span>上次更新：<b>${safeUpdatedAt}</b></span>
            ${dataDateHtml}
        </div>`;
    }
    const agoText = diffDays > 0 ? `（距今 ${diffDays} 天前，請記得執行更新！）` : '';
    return `<div class="inline-flex items-center flex-wrap gap-y-1 px-3 py-1.5 rounded-lg bg-amber-500/15 border border-amber-500/40 text-xs font-mono text-amber-300 shadow-sm">
        <span class="mr-1.5">⚠️ 尚未更新今日資料</span>
        <span>上次更新：<b>${safeUpdatedAt}</b>${agoText}</span>
        ${dataDateHtml}
    </div>`;
}

function updateTabBadges() {
    if (!cachedData || !cachedData.data) return;
    const d = cachedData.data;
    const counts = {
        etf: (d.long_etf ? d.long_etf.length : 0) + (d.high_div ? d.high_div.length : 0),
        tea: d.tea ? d.tea.length : 0,
        moon: d.moon ? d.moon.length : 0,
        fifty: d.fifty ? d.fifty.length : 0
    };
    Object.entries(counts).forEach(([key, count]) => {
        const el = document.getElementById(`badge-${key}`);
        if (!el) return;
        el.textContent = String(count);
        el.classList.remove('hidden');
    });
}

function onDataLoaded(isLocal) {
    if (cachedData.updated_at) {
        const { updatedAt, diffDays, isUpdatedToday, isRecentWeekend } = getUpdateStatus();
        const navEl = document.getElementById('last-updated');
        if (isUpdatedToday) {
            navEl.className = "shrink-0 text-[11px] font-mono px-2.5 py-1 rounded-md bg-emerald-500/10 border border-emerald-500/25 text-emerald-300";
            navEl.textContent = `🟢 最後更新：${updatedAt}${isLocal ? '（本地）' : ''}`;
        } else if (isRecentWeekend) {
            navEl.className = "shrink-0 text-[11px] font-mono px-2.5 py-1 rounded-md bg-sky-500/10 border border-sky-500/25 text-sky-300";
            navEl.textContent = `📅 休市 · 更新：${updatedAt}${isLocal ? '（本地）' : ''}`;
        } else {
            navEl.className = "shrink-0 text-[11px] font-mono px-2.5 py-1 rounded-md bg-amber-500/15 border border-amber-500/40 text-amber-300 font-semibold";
            navEl.textContent = `⚠️ 舊資料：${updatedAt}${diffDays > 0 ? ` (${diffDays}天前)` : ''}`;
        }
    }

    document.getElementById('loading').classList.add('hidden');
    updateTabBadges();

    // 直接透過 switchTab 渲染首頁，避免重複渲染大盤圖表
    const hashTab = location.hash.replace('#', '');
    switchTab(VALID_TABS.includes(hashTab) ? hashTab : 'market', false);
}

function loadLocalDataScript() {
    return new Promise((resolve) => {
        if (window.__LOCAL_STOCK_DATA__) {
            resolve(window.__LOCAL_STOCK_DATA__);
            return;
        }
        const script = document.createElement('script');
        script.src = 'data.js?t=' + Date.now();
        script.onload = () => resolve(window.__LOCAL_STOCK_DATA__ || null);
        script.onerror = () => resolve(null);
        document.body.appendChild(script);
    });
}

function detectGitHubRawUrl(ts) {
    // 僅在 *.github.io 上自動推導同帳號/同儲存庫的 Raw URL，避免換帳號時誤抓舊資料
    const hostMatch = location.hostname.match(/^([^.]+)\.github\.io$/i);
    if (!hostMatch) return null;
    const owner = hostMatch[1];
    const pathParts = location.pathname.split('/').filter(Boolean);
    const repo = pathParts.length > 0 ? pathParts[0] : `${owner}.github.io`;
    return `https://raw.githubusercontent.com/${encodeURIComponent(owner)}/${encodeURIComponent(repo)}/main/data.json?t=${ts}`;
}

async function fetchStockData() {
    const showLocalNote = () => {
        const el = document.getElementById('local-data-note');
        if (el) el.classList.remove('hidden');
    };

    const isLocal = location.protocol === 'file:' || ['localhost', '127.0.0.1', ''].includes(location.hostname);
    if (isLocal) {
        if (location.protocol !== 'file:') {
            try {
                const localResp = await fetch('data.json?t=' + Date.now(), { cache: 'no-store' });
                if (localResp.ok) {
                    cachedData = await localResp.json();
                    showLocalNote();
                    onDataLoaded(true);
                    return;
                }
            } catch (e) {
                console.warn('本機 data.json fetch 失敗，改用內嵌 data.js:', e.message);
            }
        }
        const localScriptData = await loadLocalDataScript();
        if (localScriptData) {
            cachedData = localScriptData;
            showLocalNote();
            onDataLoaded(true);
            return;
        }
    }

    try {
        const ts = Date.now();
        const pagesUrl = 'data.json?t=' + ts;
        const rawUrl = detectGitHubRawUrl(ts);

        const requests = [
            fetch(pagesUrl, { cache: 'no-store' }).then(r => r.ok ? r.json() : Promise.reject(new Error(r.status)))
        ];
        if (rawUrl) {
            requests.push(
                fetch(rawUrl, { cache: 'no-store' }).then(r => r.ok ? r.json() : Promise.reject(new Error(r.status)))
            );
        }

        const results = await Promise.allSettled(requests);
        const validData = results
            .filter(r => r.status === 'fulfilled' && r.value && r.value.data)
            .map(r => r.value);

        if (validData.length === 0) {
            throw new Error('無法取得行情資料 (data.json)');
        }

        validData.sort((a, b) => (b.updated_at || '').localeCompare(a.updated_at || ''));
        cachedData = validData[0];
        onDataLoaded(false);
    } catch (error) {
        console.error("無法載入股票資料:", error);
        document.getElementById('last-updated').textContent = `資料載入失敗 (${error.message})`;
        const loadingEl = document.getElementById('loading');
        if (loadingEl) {
            loadingEl.textContent = `載入失敗: ${error.message}`;
            loadingEl.classList.remove('hidden');
        }
    }
}

function switchTab(tabName, updateHash = true) {
    if (!VALID_TABS.includes(tabName)) tabName = 'market';
    activeTab = tabName;

    if (updateHash && location.hash !== `#${tabName}`) {
        try {
            history.replaceState(null, '', `#${tabName}`);
        } catch (e) {
            // file:// 環境下部分瀏覽器可能限制 replaceState，略過即可
        }
    }

    VALID_TABS.forEach(t => {
        const btn = document.getElementById(`tab-${t}`);
        if (!btn) return;
        if (t === tabName) {
            btn.className = "tab-btn px-3.5 py-1.5 rounded-md text-xs font-semibold whitespace-nowrap bg-accent-primary text-white shadow-win-active transition-all";
        } else {
            btn.className = "tab-btn px-3.5 py-1.5 rounded-md text-xs font-medium text-ink-soft hover:text-ink hover:bg-white/5 whitespace-nowrap transition-all";
        }
    });

    const viewMarket = document.getElementById('view-market');
    const viewScreener = document.getElementById('view-screener');

    if (tabName === 'market') {
        // 離開個股頁時釋放所有個股 ECharts 實例
        clearStockChartQueue();
        viewScreener.classList.add('hidden');
        viewMarket.classList.remove('hidden');

        if (cachedData && cachedData.data && cachedData.data.indices) {
            if (marketCharts.size === 0) {
                renderIndices(cachedData.data.indices);
            } else {
                setTimeout(() => {
                    marketCharts.forEach(chart => {
                        if (chart && !chart.isDisposed()) chart.resize();
                    });
                }, 60);
            }
        }
    } else {
        viewMarket.classList.add('hidden');
        viewScreener.classList.remove('hidden');
        renderStrategyData(tabName);
    }
}

function getChangeTone(val) {
    if (val === null || val === undefined || Number.isNaN(Number(val))) {
        return { text: 'text-ink-faint', badge: 'text-ink-faint bg-white/5', sign: '' };
    }
    const n = Number(val);
    if (n > 0) return { text: 'text-danger', badge: 'text-danger bg-danger/15', sign: '+' };
    if (n < 0) return { text: 'text-success', badge: 'text-success bg-success/15', sign: '' };
    return { text: 'text-ink-soft', badge: 'text-ink-soft bg-white/5', sign: '' };
}

function formatNum(val, decimals = 2) {
    if (val === null || val === undefined || Number.isNaN(Number(val))) return '-';
    return Number(val).toLocaleString('en-US', {
        minimumFractionDigits: decimals,
        maximumFractionDigits: decimals
    });
}

function renderIndices(indices) {
    if (!indices || indices.length === 0) return;

    // 釋放舊大盤圖表避免重複初始化洩漏
    disposeChartMap(marketCharts);

    const ticker = document.getElementById('indices-ticker');
    ticker.innerHTML = '';

    const taiexIdx = indices.find(i => i.symbol === '^TWII' || i.name === '台股加權指數');
    const taiexDate = (taiexIdx && taiexIdx.history && taiexIdx.history.length > 0)
        ? taiexIdx.history[taiexIdx.history.length - 1].date
        : null;
    const marketBadgeEl = document.getElementById('market-update-badge');
    if (marketBadgeEl) {
        marketBadgeEl.innerHTML = buildUpdateBadgeHtml(taiexDate);
    }

    let html = '';
    indices.forEach(idx => {
        if (idx.symbol === '^TWII' || idx.name === '台股加權指數') {
            renderTaiexChart(idx);
        }

        const tone = getChangeTone(idx.change);
        const chgText = `${tone.sign}${formatNum(idx.change, 2)} (${tone.sign}${formatNum(idx.change_percent, 2)}%)`;
        html += `
            <div class="flex flex-col items-center justify-center p-3 bg-card-bg border border-card-border rounded-xl shadow-win-card backdrop-blur-md hover:border-white/20 transition-all">
                <span class="text-xs text-ink-soft font-medium mb-1 truncate w-full text-center">${escapeHtml(idx.name)}</span>
                <div class="flex flex-col items-center font-mono">
                    <span class="text-ink font-bold text-sm">${formatNum(idx.price, 2)}</span>
                    <span class="text-[11px] font-semibold ${tone.text}">${chgText}</span>
                </div>
            </div>
        `;
    });

    ticker.innerHTML = html;
    renderUSIndicesCharts(indices);
}

function formatVolumeWithUnit(val, unitType) {
    if (val === null || val === undefined || val === '-') return '-';
    const num = Number(val);
    if (Number.isNaN(num) || num <= 0) return '-';
    if (unitType === '億元') {
        return `${num.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })} 億元`;
    }
    if (unitType === '股') {
        if (num >= 1e8) {
            return `${(num / 1e8).toFixed(2)} 億股`;
        }
        if (num >= 1e4) {
            return `${Math.round(num / 1e4).toLocaleString('en-US')} 萬股`;
        }
        return `${Math.round(num).toLocaleString('en-US')} 股`;
    }
    if (unitType === '張') {
        return `${Math.round(num).toLocaleString('en-US')} 張`;
    }
    return num.toLocaleString('en-US');
}

function makeEChartsTooltipFormatter(unitType) {
    return function (params) {
        if (!params || !params.length) return '';
        const dateLabel = escapeHtml(params[0].axisValueLabel || params[0].name || '');
        let html = `<div style="color:#f3f4f6;font-size:12px;line-height:1.6;min-width:155px;">`;
        html += `<div style="font-weight:700;color:#60cdff;margin-bottom:4px;border-bottom:1px solid rgba(255,255,255,0.1);padding-bottom:2px;">📅 ${dateLabel}</div>`;
        params.forEach(p => {
            if (p.seriesType === 'candlestick' && Array.isArray(p.data)) {
                const openVal = p.data[1];
                const closeVal = p.data[2];
                const lowVal = p.data[3];
                const highVal = p.data[4];
                const isUp = closeVal >= openVal;
                const cColor = isUp ? '#f87171' : '#34d399';
                html += `<div style="display:flex;justify-content:space-between;gap:12px;"><span style="color:#b0b8c4;">開盤</span><span style="font-family:monospace;font-weight:600;color:#f3f4f6;">${Number(openVal).toLocaleString('en-US')}</span></div>`;
                html += `<div style="display:flex;justify-content:space-between;gap:12px;"><span style="color:#b0b8c4;">收盤</span><span style="font-family:monospace;font-weight:700;color:${cColor};">${Number(closeVal).toLocaleString('en-US')}</span></div>`;
                html += `<div style="display:flex;justify-content:space-between;gap:12px;"><span style="color:#b0b8c4;">最高</span><span style="font-family:monospace;font-weight:600;color:#f87171;">${Number(highVal).toLocaleString('en-US')}</span></div>`;
                html += `<div style="display:flex;justify-content:space-between;gap:12px;"><span style="color:#b0b8c4;">最低</span><span style="font-family:monospace;font-weight:600;color:#34d399;">${Number(lowVal).toLocaleString('en-US')}</span></div>`;
            } else {
                const rawVal = (p.data && typeof p.data === 'object' && 'value' in p.data) ? p.data.value : p.value;
                if (rawVal === null || rawVal === undefined || rawVal === '-') return;
                const isVol = (p.seriesName === '成交量' || p.seriesName === '成交金額');
                if (isVol && (!rawVal || rawVal === 0)) return;
                const formattedVal = isVol
                    ? formatVolumeWithUnit(rawVal, unitType)
                    : (typeof rawVal === 'number' ? rawVal.toLocaleString('en-US') : escapeHtml(rawVal));
                html += `<div style="display:flex;justify-content:space-between;gap:12px;align-items:center;">
                    <span style="color:#b0b8c4;">${p.marker || ''}${escapeHtml(p.seriesName)}</span>
                    <span style="font-family:monospace;font-weight:600;color:#f3f4f6;">${formattedVal}</span>
                </div>`;
            }
        });
        html += `</div>`;
        return html;
    };
}

function renderTaiexChart(idx) {
    document.getElementById('taiex-current-price').textContent = formatNum(idx.price, 2);
    const tone = getChangeTone(idx.change);
    const changeEl = document.getElementById('taiex-change');
    changeEl.textContent = `${tone.sign}${formatNum(idx.change, 2)} (${tone.sign}${formatNum(idx.change_percent, 2)}%)`;
    changeEl.className = `font-mono text-xs sm:text-sm px-2.5 py-0.5 rounded-md ${tone.badge}`;

    if (!idx.history || idx.history.length === 0) return;

    const latestHist = idx.history[idx.history.length - 1];
    const volBadge = document.getElementById('taiex-volume-badge');
    if (volBadge) {
        if (latestHist && latestHist.volume > 0) {
            volBadge.textContent = `成交金額 ${formatVolumeWithUnit(latestHist.volume, '億元')}`;
            volBadge.classList.remove('hidden');
        } else {
            volBadge.classList.add('hidden');
        }
    }

    const chartDom = document.getElementById('taiex-chart');
    if (!chartDom) return;

    const existing = echarts.getInstanceByDom(chartDom);
    if (existing) existing.dispose();
    const myChart = echarts.init(chartDom);
    marketCharts.set('taiex-chart', myChart);

    const categoryData = [];
    const values = [];
    const volumes = [];
    const ma5 = [];
    const ma20 = [];

    idx.history.forEach(item => {
        categoryData.push(item.date.substring(5));
        values.push([item.open, item.close, item.low, item.high]);
        volumes.push({
            value: item.volume,
            itemStyle: { color: item.close >= item.open ? '#f87171' : '#34d399' }
        });
        ma5.push(item.ma5);
        ma20.push(item.ma20);
    });

    const option = {
        legend: {
            data: ['MA5', 'MA20'],
            top: 4,
            right: 16,
            itemWidth: 14,
            itemHeight: 8,
            textStyle: { color: '#9ca3af', fontSize: 11 }
        },
        tooltip: {
            trigger: 'axis',
            axisPointer: { type: 'cross' },
            backgroundColor: 'rgba(28, 31, 38, 0.96)',
            borderColor: '#3b4252',
            textStyle: { color: '#f3f4f6', fontSize: 12 },
            formatter: makeEChartsTooltipFormatter('億元')
        },
        grid: [
            { left: 65, right: 20, top: '12%', height: '54%' },
            { left: 65, right: 20, top: '72%', height: '20%' }
        ],
        xAxis: [
            {
                type: 'category',
                data: categoryData,
                gridIndex: 0,
                axisLabel: { show: false },
                axisLine: { lineStyle: { color: '#3b4252' } }
            },
            {
                type: 'category',
                data: categoryData,
                gridIndex: 1,
                axisLabel: { color: '#8b949e', fontSize: 10 },
                axisLine: { lineStyle: { color: '#3b4252' } }
            }
        ],
        yAxis: [
            {
                scale: true,
                gridIndex: 0,
                splitLine: { show: true, lineStyle: { color: '#272c37', type: 'dashed' } },
                axisLabel: { color: '#8b949e', fontSize: 10 }
            },
            {
                gridIndex: 1,
                splitLine: { show: false },
                axisLabel: { show: false }
            }
        ],
        dataZoom: [
            { type: 'inside', xAxisIndex: [0, 1], start: 20, end: 100 }
        ],
        series: [
            {
                name: 'K線',
                type: 'candlestick',
                data: values,
                xAxisIndex: 0,
                yAxisIndex: 0,
                itemStyle: {
                    color: '#f87171',
                    color0: '#34d399',
                    borderColor: '#f87171',
                    borderColor0: '#34d399'
                }
            },
            {
                name: 'MA5',
                type: 'line',
                data: ma5,
                smooth: true,
                showSymbol: false,
                itemStyle: { color: '#fef08a' },
                lineStyle: { width: 1.5 }
            },
            {
                name: 'MA20',
                type: 'line',
                data: ma20,
                smooth: true,
                showSymbol: false,
                itemStyle: { color: '#60cdff' },
                lineStyle: { width: 1.5 }
            },
            {
                name: '成交金額',
                type: 'bar',
                xAxisIndex: 1,
                yAxisIndex: 1,
                data: volumes
            }
        ]
    };

    myChart.setOption(option);
    requestAnimationFrame(() => {
        if (!myChart.isDisposed()) myChart.resize();
    });
}

function renderUSIndicesCharts(indices) {
    const container = document.getElementById('us-indices-charts');
    if (!container) return;
    container.innerHTML = '';

    const usTargets = [
        { symbol: '^SOX', name: '費城半導體' },
        { symbol: '^DJI', name: '道瓊工業指數' },
        { symbol: '^IXIC', name: 'NASDAQ 指數' },
        { symbol: '^GSPC', name: 'S&P 500 指數' }
    ];

    usTargets.forEach((target, idx) => {
        const item = indices.find(i => i.symbol === target.symbol || (i.name && i.name.includes(target.name.substring(0, 2))));
        if (!item || !item.history || item.history.length === 0) return;

        const cardDom = document.createElement('div');
        cardDom.className = "bg-card-bg border border-card-border rounded-xl p-4 shadow-win-card relative w-full";

        const tone = getChangeTone(item.change);
        const latestHist = item.history[item.history.length - 1];
        const latestVolText = (latestHist && latestHist.volume > 0)
            ? `量 ${formatVolumeWithUnit(latestHist.volume, '股')}`
            : '';

        const chartId = `us-chart-${idx}`;
        cardDom.innerHTML = `
            <div class="flex items-center justify-between mb-3 flex-wrap gap-2">
                <div class="flex items-center gap-2">
                    <h4 class="text-base font-bold text-ink tracking-tight">${escapeHtml(item.name)}</h4>
                    <span class="text-xs text-ink-faint font-mono">${escapeHtml(item.symbol || '')}</span>
                </div>
                <div class="flex items-center font-mono gap-2 flex-wrap">
                    ${latestVolText ? `<span class="text-[11px] text-ink-soft bg-white/5 px-2 py-0.5 rounded">${latestVolText}</span>` : ''}
                    <span class="text-ink font-bold text-base">${formatNum(item.price, 2)}</span>
                    <span class="text-xs px-2 py-0.5 rounded font-semibold ${tone.badge}">${tone.sign}${formatNum(item.change, 2)} (${tone.sign}${formatNum(item.change_percent, 2)}%)</span>
                </div>
            </div>
            <div id="${chartId}" class="chart-box w-full h-[280px] rounded-lg bg-[#1a1c22] border border-white/5"></div>
        `;

        container.appendChild(cardDom);
        requestAnimationFrame(() => renderGenericIndexChart(chartId, item.history));
    });
}

function renderGenericIndexChart(chartId, history) {
    const chartDom = document.getElementById(chartId);
    if (!chartDom) return;

    const existing = echarts.getInstanceByDom(chartDom);
    if (existing) existing.dispose();
    const myChart = echarts.init(chartDom);
    marketCharts.set(chartId, myChart);

    const categoryData = [];
    const values = [];
    const volumes = [];
    const ma5 = [];
    const ma20 = [];

    history.forEach(item => {
        categoryData.push(item.date.substring(5));
        values.push([item.open, item.close, item.low, item.high]);
        volumes.push({
            value: item.volume,
            itemStyle: { color: item.close >= item.open ? '#f87171' : '#34d399' }
        });
        ma5.push(item.ma5);
        ma20.push(item.ma20);
    });

    const option = {
        legend: {
            data: ['MA5', 'MA20'],
            top: 4,
            right: 12,
            itemWidth: 12,
            itemHeight: 7,
            textStyle: { color: '#9ca3af', fontSize: 10 }
        },
        tooltip: {
            trigger: 'axis',
            axisPointer: { type: 'cross' },
            backgroundColor: 'rgba(28, 31, 38, 0.96)',
            borderColor: '#3b4252',
            textStyle: { color: '#f3f4f6', fontSize: 11 },
            formatter: makeEChartsTooltipFormatter('股')
        },
        grid: [
            { left: 60, right: 15, top: '13%', height: '53%' },
            { left: 60, right: 15, top: '72%', height: '20%' }
        ],
        xAxis: [
            {
                type: 'category',
                data: categoryData,
                gridIndex: 0,
                axisLabel: { show: false },
                axisLine: { lineStyle: { color: '#3b4252' } }
            },
            {
                type: 'category',
                data: categoryData,
                gridIndex: 1,
                axisLabel: { color: '#8b949e', fontSize: 9 },
                axisLine: { lineStyle: { color: '#3b4252' } }
            }
        ],
        yAxis: [
            {
                scale: true,
                gridIndex: 0,
                splitLine: { show: true, lineStyle: { color: '#272c37', type: 'dashed' } },
                axisLabel: { color: '#8b949e', fontSize: 9 }
            },
            {
                gridIndex: 1,
                splitLine: { show: false },
                axisLabel: { show: false }
            }
        ],
        dataZoom: [
            { type: 'inside', xAxisIndex: [0, 1], start: 20, end: 100 }
        ],
        series: [
            {
                name: 'K線',
                type: 'candlestick',
                data: values,
                xAxisIndex: 0,
                yAxisIndex: 0,
                itemStyle: {
                    color: '#f87171',
                    color0: '#34d399',
                    borderColor: '#f87171',
                    borderColor0: '#34d399'
                }
            },
            {
                name: 'MA5',
                type: 'line',
                data: ma5,
                smooth: true,
                showSymbol: false,
                itemStyle: { color: '#fef08a' },
                lineStyle: { width: 1.2 }
            },
            {
                name: 'MA20',
                type: 'line',
                data: ma20,
                smooth: true,
                showSymbol: false,
                itemStyle: { color: '#60cdff' },
                lineStyle: { width: 1.2 }
            },
            {
                name: '成交量',
                type: 'bar',
                xAxisIndex: 1,
                yAxisIndex: 1,
                data: volumes
            }
        ]
    };

    myChart.setOption(option);
}

function renderStrategyData(strategy) {
    if (!cachedData || !cachedData.data) return;

    const titles = {
        tea: '觀察區法人篇',
        moon: '觀察區低檔科技股',
        etf: '📊 ETF 專區',
        fifty: '觀察區元大50'
    };
    const subtitles = {
        tea: '成交量 > 3,000 張・日/週 MACD > 0・日線綠柱 2 連縮・外資或投信連買 2 日',
        moon: '電子／半導體等科技族群・成交量 ≥ 100 張・近 3 日觸及兩個月低點',
        etf: '高股息與市值／主動／槓桿型 ETF 績效與真實殖利率對照',
        fifty: '台灣 50 成分股・日線與月線 MACD 綠柱同步 2 連縮'
    };

    document.getElementById('screener-title').textContent = titles[strategy] || strategy;
    const subEl = document.getElementById('screener-subtitle');
    if (subEl) subEl.textContent = subtitles[strategy] || '即時篩選指標與市場回測統計';

    let tabDataDate = null;
    if (strategy === 'etf') {
        const allEtfs = [...(cachedData.data['long_etf'] || []), ...(cachedData.data['high_div'] || [])];
        if (allEtfs.length > 0) tabDataDate = allEtfs[0].date || null;
    } else {
        const list = cachedData.data[strategy] || [];
        if (list.length > 0) tabDataDate = list[0].date || null;
    }
    const screenerBadgeEl = document.getElementById('screener-update-badge');
    if (screenerBadgeEl) {
        screenerBadgeEl.innerHTML = buildUpdateBadgeHtml(tabDataDate);
    }

    const grid = document.getElementById('stock-grid');
    const emptyState = document.getElementById('empty-state');
    const tableContainer = document.getElementById('table-container');
    const controlsEl = document.getElementById('stock-controls');

    clearStockChartQueue();
    grid.innerHTML = '';

    ['long-etf-title', 'long-etf-table-wrap', 'high-div-title', 'high-div-table-wrap'].forEach(id => {
        const el = document.getElementById(id);
        if (el) {
            el.classList.add('hidden');
            el.classList.remove('flex');
        }
    });

    if (strategy === 'etf') {
        if (controlsEl) controlsEl.classList.add('hidden');
        const longEtfs = cachedData.data['long_etf'] || [];
        const highDivEtfs = cachedData.data['high_div'] || [];

        if (longEtfs.length === 0 && highDivEtfs.length === 0) {
            tableContainer.classList.add('hidden');
            grid.classList.add('hidden');
            emptyState.classList.remove('hidden');
        } else {
            emptyState.classList.add('hidden');
            grid.classList.add('hidden');
            tableContainer.classList.remove('hidden');

            if (highDivEtfs.length > 0) {
                const tEl = document.getElementById('high-div-title');
                tEl.classList.remove('hidden');
                tEl.classList.add('flex');
                document.getElementById('high-div-table-wrap').classList.remove('hidden');
                renderETFTable('high_div', highDivEtfs, 'high-div-table-head', 'high-div-table-body');
            }

            if (longEtfs.length > 0) {
                const tEl = document.getElementById('long-etf-title');
                tEl.classList.remove('hidden');
                tEl.classList.add('flex');
                document.getElementById('long-etf-table-wrap').classList.remove('hidden');
                renderETFTable('long_etf', longEtfs, 'long-etf-table-head', 'long-etf-table-body');
            }
        }
    } else {
        tableContainer.classList.add('hidden');
        // 切換策略時清空搜尋條件
        currentStockQuery = '';
        const searchEl = document.getElementById('stock-search-input');
        if (searchEl) searchEl.value = '';

        const stocks = cachedData.data[strategy] || [];
        if (stocks.length > 0) {
            if (controlsEl) controlsEl.classList.remove('hidden');
            renderFilteredStocks(strategy);
        } else {
            if (controlsEl) controlsEl.classList.add('hidden');
            grid.classList.add('hidden');
            document.getElementById('empty-state-title').textContent = '今日無符合條件的標的';
            document.getElementById('empty-state-desc').textContent = '目前沒有股票同時滿足此策略的進階條件，建議每日收盤後持續追蹤。';
            emptyState.classList.remove('hidden');
        }
    }
}

function renderFilteredStocks(strategy) {
    const allStocks = (cachedData && cachedData.data && cachedData.data[strategy]) ? cachedData.data[strategy] : [];
    const grid = document.getElementById('stock-grid');
    const emptyState = document.getElementById('empty-state');
    const countLabel = document.getElementById('stock-count-label');

    let filtered = allStocks;
    if (currentStockQuery) {
        filtered = allStocks.filter(s =>
            (s.symbol && s.symbol.toLowerCase().includes(currentStockQuery)) ||
            (s.name && s.name.toLowerCase().includes(currentStockQuery))
        );
    }

    const sorted = [...filtered].sort((a, b) => {
        if (currentStockSort === 'change_desc') return (b.change_percent ?? -999) - (a.change_percent ?? -999);
        if (currentStockSort === 'change_asc') return (a.change_percent ?? 999) - (b.change_percent ?? 999);
        if (currentStockSort === 'volume_desc') return (b.volume ?? -1) - (a.volume ?? -1);
        return String(a.symbol || '').localeCompare(String(b.symbol || ''));
    });

    if (countLabel) {
        countLabel.textContent = currentStockQuery
            ? `顯示 ${sorted.length} / ${allStocks.length} 檔`
            : `共 ${allStocks.length} 檔`;
    }

    if (sorted.length === 0) {
        clearStockChartQueue();
        grid.innerHTML = '';
        grid.classList.add('hidden');
        document.getElementById('empty-state-title').textContent = '找不到符合搜尋條件的股票';
        document.getElementById('empty-state-desc').textContent = `沒有代號或名稱包含「${currentStockQuery}」的標的。`;
        emptyState.classList.remove('hidden');
        return;
    }

    emptyState.classList.add('hidden');
    grid.classList.remove('hidden');
    renderStocks(sorted);
}

function renderStocks(stocks) {
    const grid = document.getElementById('stock-grid');
    const template = document.getElementById('stock-card-template');

    clearStockChartQueue();
    grid.innerHTML = '';

    // 延遲渲染觀察器：只有進入畫面（含上下 250px 預載）才建立 ECharts，避免 79 張圖卡頓
    if ('IntersectionObserver' in window) {
        stockChartObserver = new IntersectionObserver((entries) => {
            entries.forEach(entry => {
                if (!entry.isIntersecting) return;
                const el = entry.target;
                const cid = el.id;
                const hist = pendingStockHistories.get(cid);
                if (hist) {
                    pendingStockHistories.delete(cid);
                    el.textContent = '';
                    renderChart(cid, hist);
                }
                if (stockChartObserver) stockChartObserver.unobserve(el);
            });
        }, { rootMargin: '250px 0px' });
    }

    const fragment = document.createDocumentFragment();
    const chartElementsToObserve = [];

    stocks.forEach((stock, index) => {
        const clone = template.content.cloneNode(true);

        clone.querySelector('.stock-name').textContent = stock.name || '';
        clone.querySelector('.stock-symbol').textContent = stock.date ? `${stock.symbol} · 行情日 ${stock.date}` : stock.symbol;
        clone.querySelector('.stock-price').textContent = formatNum(stock.price, 2);

        const changeEl = clone.querySelector('.stock-change');
        const changeValueEl = clone.querySelector('.change-value');
        const changePercentEl = clone.querySelector('.change-percent');
        const changeIconEl = clone.querySelector('.change-icon');

        if (stock.change === null || stock.change === undefined) {
            changeEl.classList.add('text-ink-faint', 'bg-white/5');
            changeValueEl.textContent = '-';
            changePercentEl.textContent = '-';
            changeIconEl.textContent = '';
        } else if (stock.change > 0) {
            changeEl.classList.add('text-danger', 'bg-danger/15');
            changeValueEl.textContent = `+${formatNum(stock.change, 2)}`;
            changePercentEl.textContent = `+${formatNum(stock.change_percent, 2)}%`;
            changeIconEl.textContent = '▲';
        } else if (stock.change < 0) {
            changeEl.classList.add('text-success', 'bg-success/15');
            changeValueEl.textContent = formatNum(stock.change, 2);
            changePercentEl.textContent = `${formatNum(stock.change_percent, 2)}%`;
            changeIconEl.textContent = '▼';
        } else {
            changeEl.classList.add('text-ink-soft', 'bg-white/5');
            changeValueEl.textContent = '0.00';
            changePercentEl.textContent = '0.00%';
            changeIconEl.textContent = '-';
        }

        const volVal = (stock.volume !== null && stock.volume !== undefined)
            ? Number(stock.volume).toLocaleString('en-US')
            : '-';
        clone.querySelector('.stock-volume').textContent = volVal;
        clone.querySelector('.stock-suggest-price').textContent = formatNum(stock.suggested_buy_price, 2);

        const chartId = `chart-${stock.symbol}-${index}`;
        const chartContainer = clone.querySelector('.chart-container');
        chartContainer.id = chartId;

        if (stock.history && stock.history.length > 0) {
            pendingStockHistories.set(chartId, stock.history);
            chartElementsToObserve.push(chartId);
        } else {
            chartContainer.textContent = '無歷史 K 線資料';
        }

        fragment.appendChild(clone);
    });

    grid.appendChild(fragment);

    chartElementsToObserve.forEach(chartId => {
        const el = document.getElementById(chartId);
        if (!el) return;
        if (stockChartObserver) {
            stockChartObserver.observe(el);
        } else {
            const hist = pendingStockHistories.get(chartId);
            pendingStockHistories.delete(chartId);
            el.textContent = '';
            renderChart(chartId, hist);
        }
    });
}

function renderETFTable(strategy, etfs, theadId, tbodyId) {
    const thead = document.getElementById(theadId || 'etf-table-head');
    const tbody = document.getElementById(tbodyId || 'etf-table-body');

    const isNum = (v) => v !== null && v !== undefined && !Number.isNaN(Number(v));
    const pct = (v) => isNum(v) ? `${Number(v).toFixed(2)}%` : '-';
    const signedPct = (v) => isNum(v) ? `${Number(v) > 0 ? '+' : ''}${Number(v).toFixed(2)}%` : '-';
    const perfColor = (v) => {
        if (!isNum(v)) return 'text-ink-faint';
        const n = Number(v);
        if (n > 0) return 'text-danger';
        if (n < 0) return 'text-success';
        return 'text-ink-soft';
    };
    const note = (n) => n ? `<span class="block text-[10px] text-amber-400/90 font-sans font-normal leading-tight mt-0.5">${escapeHtml(n)}</span>` : '';

    const sampleDate = (etfs.find(e => e && e.date) || {}).date || '';
    const currYear = sampleDate ? Number(sampleDate.substring(0, 4)) : new Date().getFullYear();
    const lastYear = currYear - 1;

    const th = (label, tip, align = 'text-right', extra = '') =>
        `<th class="py-3 px-4 ${align} ${extra}" title="${escapeHtml(tip)}">${escapeHtml(label)}</th>`;
    thead.innerHTML = '<tr>' +
        th('商品', '商品名稱 / 代號 / 配息頻率', 'text-left', 'w-[22%]') +
        th('股價 (當日漲跌)', '最新價格與當日漲跌幅', 'text-right', 'w-[17%]') +
        th(`${currYear} 漲跌`, `${currYear} 年迄今單純股價累計漲幅（不含息，已還原股票分割）`, 'text-right', 'w-[12%]') +
        th(`${currYear} 累計殖利率`, `${currYear} 年度已除息各次之累計殖利率（配息 ÷ 除息前一日收盤價加總）`, 'text-right', 'w-[12%] text-sky-400') +
        th(`${lastYear} 漲跌`, `${lastYear} 年全年單純股價累計漲幅（不含息，下方為 ${lastYear} 最後交易日收盤價）`, 'text-right', 'w-[12%]') +
        th(`${lastYear} 殖利率`, `${lastYear} 年全年度各次除息之累計殖利率（配息 ÷ 除息前一日收盤價加總）`, 'text-right', 'w-[11%] text-accent-cyan') +
        th(`${lastYear} 投100萬`, `${lastYear} 年初投入台幣 100 萬元持有至年底之總損益（含股價漲跌 + 實領現金股息 + 股票分割）`, 'text-right', 'w-[14%] text-amber-300') +
        '</tr>';

    let rows = '';
    etfs.forEach(etf => {
        const freq = escapeHtml(etf.div_freq || '-');
        const priceStr = isNum(etf.price) ? Number(etf.price).toFixed(2) : '-';
        const intradayTag = etf.is_intraday
            ? `<span class="inline-block ml-1 px-1 py-0.2 rounded bg-sky-500/20 text-sky-300 text-[10px] font-sans font-normal" title="此為盤中即時報價">盤中</span>`
            : '';
        const chgStr = isNum(etf.change_percent)
            ? `<span class="text-xs ml-1.5 ${perfColor(etf.change_percent)}">(${signedPct(etf.change_percent)})</span>` : '';

        // 去年年底收盤價：若今年曾分割 (last_year_close 與 last_year_close_adj 差異大)，加註還原價避免誤解
        let lyPriceHtml = '';
        let lyPriceTip = '';
        if (isNum(etf.last_year_close)) {
            const mdLabel = etf.last_year_end_md || '年底';
            const rawClose = Number(etf.last_year_close);
            const adjClose = isNum(etf.last_year_close_adj) ? Number(etf.last_year_close_adj) : rawClose;
            if (Math.abs(rawClose - adjClose) > 0.02) {
                lyPriceTip = `去年 ${mdLabel} 原始收盤 ${rawClose.toFixed(2)} 元（依分割比例還原為 ${adjClose.toFixed(2)} 元）`;
                lyPriceHtml = `<span class="block text-[11px] text-ink-faint font-mono font-normal leading-tight mt-0.5" title="${escapeHtml(lyPriceTip)}">${rawClose.toFixed(2)} <span class="text-[10px] text-amber-300/80">(還原 ${adjClose.toFixed(2)})</span></span>`;
            } else {
                lyPriceTip = `去年 ${mdLabel} 收盤價 ${rawClose.toFixed(2)} 元`;
                lyPriceHtml = `<span class="block text-[11px] text-ink-faint font-mono font-normal leading-tight mt-0.5" title="${escapeHtml(lyPriceTip)}">${rawClose.toFixed(2)}</span>`;
            }
        }

        // 殖利率 hover 提示（顯示配息次數與最近一次配息）
        const ytdYieldTipParts = [];
        if (etf.ytd_div_count) ytdYieldTipParts.push(`今年已除息 ${etf.ytd_div_count} 次`);
        if (etf.latest_ex_date && isNum(etf.latest_div)) {
            ytdYieldTipParts.push(`最近一次：${etf.latest_ex_date} 配 ${Number(etf.latest_div).toFixed(4).replace(/\.?0+$/, '')} 元`);
        }
        if (isNum(etf.annualized_yield)) ytdYieldTipParts.push(`單次年化估約 ${Number(etf.annualized_yield).toFixed(2)}%`);
        const ytdYieldTip = ytdYieldTipParts.join('｜');

        const lyYieldTip = etf.last_year_div_count ? `去年共除息 ${etf.last_year_div_count} 次` : '';

        let profitHtml = '<span class="text-ink-faint">-</span>';
        let profitTip = '';
        if (isNum(etf.last_year_1m_profit)) {
            const p = Number(etf.last_year_1m_profit);
            const prefix = p >= 0 ? '賺' : '賠';
            const absWan = (Math.abs(p) / 10000).toFixed(2);
            const absNum = Math.round(Math.abs(p)).toLocaleString('en-US');
            const colorCls = p > 0 ? 'text-danger' : (p < 0 ? 'text-success' : 'text-ink-soft');
            const pricePart = isNum(etf.last_year_1m_price_profit) ? `${etf.last_year_1m_price_profit >= 0 ? '+' : ''}${Number(etf.last_year_1m_price_profit).toLocaleString('en-US')}` : '0';
            const divPart = isNum(etf.last_year_1m_div_profit) ? `+${Number(etf.last_year_1m_div_profit).toLocaleString('en-US')}` : '+0';
            profitTip = `去年投入 100 萬：價差 ${pricePart} 元、領息 ${divPart} 元，合計${prefix} ${absNum} 元`;
            profitHtml = `<span class="${colorCls}">${prefix} ${absWan}萬</span><span class="block text-[11px] text-ink-faint font-mono font-normal leading-tight mt-0.5">${p >= 0 ? '+' : '-'}${absNum}</span>`;
        }

        const splitBadges = (etf.splits || []).map(s => {
            const shortDate = escapeHtml((s.date || '').substring(2));
            const tip = `${s.date} 進行 1 拆 ${s.ratio} 分割（分割前 ${s.before} 元 → 分割後 ${s.after} 元），漲跌幅已還原`;
            return `<span class="inline-block ml-1.5 px-1.5 py-0.5 rounded bg-amber-500/15 text-amber-300 border border-amber-500/30 text-[10px] font-sans font-medium" title="${escapeHtml(tip)}">1拆${escapeHtml(s.ratio)} (${shortDate})</span>`;
        }).join('');

        const listingBadge = etf.listing_date ? (() => {
            const shortDate = escapeHtml(etf.listing_date.substring(2));
            const tip = `${etf.listing_date} 掛牌上市${etf.last_year_perf === null ? '（今年新上市，故無去年資料）' : '（去年績效自上市日起算）'}`;
            return `<span class="inline-block ml-1.5 px-1.5 py-0.5 rounded bg-amber-500/15 text-amber-300 border border-amber-500/30 text-[10px] font-sans font-medium" title="${escapeHtml(tip)}">上市 (${shortDate})</span>`;
        })() : '';

        rows += `<tr class="hover:bg-white/[0.04] transition-colors">
            <td class="py-3.5 px-4">
                <div class="font-bold text-ink text-sm leading-tight">${escapeHtml(etf.name)}</div>
                <div class="text-[11px] text-ink-faint font-mono mt-0.5 flex items-center flex-wrap gap-y-1">
                    <span>${escapeHtml(etf.symbol)} · <span class="text-ink-soft">${freq}</span></span>${splitBadges}${listingBadge}
                </div>
            </td>
            <td class="py-3.5 px-4 font-mono text-right text-ink font-semibold">${priceStr}${intradayTag}${chgStr}</td>
            <td class="py-3.5 px-4 font-mono font-bold text-right ${perfColor(etf.ytd)}">${signedPct(etf.ytd)}${note(etf.ytd_note)}</td>
            <td class="py-3.5 px-4 font-mono font-bold text-right text-sky-400" title="${escapeHtml(ytdYieldTip)}">${pct(etf.ytd_yield)}</td>
            <td class="py-3.5 px-4 font-mono font-bold text-right ${perfColor(etf.last_year_perf)}">${signedPct(etf.last_year_perf)}${note(etf.last_year_note)}${lyPriceHtml}</td>
            <td class="py-3.5 px-4 font-mono font-bold text-right text-accent-cyan" title="${escapeHtml(lyYieldTip)}">${pct(etf.last_year_yield)}</td>
            <td class="py-3.5 px-4 font-mono font-bold text-right" title="${escapeHtml(profitTip)}">${profitHtml}</td>
        </tr>`;
    });
    tbody.innerHTML = rows;
}

function renderChart(containerId, history) {
    const chartDom = document.getElementById(containerId);
    if (!chartDom) return;

    const existing = echarts.getInstanceByDom(chartDom);
    if (existing) existing.dispose();
    const myChart = echarts.init(chartDom);
    stockCharts.set(containerId, myChart);

    const categoryData = [];
    const values = [];
    const volumes = [];
    const ma5 = [];
    const ma10 = [];
    const ma60 = [];
    const ma248 = [];
    const bbUpper = [];
    const bbLower = [];
    const macd = [];
    const signal = [];
    const hist = [];

    history.forEach(item => {
        categoryData.push(item.date.substring(5));
        values.push([item.open, item.close, item.low, item.high]);
        volumes.push({
            value: item.volume,
            itemStyle: { color: item.close >= item.open ? '#f87171' : '#34d399' }
        });
        ma5.push(item.ma5);
        ma10.push(item.ma10);
        ma60.push(item.ma60);
        ma248.push(item.ma248);
        bbUpper.push(item.bb_upper);
        bbLower.push(item.bb_lower);
        macd.push(item.macd);
        signal.push(item.signal);
        hist.push(item.hist);
    });

    const option = {
        legend: {
            data: ['MA5', 'MA10', 'MA60', 'MA248', 'BB上軌', 'BB下軌'],
            top: 4,
            left: 10,
            itemWidth: 12,
            itemHeight: 7,
            itemGap: 8,
            textStyle: { color: '#9ca3af', fontSize: 10 }
        },
        tooltip: {
            trigger: 'axis',
            axisPointer: { type: 'cross' },
            backgroundColor: 'rgba(28, 31, 38, 0.96)',
            borderColor: '#3b4252',
            textStyle: { color: '#f3f4f6', fontSize: 12 },
            padding: 10,
            formatter: makeEChartsTooltipFormatter('張')
        },
        grid: [
            { left: 55, right: 15, top: '9%', height: '42%' },
            { left: 55, right: 15, top: '56%', height: '14%' },
            { left: 55, right: 15, top: '75%', height: '19%' }
        ],
        xAxis: [
            {
                type: 'category',
                data: categoryData,
                gridIndex: 0,
                axisLabel: { show: false },
                axisLine: { lineStyle: { color: '#3b4252' } }
            },
            {
                type: 'category',
                data: categoryData,
                gridIndex: 1,
                axisLabel: { show: false },
                axisLine: { lineStyle: { color: '#3b4252' } }
            },
            {
                type: 'category',
                data: categoryData,
                gridIndex: 2,
                axisLabel: { color: '#8b949e', fontSize: 10 },
                axisLine: { lineStyle: { color: '#3b4252' } }
            }
        ],
        yAxis: [
            {
                scale: true,
                gridIndex: 0,
                splitLine: { show: true, lineStyle: { color: '#272c37', type: 'dashed' } },
                axisLabel: { color: '#8b949e', fontSize: 10 }
            },
            {
                gridIndex: 1,
                splitLine: { show: false },
                axisLabel: { show: false }
            },
            {
                gridIndex: 2,
                splitLine: { show: false },
                axisLabel: { show: false }
            }
        ],
        dataZoom: [
            { type: 'inside', xAxisIndex: [0, 1, 2], start: 0, end: 100 }
        ],
        series: [
            {
                name: 'K線',
                type: 'candlestick',
                data: values,
                xAxisIndex: 0,
                yAxisIndex: 0,
                itemStyle: {
                    color: '#f87171',
                    color0: '#34d399',
                    borderColor: '#f87171',
                    borderColor0: '#34d399'
                }
            },
            {
                name: 'MA5',
                type: 'line',
                data: ma5,
                xAxisIndex: 0,
                yAxisIndex: 0,
                smooth: false,
                showSymbol: false,
                connectNulls: true,
                itemStyle: { color: '#fef08a' },
                lineStyle: { width: 1.5, color: '#fef08a' }
            },
            {
                name: 'MA10',
                type: 'line',
                data: ma10,
                xAxisIndex: 0,
                yAxisIndex: 0,
                smooth: false,
                showSymbol: false,
                connectNulls: true,
                itemStyle: { color: '#f472b6' },
                lineStyle: { width: 1.5, color: '#f472b6' }
            },
            {
                name: 'MA60',
                type: 'line',
                data: ma60,
                xAxisIndex: 0,
                yAxisIndex: 0,
                smooth: false,
                showSymbol: false,
                connectNulls: true,
                itemStyle: { color: '#0abab5' },
                lineStyle: { width: 1.5, color: '#0abab5' }
            },
            {
                name: 'MA248',
                type: 'line',
                data: ma248,
                xAxisIndex: 0,
                yAxisIndex: 0,
                smooth: false,
                showSymbol: false,
                connectNulls: true,
                itemStyle: { color: '#fb923c' },
                lineStyle: { width: 1.5, color: '#fb923c' }
            },
            {
                name: 'BB上軌',
                type: 'line',
                data: bbUpper,
                xAxisIndex: 0,
                yAxisIndex: 0,
                smooth: false,
                showSymbol: false,
                connectNulls: true,
                itemStyle: { color: '#60cdff' },
                lineStyle: { width: 1, type: 'dashed', color: '#60cdff' }
            },
            {
                name: 'BB下軌',
                type: 'line',
                data: bbLower,
                xAxisIndex: 0,
                yAxisIndex: 0,
                smooth: false,
                showSymbol: false,
                connectNulls: true,
                itemStyle: { color: '#60cdff' },
                lineStyle: { width: 1, type: 'dashed', color: '#60cdff' }
            },
            {
                name: '成交量',
                type: 'bar',
                xAxisIndex: 1,
                yAxisIndex: 1,
                data: volumes
            },
            {
                name: 'DIF',
                type: 'line',
                data: macd,
                xAxisIndex: 2,
                yAxisIndex: 2,
                smooth: true,
                showSymbol: false,
                itemStyle: { color: '#38bdf8' },
                lineStyle: { width: 1 }
            },
            {
                name: 'DEM',
                type: 'line',
                data: signal,
                xAxisIndex: 2,
                yAxisIndex: 2,
                smooth: true,
                showSymbol: false,
                itemStyle: { color: '#fbbf24' },
                lineStyle: { width: 1 }
            },
            {
                name: 'OSC',
                type: 'bar',
                xAxisIndex: 2,
                yAxisIndex: 2,
                data: hist.map(val => ({
                    value: val,
                    itemStyle: { color: val >= 0 ? '#f87171' : '#34d399' }
                }))
            }
        ]
    };

    myChart.setOption(option);
}

window.addEventListener('resize', () => {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(() => {
        const activeMap = activeTab === 'market' ? marketCharts : stockCharts;
        activeMap.forEach(chart => {
            if (chart && !chart.isDisposed()) {
                chart.resize();
            }
        });
    }, 120);
});
