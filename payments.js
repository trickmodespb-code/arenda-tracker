'use strict';

const byId = id => document.getElementById(id);
const form = byId('period');
const check = byId('check');
const save = byId('save');
const status = byId('status');
const elapsed = byId('elapsed');
const warnings = byId('warnings');
const results = byId('results');
const rows = byId('rows');
const spreadsheet = byId('spreadsheet');
const start = byId('start');
const end = byId('end');
const token = document.querySelector('meta[name="payments-token"]').content;
const rubles = new Intl.NumberFormat('ru-RU', {style: 'currency', currency: 'RUB'});
const formatDate = day => day.split('-').reverse().join('.');
let plan = null;
let githubRequest;

if (token === '{{TOKEN}}') {
  const today = new Intl.DateTimeFormat('sv-SE', {
    timeZone: 'Europe/Moscow', year: 'numeric', month: '2-digit', day: '2-digit',
  }).format(new Date());
  start.min = end.min = '2026-11-01';
  start.max = end.max = today;
  start.value = `${today.slice(0, 7)}-01`;
  end.value = today;
}

async function request(path, data) {
  if (token === '{{TOKEN}}') {
    status.textContent = 'Подключаюсь к закрытому репозиторию GitHub…';
    githubRequest ??= await import('./payments-github.js').then(module => module.connect());
    return githubRequest(path, data, message => { status.textContent = message; });
  }
  const response = await fetch(path, {
    method: 'POST',
    headers: {'Content-Type': 'application/json', 'X-Payments-Token': token},
    body: JSON.stringify(data),
  });
  const body = await response.json();
  if (!response.ok) throw new Error(body.error);
  return body;
}

function showElapsed() {
  if (!elapsed) return () => {};
  const started = performance.now();
  function update() {
    const seconds = Math.floor((performance.now() - started) / 1000);
    const minutes = Math.floor(seconds / 60);
    elapsed.textContent = `Прошло ${minutes} мин ${seconds % 60} с`;
  }
  update();
  elapsed.hidden = false;
  const timer = setInterval(update, 1000);
  return () => {
    clearInterval(timer);
    elapsed.hidden = true;
  };
}

function pickedRows() {
  const picked = {};
  for (const group of rows.querySelectorAll('fieldset[data-row]')) {
    const selected = paymentIndices(group);
    if (selected.length >= Number(group.dataset.minimum)) picked[group.dataset.row] = selected;
  }
  return picked;
}

function paymentIndices(group) {
  return Array.from(group.querySelectorAll('input:checked'), input => Number(input.value));
}

function renderRow(row) {
  const tr = document.createElement('tr');
  const tabLink = document.createElement('a');
  tabLink.textContent = row.tab;
  tabLink.href = `${spreadsheet.href}#gid=${row.sheetId}`;
  tabLink.target = '_blank';
  tabLink.rel = 'noopener noreferrer';
  tr.insertCell().append(tabLink);
  for (const value of [row.row, row.tenant || '—', row.status]) {
    tr.insertCell().textContent = value;
  }
  const cell = tr.insertCell();
  if (row.payments.length) {
    const group = document.createElement('fieldset');
    group.className = 'payments';
    group.dataset.row = row.key;
    group.dataset.minimum = row.minimum;
    group.setAttribute('aria-label', `Поступления на листе «${row.tab}», строка ${row.row}`);
    if (row.current) {
      const current = document.createElement('small');
      current.className = 'current';
      current.textContent = `Сейчас в S — ${row.current.amount || 'пусто'}\nСейчас в T — ${row.current.dates || 'пусто'}`;
      group.append(current);
    }
    row.payments.forEach((payment, index) => {
      const label = document.createElement('label');
      label.className = 'payment';
      const input = document.createElement('input');
      input.type = 'checkbox';
      input.value = index;
      input.checked = row.selected.includes(index);
      const name = document.createElement('span');
      name.textContent = `${formatDate(payment.date)} · ${rubles.format(payment.amount)}`;
      const purpose = document.createElement('small');
      purpose.textContent = payment.purpose || 'Без назначения платежа';
      name.append(purpose);
      label.append(input, name);
      group.append(label);
    });
    const total = document.createElement('small');
    total.className = 'total';
    total.setAttribute('aria-live', 'polite');
    function updateTotal() {
      const payments = paymentIndices(group).map(index => row.payments[index]);
      if (payments.length >= row.minimum) {
        const sum = payments.reduce((amount, payment) => amount + payment.amount, 0);
        total.textContent = `Итого ${rubles.format(sum)}\n${payments.map(payment => formatDate(payment.date)).join(', ')}`;
      } else {
        total.textContent = payments.length ? 'Для обновления отметьте минимум два поступления.' : '';
      }
    }
    group.addEventListener('change', () => {
      updateTotal();
      save.disabled = !Object.keys(pickedRows()).length;
    });
    group.append(total);
    updateTotal();
    cell.append(group);
  }
  return tr;
}

form.addEventListener('submit', async event => {
  event.preventDefault();
  check.disabled = true;
  start.disabled = end.disabled = true;
  save.disabled = true;
  results.hidden = true;
  warnings.hidden = true;
  status.textContent = 'Сверяю месячные листы с банковскими поступлениями в 1С…';
  const stopTimer = showElapsed();
  try {
    const data = await request('preview', {start: start.value, end: end.value});
    plan = data.plan;
    warnings.replaceChildren(...data.warnings.map(message => {
      const item = document.createElement('li');
      item.textContent = message;
      return item;
    }));
    warnings.hidden = !data.warnings.length;
    rows.replaceChildren(...data.rows.map(renderRow));
    results.hidden = !data.rows.length;
    save.disabled = !Object.keys(pickedRows()).length;
    status.textContent = data.rows.length
      ? `${formatDate(data.start)} – ${formatDate(data.end)}. Проверено строк: ${data.rows.length}.`
      : 'Нет строк для проверки в выбранном периоде.';
  } catch (error) {
    status.textContent = error.message;
  } finally {
    stopTimer();
    check.disabled = false;
    start.disabled = end.disabled = false;
  }
});

form.addEventListener('change', () => {
  results.hidden = true;
  warnings.hidden = true;
  save.disabled = true;
  status.textContent = '';
});

save.addEventListener('click', async () => {
  const picked = pickedRows();
  check.disabled = true;
  start.disabled = end.disabled = true;
  save.disabled = true;
  for (const group of rows.querySelectorAll('fieldset')) group.disabled = true;
  status.textContent = 'Записываю выбранные оплаты…';
  try {
    const data = await request('save', {plan, rows: picked});
    results.hidden = true;
    const unchanged = data.unchanged ? ` Уже совпадали: ${data.unchanged}.` : '';
    status.textContent = `Обновлены столбцы S и T в строках: ${data.updated}.${unchanged}`;
  } catch (error) {
    status.textContent = error.message;
  } finally {
    check.disabled = false;
    start.disabled = end.disabled = false;
  }
});
