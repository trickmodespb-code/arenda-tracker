const encode = new TextEncoder();
const decode = new TextDecoder();

function toBase64(bytes) {
  let text = '';
  for (let i = 0; i < bytes.length; i += 8192) {
    text += String.fromCharCode(...bytes.subarray(i, i + 8192));
  }
  return btoa(text);
}

function fromBase64(text) {
  return Uint8Array.from(atob(text), char => char.charCodeAt(0));
}

function currentSession() {
  for (const storage of [sessionStorage, localStorage]) {
    try {
      const session = JSON.parse(storage.getItem('arenda-session'));
      if (session?.owner && session.repo && session.token) return session;
    } catch {}
  }
  throw new Error('Войдите в рабочий стол и откройте проверку оплат оттуда.');
}

function delay(ms) {
  return new Promise(resolve => setTimeout(resolve, ms));
}

async function timedFetch(url, options) {
  try {
    return await fetch(url, {...options, signal: AbortSignal.timeout(20_000)});
  } catch (error) {
    if (error.name === 'TimeoutError') throw new Error('GitHub не ответил за 20 секунд.');
    throw new Error('Не удалось подключиться к GitHub. Проверьте интернет и повторите запрос.');
  }
}

export async function openWorkspace() {
  const session = currentSession();
  const settings = await timedFetch('payments-github-config.json', {cache: 'no-store', redirect: 'error'});
  if (!settings.ok) throw new Error('Подключение обработчика ещё не настроено.');
  const config = await settings.json();
  if (config.repo.toLowerCase() !== `${session.owner}/${session.repo}`.toLowerCase()) {
    throw new Error('Эта учётная запись подключена к другому репозиторию рабочего стола.');
  }
  const base = `https://api.github.com/repos/${encodeURIComponent(session.owner)}/${encodeURIComponent(session.repo)}`;
  async function api(path, options = {}) {
    return timedFetch(base + path, {
      ...options,
      headers: {
        Accept: 'application/vnd.github+json',
        Authorization: `Bearer ${session.token}`,
        'X-GitHub-Api-Version': '2022-11-28',
        ...(options.body ? {'Content-Type': 'application/json'} : {}),
      },
      cache: 'no-store',
      redirect: 'error',
    });
  }
  const repo = await api('');
  if (!repo.ok || (await repo.json()).private !== true) {
    throw new Error('Для проверки нужен доступ к закрытому репозиторию рабочего стола.');
  }
  return {api, config, login:session.login};
}

export async function connect({ mailReview = false, rentControl = false, workspace } = {}) {
  const {api, config} = workspace || await openWorkspace();
  const queue = rentControl ? 'rent-control-requests' : mailReview ? 'mail-review-requests' : 'payments-requests';
  const pair = await crypto.subtle.generateKey({name: 'ECDH', namedCurve: 'P-256'}, false, ['deriveBits']);
  const workerKey = await crypto.subtle.importKey(
    'raw', fromBase64(config.workerKey), {name: 'ECDH', namedCurve: 'P-256'}, false, [],
  );
  const shared = await crypto.subtle.deriveBits({name: 'ECDH', public: workerKey}, pair.privateKey, 256);
  const keyMaterial = await crypto.subtle.importKey('raw', shared, 'HKDF', false, ['deriveKey']);
  const cipher = await crypto.subtle.deriveKey(
    {name: 'HKDF', hash: 'SHA-256', salt: new Uint8Array(32), info: encode.encode('oq-arenda-payments-v1')},
    keyMaterial, {name: 'AES-GCM', length: 256}, false, ['encrypt', 'decrypt'],
  );
  const publicKey = toBase64(new Uint8Array(await crypto.subtle.exportKey('raw', pair.publicKey)));

  return async function request(action, body, reportStatus = () => {}) {
    const random = Array.from(crypto.getRandomValues(new Uint8Array(16)),
      byte => byte.toString(16).padStart(2, '0')).join('');
    const id = `${Date.now()}-${random}`;
    const path = `/contents/${queue}/${id}.json`;
    const ref = `?ref=${encodeURIComponent(config.branch)}`;
    const expires = Math.floor(Date.now() / 1000) + (action === 'save' ? 120 : 900);
    const iv = crypto.getRandomValues(new Uint8Array(12));
    const encrypted = await crypto.subtle.encrypt(
      {name: 'AES-GCM', iv, additionalData: encode.encode(`request:${id}`)},
      cipher, encode.encode(JSON.stringify({action, body, expires})),
    );
    const envelope = {publicKey, iv: toBase64(iv), ciphertext: toBase64(new Uint8Array(encrypted))};
    const packed = JSON.stringify({
      message: mailReview ? 'Queue encrypted rent mail review' : 'Queue encrypted payment request', branch: config.branch,
      content: toBase64(encode.encode(JSON.stringify(envelope))),
    });
    let response;
    reportStatus('Отправляю запрос обработчику…');
    for (let attempt = 0; attempt < 3; attempt++) {
      try {
        response = await api(path, {method: 'PUT', body: packed});
      } catch (error) {
        if (action === 'save') throw new Error('Ответ GitHub задержался. Проверьте значения в таблице перед повторной записью.');
        throw error;
      }
      if (response.ok) break;
      if (response.status !== 409 || attempt === 2) {
        throw new Error(`Рабочий стол не смог отправить запрос в GitHub (HTTP ${response.status}).`);
      }
      if ((await api(path + ref)).ok) break;
      await delay(300 * (attempt + 1));
    }
    const waiting = rentControl ? 'Читаю ПП из 1С и сверяю с задачами Б24…' : mailReview ? 'Запрос отправлен. Проверяю письма и собираю отчёт…' : action === 'save'
      ? 'Запрос на запись отправлен. Жду подтверждения Google Таблиц…'
      : 'Запрос отправлен. Жду результата сверки из 1С…';
    reportStatus(waiting);
    const deadline = Date.now() + (action === 'save' ? 240_000 : 960_000);
    let failedPolls = 0;
    while (Date.now() < deadline) {
      await delay(8000);
      try {
        response = await api(path + ref);
        if (response.status >= 500) throw new Error('GitHub временно недоступен.');
      } catch (error) {
        if (++failedPolls >= 3) {
          if (action === 'save') throw new Error('Связь с GitHub прервалась. Проверьте таблицу перед повторной записью.');
          throw error;
        }
        reportStatus('Связь с GitHub прервалась. Повторяю получение результата…');
        continue;
      }
      if (failedPolls) reportStatus(waiting);
      failedPolls = 0;
      if (!response.ok) throw new Error(`Рабочий стол потерял доступ к запросу в GitHub (HTTP ${response.status}).`);
      const item = await response.json();
      const result = JSON.parse(decode.decode(fromBase64(item.content)));
      if (!result.result) continue;
      const plain = await crypto.subtle.decrypt({
        name: 'AES-GCM', iv: fromBase64(result.iv), additionalData: encode.encode(`response:${id}`),
      }, cipher, fromBase64(result.ciphertext));
      const data = JSON.parse(decode.decode(plain));
      if (data.error) throw new Error(data.error);
      return data;
    }
    if (mailReview) throw new Error('Обработчик почты не ответил. Попробуйте меньший период или сообщите администратору.');
    throw new Error(action === 'save'
      ? 'Ответ задержался. Проверьте значения в таблице перед повторной записью.'
      : 'Сервис рабочего компьютера не ответил. Проверьте, что компьютер включён, и повторите проверку.');
  };
}
