const $=s=>document.querySelector(s); const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
async function api(url,opts){const r=await fetch(url,opts);if(!r.ok)throw new Error(await r.text());return r.json()}
async function refresh(){const [s,m,p]=await Promise.all([api('/api/status'),api('/api/matches'),api('/api/providers')]);$('#health').textContent='Local listo';$('#health').style.color='var(--accent)';$('#cards').innerHTML=[['Matches',s.matches],['Procesados',s.processed],['En revisión',s.pending_reviews],['Modo',s.mode]].map(x=>'<div class="card"><span class="muted">'+x[0]+'</span><strong>'+esc(x[1])+'</strong></div>').join('');$('#matches').innerHTML=m.length?'<table><thead><tr><th>Match</th><th>Equipos</th><th>Estado</th><th>Confianza</th></tr></thead><tbody>'+m.map(x=>'<tr><td>'+esc(x.match_number)+'</td><td>R '+esc(x.red_1||'—')+' · '+esc(x.red_2||'—')+' / B '+esc(x.blue_1||'—')+' · '+esc(x.blue_2||'—')+'</td><td>'+esc(x.status)+'</td><td>'+Math.round(x.confidence*100)+'%</td></tr>').join('')+'</tbody></table>':'<p class="muted">Aún no hay matches. Importa un video y crea uno.</p>';$('#providers').innerHTML=p.map(x=>'<div class="provider"><strong>'+esc(x.name)+'</strong><div class="'+(x.ready?'ready':'not-ready')+'">'+(x.ready?'Disponible':'No configurado')+'</div><small class="muted">'+x.capabilities.join(' · ')+'</small></div>').join('')}
async function startLive(form){
  const f=new FormData(form);
  const q=new URLSearchParams({url:f.get('url'),name:f.get('name')||'directo',signal_mode:'true'});
  if(f.get('event')?.trim())q.set('event',f.get('event').trim());
  try {
    await api('/api/streams/start?'+q,{method:'POST'});
    $('#liveMsg').textContent='Escuchando la trompeta en esta PC. NVIDIA NIM analizará los recortes confirmados.';
    pollStream();
  } catch(err){$('#liveMsg').textContent=err.message}
}
$('#upload').onsubmit=async e=>{e.preventDefault();try{const r=await api('/api/vods/import',{method:'POST',body:new FormData(e.target)});$('#uploadMsg').textContent='Importado: '+r.path;refresh()}catch(err){$('#uploadMsg').textContent=err.message}};
$('#youtubeLive').onsubmit=async e=>{e.preventDefault();startLive(e.target)};
$('#twitchLive').onsubmit=async e=>{e.preventDefault();startLive(e.target)};
for(const form of [$('#youtubeLive'),$('#twitchLive')]){
  const input=document.createElement('input');
  input.name='event'; input.placeholder='Código FTCScout (opcional)'; input.maxLength=24;
  input.setAttribute('aria-label','Código de evento FTCScout');
  form.querySelector('button').before(input);
}
$('#stopLive').onclick=async()=>{try{const r=await api('/api/streams/stop',{method:'POST'});$('#liveMsg').textContent='Captura detenida: '+(r.output||'sin archivo');pollStream();refresh()}catch(err){$('#liveMsg').textContent=err.message}};
const reportList = document.createElement('div');
$('#streamLog').closest('section').after(reportList);
reportList.onclick=async event=>{
  const button=event.target.closest('button[data-retry]');
  if(!button)return;
  button.disabled=true;
  try {
    await api('/api/streams/reports/'+encodeURIComponent(button.dataset.retry)+'/retry',{method:'POST'});
    await pollStream();
  } catch(err) {
    $('#liveMsg').textContent=err.message;
    button.disabled=false;
  }
};
async function pollStream(){
  try {
    const [s,reports]=await Promise.all([api('/api/streams/status'),api('/api/streams/reports')]);
    $('#streamState').textContent=({RECORDING:'Grabando',LISTENING:'Escuchando',IN_MATCH:'Grabando partido'})[s.status]||'Sin captura';
    $('#processText').textContent=s.output?'Último archivo: '+s.output:'Esperando un partido…';
    $('#streamLog').textContent=(s.logs||[]).map(x=>'['+x.time+'] '+x.message).join('\n')||'Sin eventos todavía.';
    const img=$('#streamFrame');
    if(s.preview_ready){img.hidden=false;img.src='/api/streams/frame?ts='+Date.now()}else{img.hidden=true}
    const labels={QUEUED:'En cola',ANALYZING:'Analizando',NEEDS_REVIEW:'Ficha completa · para revisión',INCOMPLETE:'Ficha incompleta',WAITING_RETRY:'Esperando reintento',AI_FAILED:'Error de análisis',LOCAL_TEST:'Prueba local'};
    const expanded = new Set([...reportList.querySelectorAll('details[open]')].map(detail=>detail.dataset.report));
    reportList.innerHTML='<section><h2>Recortes y análisis</h2>'+reports.map(r=>
      '<p><a href="/api/streams/reports/'+encodeURIComponent(r.id)+'" target="_blank" rel="noopener">'+
      esc(r.matchNumber ? 'Partido '+r.matchNumber : r.id)+'</a> · '+esc(labels[r.status]||r.status)+(r.stage?' ('+esc(r.stage)+')':'')+
      (r.provisionalReady?' · Ficha provisional disponible en Scouting':'')+
      (r.nextRetryAt && r.status !== 'ANALYZING'?' · Próximo intento '+esc(new Date(r.nextRetryAt*1000).toLocaleTimeString()):'')+
      (!r.nextRetryAt && ['AI_FAILED','LOCAL_TEST','NEEDS_REVIEW','INCOMPLETE'].includes(r.status)?' <button type="button" data-retry="'+esc(r.id)+'">'+(r.status==='NEEDS_REVIEW'?'Volver a analizar':'Analizar recorte')+'</button>':'')+'</p>'+
      (r.pendingFields?.length?'<details data-report="'+esc(r.id)+'"'+(expanded.has(r.id)?' open':'')+'><summary>'+r.pendingFields.length+' datos pendientes</summary><ul>'+
      r.pendingFields.map(field=>'<li>'+esc(field)+'</li>').join('')+'</ul></details>':'')
    ).join('')+(reports.length?'':'<p>Sin recortes todavía.</p>')+'</section>';
  } catch(err){$('#streamLog').textContent='Error consultando el proceso: '+err.message}
}
$('#match').onsubmit=async e=>{e.preventDefault();const f=new FormData(e.target);const body=Object.fromEntries(f);for(const k of ['red_1','red_2','blue_1','blue_2'])body[k]=body[k]?Number(body[k]):null;try{await api('/api/matches',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});e.target.reset();refresh()}catch(err){alert(err.message)}};
$('#export').onclick=async()=>{const r=await api('/api/exports',{method:'POST'});alert('Exportado '+r.matches+' matches y '+r.observations+' observaciones')};refresh().catch(e=>{$('#health').textContent='Backend no disponible';$('#health').style.color='var(--warn)'});pollStream();setInterval(pollStream,5000);
