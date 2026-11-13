/* 纯展示格式化与 Markdown 渲染。 */

export function escapeHtml(text) {
  return String(text || '')
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;')
    .replaceAll("'", '&#39;');
}

export function relativeSessionTime(value) {
  const timestamp = Date.parse(String(value || ''));
  if (!Number.isFinite(timestamp)) return '';
  const minutes = Math.floor(
    Math.max(0, Date.now() - timestamp) / 60_000,
  );
  if (minutes < 1) return 'now';
  if (minutes < 60) return `${minutes}m`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours}h`;
  const days = Math.floor(hours / 24);
  if (days < 7) return `${days}d`;
  const weeks = Math.floor(days / 7);
  if (weeks < 5) return `${weeks}w`;
  return `${Math.floor(days / 30)}mo`;
}

export function estimateContextTokens(text) {
  const source = String(text || '');
  let cjk = 0;
  for (const char of source) {
    const code = char.codePointAt(0) || 0;
    if (
      (code >= 0x3400 && code <= 0x9fff)
      || (code >= 0xf900 && code <= 0xfaff)
    ) cjk += 1;
  }
  const rest = source.length - cjk;
  return cjk + Math.ceil(rest / 4);
}

export function contextUsageFromMessages(
  messages,
  budgetChars = 0,
  budgetTokens = 0,
) {
  let chars = 0;
  let tokens = 0;
  for (const message of messages || []) {
    if (!message || message.role === 'system') continue;
    const text = String(message.text || '');
    chars += text.length;
    tokens += estimateContextTokens(text);
  }
  return {
    tokens,
    chars,
    beforeChars: chars,
    budgetChars: Number(budgetChars || 0),
    budgetTokens: Number(budgetTokens || 0),
    reported: 0,
    trimmed: 0,
    escalated: false,
  };
}

export function formatCount(value) {
  const number = Number(value || 0);
  if (!Number.isFinite(number) || number <= 0) return '0';
  if (number < 1000) return String(Math.round(number));
  if (number < 1_000_000) {
    return `${(number / 1000).toFixed(number < 10_000 ? 1 : 0)}k`;
  }
  return `${(number / 1_000_000).toFixed(1)}M`;
}

export function formatDuration(ms) {
  const value = Number(ms || 0);
  if (!value) return '';
  if (value < 1000) return `${value}ms`;
  return `${(value / 1000).toFixed(1)}s`;
}

export function formatTokens(input, output) {
  const inTokens = Number(input || 0);
  const outTokens = Number(output || 0);
  if (!inTokens && !outTokens) return '';
  return `${inTokens} in / ${outTokens} out tokens`;
}

export function renderMarkdown(text) {
  const source = String(text || '');
  if (!source) return '';
  try {
    if (window.marked && window.DOMPurify) {
      return window.DOMPurify.sanitize(window.marked.parse(source), {
        USE_PROFILES: { html: true },
      });
    }
  } catch (e) { /* 降级为纯文本 */ }
  return escapeHtml(source);
}
