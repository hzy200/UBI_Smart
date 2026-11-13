import { test } from 'node:test';
import assert from 'node:assert/strict';

import { cspMixin } from '../src/features/csp';
import {
  contextUsageFromMessages,
  estimateContextTokens,
  formatCount,
} from '../src/ui/format';

function view(contextUsage: Record<string, number | boolean> = {}) {
  const state: any = Object.create(cspMixin);
  state.contextUsage = {
    tokens: 0,
    chars: 0,
    beforeChars: 0,
    budgetChars: 0,
    budgetTokens: 0,
    reported: 0,
    trimmed: 0,
    escalated: false,
    ...contextUsage,
  };
  return state;
}

test('estimateContextTokens handles CJK and latin text', () => {
  assert.equal(estimateContextTokens('abcd'), 1);
  assert.equal(estimateContextTokens('中文'), 2);
  assert.equal(estimateContextTokens('中文abcd'), 3);
});

test('contextUsageFromMessages skips system rows and adds budgets', () => {
  const usage = contextUsageFromMessages(
    [
      { role: 'user', text: 'abcd' },
      { role: 'assistant', text: '中文' },
      { role: 'system', text: 'ignored' },
    ],
    60_000,
    0,
  );
  assert.equal(usage.chars, 6);
  assert.equal(usage.tokens, 3);
  assert.equal(usage.budgetChars, 60_000);
  assert.equal(usage.reported, 0);
});

test('formatCount compacts context counters', () => {
  assert.equal(formatCount(999), '999');
  assert.equal(formatCount(1234), '1.2k');
  assert.equal(formatCount(12345), '12k');
  assert.equal(formatCount(1_500_000), '1.5M');
});

test('context monitor prefers the token budget', () => {
  const state = view({
    tokens: 32000,
    chars: 96000,
    budgetTokens: 64000,
    budgetChars: 60000,
  });
  assert.equal(state.contextLabel, '上下文 32k / 64k tok（50%）');
  assert.equal(state.contextRatio, 0.5);
  assert.equal(state.contextHasBudget, true);
  assert.equal(state.contextClasses, '');
});

test('context monitor falls back to the char budget', () => {
  const state = view({
    tokens: 13000,
    chars: 48000,
    budgetChars: 60000,
    reported: 14100,
  });
  assert.equal(state.contextLabel, '上下文 48k / 60k 字符（80%）');
  assert.equal(state.contextRatio, 0.8);
  assert.match(state.contextClasses, /context-warn/);
  assert.match(state.contextTitle, /最近一次模型输入/);
});

test('context monitor marks near-full budgets as bad', () => {
  const state = view({ tokens: 980, chars: 59000, budgetChars: 60000 });
  assert.match(state.contextClasses, /context-bad/);
});

test('context monitor without a budget only shows tokens', () => {
  const state = view({ tokens: 850, chars: 2600 });
  assert.equal(state.contextLabel, '上下文 850 tok');
  assert.equal(state.contextHasBudget, false);
});

test('context monitor hides when there is no data', () => {
  assert.equal(view().contextLabel, '');
  assert.equal(view().contextTitle, '');
});
