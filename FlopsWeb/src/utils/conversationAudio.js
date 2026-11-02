import React, { createContext, useCallback, useContext, useEffect, useMemo, useRef } from "react";

export const ConversationAudioContext = createContext({ conversationId: "", active: true });

export function ConversationAudioProvider({ conversationId, active = true, children }) {
  const value = useMemo(() => ({ conversationId: String(conversationId || ""), active: Boolean(active) }), [conversationId, active]);
  return React.createElement(ConversationAudioContext.Provider, { value }, children);
}

let sourceSequence = 0;
function nextSourceId(kind) {
  sourceSequence += 1;
  return `${kind}:${Date.now().toString(36)}:${sourceSequence.toString(36)}`;
}

export function createConversationAudioReporter(kind, conversationId) {
  const sourceId = nextSourceId(kind || "media");
  const api = window.flopsCore?.conversationAudio;
  let released = false;
  return {
    sourceId,
    setAudible(audible) {
      if (released || !conversationId || !api?.report) return;
      api.report({ sourceId, conversationId: String(conversationId), audible: Boolean(audible), kind });
    },
    release() {
      if (released) return;
      released = true;
      if (!api) return;
      api.report?.({ sourceId, conversationId: String(conversationId), audible: false, kind });
      setTimeout(() => api.release?.(sourceId), 140);
    },
  };
}

export function useConversationAudioReporter(kind, explicitConversationId) {
  const inherited = useContext(ConversationAudioContext);
  const conversationId = String(explicitConversationId || inherited.conversationId || "");
  const reporterRef = useRef(null);
  useEffect(() => {
    const reporter = createConversationAudioReporter(kind, conversationId);
    reporterRef.current = reporter;
    return () => { reporter.release(); if (reporterRef.current === reporter) reporterRef.current = null; };
  }, [kind, conversationId]);
  return useCallback((audible) => reporterRef.current?.setAudible(audible), []);
}

export function useMediaElementConversationAudio(kind, explicitConversationId) {
  const inherited = useContext(ConversationAudioContext);
  const setAudible = useConversationAudioReporter(kind, explicitConversationId);
  const elementRef = useRef(null);
  const cleanupRef = useRef(() => {});
  const bind = useCallback((element) => {
    cleanupRef.current();
    elementRef.current = element;
    if (!element) { cleanupRef.current = () => {}; return; }
    const sync = () => setAudible(!element.paused && !element.ended && !element.muted && element.volume > 0);
    const events = ["playing", "pause", "ended", "volumechange", "emptied", "abort", "error"];
    events.forEach((event) => element.addEventListener(event, sync));
    cleanupRef.current = () => {
      events.forEach((event) => element.removeEventListener(event, sync));
      setAudible(false);
    };
    sync();
  }, [setAudible]);
  useEffect(() => () => cleanupRef.current(), []);
  useEffect(() => {
    if (!inherited.active && elementRef.current && !elementRef.current.paused) elementRef.current.pause();
  }, [inherited.active]);
  return bind;
}
