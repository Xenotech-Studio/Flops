import { test } from 'node:test';
import assert from 'node:assert/strict';
import { startInputPresentation, projectInputPresentation, reconcilePendingPresentation } from '../src/utils/inputPresentation.mjs';
const payload = [{type:'text',text:'hello'}, {type:'image_url',image_url:{url:'https://test/image.png'}},
  {type:'flops_attachment',url:'https://test/report.pdf',filename:'report.pdf',mime_type:'application/pdf'}];
const refs=[{kind:'conversation',id:'reference',label:'mention'}];
function start(direct) {
  const composer={content:structuredClone(payload),refs:structuredClone(refs)};
  let snapshot;
  startInputPresentation({id:'one',content:composer.content,refs:composer.refs,conversationId:'conv',direct,
    clearComposer:()=>{composer.content.length=0;composer.refs.length=0;},publish:value=>snapshot=value});
  return {composer,snapshot};
}
test('idle click synchronously clears composer, keeps attachments/refs, renders one bubble and no queue',()=>{
  const {composer,snapshot}=start(true);
  assert.deepEqual(composer,{content:[],refs:[]});
  assert.deepEqual(snapshot.content,payload);assert.deepEqual(snapshot.refs,refs);
  const view=projectInputPresentation([],[],[snapshot],'conv');
  assert.equal(view.messages.length,1);assert.equal(view.queue.length,0);assert.equal(view.retries.length,0);
  assert.equal(view.messages[0].metadata.flops_attachments.length,2);
});
test('busy click synchronously clears composer and renders only queue, not history',()=>{
  const {composer,snapshot}=start(false);
  assert.deepEqual(composer,{content:[],refs:[]});
  const view=projectInputPresentation([],[snapshot],[],'conv');
  assert.equal(view.messages.length,0);assert.equal(view.queue.length,1);assert.deepEqual(view.queue[0].content,payload);
});
test('inflight outbox hydration cannot move a direct input to queue or expose retry early',()=>{
  const {snapshot}=start(true);
  const queue=[{...snapshot,pending:false,local_pending:true}];
  const view=projectInputPresentation([],queue,[snapshot],'conv');
  assert.equal(view.messages.length,1);assert.equal(view.queue.length,0);assert.equal(view.retries.length,0);
  const remote={id:'one',content:payload,metadata:{supersede_suspension:true}};
  assert.equal(projectInputPresentation([],[remote],[],'conv').queue.length,0);
});
test('failure keeps full snapshot in its original location and exposes retry without refilling composer',()=>{
  const {composer,snapshot}=start(true);const failed={...snapshot,pending:false,local_pending:true};
  const view=projectInputPresentation([],[],[failed],'conv');
  assert.equal(view.messages.length,1);assert.equal(view.queue.length,0);assert.equal(view.retries.length,1);
  assert.deepEqual(view.retries[0].content,payload);assert.deepEqual(view.retries[0].refs,refs);
  assert.deepEqual(composer,{content:[],refs:[]});
  assert.deepEqual(reconcilePendingPresentation([], [failed]),[failed]);
});
test('canonical receipt reconciles by ID, equal text from another sender is not removed',()=>{
  const {snapshot}=start(true);const canonical={role:'user',content:payload,metadata:{client_msg_id:'one'}};
  const view=projectInputPresentation([canonical],[snapshot,{...snapshot,id:'two',direct_input:false}],[snapshot],'conv');
  assert.equal(view.messages.length,1);assert.deepEqual(view.queue.map(i=>i.id),['two']);
  assert.equal(projectInputPresentation([],[],[snapshot],'other').messages.length,0);
});
test('hydrate does not erase an in-flight busy send or overwrite a new composer draft',()=>{
  const {composer,snapshot}=start(false);composer.content.push({type:'text',text:'next draft'});
  const queue=reconcilePendingPresentation([], [snapshot]);
  const accepted={...snapshot,pending:false,local_pending:false};
  assert.equal(reconcilePendingPresentation([accepted],queue).length,1);
  assert.deepEqual(composer.content,[{type:'text',text:'next draft'}]);
});

 test('hydrated direct outbox retains attachment cards and retry options without a live renderer snapshot',()=>{
  const item={id:'restore',direct_input:true,content:payload,metadata:{flops_refs:refs},local_pending:true,thinking_strength:'high'};
  const view=projectInputPresentation([],[item],[],'conv');
  assert.equal(view.messages[0].metadata.flops_attachments.length,2);
  assert.deepEqual(view.messages[0].metadata.flops_refs,refs);
  assert.equal(view.retries[0].thinking_strength,'high');
  assert.equal(view.queue.length,0);
 });

test('failed busy send stays in queue with its complete retry payload and no duplicate bubble',()=>{
 const {composer,snapshot}=start(false);const failed={...snapshot,pending:false,local_pending:true};
 const view=projectInputPresentation([],[failed],[],'conv');
 assert.equal(view.messages.length,0);assert.equal(view.queue.length,1);
 assert.equal(view.queue[0].local_pending,true);assert.deepEqual(view.queue[0].content,payload);
 assert.deepEqual(view.queue[0].refs,refs);assert.deepEqual(composer,{content:[],refs:[]});
});

test('a completed assistant cannot move before its optimistic user while canonical hydration is pending',()=>{
 const previous={role:'assistant',content:'previous round'};let snapshot;
 startInputPresentation({id:'one',content:payload,refs,conversationId:'conv',direct:true,historyLength:1,
  clearComposer:()=>{},publish:value=>snapshot=value});
 const reply={role:'assistant',content:'new reply'};
 const view=projectInputPresentation([previous,reply],[],[snapshot],'conv');
 assert.deepEqual(view.messages.map(m=>m.role),['assistant','user','assistant']);
 assert.equal(view.messages[1].metadata.client_msg_id,'one');
 const canonical={role:'user',content:payload,metadata:{client_msg_id:'one'}};
 assert.deepEqual(projectInputPresentation([previous,canonical,reply],[],[snapshot],'conv').messages,
  [previous,canonical,reply]);
});
