"""Exercise a real Chromium media error, not an artificial error event."""
def check(page, context, report):
    page.wait_for_function("watching?.health?.firstFrame>=0 && watching?.health?.firstFrame!==null")
    page.on("console",lambda msg:print(msg.text,flush=True) if msg.text.startswith("healthQA ") else None)
    page.evaluate("""()=>{const v=document.querySelector('#watchBody video');for(const type of ['pause','seeked','loadedmetadata','ratechange','error','playing','loadeddata'])v.addEventListener(type,()=>console.log('healthQA '+JSON.stringify([type,v.currentTime,v.playbackRate,v.paused,v.readyState,watching?.health])));}""")
    page.wait_for_function('watching?.health?.firstFrame!==null && watching?.health?.firstFrame>=0')
    page.evaluate("""async()=>{const v=document.querySelector('#watchBody video'); v.pause();v.playbackRate=1.25;
        await new Promise(resolve=>{v.addEventListener('seeked',resolve,{once:true});v.currentTime=1.3;});}""")
    def interrupt():
        context.set_offline(True)
        page.evaluate("""()=>{const v=document.querySelector('#watchBody video');v.autoplay=false;v.load();}""")
        page.wait_for_function("watching.health.error.length>0",timeout=12000)
    interrupt()
    page.wait_for_function("watching.health.retries===1",timeout=8000)
    context.set_offline(False)
    page.wait_for_function("""()=>{const v=document.querySelector('#watchBody video');return watching.health.retries===2 &&
        !v.error && v.readyState>=2 && v.paused && Math.abs(v.currentTime-1.3)<0.25 && v.playbackRate===1.25;}""",timeout=15000)
    report['recovery']=page.evaluate('watching.health')
    report['checks']['offline_then_resume_position_speed_and_pause']=True
    interrupt()
    page.wait_for_function('document.querySelector("#playbackHealth").textContent.includes("已停止自动恢复")',timeout=15000)
    context.set_offline(False)
    assert page.evaluate('watching.health.retries')==3
    assert 't=' not in page.locator('#playbackHealth').inner_text()
    report['checks']['three_attempt_limit']=True
    page.evaluate('closeWatch()')
    page.get_by_text('F metadata QA',exact=True).first.click()
    page.wait_for_function('document.querySelector("#watchBody video")?.readyState>=2')
    def deny(route):
        if route.request.method=='HEAD':route.fulfill(status=404)
        else:route.continue_()
    page.route('**/play/**',deny)
    interrupt()
    context.set_offline(False)
    page.wait_for_function('document.querySelector("#playbackHealth").textContent.includes("播放地址已失效")',timeout=8000)
    assert page.evaluate('watching.health.retries')==1
    report['checks']['revoked_probe_stops_recovery']=True
    page.unroute('**/play/**',deny)
