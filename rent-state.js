const path = '/contents/rent-control-v1.json';
const validMonth = s => /^20\d\d-(0[1-9]|1[0-2])$/.test(s);
const record = v => v && typeof v === 'object' && !Array.isArray(v);
const stamp = v => record(v) && typeof v.by==='string' && Number.isFinite(Date.parse(v.at));
const validValue = v => v===null || v==='cash' || Number.isSafeInteger(v) && v>=0;
const validCount = v => Number.isSafeInteger(v) && v>0;
const kinds = ['rent','ku'];

function check(data) {
  if (data?.version!==1 || !record(data.centers)) throw Error();
  if (data.reviews!==undefined && !record(data.reviews)) throw Error();
  for (const months of Object.values(data.reviews || {})) {
    if (!record(months)) throw Error();
    for (const [month,review] of Object.entries(months)) {
      if (!validMonth(month) || !stamp(review) || typeof review.signature!=='string') throw Error();
    }
  }
  for (const [code, center] of Object.entries(data.centers)) {
    if (!/^(\d+|extra-.+)$/.test(code) || !record(center)) throw Error();
    for (const [kind, history] of Object.entries(center)) {
      if (!kinds.includes(kind) || !record(history) || !record(history.rules) || !record(history.cash)) throw Error();
      for (const [m,r] of Object.entries(history.rules)) {
        if (!validMonth(m) || !stamp(r) || !validValue(r.value)) throw Error();
        if (r.value==='cash' && r.count!==undefined && !validCount(r.count)) throw Error();
      }
      for (const [m,r] of Object.entries(history.cash)) {
        if (!validMonth(m) || !stamp(r) || typeof r.rule!=='string') throw Error();
      }
    }
  }
  return data;
}

export function current(center, kind, period) {
  const history = center?.[kind];
  const since = Object.keys(history?.rules || {}).filter(m=>m<=period).sort().pop();
  const rule = history?.rules[since];
  const mark = history?.cash[period];
  return {value:rule?.value ?? null, since, rule, count:rule?.value==='cash' ? rule.count ?? 1 : rule?.value ?? null,
    mark:rule?.value==='cash' && mark?.rule===rule.at ? mark : null};
}

export function rentStore({api,config,login}) {
  const branch = config.branch;
  let snapshot;
  async function read() {
    const response = await api(path+'?ref='+encodeURIComponent(branch));
    if (!response.ok) throw Error(`Не удалось загрузить эталоны (HTTP ${response.status}). Повторите сверку.`);
    try {
      const file=await response.json();
      if (!file.sha || !file.content) throw Error();
      const bytes=Uint8Array.from(atob(file.content),c=>c.charCodeAt(0));
      return {sha:file.sha, data:check(JSON.parse(new TextDecoder().decode(bytes)))};
    } catch {
      throw Error('Не удалось прочитать файл эталонов. Сохранение отключено, обратитесь к администратору.');
    }
  }
  async function load() {
    snapshot = await read();
    return snapshot.data.centers;
  }
  const review = (code,period) => snapshot.data.reviews?.[code]?.[period];
  async function update(code, period, change) {
    if (!snapshot || !login || !validMonth(period) || !/^(\d+|extra-.+)$/.test(code)) throw Error('Откройте сверку заново.');
    const original = snapshot.data.centers[code] || {};
    for (let attempt=0; attempt<3; attempt++) {
      const latest = await read();
      const center = latest.data.centers[code] ||= {};
      const latestReview=latest.data.reviews?.[code]?.[period];
      if (JSON.stringify(original)!==JSON.stringify(center) ||
          JSON.stringify(review(code,period))!==JSON.stringify(latestReview)) {
        throw Error('Другой сотрудник изменил этот КЦ. Повторите сверку перед сохранением.');
      }
      const by = {by:login, at:new Date().toISOString()};
      if (change.manual) {
        const {confirmed,signature}=change;
        if (typeof confirmed!=='boolean' || !signature) throw Error('Проверьте данные сверки.');
        const reviews=latest.data.reviews ||= {};
        const months=reviews[code] ||= {};
        if (confirmed) months[period]={...by,signature};
        else delete months[period];
      } else if (change.rules) {
        for (const kind of kinds) {
          const value = change.rules[kind];
          const count = value==='cash' ? change.counts[kind] : value;
          if (!validValue(value) || (value==='cash' && !validCount(count))) throw Error('Проверьте количество платежей.');
          const previous=current(center,kind,period);
          if (previous.value===value && previous.count===count) continue;
          const history = center[kind] ||= {rules:{},cash:{}};
          history.rules[period] = value==='cash' ? {...by,value,count} : {...by,value};
          delete history.cash[period];
        }
      } else {
        const {kind, confirmed} = change;
        const {rule,value} = current(center,kind,period);
        if (value!=='cash' || typeof confirmed!=='boolean') throw Error('Проверьте способ оплаты.');
        if (confirmed) center[kind].cash[period]={...by,rule:rule.at};
        else delete center[kind].cash[period];
      }
      if (!change.manual) {
        if (JSON.stringify(original)===JSON.stringify(center)) {
          snapshot=latest;
          return latest.data.centers;
        }
        if (latestReview) delete latest.data.reviews[code][period];
      }
      const bytes = new TextEncoder().encode(JSON.stringify(check(latest.data)));
      if (bytes.length>950000) throw Error('Файл эталонов заполнен. Обратитесь к администратору.');
      let text='';
      for (let i=0;i<bytes.length;i+=8192) text+=String.fromCharCode(...bytes.subarray(i,i+8192));
      const response = await api(path,{method:'PUT',body:JSON.stringify({
        branch,sha:latest.sha,content:btoa(text),message:change.manual?'Update monthly rent review':change.rules?'Update rent expectations':'Update monthly cash confirmation'
      })});
      if (response.status===409) continue;
      if (!response.ok) throw Error(`Изменение не подтверждено (HTTP ${response.status}). Повторите сверку.`);
      snapshot=latest;
      return latest.data.centers;
    }
    throw Error('Одновременно изменились данные сверки. Повторите сверку.');
  }
  return {load,update,review};
}
