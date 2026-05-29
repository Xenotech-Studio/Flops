import React from 'react'
import {
  Heading1 as LucideHeading1,
  Heading2 as LucideHeading2,
  Heading3 as LucideHeading3,
  Heading4 as LucideHeading4,
  Heading5 as LucideHeading5,
  Heading6 as LucideHeading6,
  Link as LucideLink,
} from 'lucide-react'

/**
 * 自定义SVG图标组件
 * 使用lucide-react的原始SVG路径数据
 */

const Icon = ({ size = 24, className, children }) => (
  <svg
    xmlns="http://www.w3.org/2000/svg"
    width={size}
    height={size}
    viewBox="0 0 24 24"
    fill="none"
    stroke="currentColor"
    strokeWidth="2"
    strokeLinecap="round"
    strokeLinejoin="round"
    className={className}
  >
    {children}
  </svg>
)

// FolderEmpty图标 - 无内容的闭合文件夹
export const FolderEmpty = ({ size = 14, className }) => (
  <Icon size={size} className={className}>
    <path d="M20 20a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2h-7.9a2 2 0 0 1-1.69-.9L9.6 3.9A2 2 0 0 0 7.93 3H4a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2Z" />
  </Icon>
)

// FolderClosed图标 - 有内容的闭合文件夹
export const FolderClosed = ({ size = 14, className }) => (
  <Icon size={size} className={className}>
    <path d="M20 20a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2h-7.9a2 2 0 0 1-1.69-.9L9.6 3.9A2 2 0 0 0 7.93 3H4a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2Z" />
    <path d="M2 10h20" />
  </Icon>
)

// Folder图标 - 保持向后兼容，等同于 FolderEmpty
export const Folder = FolderEmpty

// FolderOpen图标 - 展开状态
export const FolderOpen = ({ size = 14, className }) => (
  <Icon size={size} className={className}>
    <path d="m6 14 1.5-2.9A2 2 0 0 1 9.24 10H20a2 2 0 0 1 1.94 2.5l-1.54 6a2 2 0 0 1-1.95 1.5H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h3.9a2 2 0 0 1 1.69.9l.81 1.2a2 2 0 0 0 1.67.9H18a2 2 0 0 1 2 2v2" />
  </Icon>
)

// FileText图标
export const FileText = ({ size = 14, className }) => (
  <Icon size={size} className={className}>
    <path d="M15 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7Z" />
    <path d="M14 2v4a2 2 0 0 0 2 2h4" />
    <path d="M10 9H8" />
    <path d="M16 13H8" />
    <path d="M16 17H8" />
  </Icon>
)

// FileTextWithChildren图标 - 有子文档时显示重叠效果
export const FileTextWithChildren = ({ size = 14, className }) => (
  <svg
    xmlns="http://www.w3.org/2000/svg"
    width={size}
    height={size}
    viewBox="0 0 24 28"
    fill="none"
    stroke="currentColor"
    strokeWidth="2"
    strokeLinecap="round"
    strokeLinejoin="round"
    className={className}
  >
    {/* 原始文档图标 */}
    <path d="M14 2H5a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7Z" />
    <path d="M13 2v4a2 2 0 0 0 2 2h4" />
    <path d="M9 9H7" />
    <path d="M15 13H7" />
    <path d="M15 17H7" />
    {/* 重叠效果：右侧和下侧的折线（在右下角连接，带圆角） */}
    {/* 右侧垂直线从上方延伸（不从最顶部），然后在下侧水平线（不从最左侧），两者在右下角用圆角连接，圆角半径与文档本体一致为2 */}
    <path d="M23 7v17a2 2 0 0 1 -2 2H6" />
  </svg>
)

// FileTextEmpty图标 - 普通文档去掉横线的版本
export const FileTextEmpty = ({ size = 14, className }) => (
  <Icon size={size} className={className}>
    <path d="M15 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7Z" />
    <path d="M14 2v4a2 2 0 0 0 2 2h4" />
  </Icon>
)

// FileTextWithChildrenEmpty图标 - 有重叠折线但是没有内部横线的版本
export const FileTextWithChildrenEmpty = ({ size = 14, className }) => (
  <svg
    xmlns="http://www.w3.org/2000/svg"
    width={size}
    height={size}
    viewBox="0 0 24 28"
    fill="none"
    stroke="currentColor"
    strokeWidth="2"
    strokeLinecap="round"
    strokeLinejoin="round"
    className={className}
  >
    {/* 原始文档图标（无横线） */}
    <path d="M15 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7Z" />
    <path d="M14 2v4a2 2 0 0 0 2 2h4" />
    {/* 重叠效果：右侧和下侧的折线（在右下角连接，带圆角） */}
    <path d="M23 7v17a2 2 0 0 1 -2 2H6" />
  </svg>
)

// FileTextWithChildrenOpened图标 - 有子文档且展开时显示，折线向右倾斜和右移
export const FileTextWithChildrenOpened = ({ size = 14, className }) => (
  <svg
    xmlns="http://www.w3.org/2000/svg"
    width={size}
    height={size}
    viewBox="0 0 26 28"
    fill="none"
    stroke="currentColor"
    strokeWidth="2"
    strokeLinecap="round"
    strokeLinejoin="round"
    className={className}
  >
    {/* 原始文档图标 */}
    <path d="M14 2H5a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7Z" />
    <path d="M13 2v4a2 2 0 0 0 2 2h4" />
    <path d="M9 9H7" />
    <path d="M15 13H7" />
    <path d="M15 17H7" />
    {/* 重叠效果：右侧和下侧的折线（在右下角连接，带圆角） */}
    {/* 右侧垂直线从上方延伸（不从最顶部），然后在下侧水平线（不从最左侧），两者在右下角用圆角连接，圆角半径与文档本体一致为2 */}
    {/* Opened版本：右侧线逆时针旋转5度，底部线顺时针旋转5度 */}
    <path d="M 23 9.25 l 3 3 l -2.5 12 a 2 2 0 0 1 -2 2 l -10 -1.5" />
  </svg>
)

// FileTextWithChildrenEmptyOpened图标 - 有子文档且展开时显示（无横线），折线向右倾斜和右移
export const FileTextWithChildrenEmptyOpened = ({ size = 14, className }) => (
  <svg
    xmlns="http://www.w3.org/2000/svg"
    width={size}
    height={size}
    viewBox="0 0 26 28"
    fill="none"
    stroke="currentColor"
    strokeWidth="2"
    strokeLinecap="round"
    strokeLinejoin="round"
    className={className}
  >
    {/* 原始文档图标（无横线） */}
    <path d="M14 2H5a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7Z" />
    <path d="M13 2v4a2 2 0 0 0 2 2h4" />
    {/* 重叠效果：右侧和下侧的折线（在右下角连接，带圆角） */}
    {/* Opened版本：右侧线逆时针旋转5度，底部线顺时针旋转5度 */}
    <path d="M 23 9.25 l 3 3 l -2.5 12 a 2 2 0 0 1 -2 2 l -10 -1.5" />
  </svg>
)

// ChevronRight图标
export const ChevronRight = ({ size = 14, className }) => (
  <Icon size={size} className={className}>
    <path d="m9 18 6-6-6-6" />
  </Icon>
)

// ChevronDown图标
export const ChevronDown = ({ size = 14, className }) => (
  <Icon size={size} className={className}>
    <path d="m6 9 6 6 6-6" />
  </Icon>
)

// Plus图标
export const Plus = ({ size = 14, className }) => (
  <Icon size={size} className={className}>
    <path d="M5 12h14" />
    <path d="M12 5v14" />
  </Icon>
)

// Edit图标 (使用Pencil别名)
export const Edit = ({ size = 14, className }) => (
  <Icon size={size} className={className}>
    <path d="M17 3a2.85 2.83 0 1 1 4 4L7.5 20.5 2 22l1.5-5.5L17 3z" />
  </Icon>
)

// Trash2图标
export const Trash2 = ({ size = 14, className }) => (
  <Icon size={size} className={className}>
    <path d="M3 6h18" />
    <path d="M19 6v14c0 1-1 2-2 2H7c-1 0-2-1-2-2V6" />
    <path d="M8 6V4c0-1 1-2 2-2h4c1 0 2 1 2 2v2" />
    <line x1="10" x2="10" y1="11" y2="17" />
    <line x1="14" x2="14" y1="11" y2="17" />
  </Icon>
)

// Crop 图标（左上 + 右下两个直角 L 框）
export const Crop = ({ size = 14, className }) => (
  <Icon size={size} className={className}>
    <path d="M6 2v14a2 2 0 0 0 2 2h14" />
    <path d="M18 22V8a2 2 0 0 0-2-2H2" />
  </Icon>
)

// MoreVertical图标（三个点垂直）
export const MoreVertical = ({ size = 14, className }) => (
  <Icon size={size} className={className}>
    <circle cx="12" cy="12" r="1" />
    <circle cx="12" cy="5" r="1" />
    <circle cx="12" cy="19" r="1" />
  </Icon>
)

// GripVertical图标（六个点：横向两个，纵向三个）- 自定义SVG
export const GripVertical = ({ size = 14, className }) => (
  <svg
    xmlns="http://www.w3.org/2000/svg"
    width={size}
    height={size}
    viewBox="0 0 15 24"
    fill="currentColor"
    className={className}
    style={{ width: '100%', height: '100%' }}
  >
    <circle cx="5" cy="6" r="1.3" />
    <circle cx="11" cy="6" r="1.3" />
    <circle cx="5" cy="12" r="1.3" />
    <circle cx="11" cy="12" r="1.3" />
    <circle cx="5" cy="18" r="1.3" />
    <circle cx="11" cy="18" r="1.3" />
  </svg>
)

// Heading图标（通用，向后兼容）
export const Heading = ({ size = 14, className }) => (
  <Icon size={size} className={className}>
    <path d="M4 12h8" />
    <path d="M4 18V6" />
    <path d="M12 18V6" />
    <path d="M17 12l3-2v8" />
  </Icon>
)

// Heading1图标 - 使用 lucide-react
export const Heading1 = ({ size = 14, className }) => (
  <LucideHeading1 size={size} className={className} />
)

// Heading2图标 - 使用 lucide-react
export const Heading2 = ({ size = 14, className }) => (
  <LucideHeading2 size={size} className={className} />
)

// Heading3图标 - 使用 lucide-react
export const Heading3 = ({ size = 14, className }) => (
  <LucideHeading3 size={size} className={className} />
)

// Heading4图标 - 使用 lucide-react
export const Heading4 = ({ size = 14, className }) => (
  <LucideHeading4 size={size} className={className} />
)

// Heading5图标 - 使用 lucide-react
export const Heading5 = ({ size = 14, className }) => (
  <LucideHeading5 size={size} className={className} />
)

// Heading6图标 - 使用 lucide-react
export const Heading6 = ({ size = 14, className }) => (
  <LucideHeading6 size={size} className={className} />
)

// Pilcrow图标（段落标记）
export const Pilcrow = ({ size = 14, className }) => (
  <Icon size={size} className={className}>
    <path d="M13 4v16" />
    <path d="M17 4v16" />
    <path d="M19 4h-8a4 4 0 0 0 0 8h8" />
  </Icon>
)

// T图标（文本/段落图标）
export const Type = ({ size = 14, className }) => (
  <Icon size={size} className={className}>
    <path d="M4 4h16" />
    <path d="M12 4v16" />
  </Icon>
)

// Code图标
export const Code = ({ size = 14, className }) => (
  <Icon size={size} className={className}>
    <polyline points="16 18 22 12 16 6" />
    <polyline points="8 6 2 12 8 18" />
  </Icon>
)

// Quote图标
export const Quote = ({ size = 14, className }) => (
  <Icon size={size} className={className}>
    <path d="M16 3a2 2 0 0 0-2 2v6a2 2 0 0 0 2 2 1 1 0 0 1 1 1v1a2 2 0 0 1-2 2 1 1 0 0 0-1 1v2a1 1 0 0 0 1 1 6 6 0 0 0 6-6V5a2 2 0 0 0-2-2z" />
    <path d="M5 3a2 2 0 0 0-2 2v6a2 2 0 0 0 2 2 1 1 0 0 1 1 1v1a2 2 0 0 1-2 2 1 1 0 0 0-1 1v2a1 1 0 0 0 1 1 6 6 0 0 0 6-6V5a2 2 0 0 0-2-2z" />
  </Icon>
)

// Table 图标（lucide-style：外框 + 横线 + 一条纵线）
export const Table = ({ size = 14, className }) => (
  <Icon size={size} className={className}>
    <rect x="3" y="3" width="18" height="18" rx="2" />
    <path d="M3 9h18" />
    <path d="M3 15h18" />
    <path d="M12 3v18" />
  </Icon>
)

// Image图标
export const Image = ({ size = 14, className }) => (
  <Icon size={size} className={className}>
    <rect x="3" y="3" width="18" height="18" rx="2" />
    <circle cx="9" cy="9" r="2" />
    <path d="m21 15-5-5L5 21" />
  </Icon>
)

// Link图标 - flowdoc-editor-core工具栏（与 lucide 一致）
export const Link = ({ size = 14, className }) => (
  <LucideLink size={size} className={className} />
)

// MessageSquare图标 - 会议听写图标（对话气泡）
export const MessageSquare = ({ size = 14, className }) => (
  <Icon size={size} className={className}>
    <path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z" />
  </Icon>
)

// Messages图标 - 会议听写图标（左右交错且大部分重叠的对话气泡）
export const Messages = ({ size = 14, className }) => (
  <Icon size={size} className={className}>
    {/* 左侧对话气泡（上方，右边界向右扩展，底部被右气泡遮挡的部分不显示） */}
    {/* 上半部分：从左上角到右侧边，在重叠区域前停止（不绘制右下角圆角） */}
    <path d="M2 4a2 2 0 0 1 2-2h10a2 2 0 0 1 2 2v2H16" />
    {/* 下半部分：从重叠区域后开始，左下角小尾巴 */}
    <path d="M6 11H4l-2 2V4" />
    {/* 右侧对话气泡（下方，左边界向左扩展，大部分重叠） */}
    <path d="M21 10 a 2 2 0 0 0 -2 -2 h-11a2 2 0 0 0-2 2v5a2 2 0 0 0 2 2h11l2 2 z" />
  </Icon>
)

// Undo 图标
export const Undo = ({ size = 14, className }) => (
  <Icon size={size} className={className}>
    <path d="M3 2v6h6" />
    <path d="M21 11a9 9 0 0 0-9-9 9 9 0 0 0-7 3l-2 2" />
  </Icon>
)

// Redo 图标
export const Redo = ({ size = 14, className }) => (
  <Icon size={size} className={className}>
    <path d="M21 2v6h-6" />
    <path d="M3 11a9 9 0 0 1 9-9 9 9 0 0 1 7 3l2 2" />
  </Icon>
)

// Settings 图标（齿轮）
export const Settings = ({ size = 14, className }) => (
  <Icon size={size} className={className}>
    <path d="M12.22 2h-.44a2 2 0 0 0-2 2v.18a2 2 0 0 1-1 1.73l-.43.25a2 2 0 0 1-2 0l-.15-.08a2 2 0 0 0-2.73.73l-.22.38a2 2 0 0 0 .73 2.73l.15.1a2 2 0 0 1 1 1.72v.51a2 2 0 0 1-1 1.74l-.15.09a2 2 0 0 0-.73 2.73l.22.38a2 2 0 0 0 2.73.73l.15-.08a2 2 0 0 1 2 0l.43.25a2 2 0 0 1 1 1.73V20a2 2 0 0 0 2 2h.44a2 2 0 0 0 2-2v-.18a2 2 0 0 1 1-1.73l.43-.25a2 2 0 0 1 2 0l.15.08a2 2 0 0 0 2.73-.73l.22-.39a2 2 0 0 0-.73-2.73l-.15-.08a2 2 0 0 1-1-1.74v-.5a2 2 0 0 1 1-1.74l.15-.09a2 2 0 0 0 .73-2.73l-.22-.38a2 2 0 0 0-2.73-.73l-.15.08a2 2 0 0 1-2 0l-.43-.25a2 2 0 0 1-1-1.73V4a2 2 0 0 0-2-2z" />
    <circle cx="12" cy="12" r="3" />
  </Icon>
)

// Globe 图标（地球/网页）
export const Globe = ({ size = 14, className }) => (
  <Icon size={size} className={className}>
    <circle cx="12" cy="12" r="10" />
    <path d="M2 12h20" />
    <path d="M12 2a15.3 15.3 0 0 1 4 10 15.3 15.3 0 0 1-4 10 15.3 15.3 0 0 1-4-10 15.3 15.3 0 0 1 4-10z" />
  </Icon>
)

// Menu图标 - 汉堡菜单
export const Menu = ({ size = 14, className }) => (
  <Icon size={size} className={className}>
    <line x1="4" y1="12" x2="20" y2="12" />
    <line x1="4" y1="6" x2="20" y2="6" />
    <line x1="4" y1="18" x2="20" y2="18" />
  </Icon>
)

// X图标 - 关闭按钮
export const X = ({ size = 14, className }) => (
  <Icon size={size} className={className}>
    <line x1="18" y1="6" x2="6" y2="18" />
    <line x1="6" y1="6" x2="18" y2="18" />
  </Icon>
)

// ListOrdered图标 - 数字列表
export const ListOrdered = ({ size = 14, className }) => (
  <Icon size={size} className={className}>
    <line x1="10" y1="6" x2="21" y2="6" />
    <line x1="10" y1="12" x2="21" y2="12" />
    <line x1="10" y1="18" x2="21" y2="18" />
    <line x1="3" y1="6" x2="3" y2="8" />
    <line x1="4" y1="4" x2="2" y2="4" />
    <line x1="4" y1="8" x2="2" y2="8" />
    <path d="M2.5 12v3h1l1-1.5v-1.5h-2" />
    <path d="M4 18h-1.5v-1.5L5 15h1v3H4z" />
  </Icon>
)

// List图标 - 点列表
export const List = ({ size = 14, className }) => (
  <Icon size={size} className={className}>
    <line x1="8" y1="6" x2="21" y2="6" />
    <line x1="8" y1="12" x2="21" y2="12" />
    <line x1="8" y1="18" x2="21" y2="18" />
    <circle cx="4" cy="6" r="1.5" />
    <circle cx="4" cy="12" r="1.5" />
    <circle cx="4" cy="18" r="1.5" />
  </Icon>
)
