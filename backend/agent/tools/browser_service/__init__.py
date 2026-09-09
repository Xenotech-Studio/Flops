"""进程外浏览器服务。

把 Playwright（会 fork node driver）从多线程的 FastAPI worker 进程里隔离出去：
启动期用 multiprocessing 的 **spawn** context 拉起一个干净的子进程（全新解释器，不继承
多线程锁状态），由它独占 Playwright、启动期 start 一次并池化复用 browser；API 进程通过
本地 unix socket 把"渲染这些 URL"的请求发给它，拿回渲染后的 HTML / 截图。

这样 API 进程里再不会发生 os.fork()，2026-06-23 那类 "fork 多线程进程 → 子进程继承死锁"
的卡死从根上消除。

模块边界（重要）：
- protocol.py / worker.py 只依赖 playwright + 标准库，**不得 import server.py 或任何 backend
  重模块**——spawn 子进程会重新 import worker 入口，保持其轻量、快速、无副作用。
- client.py 跑在 API 进程，负责拉起 / 监控 / 重启子进程，以及请求-响应/流式事件的关联。
"""
