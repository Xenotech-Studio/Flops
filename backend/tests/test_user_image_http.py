"""隔离进程内走真实 chat_v2 HTTP → LLM wire → FlowDoc 工具分发。

模型为脚本桩，只从实际文本上下文取 URL；FlowDoc/COS 外部复制边界打桩。
不访问真实用户、模型或云对象。可单独运行，也由 pytest 驱动。
"""
import os
from pathlib import Path
import subprocess
import sys


def test_desktop_image_http_to_flowdoc_tool():
    result = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--probe"],
                            cwd=Path(__file__).resolve().parents[2],
                            capture_output=True, text=True, timeout=180)
    assert result.returncode == 0, result.stdout[-10000:] + result.stderr[-10000:]
    assert "IMAGE_HTTP_TOOL_PASSED" in result.stdout


def probe():
    import asyncio
    import json
    import re
    import tempfile
    from types import SimpleNamespace as NS
    import server_golden_harness as harness
    import server
    from agent.llm_system import wire_prep
    from agent.tools.flowdoc import tools as flowdoc_tools

    url = "https://test-bucket.cos.ap-guangzhou.myqcloud.com/CHAT_FILES/image_test/original.png"
    destination = "https://test-bucket.cos.ap-guangzhou.myqcloud.com/DOC_ATTACHMENTS/test/copied.png"
    seen = []
    conversations = []
    # 模拟一个支持远程图片输入的视觉供应商；视觉整形函数仍真实执行。
    wire_prep.get_model_vision_capabilities = lambda _: {"image_understanding": {"supports": True}}
    wire_prep._model_requires_base64_image = lambda _: False
    server._get_flowdoc_config = lambda *args, **kwargs: ("http://flowdoc.test", "Bearer test-only")

    async def copy_boundary(**kwargs):
        assert kwargs["source_url"] == url
        seen.append(kwargs)
        return {"success": True, "url": destination, "filename": "copied.png", "mime_type": "image/png", "size_bytes": 12}
    flowdoc_tools._copy_url_to_doc_attachments = copy_boundary

    class TextDrivenLLM(harness._ScriptedLLM):
        async def acompletion(self, **kw):
            conversations.append(self.run_ctx["conversation_id"])
            messages = kw["messages"]
            hints = [m["content"] for m in messages if isinstance(m.get("content"), str)
                     and m["content"].startswith("[系统元信息 · 非用户原话] 本轮用户在聊天中附带以下")]
            assert len(hints) == 1, hints
            source = re.search(r"URL: (\S+)", hints[0]).group(1)
            assert source == url
            assert any(p.get("type") == "image_url" and p["image_url"]["url"] == url
                       for m in messages if isinstance(m.get("content"), list) for p in m["content"])
            if self._i == 0:
                call = harness._tc(0, "open_flowdoc", "open_tool_packages", json.dumps({"package_paths": ["/tools/flowdoc"]}))
                step = [harness._chunk(tool_calls=[call])]
            elif self._i == 1:
                assert any(t["function"]["name"] == "doc_attach_file_from_url" for t in kw["tools"])
                call = harness._tc(0, "copy_image", "doc_attach_file_from_url", json.dumps({"doc_id": "test-doc", "source_url": source, "as_image": True}))
                step = [harness._chunk(tool_calls=[call])]
            else:
                assert self._i == 2
                assert seen and destination in json.dumps(messages)
                step = [harness._chunk(content="已取得原始图片并转存。")]
            self._scripts.append(step)
            return await super().acompletion(**kw)

    harness._ScriptedLLM = TextDrivenLLM
    harness.SCENARIOS = {"desktop_image": {"message": [{"type": "image_url", "image_url": {"url": url}}], "scripts": []}}
    with tempfile.TemporaryDirectory(prefix="image-http-") as output:
        harness.GOLDEN_DIR = output
        assert asyncio.run(harness._amain(NS(scenario="desktop_image", check=False))) == 0
        assert len(seen) == 1, seen
        # 验证不是只在 wire 临时补齐：真实请求已将两种附件 metadata 落库。
        from agent.conversation_system.data import hybrid_store
        conversation_id = conversations[0]
        cid = f"conversation:{harness.TEST_USER}:{conversation_id}"
        root = json.loads(server.redis_client_user.get(cid))
        assert len(root["attachments"]) == 1 and root["attachments"][0]["url"] == url
        history = hybrid_store.get_conv_messages(conversation_id)
        user = next(m for m in history if m["role"] == "user" and not m.get("isMeta"))
        assert user["metadata"]["flops_attachments"][0]["url"] == url
    print("IMAGE_HTTP_TOOL_PASSED")


if __name__ == "__main__":
    root = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(root))
    sys.path.insert(0, str(root / "backend"))
    os.environ["FLOPS_MEMORY_STEWARD"] = "0"
    from scripts.test_sandbox import TestSandbox
    with TestSandbox():
        probe()
