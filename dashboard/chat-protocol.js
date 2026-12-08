/* EX robot identity and diagnostics. Connection editing lives on page 05. */
window.ChatAccountPage = (() => {
  const $ = id => document.getElementById(id);
  const accountBase = '/api/v1/ex/chat/account';
  let initialized=false, account=null, dirty=false, loading=false, epoch=0, active='identity';
  const ready = () => Boolean(window.managementReady?.());
  const notice = (id, message='', error=false) => { const item=$(id);item.textContent=message;item.hidden=!message;item.classList.toggle('error',error); };
  const task = async work => { const expected=epoch;try { await work(); } catch(error) { if(expected===epoch)notice('chatAccountStatus',error.message,true); } };
  const node = (tag, cls, text) => {const item=document.createElement(tag);if(cls)item.className=cls;if(text!==undefined)item.textContent=text;return item;};
  const button = (label, work) => {const item=node('button','btn btn-ghost btn-sm',label);item.type='button';item.addEventListener('click',()=>task(async()=>{item.disabled=true;try{await work();}finally{item.disabled=false;}}));return item;};
  const post = (path, body) => apiJson(path,{method:'POST',body:JSON.stringify(body)});
  function paintAvatar(name, data) {
    const item=$('chatAccountAvatar');
    item.textContent=data?'':(name.trim()[0]||'A').toUpperCase();
    item.style.backgroundImage=data?`url(data:image/jpeg;base64,${data})`:'';
  }
  async function shrinkAvatar(file) {
    if(!file)return '';
    const bitmap=await createImageBitmap(file);
    const size=256, canvas=document.createElement('canvas');
    canvas.width=canvas.height=size;
    const scale=Math.min(size/bitmap.width,size/bitmap.height);
    const w=Math.round(bitmap.width*scale), h=Math.round(bitmap.height*scale);
    canvas.getContext('2d').drawImage(bitmap,Math.round((size-w)/2),Math.round((size-h)/2),w,h);
    bitmap.close?.();
    for(const quality of [0.82,0.7,0.55,0.4]){
      const url=canvas.toDataURL('image/jpeg',quality), data=url.slice(url.indexOf(',')+1);
      if(Math.floor(data.length*3/4)<=16*1024)return data;
    }
    throw new Error('头像压缩后仍超过 16 KiB，请换一张更简单的图片');
  }
  async function setAvatar(data) {
    await post(accountBase+'/profile',{avatar:data});
    await refresh();
    notice('chatAccountStatus',data?'头像已更新':'头像已清除');
  }
  const visible = () => document.visibilityState==='visible' && $('page-chat').getClientRects().length;
  function authState() {
    const allowed=ready();
    for(const id of ['chatAccountSave','chatAccountAdd','chatAccountRefresh'])$(id).disabled=!allowed;
    $('chatAuthPrompt').hidden=allowed;
    if(!allowed){
      notice('chatAccountStatus');$('chatIdentitySummary').textContent='等待认证';$('chatRelaySummary').textContent='等待认证';$('chatAgentSummary').textContent='应用管理凭据后读取连接';$('chatAgentDot').classList.remove('online');
      window.ChatDebugPage?.activate(false);
    }
  }
  function renderAccount(value) {
    account=value;window.ChatDebugPage?.contacts(value);
    $('chatIdentitySummary').textContent=value.card?.name||'未创建';
    $('chatRelaySummary').textContent=value.enabled?(value.online?'已连接':'连接中'):'未配置';
    $('chatContactSummary').textContent=`${(value.contacts||[]).filter(item=>item.state==='accepted').length} 位已接受的联系人`;
    $('chatAccountUid').textContent=value.uid||'待分配';
    paintAvatar(value.card?.name||'A',value.profile?.avatar||'');
    $('chatAccountCard').value=value.contact_code||'';$('chatAccountFingerprint').textContent=value.card?.id||'';$('chatAccountCopy').disabled=!value.contact_code;
    if(!dirty&&value.enabled){$('chatAccountName').value=value.card.name;$('chatAccountRelay').value=value.card.relay;$('chatAccountAutoAccept').checked=value.auto_accept;}
    const pending=(value.requests||[]).filter(request=>request.state==='pending');
    $('chatRequestCount').textContent=pending.length;$('chatRequestCount').hidden=!pending.length;
    const list=$('chatAccountRequests');if(list.contains(document.activeElement))return;list.replaceChildren();
    if(!pending.length)list.append(node('div','chat-empty small','暂无待处理申请'));
    for(const request of pending){
      const row=node('div','chat-request');row.append(node('strong','',request.card.name),node('p','',request.comment||'申请添加好友'));
      const detail=node('details','chat-details');detail.append(node('summary','','查看指纹'),node('small','chat-fingerprint',request.card.id));row.append(detail);
      for(const [label,approve]of[['接受',true],['拒绝',false]])row.append(button(label,async()=>{await post(accountBase+'/requests',{flag:request.flag,approve});await refresh();}));
      list.append(row);
    }
  }
  async function refresh() {
    authState();if(!ready()||loading)return;
    loading=true;const expected=epoch;
    try {
      const results=await Promise.allSettled([apiJson('/api/v1/ex/chat/onebot'),apiJson(accountBase)]);
      if(expected!==epoch)return;
      if(results[0].status==='fulfilled'){
        const value=results[0].value,connected=value.items.filter(item=>item.runtime.state==='connected').length;
        const listening=value.items.filter(item=>item.runtime.state==='listening').length;
        $('chatAgentSummary').textContent=connected?`${connected} 个 AstrBot 连接`:listening?`${listening} 个通信端监听中`:'暂无 AstrBot 连接';
        $('chatAgentDot').classList.toggle('online',connected>0);
      }
      if(results[1].status==='fulfilled')renderAccount(results[1].value);
      const error=results.find(item=>item.status==='rejected');if(error)throw error.reason;
      notice('chatAccountStatus');
      window.ChatDebugPage?.activate(active==='debug'&&ready());
    }finally{if(expected===epoch)loading=false;}
  }
  function showTab(tab){
    active=tab;
    for(const name of ['identity','debug']){
      const selected=name===tab,cap=name[0].toUpperCase()+name.slice(1),item=$('chatTab'+cap);
      item.setAttribute('aria-selected',String(selected));item.tabIndex=selected?0:-1;$('chat'+cap+'Panel').hidden=!selected;
    }
    window.ChatDebugPage?.activate(tab==='debug'&&ready());
  }
  function credentialChanged(){
    epoch++;account=null;dirty=false;loading=false;if(!initialized)return;
    $('chatAccountCard').value='';$('chatAccountFingerprint').textContent='';$('chatAccountCopy').disabled=true;
    $('chatAccountUid').textContent='未分配';paintAvatar('A','');
    $('chatAccountRequests').replaceChildren(node('div','chat-empty small','应用管理凭据后读取好友申请'));
    $('chatAccountName').value='';$('chatAccountRelay').value='';$('chatAccountAutoAccept').checked=false;
    window.ChatDebugPage?.clear();authState();
  }
  function init(){
    if(initialized)return;initialized=true;window.ChatDebugPage?.init();
    $('chatAccountRefresh').addEventListener('click',()=>task(refresh));
    $('chatAuthFocus').addEventListener('click',()=>{$('managementCredential').scrollIntoView({block:'center',behavior:'smooth'});$('managementCredential').focus();});
    $('chatOpenConnections').addEventListener('click',()=>switchPage('connections'));
    document.querySelectorAll('[data-chat-tab]').forEach((tab,index,tabs)=>{
      tab.addEventListener('click',()=>showTab(tab.dataset.chatTab));
      tab.addEventListener('keydown',event=>{if(!['ArrowRight','ArrowLeft','Home','End'].includes(event.key))return;event.preventDefault();const target=event.key==='Home'?0:event.key==='End'?tabs.length-1:(index+(event.key==='ArrowRight'?1:-1)+tabs.length)%tabs.length;showTab(tabs[target].dataset.chatTab);tabs[target].focus();});
    });
    $('chatIdentityForm').addEventListener('input',()=>{dirty=true;});
    $('chatIdentityForm').addEventListener('submit',event=>{event.preventDefault();task(async()=>{const button=$('chatAccountSave');button.disabled=true;try{const value=await post(accountBase,{name:$('chatAccountName').value.trim(),relay:$('chatAccountRelay').value.trim(),auto_accept:$('chatAccountAutoAccept').checked});dirty=false;renderAccount(value);await refresh();notice('chatAccountStatus','机器人身份已保存');}finally{button.disabled=false;}});});
    $('chatAccountCopy').addEventListener('click',()=>task(async()=>{await navigator.clipboard.writeText($('chatAccountCard').value);notice('chatAccountStatus','已复制机器人名片');}));
    $('chatAccountAvatarPick').addEventListener('click',()=>$('chatAccountAvatarFile').click());
    $('chatAccountAvatarFile').addEventListener('change',event=>{const file=event.target.files?.[0];event.target.value='';if(!file)return;task(async()=>setAvatar(await shrinkAvatar(file)));});
    $('chatAccountAvatarClear').addEventListener('click',()=>task(()=>setAvatar('')));
    $('chatContactForm').addEventListener('submit',event=>{event.preventDefault();task(async()=>{await post(accountBase+'/contacts',{code:$('chatAccountContact').value.trim()});$('chatAccountContact').value='';await refresh();notice('chatAccountStatus','联系人已添加');});});
    setInterval(()=>{if(visible()&&ready())task(refresh);},4000);
    window.addEventListener('beforeunload',event=>{if(dirty){event.preventDefault();event.returnValue='';}});
    authState();
  }
  function enter(){init();showTab(active);task(refresh);}
  return {init,enter,refresh,credentialChanged};
})();
