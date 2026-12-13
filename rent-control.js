import {connect,openWorkspace} from './payments-github.js?rent=2';
import {current,rentStore} from './rent-state.js?v=3';

const el = id => document.getElementById(id);
const dlg=el('rentControl'), month=el('rentMonth'), status=el('rentStatus');
const output=el('rentOutput'), run=el('rentRun'), table=el('rentList'), edit=el('rentEdit');
const names={rent:'Аренда',ku:'КУ'}, kinds=Object.keys(names);
const esc = v => String(v ?? '').replace(/[&<>"']/g, c =>
  ({'&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'}[c]));
const norm = s => String(s).toLowerCase().replace(/ё/g,'е');
const money = n => (n/100).toLocaleString('ru-RU',{minimumFractionDigits:n%100?2:0,maximumFractionDigits:2})+' ₽';
const date = d => d ? d.split('-').reverse().join('.') : '—';
const stamp = s => new Date(s).toLocaleString('ru-RU',{timeZone:'Europe/Moscow',dateStyle:'short',timeStyle:'short'});
const periodName = m => new Date(m+'-01T12:00:00Z').toLocaleDateString('ru-RU',{year:'numeric',month:'long'});
const sum = tasks => tasks.reduce((s,t)=>s+t.amount,0);
const count = tasks => tasks.reduce((n,t)=>n+t.payments.length,0);
const badge = (text,css) => `<span class="rent-badge ${css}">${text}</span>`;
const sub = text => `<div class="rent-sub">${text}</div>`;
let result,store,centers,selected,expanded,saving=false,generation=0;
let evidence;

// Bind each manual decision to the exact report, ignoring order and run time.
async function paymentEvidence(data) {
  const rows=new Map();
  for (const t of [...data.tasks,...data.review]) {
    if (!t.code) continue;
    const orders=items=>items.map(p=>JSON.stringify([p.number,p.day,p.amount])).sort();
    const facts=[t.id,t.kinds,t.status,t.due,t.closed,t.overdue,t.expected,t.mismatch,t.reason,
      orders(t.payments),orders(t.drafts),orders(t.adjacent)];
    if (!rows.has(t.code)) rows.set(t.code,[]);
    rows.get(t.code).push(JSON.stringify(facts));
  }
  return new Map(await Promise.all([...rows].map(async ([code,facts])=>{
    const bytes=new TextEncoder().encode(JSON.stringify(facts.sort()));
    const hash=await crypto.subtle.digest('SHA-256',bytes);
    return [code,btoa(String.fromCharCode(...new Uint8Array(hash)))];
  })));
}

function signature(code) {
  const rules=kinds.map(k=>{
    const {value,count,rule,mark}=current(centers[code],k,result.month);
    return [value,count,rule?.at,mark?.at];
  });
  return JSON.stringify([evidence.get(code),rules]);
}

const taskLink = id => `<a href="https://crm.oqprint.ru/workgroups/group/18/tasks/task/view/${Number(id)}/" target="_blank" rel="noopener noreferrer">Задача №${Number(id)} ↗</a>`;
function taskInfo(t,group) {
  const state=({2:'Ждёт выполнения',3:'В работе',4:'На контроле',5:'Закрыта',6:'Отложена',7:'Отклонена'})[t.status] || 'Статус '+t.status;
  const link=taskLink(t.id);
  const line=(p,label)=>`<div class="rent-order"><span>${label} №${esc(p.number)} от ${date(p.day)}</span><b>${money(p.amount)}</b>${link}</div>`;
  return `<div class="rent-task">
    <div>${t.payments.length?'':link+' · '}${t.kinds.map(k=>names[k]).join(' + ')} · ${state} ${t.closed ? date(t.closed) : '· срок '+date(t.due)}</div>
    ${sub(esc(t.title))}
    ${t.payments.map(p=>line(p,'ПП')).join('')}
    ${t.adjacent.map(p=>line(p,'Другой месяц · ПП')).join('')}
    ${t.drafts.map(p=>line(p,'Не проведено · ПП')).join('')}
    ${t.reason ? badge(esc(t.reason),'warn') : !t.payments.length && group?.open ? badge('Не оплачено · нет проведённого ПП','bad') : ''}
    ${t.mismatch ? badge('В названии задачи '+money(t.expected)+' · сумма отличается','warn') : ''}
  </div>`;
}

function article(c,kind,tasks) {
  const list=tasks.filter(t=>t.kinds.includes(kind));
  const {value,mark,count:planned}=current(centers[c.code],kind,result.month);
  const n=count(list), unset=value===null, cash=value==='cash', pending=cash&&!mark;
  const expected=cash?0:value;
  const less=!unset && n<expected, more=!unset && n>expected;
  const empty=list.filter(t=>!t.payments.length);
  const open=!cash && value!==0 && empty.length>0;
  const unpaid=open || (less && n===0);
  const closed=open && empty.some(t=>t.status===5);
  const overdue=open && empty.some(t=>t.overdue);
  const missing=!cash && value!==0 && !list.length;
  const mismatch=list.some(t=>t.mismatch || t.drafts.length);
  const done=!(unset || pending || less || more || mismatch || open);
  const notes=[];
  if (overdue) notes.push('Срок прошёл');
  if (missing) notes.push('Нет задачи');
  if (mismatch) notes.push('Сверить сумму или ПП');
  if (less && n) notes.push('Не хватает ПП · '+(expected-n));
  if (more) notes.push('Лишних ПП · '+(n-expected));
  if (list.some(t=>t.kinds.length>1)) notes.push('Аренда и КУ вместе');
  const title=cash?`Наличные · ${mark?planned:0} из ${planned}`:value===0&&!n?'Не требуется':unset?`${n} ПП`:`${n} из ${expected} ПП`;
  const discrepancy=less || more || mismatch || pending || open;
  return {kind,list,n,mark,title,notes,less,more,open,unpaid,closed,overdue,missing,mismatch,pending,cash,unset,done,discrepancy,attention:!done};
}

function cell(c,g,index,manual) {
  const args=`data-index="${index}" data-kind="${g.kind}"`;
  const active=expanded?.code===c.code && expanded.kind===g.kind;
  const text=`${g.title}${g.cash && g.n?' · '+g.n+' ПП':''}`;
  const main=g.list.length?`<button type="button" class="rent-expand" ${args} aria-expanded="${active}" aria-label="${esc(c.name)} · ${names[g.kind]} · ${text}">${text}</button>`:`<b>${text}</b>`;
  const check=g.cash?`<label class="rent-cash"><input type="checkbox" ${args} ${g.mark?'checked':''} aria-label="Наличные ОК · ${esc(c.name)} · ${names[g.kind]}">${g.mark?'ОК':'Отметить ОК'}</label>
    ${g.mark?sub(esc(g.mark.by)+' · '+stamp(g.mark.at)):''}`:'';
  const payment=g.unpaid?`<div>${badge(g.n?'Есть неоплаченные задачи':'Не оплачено','bad')}</div>`:'';
  return `<td class="${g.discrepancy && !manual?'rent-diff':''}">${main}${payment}${g.n?sub(money(sum(g.list))):''}${check}
    ${g.notes.length?sub(g.notes.join('<br>')):''}</td>`;
}

function outcome(groups,c,index,manual,stale) {
  if(groups.every(g=>g.done)) return badge('Сверено','good');
  const checkbox=`<label class="rent-manual"><input type="checkbox" data-index="${index}" ${manual?'checked':''} aria-label="Сверено вручную · ${esc(c.name)}">Сверено вручную</label>`;
  if (manual) return badge('Сверено · ОК','good')+checkbox+sub(esc(manual.by)+' · '+stamp(manual.at));
  const labels=[];
  if(groups.some(g=>g.unpaid)) labels.push(groups.some(g=>g.n || g.mark)?'Не всё оплачено':'Не оплачено');
  else if(groups.some(g=>g.less)) labels.push('Не все ПП');
  if(groups.some(g=>g.overdue)) labels.push('Срок прошёл');
  if(groups.some(g=>g.more || g.mismatch)) labels.push('Сверить ПП');
  if(groups.some(g=>g.pending)) labels.push('Ждём ОК');
  if(groups.some(g=>g.unset)) labels.push('Нет эталона');
  return labels.map(s=>badge(s,s==='Нет эталона'?'':'bad')).join(' ')+
    (stale?sub('Данные изменились. Проверьте заново.'):'')+checkbox;
}

function render() {
  const filter=el('rentFilter').value, kind=el('rentKind').value;
  const q=norm(el('rentSearch').value.trim());
  const rows=[];
  let done=0, unset=0;
  result.centers.forEach((c,index)=>{
    const tasks=result.tasks.filter(t=>t.code===c.code);
    const groups=kinds.map(k=>article(c,k,tasks));
    const review=store.review(c.code,result.month);
    const manual=review?.signature===signature(c.code)?review:null;
    const checked=!!manual || groups.every(g=>g.done);
    if(checked) done++;
    if(groups.some(g=>g.unset)) unset++;
    if(q && !norm([c.code,c.name,c.short,...tasks.flatMap(t=>[t.id,t.title,...t.payments.map(p=>p.number)])].join(' ')).includes(q)) return;
    const visible=groups.filter(g=>kind==='all'||g.kind===kind);
    if(filter==='done' && !checked || filter==='manual' && !manual) return;
    if(!['all','done','manual'].includes(filter)) {
      if(manual && !['cash','unset','unpaid','open','closed','overdue'].includes(filter)) return;
      if(!visible.some(g=>g[filter])) return;
    }
    const label=c.extra?'Из договора':[c.code,c.short].filter(Boolean).join(' · ');
    const opened=groups.find(g=>expanded?.code===c.code && g.kind===expanded.kind);
    rows.push(`<tr class="rent-row"><th scope="row">
      <button class="rent-center" type="button" data-index="${index}" title="Настроить эталон">${esc(c.name)} <span aria-hidden="true">✎</span></button>
      ${sub(esc(label))}</th>${groups.map(g=>cell(c,g,index,manual)).join('')}<td>${outcome(groups,c,index,manual,review&&!manual)}${count(tasks)?sub(money(sum(tasks))):''}</td></tr>
      ${opened?`<tr><td colspan="4" class="rent-breakdown"><strong>${esc(c.name)} · ${names[opened.kind]}</strong>${opened.list.map(t=>taskInfo(t,opened)).join('')}</td></tr>`:''}`);
  });
  const metrics=[[money(sum(result.tasks)),'Сумма по ПП'],[count(result.tasks),'Проведено ПП'],
    [done+' из '+result.centers.length,'КЦ сверено'],[unset,'Без полного эталона']];
  el('rentMetrics').innerHTML=metrics.map(([v,k])=>`<div><strong>${v}</strong>${k}</div>`).join('');
  table.innerHTML=`<table aria-label="Сверка за ${periodName(result.month)}"><thead><tr>
    <th scope="col">КЦ <small>${rows.length}</small></th><th scope="col">Аренда</th><th scope="col">КУ</th><th scope="col">Результат</th>
    </tr></thead><tbody>${rows.join('')||'<tr><td colspan="4">Нет совпадений. Измените фильтр.</td></tr>'}</tbody></table>`;
}

function message(text,error=false) {
  status.classList.toggle('error',error);
  status.textContent=text;
}

function show(data) {
  result=data;
  const {review,issues}=data;
  el('rentReview').innerHTML=review.length+issues.length ? `<details><summary>Вне итога · ${review.length+issues.length} — проверить</summary>
    ${issues.map(i=>`<div class="rent-task">ПП №${esc(i.number)} от ${date(i.day)} · ${esc(i.reason).replace(/задаче №(\d+)/i,(_,id)=>taskLink(id))}</div>`).join('')}
    ${review.map(t=>taskInfo(t)).join('')}</details>`:'';
  message(`${stamp(data.generated)} МСК · Название КЦ открывает эталон, число ПП — платежи и задачи Б24.`);
  render();
  output.hidden=false;
  table.scrollTop=table.scrollLeft=0;
  output.scrollTop=output.scrollLeft=0;
}

function openEditor(c) {
  selected=c;
  el('rentEditTitle').textContent=c.name+' · эталон';
  el('rentEffective').textContent=`С периода «${periodName(result.month)}» до следующего изменения. Настройки общие для сотрудников.`;
  el('rentFields').innerHTML=kinds.map(kind=>{
    const {rule,value,since,count:planned}=current(centers[c.code],kind,result.month);
    const mode=value===null?'unset':value==='cash'?'cash':value===0?'none':'pp';
    const actual=count(result.tasks.filter(t=>t.code===c.code && t.kinds.includes(kind)));
    return `<fieldset><legend>${names[kind]}</legend>
      <div class="grid"><label>Способ оплаты
      <select id="mode-${kind}">${[['unset','Не задано'],['pp','Платёжные поручения'],['cash','Наличные'],['none','Не требуется']]
          .map(([v,t])=>`<option value="${v}" ${v===mode?'selected':''}>${t}</option>`).join('')}</select></label>
      <label id="qty-${kind}">Платежей в месяц
      <input id="number-${kind}" type="number" min="1" step="1" required inputmode="numeric" placeholder="Количество"
        aria-label="${names[kind]} · платежей в месяц" ${mode==='none'?'disabled':''} value="${planned??''}"></label></div>
      ${sub(`По 1С за месяц · ${actual} ПП. За предыдущий · ${c.previous[kind]} ПП.`)}
      ${rule?sub(`Эталон с ${since.split('-').reverse().join('.')} · ${esc(rule.by)}`):''}
      </fieldset>`;
  }).join('');
  for(const k of kinds) {
    const mode=el('mode-'+k), number=el('number-'+k);
    number.required=['pp','cash'].includes(mode.value);
    number.oninput=()=>{
      if(mode.value==='unset' && number.value!=='') mode.value='pp';
      number.required=mode.value!=='unset';
    };
    mode.onchange=()=>{
      number.disabled=mode.value==='none';
      number.required=['pp','cash'].includes(mode.value);
      if (!number.required) number.value=number.disabled?'0':'';
      else if (!number.value || number.value==='0') number.value='1';
    };
  }
  el('rentEditError').hidden=true;
  edit.showModal();
}

async function save(c,change) {
  if (saving) return;
  saving=true;
  const token=generation;
  for (const b of [run,month,el('rentSave'),el('rentCancel'),el('rentClose')]) b.disabled=true;
  table.inert=true;
  el('rentFields').inert=true;
  const inEditor=edit.open;
  if(inEditor) el('rentEditError').hidden=true;
  message('Сохраняю…');
  try {
    const next=await store.update(c.code,result.month,change);
    if(token!==generation) return;
    centers=next;
    if(inEditor) edit.close();
    const note=inEditor?'Эталон сохранён':!change.confirmed?'Подтверждение снято':change.manual?'Сверено вручную':'Наличные подтверждены';
    message(`${c.name} · ${note} · ${periodName(result.month)}`);
  } catch(e) {
    if(token!==generation) return;
    message(e.message,true);
    if(inEditor) {
      el('rentEditError').textContent=e.message;
      el('rentEditError').hidden=false;
    }
  } finally {
    saving=false;
    table.inert=el('rentFields').inert=false;
    for(const b of [run,month,el('rentSave'),el('rentCancel'),el('rentClose')]) b.disabled=false;
    if(token===generation) render();
  }
}

for (const dialog of [dlg,edit]) dialog.oncancel=e=>{if(saving) e.preventDefault();};
el('rentCancel').onclick=()=>edit.close();
el('rentEditForm').onsubmit=e=>{
  e.preventDefault();
  const rules={},counts={};
  for (const kind of kinds) {
    const mode=el('mode-'+kind).value;
    counts[kind]=el('number-'+kind).valueAsNumber;
    rules[kind]=mode==='pp'?counts[kind]:mode==='cash'?'cash':mode==='none'?0:null;
  }
  save(selected,{rules,counts});
};
table.onclick=e=>{
  const b=e.target.closest('button[data-index]');
  if(!b || saving) return;
  const {index,kind}=b.dataset;
  const c=result.centers[index];
  if (!kind) return openEditor(c);
  expanded=expanded?.code===c.code && expanded.kind===kind ? null : {code:c.code,kind};
  render();
  table.querySelector(`button[data-index="${index}"][data-kind="${kind}"]`)?.focus({preventScroll:true});
  if (expanded) {
    const detail=table.querySelector('.rent-breakdown');
    table.scrollLeft=0;
    if(detail.getBoundingClientRect().bottom>table.getBoundingClientRect().bottom) {
      detail.parentElement.previousElementSibling.scrollIntoView({block:'start'});
    }
  }
};
table.onchange=e=>{
  const input=e.target;
  if(!input.matches('.rent-cash input, .rent-manual input')) return;
  const {index,kind}=input.dataset;
  const confirmed=input.checked;
  input.checked=!confirmed;
  const c=result.centers[index];
  save(c,kind?{kind,confirmed}:{manual:true,confirmed,signature:signature(c.code)});
};

function reset() {
  generation++;
  output.hidden=true;
  run.disabled=month.disabled=false;
  expanded=result=store=centers=selected=evidence=null;
  for (const id of ['rentFields','rentList','rentReview','rentMetrics','rentStatus']) el(id).replaceChildren();
  el('rentSearch').value='';
  el('rentFilter').value=el('rentKind').value='all';
  status.classList.remove('error');
}
el('rentControlBtn').onclick=()=>{
  reset();
  month.value=month.max=new Date(Date.now()+10800000).toISOString().slice(0,7);
  dlg.showModal();
};
el('rentClose').onclick=()=>dlg.close();
dlg.onclose=reset;
month.onchange=reset;
for (const id of ['rentSearch','rentFilter','rentKind']) el(id).oninput=()=>{ if(result) { expanded=null; render(); table.scrollTop=0; } };
el('rentForm').onsubmit=async event=>{
  event.preventDefault();
  if(run.disabled) return;
  reset();
  const token=generation, period=month.value, started=Date.now();
  run.disabled=month.disabled=true;
  let progress='Подключаюсь к рабочему столу…';
  const update=()=>{if(token===generation) message(progress+' '+Math.floor((Date.now()-started)/1000)+' с');};
  const timer=setInterval(update,1000);
  update();
  try {
    const workspace=await openWorkspace();
    const request=await connect({rentControl:true,workspace});
    if(token!==generation) return;
    const data=await request('rent-control',{month:period},s=>{progress=s; update();});
    if(token!==generation) return;
    if(data.month!==period) throw Error('Получен другой период. Повторите сверку.');
    progress='Загружаю эталоны КЦ…';
    update();
    const storage=rentStore(workspace);
    const [settings,hashes]=await Promise.all([storage.load(),paymentEvidence(data)]);
    if(token!==generation) return;
    store=storage;
    evidence=hashes;
    centers=settings;
    show(data);
  } catch(e) {
    if(token===generation) message(e.message||'Сверку выполнить не удалось.',true);
  } finally {
    clearInterval(timer);
    if(token===generation) run.disabled=month.disabled=false;
  }
};
