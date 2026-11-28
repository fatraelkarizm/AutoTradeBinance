
import { escapeHtml } from './html_utils.js?v=1.0';
let cachedPrompt = null;
let cachedResponse = null;

export async function updateLogs() {
    await updatePromptTab();
    await updateResponseTab();
}

export async function updatePromptTab() {
    const viewer = document.getElementById('prompt-viewer');
    const meta = document.getElementById('prompt-meta');
    if (!viewer) return;
    try {
        const response = await fetch('/api/monitor/last_prompt');
        const data = await response.json();
        const content = data.prompt || 'No prompt available';
        const timestamp = data.timestamp ? new Intl.DateTimeFormat(navigator.language, { dateStyle: 'short', timeStyle: 'short' }).format(new Date(data.timestamp)) : 'N/A';
        const source = data.source === 'disk' ? '💾 From disk' : '🧠 From memory';
        if (meta) meta.textContent = `${source} | ${timestamp}`;
        if (content && window.marked && window.DOMPurify) {
            viewer.innerHTML = DOMPurify.sanitize(marked.parse(content));
            viewer.classList.remove('prompt-content', 'code-block');
            viewer.classList.add('console-content');
        } else {
            viewer.textContent = content;
        }
        cachedPrompt = content;
    } catch (e) {
        viewer.textContent = "Error fetching prompt: " + e.message;
    }
}

export async function updateResponseTab() {
    const viewer = document.getElementById('response-viewer');
    const meta = document.getElementById('response-meta');
    if (!viewer) return;
    try {
        const response = await fetch('/api/monitor/last_response');
        const data = await response.json();
        const content = data.response || 'No response available';
        const timestamp = data.timestamp ? new Intl.DateTimeFormat(navigator.language, { dateStyle: 'short', timeStyle: 'short' }).format(new Date(data.timestamp)) : 'N/A';
        const source = data.source === 'disk' ? '💾 From disk' : '🧠 From memory';
        if (meta) meta.textContent = `${source} | ${timestamp}`;
        if (content && window.marked) {
            let processed = content;
            processed = processed.replace(/```json[\s\S]*?```/g, '');
            processed = processed.replace(/\n*\{\s*"analysis"[\s\S]*?\n\}\s*$/g, '');
            processed = processed.replace(/⚠️\s*([^.]+\.\s*)/g, '<div class="warning-banner">⚠️ $1</div>');
            processed = processed.replace(/\n{3,}/g, '\n\n');
            if (window.DOMPurify) {
                viewer.innerHTML = DOMPurify.sanitize(marked.parse(processed.trim()));
            } else {
                console.warn('DOMPurify not loaded. Rendering as safe text.');
                viewer.textContent = processed.trim();
            }
        } else {
            if (window.DOMPurify) {
                viewer.innerHTML = DOMPurify.sanitize(`<pre style="white-space: pre-wrap; margin: 0;">${escapeHtml(content)}</pre>`);
            } else {
                viewer.textContent = content;
            }
        }
        cachedResponse = content;
        renderDecisionCard(data.decision, content, data.timestamp);
    } catch (e) {
        viewer.textContent = "Error fetching response: " + e.message;
    }
}

function numberOrNull(value) {
    const n = Number(value);
    return value === null || value === undefined || value === '' || !Number.isFinite(n) ? null : n;
}

function formatPrice(value) {
    const n = numberOrNull(value);
    if (n === null) return '—';
    const digits = n >= 1000 ? 2 : n >= 1 ? 4 : 6;
    return n.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: digits });
}

function plainText(markdown) {
    return String(markdown || '').replace(/\*\*|__|`|\*/g, '').replace(/\s+/g, ' ').trim();
}

function extractSection(text, number, label) {
    const pattern = new RegExp(`^\\s*${number}[).]\\s*${label}:?\\s*([\\s\\S]*?)(?=^\\s*\\d{1,2}[).]\\s*[A-Z][A-Z /&-]+:|\`\`\`|$(?![\\s\\S]))`, 'mi');
    const match = String(text || '').match(pattern);
    return match ? plainText(match[1]) : '';
}

function extractRrCheck(text) {
    const match = String(text || '').match(/RR_CHECK\s+side=(\w+)\s+entry=([\d.]+)\s+SL=([\d.]+)\s+TP=([\d.]+).*?R\/R=([\d.]+)/i);
    if (!match) return null;
    return { side: match[1].toUpperCase(), entry: match[2], stop_loss: match[3], take_profit: match[4], rr: match[5] };
}

function signalClass(signal) {
    const s = String(signal || '').toUpperCase();
    if (['BUY', 'LONG'].includes(s)) return 'is-long';
    if (['SELL', 'SHORT'].includes(s)) return 'is-short';
    if (['CLOSE', 'CLOSE_LONG', 'CLOSE_SHORT'].includes(s)) return 'is-close';
    return 'is-hold';
}

function signalHeadline(signal) {
    const s = String(signal || '').toUpperCase();
    if (['BUY', 'LONG'].includes(s)) return 'Open a long position';
    if (['SELL', 'SHORT'].includes(s)) return 'Open a short position';
    if (s === 'UPDATE') return 'Adjust stop-loss / take-profit';
    if (s.startsWith('CLOSE')) return 'Close the position';
    return 'Stay flat — no trade this candle';
}

function levelCell(label, value, cls = '') {
    return `<div class="decision-level ${escapeHtml(cls)}"><span>${escapeHtml(label)}</span><strong>${escapeHtml(value)}</strong></div>`;
}

function renderDecisionCard(decision, text, timestamp) {
    const card = document.getElementById('response-summary');
    if (!card) return;
    const analysis = decision && typeof decision === 'object' ? decision : {};
    const decisionLine = extractSection(text, 12, 'DECISION');
    const nextLine = extractSection(text, 13, 'EXECUTION NOTE');
    const rrCheck = extractRrCheck(text);
    let signal = analysis.signal || (decisionLine.match(/^(HOLD|BUY|SELL|LONG|SHORT|CLOSE|UPDATE)\b/i) || [])[1] || '';
    signal = String(signal || 'HOLD').toUpperCase();
    if (!text || text === 'No response available' || text === 'No response received yet.') {
        card.innerHTML = DOMPurify.sanitize('<div class="empty-state"><p class="empty-state-text">No analysis yet — the first one runs at the next candle close</p></div>');
        return;
    }

    const confidence = numberOrNull(analysis.confidence);
    const trend = analysis.trend || {};
    const rawReason = plainText(analysis.reasoning) || decisionLine.replace(/^(HOLD|BUY|SELL|LONG|SHORT|CLOSE|UPDATE)\s*[—–-]\s*/i, '');
    const reasoning = rawReason ? rawReason.charAt(0).toUpperCase() + rawReason.slice(1) : '';
    const isTrade = ['BUY', 'SELL', 'LONG', 'SHORT', 'UPDATE'].includes(signal);
    const levels = isTrade
        ? { entry: analysis.entry_price, stop_loss: analysis.stop_loss, take_profit: analysis.take_profit, rr: analysis.risk_reward_ratio }
        : rrCheck;
    const keyLevels = analysis.key_levels || {};
    const factors = analysis.confluence_factors || {};
    const factorRows = [
        ['Trend alignment', factors.trend_alignment],
        ['Momentum', factors.momentum_strength],
        ['Volume support', factors.volume_support],
        ['Pattern quality', factors.pattern_quality],
        ['Support / resistance', factors.support_resistance_strength],
    ].filter(([, v]) => numberOrNull(v) !== null);
    const when = timestamp ? new Intl.DateTimeFormat(undefined, { dateStyle: 'short', timeStyle: 'short' }).format(new Date(timestamp)) : '';

    const html = `
        <div class="decision-head">
            <span class="decision-signal ${signalClass(signal)}">${escapeHtml(signal)}</span>
            <div class="decision-title">
                <h3>${escapeHtml(signalHeadline(signal))}</h3>
                <p>${escapeHtml([
                    trend.direction ? `Trend ${String(trend.direction).toLowerCase()}` : '',
                    numberOrNull(trend.strength_primary) !== null ? `ADX ${Math.round(trend.strength_primary)}` : '',
                    when,
                ].filter(Boolean).join(' · '))}</p>
            </div>
            ${confidence === null ? '' : `
            <div class="decision-confidence" aria-label="Confidence ${escapeHtml(String(confidence))} percent">
                <span>Confidence</span>
                <strong>${escapeHtml(String(Math.round(confidence)))}%</strong>
                <meter min="0" max="100" low="40" high="70" optimum="100" value="${escapeHtml(String(confidence))}"></meter>
            </div>`}
        </div>
        <div class="decision-body">
            <div class="decision-block">
                <h4>Why</h4>
                <p>${escapeHtml(reasoning || 'No reasoning returned.')}</p>
            </div>
            ${nextLine ? `
            <div class="decision-block">
                <h4>${isTrade ? 'How it will be managed' : 'What would make it trade'}</h4>
                <p>${escapeHtml(nextLine)}</p>
            </div>` : ''}
        </div>
        ${levels ? `
        <div class="decision-levels-wrap">
            <h4>${isTrade ? 'Order levels' : `Levels it considered (${escapeHtml(levels.side || 'hypothetical')}, not traded)`}</h4>
            <div class="decision-levels">
                ${levelCell('Entry', formatPrice(levels.entry))}
                ${levelCell('Stop loss', formatPrice(levels.stop_loss), 'is-down')}
                ${levelCell('Take profit', formatPrice(levels.take_profit), 'is-up')}
                ${levelCell('Reward : risk', numberOrNull(levels.rr) === null ? '—' : `${Number(levels.rr).toFixed(2)} : 1`)}
            </div>
        </div>` : ''}
        ${(keyLevels.support || []).length || (keyLevels.resistance || []).length ? `
        <div class="decision-levels-wrap">
            <h4>Key levels</h4>
            <div class="decision-keylevels">
                <div><span>Resistance</span><strong class="is-down">${escapeHtml((keyLevels.resistance || []).map(formatPrice).join('  ·  ') || '—')}</strong></div>
                <div><span>Support</span><strong class="is-up">${escapeHtml((keyLevels.support || []).map(formatPrice).join('  ·  ') || '—')}</strong></div>
            </div>
        </div>` : ''}
        ${factorRows.length ? `
        <div class="decision-levels-wrap">
            <h4>How strong the setup looked</h4>
            <div class="decision-factors">
                ${factorRows.map(([label, value]) => `
                <div class="decision-factor">
                    <span>${escapeHtml(label)}</span>
                    <meter min="0" max="100" low="40" high="70" optimum="100" value="${escapeHtml(String(value))}"></meter>
                    <strong>${escapeHtml(String(Math.round(value)))}</strong>
                </div>`).join('')}
            </div>
        </div>` : ''}`;
    card.innerHTML = window.DOMPurify ? DOMPurify.sanitize(html) : html;
}

window.copyPromptContent = function() {
    if (!cachedPrompt) return;
    navigator.clipboard.writeText(cachedPrompt).then(() => {
        flashCopyButton('prompt');
    }).catch(err => console.error('Failed to copy:', err));
};

window.copyResponseContent = function() {
    if (!cachedResponse) return;
    navigator.clipboard.writeText(cachedResponse).then(() => {
        flashCopyButton('response');
    }).catch(err => console.error('Failed to copy:', err));
};

function flashCopyButton(type) {
    const btn = document.getElementById(`btn-copy-${type}`);
    if (btn) {
        const originalHTML = btn.innerHTML;
        const originalAria = btn.getAttribute('aria-label');

        btn.innerHTML = `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"/></svg>Copied!`;
        btn.setAttribute('aria-label', 'Copied successfully');
        btn.style.background = 'var(--accent-success)';
        btn.disabled = true;

        let announcer = document.getElementById('a11y-announcer');
        if (!announcer) {
            announcer = document.createElement('div');
            announcer.id = 'a11y-announcer';
            announcer.setAttribute('aria-live', 'polite');
            announcer.className = 'sr-only';
            announcer.style.cssText = 'position:absolute;width:1px;height:1px;padding:0;margin:-1px;overflow:hidden;clip:rect(0,0,0,0);white-space:nowrap;border:0;';
            document.body.appendChild(announcer);
        }
        announcer.textContent = '';
        setTimeout(() => {
            announcer.textContent = 'Copied to clipboard';
        }, 50);

        setTimeout(() => {
            btn.innerHTML = DOMPurify.sanitize(originalHTML);
            if (originalAria) {
                btn.setAttribute('aria-label', originalAria);
            } else {
                btn.removeAttribute('aria-label');
            }
            btn.style.background = '';
            btn.disabled = false;
        }, 1500);
    }
}
