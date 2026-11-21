import SharedThinkingBlock from '../flops-chat-ui/ThinkingBlock.jsx';
import { useDisplaySettings } from '../context/DisplaySettingsContext.jsx';
import './ThinkingBlock.css';

export default function ThinkingBlock({ block, onContextMenu }) {
  const { hideShortThinking } = useDisplaySettings();
  return (
    <SharedThinkingBlock
      block={block}
      hideShortThinking={hideShortThinking}
      onContextMenu={onContextMenu}
    />
  );
}
