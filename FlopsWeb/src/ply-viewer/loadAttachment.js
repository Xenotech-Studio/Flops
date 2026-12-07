import { loadPlyFile } from '../holo-engine-runtime/src/hooks/usePlyLoader.js';
import { parseFtgsPly } from '../holo-engine-runtime/src/utils/ftgsPly.js';

export async function loadAttachment(url, signal) {
  let response;
  try {
    response = await fetch(url, { signal, credentials: 'omit', referrerPolicy: 'no-referrer' });
  } catch {
    throw new Error('无法读取附件，请检查网络和附件访问权限。');
  }
  if (!response.ok) throw new Error(`无法读取附件（HTTP ${response.status}）。`);
  const bytes = await response.arrayBuffer();

  try {
    // Attachment storage can use opaque paths. The content still determines the format.
    const ftgs = parseFtgsPly(bytes, 'attachment.ftgs.ply');
    if (ftgs) return ftgs;

    const header = new TextDecoder().decode(bytes.slice(0, 8192)).split('end_header')[0];
    const fields = new Set(Array.from(header.matchAll(/^property float (\w+)\s*$/gm), match => match[1]));
    const required = ['x', 'y', 'z', 'f_dc_0', 'f_dc_1', 'f_dc_2', 'opacity',
      'scale_0', 'scale_1', 'scale_2', 'rot_0', 'rot_1', 'rot_2', 'rot_3'];
    if (!/^ply\r?\nformat binary_little_endian 1\.0\r?\n/.test(header) ||
        !required.every(field => fields.has(field))) {
      throw new Error('Unsupported PLY');
    }

    const localUrl = URL.createObjectURL(new Blob([bytes]));
    try {
      const model = await loadPlyFile(localUrl);
      if (!model.vertices.length) throw new Error('Empty PLY');
      return model;
    } finally {
      URL.revokeObjectURL(localUrl);
    }
  } catch {
    throw new Error('无法渲染此 PLY。预览支持二进制 Gaussian Splatting PLY 和 FTGS PLY。');
  }
}
