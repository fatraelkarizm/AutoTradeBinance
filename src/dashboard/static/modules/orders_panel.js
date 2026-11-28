import { escapeHtml } from './html_utils.js?v=1.0';

const RESULT_CLASS = { TP: 'is-win', SL: 'is-loss', 'AI CLOSE': 'is-neutral', CLOSED: 'is-neutral' };
const VERDICT_CLASS = { executed: 'is-win', blocked: 'is-warn', error: 'is-loss' };

function sanitize(html) {
    return window.DOMPurify ? window.DOMPurify.sanitize(html) : html;
}

function setHtml(id, html) {
    const el = document.getElementById(id);
    if (el) el.innerHTML = sanitize(html);
}

function setText(id, text) {
    const el = document.getElementById(id);
    if (el) el.textContent = text;
}

function num(value) {
    const n = Number(value);
    return value === null || value === undefined || !Number.isFinite(n) ? null : n;
}

function usd(value, signed = true) {
    const n = num(value);
    if (n === null) return '—';
    const sign = signed && n > 0 ? '+' : (n < 0 ? '-' : '');
    return `${sign}$${Math.abs(n).toFixed(2)}`;
}

function pct(value) {
    const n = num(value);
    if (n === null) return '—';
    return `${n > 0 ? '+' : ''}${n.toFixed(2)}%`;
}

function price(value) {
    const n = num(value);
    if (n === null) return '—';
    const digits = n >= 1000 ? 2 : n >= 1 ? 4 : 6;
    return n.toLocaleString(undefined, { minimumFractionDigits: digits, maximumFractionDigits: digits });
}

function tone(value) {
    const n = num(value);
    if (n === null || n === 0) return '';
    return n > 0 ? 'is-up' : 'is-down';
}

function when(iso) {
    if (!iso) return '—';
    const date = new Date(iso);
    if (Number.isNaN(date.getTime())) return '—';
    return new Intl.DateTimeFormat(undefined, { dateStyle: 'short', timeStyle: 'medium' }).format(date);
}

function ago(iso) {
    const date = new Date(iso);
    if (!iso || Number.isNaN(date.getTime())) return '';
    return duration(Math.max((Date.now() - date.getTime()) / 1000, 0));
}

function duration(seconds) {
    const s = num(seconds);
    if (s === null) return '—';
    if (s < 60) return `${Math.round(s)}s`;
    if (s < 3600) return `${Math.floor(s / 60)}m ${Math.round(s % 60)}s`;
    if (s < 86400) return `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m`;
    return `${Math.floor(s / 86400)}d ${Math.floor((s % 86400) / 3600)}h`;
}

function coin(symbol) {
    return String(symbol || '').split('/')[0];
}

function chip(text, cls) {
    return `<span class="order-chip ${escapeHtml(cls || 'is-neutral')}">${escapeHtml(text)}</span>`;
}

function sideChip(side, leverage) {
    const isLong = String(side).toUpperCase() === 'LONG';
    const lev = num(leverage) && num(leverage) > 1 ? ` ${num(leverage)}x` : '';
    return chip(`${isLong ? 'LONG' : 'SHORT'}${lev}`, isLong ? 'is-win' : 'is-loss');
}

function renderMeta(data) {
    if (!data.available) {
        setText('orders-meta', data.error || 'Order data unavailable');
        return;
    }
    const mode = data.source === 'executor'
        ? `${String(data.mode || '').toUpperCase()} · ${String(data.market_type || '').toUpperCase()}`
        : 'PAPER (simulated, executor off)';
    const s = data.settings || {};
    const rules = [];
    if (num(s.margin_per_trade)) rules.push(`margin $${num(s.margin_per_trade)}`);
    if (num(s.leverage) && data.market_type === 'futures') rules.push(`${num(s.leverage)}x`);
    if (num(s.take_profit_usd)) rules.push(`TP +$${num(s.take_profit_usd)}`);
    if (num(s.max_loss_usd)) rules.push(`max loss $${num(s.max_loss_usd)}`);
    if (num(s.max_trades_per_day)) rules.push(`${num(s.trades_today) || 0}/${num(s.max_trades_per_day)} trades today`);
    const updated = new Intl.DateTimeFormat(undefined, { timeStyle: 'medium' }).format(new Date());
    setText('orders-meta', `${mode}${rules.length ? ' · ' + rules.join(' · ') : ''} · updated ${updated}`);
}

function renderSummary(data) {
    const s = data.summary || {};
    const openPnl = (data.open || []).reduce((acc, row) => acc + (num(row.unrealized_pnl) || 0), 0);
    const items = [
        ['Realized P&L', usd(s.total_pnl), tone(s.total_pnl)],
        ['Today', usd(s.today_pnl), tone(s.today_pnl)],
        ['Open P&L', (data.open || []).length ? usd(openPnl) : '—', tone(openPnl)],
        ['Win rate', num(s.win_rate) === null ? '—' : `${num(s.win_rate).toFixed(1)}%`, ''],
        ['Trades', `${s.trades || 0} (${s.wins || 0}W / ${s.losses || 0}L)`, ''],
        ['Fees paid', usd(s.fees, false), ''],
        ['Best / worst', `${usd(s.best)} / ${usd(s.worst)}`, ''],
        ['Wallet', num(s.balance) === null ? '—' : usd(s.balance, false), ''],
    ];
    setHtml('orders-summary', items.map(([label, value, cls]) => `
        <div class="stat-strip-item">
            <span class="stat-strip-label">${escapeHtml(label)}</span>
            <span class="stat-strip-value ${escapeHtml(cls)}">${escapeHtml(value)}</span>
        </div>`).join(''));
}

function renderOpen(data) {
    const rows = data.open || [];
    setText('orders-open-meta', rows.length ? `${rows.length} running` : 'Flat — waiting for the next AI signal');
    if (!rows.length) {
        setHtml('orders-open', `<div class="empty-state"><p class="empty-state-text">No open position right now</p></div>`);
        return;
    }
    setHtml('orders-open', rows.map((row) => {
        const status = row.status === 'RUNNING' ? chip('RUNNING', 'is-win') : chip(row.status || 'UNKNOWN', 'is-warn');
        const toTp = num(row.mark_price) && num(row.take_profit)
            ? Math.abs((row.take_profit - row.mark_price) / row.mark_price * 100) : null;
        const toSl = num(row.mark_price) && num(row.stop_loss)
            ? Math.abs((row.stop_loss - row.mark_price) / row.mark_price * 100) : null;
        return `
        <article class="order-card">
            <div class="order-card-head">
                <span class="order-coin">${escapeHtml(coin(row.symbol))}</span>
                ${sideChip(row.side, row.leverage)}
                ${status}
                <span class="order-card-pnl ${escapeHtml(tone(row.unrealized_pnl))}">
                    ${escapeHtml(usd(row.unrealized_pnl))}
                    <small>${escapeHtml(pct(row.roe_pct))}</small>
                </span>
            </div>
            <dl class="order-facts">
                <div><dt>Entry</dt><dd>${escapeHtml(price(row.entry_price))}</dd></div>
                <div><dt>Now</dt><dd>${escapeHtml(price(row.mark_price))}</dd></div>
                <div><dt>Take profit</dt><dd class="is-up">${escapeHtml(price(row.take_profit))}${toTp === null ? '' : ` <small>(${escapeHtml(toTp.toFixed(2))}% away)</small>`}</dd></div>
                <div><dt>Stop loss</dt><dd class="is-down">${escapeHtml(price(row.stop_loss))}${toSl === null ? '' : ` <small>(${escapeHtml(toSl.toFixed(2))}% away)</small>`}</dd></div>
                <div><dt>Size</dt><dd>${escapeHtml(String(row.quantity ?? '—'))} · margin ${escapeHtml(usd(row.margin, false))}</dd></div>
                <div><dt>Running for</dt><dd>${escapeHtml(ago(row.opened_at) || '—')}</dd></div>
            </dl>
        </article>`;
    }).join(''));
}

function renderHistory(data) {
    const rows = data.history || [];
    setText('orders-history-meta', rows.length ? `last ${rows.length} closed` : '');
    if (!rows.length) {
        setHtml('orders-history', `<div class="empty-state"><p class="empty-state-text">No closed trades yet</p></div>`);
        return;
    }
    setHtml('orders-history', `
        <table>
            <thead><tr>
                <th scope="col">Closed</th><th scope="col">Coin</th><th scope="col">Side</th>
                <th scope="col">Entry → exit</th><th scope="col">P&amp;L</th><th scope="col">ROE</th>
                <th scope="col">Result</th><th scope="col">Held</th>
            </tr></thead>
            <tbody>
            ${rows.map((row) => `
                <tr>
                    <td data-label="Closed" class="exp-when">${escapeHtml(when(row.closed_at))}</td>
                    <td data-label="Coin" class="order-coin">${escapeHtml(coin(row.symbol))}</td>
                    <td data-label="Side">${sideChip(row.side, row.leverage)}</td>
                    <td data-label="Entry → exit" class="mono">${escapeHtml(price(row.entry_price))} → ${escapeHtml(price(row.exit_price))}</td>
                    <td data-label="P&amp;L" class="mono ${escapeHtml(tone(row.pnl))}">${escapeHtml(usd(row.pnl))}</td>
                    <td data-label="ROE" class="mono ${escapeHtml(tone(row.roe_pct))}">${escapeHtml(pct(row.roe_pct))}</td>
                    <td data-label="Result">${chip(row.result, RESULT_CLASS[row.result])}</td>
                    <td data-label="Held">${escapeHtml(duration(row.duration_s))}</td>
                </tr>`).join('')}
            </tbody>
        </table>`);
}

const ORDER_SIGNALS = ['BUY', 'SELL', 'LONG', 'SHORT', 'CLOSE', 'UPDATE'];

function decisionOutcome(row) {
    const signal = String(row.signal || '').toUpperCase();
    if (row.error) return chip('ERROR', 'is-loss');
    if (row.guarded) return chip('VETOED', 'is-warn');
    if (row.intent_state) return chip(String(row.intent_state).toUpperCase(), row.intent_state === 'confirmed' ? 'is-win' : 'is-warn');
    if (signal === 'HOLD') return chip('NO ORDER', 'is-neutral');
    if (ORDER_SIGNALS.includes(signal) && row.action) return chip('SENT', 'is-win');
    return chip('NO RESULT', 'is-neutral');
}

function biasChip(bias) {
    const b = String(bias || '').toUpperCase();
    if (!b) return '<span class="order-reason">—</span>';
    return chip(b, b === 'LONG' ? 'is-win' : b === 'SHORT' ? 'is-loss' : 'is-neutral');
}

function dailyChip(trend) {
    const t = String(trend || '').toLowerCase();
    if (!t) return '<span class="order-reason">—</span>';
    return chip(t.toUpperCase(), t === 'bullish' ? 'is-win' : t === 'bearish' ? 'is-loss' : 'is-neutral');
}

function renderScan(data) {
    const scan = data.scan;
    const pairs = (data.pairs || []).map(coin).join(', ');
    if (!scan || !(scan.pairs || []).length) {
        setText('orders-scan-meta', pairs ? `Watching ${pairs}` : 'Single-pair mode');
        setText('orders-scan-summary', 'The first scan runs at the next candle close.');
        setHtml('orders-scan', '');
        return;
    }
    const selection = scan.selection || {};
    setText('orders-scan-meta', `${scan.pairs.length} pairs · ${scan.timeframe || ''} · scanned ${when(scan.scanned_at)}`);
    setText('orders-scan-summary', selection.summary
        ? `${selection.used_ai ? 'AI screener' : 'Score fallback'}: ${selection.summary}`
        : 'Ranked by the indicator score');
    setHtml('orders-scan', `
        <table>
            <thead><tr>
                <th scope="col">Coin</th><th scope="col">Score</th><th scope="col">ADX</th>
                <th scope="col">Daily</th><th scope="col">Volume</th><th scope="col">ATR</th><th scope="col">24h</th>
                <th scope="col">AI bias</th><th scope="col">Setup</th><th scope="col">AI note</th>
            </tr></thead>
            <tbody>
            ${scan.pairs.map((row) => {
                const f = row.features || {};
                return `
                <tr class="${row.ai_pick ? 'scan-pick' : ''}">
                    <td data-label="Coin" class="order-coin">${escapeHtml(coin(row.symbol))}${row.universe === 'gainer' ? ' <span class="order-chip is-warn">GAINER</span>' : ''}${row.ai_pick ? ' <span class="order-chip is-win">ANALYSING</span>' : ''}</td>
                    <td data-label="Score" class="mono">${num(row.score) === null || row.score < 0 ? '—' : escapeHtml(num(row.score).toFixed(0))}</td>
                    <td data-label="ADX" class="mono">${num(row.adx) === null ? '—' : escapeHtml(num(row.adx).toFixed(1))}</td>
                    <td data-label="Daily">${dailyChip(row.daily_trend)}</td>
                    <td data-label="Volume" class="mono">${num(row.volume_ratio) === null ? '—' : escapeHtml(`${num(row.volume_ratio).toFixed(2)}x`)}</td>
                    <td data-label="ATR" class="mono">${num(row.atr_pct) === null ? '—' : escapeHtml(`${num(row.atr_pct).toFixed(2)}%`)}</td>
                    <td data-label="24h" class="mono ${escapeHtml(tone(f.change_day_pct))}">${escapeHtml(pct(f.change_day_pct))}</td>
                    <td data-label="AI bias">${biasChip(row.ai_bias)}</td>
                    <td data-label="Setup" class="mono">${num(row.ai_quality) === null ? '—' : escapeHtml(num(row.ai_quality).toFixed(0))}</td>
                    <td data-label="AI note" class="order-reason">${escapeHtml(row.ai_reason || row.error || '')}</td>
                </tr>`;
            }).join('')}
            </tbody>
        </table>`);
}

function signalChip(signal) {
    const s = String(signal || '—').toUpperCase();
    const cls = ['LONG', 'BUY'].includes(s) ? 'is-win' : ['SHORT', 'SELL'].includes(s) ? 'is-loss' : 'is-neutral';
    return chip(s, cls);
}

function renderDecisions(data) {
    const rows = data.decisions || [];
    if (!rows.length) {
        setHtml('orders-decisions', `<div class="empty-state"><p class="empty-state-text">Waiting for the first analysis</p></div>`);
        return;
    }
    const holds = rows.filter((row) => String(row.signal).toUpperCase() === 'HOLD').length;
    setText('orders-decisions-meta', `last ${rows.length} analyses · ${holds} HOLD · ${rows.length - holds} trade signals`);
    setHtml('orders-decisions', `
        <table>
            <thead><tr>
                <th scope="col">Time</th><th scope="col">Coin</th><th scope="col">AI signal</th>
                <th scope="col">Outcome</th><th scope="col">Thinking time</th><th scope="col">AI cost</th>
            </tr></thead>
            <tbody>
            ${rows.map((row) => `
                <tr>
                    <td data-label="Time" class="exp-when">${escapeHtml(when(row.time))}</td>
                    <td data-label="Coin" class="order-coin">${escapeHtml(coin(row.symbol))}</td>
                    <td data-label="AI signal">${signalChip(row.signal)}</td>
                    <td data-label="Outcome">${decisionOutcome(row)}</td>
                    <td data-label="Thinking time" class="mono">${num(row.latency_s) === null ? '—' : escapeHtml(`${num(row.latency_s)}s`)}</td>
                    <td data-label="AI cost" class="mono">${num(row.cost_usd) === null ? '—' : escapeHtml(`$${num(row.cost_usd).toFixed(5)}`)}</td>
                </tr>`).join('')}
            </tbody>
        </table>`);
}

function renderEvents(data) {
    const rows = data.events || [];
    if (!rows.length) {
        const text = data.source === 'paper'
            ? 'Executor is off — events appear once live trading runs'
            : 'No orders sent yet';
        setHtml('orders-events', `<div class="empty-state"><p class="empty-state-text">${escapeHtml(text)}</p></div>`);
        return;
    }
    setHtml('orders-events', `
        <table>
            <thead><tr>
                <th scope="col">Time</th><th scope="col">Signal</th><th scope="col">Coin</th>
                <th scope="col">Verdict</th><th scope="col">Fill</th><th scope="col">Detail</th>
            </tr></thead>
            <tbody>
            ${rows.map((row) => `
                <tr>
                    <td data-label="Time" class="exp-when">${escapeHtml(when(row.time))}</td>
                    <td data-label="Signal">${escapeHtml(row.signal || '—')}</td>
                    <td data-label="Coin">${escapeHtml(coin(row.symbol))}</td>
                    <td data-label="Verdict">${chip(String(row.verdict || '—').toUpperCase(), VERDICT_CLASS[row.verdict])}</td>
                    <td data-label="Fill" class="mono">${num(row.price) === null ? '—' : `${escapeHtml(String(row.quantity))} @ ${escapeHtml(price(row.price))}`}</td>
                    <td data-label="Detail" class="order-reason">${escapeHtml(row.reason || '')}</td>
                </tr>`).join('')}
            </tbody>
        </table>`);
}

const MODE_TEXT = {
    normal: 'Watchlist pairs only. The AI screener is picky (quality floor and a small number of full analyses per candle).',
    aggressive: 'Scalping: also scans the biggest 24h gainers (perpetual futures) and lets more setups through to a full analysis.',
};

function renderMode(data) {
    const state = data.trading_mode;
    const buttons = document.querySelectorAll('#panel-orders-mode .mode-btn');
    if (!state) {
        setText('orders-mode-desc', 'Mode switch unavailable');
        buttons.forEach((btn) => { btn.disabled = true; });
        return;
    }
    buttons.forEach((btn) => {
        const active = btn.dataset.mode === state.mode;
        btn.classList.toggle('is-active', active);
        btn.setAttribute('aria-pressed', String(active));
        btn.disabled = false;
    });
    setText('orders-mode-desc', MODE_TEXT[state.mode] || '');
    const parts = [
        `Full analyses per candle: ${state.candidates}`,
        `quality floor: ${num(state.min_quality)}`,
        state.gainers ? `gainers: >${num(state.gainers_min_pct)}% 24h, up to ${num(state.gainers_max_pairs)} coins` : 'gainers: off',
    ];
    const since = state.changed_at ? ` · switched ${when(state.changed_at)}` : '';
    setText('orders-mode-status', `${parts.join(' · ')}${since}. A switch applies at once and never touches an open position.`);
}

async function switchMode(mode) {
    const buttons = document.querySelectorAll('#panel-orders-mode .mode-btn');
    if (mode === 'aggressive' && !window.confirm(
        'Switch to AGGRESSIVE scalping? The bot will also trade the coins pumping right now. They are very volatile: the fixed stop-loss can be hit by normal noise. Real money is at risk.')) {
        return;
    }
    buttons.forEach((btn) => { btn.disabled = true; });
    setText('orders-mode-status', 'Switching…');
    try {
        const response = await fetch('/api/mode', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ mode }),
        });
        const body = await response.json();
        if (!response.ok) throw new Error(body.error || `HTTP ${response.status}`);
    } catch (e) {
        setText('orders-mode-status', `Could not switch: ${e.message}`);
    }
    await updateOrdersPanel();
}

export async function updateOrdersPanel() {
    if (!document.getElementById('tab-orders')) return;
    try {
        const response = await fetch('/api/orders/activity?limit=100', { cache: 'no-store' });
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        const data = await response.json();
        renderMeta(data);
        renderMode(data);
        renderSummary(data);
        renderScan(data);
        renderOpen(data);
        renderDecisions(data);
        renderHistory(data);
        renderEvents(data);
    } catch (e) {
        setText('orders-meta', `Could not load orders: ${e.message}`);
    }
}

export function initOrdersPanel() {
    document.querySelectorAll('#panel-orders-mode .mode-btn').forEach((btn) => {
        btn.addEventListener('click', () => {
            if (!btn.classList.contains('is-active')) switchMode(btn.dataset.mode);
        });
    });
    updateOrdersPanel();
}
