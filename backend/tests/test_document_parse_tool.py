"""The document parser uses the product's existing executor registry tables."""
import runpy
from pathlib import Path


def test_document_parse_registration():
    root = Path(__file__).resolve().parents[2]
    definitions = runpy.run_path(str(root / 'backend/agent/tools/tool_defs.py'))
    name = 'local_document_parse'
    tools = [tool for tool in definitions['LOCAL_EXECUTOR_TOOLS'] if tool['function']['name'] == name]
    assert len(tools) == 1
    assert set(tools[0]['function']['parameters']['properties']) == {'path', 'file_path', 'url', 'device_id'}
    assert name in definitions['LOCAL_EXECUTOR_TOOLS_BY_DOMAIN']['/tools/on_executor/basic']
    assert definitions['LOCAL_TOOL_CAPABILITY_REQUIREMENTS'][name] == ['executor.document.parse']
