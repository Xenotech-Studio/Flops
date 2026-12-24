/**
 * Cowriter / 富文本：经 Flops /api/flowdoc/tx 访问 FlowDoc 文档树 API。
 */
import { getAuthHeaders } from '../userSystem/app/index.js'
import { createDocTreeClient } from '../flowdoc/docTreeClient.js'
import { purgeFlowdocTxItem } from '../flowdoc/txItemSharedFetch.js'

export class DocTreeManager {
  /**
   * @param {{ getAuthHeaders?: () => Record<string, string>, getConversationId?: () => string, getKConvWire?: () => Promise<string|null>|string|null, treeScope?: 'session'|'all', baseUrl?: string }} [options]
   */
  constructor(options = {}) {
    const gh = options.getAuthHeaders ?? getAuthHeaders
    this._client = createDocTreeClient({
      getAuthHeaders: gh,
      baseUrl: options.baseUrl ?? '/api/flowdoc/tx',
      getConversationId: options.getConversationId,
      getKConvWire: options.getKConvWire,
      treeScope: options.treeScope,
    })
  }

  async getRootFolder() {
    return this._client.getRootFolder()
  }

  async getItem(itemId) {
    return this._client.getItem(itemId)
  }

  /**
   * 作废某 item 的 GET 结果缓存（getItem 有 8s 复用窗口）。
   * 写操作走本类时已自动作废；旁路改动（如 promote 改的是**宿主**的 meta.subdocs、
   * 或 agent 工具在服务端直接改了 meta.subdocs）须调用方点名。
   */
  invalidateItemCache(itemId) {
    purgeFlowdocTxItem(itemId)
  }

  async getTree() {
    return this._client.getTree()
  }

  async getSubtreeFrom(rootId) {
    return this._client.getSubtreeFrom(rootId)
  }

  async createItem(name, type, parentId = null) {
    return this._client.createItem(name, type, parentId)
  }

  async createDoc(title, parentId = null) {
    return this._client.createDoc(title, parentId)
  }

  async createFolder(name, parentId = null) {
    return this._client.createFolder(name, parentId)
  }

  async createTranscription(name, parentId = null) {
    return this._client.createTranscription(name, parentId)
  }

  async createWebPage(name, parentId = null) {
    return this._client.createWebPage(name, parentId)
  }

  async createPaper(name, parentId = null) {
    return this._client.createPaper(name, parentId)
  }

  async updateItem(itemId, updates) {
    return this._client.updateItem(itemId, updates)
  }

  async updateDocTitle(docId, title) {
    return this._client.updateDocTitle(docId, title)
  }

  async deleteItems(itemIds) {
    if (this._batchDeletePending) throw new Error("正在删除，请稍候");
    this._batchDeletePending = true;
    try {
      return await this._client.deleteItems(itemIds);
    } finally {
      this._batchDeletePending = false;
    }
  }

  async deleteItem(itemId) {
    return this._client.deleteItem(itemId)
  }

  async promoteSubdocToTree(itemId) {
    return this._client.promoteSubdocToTree(itemId)
  }

  /** 删除内嵌文档：摘指针 + 删本体由服务端一次做完，回传最新 subdocs */
  async deleteSubdoc(itemId, anchorId) {
    return this._client.deleteSubdoc(itemId, anchorId)
  }

  async moveItem(itemId, newParentId) {
    return this._client.moveItem(itemId, newParentId)
  }

  async updateChildrenOrder(itemId, childrenIds) {
    return this._client.updateChildrenOrder(itemId, childrenIds)
  }

  async getRootDocs() {
    return this._client.getRootDocs()
  }

  async getChildren(itemId) {
    return this._client.getChildren(itemId)
  }
}
