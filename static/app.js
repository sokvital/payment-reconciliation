const amountForm = document.querySelector('#amount-form');
const paymentForm = document.querySelector('#payment-form');
const amountInput = document.querySelector('#amount');
const message = document.querySelector('#message');
const statusText = document.querySelector('#payment-status');
const refreshButton = document.querySelector('#refresh');
const newButton = document.querySelector('#new-payment');
const reconciliationMessage = document.querySelector('#reconciliation-message');
let stripe;
let elements;
let topupId;

async function api(url, options) {
  const response = await fetch(url, options);
  const data = await response.json();
  if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : 'Ошибка запроса');
  return data;
}

function minorUnits(value) {
  const match = value.trim().replace(',', '.').match(/^(\d{1,6})(?:\.(\d{1,2}))?$/);
  if (!match) throw new Error('Укажите сумму с точностью до двух знаков после запятой.');
  const amount = Number(match[1]) * 100 + Number((match[2] || '').padEnd(2, '0'));
  if (amount < 50 || amount > 99999999) throw new Error('Укажите сумму от $0.50 до $999999.99.');
  return amount;
}

async function showBalance() {
  try {
    const wallet = await api('/api/wallet');
    document.querySelector('#balance').textContent = `$${Math.floor(wallet.balance / 100)}.${String(wallet.balance % 100).padStart(2, '0')}`;
  } catch (error) { message.textContent = error.message; }
}

async function showStatus() {
  if (!topupId) return;
  try {
    const topup = await api(`/api/topups/${topupId}`);
    const labels = {succeeded: 'платёж подтверждён', processing: 'обрабатывается', requires_payment_method: 'ожидает данные карты', requires_action: 'требуется подтверждение', canceled: 'отменён'};
    statusText.textContent = `Stripe: ${labels[topup.stripe_status] || topup.stripe_status || 'ожидается создание'}. Статус пополнения в магазине: ${topup.status}.`;
    await showBalance();
    if (topup.stripe_status === 'succeeded') {
      paymentForm.hidden = true;
      newButton.hidden = false;
    }
    if (topup.status === 'succeeded') message.textContent = 'Пополнение зачислено на баланс.';
  } catch (error) { message.textContent = error.message; }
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
    message.textContent = 'Подготавливаем платёж…';
    const result = await api('/api/topups', {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(request),
    });
    topupId = result.id;
    refreshButton.hidden = false;
    if (result.stripe_status === 'succeeded') {
      message.textContent = 'Платёж подтверждён Stripe.';
      await showStatus();
      return;
    }
    if (!window.Stripe) throw new Error('Не удалось загрузить форму Stripe. Проверьте доступ к js.stripe.com.');
    stripe = Stripe(result.publishable_key);
    elements = stripe.elements({clientSecret: result.client_secret});
    elements.create('payment').mount('#payment-element');
    paymentForm.hidden = false;
    amountForm.hidden = true;
    message.textContent = '';
    await showStatus();
  } catch (error) { message.textContent = error.message; }
  finally { button.disabled = false; }
});

paymentForm.addEventListener('submit', async (event) => {
  event.preventDefault();
  const button = document.querySelector('#pay');
  button.disabled = true;
  message.textContent = 'Проверяем платёж…';
  try {
    const result = await stripe.confirmPayment({elements, confirmParams: {return_url: window.location.origin + '/'}, redirect: 'if_required'});
    message.textContent = result.error ? result.error.message : 'Результат подтверждения получен от Stripe.';
    await showStatus();
  } catch (_) { message.textContent = 'Не удалось проверить платёж. Обновите статус.'; }
  finally { button.disabled = false; }
});

refreshButton.addEventListener('click', showStatus);
newButton.addEventListener('click', () => {
  sessionStorage.removeItem('topup-request');
  window.location.reload();
});

async function showRuns(offset = 0) {
  try {
    const runs = await api(`/api/reconciliation?offset=${offset}`);
    const container = document.querySelector('#reconciliation-runs');
    if (!offset) container.replaceChildren();
    document.querySelector('#more-runs')?.remove();
    const statusLabels = {completed: 'завершена', partial: 'есть ошибки или расхождения', failed: 'ошибка', running: 'выполняется'};
    const outcomeLabels = {recovered: 'восстановлено', already_applied: 'уже зачислено', pending: 'ожидает оплаты', mismatch: 'расхождение', error: 'ошибка'};
    for (const run of runs) {
      const block = document.createElement('div');
      const title = document.createElement('p');
      title.textContent = `Сверка №${run.id} · ${new Date(run.started_at).toLocaleString('ru-RU')} · ${statusLabels[run.status] || run.status} · восстановлено: ${run.recovered}`;
      block.append(title);
      if (run.error) {
        const error = document.createElement('p');
        error.textContent = run.error;
        block.append(error);
      }
      if (run.items.length) {
        const list = document.createElement('ul');
        const appendItems = (items) => {
          for (const item of items) {
            const li = document.createElement('li');
            const amount = item.amount == null ? '' : ` · $${Math.floor(item.amount / 100)}.${String(item.amount % 100).padStart(2, '0')}`;
            li.textContent = `Пополнение ${item.topup_id ?? 'не найдено'}${amount}: ${outcomeLabels[item.outcome] || item.outcome}${item.details ? ` (${item.details})` : ''}`;
            list.append(li);
          }
        };
        appendItems(run.items);
        block.append(list);
        if (run.total > run.items.length) {
          const more = document.createElement('button');
          let offset = run.items.length;
          more.type = 'button';
          more.textContent = 'Показать ещё';
          more.addEventListener('click', async () => {
            more.disabled = true;
            try {
              const items = await api(`/api/reconciliation/${run.id}/items?offset=${offset}`);
              appendItems(items);
              offset += items.length;
              if (offset >= run.total || !items.length) more.remove();
            } catch (error) { reconciliationMessage.textContent = error.message; }
            finally { more.disabled = false; }
          });
          block.append(more);
        }
      }
      container.append(block);
    }
    if (runs.length === 10) {
      const more = document.createElement('button');
      more.id = 'more-runs';
      more.type = 'button';
      more.textContent = 'Показать предыдущие сверки';
      more.addEventListener('click', () => showRuns(offset + runs.length));
      container.append(more);
    }
  } catch (error) { reconciliationMessage.textContent = error.message; }
}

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
    await showRuns();
  } catch (error) { reconciliationMessage.textContent = error.message; }
  finally { button.disabled = false; }
});
document.querySelector('#reload-runs').addEventListener('click', async () => { await showRuns(); await showBalance(); });

const pending = JSON.parse(sessionStorage.getItem('topup-request') || 'null');
if (pending) {
  amountInput.value = `${Math.floor(pending.amount / 100)}.${String(pending.amount % 100).padStart(2, '0')}`;
  amountInput.readOnly = true;
  message.textContent = 'Нажмите «Перейти к оплате», чтобы продолжить предыдущий запрос.';
}
showBalance();
showRuns();
setInterval(() => { if (topupId) showStatus(); }, 5000);
