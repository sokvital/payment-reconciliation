const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM } = require('jsdom');

const root = path.resolve(__dirname, '../..');
const html = fs.readFileSync(path.join(root, 'static/index.html'), 'utf8');
const css = fs.readFileSync(path.join(root, 'static/style.css'), 'utf8');
const script = fs.readFileSync(path.join(root, 'static/app.js'), 'utf8');

async function waitFor(check) {
  for (let i = 0; i < 100; i++) {
    if (check()) return;
    await new Promise(resolve => setTimeout(resolve, 5));
  }
  throw new Error('Интерфейс не обновился вовремя');
}

function setup(options = {}) {
  const dom = new JSDOM(html, { url: 'http://localhost:8000/', runScripts: 'outside-only' });
  const { window } = dom;
  if (options.savedRequest) window.sessionStorage.setItem('topup-request', JSON.stringify(options.savedRequest));
  if (options.savedTopupId) window.sessionStorage.setItem('topup-id', String(options.savedTopupId));
  const style = window.document.createElement('style');
  style.textContent = css;
  window.document.head.append(style);
  let timer;
  window.setInterval = callback => { timer = callback; return 1; };
  const state = {
    failLedger: false,
    topupStatus: options.topupStatus || 'pending',
    stripeStatus: options.stripeStatus || 'succeeded',
    walletBalance: options.walletBalance || '2000',
    topupAmount: options.topupAmount || 1000,
    createCalls: 0,
    createRequests: [],
    failTopupRead: false,
    elementDestroyed: false,
    deferNextWallet: null,
    walletWaiting: false,
    orders: options.many ? Array.from({ length: 7 }, (_, i) => ({ id: i + 1, title: `Заказ ${i + 1}`, amount: '8000', currency: 'usd',
      status: 'pending', created_at: '2026-12-29T00:00:00Z' })) : [{ id: 1, title: 'Заказ', amount: '8000', currency: 'usd',
      status: 'pending', created_at: '2026-12-29T00:00:00Z' }],
    topups: [],
    ledger: [],
    runs: [{ id: 1, trigger_type: 'startup', status: 'completed', started_at: '2026-12-29T00:00:00Z',
      recovered: 0, total: 0, error: null, items: [] }],
  };
  if (options.many) {
    state.runs = Array.from({ length: 7 }, (_, i) => ({ id: 7 - i, trigger_type: 'scheduled', status: 'completed',
      started_at: '2026-12-29T00:00:00Z', recovered: 0, total: 0, error: null, items: [] }));
    state.topups = Array.from({ length: 7 }, (_, i) => ({ id: i + 1, amount: '1000', currency: 'usd', status: 'pending',
      created_at: '2026-12-29T00:00:00Z' }));
    state.ledger = Array.from({ length: 7 }, (_, i) => ({ id: i + 1, amount: '1000', currency: 'usd', topup_id: i + 1,
      created_at: '2026-12-29T00:00:00Z' }));
  }
  function response(data, status = 200, headers = {}) {
    return { ok: status < 400, status, headers: { get: name => headers[name] ?? null }, json: async () => data };
  }
  window.fetch = async (url, options = {}) => {
    if (url === '/api/wallet') {
      if (state.deferNextWallet) {
        const pendingWallet = state.deferNextWallet;
        state.deferNextWallet = null;
        state.walletWaiting = true;
        await pendingWallet;
      }
      return response({ balance_exact: state.walletBalance, currency: 'usd' });
    }
    if (url === '/api/orders/1/pay' && options.method === 'POST') return response(
      { detail: 'Недостаточно средств на балансе' }, 409, { 'X-Missing-Amount': '6000', 'X-Missing-Currency': 'usd' });
    if (url === '/api/topups' && options.method === 'POST') {
      state.createCalls++;
      state.createRequests.push(JSON.parse(options.body));
      return response({ id: 42, stripe_status: state.stripeStatus, publishable_key: 'test', client_secret: 'test' });
    }
    if (url === '/api/topups/42') return state.failTopupRead
      ? response({ detail: 'Ошибка получения статуса' }, 503)
      : response({ id: 42, stripe_status: state.stripeStatus, status: state.topupStatus, amount: state.topupAmount, currency: 'usd' });
    const parsed = new URL(url, 'http://localhost:8000/');
    if (['/api/orders', '/api/topups', '/api/ledger'].includes(parsed.pathname)) {
      if (parsed.pathname === '/api/ledger' && state.failLedger) return response({ detail: 'Ошибка базы' }, 503);
      const all = state[parsed.pathname.slice(5)];
      const before = parsed.searchParams.get('before_id');
      const start = before ? all.findIndex(item => item.id === Number(before)) + 1 : 0;
      const limit = Number(parsed.searchParams.get('limit') || 25);
      const items = all.slice(start, start + limit);
      return response({ items, next_before: start + limit < all.length ? items.at(-1).id : null });
    }
    if (parsed.pathname === '/api/reconciliation') {
      const before = parsed.searchParams.get('before_id');
      const items = before ? state.runs.filter(run => run.id < Number(before)) : state.runs;
      return response(items.slice(0, Number(parsed.searchParams.get('limit') || 10)));
    }
    const runItems = parsed.pathname.match(/^\/api\/reconciliation\/(\d+)\/items$/);
    if (runItems) {
      const run = state.runs.find(item => item.id === Number(runItems[1]));
      const offset = Number(parsed.searchParams.get('offset') || 0);
      const limit = Number(parsed.searchParams.get('limit') || 100);
      return response(run.items.slice(offset, offset + limit));
    }
    throw new Error(`Неожиданный запрос: ${url}`);
  };
  window.Stripe = () => ({
    elements: () => ({ create: () => ({ mount() {}, destroy() { state.elementDestroyed = true; } }) }),
    confirmPayment: async () => {
      state.stripeStatus = 'succeeded';
      state.topupStatus = 'succeeded';
      state.walletBalance = String(2000 + state.topupAmount);
      return {};
    },
  });
  window.eval(script);
  return { dom, window, state, tick: () => timer() };
}

test('парсер не падает на некорректной паре суррогатных символов', () => {
  const invalid = String.fromCharCode(0xdc00, 0xdc00);
  let dom;
  try {
    assert.doesNotThrow(() => { dom = new JSDOM(`<p>${invalid}</p>`); });
    assert.ok(dom.window.document.querySelector('p'));
  } finally { dom?.window.close(); }
});

test('при нехватке средств сумма показывается красным рядом с заказом', async t => {
  const { dom, window } = setup();
  t.after(() => dom.window.close());
  await waitFor(() => window.document.querySelector('#orders button'));
  window.document.querySelector('#orders button').click();
  await waitFor(() => window.document.querySelector('.order-error')?.textContent.includes('$60.00'));
  const error = window.document.querySelector('.order-error');
  assert.equal(error.textContent, 'Недостаточно средств. Не хватает $60.00.');
  assert.equal(window.getComputedStyle(error).color, 'rgb(186, 52, 69)');
  assert.equal(error.closest('tr').querySelector('.primary-cell').textContent, '№1 · Заказ');
});

test('обновление истории сообщает об успехе и не скрывает ошибки', async t => {
  const { dom, window, state } = setup();
  t.after(() => dom.window.close());
  await waitFor(() => window.document.querySelector('#orders button'));
  const button = window.document.querySelector('#refresh-history');
  button.click();
  await waitFor(() => window.document.querySelector('#history-message').textContent === 'Данные обновлены.');
  state.failLedger = true;
  button.click();
  await waitFor(() => window.document.querySelector('#history-message').textContent.includes('Не удалось обновить'));
});

test('сверки обновляются автоматически и раскрытые детали остаются открытыми', async t => {
  const { dom, window, state, tick } = setup();
  t.after(() => dom.window.close());
  await waitFor(() => window.document.querySelector('[data-run-id="1"]'));
  const original = window.document.querySelector('[data-run-id="1"]');
  original.open = true;
  state.runs = [
    { id: 2, trigger_type: 'scheduled', status: 'running', started_at: '2026-12-29T00:05:00Z', recovered: 0, total: 0, error: null, items: [] },
    { ...state.runs[0], status: 'partial' },
  ];
  tick();
  await waitFor(() => window.document.querySelector('[data-run-id="2"]'));
  const updated = window.document.querySelector('[data-run-id="1"]');
  assert.equal(updated.open, true);
  assert.match(updated.querySelector('summary').textContent, /ошибки или расхождения/);
  assert.equal(window.document.querySelector('#reload-runs'), null);
  assert.equal(window.document.querySelector('#reconciliation-section .panel-icon'), null);
  assert.equal(window.document.querySelector('.balance-card').classList.contains('h-100'), false);
});

test('кнопка обновления статуса скрывается после зачисления', async t => {
  const { dom, window, state, tick } = setup();
  t.after(() => dom.window.close());
  window.document.querySelector('#amount').value = '10.00';
  window.document.querySelector('#amount-form').dispatchEvent(new window.Event('submit', { bubbles: true, cancelable: true }));
  await waitFor(() => !window.document.querySelector('#refresh').hidden);
  state.stripeStatus = 'requires_payment_method';
  tick();
  await waitFor(() => window.document.querySelector('#refresh').hidden);
  state.stripeStatus = 'processing';
  tick();
  await waitFor(() => !window.document.querySelector('#refresh').hidden);
  state.stripeStatus = 'succeeded';
  state.topupStatus = 'succeeded';
  tick();
  await waitFor(() => window.document.querySelector('#refresh').hidden);
  assert.match(window.document.querySelector('#message').textContent, /зачислено/);
});

test('форма Stripe показывает сумму, после зачисления показывает результат и открывает новую форму только по кнопке', async t => {
  const { dom, window, state } = setup({ stripeStatus: 'requires_payment_method', topupAmount: 1234 });
  t.after(() => dom.window.close());
  const doc = window.document;
  doc.querySelector('#amount').value = '12.34';
  doc.querySelector('#amount-form').dispatchEvent(new window.Event('submit', { bubbles: true, cancelable: true }));
  await waitFor(() => !doc.querySelector('#payment-form').hidden);
  assert.equal(doc.querySelector('#payment-amount').textContent, 'Сумма пополнения: $12.34.');
  assert.match(doc.querySelector('#pay').textContent, /\$12\.34/);
  assert.equal(doc.querySelector('#amount-form').hidden, true);
  doc.querySelector('#payment-form').dispatchEvent(new window.Event('submit', { bubbles: true, cancelable: true }));
  await waitFor(() => doc.querySelector('#message').textContent.includes('зачислено'));
  assert.equal(doc.querySelector('#message').textContent, 'Пополнение $12.34 зачислено на баланс.');
  assert.equal(window.getComputedStyle(doc.querySelector('#message')).color, 'rgb(25, 135, 84)');
  assert.equal(doc.querySelector('#balance').textContent, '$32.34');
  assert.equal(doc.querySelector('#payment-form').hidden, true);
  assert.equal(doc.querySelector('#amount-form').hidden, true);
  assert.equal(doc.querySelector('#new-payment').hidden, false);
  doc.querySelector('#new-payment').click();
  assert.equal(doc.querySelector('#amount-form').hidden, false);
  assert.equal(doc.querySelector('#amount').value, '');
  assert.equal(doc.querySelector('#amount').readOnly, false);
  assert.equal(window.sessionStorage.getItem('topup-request'), null);
  assert.equal(window.sessionStorage.getItem('topup-id'), null);
  assert.equal(state.elementDestroyed, true);
});

test('после обновления страницы зачисленное пополнение показывается без формы и нового запроса', async t => {
  const savedRequest = { request_id: 'saved-request', amount: 1234 };
  const { dom, window, state } = setup({ savedRequest, savedTopupId: 42, topupAmount: 1234, walletBalance: '3234',
    topupStatus: 'succeeded', stripeStatus: 'succeeded' });
  t.after(() => dom.window.close());
  assert.equal(window.document.querySelector('#amount-form').hidden, true);
  await waitFor(() => window.document.querySelector('#message').textContent.includes('зачислено'));
  assert.equal(window.document.querySelector('#message').textContent, 'Пополнение $12.34 зачислено на баланс.');
  assert.equal(window.document.querySelector('#amount-form').hidden, true);
  assert.equal(window.document.querySelector('#payment-form').hidden, true);
  assert.equal(window.document.querySelector('#new-payment').hidden, false);
  assert.equal(window.document.querySelector('#refresh').hidden, true);
  assert.equal(window.document.querySelector('#balance').textContent, '$32.34');
  assert.equal(state.createCalls, 0);
});

test('старый сохранённый запрос восстанавливает статус с прежним идентификатором', async t => {
  const savedRequest = { request_id: 'old-request', amount: 1000 };
  const { dom, window, state } = setup({ savedRequest, topupStatus: 'succeeded', stripeStatus: 'succeeded' });
  t.after(() => dom.window.close());
  assert.equal(window.document.querySelector('#amount-form').hidden, true);
  await waitFor(() => window.document.querySelector('#message').textContent.includes('зачислено'));
  assert.equal(state.createCalls, 1);
  assert.deepEqual(state.createRequests[0], savedRequest);
  assert.equal(window.sessionStorage.getItem('topup-id'), '42');
  assert.equal(window.document.querySelector('#amount-form').hidden, true);
});

test('после обновления неоплаченный платёж можно продолжить с прежней суммой', async t => {
  const savedRequest = { request_id: 'saved-request', amount: 1234 };
  const { dom, window, state } = setup({ savedRequest, savedTopupId: 42, topupAmount: 1234,
    topupStatus: 'pending', stripeStatus: 'requires_payment_method' });
  t.after(() => dom.window.close());
  await waitFor(() => !window.document.querySelector('#amount-form').hidden);
  assert.equal(window.document.querySelector('#amount').value, '12.34');
  assert.equal(window.document.querySelector('#amount').readOnly, true);
  assert.equal(state.createCalls, 0);
  window.document.querySelector('#amount-form').dispatchEvent(new window.Event('submit', { bubbles: true, cancelable: true }));
  await waitFor(() => !window.document.querySelector('#payment-form').hidden);
  assert.match(window.document.querySelector('#payment-amount').textContent, /\$12\.34/);
  assert.equal(state.createCalls, 1);
});

test('после обновления отменённый платёж показывает результат и позволяет начать заново', async t => {
  const savedRequest = { request_id: 'saved-request', amount: 1000 };
  const { dom, window } = setup({ savedRequest, savedTopupId: 42, topupStatus: 'cancelled', stripeStatus: 'canceled' });
  t.after(() => dom.window.close());
  await waitFor(() => window.document.querySelector('#message').textContent.includes('отменён'));
  assert.equal(window.document.querySelector('#amount-form').hidden, true);
  assert.equal(window.document.querySelector('#payment-form').hidden, true);
  assert.equal(window.document.querySelector('#refresh').hidden, true);
  assert.equal(window.document.querySelector('#new-payment').hidden, false);
  window.document.querySelector('#new-payment').click();
  assert.equal(window.document.querySelector('#amount-form').hidden, false);
});

test('запаздывающий ответ не заменяет подтверждённый статус старым', async t => {
  const { dom, window, state, tick } = setup({ topupStatus: 'succeeded', stripeStatus: 'succeeded' });
  t.after(() => dom.window.close());
  await waitFor(() => window.document.querySelector('#balance').textContent === '$20.00');
  let release;
  state.deferNextWallet = new Promise(resolve => { release = resolve; });
  window.document.querySelector('#amount').value = '10.00';
  window.document.querySelector('#amount-form').dispatchEvent(new window.Event('submit', { bubbles: true, cancelable: true }));
  await waitFor(() => state.walletWaiting);
  state.topupStatus = 'pending';
  state.stripeStatus = 'processing';
  tick();
  release();
  await waitFor(() => window.document.querySelector('#message').textContent.includes('зачислено'));
  assert.equal(window.document.querySelector('#amount-form').hidden, true);
  assert.equal(window.document.querySelector('#refresh').hidden, true);
});

test('после обновления ожидающий платёж показывает ожидание, а ошибка статуса позволяет повторить проверку', async t => {
  const savedRequest = { request_id: 'saved-request', amount: 1000 };
  const { dom, window, state, tick } = setup({ savedRequest, savedTopupId: 42, stripeStatus: 'succeeded' });
  t.after(() => dom.window.close());
  await waitFor(() => window.document.querySelector('#message').textContent.includes('Ожидается зачисление'));
  assert.equal(window.document.querySelector('#amount-form').hidden, true);
  assert.equal(window.document.querySelector('#message').classList.contains('feedback-success'), false);
  state.failTopupRead = true;
  tick();
  await waitFor(() => window.document.querySelector('#message').textContent === 'Ошибка получения статуса');
  assert.equal(window.document.querySelector('#refresh').hidden, false);
  state.failTopupRead = false;
  state.topupStatus = 'succeeded';
  window.document.querySelector('#refresh').click();
  await waitFor(() => window.document.querySelector('#message').textContent.includes('зачислено'));
  assert.equal(window.document.querySelector('#refresh').hidden, true);
});

test('таблицы и сверки показывают пять записей и раскрывают остальные по запросу', async t => {
  const { dom, window, state, tick } = setup({ many: true });
  t.after(() => dom.window.close());
  await waitFor(() => window.document.querySelectorAll('#latest-runs .reconciliation-run').length === 5);
  await waitFor(() => window.document.querySelectorAll('#orders tr').length === 5);
  for (const id of ['orders', 'topups-history', 'ledger-history']) {
    assert.equal(window.document.querySelectorAll(`#${id} tr`).length, 5);
    const details = window.document.querySelector(`#${id}-pagination details`);
    assert.equal(details.open, false);
    details.open = true;
    await waitFor(() => window.document.querySelectorAll(`#${id} tr`).length === 7);
    assert.equal(window.document.querySelectorAll(`#${id} tr[hidden]`).length, 0);
    details.open = false;
    await waitFor(() => window.document.querySelectorAll(`#${id} tr[hidden]`).length === 2);
  }
  const older = window.document.querySelector('#older-runs');
  assert.equal(older.hidden, false);
  assert.equal(older.open, false);
  assert.equal(window.document.querySelectorAll('#older-runs-list .reconciliation-run').length, 0);
  older.open = true;
  await waitFor(() => window.document.querySelectorAll('#older-runs-list .reconciliation-run').length === 2);
  state.runs.unshift({ id: 8, trigger_type: 'scheduled', status: 'completed', started_at: '2026-12-29T00:05:00Z',
    recovered: 0, total: 0, error: null, items: [] });
  tick();
  await waitFor(() => window.document.querySelector('#latest-runs [data-run-id="8"]'));
  assert.equal(window.document.querySelectorAll('#latest-runs .reconciliation-run').length, 5);
  assert.equal(older.open, true);
  assert.equal(window.document.querySelectorAll('#older-runs-list .reconciliation-run').length, 3);
  assert.equal(window.document.querySelector('.account-chip').textContent.trim(), 'Тестовый покупатель');
  assert.equal(window.document.querySelector('.balance-symbol, .panel-icon'), null);
});

test('подробности сверки выводят операции порциями по пять', async t => {
  const { dom, window, state, tick } = setup();
  t.after(() => dom.window.close());
  await waitFor(() => window.document.querySelector('[data-run-id="1"]'));
  const items = Array.from({ length: 7 }, (_, i) => ({ topup_id: i + 1, stripe_payment_intent_id: `pi_${i}`,
    amount: 1000, currency: 'usd', outcome: 'recovered', details: null }));
  state.runs = [{ ...state.runs[0], total: 7, recovered: 7, items }];
  tick();
  await waitFor(() => window.document.querySelector('[data-run-id="1"] summary').textContent.includes('восстановлено: 7'));
  const run = window.document.querySelector('[data-run-id="1"]');
  assert.equal(run.open, false);
  run.open = true;
  assert.equal(run.querySelectorAll('li').length, 5);
  run.querySelector('button').click();
  await waitFor(() => run.querySelectorAll('li').length === 7);
  state.runs = [{ ...state.runs[0], status: 'partial' }];
  tick();
  await waitFor(() => window.document.querySelector('[data-run-id="1"] summary').textContent.includes('расхождения'));
  assert.equal(window.document.querySelector('[data-run-id="1"]').open, true);
  assert.equal(window.document.querySelectorAll('[data-run-id="1"] li').length, 7);
});
