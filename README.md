# Flow-Oriented Pilot Service (Flops)

### Server

启动后端服务器：
```bash
uvicorn server:app --host 0.0.0.0 --port 8300 --reload
```

#### 后端依赖

需要安装以下 Python 包：
```bash
pip install fastapi uvicorn redis litellm
```

#### 环境变量配置

创建 `.env` 文件或设置环境变量：
```
LITELLM_OPENROUTER_API_KEY=sk-xxx  # OpenRouter API Key
LITELLM_MODEL=openrouter/openai/gpt-4o-mini  # 可选，默认模型
```

#### Redis 配置

确保 Redis 服务运行在 `localhost:6379`，使用：
- db=7: 存储用户数据和对话数据
- db=19: 存储业务数据

### WebApp

#### 安装依赖

```bash
cd FlopsWeb
npm install
```

#### 启动开发服务器

```bash
npm run dev
```

前端会运行在 `http://localhost:5173`（或 Vite 默认端口），通过代理访问后端 API。

#### 功能说明

1. **登录系统**：访问 `/login` 进行登录，使用已有的用户账号
2. **对话管理**：
   - 左侧显示所有历史对话
   - 点击对话可查看和继续对话
   - 点击"新对话"创建新对话
   - 支持删除对话
3. **流式对话**：
   - 使用 SSE（Server-Sent Events）实现流式传输
   - 实时逐字显示 AI 回复
   - 集成 OpenRouter 和 LiteLLM
4. **路由系统**：
   - `/` - 新对话页面（未发送消息时）
   - `/c/:conversationId` - 特定对话页面
   - `/login` - 登录页面
   - 路由切换不刷新页面

### Wechat Terminal

Read ./FlopsWechatTerminal/README.md
