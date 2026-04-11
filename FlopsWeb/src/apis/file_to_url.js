/**
 * 上传文件到 COS，返回 URL（与 FlowDoc 同源接口 POST /api/file_to_url）
 */
export function uploadFileToURL(file, folder, callback, onProgress) {
  const url = '/api/file_to_url'
  const formData = new FormData()
  formData.append('file', file)
  formData.append('folder', folder)

  const xhr = new XMLHttpRequest()

  if (onProgress) {
    onProgress(1)
    xhr.upload.addEventListener('progress', (e) => {
      if (e.lengthComputable && e.total > 0) {
        const progress = Math.round((e.loaded / e.total) * 100)
        onProgress(progress)
      }
    })
  }

  xhr.addEventListener('load', () => {
    if (onProgress) {
      onProgress(100)
    }
    if (xhr.status === 200) {
      try {
        const data = JSON.parse(xhr.responseText)
        if (data.url) {
          callback(null, data.url)
        } else {
          callback(new Error('上传失败：接口没有返回URL'))
        }
      } catch {
        callback(new Error('上传失败：响应解析错误'))
      }
    } else {
      callback(new Error(`上传失败：HTTP ${xhr.status}`))
    }
  })

  xhr.addEventListener('error', () => {
    callback(new Error('上传失败：网络错误'))
  })

  xhr.addEventListener('abort', () => {
    callback(new Error('上传已取消'))
  })

  xhr.open('POST', url)
  xhr.send(formData)
}
