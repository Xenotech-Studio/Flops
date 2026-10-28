import { test } from 'node:test';
import assert from 'node:assert/strict';
import { cancellationOutcome, isPendingInput, cancelAndRefreshInput } from '../src/utils/queueCancellation.mjs';
const response = (state, extra = {}) => ({ protocol: 2, cancelled: false,
  receipt: { client_msg_id: 'id', state, ...extra } });
test('pending and waiting_key remain cancellable; delivered rows never look pending', () => {
  for (const state of ['pending', 'waiting_key', 'processing']) assert.ok(isPendingInput({state}));
  for (const state of ['delivered', 'completed', 'failed', 'cancelled']) assert.equal(isPendingInput({state}), false);
  assert.equal(isPendingInput({state:'processing',message_id:'persisted'}),false);
});
test('successful, already cancelled, and local-only cancellation are idempotent', () => {
  for (const data of [{protocol:2,cancelled:true}, response('cancelled'), {protocol:2,receipt:null}]) {
    assert.deepEqual(cancellationOutcome(data,'id'), {remove:true,message:''});
  }
});
test('delivery race is a readable result; processing is not falsely called delivered', () => {
  assert.match(cancellationOutcome(response('delivered'),'id').message, /已进入对话/);
  assert.equal(cancellationOutcome(response('processing'),'id').remove,false);
  assert.match(cancellationOutcome(response('processing'),'id').message, /暂时无法取消/);
  assert.throws(() => cancellationOutcome({removed:false},'id'));
  assert.throws(() => cancellationOutcome(response('completed'),'another-id'));
});
test('delivered cancellation clears stale UI and refreshes without an IPC rejection', async () => {
  const calls=[];
  await cancelAndRefreshInput({id:'id',cancel:async()=>response('completed'),
    remove:()=>calls.push('remove'),notify:()=>calls.push('notice'),refresh:async()=>calls.push('refresh')});
  assert.deepEqual(calls,['remove','refresh','notice']);
});
test('transport failure preserves input and still refreshes', async () => {
  const calls=[];
  await assert.rejects(cancelAndRefreshInput({id:'id',cancel:async()=>{throw Error('offline');},
    remove:()=>calls.push('remove'),notify:()=>calls.push('notice'),refresh:async()=>calls.push('refresh')}),/offline/);
  assert.deepEqual(calls,['refresh']);
});
