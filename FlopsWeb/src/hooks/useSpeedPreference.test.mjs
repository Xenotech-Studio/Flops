import test from 'node:test';
import assert from 'node:assert/strict';

import { resolveSpeedPreferenceState } from './useSpeedPreference.js';
import { createRegenerateRequest } from '../utils/regenerateRequest.mjs';
import { startInputPresentation } from '../utils/inputPresentation.mjs';

test('resolveSpeedPreferenceState defaults to standard and preserves supported choices', () => {
  assert.deepEqual(
    resolveSpeedPreferenceState({ saved: null, supportedSpeedModes: ['fast', 'ultrafast'] }),
    { speedPreference: 'standard', unavailableSpeedPreference: null },
  );
  assert.deepEqual(
    resolveSpeedPreferenceState({ saved: 'fast', supportedSpeedModes: ['fast', 'ultrafast'] }),
    { speedPreference: 'fast', unavailableSpeedPreference: null },
  );
  assert.deepEqual(
    resolveSpeedPreferenceState({ saved: 'ultrafast', supportedSpeedModes: ['fast', 'ultrafast'] }),
    { speedPreference: 'ultrafast', unavailableSpeedPreference: null },
  );
});

test('resolveSpeedPreferenceState exposes explicit unavailable status when saved tier disappears', () => {
  assert.deepEqual(
    resolveSpeedPreferenceState({ saved: 'ultrafast', supportedSpeedModes: ['fast'] }),
    { speedPreference: 'standard', unavailableSpeedPreference: 'ultrafast' },
  );
  assert.deepEqual(
    resolveSpeedPreferenceState({ saved: 'fast', supportedSpeedModes: [] }),
    { speedPreference: 'standard', unavailableSpeedPreference: 'fast' },
  );
  // Catalog missing / old server (null) falls back safely to standard without false alarm
  assert.deepEqual(
    resolveSpeedPreferenceState({ saved: 'fast', supportedSpeedModes: null }),
    { speedPreference: 'standard', unavailableSpeedPreference: null },
  );
});

test('createRegenerateRequest includes speed_preference only for non-standard tiers', () => {
  const std = createRegenerateRequest({
    convId: 'c1',
    userMessageId: 'm1',
    thinkingStrength: 'high',
    speedPreference: 'standard',
  });
  assert.equal('speed_preference' in std.payload, false);
  assert.equal(std.payload.thinking_strength, 'high');

  const fast = createRegenerateRequest({
    convId: 'c1',
    userMessageId: 'm1',
    thinkingStrength: 'high',
    speedPreference: 'fast',
  });
  assert.equal(fast.payload.speed_preference, 'fast');
  assert.equal(fast.payload.thinking_strength, 'high');

  const ultra = createRegenerateRequest({
    convId: 'c1',
    userMessageId: 'm1',
    speedPreference: 'ultrafast',
  });
  assert.equal(ultra.payload.speed_preference, 'ultrafast');
  assert.equal('thinking_strength' in ultra.payload, false);
});

test('startInputPresentation keeps speed_preference for non-standard only', () => {
  let published = null;
  startInputPresentation({
    id: 'msg-1',
    content: 'hi',
    conversationId: 'c1',
    direct: true,
    thinkingStrength: 'medium',
    speedPreference: 'standard',
    historyLength: 0,
    clearComposer: () => {},
    publish: (snap) => { published = snap; },
  });
  assert.equal('speed_preference' in published, false);

  startInputPresentation({
    id: 'msg-2',
    content: 'hi fast',
    conversationId: 'c1',
    direct: false,
    thinkingStrength: 'medium',
    speedPreference: 'fast',
    historyLength: 1,
    clearComposer: () => {},
    publish: (snap) => { published = snap; },
  });
  assert.equal(published.speed_preference, 'fast');
});
