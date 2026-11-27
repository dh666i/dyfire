import React, {useEffect, useRef, useState} from 'react';
import {Link} from 'react-router-dom';
import {Button, StatusIcon} from './ui-controls.jsx';

const delay = (ms, signal) => new Promise((resolve,reject) => {
  const finish=()=>{signal.removeEventListener('abort',abort);resolve()};
  const timer=window.setTimeout(finish,ms);
  const abort=()=>{window.clearTimeout(timer);reject(new DOMException('Aborted','AbortError'))};
  signal.addEventListener('abort',abort,{once:true});
});

export default function AccountPreflight({account,csrf,api,taskCount}) {
  const [busy,setBusy]=useState(false);
  const [notice,setNotice]=useState(null);
  const [items,setItems]=useState([]);
  const [cursor,setCursor]=useState('');
  const [total,setTotal]=useState(0);
  const [remaining,setRemaining]=useState(0);
  const operation=useRef(null);
  const running=useRef(false);
  const mounted=useRef(true);
  useEffect(()=>()=>{mounted.current=false;operation.current?.abort()},[]);
  const run=async(nextCursor=cursor) => {
    if(running.current)return;
    running.current=true;
    operation.current?.abort();
    const controller=new AbortController();operation.current=controller;
    if(mounted.current){setBusy(true);setNotice({kind:'working',text:'正在打开云端会话，检查好友目标和续火入口…'})}
    try {
      const accepted=await api(`/api/accounts/${encodeURIComponent(account.id)}/preflight`,{method:'POST',signal:controller.signal,headers:{'Content-Type':'application/json'},body:JSON.stringify({csrf_token:csrf||'',cursor:nextCursor})});
      let current=accepted;
      const deadline=Date.now()+240000;
      while(['queued','running'].includes(current.status)&&Date.now()<deadline&&!controller.signal.aborted){
        await delay(document.visibilityState==='hidden'?6000:2200,controller.signal);
        current=await api(current.status_url,{signal:controller.signal});
      }
      if(controller.signal.aborted||!mounted.current)return;
      if(['queued','running'].includes(current.status))throw new Error('检查仍在队列中，可以返回此页面查看进度。');
      const result=current.result||{};
      if(current.status!=='succeeded'||result.error_code)throw new Error(result.summary||'巡查未完成，请稍后重试。');
      const checked=Array.isArray(result.items)?result.items:[];
      setItems(previous=>nextCursor?[...previous,...checked]:checked);
      setCursor(result.next_cursor||'');setTotal(Number(result.total)||checked.length);setRemaining(Number(result.remaining)||0);
      setNotice({kind:checked.some(item=>item.state!=='ready')?'attention':'success',text:result.summary||`已检查 ${checked.length} 个任务。`});
    }catch(error){if(error.name!=='AbortError'&&mounted.current)setNotice({kind:'error',text:error.message||'巡查暂时不可用，请重试。'})}
    finally{if(operation.current===controller){operation.current=null;running.current=false;if(mounted.current)setBusy(false)}}
  };
  return <section className="account-preflight" aria-label="账号任务巡查">
    <div className="account-preflight-head"><div><b>任务入口巡查</b><small>逐个确认近期启用任务的好友会话和消息入口，只读检查，不会发送消息。</small></div><Button variant="quiet" disabled={busy||taskCount<1} onClick={()=>run('')}>{busy?'正在检查…':items.length?'重新巡查':'开始巡查'}</Button></div>
    {notice&&<div className="account-preflight-feedback" role={notice.kind==='error'?'alert':'status'} data-state={notice.kind} aria-live="polite"><StatusIcon kind={notice.kind==='working'?'loading':notice.kind==='success'?'check':notice.kind==='error'?'warning':'info'}/><span>{notice.text}</span></div>}
    {items.length>0&&<><ul className="account-preflight-list">{items.map(item=><li key={item.task_id} data-state={item.state}><span className="account-preflight-state" aria-hidden="true">{item.state==='ready'?'✓':'!'}</span><span className="grow"><b>{item.name}</b><small>{item.summary}</small></span><Link to={`/studio?account=${encodeURIComponent(account.id)}`} className="text-action">任务</Link></li>)}</ul>{cursor&&remaining>0&&<Button variant="quiet" disabled={busy} onClick={()=>run(cursor)}>继续检查剩余 {remaining} 个</Button>}</>}
  </section>;
}
