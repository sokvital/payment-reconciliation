const amountForm = document.querySelector('#amount-form');
const paymentForm = document.querySelector('#payment-form');
const amountInput = document.querySelector('#amount');
const message = document.querySelector('#message');
const statusText = document.querySelector('#payment-status');
const refreshButton = document.querySelector('#refresh');
const newButton = document.querySelector('#new-payment');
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

const pending = JSON.parse(sessionStorage.getItem('topup-request') || 'null');
if (pending) {
  amountInput.value = `${Math.floor(pending.amount / 100)}.${String(pending.amount % 100).padStart(2, '0')}`;
  amountInput.readOnly = true;
  message.textContent = 'Нажмите «Перейти к оплате», чтобы продолжить предыдущий запрос.';
}
showBalance();
setInterval(() => { if (topupId) showStatus(); }, 5000);
