// Authenticated private image bytes never enter URLs, HTTP caches or storage.
const privateAssetState={epoch:0,entries:new Map(),nodes:new Set(),queue:[],active:0,bytes:0,artwork:0,privateMetadata:false};
function privateAssetScope(){return {owner:storageOwner,privacy:privateViewEpoch,token:privacyToken,epoch:privateAssetState.epoch};}
function currentPrivateAsset(scope){return scope.epoch===privateAssetState.epoch && scope.owner===storageOwner && scope.privacy===privateViewEpoch && scope.token===privacyToken && !!privacyToken && !!state.privacy?.revealed;}
function privateAssetActive(){return !!privacyToken && !!state.privacy?.revealed;}
function authenticatedImageAttributes(url,poster=false){const attribute=poster?'poster':'src';return privateAssetActive()?`data-private-${poster?'poster':'image'}="${esc(url)}"`:`${attribute}="${esc(url)}"`;}
function privateAssetPath(value){try{const url=new URL(value,location.origin);return url.origin===location.origin && /^\/(?:thumb\/\d+|frame\/\d+\/\d+)$/.test(url.pathname)?url.pathname+url.search:null;}catch{return null;}}
function dropPrivateAsset(key,entry){if(privateAssetState.entries.get(key)!==entry)return;privateAssetState.entries.delete(key);entry.controller?.abort();if(entry.url){URL.revokeObjectURL(entry.url);privateAssetState.bytes-=entry.size || 0;}entry.resolve?.(null);}
function trimPrivateAssets(){let ready=[...privateAssetState.entries.values()].filter(entry=>entry.url).length;for(const [key,entry] of privateAssetState.entries){if(ready<=64 && privateAssetState.bytes<=16*1024*1024)break;if(entry.url){dropPrivateAsset(key,entry);ready--;}}}
function resetPrivateAssets(){
  const s=privateAssetState;s.epoch++;s.artwork++;
  for(const [key,entry] of [...s.entries])dropPrivateAsset(key,entry);s.queue=[];
  for(const node of s.nodes){if(node.matches('video'))node.removeAttribute('poster');else{node.removeAttribute('src');node.hidden=true;}}
  s.nodes.clear();s.bytes=0;
  if(s.privateMetadata && navigator.mediaSession)navigator.mediaSession.metadata=null;s.privateMetadata=false;
  if(typeof clearPrivateWatch==='function')clearPrivateWatch();
}
async function readPrivateAsset(response,controller){
  if(!response.ok || !response.headers.get('content-type')?.startsWith('image/'))return null;
  const maximum=5*1024*1024;if(Number(response.headers.get('content-length'))>maximum){controller.abort();return null;}
  if(!response.body?.getReader){const blob=await response.blob();return blob.size<=maximum?blob:null;}
  const reader=response.body.getReader(),parts=[];let size=0;
  while(true){const result=await reader.read();if(result.done)break;size+=result.value.byteLength;if(size>maximum){await reader.cancel();controller.abort();return null;}parts.push(result.value);}
  return new Blob(parts,{type:response.headers.get('content-type')});
}
function pumpPrivateAssets(){
  const s=privateAssetState;
  while(s.active<4 && s.queue.length){const entry=s.queue.shift();if(!currentPrivateAsset(entry.scope) || s.entries.get(entry.key)!==entry){entry.resolve(null);continue;}
    s.active++;entry.controller=new AbortController();const timeout=setTimeout(()=>entry.controller.abort(),10000);
    (async()=>{try{
      const response=await fetch(entry.path,{signal:entry.controller.signal,cache:'no-store',headers:{'X-Privacy-Token':entry.scope.token,'X-Storage-Owner':encodeURIComponent(entry.scope.owner)}});
      const blob=await readPrivateAsset(response,entry.controller);
      if(blob && currentPrivateAsset(entry.scope) && s.entries.get(entry.key)===entry){entry.size=blob.size;entry.url=URL.createObjectURL(blob);s.bytes+=entry.size;entry.resolve(entry.url);trimPrivateAssets();}
      else dropPrivateAsset(entry.key,entry);
    }catch{dropPrivateAsset(entry.key,entry);}finally{clearTimeout(timeout);s.active--;pumpPrivateAssets();}})();
  }
}
function privateAssetURL(value){
  const path=privateAssetPath(value);if(!path || !privateAssetActive())return Promise.resolve(null);
  const s=privateAssetState,scope=privateAssetScope(),key=scope.epoch+':'+path;let entry=s.entries.get(key);
  if(entry){s.entries.delete(key);s.entries.set(key,entry);return entry.promise;}
  if(s.entries.size>=256){const stale=[...s.entries].find(([key,item])=>!item.url && !item.controller);if(stale)dropPrivateAsset(stale[0],stale[1]);else return Promise.resolve(null);}
  entry={key,path,scope,url:null,size:0};entry.promise=new Promise(resolve=>entry.resolve=resolve);s.entries.set(key,entry);s.queue.push(entry);pumpPrivateAssets();return entry.promise;
}
async function placePrivateAsset(node){
  if(!privateAssetActive() || !node.isConnected)return;
  const scope=privateAssetScope(),poster=node.hasAttribute('data-private-poster'),path=node.getAttribute(poster?'data-private-poster':'data-private-image');
  const url=await privateAssetURL(path);
  if(url && currentPrivateAsset(scope) && node.isConnected && node.getAttribute(poster?'data-private-poster':'data-private-image')===path){node.setAttribute(poster?'poster':'src',url);if(!poster)node.hidden=false;privateAssetState.nodes.add(node);}
}
const privateAssetObserver=typeof IntersectionObserver==='undefined'?null:new IntersectionObserver(entries=>{for(const entry of entries)if(entry.isIntersecting)void placePrivateAsset(entry.target);},{rootMargin:'250px'});
function watchPrivateAssets(root){
  if(root.nodeType!==1)return;const nodes=[...(root.matches('img[data-private-image],video[data-private-poster]')?[root]:[]),...root.querySelectorAll('img[data-private-image],video[data-private-poster]')];
  for(const node of nodes){privateAssetState.nodes.add(node);if(privateAssetObserver)privateAssetObserver.observe(node);else void placePrivateAsset(node);}
}
new MutationObserver(records=>{for(const record of records){if(record.type==='attributes')watchPrivateAssets(record.target);else{for(const node of record.addedNodes)watchPrivateAssets(node);for(const node of record.removedNodes)if(node.nodeType===1){for(const target of [node,...node.querySelectorAll('img[data-private-image],video[data-private-poster]')]){privateAssetObserver?.unobserve(target);privateAssetState.nodes.delete(target);}}}}}).observe(document.body,{childList:true,subtree:true,attributes:true,attributeFilter:['data-private-image','data-private-poster']});
function privateMediaArtwork(id,descriptor,hasCover=true){
  const s=privateAssetState,sequence=++s.artwork;s.privateMetadata=privateAssetActive();
  if(!s.privateMetadata)return false;
  navigator.mediaSession.metadata=new MediaMetadata({...descriptor,artwork:[]});const scope=privateAssetScope();
  if(hasCover)void privateAssetURL('/thumb/'+Number(id)).then(url=>{if(url && currentPrivateAsset(scope) && s.artwork===sequence && watching?.id===id)navigator.mediaSession.metadata=new MediaMetadata({...descriptor,artwork:[{src:url,sizes:'640x360',type:'image/jpeg'}]});});
  return true;
}
function revokePrivateAssetView(token){
  if(!token)return;
  void _fetch('/api/privacy/lock',{method:'POST',keepalive:true,headers:{'X-Privacy-Token':token,'X-Storage-Owner':encodeURIComponent(storageOwner)}}).catch(()=>{});
}
window.addEventListener('pagehide',()=>{if(privacyToken && typeof lockPrivacy==='function')lockPrivacy(true);});

// Include nodes rendered while deferred scripts were still loading.
watchPrivateAssets(document.body);
