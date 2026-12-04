import { connect } from './payments-github.js';

const dialog = document.querySelector('#mailReviewDlg');
const form = document.querySelector('#mailReviewForm');
const { start, end } = form.elements;
const status = document.querySelector('#mailReviewStatus');
const run = document.querySelector('#mailReviewRun');
const download = document.querySelector('#mailReviewDownload');
const moscowDate = new Intl.DateTimeFormat('sv-SE', { timeZone: 'Europe/Moscow' });
let running = false;
let enabled = false;
let report = null;
let sessionVersion = 0;

function daysAgo(s, days) {
  const date = new Date(`${s}T00:00:00Z`);
  date.setUTCDate(date.getUTCDate() - days);
  return date.toISOString().slice(0, 10);
}

function dates() {
  const today = moscowDate.format(new Date());
  start.max = end.max = today;
  start.value ||= daysAgo(today, 6);
  end.value ||= today;
}

function clearReport() {
  report = null;
  download.hidden = true;
}

async function checkSetup() {
  enabled = false;
  run.disabled = true;
  status.textContent = 'Проверяю подключение…';
  try {
    const response = await fetch('./mail-review-config.json', { cache: 'no-store', redirect: 'error' });
    enabled = response.ok && (await response.json()).enabled === true;
    status.textContent = enabled ? 'Выберите даты поступления писем, не более 14 дней.' : 'Почта аренды ещё не подключена.';
  } catch {
    status.textContent = 'Не удалось проверить подключение. Откройте окно ещё раз.';
  }
  run.disabled = !enabled;
}

document.querySelector('#mailReviewBtn').addEventListener('click', () => {
  dates();
  dialog.showModal();
  if (!running && !report) void checkSetup();
});
document.querySelector('#mailReviewClose').addEventListener('click', () => dialog.close());
document.querySelector('#logoutBtn').addEventListener('click', () => {
  sessionVersion++;
  enabled = false;
  clearReport();
  start.value = end.value = '';
  if (dialog.open) dialog.close();
});
form.addEventListener('input', () => {
  clearReport();
  if (enabled && !running) status.textContent = 'Выберите даты поступления писем, не более 14 дней.';
});

form.addEventListener('submit', async event => {
  event.preventDefault();
  if (running || !enabled || !form.reportValidity()) return;
  const from = start.value;
  const to = end.value;
  if (from > to || from < daysAgo(to, 13)) {
    status.textContent = 'Укажите период до 14 дней. Дата начала должна быть не позже даты окончания.';
    return;
  }
  clearReport();
  const version = sessionVersion;
  running = true;
  run.disabled = start.disabled = end.disabled = true;
  status.textContent = 'Подключаюсь к обработчику…';
  try {
    const request = await connect({ mailReview: true });
    const response = await request('mail-review', { start: from, end: to }, message => {
      if (version === sessionVersion) status.textContent = message;
    });
    if (version !== sessionVersion) return;
    if (typeof response.xlsx !== 'string' || !Number.isSafeInteger(response.count)) {
      throw new Error('Не удалось получить отчёт. Повторите проверку.');
    }
    const bytes = Uint8Array.from(atob(response.xlsx), char => char.charCodeAt(0));
    if (bytes[0] !== 0x50 || bytes[1] !== 0x4b) throw new Error('Обработчик вернул повреждённый Excel-файл.');
    report = { bytes, name: `Сверка счетов ${from} — ${to}.xlsx` };
    download.hidden = false;
    status.textContent = response.count ? `Отчёт готов. Строк: ${response.count}.` : 'За выбранный период писем нет. Отчёт готов.';
    if (response.errors) status.textContent += ` Ошибок обработки: ${response.errors}. Подробности в отчёте.`;
  } catch (error) {
    if (version === sessionVersion) status.textContent = error instanceof Error ? error.message : 'Проверка не завершилась.';
  } finally {
    running = false;
    start.disabled = end.disabled = false;
    run.disabled = !enabled;
  }
});

download.addEventListener('click', () => {
  if (!report) return;
  const blob = new Blob([report.bytes], { type: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet' });
  const url = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url;
  link.download = report.name;
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 30_000);
});
