import test from 'node:test';
import assert from 'node:assert/strict';
import {injectionText, injectionBlocks, reconcileInjections, upsertInjection, withoutPersistedInjections} from '../src/utils/injectionIdentity.mjs';
const source = (await import('node:fs')).readFileSync(new URL('../src/utils/messageTransform.js', import.meta.url), 'utf8')
  .replace(/(['"])\.\/injectionIdentity\.mjs\1/, JSON.stringify(new URL('../src/utils/injectionIdentity.mjs', import.meta.url).href))
  .replace(/(['"])\.\.\/flops-chat-ui\/utils\/mergeDocumentBlocks\.js\1/, JSON.stringify(new URL('../src/flops-chat-ui/utils/mergeDocumentBlocks.js', import.meta.url).href));
const {rawMessagesToLocal} = await import(`data:text/javascript,${encodeURIComponent(source)}`);
const event={type:'user_injection',_msg_id:'persisted-a',metadata:{client_msg_id:'input-a'},content:'canonical text'};
test('identity reconciles text changes without merging distinct equal-text inputs',()=>{
 const pins=[{id:'input-a',text:'different optimistic text'},{id:'input-b',text:'canonical text'}];
 assert.deepEqual(reconcileInjections(pins,[event]),[pins[1]]);
});
test('empty shells are ignored; media and unreadable content have readable labels',()=>{
 assert.deepEqual(upsertInjection([],{content:null}),[]);
 assert.equal(injectionText({content:'  '}),'');
 assert.equal(injectionText({content:[{type:'image_url',image_url:{url:'fixture'}}]}),'图片消息');
 assert.match(injectionText({content_ciphertext:'opaque'}),/解密/);
});
test('multimodal replay keeps one block with both durable identities',()=>{
 const frame={...event,content:[{type:'text',text:'one'},{type:'image_url',image_url:{url:'fixture'}}]};
 const blocks=upsertInjection(upsertInjection([],frame),{...frame,content:[{type:'text',text:'changed'}]});
 assert.equal(blocks.length,1);assert.equal(blocks[0]._msg_id,'persisted-a');
 assert.equal(injectionText(blocks[0]),'changed');
 assert.equal(reconcileInjections([{id:'input-a',text:'one'}],blocks).length,0);
});
test('history hydration and active stream select the persisted copy',()=>{
 const raw=[{role:'assistant',content:'answer',_msg_id:'answer'},
  {...event,role:'user',arrival:'injection'}, {...event,role:'user',arrival:'injection'}];
 const messages=rawMessagesToLocal(raw);
 const blocks=injectionBlocks(messages);
 assert.equal(blocks.length,1);assert.equal(blocks[0]._msg_id,'persisted-a');
 assert.equal(withoutPersistedInjections(upsertInjection([],event),messages).length,0);
 assert.equal(reconcileInjections([{id:'input-a',text:'other'}],blocks).length,0);
});
