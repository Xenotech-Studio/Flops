import React, { useEffect, useRef, useState } from 'react';
import { Camera } from '../holo-engine-runtime/src/core/utils/Camera.js';
import { HoloRP, RenderableObject } from '../holo-engine-runtime/src/core/utils/holoRP.js';
import { CanvasRenderTarget } from '../holo-engine-runtime/src/core/utils/renderTarget.js';
import { useWebGL } from '../holo-engine-runtime/src/hooks/useWebGL.js';
import { useOrbitCameraControl } from '../holo-engine-runtime/src/hooks/useOrbitCameraControl.js';
import { loadAndSetupSplatObject } from '../holo-engine-runtime/src/utils/splatObjectLoader.js';
import { loadAndSetup3DGSObject } from '../holo-engine-runtime/src/utils/ply3dgsLoader.js';
import { loadAttachment } from './loadAttachment.js';

function initialCamera(model) {
  if (!model.vertices) return new Camera({ targetVerticalFOV: 70 });
  const min = [Infinity, Infinity, Infinity];
  const max = [-Infinity, -Infinity, -Infinity];
  const step = Math.max(1, Math.floor(model.vertices.length / 8192));
  for (let i = 0; i < model.vertices.length; i += step) {
    const { x, y, z } = model.vertices[i];
    [x, y, z].forEach((value, axis) => {
      min[axis] = Math.min(min[axis], value);
      max[axis] = Math.max(max[axis], value);
    });
  }
  const position = min.map((value, axis) => (value + max[axis]) / 2);
  const distance = Math.max(0.6, Math.hypot(...max.map((value, axis) => value - min[axis])));
  position[2] -= distance;
  return new Camera({ position, targetVerticalFOV: 70, znear: distance / 1000, zfar: distance * 100 });
}

function ModelCanvas({ model }) {
  const canvas = useRef(null);
  const [startCamera] = useState(() => initialCamera(model));
  const camera = useRef(startCamera);
  const view = useRef(startCamera.viewMatrix);
  const cameras = useRef([]);
  const { updateCameraFromInput } = useOrbitCameraControl(canvas, view, camera, cameras);
  const cameraInput = useRef(updateCameraFromInput);
  useEffect(() => { cameraInput.current = updateCameraFromInput; }, [updateCameraFromInput]);

  const { gl, program, program3DGS, uniforms, uniforms3DGS, attributes, attributes3DGS, error: webglError } =
    useWebGL(canvas, { antialias: false });
  const [error, setError] = useState('');
  const [ready, setReady] = useState(false);
  const [paused, setPaused] = useState(false);
  const timeRef = useRef(0.5);
  const pausedRef = useRef(false);
  const positionLabel = useRef(null);
  const dynamic = model.representation === 'freetimegs';
  const declaredDuration = Number(model.ftgsMetadata?.comments?.find(comment =>
    comment.startsWith('ftgspp_time_span_seconds '))?.split(/\s+/)[1]);
  const duration = declaredDuration > 0 && Number.isFinite(declaredDuration) ? declaredDuration : 6;

  useEffect(() => {
    if (!gl || !program || !program3DGS) return;
    const renderer = new HoloRP(gl, program, program3DGS, program, uniforms, uniforms3DGS, uniforms,
      attributes, attributes3DGS, attributes);
    const target = new CanvasRenderTarget(canvas.current, gl);
    target.setSsaaFactor(1);
    const object = new RenderableObject('attachment', dynamic ? '4dgs' : '3dgs');
    renderer.addObject(object);
    const onError = () => setError('模型绘制失败，此设备可能无法为该附件分配足够的图形内存。');
    const element = canvas.current;
    element.addEventListener('webglcontextlost', onError);
    let frame;
    let lastFrame;
    let submittedFrame;
    try {
      const setup = dynamic ? loadAndSetupSplatObject : loadAndSetup3DGSObject;
      setup({ gl, textureData: model, targetObject: object,
        onFirstDepthSort: () => setReady(true), onWorkerError: onError, onWebGLError: onError });

      function draw(now) {
        // Keep large models from queueing frames faster than the GPU can draw them.
        if (submittedFrame) {
          const status = gl.clientWaitSync(submittedFrame, 0, 0);
          // Some software WebGL implementations report TIMEOUT_EXPIRED
          // until the next frame. Bound the wait so playback can still advance.
          if (status === gl.TIMEOUT_EXPIRED && now - lastFrame < 150) {
            frame = requestAnimationFrame(draw);
            return;
          }
          gl.deleteSync(submittedFrame);
          submittedFrame = null;
          if (status === gl.WAIT_FAILED) {
            onError();
            return;
          }
        }
        const elapsed = lastFrame === undefined ? 0 : (now - lastFrame) / 1000;
        if (object.ready && dynamic && !pausedRef.current) {
          timeRef.current = (timeRef.current + elapsed / duration) % 1;
        }
        lastFrame = now;
        const activeCamera = camera.current;
        activeCamera.width = element.clientWidth;
        activeCamera.height = element.clientHeight;
        cameraInput.current?.(Math.min(elapsed, 0.1));
        renderer.setCamera(activeCamera);
        renderer.setViewMatrix(view.current);
        renderer.fourDGaussianTimeUser = timeRef.current;
        try {
          renderer.render(target);
          submittedFrame = gl.fenceSync(gl.SYNC_GPU_COMMANDS_COMPLETE, 0);
          gl.flush();
          if (positionLabel.current) positionLabel.current.value = String(timeRef.current);
        } catch {
          onError();
          return;
        }
        frame = requestAnimationFrame(draw);
      }
      frame = requestAnimationFrame(draw);
    } catch {
      onError();
    }
    return () => {
      cancelAnimationFrame(frame);
      if (submittedFrame) gl.deleteSync(submittedFrame);
      element.removeEventListener('webglcontextlost', onError);
      target.dispose();
      renderer.dispose();
    };
  }, [gl, program, program3DGS, uniforms, uniforms3DGS, attributes, attributes3DGS, model, dynamic, duration]);

  function togglePause(value) {
    pausedRef.current = value;
    setPaused(value);
  }

  return (
    <>
      <canvas ref={canvas} aria-label="PLY 模型" tabIndex={0} />
      {webglError || error ? <p role="alert">{error || '此设备无法开启 WebGL 2 预览。'}</p>
        : !ready ? <p role="status">正在绘制模型…</p> : null}
      {dynamic && ready && !error ? (
        <div className="timeline">
          <button type="button" onClick={() => togglePause(!paused)}>{paused ? '播放' : '暂停'}</button>
          <input ref={positionLabel} aria-label="4D 时间" type="range" min="0" max="1" step="0.001"
            defaultValue="0.5" onChange={event => { timeRef.current = Number(event.target.value); togglePause(true); }} />
        </div>
      ) : null}
    </>
  );
}

export default function PlyPreview({ url }) {
  const [model, setModel] = useState(null);
  const [error, setError] = useState('');
  useEffect(() => {
    const request = new AbortController();
    loadAttachment(url, request.signal).then(
      value => { if (!request.signal.aborted) setModel(value); },
      reason => { if (!request.signal.aborted) setError(reason.message || '无法读取附件。'); },
    );
    return () => request.abort();
  }, [url]);
  if (error) return <p role="alert">{error}</p>;
  return model ? <ModelCanvas model={model} /> : <p role="status">正在加载 PLY 附件…</p>;
}
