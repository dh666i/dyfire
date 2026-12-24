import React,{useEffect,useState} from 'react';
import {Button} from './ui-controls.jsx';

const key=id=>'dyfire-device-notices-'+id;
const supported=()=>window.isSecureContext&&'Notification' in window;
const get=id=>{try{return JSON.parse(localStorage.getItem(key(id))||'null')}catch{return null}};

export function DeviceNotices({id,preview}) {
  const [enabled,setEnabled]=useState(()=>Boolean(get(id))&&supported()&&Notification.permission==='granted');
  const [error,setError]=useState('');
  async function toggle(){
    try{
      if(enabled){localStorage.removeItem(key(id));setEnabled(false)}
      else{
        if(await Notification.requestPermission()!=='granted')throw new Error('请在浏览器设置中允许通知。');
        localStorage.setItem(key(id),JSON.stringify({seen:null,at:0}));setEnabled(true);
      }
      setError('');window.dispatchEvent(new Event('dyfire-notices'));
    }catch{setError('未能开启本机提醒，请检查浏览器通知和存储权限。')}
  }
  if(preview||!supported()||!id)return null;
  return <div className="form-stack"><h3>本机提醒</h3>
    <small className="muted">先勾选并保存上方的提醒类型。网页打开期间，只提醒新事项，系统通知不显示个人信息。</small>
    <Button type="button" variant="quiet" onClick={toggle}>{enabled?'关闭本机提醒':'开启本机提醒'}</Button>
    {error&&<small role="alert">{error}</small>}
  </div>
}

export function useDeviceNotices(id,request) {
  useEffect(()=>{
    if(!id||!supported())return;
    let busy=false;
    const controller=new AbortController();
    async function check(){
      if(busy||!get(id)||Notification.permission!=='granted')return;
      busy=true;
      try{
        const result=await request('/api/attention/device',{signal:controller.signal});
        if(controller.signal.aborted||result.owner!==id)return;
        const state=get(id);
        if(!state||Date.now()-state.at<result.minutes*60000)return;
        const seen=state.seen||[];
        if(state.seen&&!result.items.some(item=>!seen.includes(item)))return;
        if(state.seen){
          const notice=new Notification('火花提醒',{tag:'dyfire-attention',body:'有新的事项需要查看，点击打开站内通知。',icon:'/static/spark-flame.png'});
          notice.onclick=()=>{notice.close();window.focus();window.location.assign('/attention')};
        }
        localStorage.setItem(key(id),JSON.stringify({seen:[...new Set([...result.items,...seen])].slice(0,200),at:state.seen?Date.now():0}));
      }catch{/* Offline or unsupported devices keep the in-app inbox. */}
      finally{busy=false}
    }
    const timer=setInterval(check,120000);
    window.addEventListener('dyfire-notices',check);check();
    return ()=>{controller.abort();clearInterval(timer);window.removeEventListener('dyfire-notices',check)};
  },[id,request]);
}
