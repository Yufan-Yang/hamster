"""Series, local parts, source notes and map navigation on an isolated library."""
import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from performance_fixture import prepare


def prepare_series(core):
    video = core.MEDIA / 'part-1.mp4'
    subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=size=160x90:rate=12',
                    '-t', '28', '-c:v', 'libx264', '-preset', 'ultrafast', '-g', '12', '-threads', '1', str(video)],
                   check=True, timeout=30)
    ids = []
    for i in range(1, 4):
        media = core.MEDIA / f'lesson-{i}.mp4'
        shutil.copyfile(video, media)
        files = [str(video), str(media)] if i == 1 else [str(media)]
        title = f'步骤 {i}'
        meta = dict(library='TV', show='操作练习', season=1, episode=i, title=title)
        now = time.time()
        core.q("INSERT INTO jobs(owner,url,title,status,files,analysis,created,updated) "
               "VALUES('user:performance-qa',?,?,'done',?,?,?,?)",
               (f'https://example.test/steps/{i}', title, json.dumps(files), json.dumps(meta), now, now))
        ids.append(core.q('SELECT MAX(id) FROM jobs', one=True)[0])
    return ids


def check_player_panels(page, width):
    more = page.locator('#watchMore')
    summary = more.locator('summary')
    summary.click()
    more.get_by_role('button', name='分享', exact=True).click()
    share = page.get_by_role('dialog', name='分享视频')
    expect(share.get_by_text('新建分享链接', exact=True)).to_be_in_viewport(ratio=.95)
    assert not more.evaluate('el=>el.open')
    if width == 390:
        page.go_back()
    else:
        page.keyboard.press('Escape')
    expect(share).to_have_count(0)
    expect(summary).to_be_focused()
    assert page.locator('#stage video').is_visible()
    # Never discover or control a real television.
    page.route('**/api/cast/devices', lambda r: r.fulfill(json={'devices':[dict(id='test', name='测试电视')]}))
    page.route('**/api/cast/devices', lambda r: r.fulfill(status=503, json={'error':'暂时不可用'}), times=1)
    summary.click()
    more.get_by_role('button', name='投屏到电视', exact=True).click()
    devices = page.get_by_role('dialog', name='选择电视')
    expect(devices.get_by_role('alert')).to_be_visible()
    devices.get_by_text('重新搜索', exact=True).click()
    expect(devices.get_by_text('测试电视', exact=True)).to_be_in_viewport(ratio=.95)
    devices.get_by_role('button', name='关闭').click()
    expect(devices).to_have_count(0)
    expect(summary).to_be_focused()


def inspect(page, base, ids, width):
    page.set_viewport_size(dict(width=width, height=860))
    page.goto(base)
    page.wait_for_function('workspaceLoaded && !workspaceLoading')
    series = page.locator('details.series').filter(has_text='操作练习').first
    series.locator('summary').click()
    series.locator(f'[data-job="{ids[0]}"] .cover-open').click()
    page.wait_for_function('document.querySelector("#stage video")?.readyState >= 2')
    assert page.locator(f'[data-series-job="{ids[0]}"]').is_disabled()
    page.locator('#watchSpeed').select_option('1.5')
    page.locator('.parts button').nth(1).click()
    page.wait_for_function('watching?.part===1 && document.querySelector("#stage video")?.readyState>=2')
    check_player_panels(page, width)
    assert page.locator('#watchSpeed').input_value() == '1.5'
    assert page.locator('#stage video').evaluate('v=>v.playbackRate') == 1.5
    # Switching a file within one video must not add an intermediate back step.
    back = page.locator('#watch').get_by_role('button', name='返回', exact=True)
    if width == 390:
        page.go_back()
    else:
        back.click()
    page.wait_for_function('!watching && document.querySelector("#watch").hidden')
    series.locator(f'[data-job="{ids[0]}"] .cover-open').click()
    page.wait_for_function(f'watching?.id === {ids[0]} && document.querySelector("#stage video")?.readyState>=2')
    assert page.locator('#watchSpeed').input_value() == '1'
    page.locator('#watchSpeed').select_option('1.25')
    page.locator(f'[data-series-job="{ids[1]}"]').click()
    page.wait_for_function(f'watching?.id === {ids[1]} && document.querySelector("#stage video")?.readyState>=2')
    media = page.locator('#stage video')
    assert media.evaluate('v=>v.playbackRate') == 1.25
    media.evaluate('e=>{e.pause();e.currentTime=13}')
    page.locator('#watchMore summary').click()
    page.get_by_role('button', name='学习导图', exact=True).click()
    page.wait_for_function('document.querySelector(".lm-screen video")?.readyState>=2')
    page.wait_for_function('learningMapView.detail==="1" && learningMapView.highlight==="1"')
    assert page.locator('#lmDetail h3').inner_text() == '节点 1'
    page.locator('#lmNote').fill('草稿')
    page.locator('[data-map-action=next]').click()
    page.wait_for_function('learningMapView.detail==="2" && learningMapView.highlight==="2"')
    page.locator('.lm-screen video').evaluate('e=>{e.pause();e.currentTime=14}')
    page.wait_for_function('learningMapView.detail==="1" && learningMapView.highlight==="1"')
    assert page.locator('#lmNote').input_value() == '草稿'
    page.route('**/api/learning-map/77/node/0?*', lambda r: r.fulfill(status=503, json={'error':'暂不可用'}), times=1)
    page.locator('[data-map-action=previous]').click()
    page.get_by_text('暂不可用', exact=True).wait_for()
    assert page.locator('#lmDetail h3').inner_text() == '节点 1'
    assert page.locator('#lmNote').input_value() == '草稿'
    if width == 390:
        page.go_back()
    else:
        page.locator('.lm-close').click()
    page.wait_for_function('!learningMapView && !!watching')
    assert page.evaluate('watching.id') == ids[1]
    assert abs(media.evaluate('e=>e.currentTime') - 13) < .2
    page.locator('#similarBox a').first.click()
    page.wait_for_function(f'watching?.id === {ids[2]} && document.querySelector("#stage video")?.readyState>=2')
    if width == 390:
        page.go_back()
    else:
        back.click()
    page.wait_for_function(f'watching?.id === {ids[1]} && document.querySelector("#stage video")?.readyState>=2')
    assert abs(media.evaluate('e=>e.currentTime') - 13) < 1
    back.click()
    page.wait_for_function('!watching && document.querySelector("#watch").hidden')
    page.get_by_text('随记', exact=True).first.click()
    page.locator('#noteList').get_by_role('button', name='回到出处', exact=False).first.click()
    page.wait_for_function('watching?.part===1 && document.querySelector("#stage video")?.currentTime >= 5')
    page.go_back()
    page.wait_for_function('!watching && document.querySelector("#watch").hidden')
    source_note = page.locator('#noteList .note').filter(has_text='练习随记').first
    source_note.get_by_role('button', name='编辑', exact=True).click()
    assert source_note.locator('textarea').input_value() == '练习随记'
    source_note.get_by_role('button', name='取消', exact=True).click()
    assert source_note.get_by_role('button', name='回到出处', exact=False).is_visible()
    print('PASS parts, series, current learning point, local draft, related video, source note and return', width)


def run():
    logging.disable(logging.WARNING)
    with tempfile.TemporaryDirectory(prefix='player-context-') as folder:
        core, _ = prepare(folder, 15, 30)
        ids = prepare_series(core)
        server = make_server('127.0.0.1', 0, core.app, threaded=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f'http://127.0.0.1:{server.server_port}'
        try:
            with sync_playwright() as pw:
                browser = pw.webkit.launch(executable_path=os.environ['WEBKIT']) if os.environ.get('WEBKIT') else pw.chromium.launch(executable_path=os.environ.get('CHROMIUM') or shutil.which('chromium')
                    or '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome', args=['--autoplay-policy=no-user-gesture-required'])
                ctx = browser.new_context(service_workers='block')
                assert ctx.request.post(base + '/api/login', data={'name':'performance-qa','password':'disposable-qa-password'}).ok
                source = {'kind':'film', 'id':ids[0], 'part':1, 'seconds':5.3}
                note = ctx.request.post(base + '/api/notes/capture', headers={'X-Storage-Owner':'user:performance-qa'},
                                        data={'capture_id':str(uuid.uuid4()), 'text':'练习随记', 'source':source})
                assert note.ok, note.text()
                data = ctx.request.get(base + f'/api/jobs?only=1&ids={ids[1]}&detail=1').json()
                media = data['jobs'][0]['media'][0]
                points = [dict(node=str(i), job=ids[1], part=0, t=t, title=f'节点 {i}', note='', video='步骤 2')
                          for i, t in enumerate((1, 10, 20))]
                def learning(route):
                    if '/node/' in route.request.url:
                        node = int(route.request.url.split('/node/')[1].split('?')[0])
                        route.fulfill(json={**points[node], 'media':media})
                    else:
                        route.fulfill(json=dict(map_id=77, state='done', name='练习',
                                                branches=[dict(label='分支', points=points)]))
                ctx.route('**/*', lambda r: r.continue_() if r.request.url.startswith(base+'/') else r.abort())
                ctx.route('**/api/learning-map/**', learning)
                related = dict(job=ids[2], title='另一视频', mine=.8, theirs=.9, evidence=dict(method='frames'))
                ctx.route(f'**/api/similar/{ids[1]}?*', lambda r: r.fulfill(json={'similar':[related]}))
                errors = []
                for width in (390, 1440):
                    page = ctx.new_page()
                    page.on('pageerror', lambda e: errors.append(str(e)))
                    page.set_default_timeout(4000)
                    inspect(page, base, ids, width)
                    page.close()
                browser.close()
                assert not errors, errors
        finally:
            server.shutdown()
            server.server_close()
            core.DB.close()


if __name__ == '__main__':
    run()
