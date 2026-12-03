'use strict';

const byId = id => document.getElementById(id);
const form = byId('period');
const check = byId('check');
const save = byId('save');
const status = byId('status');
const warnings = byId('warnings');
const results = byId('results');
const rows = byId('rows');
const spreadsheet = byId('spreadsheet');
const start = byId('start');
const end = byId('end');
const token = document.querySelector('meta[name="payments-token"]').content;
const rubles = new Intl.NumberFormat('ru-RU', {style: 'currency', currency: 'RUB'});
let plan = null;

async function request(path, data) {
  const response = await fetch(path, {
    method: 'POST',
    headers: {'Content-Type': 'application/json', 'X-Payments-Token': token},
    body: JSON.stringify(data),
  });
  const body = await response.json();
  if (!response.ok) throw new Error(body.error);
  return body;
}

function pickedRows() {
  const picked = {};
  for (const select of rows.querySelectorAll('select')) {
    if (select.value !== '') picked[select.dataset.row] = Number(select.value);
  }
  return picked;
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
    const select = document.createElement('select');
    select.dataset.row = row.key;
    select.setAttribute('aria-label', `Поступление на листе «${row.tab}», строка ${row.row}`);
    const purpose = document.createElement('small');
    select.append(new Option('Пропустить', ''));
    row.payments.forEach((payment, index) => {
      const day = payment.date.split('-').reverse().join('.');
      select.append(new Option(`${day} · ${rubles.format(payment.amount)}`, index));
    });
    select.value = row.selected ?? '';
    function displayPurpose() {
      purpose.textContent = select.value === '' ? '' : (row.payments[select.value].purpose || 'Без назначения платежа');
    }
    select.addEventListener('change', () => {
      displayPurpose();
      save.disabled = !Object.keys(pickedRows()).length;
    });
    displayPurpose();
    cell.append(select, purpose);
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
  try {
    const data = await request('/preview', {start: start.value, end: end.value});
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
    status.textContent = data.rows.length ? `Проверено строк: ${data.rows.length}.` : 'Нет строк для проверки в выбранном периоде.';
  } catch (error) {
    status.textContent = error.message;
  } finally {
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
  for (const select of rows.querySelectorAll('select')) select.disabled = true;
  status.textContent = 'Записываю выбранные оплаты…';
  try {
    const data = await request('/save', {plan, rows: picked});
    results.hidden = true;
    status.textContent = `Заполнены столбцы S и T в строках: ${data.updated}.`;
  } catch (error) {
    status.textContent = error.message;
  } finally {
    check.disabled = false;
    start.disabled = end.disabled = false;
  }
});
