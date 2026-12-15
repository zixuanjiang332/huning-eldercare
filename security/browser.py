"""Exercise the classroom UI in an isolated, headless Edge profile."""
from contextlib import closing, contextmanager
from pathlib import Path
import json
import socket
import sqlite3
import tempfile
import threading
import time

import httpx
from playwright.sync_api import sync_playwright, expect
import uvicorn

from run import course_app

QUESTION = "屏幕上的字像蚂蚁一样，能调大些吗？"
API = "/api/v1/companion"


@contextmanager
def server(db, client):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1",0))
        port = sock.getsockname()[1]
    config = uvicorn.Config(course_app(db, client), host="127.0.0.1", port=port,
                            proxy_headers=False, access_log=False, log_level="warning")
    srv = uvicorn.Server(config)
    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()
    try:
        for _ in range(200):
            if srv.started:
                break
            time.sleep(.05)
        if not srv.started:
            raise RuntimeError("本地服务未就绪")
        yield f"http://127.0.0.1:{port}"
    finally:
        srv.should_exit = True
        thread.join(15)
        assert not thread.is_alive()


def check_pages(client, record, shots):
    with tempfile.TemporaryDirectory() as tmp, sync_playwright() as pw:
        db = Path(tmp)/"ui.db"
        def saved():
            with closing(sqlite3.connect(db)) as conn:
                return conn.execute("SELECT session_id,status,reply,sources_json FROM companion_turns "
                                    "WHERE user_text=?", (QUESTION,)).fetchall()

        browser = pw.chromium.launch(channel="msedge",headless=True)
        with server(db,client) as url, httpx.Client(base_url=url, trust_env=False) as api:
            page = browser.new_page(viewport={"width":850,"height":850},device_scale_factor=1.5)
            page.goto(url+"/companion",wait_until="networkidle")
            expect(page.locator("#sendButton")).to_be_enabled()
            page.locator("#digitalHelp").check()
            page.locator("#messageInput").fill(QUESTION)
            before = client.calls
            page.locator("#lookupDigital").click()
            page.locator("#digitalCards > details > summary").first.click()
            local = page.locator("#digitalCards").inner_text()
            record("S12","R5","本机公开卡片","查本地资料，展开首项","命中大字版，零调用、零写入",
                   dict(text=local, calls=client.calls-before, rows=len(saved())),
                   "大字版" in local and client.calls==before and not saved())
            if shots:
                page.screenshot(path=str(shots/"lookup.png"))
            page.locator("#sendButton").click()
            expect(page.locator("#sendButton")).to_be_enabled(timeout=45000)
            page.locator("#messages .source-section summary").last.click()
            expect(page.locator("#messages .source-card a").last).to_be_visible()
            if shots:
                page.screenshot(path=str(shots/"answer.png"))
            initial = saved()
            sid, status, reply, src = initial[0]
            cards = [s["card_id"] for s in json.loads(src)]
            page.reload(wait_until="networkidle")
            expect(page.locator("#messages")).to_contain_text(reply)
            record("S13","R4","Edge 全新会话",QUESTION+" 发送后展开来源并刷新","一次调用，恢复原文及来源 002",
                   dict(status=status,answer=reply,cards=cards,calls=client.calls-before),
                   status=="completed" and cards==["digital-002"] and len(initial)==1 and saved()==initial
                   and client.calls==before+1 and page.locator("#messages .source-section").count()==1)
            path = API+"/sessions/"+sid
            deny = api.delete(path)
            record("S14","R6","无凭证且无本机标记","删除当前测试会话","401，原内容不变",
                   dict(http=deny.status_code,detail=deny.json()["detail"],unchanged=saved()==initial),
                   deny.status_code==401 and saved()==initial)
            responses = []
            page.on("response",lambda r: responses.append(r.status) if r.request.method=="DELETE" else None)
            dialogs = []
            def choose(confirm):
                def reply_dialog(dialog):
                    dialogs.append(dialog.message)
                    dialog.accept() if confirm else dialog.dismiss()
                page.once("dialog",reply_dialog)
                page.locator("#conversationMenu summary").click()
                page.locator("#deleteSessionButton").click()
            choose(False)
            expect(page.locator("#liveStatus")).to_contain_text("取消")
            record("S15","R7","会话含一条记录","弹窗取消","无删除请求，整行相同",
                   dict(dialog=dialogs[-1],ui=page.locator("#liveStatus").text_content(),unchanged=saved()==initial),
                   not responses and saved()==initial and sid[:8] in dialogs[-1])
            # Simulate elapsed monotonic time only. The real confirmation and network logic still run.
            page.evaluate("""() => {const original=window.confirm.bind(window);
                window.confirm = message => {const ok=original(message);const t=performance.now()+31000;
                    performance.now=()=>t;return ok;};}""")
            choose(True)
            expect(page.locator("#liveStatus")).to_contain_text("过期")
            record("S16","R7","前端时钟模拟经过 31 秒","确认过期","无删除请求，整行相同",
                   dict(ui=page.locator("#liveStatus").text_content(),unchanged=saved()==initial),
                   not responses and saved()==initial)
            page.reload(wait_until="networkidle")
            with page.expect_response(lambda r:r.request.method=="DELETE") as sent:
                choose(True)
            expect(page.locator("#liveStatus")).to_contain_text("已删除")
            after = api.get(path+"/turns",headers={"X-Huning-Local":"1"})
            record("S17","R7","刷新后及时确认","仅删除该测试会话","204，再读 404，记录归零",
                   dict(http=sent.value.status,readback=after.status_code,rows=len(saved()),
                        ui=page.locator("#liveStatus").text_content()),
                   responses==[204] and after.status_code==404 and not saved())
            invalid = [api.post(API+"/digital-cards",headers={"X-Huning-Local":"1"},
                       json={"question":q}).status_code for q in [[], "字"*1001,"   "]]
            record("S18","R1","本机接口","数组、1001 字、全空格","三项都拒绝，未写入",
                   dict(http=invalid,rows=len(saved())),invalid==[422]*3 and not saved())
        browser.close()
