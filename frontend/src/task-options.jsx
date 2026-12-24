import React,{useState} from 'react';
import {Drawer} from './ui-dialog.jsx';
import {Button} from './ui-controls.jsx';
import './task-options.css';

const localDay=new Intl.DateTimeFormat('sv-SE',{timeZone:'Asia/Shanghai'});
export function pausedOn(task, at=Date.now()) {
  const day=localDay.format(at);
  return Boolean(task?.policy?.pause_start&&task.policy.pause_start<=day&&day<=task.policy.pause_end);
}

export function TaskOptions({task,csrf,request,onClose,onSaved}) {
  const policy=task.policy||{};
  const [start,setStart]=useState(policy.pause_start||'');
  const [end,setEnd]=useState(policy.pause_end||'');
  const [minutes,setMinutes]=useState(policy.window_minutes??'');
  const [check,setCheck]=useState(Boolean(policy.preflight));
  const [busy,setBusy]=useState(false);
  const [error,setError]=useState('');
  async function save(event){
    event.preventDefault();
    if(busy)return;
    if(Boolean(start)!==Boolean(end)||start>end){setError('请完整选择起止日期，结束日期不能早于开始日期。');return}
    setBusy(true);setError('');
    try{
      const updated=await request(`/api/studio/tasks/${task.id}/policy`,{method:'PUT',
        headers:{'Content-Type':'application/json','X-CSRF-Token':csrf},
        body:JSON.stringify({pause_start:start||null,pause_end:end||null,window_minutes:minutes?Number(minutes):null,preflight:check})});
      onSaved(updated);
    }catch(err){setError(err.message||'未能保存，请稍后重试')}
    finally{setBusy(false)}
  }
  return <Drawer open onClose={onClose} canClose={()=>!busy} title="发送安排" eyebrow={task.name} centered size="compact">
    <form className="drawer-content form-stack task-policy" onSubmit={save}>
      <strong style={{overflowWrap:"anywhere"}}>{task.name} · 每天 {task.time}</strong>
      <div className="policy-range">
        <label>暂停开始<input className="input" type="date" value={start} onChange={e=>setStart(e.target.value)}/></label>
        <label>暂停结束<input className="input" type="date" min={start||undefined} value={end} onChange={e=>setEnd(e.target.value)}/></label>
      </div>
      <small>按北京时间，包含起止当天。期间跳过，到期自动恢复，不补发。</small>
      {(start||end)&&<Button type="button" variant="quiet" onClick={()=>{setStart('');setEnd('')}}>清除暂停日期</Button>}
      <label>最多允许延迟（分钟）<input className="input" type="number" inputMode="numeric" min="1" max={policy.maximum||30} placeholder={`默认遵循系统安排，最长 ${policy.maximum||30} 分钟`} value={minutes} onChange={e=>setMinutes(e.target.value)}/></label>
      <label className="policy-check"><input type="checkbox" checked={check} onChange={e=>setCheck(e.target.checked)}/>发送前自动自检</label>
      <small>提前 10 至 30 分钟尝试只读检查。账号忙碌时优先执行发送任务。</small>
      {error&&<span className="danger-text" role="alert">{error}</span>}
      <Button type="submit" busy={busy}>保存安排</Button>
    </form>
  </Drawer>
}

export function MessagePreview({message,onChange,disabled=false}) {
  const [draft,setDraft]=useState(null);
  function choose(text){
    if(message===text)return;
    if(draft===null&&message.trim())setDraft(message);
    onChange(text);
  }
  return <div className="message-preview">
    <div className="template-options">{['早安，今天也要开心呀 ☀️','今天过得怎么样？','晚安，明天见 🌙'].map(text=>
      <button key={text} disabled={disabled} type="button" onClick={()=>choose(text)}>{text}</button>)}</div>
    {draft!==null&&<Button type="button" variant="quiet" disabled={disabled} onClick={()=>{onChange(draft);setDraft(null)}}>恢复原文</Button>}
    {message.trim()&&<div className="bubble-preview"><small>发送预览</small><p>{message.trim()}</p></div>}
  </div>
}
