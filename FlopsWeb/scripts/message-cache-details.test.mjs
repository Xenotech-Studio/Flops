import assert from 'node:assert/strict';
import test from 'node:test';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';

const root = process.env.FLOPS_WEB_TEST_ROOT || fileURLToPath(new URL('../', import.meta.url));
const require = createRequire(`${root}/package.json`);
const { JSDOM } = require('jsdom');
const { buildSync } = require('esbuild');
const bundle = buildSync({
  stdin: { contents: `import React, {act,useState} from 'react';
    import {createRoot} from 'react-dom/client';
    import Modal from './src/components/MessageDetailsModal.jsx';
    import {useMessageDetailsMenu} from './src/components/useMessageDetailsMenu.jsx';
    import {coalesceAssistantTurn,serverMessageToLocal} from './src/utils/messageTransform.js';
    import {cacheHitPct} from './src/utils/messageCache.js';
    window.IS_REACT_ACT_ENVIRONMENT=true;
    window.formatCache=cacheHitPct;window.transform=serverMessageToLocal;
    function App({raw,index}){
      const [details,setDetails]=useState(null);
      const {openMenuAt,menuPortal}=useMessageDetailsMenu(setDetails);
      const message={...coalesceAssistantTurn(raw),_llmIndex:index};
      return <><button id="message" onContextMenu={e=>openMenuAt(e,message)}>fixture message</button>
        {menuPortal}<Modal open={!!details} onClose={()=>setDetails(null)} message={details}/></>;
    }
    const root=createRoot(document.getElementById('root'));
    window.render=(raw,index)=>act(()=>root.render(<App raw={raw} index={index}/>));
    window.flush=fn=>act(fn);window.unmount=()=>act(()=>root.unmount());`, resolveDir:root,loader:'jsx' },
  bundle:true,write:false,format:'iife',platform:'browser',jsx:'automatic',loader:{'.css':'empty'},
  define:{'process.env.NODE_ENV':'"test"'},
});
const call = (cached=84608) => ({model:'fixture-owner:siwc/gpt-6.1-sol',prompt_tokens:210105,
  completion_tokens:829,total_tokens:210934,cached_tokens:cached,cache_hit_rate:0.4027});
function mount(t,calls,index){
  const dom=new JSDOM('<div id="root"></div>',{runScripts:'outside-only',pretendToBeVisual:true,url:'https://fixture.invalid'});
  const w=dom.window;w.eval(bundle.outputFiles[0].text);
  const raw=calls.map((llm,i)=>({role:'assistant',content:`fixture ${i}`,run_id:'fixture-run',metadata:{llm}}));
  w.render(raw,index);
  w.flush(()=>w.document.getElementById('message').dispatchEvent(new w.MouseEvent('contextmenu',{bubbles:true})));
  w.flush(()=>[...w.document.querySelectorAll('[role="menuitem"]')].find(e=>e.textContent==='显示消息详情').click());
  t.after(()=>{w.unmount();w.close();});
  return {w,raw,get modal(){return w.document.querySelector('[role="dialog"]');},
    values(label){return [...w.document.querySelectorAll('.message-details-kv dt')].filter(e=>e.textContent===label).map(e=>e.nextElementSibling.textContent);}};
}

test('actual right-click modal preserves a nonzero per-call count through history transform',t=>{
  const ui=mount(t,[call()]);
  assert.equal(ui.modal.parentElement.parentElement,ui.w.document.body);
  assert.deepEqual(ui.values('缓存命中 tokens'),['84,608']);
  assert.deepEqual(ui.values('cache 命中率'),['40.3%']);
  assert.equal(ui.w.transform(ui.raw[0]).llmCalls[0].cached_tokens,84608);
});

for(const [value,expected] of [[0,'0.0%'],[null,'未知'],[undefined,'未知']]){
  test(`cache ${value} has distinct display`,t=>{
    const ui=mount(t,[{...call(),cached_tokens:value}]);
    assert.deepEqual(ui.values('cache 命中率'),[expected]);
    assert.deepEqual(ui.values('缓存命中 tokens'),[value===0?'0':'未知']);
  });
}

test('counts override stale rounded rate, never total tokens or run aggregates',t=>{
  const ui=mount(t,[{...call(),prompt_tokens:1000,total_tokens:10000,cached_tokens:100,cache_hit_rate:0}]);
  assert.deepEqual(ui.values('cache 命中率'),['10.0%']);
  assert.equal(ui.w.formatCache({...call(),prompt_tokens:0}), '未知');
  assert.equal(ui.w.formatCache({...call(),prompt_tokens:null}), '未知');
  assert.equal(ui.w.formatCache({...call(),cached_tokens:1,prompt_tokens:1000000,cache_hit_rate:0}), '<0.1%');
});

test('selected call and entire-turn cards stay correctly associated; unknown is not zero-summed',t=>{
  const ui=mount(t,[call(null),call(),call(0)],1);
  assert.deepEqual(ui.values('cache 命中率'),['40.3%']);
  ui.w.flush(()=>ui.w.document.querySelector('.message-details-view-toggle').click());
  assert.deepEqual(ui.values('cache 命中率'),['未知','40.3%','0.0%']);
  assert.deepEqual(ui.values('缓存命中 tokens'),['未知','未知','84,608','0']);
});

test('old recorded zeros remain zeros; no historical inference or rewrite',t=>{
  const record={...call(0),cache_hit_rate:0};const before=JSON.stringify(record);
  const ui=mount(t,[record]);
  assert.deepEqual(ui.values('cache 命中率'),['0.0%']);
  assert.equal(JSON.stringify(record),before);
});

// Numeric-only regression from an authorized Codex message GET; no user content/identity.
test('Codex history GET values reach the actual right-click modal per call',t=>{
  const ui=mount(t,[{model:'fixture-owner:codex/gpt-6.1-sol',prompt_tokens:262800,
    completion_tokens:313,total_tokens:263113,cached_tokens:24832,cache_hit_rate:0.0945},
    {model:'fixture-owner:codex/gpt-6.1-sol',prompt_tokens:262403,
    completion_tokens:57,total_tokens:262460,cached_tokens:0,cache_hit_rate:0}],0);
  assert.deepEqual(ui.values('缓存命中 tokens'),['24,832']);
  assert.deepEqual(ui.values('cache 命中率'),['9.4%']);
  ui.w.flush(()=>ui.w.document.querySelector('.message-details-view-toggle').click());
  assert.deepEqual(ui.values('cache 命中率'),['9.4%','0.0%']);
});
