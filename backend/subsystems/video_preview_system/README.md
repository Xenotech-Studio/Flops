# video_preview_system —— 视频附件旁路镜像

视频附件后台异步转 H.264（`transcode.py` `worker.py`），URL 维度共享镜像，附件转存时 COS 服务端 copy 继承
（`doc_inherit.py` `store_patch.py`），启动恢复未完成任务（`boot_recover.py`）。

依赖：infra。无端点。
