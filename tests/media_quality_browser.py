"""Exercise real quality selection, tracks and resume with a disposable Mac worker."""
import array
import os
import shutil
import subprocess
import requests


def create_source(core, path):
    from shiguang import media_metadata
    subprocess.run(['ffmpeg','-nostdin','-v','error','-f','lavfi','-i','color=c=navy:size=1600x900:rate=12',
                    '-f','lavfi','-i','sine=frequency=440','-f','lavfi','-i','sine=frequency=880',
                    '-map','0:v','-map','1:a','-map','2:a','-metadata:s:a:0','language=eng',
                    '-metadata:s:a:1','language=zho','-t','120','-c:a','aac','-c:v','libx264',
                    '-preset','ultrafast','-g','12','-threads','2',str(path)],check=True,timeout=120)
    for code in ('en','zh'):
        path.with_suffix('.'+code+'.srt').write_text('1\n00:00:01,000 --> 00:01:59,000\n'+code+' sample\n')
    version,probe=media_metadata.inspect_file(path)
    media_metadata.publish(core.DB,path,version,probe)
    core.DB.commit()


def switch(page,video,base):
    from shiguang import board
    from mac import compat_video
    page.locator('select[aria-label="兼容版本音轨"]').select_option('1')
    page.locator('select[aria-label="字幕语言"]').select_option(label='中文')
    video.evaluate('v=>v.playbackRate=1.5')
    for height,actual in [(720,720),(0,900)]:
        start=video.evaluate('v=>v.currentTime')
        assert video.evaluate('v=>v.paused')
        button=page.locator(f'#watchBody button[data-height="{height}"]')
        if height:
            with page.expect_response(lambda r:'/compat?' in r.url and r.request.method=='POST') as response:
                button.click()
            assert response.value.ok and 'audio=1' in response.value.url
            task=board.claim_task('qa-mac',['compat_video'])
            assert task
            with requests.Session() as session:
                session.trust_env=False
                session.headers['X-Compute-Token']=os.environ['COMPUTE_TOKEN']
                result=compat_video.run(task,session,base,'qa-mac',shutil.which('ffmpeg'),lambda:None)
                assert board.complete_task(task['id'],'qa-mac',result,claim_token=task['claim_token'])
        else:
            button.click()
        page.wait_for_function('''height=>{
          const v=document.querySelector('#watchBody video');
          return v && v.videoHeight===height && !v.seeking && v.readyState>=2;
        }''',arg=actual,timeout=60000)
        if height:
            stream=page.request.get(video.evaluate('v=>v.currentSrc'))
            assert stream.ok
            pcm=subprocess.run(['ffmpeg','-v','error','-i','pipe:0','-ss','1','-t','1','-vn',
                                '-ac','1','-ar','16000','-f','s16le','pipe:1'],
                               input=stream.body(),capture_output=True,check=True,timeout=30)
            samples=array.array('h',pcm.stdout)
            assert len(samples)==16000
            hz=sum(a<0<=b for a,b in zip(samples,samples[1:]))
            print('selected track Hz',hz,flush=True)
            assert 870<=hz<=890
        state=video.evaluate('''v=>({time:v.currentTime,height:v.videoHeight,paused:v.paused,rate:v.playbackRate,
          tracks:Array.from(v.textTracks,t=>[t.label,t.mode,t.activeCues?.[0]?.text])})''')
        print('quality',start,state,flush=True)
        assert state['paused'] and state['rate']==1.5 and abs(state['time']-start)<=3
        assert any(mode=='showing' and cue=='zh sample' for _,mode,cue in state['tracks'])


def switch_playing(page,video):
    # Use the already encoded variant, this time after a resume URL and a seek.
    page.locator('select[aria-label="兼容版本音轨"]').select_option('1')
    video.evaluate('async v=>{v.currentTime=43;await v.play()}')
    page.wait_for_function("document.querySelector('#watchBody video').currentTime>43.25")
    for height,actual in [(720,720),(0,900)]:
        start=video.evaluate('v=>v.currentTime')
        page.locator(f'#watchBody button[data-height="{height}"]').click()
        page.wait_for_function('''height=>{
            const v=document.querySelector('#watchBody video');
            return v && v.videoHeight===height && !v.seeking && v.readyState>=2 && !v.paused;
        }''',arg=actual,timeout=30000)
        video.evaluate('v=>new Promise(r=>v.requestVideoFrameCallback(()=>r()))')
        current=video.evaluate('v=>v.currentTime')
        print('playing switch',actual,start,current,flush=True)
        assert abs(start-current)<=3


if __name__=='__main__':
    from media_resume_browser import run
    run(quality=True)
