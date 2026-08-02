import { useCallback, useRef, useState } from "react";
import { uploadFileForChatApi } from "../apis/file_to_url.js";

/** @typedef {"image" | "file"} ChatAttachmentKind */

/**
 * 加号选择的文件：图片走多模态 image_url；其余（PDF 等）上传 COS 后以 flops_attachment 仅传 URL。
 * @param {File} file
 * @returns {ChatAttachmentKind}
 */
export function classifyChatAttachmentKind(file) {
  const t = String(file?.type || "");
  if (t.startsWith("image/")) {
    return "image";
  }
  return "file";
}

/** @param {Array<{ status?: string, cosUrl?: string | null }>} pendingAttachments */
export function getReadyCosUrlsFromPendingAttachments(pendingAttachments) {
  return getReadyAttachmentsForSend(pendingAttachments)
    .filter((a) => a.kind === "image")
    .map((a) => a.url);
}

/**
 * @param {Array<{ status?: string, cosUrl?: string | null, kind?: ChatAttachmentKind }>} pendingAttachments
 * @returns {Array<{ url: string, filename: string, mimeType: string, kind: ChatAttachmentKind }>}
 */
export function getReadyAttachmentsForSend(pendingAttachments) {
  return (pendingAttachments || [])
    .filter((a) => a.status === "ready" && a.cosUrl)
    .map((a) => ({
      url: a.cosUrl,
      filename: String(a.name || "attachment"),
      mimeType: String(a.mimeType || ""),
      kind: a.kind === "image" ? "image" : "file",
    }));
}

/**
 * 待发队列（agent 在跑时入队）只吃得下图片：服务端 enqueue 的 message 归一化只保留 text /
 * image_url 两种段，flops_attachment 段会被丢弃，且不像正常发送那样被抽进 metadata。
 * 所以非图片附件不入队（入了就静默消失），留在 composer 待发行里随下一条真实发送走。
 *
 * @param {Array<{ id?: string, status?: string, cosUrl?: string | null, kind?: ChatAttachmentKind }>} pendingAttachments
 * @returns {Array<Record<string, unknown>>} 原始 pending 条目（含 id，供入队后定点移除）
 */
export function getQueueableImageAttachments(pendingAttachments) {
  return (pendingAttachments || []).filter(
    (a) => a && a.kind === "image" && a.status === "ready" && a.cosUrl,
  );
}

/**
 * @param {string} textTrim
 * @param {Array<{ url: string, filename: string, mimeType: string, kind: ChatAttachmentKind }>} readyItems
 * @returns {string | Array<Record<string, unknown>>}
 */
export function buildChatOutboundMessage(textTrim, readyItems) {
  const items = readyItems || [];
  if (items.length === 0) {
    return textTrim;
  }

  const hasImages = items.some((x) => x.kind === "image");
  const hasFiles = items.some((x) => x.kind === "file");
  let text = textTrim;
  if (!text) {
    if (hasImages && !hasFiles) {
      text = "请结合图片回复。";
    } else if (hasFiles && !hasImages) {
      text = "请根据聊天附件处理（附件仅提供 URL，需时请用工具读取内容）。";
    } else {
      text = "请结合图片与附件处理（非图片附件仅提供 URL，需时请用工具读取内容）。";
    }
  }

  /** @type {Array<Record<string, unknown>>} */
  const parts = [{ type: "text", text }];
  for (const it of items) {
    if (it.kind === "image") {
      // 视觉通道：image_url 让 LLM 真的"看见"图
      parts.push({ type: "image_url", image_url: { url: it.url } });
      // 文本通道：flops_attachment 让 server 走 isMeta 把 URL 当字符串回灌给 agent。
      // agent 需要它当 source_url 喂给 doc_attach_file_from_url(as_image=true) 才能把图转存进文档。
      const imgRow = {
        type: "flops_attachment",
        url: it.url,
        filename: it.filename || "image",
        presentation: "url_only",
      };
      if (it.mimeType) {
        imgRow.mime_type = it.mimeType;
      }
      parts.push(imgRow);
    } else {
      const row = {
        type: "flops_attachment",
        url: it.url,
        filename: it.filename,
        presentation: "url_only",
      };
      if (it.mimeType) {
        row.mime_type = it.mimeType;
      }
      parts.push(row);
    }
  }
  return parts;
}

/**
 * @param {string} textTrim
 * @param {string[]} readyUrls
 * @returns {string | Array<{ type: string, text?: string, image_url?: { url: string } }>}
 */
export function buildMultimodalUserMessage(textTrim, readyUrls) {
  const items = (readyUrls || []).map((url) => ({
    url,
    filename: "",
    mimeType: "",
    kind: /** @type {ChatAttachmentKind} */ ("image"),
  }));
  return buildChatOutboundMessage(textTrim, items);
}

/**
 * @param {{ getServerBaseUrl: () => string, getUploadHeaders?: () => Record<string, string> }} opts
 */
export function useChatImageAttachments({ getServerBaseUrl, getUploadHeaders }) {
  const [pendingAttachments, setPendingAttachments] = useState([]);
  const attachmentInputRef = useRef(null);

  const uploadOne = useCallback(
    async (file, onProgress) => {
      const baseUrl = getServerBaseUrl();
      const headers = typeof getUploadHeaders === "function" ? getUploadHeaders() : {};
      return uploadFileForChatApi(file, { baseUrl, headers }, onProgress);
    },
    [getServerBaseUrl, getUploadHeaders],
  );

  const handlePickAttachments = useCallback(() => {
    attachmentInputRef.current?.click();
  }, []);

  /** 把任意来源（input 选择 / 拖拽 drop）的 File 列表入队上传。 */
  const handleAttachmentFiles = useCallback(
    (files) => {
      const raw = Array.from(files || []);
      if (!raw.length) return;

      for (const file of raw) {
        const id = `${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
        const kind = classifyChatAttachmentKind(file);
        const previewUrl = kind === "image" ? URL.createObjectURL(file) : null;
        const mimeType = String(file.type || "");
        setPendingAttachments((prev) => [
          ...prev,
          {
            id,
            file,
            name: file.name,
            kind,
            mimeType,
            previewUrl,
            cosUrl: null,
            status: "uploading",
            uploadProgress: 0,
            error: null,
          },
        ]);
        void (async () => {
          try {
            const uploaded = await uploadOne(file, (pct) => {
              setPendingAttachments((prev) =>
                prev.map((x) => (x.id === id ? { ...x, uploadProgress: pct } : x)),
              );
            });
            setPendingAttachments((prev) =>
              prev.map((x) =>
                x.id === id
                  ? { ...x, status: "ready", cosUrl: uploaded.url, uploadProgress: undefined }
                  : x,
              ),
            );
          } catch (err) {
            setPendingAttachments((prev) =>
              prev.map((x) =>
                x.id === id
                  ? { ...x, status: "error", error: err?.message || "上传失败", uploadProgress: undefined }
                  : x,
              ),
            );
          }
        })();
      }
    },
    [uploadOne],
  );

  const handleAttachmentSelected = useCallback(
    (event) => {
      const files = event.target.files;
      event.target.value = "";
      handleAttachmentFiles(files);
    },
    [handleAttachmentFiles],
  );

  const handleRemoveAttachment = useCallback((indexToRemove) => {
    setPendingAttachments((prev) => {
      const item = prev[indexToRemove];
      if (item?.previewUrl) URL.revokeObjectURL(item.previewUrl);
      return prev.filter((_, i) => i !== indexToRemove);
    });
  }, []);

  const clearPendingAttachments = useCallback(() => {
    setPendingAttachments((prev) => {
      for (const x of prev) {
        if (x?.previewUrl) URL.revokeObjectURL(x.previewUrl);
      }
      return [];
    });
  }, []);

  /** 按 id 定点移除（入队只带走图片段 → 只清掉被带走的那几张，非图片附件仍留在行里）。 */
  const removePendingAttachmentsByIds = useCallback((ids) => {
    const kill = new Set((ids || []).filter(Boolean));
    if (kill.size === 0) return;
    setPendingAttachments((prev) => {
      for (const x of prev) {
        if (kill.has(x?.id) && x?.previewUrl) URL.revokeObjectURL(x.previewUrl);
      }
      return prev.filter((x) => !kill.has(x?.id));
    });
  }, []);

  return {
    pendingAttachments,
    attachmentInputRef,
    handlePickAttachments,
    handleAttachmentSelected,
    handleAttachmentFiles,
    handleRemoveAttachment,
    clearPendingAttachments,
    removePendingAttachmentsByIds,
  };
}
