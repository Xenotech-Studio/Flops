# 测试数据库隔离

`python -m pytest backend/tests` 在收集任何测试模块前，由仓库根目录的
`conftest.py` 创建临时 SQLite 目录和只监听 Unix socket 的 Redis 进程。
不需要启动或配置业务 Redis；缺少 `redis-server` 或启动失败时直接终止测试。
两个 golden harness 独立运行时也使用同一个隔离入口：

```sh
python backend/tests/server_golden_harness.py --check
python backend/tests/steward_golden_harness.py --check
```

测试继承的 `FLOPS_SQLITE_PATH` 会被覆盖。SQLite 连接、URI、符号链接、硬链接
及 `ATTACH` 不能访问临时目录以外的数据库。产品层连接入口也会拒绝遗漏隔离
环境或提前缓存的业务数据库路径。测试应使用 `tmp_path`、默认的 `tempfile`
目录或内存数据库。

旧式 `Redis(host="localhost", port=6379, db=7)` 客户端会改用本次测试的独立实例。
外部连接池、URL 和底层 TCP 连接会被拒绝；同步和异步客户端都受约束。
Python 子进程通过测试专用的 `sitecustomize` 继承连接防护，加载防护失败时退出。
运行结束终止临时 Redis 并清理测试目录，不写入正式 Redis 的持久化文件。

统计测试只向自己创建的内存库插入样本，不再清空共享消息表。测试用户标识
不得复用真实用户。隔离是对意外配置和调用的防护，不是针对恶意 Python 代码的
操作系统安全边界；不要用 `--noconftest`、清除隔离环境或子进程 `-I` 绕过它。

本地提交钩子和 CI 的 `test database isolation` 检查都运行
`python scripts/check_test_database_isolation.py`；检查入口本身也启动隔离环境。
临时 Redis 走 unix socket，Windows（Git for Windows）上的提交钩子会跳过这道检查，
由 CI 把关；需要在 Windows 上验证时到 WSL 或 POSIX 机器上运行。
CI 在每次 push 和 pull request 中运行，用临时
哨兵数据库验证原有内容不变，包括收集顺序、继承错误路径、直接连接、别名路径、
连接池、子进程及缺少 Redis 时的拒绝行为。新 checkout 会从 Git 获得全部防护。
