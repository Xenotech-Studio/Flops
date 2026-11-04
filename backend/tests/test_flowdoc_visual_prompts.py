"""Actual tool descriptions and model projection examples must survive Python → JS."""
import ast
import importlib.util
import json
import re
import subprocess
from pathlib import Path

from agent.flowdoc_protocol import PROTOCOL, visual_instruction
from agent.llm_system.visual_widget_wire import strip_show_visual_widget_code

ROOT = Path(__file__).parents[2]
CORE = ROOT / 'FlopsWeb/src/flowdoc-editor-core'


def assignments(path, names):
    tree = ast.parse(path.read_text())
    selected = [n for n in tree.body if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id in names for t in n.targets)]
    scope = {'PROTOCOL': PROTOCOL, 'visual_instruction': visual_instruction}
    exec(compile(ast.Module(body=selected, type_ignores=[]), str(path), 'exec'), scope)
    return scope


def test_actual_agent_examples_materialize_and_pass_javascript_guard():
    visual = assignments(ROOT / 'backend/agent/tools/general/visualize.py', {'SHOW_VISUAL_TOOL', 'GET_VISUAL_TOOL'})
    package = assignments(ROOT / 'backend/agent/tools/flowdoc/meta.py', {'PACKAGES'})
    note = strip_show_visual_widget_code({'widget_code': '<svg/>', 'visual_id': 'vis_actual'})['note']
    assert 'id=vis_actual\n```' in note
    assert 'widget_code' not in strip_show_visual_widget_code({'widget_code': '<svg/>', 'visual_id': 'vis_actual'})
    texts = [visual[name]['function']['description'] for name in ('SHOW_VISUAL_TOOL', 'GET_VISUAL_TOOL')]
    texts += [package['PACKAGES'][0]['system_prompt'], note]
    spec = importlib.util.spec_from_file_location('prompt_materializer', ROOT / 'backend/agent/tools/flowdoc/visual_materialize.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    outputs = []
    for text in texts:
        examples = re.findall(r'```flowdoc-visual id=vis_[A-Za-z0-9_-]+\n```', text)
        assert len(examples) == 1
        output, errors = module.materialize(examples[0], lambda _: {'mode': 'svg', 'code': '<svg id="x"/>'})
        assert not errors
        outputs.append(output)
    script = "import {prepareMarkdownWrite} from './markdownWriteGuard.js'; let s=''; for await (const c of process.stdin) s+=c; for(const md of JSON.parse(s)){const n=prepareMarkdownWrite(md); if(n[0].type!=='visual'||!n[0].code.includes('<svg'))throw Error('bad materialization');}"
    subprocess.run(['node', '--input-type=module', '-e', script], cwd=CORE, input=json.dumps(outputs), text=True, check=True)


def test_all_write_tools_share_short_reminder_and_patch_stays_disabled():
    names = {'TOOL_DOC_CREATE_FROM_MD', 'TOOL_DOC_WRITE_AS_MD', 'TOOL_DOC_EDIT_AS_MD', 'TOOL_DOC_PATCH_AS_MD'}
    definitions = assignments(ROOT / 'backend/agent/tools/flowdoc/tools.py', names)
    for name in names:
        assert PROTOCOL['short_reminder'] in definitions[name]['function']['description']
    tree = ast.parse((ROOT / 'backend/agent/tools/__init__.py').read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == 'register_tool':
            assert not any(isinstance(arg, ast.Constant) and arg.value == 'doc_patch_as_md' for arg in node.args)
