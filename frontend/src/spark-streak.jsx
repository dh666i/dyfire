import React, {useEffect, useRef, useState} from 'react';
import {Drawer} from './ui-dialog.jsx';
import {Button, StatusIcon} from './ui-controls.jsx';
import {streakHistoryPath, streakMilestones, streakSnapshot, streakStateLabel, streakSummary, streakTime} from './spark-streak-state.js';
import './spark-streak.css';

export function SparkMark({state='unknown'}) {
  return <img className="streak-summary-mark" data-streak-state={state} src="/static/spark-flame.png" alt="" aria-hidden="true"/>;
}

export function SparkIndicator({spark, compact=false}) {
  const snapshot = streakSnapshot(spark);
  const state = snapshot.stale ? 'stale' : snapshot.state;
  return <span className={`streak-indicator${compact ? ' streak-indicator-compact' : ''}`} data-streak-state={state} title={streakSummary(snapshot)}>
    <SparkMark state={state}/>
    {snapshot.days !== null && <span><b>{snapshot.days}</b> 天</span>}
    <span className={compact ? 'sr-only' : 'streak-indicator-state'}>{streakStateLabel(snapshot)}{snapshot.days === null && ' · 天数待同步'}</span>
  </span>;
}

export function SparkSummary({spark,name,onClick,inline=false,compact=false,showTime=true}) {
  const snapshot = streakSnapshot(spark);
  const state = snapshot.stale ? 'stale' : snapshot.state;
  if (inline) {
    return <button type="button" className="task-streak-button" aria-label={`查看 ${name || '好友'} 的火花详情`} aria-description={streakSummary(snapshot)} onClick={onClick}><SparkIndicator compact spark={snapshot}/></button>;
  }
  const content = <><span className="streak-summary-main"><SparkMark state={state}/><span>{snapshot.days === null ? '天数待同步' : <><b>{snapshot.days}</b> 天</>}</span><span className="streak-summary-state">{streakStateLabel(snapshot)}</span></span>{showTime&&<span className="streak-summary-time">{snapshot.observed_at ? `同步于 ${streakTime(snapshot.observed_at)}${snapshot.stale ? ' · 待更新' : ''}` : '尚未读取平台火花'}</span>}</>;
  const className = `streak-summary${compact ? ' streak-summary-compact' : ''}`;
  return onClick ? <button type="button" className={className} data-streak-state={snapshot.stale?'stale':snapshot.state} aria-label={`查看 ${name || '好友'} 的火花详情`} onClick={onClick}>{content}<StatusIcon kind="chevronRight" className="streak-summary-chevron"/></button> : <span className={className} data-streak-state={snapshot.stale?'stale':snapshot.state}>{content}</span>;
}

function SparkCalendar({days}){
  const [selected,setSelected]=useState(null);
  if(!Array.isArray(days)||days.length!==28)return null;
  const entry=days.find(day=>day.date===selected)||days.at(-1);
  const label=day=>`${day.date.slice(5).replace('-','月')}日 · ${day.state==='unknown'?'无观测记录':streakSummary(day)}`;
  return <section className="streak-calendar">
    <h3>近 28 天 · 火花观测</h3>
    <div>{days.map(day=><button key={day.date} type="button" data-state={day.state}
      aria-label={label(day)} aria-pressed={entry.date===day.date}
      onClick={()=>setSelected(day.date)} onFocus={()=>setSelected(day.date)}>
      {Number(day.date.slice(-2))}</button>)}</div>
    <p aria-live="polite">{label(entry)}</p><small>仅展示平台变化记录和最近一次读取。灰色表示没有记录。</small>
  </section>
}

export function SparkDetail({target,onClose,request}) {
  const [value,setValue] = useState(null);
  const [error,setError] = useState('');
  const [loading,setLoading] = useState(false);
  const [attempt,setAttempt] = useState(0);
  const [moreBusy,setMoreBusy] = useState(false);
  const sessionRef = useRef(null);
  const path = streakHistoryPath(target);
  useEffect(() => {
    const controller = new AbortController();
    sessionRef.current = controller;
    setValue(null); setError(''); setMoreBusy(false);
    if (!target || !path) { setLoading(false); return () => controller.abort(); }
    setLoading(true);
    request(path,{signal:controller.signal}).then(next => {
      if (!controller.signal.aborted) setValue({...next,requestPath:path});
    }).catch(cause => {
      if (!controller.signal.aborted) setError(cause?.message || '火花记录暂未读取，请重试');
    }).finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  },[path,Boolean(target),request,attempt]);
  const visibleValue = value?.requestPath === path ? value : null;
  const snapshot = streakSnapshot(visibleValue?.current ?? target?.spark);
  const milestones = streakMilestones(visibleValue?.milestones ?? snapshot.milestones);
  const items = Array.isArray(visibleValue?.items) ? visibleValue.items.filter(Boolean) : [];
  const more = async () => {
    const controller = sessionRef.current;
    if (!controller || controller.signal.aborted || moreBusy || !visibleValue?.has_more) return;
    setMoreBusy(true);setError('');
    try {
      const next = await request(streakHistoryPath(target,visibleValue.next_offset ?? items.length),{signal:controller.signal});
      if (!controller.signal.aborted) setValue(old=>({...next,requestPath:path,current:old.current,milestones:old.milestones,items:[...(Array.isArray(old.items)?old.items:[]),...(Array.isArray(next.items)?next.items:[])]}));
    } catch(cause) { if (!controller.signal.aborted) setError(cause?.message || '记录暂未读取，请重试'); }
    finally { if (!controller.signal.aborted) setMoreBusy(false); }
  };
  const recoverCurrent=Number.isSafeInteger(snapshot.recover_current)&&snapshot.recover_current>=0?snapshot.recover_current:null;
  const recoverTotal=Number.isSafeInteger(snapshot.recover_total)&&snapshot.recover_total>0?snapshot.recover_total:null;
  return <Drawer open={Boolean(target)} title={`${target?.name || '好友'} · 火花`} onClose={onClose} centered size="streak">
    <div className="drawer-content streak-detail">
      <div className="streak-detail-hero" data-streak-state={snapshot.stale?'stale':snapshot.state}><span className="streak-hero-icon"><SparkMark state={snapshot.stale?'stale':snapshot.state}/></span><div><span className="streak-detail-kicker">抖音火花</span><strong>{snapshot.days === null ? '暂未获取天数' : <>{snapshot.days}<small> 天</small></>}</strong><span className="streak-state-label">{streakStateLabel(snapshot)}</span></div></div>
      <p className="streak-observed">{snapshot.observed_at ? `最近同步 ${streakTime(snapshot.observed_at,true)}${snapshot.stale?' · 等待更新':''}` : '同步好友会话后，显示平台实际读取到的火花。'}</p>
      <p className="streak-detail-note">任务发送结果与火花状态分别记录，已发出消息不代表火花已续上。</p>
      {!path&&<p className="streak-detail-note">此好友尚未匹配到完整会话，请先在选择好友中重新同步。</p>}
      {loading&&<div className="streak-read-status" role="status"><StatusIcon kind="loading"/>正在读取火花记录…</div>}
      {error&&<div className="streak-read-error" role="alert"><span>{error}</span><Button variant="quiet" onClick={()=>items.length?more():setAttempt(count=>count+1)}>重试</Button></div>}
      {(snapshot.state==='recovering'||snapshot.state==='broken'||snapshot.platform_text)&&<section className="streak-recovery"><h3>平台状态</h3>{snapshot.platform_text&&<p>{snapshot.platform_text}</p>}{snapshot.state==='recovering'&&recoverCurrent!==null&&recoverTotal!==null&&recoverCurrent<=recoverTotal&&<p>平台重燃进度 <b>{recoverCurrent} / {recoverTotal}</b></p>}{['recovering','broken'].includes(snapshot.state)&&<p className="streak-muted">请在抖音聊天页查看是否可重燃及当前要求，以平台提示为准。</p>}</section>}
      <SparkCalendar key={path} days={visibleValue?.calendar}/>
      <section className="streak-milestones"><h3>火花里程碑</h3>{milestones.length?<ul>{milestones.map((item,index)=><li key={`${item.days}-${item.observed_at}-${index}`}><span className="streak-milestone-number">{item.days}<small> 天</small></span><div><b>{item.kind==='first_observed'?'首次读取已达到':'观测到跨越里程碑'}</b><time>{streakTime(item.observed_at,true)}</time></div></li>)}</ul>:<p className="streak-muted">{loading?'读取中…':'尚无已观测到的里程碑'}</p>}</section>
      <section className="streak-history"><h3>真实变化记录</h3>{items.length?<ol>{items.map((item,index)=><li key={item.id||`${item.observed_at}-${index}`}><span className="streak-history-dot" aria-hidden="true"/><div><b>{streakSummary(item)}</b><time>{streakTime(item.observed_at,true)}</time>{item.platform_text&&<p>{item.platform_text}</p>}</div></li>)}</ol>:<p className="streak-muted">{loading?'读取中…':error?'记录暂未加载':snapshot.observed_at?'暂无更多变化记录':'尚未读取到平台火花，不会用发送次数推算天数。'}</p>}{visibleValue?.has_more&&<Button variant="quiet" busy={moreBusy} onClick={more}>加载更多记录</Button>}</section>
    </div>
  </Drawer>;
}
