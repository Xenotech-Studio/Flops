import { test } from 'node:test';
import assert from 'node:assert/strict';
import { resetSteeredAttempt } from '../src/utils/steerAttempt.js';

test('replacement removes only this attempt reasoning, including closed summaries', () => {
  const blocks = [{type:'thinking',content:'committed thought'}, {type:'text',content:'confirmed'}, {type:'tool',status:'completed'}, {type:'thinking',content:'obsolete',closed:true}, {type:'user_injection',content:'confirmed injection'}, {type:'thinking',content:'obsolete second'}];
  assert.deepEqual(resetSteeredAttempt(blocks, 3), [blocks[0],blocks[1],blocks[2],blocks[4]]);
  assert.equal(blocks.length, 6);
});
test('two replacements retain accepted injections exactly once', () => {
  const one = {type:'user_injection',_msg_id:'one'};
  const two = {type:'user_injection',_msg_id:'two'};
  let blocks = resetSteeredAttempt([{type:'thinking'}],0);
  blocks.push(one,{type:'thinking'});
  blocks = resetSteeredAttempt(blocks,0);
  blocks.push(two,{type:'thinking',content:'current'});
  assert.deepEqual(blocks,[one,two,{type:'thinking',content:'current'}]);
});
test('invalid boundary cannot delete confirmed blocks', () => {
  const blocks = [{type:'thinking'}, {type:'text'}, {type:'tool'}];
  for (const boundary of [-1, NaN, null, 1.5]) assert.deepEqual(resetSteeredAttempt(blocks,boundary),blocks);
});
