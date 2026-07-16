import React, { useState, useEffect, useCallback, useRef } from 'react'

/**
 * 可编辑标题组件
 * 使用 contenteditable 的 h1 元素，支持点击编辑，Enter保存，Escape取消，点击外部保存
 * 
 * @param {string} title - 标题文本
 * @param {function} onSave - 保存回调函数 (newTitle) => Promise<void>
 * @param {string} placeholder - 占位符文本，默认为"无标题"
 * @param {string} className - 容器类名，默认为"doc-title-container"
 * @param {string} titleClassName - h1 元素的类名，默认为"doc-title-display"
 * @param {object} style - 容器样式
 */
export default function EditableTitle({ 
  title, 
  onSave, 
  placeholder = '无标题',
  className = 'doc-title-container',
  titleClassName = 'doc-title-display',
  style
}) {
  const [isSaving, setIsSaving] = useState(false)
  const titleRef = useRef(null)
  const lastSavedTitleRef = useRef(title || '')

  // 当外部 title 变化时更新内容
  useEffect(() => {
    if (titleRef.current && document.activeElement !== titleRef.current) {
      const currentText = (titleRef.current.textContent || '').trim()
      const newTitle = title || ''
      // 只有在内容不同且不在编辑中时才更新
      if (currentText !== newTitle) {
        titleRef.current.textContent = newTitle
        lastSavedTitleRef.current = newTitle
      }
      // 挂载/更新时无条件同步 empty 态：标题为空（如未加载到）时也加上 .empty，
      // 让 data-placeholder（“无标题”）占位符能渲染，而非留一个空白盒子。
      updateEmptyState()
    }
  }, [title])

  // 更新空状态
  const updateEmptyState = useCallback(() => {
    if (!titleRef.current) return
    const text = (titleRef.current.textContent || '').trim()
    if (text === '') {
      titleRef.current.classList.add('empty')
    } else {
      titleRef.current.classList.remove('empty')
    }
  }, [])

  // 获取文本内容（去除前后空格和换行符）
  const getTextContent = useCallback(() => {
    if (!titleRef.current) return ''
    return (titleRef.current.textContent || '').replace(/[\r\n]+/g, '').trim()
  }, [])

  // 保存标题
  const handleSave = useCallback(async () => {
    if (!onSave || isSaving) return
    
    const textContent = getTextContent()
    const lastSaved = lastSavedTitleRef.current
    
    // 如果标题有变化，才保存（允许空标题）
    if (textContent !== lastSaved) {
      setIsSaving(true)
      try {
        await onSave(textContent)
        lastSavedTitleRef.current = textContent
      } catch {
        // 保存失败，恢复原值
        if (titleRef.current) {
          titleRef.current.textContent = lastSaved
          updateEmptyState()
        }
      } finally {
        setIsSaving(false)
      }
    }
    updateEmptyState()
  }, [onSave, getTextContent, isSaving, updateEmptyState])

  // 取消编辑
  const handleCancel = useCallback(() => {
    if (titleRef.current) {
      titleRef.current.textContent = lastSavedTitleRef.current
      updateEmptyState()
    }
  }, [updateEmptyState])

  // 处理粘贴事件（过滤换行符）
  const handlePaste = useCallback((e) => {
    e.preventDefault()
    const pastedText = (e.clipboardData || window.clipboardData).getData('text')
    // 移除换行符和前后空格
    const cleanedText = pastedText.replace(/[\r\n]+/g, '').trim()
    
    if (titleRef.current) {
      const selection = window.getSelection()
      const range = selection.rangeCount > 0 ? selection.getRangeAt(0) : null
      
      if (range) {
        // 删除选中的内容
        range.deleteContents()
        // 插入清理后的文本
        const textNode = document.createTextNode(cleanedText)
        range.insertNode(textNode)
        // 移动光标到插入文本的末尾
        range.setStartAfter(textNode)
        range.collapse(true)
        selection.removeAllRanges()
        selection.addRange(range)
      } else {
        // 如果没有选择范围，直接插入到末尾
        titleRef.current.textContent = (titleRef.current.textContent || '') + cleanedText
        // 移动光标到末尾
        const newRange = document.createRange()
        const textNode = titleRef.current.firstChild || titleRef.current
        newRange.selectNodeContents(textNode)
        newRange.collapse(false)
        selection.removeAllRanges()
        selection.addRange(newRange)
      }
      
      updateEmptyState()
    }
  }, [updateEmptyState])

  // 处理输入
  const handleInput = useCallback(() => {
    if (titleRef.current) {
      // 移除换行符（\n, \r\n）
      const text = titleRef.current.textContent || ''
      const cleanedText = text.replace(/[\r\n]+/g, '')
      if (text !== cleanedText) {
        // 保存光标位置
        const selection = window.getSelection()
        const range = selection.rangeCount > 0 ? selection.getRangeAt(0) : null
        const cursorOffset = range ? range.startOffset : 0
        const beforeText = cleanedText.substring(0, cursorOffset)
        
        titleRef.current.textContent = cleanedText
        
        // 恢复光标位置（考虑被移除的换行符）
        if (range) {
          const newRange = document.createRange()
          const textNode = titleRef.current.firstChild || titleRef.current
          const newOffset = Math.min(beforeText.length, textNode.textContent.length)
          newRange.setStart(textNode, newOffset)
          newRange.setEnd(textNode, newOffset)
          selection.removeAllRanges()
          selection.addRange(newRange)
        }
      }
    }
    updateEmptyState()
  }, [updateEmptyState])

  // 处理键盘事件
  const handleKeyDown = useCallback((e) => {
    if (e.key === 'Enter') {
      e.preventDefault()
      titleRef.current?.blur() // 触发 blur，进而触发保存
    } else if (e.key === 'Escape') {
      e.preventDefault()
      handleCancel()
      titleRef.current?.blur()
    } else if (e.shiftKey || e.ctrlKey || e.metaKey) {
      // 阻止组合键产生换行（Enter 分支已处理纯 Enter）
      if (e.key === 'Enter') e.preventDefault()
    }
  }, [handleCancel])

  // 处理点击
  const handleClick = useCallback(() => {
    if (titleRef.current) {
      // 如果为空，点击时清除占位符类并将光标移到末尾
      const text = getTextContent()
      if (text === '') {
        titleRef.current.classList.remove('empty')
        // 延迟 focus，确保内容已更新
        setTimeout(() => {
          if (titleRef.current) {
            titleRef.current.focus()
            // 将光标移到文本末尾
            const range = document.createRange()
            const sel = window.getSelection()
            range.selectNodeContents(titleRef.current)
            range.collapse(false)
            sel.removeAllRanges()
            sel.addRange(range)
          }
        }, 0)
      }
      // 如果文本不为空，让浏览器使用默认的点击位置，不手动设置光标位置
    }
  }, [getTextContent])

  // 处理拖拽事件（阻止拖拽操作）
  const handleDragOver = useCallback((e) => {
    e.preventDefault()
    e.stopPropagation()
  }, [])

  // 处理放置事件（阻止拖拽放置）
  const handleDrop = useCallback((e) => {
    e.preventDefault()
    e.stopPropagation()
    // 阻止任何拖拽内容插入
  }, [])

  // 处理失去焦点
  const handleBlur = useCallback(() => {
    if (titleRef.current) {
      // 去除前后空格和换行符
      const cleanedText = getTextContent()
      titleRef.current.textContent = cleanedText
      updateEmptyState()
    }
    handleSave()
  }, [handleSave, getTextContent, updateEmptyState])

  // 初始化：设置内容和占位符状态
  useEffect(() => {
    if (titleRef.current) {
      titleRef.current.textContent = title || ''
      lastSavedTitleRef.current = title || ''
      updateEmptyState()
    }
  }, []) // 只在挂载时执行一次

  return (
    <div className={className} style={style}>
      <h1
        ref={titleRef}
        className={titleClassName}
        contentEditable={true}
        suppressContentEditableWarning={true}
        spellCheck={false}
        autoCorrect="off"
        autoCapitalize="off"
        autoComplete="off"
        onInput={handleInput}
        onPaste={handlePaste}
        onKeyDown={handleKeyDown}
        onClick={handleClick}
        onBlur={handleBlur}
        onDragOver={handleDragOver}
        onDrop={handleDrop}
        data-placeholder={placeholder}
      />
    </div>
  )
}
