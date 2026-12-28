"""New customer workflows against an isolated DB, no external messaging."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import pytest
from playwright.sync_api import expect
from sqlalchemy import select
from spark_console.db import session_scope
from spark_console.models import TaskRun, SparkTask, TaskSchedulePolicy
from tests.console.test_browser_acceptance import browser_site


@pytest.mark.parametrize('width,theme', [(360,'light'),(1440,'dark')])
def test_customer_options_and_owner_review(browser_site, browser_store, width, theme):
    browser, base, tokens = browser_site
    with session_scope(browser_store.engine) as db:
        task = db.scalar(select(SparkTask).where(SparkTask.owner_user_id==browser_store.uid))
        task_id = task.id
        run = TaskRun(task_id=task.id,status='submitted_unconfirmed',stage='submitted',
                      scheduled_for=datetime.now(timezone.utc)-timedelta(minutes=10))
        db.add(run)
        db.flush()
        run_id = run.id
    context=browser.new_context(viewport={'width':width,'height':840},reduced_motion='reduce')
    context.add_init_script(f"localStorage.setItem('dyfire-theme','{theme}')")
    context.add_cookies([{'name':'spark_session','value':tokens['user'],'url':base}])
    page=context.new_page()
    page.set_default_timeout(5000)
    errors=[]
    page.on('pageerror',lambda error:errors.append(str(error)))
    out = Path('.artifacts/delivery-review')
    out.mkdir(parents=True, exist_ok=True)
    try:
        page.goto(base+'/studio')
        page.locator('.task-row-menu-btn').first.click()
        page.get_by_text('发送安排', exact=True).first.click()
        drawer=page.get_by_role('dialog', name='发送安排')
        expect(drawer).to_be_visible()
        drawer.locator('input[type=number]').fill('8')
        assert drawer.evaluate('el=>el.scrollWidth<=el.clientWidth+2')
        page.screenshot(path=out/f'policy-{width}.png')
        drawer.get_by_role('button',name='保存安排').click()
        expect(drawer).not_to_be_visible()
        with session_scope(browser_store.engine) as db:
            assert db.get(TaskSchedulePolicy, task_id).window_minutes==8
        page.goto(base+'/runs?run_id='+run_id)
        expect(page.get_by_text('核对这次发送（只读）')).to_have_count(0)
        page.get_by_role('button',name='我已在聊天中确认发出').click()
        expect(page.get_by_role('button',name='撤销本人确认')).to_be_visible()
        expect(page.locator('.run-notice-focus b')).to_have_text('这次执行 · 本人已确认')
        expect(page.locator('.runs-summary .warn b')).to_have_text('0')
        expect(page.locator('.runs-summary .good').last).to_have_text('1 本人已确认')
        expect(page.get_by_role('radio', name='本人已确认')).to_be_visible()
        assert page.evaluate('document.documentElement.scrollWidth<=window.innerWidth+2')
        page.screenshot(path=out/f'review-{width}.png')
        page.reload()
        page.get_by_role('button',name='撤销本人确认').click()
        expect(page.get_by_role('button',name='我已在聊天中确认发出')).to_be_visible()
        expect(page.locator('.run-notice-focus b')).to_have_text('这次执行 · 待核实')
        expect(page.locator('.runs-summary .warn b')).to_have_text('1')
        assert not errors
    finally:
        context.close()
