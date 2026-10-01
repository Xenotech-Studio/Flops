/**
 * Coplanner 任务详情底部卡片：流程图大卡片下方的第二张独立卡片（对标 Cocoder 的 cocoder-term-panel）。
 * 与 FlopsDesktop/src/components/CoplannerTaskDetailCard.jsx 同构，仅持久化走浏览器 localStorage。
 *
 * CoplannerPane 在 coplanner 大卡片（aside）之后放一个 display:contents 的槽位，FlowtaskProjectGraphPanel
 * 把本卡片 portal 进去——于是卡片在 DOM 上是 pane-shell flex 列的平级子节点，与流程图卡片之间
 * 留出接缝；selectedTask 等状态仍归 FlowtaskProjectGraphPanel，React 事件/context 照常穿过 portal。
 *
 * 高度：拖上沿分隔条调整（向上拖变高），松手落盘 localStorage（见 utils/coplannerDetailCardHeight.js），
 * 刷新后保持。上限在拖拽开始时按流程图卡片实际高算（流程图至少留 ~140px）。
 */
import { useCallback, useEffect, useRef, useState } from 'react';
import {
    DETAIL_CARD_MIN_H,
    readDetailCardHeight,
    persistDetailCardHeight,
} from '../utils/coplannerDetailCardHeight.js';

export default function CoplannerTaskDetailCard({ children }) {
    const [height, setHeight] = useState(readDetailCardHeight);
    const [resizing, setResizing] = useState(false);
    const cardRef = useRef(null);
    const resizeStartRef = useRef({ y: 0, h: 0, maxH: 600 });

    const onResizeStart = useCallback((e) => {
        e.preventDefault();
        e.stopPropagation();
        // 流程图卡片 = 槽位的前一个兄弟（aside）；槽位 display:contents，故从卡片的 parentElement 往前找
        const graphCard = cardRef.current?.parentElement?.previousElementSibling;
        const maxH = graphCard
            ? Math.max(DETAIL_CARD_MIN_H, height + graphCard.clientHeight - 140)
            : 600;
        resizeStartRef.current = { y: e.clientY, h: height, maxH };
        setResizing(true);
    }, [height]);

    useEffect(() => {
        if (!resizing) return undefined;
        const clampAt = (clientY) => {
            const { y, h, maxH } = resizeStartRef.current;
            return Math.min(maxH, Math.max(DETAIL_CARD_MIN_H, h + (y - clientY)));
        };
        const onMove = (e) => setHeight(clampAt(e.clientY));
        const onUp = (e) => {
            const finalH = clampAt(e.clientY);
            setHeight(finalH);
            setResizing(false);
            persistDetailCardHeight(finalH);
        };
        document.addEventListener('mousemove', onMove);
        document.addEventListener('mouseup', onUp);
        document.body.style.userSelect = 'none';
        document.body.style.cursor = 'row-resize';
        return () => {
            document.removeEventListener('mousemove', onMove);
            document.removeEventListener('mouseup', onUp);
            document.body.style.userSelect = '';
            document.body.style.cursor = '';
        };
    }, [resizing]);

    return (
        <div
            ref={cardRef}
            className={`coplanner-detail-card${resizing ? ' coplanner-detail-card--resizing' : ''}`}
            style={{ height }}
        >
            <div
                className="coplanner-detail-card-resizer"
                onMouseDown={onResizeStart}
                role="separator"
                aria-orientation="horizontal"
                aria-label="调整任务详情高度"
                title="拖拽调整任务详情高度"
            />
            {/* ftc-root 只挂内层：core 主题变量作用于详情本体，卡片外壳（阴影/底色）沿用宿主变量，与流程图卡片一致 */}
            <div className="ftc-root coplanner-detail-card__body">{children}</div>
        </div>
    );
}
