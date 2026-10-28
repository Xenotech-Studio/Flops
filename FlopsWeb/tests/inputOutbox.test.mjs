import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createInputOutbox, mergePendingInputs } from '../src/utils/inputOutbox.mjs';
function memory() {
  const values = new Map();
  return { get length() { return values.size; }, key(i) { return [...values.keys()][i]; },
    getItem(k) { return values.get(k); }, setItem(k,v) { values.set(k,v); }, removeItem(k) { values.delete(k); } };
}
const codec = { encode: JSON.stringify, decode: JSON.parse };
test('network failure and reload retain original ID and payload', () => {
  const storage = memory();
  createInputOutbox(storage,codec).put('account:conv', {message:'hello'}, 'logical-one');
  const reopened = createInputOutbox(storage,codec);
  assert.equal(reopened.list('account:conv')[0].id, 'logical-one');
  assert.deepEqual(reopened.list('account:conv')[0].payload, {message:'hello'});
  assert.throws(() => reopened.acknowledge('account:conv','logical-one',{ok:true}));
  assert.equal(reopened.list('account:conv').length,1);
  reopened.acknowledge('account:conv','logical-one',{protocol:2,receipt:{client_msg_id:'logical-one'}});
  assert.equal(reopened.list('account:conv').length,0);
});
test('hydrate preserves unconfirmed inputs and deduplicates accepted IDs', () => {
  const local=[{id:'one'},{id:'two'}];
  assert.deepEqual(mergePendingInputs([{id:'one'}],local),local);
  assert.deepEqual(mergePendingInputs([],local),local);
});
test('independent devices do not remove each others records', () => {
  const storage=memory();
  const a=createInputOutbox(storage,codec), b=createInputOutbox(storage,codec);
  a.put('conv',{message:'same'},'device-a');b.put('conv',{message:'same'},'device-b');
  a.acknowledge('conv','device-a',{protocol:2,receipt:{client_msg_id:'device-a'}});
  assert.deepEqual(b.list('conv').map(r=>r.id),['device-b']);
});

test('server trigger merges optimistic identity but preserves equal text from another device', async () => {
  const { mergeDeliveredInput } = await import('../src/utils/inputOutbox.mjs');
  const first = {role:'user',content:'same',metadata:{client_msg_id:'one'}};
  const other = {role:'user',content:'same',metadata:{client_msg_id:'two'}};
  const merged = mergeDeliveredInput([first], {...first,arrival:'trigger'});
  assert.equal(merged.length,1);
  assert.equal(mergeDeliveredInput(merged,other).length,2);
});
