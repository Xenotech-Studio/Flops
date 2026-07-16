import React, { useState, useEffect, useCallback, useRef } from 'react'

/**
 * 可编辑说话人标签组件
 * 类似EditableTitle的设计，点击进入编辑状态
 */
export default function EditableSpeakerTag({ 
  name,
  isAddButton = false,
  onSave,
  onDelete,
  placeholder = '输入说话人名称'
}) {
  const [isEditing, setIsEditing] = useState(false)
  const tagRef = useRef(null)
  const lastSavedNameRef = useRef(name || '')

  // 当外部name变化时更新内容
  useEffect(() => {
    if (tagRef.current && document.activeElement !== tagRef.current && !isAddButton) {
      const currentText = (tagRef.current.textContent || '').trim()
      const newName = name || ''
      if (currentText !== newName) {
        tagRef.current.textContent = newName
        lastSavedNameRef.current = newName
        updateEmptyState()
      }
    }
  }, [name, isAddButton])

  // 更新空状态
  const updateEmptyState = useCallback(() => {
    if (!tagRef.current) return
    const text = (tagRef.current.textContent || '').trim()
    if (text === '') {
      tagRef.current.classList.add('empty')
    } else {
      tagRef.current.classList.remove('empty')
    }
  }, [])

  // 获取文本内容
  const getTextContent = useCallback(() => {
    if (!tagRef.current) return ''
    return (tagRef.current.textContent || '').replace(/[\r\n]+/g, '').trim()
  }, [])

  // 保存
  const handleSave = useCallback(async () => {
    if (!onSave || isAddButton) return
    
    const textContent = getTextContent()
    const lastSaved = lastSavedNameRef.current
    
    if (textContent !== lastSaved && textContent !== '') {
      try {
        await onSave(textContent)
        lastSavedNameRef.current = textContent
      } catch (error) {
        // 保存失败，恢复原值
        if (tagRef.current) {
          tagRef.current.textContent = lastSaved
          updateEmptyState()
        }
      }
    } else if (textContent === '') {
      // 如果为空，恢复原值
      if (tagRef.current) {
        tagRef.current.textContent = lastSaved
        updateEmptyState()
      }
    }
    updateEmptyState()
    setIsEditing(false)
  }, [onSave, getTextContent, isAddButton, updateEmptyState])

  // 处理添加按钮的保存
  const handleAddSave = useCallback(async () => {
    if (!onSave || !isAddButton) return
    
    const textContent = getTextContent()
    if (textContent !== '') {
      try {
        await onSave(textContent)
        if (tagRef.current) {
          tagRef.current.textContent = ''
          updateEmptyState()
        }
      } catch (error) {
        // 保存失败，清空
        if (tagRef.current) {
          tagRef.current.textContent = ''
          updateEmptyState()
        }
      }
    } else {
      // 如果为空，清空
      if (tagRef.current) {
        tagRef.current.textContent = ''
        updateEmptyState()
      }
    }
    setIsEditing(false)
  }, [onSave, getTextContent, isAddButton, updateEmptyState])

  // 取消编辑
  const handleCancel = useCallback(() => {
    if (tagRef.current) {
      if (isAddButton) {
        tagRef.current.textContent = ''
      } else {
        tagRef.current.textContent = lastSavedNameRef.current
      }
      updateEmptyState()
    }
    setIsEditing(false)
  }, [isAddButton, updateEmptyState])

  // 处理粘贴事件
  const handlePaste = useCallback((e) => {
    e.preventDefault()
    const pastedText = (e.clipboardData || window.clipboardData).getData('text')
    const cleanedText = pastedText.replace(/[\r\n]+/g, '').trim()
    
    if (tagRef.current) {
      const selection = window.getSelection()
      const range = selection.rangeCount > 0 ? selection.getRangeAt(0) : null
      
      if (range) {
        range.deleteContents()
        const textNode = document.createTextNode(cleanedText)
        range.insertNode(textNode)
        range.setStartAfter(textNode)
        range.collapse(true)
        selection.removeAllRanges()
        selection.addRange(range)
      } else {
        tagRef.current.textContent = (tagRef.current.textContent || '') + cleanedText
        const newRange = document.createRange()
        const textNode = tagRef.current.firstChild || tagRef.current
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
    if (tagRef.current) {
      const text = tagRef.current.textContent || ''
      const cleanedText = text.replace(/[\r\n]+/g, '')
      if (text !== cleanedText) {
        const selection = window.getSelection()
        const range = selection.rangeCount > 0 ? selection.getRangeAt(0) : null
        const cursorOffset = range ? range.startOffset : 0
        const beforeText = cleanedText.substring(0, cursorOffset)
        
        tagRef.current.textContent = cleanedText
        
        if (range) {
          const newRange = document.createRange()
          const textNode = tagRef.current.firstChild || tagRef.current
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
      // Enter 键只是退出编辑状态，不立即保存，等 blur 时保存
      tagRef.current?.blur()
    } else if (e.key === 'Escape') {
      e.preventDefault()
      handleCancel()
      tagRef.current?.blur()
    }
  }, [handleCancel])

  // 处理点击
  const handleClick = useCallback((e) => {
    // 如果点击的是删除按钮，不进入编辑状态
    if (e.target.closest('.speaker-remove-btn')) {
      return
    }
    
    if (tagRef.current) {
      setIsEditing(true)
      const text = getTextContent()
      if (text === '' || isAddButton) {
        tagRef.current.classList.remove('empty')
        setTimeout(() => {
          if (tagRef.current) {
            tagRef.current.focus()
            const range = document.createRange()
            const sel = window.getSelection()
            range.selectNodeContents(tagRef.current)
            range.collapse(false)
            sel.removeAllRanges()
            sel.addRange(range)
          }
        }, 0)
      }
    }
  }, [getTextContent, isAddButton])

  // 处理失去焦点
  const handleBlur = useCallback(() => {
    if (tagRef.current) {
      const cleanedText = getTextContent()
      tagRef.current.textContent = cleanedText
      updateEmptyState()
    }
    if (isAddButton) {
      handleAddSave()
    } else {
      handleSave()
    }
  }, [isAddButton, handleAddSave, handleSave, getTextContent, updateEmptyState])

  // 初始化
  useEffect(() => {
    if (tagRef.current) {
      if (isAddButton) {
        tagRef.current.textContent = ''
      } else {
        tagRef.current.textContent = name || ''
        lastSavedNameRef.current = name || ''
      }
      updateEmptyState()
    }
  }, []) // 只在挂载时执行一次

  return (
    <div className={`speaker-tag ${isAddButton ? 'speaker-tag-add' : ''}`}>
      <span
        ref={tagRef}
        className="speaker-tag-content"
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
        data-placeholder={placeholder}
      />
      {!isAddButton && onDelete && (
        <button
          type="button"
          className="speaker-remove-btn"
          onClick={(e) => {
            e.stopPropagation()
            onDelete()
          }}
          title="删除"
        >
          ×
        </button>
      )}
    </div>
  )
}
