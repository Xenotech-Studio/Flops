# 工具测试脚本（手动运行，不进 pytest：需要真实 FlowTask 服务与登录态）

## 使用方法

### 基本用法

```bash
# 测试所有工具（使用默认用户 steven）
python tests/manual_flowtask_tools.py

# 指定用户ID
python tests/manual_flowtask_tools.py your_user_id

# 指定用户ID和access_token
python tests/manual_flowtask_tools.py your_user_id your_access_token
```

## 测试内容

1. **FlowTaskServer 连接测试**
   - 检查 FlowTaskServer 是否可访问
   - 显示服务器 URL

2. **通用工具测试**
   - `get_current_time` - 获取当前时间
   - `get_moon_phase` - 获取月相信息

3. **FlowTask 工具测试**（需要 FlowTaskServer 运行）
   - 从 Redis 获取 access_token
   - 测试直接调用 FlowTaskServer API
   - 测试 `get_tasks` 工具处理器的各种过滤场景

## 故障排查

### FlowTaskServer 连接失败

如果看到 "All connection attempts failed" 错误：

1. **检查 FlowTaskServer 是否运行**
   ```bash
   # 检查 FlowTaskServer 进程
   # 或者查看 FlowTaskServer 的日志
   ```

2. **检查 URL 配置**
   - 默认 URL: `https://task.xenotech.studio`
   - 可在 `config.py` 中设置: `FLOWTASK_SERVER_URL = "https://task.xenotech.studio"`
   - 或通过环境变量设置: `export FLOWTASK_SERVER_URL=https://task.xenotech.studio`

3. **检查网络连接**
   ```bash
   # 测试连接
   curl https://task.xenotech.studio/api/users?super_command=just%20do%20it
   ```

### 无法获取 access_token

如果无法从 Redis 获取 access_token：

1. **确保用户已登录 FlowTask**
   - 在 FlowTask 前端登录
   - 登录后会在 Redis 中创建 access_token

2. **检查 Redis 连接**
   ```python
   from redis import Redis
   redis = Redis(host='localhost', port=6379, db=7)
   # 查看用户的 token
   keys = redis.keys("access_token:your_user_id:*")
   ```

3. **手动指定 access_token**
   ```bash
   python tests/manual_flowtask_tools.py your_user_id your_access_token
   ```

## 依赖

确保已安装以下依赖：

```bash
pip install httpx redis
```

