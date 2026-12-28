import React from 'react';
import {Link} from 'react-router-dom';
import {Button, LiveNumber, StatusIcon} from './ui-controls.jsx';

const displayName=account=>account.name||account.profile?.nickname||'抖音账号';
const healthy=account=>!account.health?.blocked&&(account.health?.state==='valid'||account.validation_state==='valid');
const needsVerification=account=>['verification','invalid','relogin'].includes(account.health?.state)||['verification','invalid'].includes(account.validation_state);

// All figures describe the supplied execution records, never an estimated rate.
export default function DailyOverview({accounts=[],runs=[],runDay,totals,limits={},onAccountTasks,onCreate}) {
  const counts={success:0,acknowledged:0,running:0,unconfirmed:0,failed:0,retrying:0,skipped:0,other:0};
  const statusCounts = totals ?? runs.reduce((result,run) => {
    const key=run.status==='submitted_unconfirmed'&&run.acknowledged?'acknowledged':run.status;
    result[key] = (result[key] ?? 0) + 1;
    return result;
  }, {});
  const runCount = Object.values(statusCounts).reduce((sum,count)=>sum+count,0);
  const day = runDay || new Date().toLocaleDateString('en-CA',{timeZone:'Asia/Shanghai'});
  const records = status => `/runs?${new URLSearchParams(status ? {status,day} : {day})}`;
  for(const [status,count] of Object.entries(statusCounts)) {
    const key=status==='submitted_unconfirmed'?'unconfirmed':Object.hasOwn(counts,status)?status:'other';
    counts[key] += count;
  }
  const valid=accounts.filter(healthy).length;
  const attention=accounts.filter(account=>!healthy(account));
  const verification=attention.filter(needsVerification);
  const statuses=[['success',counts.acknowledged?'自动确认':'已发出'],['running','执行中'],['unconfirmed','待核实'],['failed','未发出']];
  const additional=[['acknowledged','本人已确认'],['retrying','等待重试'],['skipped','已跳过'],['other','其他状态']].filter(([key])=>counts[key]>0);
  const accountTotal=limits.accounts_total??accounts.length;
  return <section className="daily-overview" aria-label="今日续火概览" data-reveal="section">
    <div className="daily-execution">
      <div className="daily-section-head"><span className="daily-label">今日执行</span><Link className="text-action" to={records()}>查看记录<StatusIcon kind="chevronRight" className="navigation-chevron"/></Link></div>
      <div className="daily-main-number"><strong><LiveNumber value={counts.success+counts.acknowledged}/></strong><div><span>次已确认发送</span><small>{runCount?`共 ${runCount} 次执行记录`:'任务执行后，结果会显示在这里'}</small></div></div>
      <div className="daily-progress" role="img" aria-label={`今日记录：${[...statuses,...additional].map(([key,label])=>`${counts[key]} 次${label}`).join('，')}`}>
        {Object.entries(counts).map(([key,count])=>count>0&&<span key={key} className={`is-${key}`} style={{flex:count}}/>)}
      </div>
      <div className="daily-statuses">{statuses.map(([key,label])=><Link key={key} className={`daily-stat is-${key}`} aria-label={`${label} ${counts[key]} 次`} to={records(key==='unconfirmed'?'submitted_unconfirmed':key)}><span><i/>{label}</span><b><LiveNumber value={counts[key]}/></b></Link>)}</div>
      {additional.length>0&&<div className="daily-other">{additional.map(([key,label])=><Link key={key} className="text-action" to={records(key)}>{label} {counts[key]} 次<StatusIcon kind="chevronRight" className="navigation-chevron"/></Link>)}</div>}
    </div>
    <div className="daily-accounts">
      <div className="daily-section-head"><h2>抖音账号</h2><Link className="text-action" to="/accounts">管理账号<StatusIcon kind="chevronRight" className="navigation-chevron"/></Link></div>
      <div className="daily-account-total"><strong>{valid}<span> / {accounts.length}</span></strong><span>{limits.accounts_truncated?'当前列表登录有效':'登录有效'}</span></div>
      {accounts.length?<div className="daily-account-list">{[...accounts].sort((a,b)=>Number(healthy(a))-Number(healthy(b))).slice(0,3).map(account=><div className="daily-account-row" key={account.id}>
        <span className="avatar">{account.profile?.avatar_url?<img src={account.profile.avatar_url} alt=""/>:displayName(account).slice(0,1)}</span>
        <div><b>{displayName(account)}</b><small className={healthy(account)?'good-text':'warning-text'}><i/>{account.health?.label||(healthy(account)?'登录有效':'需检查登录')}</small></div>
        {healthy(account)?<button type="button" className="daily-account-action" onClick={event=>onAccountTasks(account,event)} aria-label={`查看 ${displayName(account)} 的任务`}>查看任务</button>:<Link className="daily-account-action" to={`/accounts#account-${account.id}`} aria-label={`处理 ${displayName(account)} 的账号状态`}>处理</Link>}
      </div>)}</div>:<div className="daily-no-account"><p>绑定后即可开始每日续火</p><Button onClick={onCreate}>绑定抖音账号</Button></div>}
      {accountTotal>3&&<Link className="daily-all-accounts text-action" to="/accounts">查看全部 {accountTotal} 个账号<StatusIcon kind="chevronRight" className="navigation-chevron"/></Link>}
    </div>
    <div className={`daily-attention${attention.length||counts.failed||counts.unconfirmed?' has-attention':''}`}>
      <StatusIcon kind={attention.length||counts.failed||counts.unconfirmed?'warning':'success'}/>
      <div><b>{attention.length?`${attention.length} 个账号需关注`:counts.unconfirmed?'有发送结果等待核实':counts.failed?'有任务未发出':accounts.length?'当前没有待处理的异常':'先绑定账号，再创建任务'}</b><span>{attention.length?(verification.length===attention.length?'完成账号验证后，后续计划会继续执行。':'查看账号的最新检查结果和处理方式。'):counts.unconfirmed?'请先确认聊天记录，避免重复发送。':counts.failed?'打开执行记录查看原因和处理方式。':accounts.length?'执行状态和需要处理的事项会集中显示在这里。':'支持从已同步会话选择好友。'}</span></div>
      {(attention.length>0||counts.failed>0||counts.unconfirmed>0)&&<Link className="daily-attention-action" to={attention.length?`/accounts#account-${attention[0].id}`:records(counts.unconfirmed?'submitted_unconfirmed':'failed')}>去处理</Link>}
    </div>
  </section>;
}
