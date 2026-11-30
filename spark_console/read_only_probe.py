"""Inspect a task's real account and conversation without composing a message."""
import asyncio,time
from core.web_chat import WEB_CHAT_URL,CHAT_EDITOR_SELECTOR,select_web_chat_target_match
from core.session_health import wait_for_session,SessionUnavailable
from core.account_profile import read_self_profile
from core.stickers import STICKER_BUTTON_SELECTORS
from spark_console.credentials import CredentialPayload
from spark_console.browser_environment import credential_options,identity
from spark_console.version import VERSION


async def inspect_task(raw,version,target,uid,kind,*,message_id=None,expected_user_id=None):
    from playwright.async_api import async_playwright
    result={'schema':1,'version':VERSION,'environment':identity(),'phases':[],'checks':{},'delivery':'unknown'}
    async def step(name,awaitable):
        start=time.monotonic()
        try:return await awaitable
        finally:result['phases'].append({'stage':name,'seconds':round(time.monotonic()-start,3)})
    payload=CredentialPayload.parse(bytes(raw),version)
    async with async_playwright() as pw:
        browser=await pw.chromium.launch(headless=True)
        try:
            context=await browser.new_context(**credential_options(payload))
            if payload.cookies_to_add():await context.add_cookies(payload.cookies_to_add())
            page=await context.new_page()
            await step('navigation',page.goto(WEB_CHAT_URL,wait_until='domcontentloaded',timeout=45000))
            evidence=await step('authentication',wait_for_session(page,context,timeout=45))
            if evidence.state!='valid':raise SessionUnavailable(evidence)
            result['checks']['account']=True
            profile=await step('identity',read_self_profile(context))
            if not profile.get('platform_user_id') or profile['platform_user_id']!=expected_user_id:
                result.update(error_code='account_identity_unavailable',summary='无法确认绑定身份，已停止自检');return result
            result['checks']['identity']=True
            match=await step('target',select_web_chat_target_match(page,target,timeout=30000,target_sec_uid=uid or None))
            await step('editor',page.wait_for_selector(CHAT_EDITOR_SELECTOR,timeout=15000))
            result['checks'].update(target=True,stable_target=match.by_identity,editor=True)
            if not match.by_identity:
                result.update(error_code='target_identity_unconfirmed',summary='仅按昵称找到会话，需核对好友身份。')
                return result
            if kind=='douyin_sticker':
                visible=False
                for selector in STICKER_BUTTON_SELECTORS:
                    try:
                        if await page.locator(selector).first.is_visible():visible=True;break
                    except Exception:continue
                result['checks']['sticker_entry']=visible
            try:
                result['checks']['indexeddb_database_count']=await page.evaluate('async()=>typeof indexedDB.databases==="function"?(await indexedDB.databases()).length:null')
            except Exception:result['checks']['indexeddb_database_count']=None
            if message_id and uid:
                # No visible text/body is read or returned. Only compare the
                # exact persisted platform message identity in the selected chat.
                found=await page.evaluate('''id=>[...document.querySelectorAll('[data-message-id],[data-msg-id],[data-msgid],[data-server-message-id]')].some(n=>['data-message-id','data-msg-id','data-msgid','data-server-message-id'].some(k=>n.getAttribute(k)===id))''',message_id)
                if found:result['delivery']='message_id_found'
            result['summary']='账号、目标会话和输入入口检查完成，未输入或发送消息'
            if kind=='douyin_sticker' and not result['checks']['sticker_entry']:
                result.update(error_code='sticker_entry_unavailable',summary='已打开目标会话，暂未识别表情入口；未发送消息')
            return result
        except asyncio.CancelledError:raise
        except Exception as error:
            result.update(error_code=type(error).__name__[:48],summary='自检未完成；请结合账号状态和任务设置处理，未发送消息')
            return result
        finally:await browser.close()


async def inspect_account_tasks(raw, version, targets, *, expected_user_id=None):
    """Read-only account patrol; authenticate once and inspect a bounded task batch."""
    from playwright.async_api import async_playwright
    result={'schema':1,'version':VERSION,'environment':identity(),'phases':[],'checks':{},'items':[],'delivery':'not_applicable'}
    payload=CredentialPayload.parse(bytes(raw),version)
    async with async_playwright() as pw:
        browser=await pw.chromium.launch(headless=True)
        try:
            context=await browser.new_context(**credential_options(payload))
            if payload.cookies_to_add():await context.add_cookies(payload.cookies_to_add())
            page=await context.new_page()
            start=time.monotonic()
            await page.goto(WEB_CHAT_URL,wait_until='domcontentloaded',timeout=45000)
            evidence=await wait_for_session(page,context,timeout=45)
            result['phases'].append({'stage':'account_session','seconds':round(time.monotonic()-start,3)})
            if evidence.state!='valid':
                result.update(error_code='account_session_unavailable',summary='账号登录状态需要处理；本次没有检查好友，也未发送消息')
                return result
            result['checks']['account']=True
            profile=await read_self_profile(context)
            profile_uid=profile.get('platform_user_id')
            if not profile_uid or profile_uid!=expected_user_id:
                result.update(error_code='account_identity_unavailable',summary='无法确认当前登录账号身份；本次未检查好友，也未发送消息')
                return result
            result['checks']['identity']=True
            for target in targets:
                item={'task_id':target['task_id'],'name':target['name'],'state':'unchecked','summary':''}
                started=time.monotonic()
                try:
                    match=await select_web_chat_target_match(page,target['name'],timeout=7000,target_sec_uid=target.get('sec_uid') or None)
                    await page.wait_for_selector(CHAT_EDITOR_SELECTOR,timeout=5000)
                    item['match'] = 'identity' if match.by_identity else 'name'
                    if match.by_identity:
                        item.update(state='ready',summary='已确认好友身份，会话和输入入口可用')
                    else:
                        item.update(state='attention',summary='找到同名好友，请核对身份')
                    if match.by_identity and target.get('kind')=='douyin_sticker':
                        found=False
                        for selector in STICKER_BUTTON_SELECTORS:
                            try:
                                if await page.locator(selector).first.is_visible():found=True;break
                            except Exception:continue
                        item['sticker_available']=found
                        if not found:item.update(state='attention',summary='好友会话可用，但暂未识别续火花表情入口')
                except asyncio.CancelledError:raise
                except Exception:
                    item.update(state='attention',summary='暂未确认好友会话或输入入口，建议在账号页手动检查')
                item['seconds']=round(time.monotonic()-started,3)
                result['items'].append(item)
            ready=sum(item['state']=='ready' for item in result['items'])
            attention=len(result['items'])-ready
            result['summary']=f'账号身份已确认，检查 {len(result["items"])} 个任务：{ready} 个入口可用，{attention} 个需要查看。只读检查，未发送消息。'
            return result
        except asyncio.CancelledError:raise
        except Exception:
            result.update(error_code='patrol_incomplete',summary='账号级巡查未能完成；检查结果不代表好友不存在，未发送消息')
            return result
        finally:await browser.close()
