import React, {useEffect, useRef, useState} from 'react';
import {Link} from 'react-router-dom';
import {Button} from './ui-controls.jsx';

const pending = status => status === 'queued' || status === 'running';

export default function AccountPreflight({account,csrf,api,taskCount}) {
  const path = `/api/accounts/${encodeURIComponent(account.id)}/preflight`;
  const [history,setHistory] = useState(null);
  const [error,setError] = useState('');
  const [busy,setBusy] = useState(false);
  const [reload,setReload] = useState(0);
  const [expanded,setExpanded] = useState(false);
  const request = useRef(null);
  const lock = useRef(false);
  useEffect(() => {
    const controller = new AbortController();
    let timer;
    async function read() {
      try {
        const result = await api(path,{signal:controller.signal});
        if (controller.signal.aborted) return;
        setHistory(result); setError('');
        if (pending(result.latest?.status)) timer=setTimeout(read, document.hidden?6000:2200);
      } catch (cause) {
        if (!controller.signal.aborted) setError(cause.message || '巡查记录暂时无法读取');
      }
    }
    read();
    return () => {controller.abort();clearTimeout(timer);};
  },[api,path,reload]);
  useEffect(() => () => request.current?.abort(),[path]);

  const start = async (cursor='') => {
    if (lock.current) return;
    const controller = new AbortController();
    request.current=controller; lock.current=true; setBusy(true); setError('');
    try {
      await api(path,{method:'POST',signal:controller.signal,headers:{'Content-Type':'application/json'},
        body:JSON.stringify({csrf_token:csrf,cursor,patrol_id:cursor?history?.patrol_id:''})});
      if (!controller.signal.aborted) {
        setHistory(old=>({...old,latest:{status:'queued'}}));
        setExpanded(false);
        setReload(i=>i+1);
      }
    } catch(cause) { if(!controller.signal.aborted)setError(cause.message || '巡查未能开始'); }
    finally {lock.current=false;if(!controller.signal.aborted)setBusy(false);}
  };
  const latest = history?.latest;
  const working = pending(latest?.status);
  const items = history?.items || [];
  const attention = items.filter(row => row.state !== 'ready');
  const visible = expanded ? items : attention;
  const checkedAt = history?.checked_at ? new Date(history.checked_at).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',month:'numeric',day:'numeric',hour:'2-digit',minute:'2-digit',hour12:false}) : '';
  return <section className="account-preflight" aria-label="账号任务巡查">
    <div className="account-preflight-head">
      <div><b>任务入口巡查</b><small role="status">{working ? (latest.status==='queued'?'正在等待账号空闲':'正在检查好友会话') :
        items.length ? `${checkedAt} · 已查 ${items.length} 位 · ${attention.length?attention.length+' 位需核对':'全部正常'}` :
        latest?.status==='failed' ? history.error : history?'尚无巡查结果':'正在读取记录…'}</small></div>
      <Button variant="quiet" disabled={busy||working||!history||taskCount<1} onClick={()=>start()}>{latest?'重新巡查':'开始巡查'}</Button>
    </div>
    {(error||(latest?.status==='failed'&&items.length>0))&&<div className="account-preflight-feedback" role="alert"><span>{error||history.error}</span>{error&&<button type="button" onClick={()=>setReload(i=>i+1)}>刷新结果</button>}</div>}
    {visible.length>0&&<ul className="account-preflight-list">{visible.map(item=><li key={item.task_id} data-state={item.state}>
      <span className="account-preflight-state" aria-hidden="true">{item.state==='ready'?'✓':'!'}</span>
      <span className="grow"><b>{item.name}</b><small>{item.summary}</small></span>
      <Link className="text-action" to={`/tasks/${encodeURIComponent(item.task_id)}/edit`} aria-label={`查看 ${item.name} 的任务`}>查看任务</Link>
    </li>)}</ul>}
    {items.length>attention.length&&<button type="button" className="text-action" aria-expanded={expanded} onClick={()=>setExpanded(!expanded)}>{expanded?'收起正常项':'查看全部结果'}</button>}
    {!working&&history?.remaining>0&&<Button variant="quiet" disabled={busy} onClick={()=>start(history.next_cursor)}>继续检查剩余 {history.remaining} 个</Button>}
  </section>;
}
