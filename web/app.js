const $=s=>document.querySelector(s), $$=s=>document.querySelectorAll(s); let state={},formDirty=false,formReady=false,resumeSignature='';
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
async function api(url,opts={}){const r=await fetch(url,{headers:{'Content-Type':'application/json'},...opts});const x=await r.json();if(!r.ok)throw Error(x.error||r.statusText);return x}
function fill(s){const f=$('#form');Object.entries(s).forEach(([k,v])=>{const el=f.elements[k];if(!el)return;if(el.type==='checkbox')el.checked=v;else el.value=v});$('#thresholdOut').textContent=s.match_threshold+' из 100'}
// Keep the DOM untouched while a card is being read. Polling may change a
// vacancy's status or remove it from the shortlist; apply that only after closing.
function renderCards(selector, vacancies, emptyMessage){
 const container=$(selector);
 if(container.querySelector('details[open]'))return;
 const html=vacancies.map(card).join('')||`<p class="muted">${esc(emptyMessage)}</p>`;
 if(container._cardsHTML===html)return;
 container.innerHTML=html;
 container._cardsHTML=html;
}
function renderHistoryControls(x){
 const busy=x.worker?.running||x.captcha_browser?.running;
 $('#clearHistory').disabled=Boolean(busy);
 $('#clearHistoryHint').textContent=busy?'Для очистки остановите поиск и завершите текущую проверку HH.':'Отклики, избранное и заметки сохранятся.';
}
function renderCaptchaWarning(x){
 const warning=$('#searchWarning'),w=x.worker||{},captchaRows=(x.vacancies||[]).filter(v=>v.status==='error'&&v.captcha_url),row=captchaRows.find(v=>v.captcha_url===w.captcha_url)||(w.captcha_url?null:captchaRows.find(v=>v.captcha_retry_available)),url=w.captcha_url||row?.captcha_url||'';
 if(x.captcha_browser?.running){
  warning.hidden=false;
  warning.innerHTML=`${esc(x.captcha_browser.message)} <button type="button" class="secondary" id="openCurrentCaptcha">Открыть проверку HH</button>`;
  $('#openCurrentCaptcha').onclick=()=>{if(!$('#captchaBrowserDialog').open)$('#captchaBrowserDialog').showModal();refreshCaptchaBrowser()};
  return;
 }
 if(url){
  const serverBrowser=/^https:\/\/(?:www\.)?hh\.ru\/account\/captcha(?:\?|$)/.test(url);
  const retryRow=row?.captcha_retry_available?row:null;
  warning.hidden=false;
  const buttonLabel=retryRow?`Проверить на сервере и повторить отклик: ${esc(retryRow.name)}`:'Открыть в Chromium на Ubuntu';
  const guidance=retryRow?'После проверки сервис автоматически повторит сохранённый ручной отклик.':'После успешной проверки включённый поиск продолжится автоматически. Перезапускать его во время проверки не нужно.';
  warning.innerHTML=`⚠ HH требует пройти проверку${row?` для вакансии «${esc(row.name)}»`:""}. <a href="${esc(url)}" target="_blank" rel="noopener">Открыть CAPTCHA в браузере Windows →</a> ${serverBrowser?`<button type="button" class="secondary" id="openCaptchaOnServer">${buttonLabel}</button>`:''}<br><small>${guidance}</small>`;
  if(serverBrowser)$('#openCaptchaOnServer').onclick=()=>openCaptchaBrowser(retryRow?.id||'',Boolean(retryRow));
  return;
 }
 warning.hidden=!(w.source_errors?.length||w.search_warning&&w.empty_cycles>=3);
 warning.textContent=w.source_errors?.length?w.source_errors.join(' '):warning.hidden?'':`⚠ ${w.search_warning}. Пустых циклов подряд: ${w.empty_cycles}. Попробуйте расширить регион, снизить зарплату или отключить строгие фильтры.`;
}
let captchaBrowserRevision=-1,captchaAnswerRevision=null;
function updateCaptchaBrowser(a={}){
 captchaAnswerRevision=a.revision;
 $('#manualCaptchaInput').hidden=!a.captcha||!['recognizing','cooldown'].includes(a.stage);
 $('#captchaBrowserMessage').textContent=a.message||'Подключаю Chromium на сервере…';
 const image=$('#captchaBrowserImage'),row=$('#captchaBrowserAnswerRow');
 image.hidden=!a.captcha;row.hidden=a.stage!=='captcha';
 if(a.captcha&&captchaBrowserRevision!==a.revision){image.src=a.captcha;captchaBrowserRevision=a.revision}
 if(!a.captcha)image.removeAttribute('src');
 $('#submitCaptchaBrowserAnswer').disabled=!a.running||a.stage!=='captcha';
}
async function openCaptchaBrowser(vacancyId='',retryApply=false){
 captchaBrowserRevision=-1;$('#captchaBrowserAnswer').value='';$('#captchaBrowserMessage').textContent='Запускаю Chromium на сервере…';$('#captchaBrowserImage').hidden=true;$('#captchaBrowserAnswerRow').hidden=true;
 $('#captchaBrowserDialog').showModal();
 try{const a=await api('/api/captcha/browser/start',{method:'POST',body:JSON.stringify({vacancy_id:vacancyId,retry_apply:retryApply})});updateCaptchaBrowser(a)}catch(e){$('#captchaBrowserMessage').textContent=e.message}
}
async function refreshCaptchaBrowser(){try{updateCaptchaBrowser(await api('/api/captcha/browser/state'))}catch(e){$('#captchaBrowserMessage').textContent=e.message}}
function render(x){state=x;renderHistoryControls(x);const w=x.worker,rs=x.auth.resumes||[],sel=$('#resume'),sig=rs.map(r=>r.id).join('|'),effective={...x.settings,resume_id:x.settings.resume_id||(rs.length===1?rs[0].id:'')};if(sig!==resumeSignature){const current=formDirty?sel.value:effective.resume_id;sel.innerHTML='<option value="">Выберите резюме</option>'+rs.map(r=>`<option value="${esc(r.id)}">${esc(r.title)}</option>`).join('');sel.value=current;resumeSignature=sig}if(!formDirty){fill(effective);formReady=true}$('#status').textContent=w.running?'Поиск запущен':'Поиск остановлен';const sourceInfo=Object.entries(w.sources||{}).map(([key,value])=>`${key==='resume'?'По резюме':'По профессиям'}: ${value.found}`).join(' · ');const searchInfo=sourceInfo?' · '+sourceInfo:w.pages_available?` · HH найдено: ${w.found}, новых: ${w.cycle_new||0}, страниц: ${w.pages_available}`:'';$('#phase').textContent=(w.last_error&&!w.running?'Ошибка: '+w.last_error:({idle:'Ожидание',starting:'Запуск',searching:'Поиск',waiting:'Пауза между циклами',stopping:'Остановка',recovering:`Ожидаем восстановления, повтор через ${w.retry_in||0} с`}[w.phase]||w.phase))+searchInfo;const warning=$('#searchWarning');warning.hidden=!(w.captcha_url||w.source_errors?.length||w.search_warning&&w.empty_cycles>=3);if(w.captcha_url){warning.innerHTML=`⚠ HH требует пройти проверку. <a href="${esc(w.captcha_url)}" target="_blank" rel="noopener">Пройти CAPTCHA →</a> После проверки запустите поиск снова.`}else{warning.textContent=w.source_errors?.length?w.source_errors.join(" "):warning.hidden?'':`⚠ ${w.search_warning}. Пустых циклов подряд: ${w.empty_cycles}. Попробуйте расширить регион, снизить зарплату или отключить строгие фильтры.`}$('#dot').style.background=w.running?'#9acb18':'#ef665b';$('#start').disabled=w.running;$('#stop').disabled=!w.running;$('#auth').textContent=x.auth.authorized?`${x.auth.user.first_name||'HH'} ✓`:'Войти через HH';renderAuth(x.browser_auth||{});$('#count').textContent=x.vacancies.length;
 const tests=x.vacancies.filter(v=>v.status==='manual_test');const shortlist=x.vacancies.filter(v=>v.score!=null&&v.score>=x.settings.match_threshold&&['ready','below_threshold','error','new'].includes(v.status));$('#shortCount').textContent=shortlist.length;$('#testCount').textContent=tests.length;renderCards('#shortCards',shortlist,'Вакансий в очереди пока нет.');renderCards('#testCards',tests,'Вакансий с обязательными тестами пока нет.');renderCards('#cards',x.vacancies,'Результаты появятся после запуска поиска.');
 $('#dailyUsage').textContent=`Откликов и неподтверждённых попыток сегодня (UTC): ${x.metrics?.daily_used||0}. Лимит: ${x.settings.daily_apply_limit||'без ограничений'}.`;
 renderCards('#favoriteCards',x.vacancies.filter(v=>v.favorite),'Добавьте вакансию в избранное.');
 renderCards('#trackingCards',x.vacancies.filter(v=>v.outcome||v.status==='applied'),'Отметьте результат в карточке вакансии.');
 renderCaptchaWarning(x);
 const groups=x.metrics?.groups||[];
 $('#metrics').innerHTML=groups.length?'<div class="table-scroll"><table><thead><tr><th>Резюме / запрос</th><th>Всего</th><th>Отклик</th><th>Ответ</th><th>Собеседование</th><th>Отказ</th><th>Оффер</th></tr></thead><tbody>'+groups.map(g=>`<tr><td>${esc(rs.find(r=>r.id===g.resume_id)?.title||g.resume_id||'Не указано')}<br><small>${esc(g.search_query)}</small></td>${['total','applied','reply','interview','rejected','offer'].map(k=>`<td>${Number(g[k])||0}</td>`).join('')}</tr>`).join('')+'</tbody></table></div>':'';
 $('#log').innerHTML=x.events.map(e=>`<div class="${e.level==='error'?'error-text':''}">${esc(e.created_at)} · ${esc(e.message)}</div>`).join('')||'Событий пока нет.'}
document.addEventListener('toggle',event=>{
 const detail=event.target;
 if(detail.matches?.('.cards details')&&detail.isConnected&&!detail.open&&state.vacancies)render(state);
},true);
document.addEventListener('click',event=>{
 const button=event.target.closest('[data-captcha-vacancy]');
 if(button)openCaptchaBrowser(button.dataset.captchaVacancy,true);
});
async function refresh(){try{render(await api('/api/state'))}catch(e){$('#notice').textContent=e.message}}
$$('nav button').forEach(b=>b.onclick=()=>{$$('nav button,.tab').forEach(x=>x.classList.remove('active'));b.classList.add('active');$('#'+b.dataset.tab).classList.add('active')});
$$('[data-query]').forEach(b=>b.onclick=()=>{const q=$('#form').elements.search_text;q.value=b.dataset.query;q.dispatchEvent(new Event('input',{bubbles:true}));q.focus()});
$('#form').oninput=e=>{if(!formReady)return;formDirty=true;if(e.target.name==='match_threshold')$('#thresholdOut').textContent=e.target.value+' из 100';if(e.target.name==='auto_apply'&&e.target.checked)$('#form').elements.dry_run.checked=false;if(e.target.name==='dry_run'&&e.target.checked)$('#form').elements.auto_apply.checked=false;$('#notice').textContent='Есть несохранённые изменения'};
function formValue(){const f=$('#form'),o=Object.fromEntries(new FormData(f));['dry_run','auto_apply','require_cover_letter','remote_only','auto_solve_tests','auto_solve_captcha'].forEach(k=>o[k]=f.elements[k].checked);return o}
async function saveSettings(){const saved=await api('/api/settings',{method:'POST',body:JSON.stringify(formValue())});state.settings=saved;formDirty=false;fill(saved);$('#notice').textContent='Настройки сохранены';return saved}
$('#form').onsubmit=async e=>{e.preventDefault();try{await saveSettings()}catch(e){$('#notice').textContent='Ошибка: '+e.message}};
function renderAuth(a){const d=$('#authDialog');if(!d.open)return;const input=$('#authInput'),label=$('#authInputLabel span'),img=$('#captchaImage'),btn=$('#authSubmit');$('#authMessage').textContent=a.message||'Введите email или телефон. HH отправит одноразовый код.';img.style.display=a.captcha?'block':'none';if(a.captcha)img.src=a.captcha;if(a.stage==='captcha'){label.textContent='Текст с картинки';input.disabled=false;btn.disabled=false;btn.textContent='Отправить captcha'}else if(a.stage==='code'){label.textContent='Одноразовый код';input.disabled=false;btn.disabled=false;btn.textContent='Подтвердить код'}else if(['starting','redirect','exchange'].includes(a.stage)){label.textContent='Ожидание';input.disabled=true;btn.disabled=true;btn.textContent='Подождите…'}else if(a.stage==='done'){label.textContent='Готово';input.disabled=true;btn.disabled=false;btn.textContent='Закрыть'}else{label.textContent='Email или телефон';input.disabled=false;btn.disabled=false;btn.textContent=a.stage==='error'?'Начать заново':'Продолжить'}}
$('#auth').onclick=async()=>{if((state.browser_auth||{}).stage==='done'){try{await api('/api/auth/browser/reset',{method:'POST',body:'{}'});await refresh()}catch(e){alert(e.message);return}}$('#authInput').value='';$('#authDialog').showModal()};
$('#authSubmit').onclick=async()=>{const a=state.browser_auth||{},input=$('#authInput'),value=input.value;try{if(a.stage==='done')return $('#authDialog').close();if(a.stage==='captcha'||a.stage==='code'){await api('/api/auth/browser/submit',{method:'POST',body:JSON.stringify({kind:a.stage,value})})}else{await api('/api/auth/browser/start',{method:'POST',body:JSON.stringify({username:value})})}input.value='';await refresh()}catch(e){$('#authMessage').textContent=e.message}};
$('#submitCaptchaBrowserAnswer').onclick=async()=>{const input=$('#captchaBrowserAnswer'),button=$('#submitCaptchaBrowserAnswer');button.disabled=true;try{await api('/api/captcha/browser/submit',{method:'POST',body:JSON.stringify({answer:input.value,revision:captchaAnswerRevision})});input.value='';$('#captchaBrowserMessage').textContent='Ответ отправлен HH, ожидаю результат…'}catch(e){$('#captchaBrowserMessage').textContent=e.message;button.disabled=false}};
$('#manualCaptchaInput').onclick=async()=>{try{updateCaptchaBrowser(await api('/api/captcha/browser/manual',{method:'POST',body:'{}'}))}catch(e){$('#captchaBrowserMessage').textContent=e.message}};
$('#closeCaptchaBrowser').onclick=async()=>{try{await api('/api/captcha/browser/stop',{method:'POST',body:'{}'})}catch(e){}$('#captchaBrowserDialog').close()};
$('#start').onclick=async()=>{const n=$('#notice');n.textContent='Сохраняю настройки и запускаю…';try{const s=await saveSettings();if(!s.resume_id)throw Error('Выберите резюме');await api('/api/worker/start',{method:'POST',body:'{}'});n.textContent=s.dry_run?'Поиск запущен в тестовом режиме — отклики не отправляются':s.auto_apply?'Поиск и отправка откликов запущены':'Поиск запущен — отклики отправляются вручную';await refresh()}catch(e){n.textContent='Ошибка запуска: '+e.message;await refresh()}};
$('#stop').onclick=async()=>{const n=$('#notice');try{await api('/api/worker/stop',{method:'POST',body:'{}'});n.textContent='Остановка запрошена';await refresh()}catch(e){n.textContent='Ошибка остановки: '+e.message}};
$('#clearHistory').onclick=async()=>{
 if(!confirm('Очистить историю поиска и оценки вакансий? Отклики, вакансии с неподтверждённой отправкой, пропущенные вакансии, избранное и заметки сохранятся. Удалённые результаты могут появиться снова при следующем поиске.'))return;
 const button=$('#clearHistory');button.disabled=true;
 try{const result=await api('/api/history/clear',{method:'POST',body:JSON.stringify({confirm:true})});$$('.cards details[open]').forEach(el=>el.open=false);await refresh();actionNotice(`История очищена: удалено ${result.deleted}, сохранено ${result.preserved} вакансий.`)}catch(e){actionNotice(e.message)}finally{renderHistoryControls(state)}
};
$('#testLm').onclick=async()=>{const n=$('#notice');n.textContent='Проверяю…';try{await api('/api/lm/test',{method:'POST',body:'{}'});n.textContent='LM Studio доступна'}catch(e){n.textContent='Ошибка: '+e.message}};


const statusLabels={new:'Ждёт оценки',ready:'Готово к отправке',below_threshold:'Ниже порога',applied:'Отправлено',manual_test:'Нужен тест',error:'Ошибка',skipped:'Пропущено',applying:'Отправляется',needs_review:'Нужна проверка',archived:'В архиве'};
const outcomeLabels={applied:'Отклик',reply:'Ответ',interview:'Собеседование',rejected:'Отказ',offer:'Оффер'};
function card(v){
 const locked=['applied','applying','needs_review','archived'].includes(v.status);
 const button=(action,label)=>`<button type="button" class="secondary" data-action="${action}" data-id="${esc(v.id)}">${label}</button>`;
 const captchaAction=v.captcha_url?`<p class="card-error"><a href="${esc(v.captcha_url)}" target="_blank" rel="noopener">Пройти проверку HH в Windows →</a><br><button type="button" class="secondary" data-captcha-vacancy="${esc(v.id)}">Пройти CAPTCHA на сервере и повторить отклик</button><br><small>После успешной проверки сервис повторит отклик только на эту вакансию.</small></p>`:'';
 const requirements=(v.requirements||[]).map(r=>`<li><b>${esc(r.requirement)}</b> <span class="muted">(${esc({required:'обязательное',preferred:'желательное',unspecified:'обязательность не указана'}[r.importance]||'')}; ${esc({met:'подтверждено',partial:'частично',unknown:'нет данных',missing:'не соответствует'}[r.match]||'')})</span>${r.evidence?`<p>В резюме: «${esc(r.evidence)}»</p>`:'<p>Подтверждение в резюме не найдено.</p>'}${r.gap?`<p>Пробел: ${esc(r.gap)}</p>`:''}</li>`).join('');
 return `<article class="card" data-vacancy-id="${esc(v.id)}"><div class="card-top"><div><span class="pill ${esc(v.status)}">${esc(statusLabels[v.status]||v.status)}</span> ${v.favorite?'<span class="pill">★ Избранное</span>':''} ${v.accredited_it?'<span class="pill ready">Аккредитованная IT</span>':''} ${v.remote?'<span class="pill">Удалённо</span>':''}<h3><a href="${esc(v.url)}" target="_blank" rel="noopener">${esc(v.name)}</a></h3><p class="muted">${esc(v.employer)}</p><small class="muted">${esc({keywords:"Источник: поиск по профессиям",resume:"Источник: подбор HH по резюме",legacy:"Ранее сохранённая вакансия"}[v.search_source||"legacy"])}</small></div><div class="score">${v.score==null?'—':`${v.score}<small>из 100</small>`}</div></div><p>${esc(v.verdict)}</p>${v.error?`<p class="card-error">${esc(v.error)}</p>`:''}${captchaAction}${v.status==='manual_test'?`<p><a href="${esc(v.url)}" target="_blank" rel="noopener">Пройти тест на HH →</a></p>`:''}${v.strengths?.length?'<b>Сильные стороны</b><ul>'+v.strengths.map(i=>`<li>${esc(i)}</li>`).join('')+'</ul>':''}${v.gaps?.length?'<b>Пробелы</b><ul>'+v.gaps.map(i=>`<li>${esc(i)}</li>`).join('')+'</ul>':''}${requirements?`<details data-section="requirements"><summary>Почему такая оценка</summary><ul class="requirements">${requirements}</ul><small>Сопоставление выполнено моделью; проверьте цитаты перед отправкой.</small></details>`:''}${v.letter?`<details data-section="letter"><summary>Сопроводительное письмо</summary><p class="letter">${esc(v.letter)}</p></details>`:''}${v.outcome?`<p><b>Результат: ${esc(outcomeLabels[v.outcome])}</b></p>`:''}${v.notes?`<p class="letter">${esc(v.notes)}</p>`:''}<div class="card-actions">${!locked&&v.status!=='skipped'?button('apply','Отправить')+button('apply-web','Отправить через сайт HH')+button('letter','Изменить письмо')+button('skip','Пропустить'):''}${!locked?button('reanalyze','Переоценить'):''}${v.status==='skipped'?button('restore','Вернуть в очередь'):''}${v.status==='needs_review'?button('verify','Проверить отклик'):''}${button('favorite',v.favorite?'Убрать из избранного':'В избранное')}${button('outcome','Отметить результат')}</div></article>`;
}
let editing=null;
let noticeTimer;
function actionNotice(message){const el=$('#actionNotice');el.textContent=message;el.hidden=false;clearTimeout(noticeTimer);noticeTimer=setTimeout(()=>{el.hidden=true},8000);}
document.addEventListener('click',async event=>{
 const btn=event.target.closest('[data-action]');if(!btn)return;
 const {id,action}=btn.dataset,v=state.vacancies.find(x=>x.id===id);if(!v)return;
 if(['letter','outcome'].includes(action)){
  editing={id,action};$('#editTitle').textContent=v.name;$('#letterLabel').hidden=action!=='letter';$('#outcomeFields').hidden=action!=='outcome';$('#editLetter').value=v.letter||'';$('#editOutcome').value=v.outcome||'';$('#editNotes').value=v.notes||'';$('#editNotice').textContent='';$('#editDialog').showModal();return;
 }
 btn.disabled=true;
 try{
  if(action==='apply-web'||action==='apply'&&state.application_transport==='browser'){
   captchaBrowserRevision=-1;$('#captchaBrowserAnswer').value='';
   updateCaptchaBrowser({stage:'starting',message:'Открываю форму отклика HH…'});
   $('#captchaBrowserDialog').showModal();
   updateCaptchaBrowser(await api(`/api/vacancies/${encodeURIComponent(id)}/apply-web`,{method:'POST',body:'{}'}));
   await refresh();return;
  }
  const result=await api(`/api/vacancies/${encodeURIComponent(id)}/${action}`,{method:'POST',body:JSON.stringify(action==='favorite'?{favorite:!v.favorite}:{})});
  actionNotice(action==='apply'?(result.status==='applied'?'Отклик отправлен':result.error||statusLabels[result.status]):action==='reanalyze'?'Вакансия будет переоценена при следующем цикле поиска; письмо будет сформировано заново.':'Сохранено');await refresh();
 }catch(e){if(action==='apply-web'||action==='apply'&&state.application_transport==='browser')updateCaptchaBrowser({stage:'error',message:e.message});actionNotice(e.message)}finally{btn.disabled=false}
});
$('#closeEdit').onclick=()=>$('#editDialog').close();
$('#editForm').onsubmit=async event=>{
 event.preventDefault();if(!editing)return;const btn=event.submitter;btn.disabled=true;
 try{const {id,action}=editing;const body=action==='letter'?{letter:$('#editLetter').value}:{outcome:$('#editOutcome').value,notes:$('#editNotes').value};await api(`/api/vacancies/${encodeURIComponent(id)}/${action}`,{method:'POST',body:JSON.stringify(body)});$('#editDialog').close();actionNotice('Сохранено');await refresh()}catch(e){$('#editNotice').textContent=e.message}finally{btn.disabled=false}
};
refresh();setInterval(refresh,5000);
setInterval(()=>{if($('#captchaBrowserDialog').open)refreshCaptchaBrowser()},1200);
