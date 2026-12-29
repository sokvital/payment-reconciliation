const amountForm = document.querySelector('#amount-form');
const paymentForm = document.querySelector('#payment-form');
const amountInput = document.querySelector('#amount');
const message = document.querySelector('#message');
const statusText = document.querySelector('#payment-status');
const refreshButton = document.querySelector('#refresh');
const newButton = document.querySelector('#new-payment');
const reconciliationMessage = document.querySelector('#reconciliation-message');
const paymentAmount = document.querySelector('#payment-amount');
let stripe;
let elements;
let paymentElement;
let topupId;
let lastTopupState;
let restoringTopup = false;
const PAGE_SIZE = 5;

async function api(url, options) {
  const response = await fetch(url, options);
  const data = await response.json();
  if (!response.ok) {
    const error = new Error(typeof data.detail === 'string' ? data.detail : 'Проверьте введённые данные');
    error.status = response.status;
    error.missingAmount = response.headers.get('X-Missing-Amount');
    error.missingCurrency = response.headers.get('X-Missing-Currency');
    throw error;
  }
  return data;
}

function minorUnits(value, minimum = 50) {
  const match = value.trim().replace(',', '.').match(/^(\d{1,6})(?:\.(\d{1,2}))?$/);
  if (!match) throw new Error('Укажите сумму с точностью до двух знаков после запятой.');
  const amount = Number(match[1]) * 100 + Number((match[2] || '').padEnd(2, '0'));
  if (amount < minimum || amount > 99999999) throw new Error(`Укажите сумму от $${minimum === 1 ? '0.01' : '0.50'} до $999999.99.`);
  return amount;
}

function formatMoney(value, currency = 'usd') {
  const units = BigInt(value);
  const sign = units < 0n ? '-' : '';
  const absolute = units < 0n ? -units : units;
  const symbol = currency === 'usd' ? '$' : `${currency.toUpperCase()} `;
  return `${sign}${symbol}${absolute / 100n}.${String(absolute % 100n).padStart(2, '0')}`;
}

function paymentMessage(text, success = false) {
  message.textContent = text;
  message.classList.toggle('feedback-success', success);
}

async function showBalance() {
  try {
    const wallet = await api('/api/wallet');
    document.querySelector('#balance').textContent = formatMoney(wallet.balance_exact, wallet.currency);
    return true;
  } catch (error) { paymentMessage(error.message); return false; }
}

async function showStatus() {
  if (!topupId) return;
  const requestedId = topupId;
  try {
    const topup = await api(`/api/topups/${requestedId}`);
    if (topupId !== requestedId) return;
    if (lastTopupState === 'succeeded' && topup.status !== 'succeeded') return;
    const stateChanged = lastTopupState !== topup.status;
    lastTopupState = topup.status;
    refreshButton.hidden = !(['pending', 'processing'].includes(topup.status) &&
      ['processing', 'requires_confirmation', 'requires_action', 'requires_capture', 'succeeded'].includes(topup.stripe_status));
    const labels = {succeeded: 'платёж подтверждён', processing: 'обрабатывается', requires_payment_method: 'ожидает данные карты', requires_action: 'требуется подтверждение', canceled: 'отменён'};
    statusText.textContent = `Stripe: ${labels[topup.stripe_status] || topup.stripe_status || 'ожидается создание'}. Статус пополнения в магазине: ${topup.status}.`;
    const balanceUpdated = await showBalance();
    if (topupId !== requestedId) return;
    if (topup.status === 'cancelled' || topup.stripe_status === 'canceled') {
      amountForm.hidden = true;
      paymentForm.hidden = true;
      refreshButton.hidden = true;
      newButton.hidden = false;
      if (balanceUpdated) paymentMessage('Платёж отменён. Можно начать новое пополнение.');
    } else if (topup.stripe_status === 'succeeded' || topup.status === 'succeeded') {
      amountForm.hidden = true;
      paymentForm.hidden = true;
      newButton.hidden = false;
    } else if (!elements) {
      amountForm.hidden = false;
      if (balanceUpdated) paymentMessage('Нажмите «Перейти к оплате», чтобы продолжить предыдущий запрос.');
    }
    if (topup.status === 'succeeded' && balanceUpdated) {
      paymentMessage(`Пополнение ${formatMoney(topup.amount, topup.currency)} зачислено на баланс.`, true);
    } else if (topup.stripe_status === 'succeeded' && balanceUpdated) {
      paymentMessage('Платёж подтверждён Stripe. Ожидается зачисление на баланс.');
    }
    if (stateChanged) await refreshHistory();
  } catch (error) {
    if (topupId === requestedId) {
      paymentMessage(error.message);
      refreshButton.hidden = false;
    }
  }
}

amountForm.addEventListener('submit', async (event) => {
  event.preventDefault();
  const button = document.querySelector('#prepare');
  try {
    const amount = minorUnits(amountInput.value);
    let request = JSON.parse(sessionStorage.getItem('topup-request') || 'null');
    if (request && request.amount !== amount) throw new Error('Для повтора используйте прежнюю сумму.');
    if (!request) {
      request = {request_id: crypto.randomUUID(), amount};
      sessionStorage.setItem('topup-request', JSON.stringify(request));
    }
    button.disabled = true;
    amountInput.readOnly = true;
    paymentMessage('Подготавливаем платёж…');
    const result = await api('/api/topups', {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(request),
    });
    topupId = result.id;
    sessionStorage.setItem('topup-id', String(topupId));
    if (result.stripe_status === 'succeeded') {
      amountForm.hidden = true;
      paymentMessage('Платёж подтверждён Stripe.');
      await showStatus();
      return;
    }
    if (!window.Stripe) throw new Error('Не удалось загрузить форму Stripe. Проверьте доступ к js.stripe.com.');
    stripe = Stripe(result.publishable_key);
    elements = stripe.elements({clientSecret: result.client_secret});
    paymentElement = elements.create('payment');
    paymentElement.mount('#payment-element');
    paymentAmount.textContent = `Сумма пополнения: ${formatMoney(amount)}.`;
    document.querySelector('#pay').textContent = `Оплатить ${formatMoney(amount)} тестовой картой`;
    paymentForm.hidden = false;
    amountForm.hidden = true;
    paymentMessage('');
    await showStatus();
  } catch (error) { paymentMessage(error.message); }
  finally { button.disabled = false; }
});

paymentForm.addEventListener('submit', async (event) => {
  event.preventDefault();
  const button = document.querySelector('#pay');
  button.disabled = true;
  paymentMessage('Проверяем платёж…');
  try {
    const result = await stripe.confirmPayment({elements, confirmParams: {return_url: window.location.origin + '/'}, redirect: 'if_required'});
    paymentMessage(result.error ? result.error.message : 'Результат подтверждения получен от Stripe.');
    await showStatus();
  } catch (_) { paymentMessage('Не удалось проверить платёж. Обновите статус.'); }
  finally { button.disabled = false; }
});

async function restoreTopup(request) {
  if (restoringTopup) return;
  restoringTopup = true;
  try {
    const result = await api('/api/topups', {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(request),
    });
    const current = JSON.parse(sessionStorage.getItem('topup-request') || 'null');
    if (!current || current.request_id !== request.request_id) return;
    topupId = result.id;
    sessionStorage.setItem('topup-id', String(topupId));
    await showStatus();
  } catch (error) {
    const current = JSON.parse(sessionStorage.getItem('topup-request') || 'null');
    if (current && current.request_id === request.request_id) {
      paymentMessage(error.message);
      refreshButton.hidden = false;
    }
  } finally { restoringTopup = false; }
}

refreshButton.addEventListener('click', () => {
  const request = JSON.parse(sessionStorage.getItem('topup-request') || 'null');
  if (topupId) showStatus();
  else if (request) restoreTopup(request);
});
newButton.addEventListener('click', () => {
  sessionStorage.removeItem('topup-request');
  sessionStorage.removeItem('topup-id');
  topupId = undefined;
  lastTopupState = undefined;
  paymentElement?.destroy();
  paymentElement = undefined;
  elements = undefined;
  stripe = undefined;
  paymentForm.hidden = true;
  amountForm.reset();
  amountInput.readOnly = false;
  amountForm.hidden = false;
  refreshButton.hidden = true;
  newButton.hidden = true;
  statusText.textContent = '';
  paymentMessage('');
});

const runNodes = new Map();
const runExtraItems = new Map();
let loadingRuns = false;
let runsInitialized = false;
let olderRunsFetched = false;
let olderRunsHaveMore = false;
let loadingOlderRuns = false;

function reconciliationRun(run, previous) {
  const statusLabels = {completed: 'завершена', partial: 'есть ошибки или расхождения', failed: 'ошибка', running: 'выполняется'};
  const outcomeLabels = {recovered: 'восстановлено', already_applied: 'уже зачислено', pending: 'ожидает оплаты', mismatch: 'расхождение', error: 'ошибка'};
  const triggerLabels = {manual: 'вручную', scheduled: 'автоматически', startup: 'при запуске'};
  const block = document.createElement('details');
  block.className = 'reconciliation-run';
  block.dataset.runId = String(run.id);
  block.dataset.snapshot = JSON.stringify(run);
  block.open = previous?.open || false;
  const title = document.createElement('summary');
  title.textContent = `№${run.id} · ${new Date(run.started_at).toLocaleString('ru-RU')} · ${statusLabels[run.status] || run.status} · восстановлено: ${run.recovered}`;
  block.append(title);
  const content = document.createElement('div');
  content.className = 'reconciliation-details';
  const description = document.createElement('p');
  description.textContent = `Запуск: ${triggerLabels[run.trigger_type] || run.trigger_type}. Операций в результате: ${run.total}.`;
  content.append(description);
  if (run.error) {
    const error = document.createElement('p');
    error.textContent = run.error;
    content.append(error);
  }
  const list = document.createElement('ul');
  const appendItems = (items) => {
    for (const item of items) {
      const li = document.createElement('li');
      const amount = item.amount == null ? '' : ` · ${formatMoney(item.amount, item.currency)}`;
      li.textContent = `Пополнение ${item.topup_id ?? 'не найдено'}${amount}: ${outcomeLabels[item.outcome] || item.outcome}${item.details ? ` (${item.details})` : ''}`;
      list.append(li);
    }
  };
  const initialItems = run.items.slice(0, PAGE_SIZE);
  const known = new Set(initialItems.map(item => item.stripe_payment_intent_id));
  const extras = (runExtraItems.get(run.id) || []).filter(item => !known.has(item.stripe_payment_intent_id));
  appendItems([...initialItems, ...extras]);
  if (initialItems.length || extras.length) content.append(list);
  let offset = initialItems.length + extras.length;
  if (run.total > offset) {
    const more = document.createElement('button');
    more.type = 'button';
    more.className = 'btn btn-outline-secondary btn-sm mb-3';
    more.textContent = 'Показать ещё';
    more.addEventListener('click', async () => {
      more.disabled = true;
      try {
        const items = await api(`/api/reconciliation/${run.id}/items?offset=${offset}&limit=${PAGE_SIZE}`);
        appendItems(items);
        runExtraItems.set(run.id, [...extras, ...items]);
        extras.push(...items);
        offset += items.length;
        if (offset >= run.total || !items.length) more.remove();
      } catch (error) { reconciliationMessage.textContent = error.message; }
      finally { more.disabled = false; }
    });
    content.append(more);
  }
  block.append(content);
  return block;
}

async function showRuns() {
  if (loadingRuns) return;
  loadingRuns = true;
  try {
    const runs = await api(`/api/reconciliation?limit=${PAGE_SIZE + 1}`);
    const latest = document.querySelector('#latest-runs');
    const older = document.querySelector('#older-runs-list');
    const olderDetails = document.querySelector('#older-runs');
    let newlyRecovered = false;
    for (const [index, run] of runs.slice(0, PAGE_SIZE).entries()) {
      const previous = runNodes.get(run.id);
      let block = previous;
      if (previous?.dataset.snapshot !== JSON.stringify(run)) {
        if (runsInitialized && run.recovered > 0 && (!previous || JSON.parse(previous.dataset.snapshot).recovered < run.recovered)) newlyRecovered = true;
        block = reconciliationRun(run, previous);
        if (previous) previous.replaceWith(block);
        runNodes.set(run.id, block);
      }
      if (latest.children[index] !== block) latest.insertBefore(block, latest.children[index] || null);
    }
    while (latest.children.length > PAGE_SIZE) {
      older.prepend(latest.lastElementChild);
    }
    if (!olderRunsFetched) olderRunsHaveMore = runs.length > PAGE_SIZE;
    olderDetails.hidden = !older.children.length && !olderRunsHaveMore;
    document.querySelector('#more-runs').hidden = !olderRunsHaveMore;
    runsInitialized = true;
    if (newlyRecovered) {
      await Promise.all([showBalance(), showPage('topups', '#topups-history', topupElement),
        showPage('ledger', '#ledger-history', ledgerElement)]);
    }
  } catch (error) { reconciliationMessage.textContent = error.message; }
  finally { loadingRuns = false; }
}

async function loadOlderRuns() {
  if (loadingOlderRuns || !olderRunsHaveMore || !runNodes.size) return;
  loadingOlderRuns = true;
  const button = document.querySelector('#more-runs');
  button.disabled = true;
  try {
    const before = Array.from(runNodes.keys()).reduce((smallest, id) => Math.min(smallest, id));
    const runs = await api(`/api/reconciliation?limit=${PAGE_SIZE + 1}&before_id=${before}`);
    const older = document.querySelector('#older-runs-list');
    for (const run of runs.slice(0, PAGE_SIZE)) {
      if (runNodes.has(run.id)) continue;
      const block = reconciliationRun(run);
      older.append(block);
      runNodes.set(run.id, block);
    }
    olderRunsFetched = true;
    olderRunsHaveMore = runs.length > PAGE_SIZE;
    button.hidden = !olderRunsHaveMore;
  } catch (error) { reconciliationMessage.textContent = error.message; }
  finally { loadingOlderRuns = false; button.disabled = false; }
}

document.querySelector('#older-runs').addEventListener('toggle', (event) => {
  if (event.currentTarget.open && !olderRunsFetched) loadOlderRuns();
});
document.querySelector('#more-runs').addEventListener('click', loadOlderRuns);

document.querySelector('#reconcile').addEventListener('click', async (event) => {
  const button = event.currentTarget;
  button.disabled = true;
  reconciliationMessage.textContent = 'Сверка выполняется. Это может занять некоторое время.';
  try {
    const value = document.querySelector('#reconciliation-date').value;
    const run = await api('/api/reconciliation', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({from_date: value || null}),
    });
    reconciliationMessage.textContent = run.status === 'completed' ? 'Сверка завершена.' : 'Сверка завершена с ошибками или расхождениями.';
    await showBalance();
    await showStatus();
    await refreshHistory();
    await showRuns();
  } catch (error) { reconciliationMessage.textContent = error.message; }
  finally { button.disabled = false; }
});

async function showPage(path, containerId, render) {
  const container = document.querySelector(containerId);
  const pagination = document.querySelector(`${containerId}-pagination`);
  try {
    const result = await api(`/api/${path}?limit=${PAGE_SIZE}`);
    container.replaceChildren();
    pagination.replaceChildren();
    if (!result.items.length) {
      const row = document.createElement('tr');
      const cell = document.createElement('td');
      cell.colSpan = path === 'ledger' ? 4 : 5;
      cell.className = 'table-empty';
      cell.textContent = 'Пока нет операций';
      row.append(cell);
      container.append(row);
    }
    for (const item of result.items) container.append(render(item));
    if (result.next_before !== null) {
      const details = document.createElement('details');
      details.className = 'history-details';
      const summary = document.createElement('summary');
      summary.textContent = 'Предыдущие записи';
      details.append(summary);
      const more = document.createElement('button');
      more.type = 'button';
      more.className = 'btn btn-outline-secondary btn-sm mt-3';
      more.textContent = 'Показать ещё';
      more.hidden = true;
      let cursor = result.next_before;
      let loading = false;
      const loadOlder = async () => {
        if (loading || cursor === null) return;
        loading = true;
        more.disabled = true;
        try {
          const older = await api(`/api/${path}?limit=${PAGE_SIZE}&before_id=${cursor}`);
          for (const item of older.items) {
            const row = render(item);
            row.classList.add('older-history-row');
            row.hidden = !details.open;
            container.append(row);
          }
          cursor = older.next_before;
          more.hidden = cursor === null;
        } catch (error) {
          document.querySelector(path === 'orders' ? '#order-message' : '#history-message').textContent = error.message;
          more.hidden = false;
        } finally { loading = false; more.disabled = false; }
      };
      details.addEventListener('toggle', () => {
        container.querySelectorAll('.older-history-row').forEach(row => { row.hidden = !details.open; });
        if (details.open && !container.querySelector('.older-history-row')) loadOlder();
      });
      more.addEventListener('click', loadOlder);
      details.append(more);
      pagination.append(details);
    }
    return true;
  } catch (error) {
    document.querySelector(path === 'orders' ? '#order-message' : '#history-message').textContent = error.message;
    return false;
  }
}

function cell(value, className = '') {
  const td = document.createElement('td');
  td.className = className;
  td.textContent = value;
  return td;
}

function statusCell(value, label) {
  const td = document.createElement('td');
  const badge = document.createElement('span');
  badge.className = `status-pill ${value === 'paid' || value === 'succeeded' ? 'status-paid' : value === 'pending' || value === 'processing' ? 'status-pending' : 'status-neutral'}`;
  badge.textContent = label;
  td.append(badge);
  return td;
}

function orderElement(order) {
  const block = document.createElement('tr');
  const labels = {pending: 'ожидает оплаты', paid: 'оплачен', cancelled: 'отменён'};
  block.append(cell(`№${order.id} · ${order.title}`, 'primary-cell'),
    cell(new Date(order.created_at).toLocaleString('ru-RU')),
    cell(formatMoney(order.amount, order.currency), 'primary-cell'),
    statusCell(order.status, labels[order.status] || order.status));
  const action = document.createElement('td');
  action.className = 'text-end';
  if (order.status === 'pending') {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'btn btn-outline-primary btn-sm';
    button.textContent = 'Оплатить с баланса';
    const errorMessage = document.createElement('span');
    errorMessage.className = 'order-error';
    errorMessage.setAttribute('role', 'status');
    errorMessage.setAttribute('aria-live', 'polite');
    button.addEventListener('click', async () => {
      button.disabled = true;
      errorMessage.textContent = '';
      const result = document.querySelector('#order-message');
      try {
        const response = await api(`/api/orders/${order.id}/pay`, {method: 'POST'});
        result.textContent = response.already_paid ? 'Заказ уже был оплачен.' : 'Заказ оплачен.';
        await showBalance();
        await refreshHistory();
      } catch (error) {
        result.textContent = '';
        errorMessage.textContent = error.missingAmount
          ? `Недостаточно средств. Не хватает ${formatMoney(error.missingAmount, error.missingCurrency || order.currency)}.`
          : error.message;
        await showBalance();
      } finally { button.disabled = false; }
    });
    action.append(button, errorMessage);
  }
  block.append(action);
  return block;
}

function topupElement(topup) {
  const block = document.createElement('tr');
  const labels = {pending: 'ожидает зачисления', processing: 'обрабатывается', succeeded: 'зачислено', cancelled: 'отменено'};
  block.append(cell(`Пополнение №${topup.id}`, 'primary-cell'),
    cell(new Date(topup.created_at).toLocaleString('ru-RU')),
    statusCell(topup.status, labels[topup.status] || topup.status),
    cell(topup.recovered ? 'Восстановлено сверкой' : 'Stripe', 'source-label'),
    cell(formatMoney(topup.amount, topup.currency), 'primary-cell text-end'));
  return block;
}

function ledgerElement(entry) {
  const block = document.createElement('tr');
  const operation = entry.topup_id ? `Пополнение №${entry.topup_id}` : `Оплата заказа №${entry.order_id} (${entry.order_title})`;
  const sign = BigInt(entry.amount) > 0n ? '+' : '';
  block.append(cell(operation, 'primary-cell'), cell(new Date(entry.created_at).toLocaleString('ru-RU')),
    cell(entry.recovered ? 'Восстановлено сверкой' : entry.topup_id ? 'Stripe' : 'Баланс', 'source-label'),
    cell(`${sign}${formatMoney(entry.amount, entry.currency)}`, `text-end ${sign ? 'amount-positive' : 'amount-negative'}`));
  return block;
}

async function refreshHistory() {
  const results = await Promise.all([
    showPage('orders', '#orders', orderElement),
    showPage('topups', '#topups-history', topupElement),
    showPage('ledger', '#ledger-history', ledgerElement),
  ]);
  return results.every(Boolean);
}
document.querySelector('#refresh-history').addEventListener('click', async (event) => {
  const feedback = document.querySelector('#history-message');
  const button = event.currentTarget;
  button.disabled = true;
  feedback.textContent = 'Обновляем данные…';
  try {
    const [balanceUpdated, historyUpdated] = await Promise.all([showBalance(), refreshHistory()]);
    feedback.textContent = balanceUpdated && historyUpdated ? 'Данные обновлены.' : 'Не удалось обновить все данные. Повторите попытку.';
  } finally { button.disabled = false; }
});

const orderForm = document.querySelector('#order-create-form');
const orderTitle = document.querySelector('#order-title');
const orderAmount = document.querySelector('#order-amount');
const orderMessage = document.querySelector('#order-message');
const pendingOrder = JSON.parse(sessionStorage.getItem('order-request') || 'null');
if (pendingOrder) {
  orderTitle.value = pendingOrder.title;
  orderAmount.value = `${Math.floor(pendingOrder.amount / 100)}.${String(pendingOrder.amount % 100).padStart(2, '0')}`;
  orderTitle.readOnly = true;
  orderAmount.readOnly = true;
  orderMessage.textContent = 'Повторите отправку предыдущего заказа.';
}
orderForm.addEventListener('submit', async (event) => {
  event.preventDefault();
  const button = document.querySelector('#create-order');
  try {
    const title = orderTitle.value.trim();
    if (!title || title.length > 120) throw new Error('Укажите название заказа длиной до 120 символов.');
    const amount = minorUnits(orderAmount.value, 1);
    let request = JSON.parse(sessionStorage.getItem('order-request') || 'null');
    if (request && (request.title !== title || request.amount !== amount)) throw new Error('Повторите предыдущий запрос с прежними данными.');
    if (!request) {
      request = {request_id: crypto.randomUUID(), title, amount};
      sessionStorage.setItem('order-request', JSON.stringify(request));
    }
    button.disabled = true;
    orderTitle.readOnly = true;
    orderAmount.readOnly = true;
    orderMessage.textContent = 'Создаём заказ…';
    const order = await api('/api/orders', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(request)});
    sessionStorage.removeItem('order-request');
    orderTitle.readOnly = false;
    orderAmount.readOnly = false;
    orderForm.reset();
    orderMessage.textContent = `Заказ №${order.id} создан.`;
    await refreshHistory();
  } catch (error) {
    orderMessage.textContent = error.message;
    if (error.status >= 400 && error.status < 500) {
      sessionStorage.removeItem('order-request');
      orderTitle.readOnly = false;
      orderAmount.readOnly = false;
    }
  } finally { button.disabled = false; }
});

const pending = JSON.parse(sessionStorage.getItem('topup-request') || 'null');
if (pending) {
  amountInput.value = `${Math.floor(pending.amount / 100)}.${String(pending.amount % 100).padStart(2, '0')}`;
  amountInput.readOnly = true;
  topupId = sessionStorage.getItem('topup-id') || undefined;
  amountForm.hidden = true;
  paymentMessage('Проверяем статус пополнения…');
  if (topupId) showStatus();
  else restoreTopup(pending);
}
showBalance();
showRuns();
refreshHistory();
setInterval(() => { if (topupId) showStatus(); showRuns(); }, 5000);
