import {connect} from './payments-github.js?rent=1';

const el = id => document.getElementById(id);
const dlg = el('rentControl'), month = el('rentMonth'), status = el('rentStatus');
const output = el('rentOutput'), run = el('rentRun');
const names = {rent:'Аренда', ku:'КУ'};
const escape = value => String(value ?? '').replace(/[&<>"']/g, c =>
  ({'&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'}[c]));
const norm = s => String(s).toLowerCase().replace(/ё/g,'е');
const money = n => (n/100).toLocaleString('ru-RU',{maximumFractionDigits:2})+' ₽';
const date = d => d ? d.split('-').reverse().join('.') : '—';
const sum = tasks => tasks.reduce((s,t) => s+t.amount,0);
const badge = (text,css) => `<span class="rent-badge ${css}">${text}</span>`;
const sub = text => `<div class="rent-sub">${text}</div>`;
let result, generation=0;

function taskInfo(t) {
  const state = ({2:'Ждёт выполнения',3:'В работе',4:'На контроле',5:'Закрыта',6:'Отложена',7:'Отклонена'})[t.status] || 'Статус '+t.status;
  const line = (p,label) => `<div>${label} №${escape(p.number)} от ${date(p.day)} · <b>${money(p.amount)}</b></div>`;
  const article = t.kinds.map(k=>names[k]).join(' + ');
  return `<div class="rent-task">
    <a href="https://crm.oqprint.ru/workgroups/group/18/tasks/task/view/${Number(t.id)}/" target="_blank" rel="noopener noreferrer">№${Number(t.id)} ↗</a>
    · ${article} · ${state} ${t.closed ? date(t.closed) : '· срок '+date(t.due)}
    ${t.overdue ? badge('Срок прошёл','bad') : ''}
    <div>${escape(t.title)}</div>
    ${t.payments.map(p=>line(p,'ПП')).join('')}
    ${t.adjacent.map(p=>line(p,'Другой месяц · ПП')).join('')}
    ${t.drafts.map(p=>line(p,'Не проведено · ПП')).join('')}
    ${t.reason ? badge(escape(t.reason),'warn') : !t.payments.length ? badge(t.status===5?'Закрыта без ПП':'ПП не найдено',t.overdue?'bad':'warn') : ''}
    ${t.mismatch ? badge('Сумма отличается от задачи · в названии '+money(t.expected),'warn') : ''}
  </div>`;
}

function group(c,kind,tasks) {
  const list = tasks.filter(t=>t.kinds.includes(kind));
  const count = list.reduce((n,t)=>n+t.payments.length,0);
  const open = list.filter(t=>!t.payments.length).length;
  const closed = list.some(t=>t.status===5 && !t.payments.length);
  const overdue = list.some(t=>t.overdue);
  const missing = !list.length, less = count<c.previous[kind];
  const mismatch = list.some(t=>t.mismatch || t.drafts.length);
  const done = !open && !missing && !mismatch;
  const attention = !done || less;
  const text = missing?'Нет задачи': open ? count?'Часть без ПП':'Нет ПП' : mismatch?'Сверить ПП':'Оплачено по ПП';
  const info = [count ? count+' ПП · '+money(sum(list)) : '', open ? 'Без ПП · '+open+' из '+list.length : '',
    overdue?'Срок прошёл':'', closed?'Закрыто без ПП':'', list.some(t=>t.mismatch)?'Сумма отличается':'',
    less?'В прошлом месяце ПП · '+c.previous[kind]:'',
    list.some(t=>t.kinds.length>1)?'Аренда и КУ вместе':''].filter(Boolean).join('<br>');
  return {attention, open, closed, mismatch, overdue, missing, less, done,
    html:`<div><span class="rent-mobile">${names[kind]}</span>${badge(text,overdue?'bad':missing?'':attention?'warn':'good')}${info?sub(info):''}</div>`};
}

function render() {
  const filter=el('rentFilter').value, kind=el('rentKind').value;
  const q=norm(el('rentSearch').value.trim());
  const kinds=kind==='all'?Object.keys(names):[kind];
  const rows=[];
  for (const c of result.centers) {
    const tasks=result.tasks.filter(t=>t.code===c.code && t.kinds.some(k=>kinds.includes(k)));
    if (q && !norm([c.code,c.name,c.short,...tasks.flatMap(t=>[t.id,t.title,...t.payments.map(p=>p.number)])].join(' ')).includes(q)) continue;
    const groups=kinds.map(k=>group(c,k,tasks));
    if (filter!=='all' && !(filter==='done'?groups.every(g=>g.done):groups.some(g=>g[filter]))) continue;
    const rank=groups.some(g=>g.overdue)?0:groups.some(g=>g.open)?1:groups.some(g=>g.attention)?2:3;
    const label=c.extra?'Из договора · без кода':[c.code,c.short].filter(Boolean).join(' · ');
    const paid=tasks.length ? sub('По ПП · '+money(sum(tasks))) : '';
    rows.push({rank,html:`<details><summary class="rent-grid ${kinds.length===1?'single':''}">
      <div><b>${escape(c.name)}</b>${sub(escape(label))}${paid}</div>${groups.map(g=>g.html).join('')}
      </summary>${tasks.map(taskInfo).join('')||'<div class="rent-task">Задач по выбранной статье за месяц не найдено.</div>'}</details>`});
  }
  el('rentList').innerHTML=`<div class="rent-grid rent-head ${kinds.length===1?'single':''}"><div>Копицентры · ${rows.length}</div>
    ${kinds.map(k=>'<span>'+names[k]+'</span>').join('')}</div>`+
    (rows.sort((a,b)=>a.rank-b.rank).map(x=>x.html).join('')||'<p>Нет совпадений. Измените фильтр.</p>');
}

function show(data) {
  result=data;
  const {tasks,review,issues}=data;
  const metrics=[[money(sum(tasks)),'По всем КЦ'],[tasks.reduce((n,t)=>n+t.payments.length,0),'Проведено ПП'],
    [tasks.filter(t=>!t.payments.length).length,'Задачи без ПП'],[tasks.filter(t=>t.mismatch).length,'Сумма отличается']];
  el('rentMetrics').innerHTML=metrics.map(([v,k])=>`<div><strong>${v}</strong>${k}</div>`).join('');
  el('rentReview').innerHTML=review.length+issues.length ? `<details><summary>Вне итога · ${review.length+issues.length} — проверить</summary>
    ${issues.map(i=>`<div class="rent-task">ПП №${escape(i.number)} от ${date(i.day)} · ${escape(i.reason)}</div>`).join('')}
    ${review.map(taskInfo).join('')}</details>`:'';
  status.textContent='Сверка на '+new Date(data.generated).toLocaleString('ru-RU',{timeZone:'Europe/Moscow'})+' МСК · КЦ '+data.centers.length+
    '. Нажмите строку для просмотра ПП и задач. Совместные ПП учтены в итоге один раз.';
  render();
  output.hidden=false;
}

function reset() {
  generation++;
  output.hidden=true;
  run.disabled=month.disabled=false;
  result=null;
  for (const id of ['rentList','rentReview','rentMetrics','rentStatus']) el(id).replaceChildren();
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
for (const id of ['rentSearch','rentFilter','rentKind']) el(id).oninput=()=>{ if(result) render(); };
el('rentForm').onsubmit=async event=>{
  event.preventDefault();
  if(run.disabled) return;
  reset();
  const token=generation, period=month.value, started=Date.now();
  run.disabled=month.disabled=true;
  let message='Подключаюсь к рабочему столу…';
  const update=()=>{if(token===generation) status.textContent=message+' '+Math.floor((Date.now()-started)/1000)+' с';};
  const timer=setInterval(update,1000);
  update();
  try {
    const request=await connect({rentControl:true});
    if(token!==generation) return;
    const data=await request('rent-control',{month:period},s=>{message=s; update();});
    if(token!==generation) return;
    if(data.month!==period) throw new Error('Получен другой период. Повторите сверку.');
    show(data);
  } catch(e) {
    if(token===generation) {
      status.classList.add('error');
      status.textContent=e.message || 'Сверку выполнить не удалось.';
    }
  } finally {
    clearInterval(timer);
    if(token===generation) run.disabled=month.disabled=false;
  }
};
