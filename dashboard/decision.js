/* Source/model identity and rank are read back from EX after every edit. */
window.DecisionPage = (() => {
  const base='/api/v1/ex/decision';
  let root, data, view, selected='', visible=false, busy=false, editor=null, serial=0, timer, noticeTimer;
  const catalogs=new Map(), tests=new Map();
  const $=id=>document.getElementById(id);
  const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const key=(id,m)=>JSON.stringify([id,m]);
  const labels={fast:'顺畅',available:'可用',slow:'缓慢',timeout:'超时',error:'连接失败'};
  const errors={source_busy:'该实例还有请求正在处理，请稍后再试。',restart_required:'该实例发生异常，需恢复。',revision_conflict:'配置已在别处更改，请按最新顺位重试。',session_conflict:'EX 已重启，请重新核对。',decision_must_be_disabled:'请先停用小脑，再修改配置。',mode_must_be_disabled:'请先停用小脑，再修改配置。',source_in_use:'请先移除使用列表中该供应商的模型。',new_url_requires_new_key:'服务地址已更改，请重新填写密钥。',http_401:'密钥无效',http_403:'供应商拒绝访问',http_404:'接口不存在，请检查服务根地址',deadline_exceeded:'请求超时',invalid_service_url:'请输入 HTTPS 服务根地址，或本机回环 HTTP 地址。',transport_failure:'连接供应商失败',missing_or_invalid_secret:'请填写供应商密钥。',invalid_secret_value:'密钥格式无效。',no_available_actions:'没有已启用的动作插件。',empty_model_queue:'该模式的使用列表为空。'};
  const describe=c=>errors[c]||c||'无法连接到 EX';
  async function api(path,body) {
    const res=await managementFetch(base+path,{method:body?'POST':'GET',cache:'no-store',
      headers:{'Content-Type':'application/json'},...(body?{body:JSON.stringify(body)}:{})});
    const out=await res.json();
    if(!res.ok||out.ok===false)throw Error(describe(out.code));
    return out;
  }
  const ver=()=>({ex_session:data.ex_session,expected_revision:data.revision});
  const modeOf=s=>s.kind==='openai_json'?'llm':'decision';
  const btn=(op,title,attrs='',disabled=false)=>'<button type="button" class="btn btn-ghost btn-sm" data-op="'+op+'" '+attrs+(disabled||busy?' disabled':'')+'>'+esc(title)+'</button>';
  const attrs=(s,m)=>'data-id="'+esc(s)+'" data-model="'+esc(m)+'"';
  function toast(msg,grade='info'){
    const t=$('brainToast'); if(!t)return;
    t.textContent=msg;t.dataset.grade=grade;t.hidden=false;clearTimeout(noticeTimer);noticeTimer=setTimeout(()=>{t.hidden=true;},7500);
  }
  function install(result){
    if(data && (data.ex_session!==result.ex_session||data.revision!==result.revision)){tests.clear();catalogs.clear();}
    data=result;
    const sources=data.router.sources.filter(s=>modeOf(s)===data.router.mode);
    if(!sources.some(s=>s.id===selected))selected=data.router.queues[data.router.mode][0]?.source||sources[0]?.id||'';
  }
  async function read(){
    const tag=++serial;
    try {
      const [a,b]=await Promise.all([api('/router'),api('/view')]);
      if(!visible||tag!==serial||busy)return;
      const changed=!data||data.ex_session!==a.ex_session||data.revision!==a.revision||JSON.stringify(data.active)!==JSON.stringify(a.active)||JSON.stringify(view?.ex)!==JSON.stringify(b.ex);
      install(a);view=b;if(changed&&!editor)render();
    } catch(e){if(visible&&tag===serial)toast(e.message,'error');}
  }
  function render(){
    const box=$('brainContent');if(!box||!data)return;
    const r=data.router, mode=r.mode, srcs=r.sources.filter(s=>modeOf(s)===mode), s=srcs.find(row=>row.id===selected);
    const rows=r.queues[mode], direct=mode==='decision'&&r.direct;
    const enabled=view?.ex?.can_stop, lock=enabled||busy;
    const out=data.active, act=out&&data.runtime_mode!=='disabled'&&data.effective_revision===data.revision? r.sources.find(p=>p.id===out.source):null;
    const opts=srcs.map(v=>'<option value="'+esc(v.id)+'" '+(v.id===selected?'selected':'')+'>'+esc(v.name)+'</option>').join('');
    const modes=['decision','llm'].map(m=>'<button class="brain-tab" type="button" aria-pressed="'+(mode===m)+'" data-op="mode" data-id="'+m+'" '+(lock||mode===m?'disabled':'')+'>'+(m==='llm'?'LLM':'决策模型')+'</button>').join('');
    const catalog=s?(catalogs.get(s.id)||s.models):null;
    const probe=(id,m)=>{const v=tests.get(key(id,m));return btn('probe',v?labels[v.grade]+' · '+v.latency_ms+' ms':'测试连通性',attrs(id,m)+' data-grade="'+(v?.grade||'')+'"');};
    let html='<div class="brain-top"><div class="brain-tabs" aria-label="控制模式">'+modes+'</div><div class="brain-actions"><span>'+esc(({running:'已启用',disabled:'已停用',failed:'启用失败',starting:'启动中',stopping:'停用中',uncertain:'状态待确认'})[view?.ex?.state]||'读取状态中')+'</span>'+btn(enabled?'stop':'start',enabled?'停用小脑':'启用小脑','',enabled?false:!view?.ex?.can_start)+'</div></div>';
    html+='<section class="panel brain-panel"><div class="brain-heading"><div><small>01 / PROVIDERS</small><h2>供应商</h2></div>'+btn('new','＋ 新增供应商','',lock)+'</div>';
    if(srcs.length)html+='<div class="brain-controls"><select id="brainSource" class="config-input" aria-label="选择供应商" '+(busy?'disabled':'')+'>'+opts+'</select>'+btn('edit','编辑','',lock)+btn('fetch','获取模型')+'</div>';
    else html+='<p class="brain-note">添加供应商，填写服务 URL 和 API Key 即可获取模型。</p>';
    if(s) html+='<div class="brain-url">'+esc(s.url)+'</div>';
    if(catalog)html+=catalog.length?'<div class="brain-catalog">'+catalog.map(m=>{
      const added=rows.some(v=>v.source===s.id&&v.model===m);
      return '<div class="brain-row"><strong>'+esc(m)+'</strong><div>'+probe(s.id,m)+btn('add',added?'已添加':'＋ 添加',attrs(s.id,m),added||lock)+'</div></div>';}).join('')+'</div>':'<p class="brain-note">供应商没有返回模型。</p>';
    if(s&&!catalog)html+='<p class="brain-note">点击「获取模型」读取此供应商的可用模型。</p>';
    html+='</section><section class="panel brain-panel"><div class="brain-heading"><div><small>02 / PRIORITY</small><h2>使用列表</h2></div><span>'+rows.length+' 个模型</span></div><p class="brain-note">每次从第一顺位开始；同一模型连续超时 3 次后转至下一位。每次上限 20,000 ms。旧请求尚未退出时跳过同一实例。</p>';
    if(mode==='decision')html+='<label class="brain-direct"><input type="checkbox" id="brainDirect" '+(r.direct?'checked ':'')+(lock?'disabled':'')+'> 结构化动作直通 <small>使用上层提供的动作与参数，跳过模型列表</small></label>';
    if(act)html+='<p class="brain-note">最近调用：'+esc(act.name)+' / '+esc(out.model)+' · 第 '+out.rank+' 顺位，第 '+out.attempt+' 次尝试</p>';
    if(!rows.length)html+='<div class="brain-empty">还没有使用中的模型。可在上方模型列表中点击「添加」。</div>';
    rows.forEach((v,i)=>{const id=attrs(v.source,v.model),p=r.sources.find(x=>x.id===v.source);
      html+='<div class="brain-row brain-rank"><span class="brain-index">'+String(i+1).padStart(2,'0')+'</span><div class="brain-name"><strong>'+esc(v.model)+'</strong><small>'+esc(p?.name)+(i===0&&!direct?' · 首选':'')+'</small></div><div>'+probe(v.source,v.model)+btn('up','↑',id+' aria-label="上移 '+esc(v.model)+'"',lock||i===0)+btn('down','↓',id+' aria-label="下移 '+esc(v.model)+'"',lock||i===rows.length-1)+btn('remove','移除',id,lock)+'</div></div>';});
    box.innerHTML=html+'</section>';
  }
  function openEditor(edit){
    const s=edit?data.router.sources.find(x=>x.id===selected):null;
    editor={s,version:ver()};const form=$('brainForm');form.reset();
    const types=data.router.mode==='llm'?[['openai_json','Chat Completions 兼容']]:[['jev','Jev'],['laya','Laya']];
    form.kind.innerHTML=types.map(([v,n])=>'<option value="'+v+'">'+n+'</option>').join('');
    form.kind.disabled=!!s; form.kind.value=s?.kind||types[0][0];
    form.elements.name.value=s?.name||'';form.url.value=s?.url||'';form.key.placeholder=s?.has_key?'留空保留原密钥':'本机无认证服务可留空';
    $('brainEditorTitle').textContent=edit?'编辑供应商':'新增供应商';$('brainDelete').hidden=!edit;$('brainFormError').textContent='';
    $('brainDialog').showModal(); form.elements.name.focus();
  }
  function close(){editor=null;$('brainForm').key.value='';if($('brainDialog').open)$('brainDialog').close();}
  async function fetchModels(id){
    const result=await api('/router/models',{...ver(),source:id});
    if(result.revision!==data.revision||result.ex_session!==data.ex_session)return;
    catalogs.set(id,result.models);
    toast('已获取 '+result.models.length+' 个模型');
  }
  async function write(args,version){
    const old=new Map(catalogs);const d=await api('/router',{...(version||ver()),...args});install(d);
    if(['up','down','add','remove','mode','direct'].includes(args.op))for(const [k,v] of old)catalogs.set(k,v);
    return d;
  }
  async function action(op,id,m){
    if(busy)return;
    if(op==='new'||op==='edit'){openEditor(op==='edit');return;}
    if(op==='close'){close();return;}
    if(op==='delete'&&!window.confirm('删除这个供应商？'))return;
    busy=true;serial++;render();
    try {
      if(op==='save'){
        const f=$('brainForm'), s=editor.s;
        const d=await write({op:s?'edit':'source',...(s?{id:s.id}:{kind:f.kind.value}),name:f.elements.name.value.trim(),url:f.url.value.trim(),key:f.key.value},editor.version);
        selected=d.source_id;close();toast('供应商已保存');await fetchModels(selected);
      }else if(op==='delete'){await write({op:'delete',id:editor.s.id},editor.version);close();}
      else if(op==='source'){selected=id;if(!catalogs.has(id))await fetchModels(id);}
      else if(op==='fetch')await fetchModels(selected);
      else if(op==='probe'){
        const d=await api('/router/probe',{...ver(),source:id,model:m});
        tests.set(key(id,m),d);toast(m+'：'+labels[d.grade]+' · '+d.latency_ms+' ms'+(d.error?' · '+describe(d.error):''),d.grade);
      }else if(op==='start'||op==='stop'){
        const d=await api(op==='start'?'/mode':'/stop',{...ver(),...(op==='start'?{mode:'execute'}:{reason:'dashboard_stop'})});
        for(let i=0;i<120;i++){await new Promise(resolve=>setTimeout(resolve,250));const x=(await api('/operations/'+d.operation_id)).operation;
          if(['pending','running'].includes(x.state))continue;
          if(x.state!=='succeeded')throw Error(describe(x.error_code||x.code||x.state));break;}
      }else if(op==='mode')await write({op,mode:id});
      else if(op==='direct')await write({op,enabled:!data.router.direct});
      else await write({op,source:id,model:m});
    }catch(e){if(editor)$('brainFormError').textContent=e.message;toast(e.message,'error');}
    finally{busy=false;render();if(visible)await read();}
  }
  function init(){
    if(root)return;root=$('brainRoot');
    root.innerHTML='<div id="brainContent"><p>正在读取配置…</p></div><div id="brainToast" role="status" aria-live="polite" hidden></div><dialog id="brainDialog" aria-labelledby="brainEditorTitle"><form id="brainForm"><h2 id="brainEditorTitle"></h2><label>供应商名称<input name="name" maxlength="80" class="config-input" required></label><label>协议<select name="kind" class="config-input"></select></label><label>服务 URL<input name="url" type="url" class="config-input" placeholder="https://api.example.com/v1" required></label><label>API Key<input name="key" type="password" class="config-input" autocomplete="new-password"></label><p id="brainFormError" role="alert"></p><div class="brain-controls"><button type="button" id="brainDelete" class="btn btn-ghost" data-op="delete">删除</button><button type="button" class="btn btn-ghost" data-op="close">取消</button><button class="btn btn-primary" type="submit">保存并获取模型</button></div></form></dialog>';
    root.addEventListener('click',e=>{const b=e.target.closest('[data-op]');if(b)action(b.dataset.op,b.dataset.id,b.dataset.model);});
    root.addEventListener('change',e=>{if(e.target.id==='brainSource')action('source',e.target.value);if(e.target.id==='brainDirect')action('direct');});
    $('brainForm').onsubmit=e=>{e.preventDefault();action('save');};
    $('brainDialog').addEventListener('cancel',e=>{if(busy)e.preventDefault();else close();});
  }
  function enter(){init();visible=true;clearInterval(timer);read();timer=setInterval(()=>{if(!busy&&!editor&&!document.hidden)read();},4000);}
  function leave(){if(busy||editor&&!window.confirm('放弃未保存的供应商修改？'))return false;close();visible=false;clearInterval(timer);serial++;return true;}
  return {init,enter,leave,refresh:()=>visible&&!busy&&read(),notify:()=>{},connectionChanged:()=>{},hasDraft:()=>!!editor};
})();
