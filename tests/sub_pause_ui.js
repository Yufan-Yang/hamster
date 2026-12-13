// node tests/sub_pause_ui.js
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const read = name => fs.readFileSync(path.join(__dirname, '..', name), 'utf8');
const html = read('index.html');
const slice = (start,end) => html.slice(html.indexOf(start), html.indexOf(end,html.indexOf(start)));
const source = slice('const PLAT =','/* 追更周报 */') + slice('function renderSubs(force)', 'async function addSub(')
  + slice('async function subAct(', 'let biliLoginTimer');

function harness() {
  const calls=[], notices=[], nodes=new Map();
  const $ = key => {
    if (key === '#fed' && !nodes.has(key)) return null;
    if (!nodes.has(key)) nodes.set(key,{innerHTML:'',value:'',dataset:{},focus(){}});
    return nodes.get(key);
  };
  const sub = (id,paused=false) => ({id,name:'频道'+id,paused,platform:'youtube',url:'https://example.test',
    pending:false,backfill:10,total:30,done:5,active:2,checked:10,next:1000});
  const context=vm.createContext({$,AbortController,state:{subs:[sub(1),sub(2)]},
    storageOwner:'user:one',privateViewEpoch:3,chip:'subs',lastBody:'',document:{activeElement:null},
    esc:s=>String(s),ago:()=>'昨天',digestCard:()=>'',toast:m=>notices.push(m),refresh:async()=>{},
    resetPrivateViews(){context.privateViewEpoch++;context.resetSubscriptionPauses();context.state.subs=[];},
    fetch:(url,opts)=>new Promise(resolve=>calls.push({url,opts,resolve:(data,status=200)=>resolve({ok:status<400,status,json:async()=>data})}))});
  vm.runInContext(source,context);
  return {c:context,$,nodes,calls,notices,eval:s=>vm.runInContext(s,context)};
}

(async()=>{
  {
    const h=harness(), c=h.c;
    const action=c.changeSubscriptionPause(1,true);
    await c.changeSubscriptionPause(1,true); await c.subAct(1,'refresh'); await c.subAct(1,'all');
    assert.equal(h.calls.length,1); assert.equal(h.calls[0].url,'/api/subs/1/pause');
    assert.deepEqual(JSON.parse(h.calls[0].opts.body),{});
    assert.match(c.subSchedule(c.state.subs[0]),/disabled/); assert.doesNotMatch(c.subSchedule(c.state.subs[1]),/disabled/);
    h.calls[0].resolve({ok:true,paused:true,storage_owner:'user:one'}); await action;
    const paused=c.subRow(c.state.subs[0]);
    for (const label of ['已暂停','已排队的下载照常','恢复追更','看视频','筛选','主页','取消追更','下载中/排队 2']) assert.ok(paused.includes(label));
    for (const label of ['立即检查','缓存全部','下次','正在获取视频列表','先缓存了最新']) assert.ok(!paused.includes(label));
    await c.subAct(1,'refresh'); await c.subAct(1,'all'); assert.equal(h.calls.length,1);
    const resume=c.changeSubscriptionPause(1,false); assert.equal(h.calls[1].url,'/api/subs/1/resume');
    h.calls[1].resolve({ok:true,paused:false,storage_owner:'user:one'}); await resume;
    assert.match(c.subSchedule(c.state.subs[0]),/暂停追更/); assert.match(c.subSchedule(c.state.subs[0]),/立即检查/);
  }
  {
    const h=harness(), c=h.c;
    h.eval('fltOpen=1; fltDraft={op:"and",items:[{f:"title",op:"has",v:"草稿"}]}');
    h.nodes.set('#fed',{innerHTML:'user is typing'});
    const action=c.changeSubscriptionPause(1,true);
    h.calls[0].resolve({ok:true,paused:true,storage_owner:'user:one'}); await action;
    assert.equal(h.$('#fed').innerHTML,'user is typing'); assert.equal(h.eval('fltDraft.items[0].v'),'草稿');
    assert.match(h.$('#fedScheduleHint').textContent,/恢复追更时/);
    assert.match(h.$('[data-sub-schedule="1"]').innerHTML,/恢复追更/);
    const save=c.fedSave(false); assert.equal(h.calls[1].url,'/api/subs/1/filter');
    assert.equal(JSON.parse(h.calls[1].opts.body).filter.items[0].v,'草稿');
    h.calls[1].resolve({ok:true}); await save; assert.ok(h.notices.includes('已保存筛选条件'));
  }
  {
    const h=harness(), c=h.c;
    const old=c.changeSubscriptionPause(1,true); c.storageOwner='user:two'; c.resetSubscriptionPauses();
    const newer=c.changeSubscriptionPause(1,true);
    h.calls[0].resolve({ok:true,paused:true,storage_owner:'user:one'}); await old;
    assert.equal(h.notices.length,0); assert.equal(c.state.subs[0].paused,false);
    assert.equal(h.calls[0].opts.signal.aborted,true); assert.match(c.subSchedule(c.state.subs[0]),/disabled/);
    h.calls[1].resolve({error:'连接失败'},503); await newer;
    assert.equal(c.state.subs[0].paused,false); assert.doesNotMatch(c.subSchedule(c.state.subs[0]),/disabled/);
    const privateReq=c.changeSubscriptionPause(1,true); c.privateViewEpoch++; c.resetSubscriptionPauses();
    h.calls[2].resolve({ok:true,paused:true,storage_owner:'user:two'}); await privateReq;
    assert.deepEqual(h.notices,['连接失败']);
    const foreign=c.changeSubscriptionPause(1,true);
    h.calls[3].resolve({ok:true,paused:true,storage_owner:'user:one'}); await foreign;
    assert.equal(c.state.subs.length,0);
    assert.match(read('static/sources.js'),/paused: '已暂停追更'/);
  }
  console.log('PASS per-source pause/resume, queued jobs, filters, repeated clicks, failed writes and stale account/privacy replies');
})().catch(e=>{console.error(e);process.exitCode=1;});
