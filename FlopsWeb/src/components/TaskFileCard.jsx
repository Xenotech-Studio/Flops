import React, { useState, useCallback, useMemo } from 'react';
import { Download } from 'lucide-react';
import { AttachmentIcon } from '@/flowdoc-editor-core/attachmentIcon.jsx';
import AttachmentPreviewModal from '@/flowdoc-editor-core/AttachmentPreviewModal.jsx';
import '@/flowdoc-editor-core/PaperEditor.css';
// 宿主端补丁：修正弹窗内 PDF 控件浮层的滚动定位（须在 PaperEditor.css 之后加载以覆写）。
import './TaskFileCard.css';

/**
 * 任务附件卡片（FlopsWeb 壳层注入给 flowtask-core 的 deps.FileCard）。
 *
 * 复用 FlowDoc 的文件卡片样式与独立预览弹窗（站内预览图片/视频/PDF 等，不必下载）。
 * 整张卡片点击 → 打开 AttachmentPreviewModal，弹窗列出该任务所有附件可前后切换；
 * 右侧独立下载按钮。
 *
 * props:
 *   file:  { url, name }          当前附件
 *   files: [{ url, name }, ...]   该任务全部附件（供弹窗内切换）
 *   index: number                 当前附件在 files 中的下标
 */
function toAttachment(f) {
    return {
        url: f?.url || '',
        filename: f?.name || (f?.url ? f.url.split('/').pop() : '附件'),
        mime_type: '',
        source: 'user',
    };
}

export default function TaskFileCard({ file, files, index }) {
    const [previewOpen, setPreviewOpen] = useState(false);

    const attachment = useMemo(() => toAttachment(file), [file]);
    const attachmentsList = useMemo(
        () => (Array.isArray(files) && files.length ? files.map(toAttachment) : [attachment]),
        [files, attachment],
    );
    const initialIndex = typeof index === 'number' && index >= 0 ? index : 0;

    const name = attachment.filename;
    const url = attachment.url;

    const openPreview = useCallback((e) => {
        if (e) e.preventDefault();
        setPreviewOpen(true);
    }, []);
    const onKeyDown = useCallback((e) => {
        if (e.key === 'Enter' || e.key === ' ') {
            e.preventDefault();
            setPreviewOpen(true);
        }
    }, []);

    return (
        <>
            <span className="assistant-attachment-card">
                <span
                    className="assistant-attachment-card__body"
                    role="button"
                    tabIndex={0}
                    onClick={openPreview}
                    onKeyDown={onKeyDown}
                    title={name}
                    aria-label={`打开附件 ${name}`}
                >
                    <span className="assistant-attachment-card__icon" aria-hidden="true">
                        <AttachmentIcon filename={name} mimeType="" size={28} />
                    </span>
                    <span className="assistant-attachment-card__text">
                        <span className="assistant-attachment-card__name">{name}</span>
                    </span>
                </span>
                <a
                    href={url}
                    target="_blank"
                    rel="noopener noreferrer"
                    download={name || undefined}
                    className="assistant-attachment-card__download"
                    title="下载"
                    aria-label="下载"
                    onClick={(e) => e.stopPropagation()}
                >
                    <Download size={18} />
                </a>
            </span>
            <AttachmentPreviewModal
                open={previewOpen}
                onClose={() => setPreviewOpen(false)}
                attachments={attachmentsList}
                initialIndex={initialIndex}
                agentLabel=""
            />
        </>
    );
}
