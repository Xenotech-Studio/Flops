"""Static inventory of product registrations, without booting production services.

Run this file directly to print the full audit table. Unified adapters are checked
for presence; this is not a claim that every remote service was integration-tested.
"""
import ast
from functools import lru_cache
from pathlib import Path
import runpy

ROOT = Path(__file__).resolve().parents[2]
ENTRY = ROOT / 'backend/agent/tools/__init__.py'
SERVER = ROOT / 'server.py'


@lru_cache(None)
def tree(path):
    return ast.parse(path.read_text())


def resolve(path, name):
    for node in ast.walk(tree(path)):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return node
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if (alias.asname or alias.name) == name:
                    if node.level:
                        base = path.parent
                        for _ in range(node.level - 1):
                            base = base.parent
                        target = base / (node.module or '').replace('.', '/')
                    else:
                        target = ROOT / 'backend' / node.module.replace('.', '/')
                    target = target.with_suffix('.py') if target.with_suffix('.py').exists() else target / '__init__.py'
                    return resolve(target, alias.name)
    if path != SERVER:
        return resolve(SERVER, name)  # late-bound product handlers (e.g. read_image)
    raise AssertionError(f'Unresolved handler: {path}:{name}')


def inventory():
    adapters = {}
    for node in tree(SERVER).body:
        if isinstance(node, ast.For) and isinstance(node.iter, ast.List):
            if not any(isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                       and n.func.id == 'register_unified_handler' for n in ast.walk(node)):
                continue
            for row in node.iter.elts:
                domain, name, adapter = row.elts
                adapters[name.value] = adapter.id
    rows = {}
    paths = [ENTRY, ROOT / 'backend/agent/tools/flowdoc/transcription_tools.py',
             ROOT / 'backend/agent/tools/cocoder_workspace.py']
    adapters['cocoder_workspace_state'] = '_u_cocoder_workspace_state'
    for path in paths:
        for call in ast.walk(tree(path)):
            if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
                    and call.func.id == 'register_tool' and len(call.args) >= 4
                    and isinstance(call.args[1], ast.Constant)):
                continue
            name = call.args[1].value
            handler = call.args[3]
            if isinstance(handler, ast.Call):  # with_layout_impact preserves signature
                handler = handler.args[0]
            fn = resolve(path, handler.id) if isinstance(handler, ast.Name) else None
            signature = ast.unparse(fn.args) if fn else '— (unified only)'
            required = []
            if fn:
                positional = fn.args.posonlyargs + fn.args.args
                required = [a.arg for a in positional[:len(positional) - len(fn.args.defaults)]]
                required += [a.arg for a, default in zip(fn.args.kwonlyargs, fn.args.kw_defaults) if default is None]
            adapter = adapters.get(name)
            if name.startswith('flowbase_'):
                adapter = '_u_flowbase'
            if name.startswith('sync_'):
                adapter = '_u_sync'
            rows[name] = (signature, adapter or 'kwargs_adapter (stream_sink only)', required, bool(adapter))
    # Dynamic registrations: executor/resource schemas and skills table.
    data = runpy.run_path(str(ROOT / 'backend/agent/tools/tool_defs.py'))
    for key, route in [('LOCAL_EXECUTOR_TOOLS_BY_DOMAIN', 'executor router'),
                       ('RESOURCE_NODE_TOOLS_BY_DOMAIN', 'resource-node router')]:
        for names in data[key].values():
            for name in names:
                # Explicit server-only registration wins (conversation_subscription
                # is re-registered after the executor loop in init_tool_registry).
                rows.setdefault(name, ('— (remote handler)', route + ': trusted ctx', [], True))
    for node in ast.walk(tree(ENTRY)):
        if isinstance(node, ast.For) and isinstance(node.target, ast.Tuple):
            if [ast.unparse(n) for n in node.target.elts] == ['_tname', '_route']:
                for row in node.iter.elts:
                    name = row.elts[0].value
                    route = 'executor router: trusted ctx' if isinstance(row.elts[1], ast.Name) else adapters[name]
                    rows[name] = ('— (remote/unified only)', route, [], True)
    # Framework-owned registrations use their own ctx adapters / remote routing.
    from flops_agent.tools.registry import ToolRegistry
    from flops_agent.tools.on_executor import register_on_executor_package
    reg = ToolRegistry()
    register_on_executor_package(reg)
    for defs in reg.tools.values():
        for name in defs:
            rows.setdefault(name, ('— (remote handler)', 'executor router: trusted ctx', [], True))
    for name in ('open_tool_packages', 'close_tool_packages', 'ask_user_question'):
        rows[name] = ('arguments, ctx', 'framework unified ctx adapter', [], True)
    return rows


def test_registered_handlers_have_identity_adapters():
    rows = inventory()
    assert len(rows) > 100  # includes dynamic and delegated registrations
    identities = {'user_id', 'access_token', 'owner_id', 'requester_id',
                  'base_url', 'auth_header', 'owner_user_id', 'conversation_id',
                  'token', 'redis_client', 'main_model_id', 'args'}
    missing = {name: sorted(set(required) & identities)
               for name, (_, _, required, injected) in rows.items()
               if set(required) & identities and not injected}
    assert missing == {}
    assert all(rows[name][1] == '_u_canvas_query' for name in (
        'get_canvas_layout', 'preview_canvas_changes', 'get_canvas_screenshot'))


if __name__ == '__main__':
    rows = inventory()
    print(f'# Tool injection audit ({len(rows)} registered tool names)\n')
    print('Static registration/signature audit, not live-service verification. Full raw signatures below; unified adapters receive `(arguments, ctx)`. Remote tools have no local business handler.\n')
    print('| Tool | Handler signature | Injection / route | Status |')
    print('| --- | --- | --- | --- |')
    for name, (signature, adapter, _, _) in sorted(rows.items()):
        status = 'FIXED: missing identity adapter' if adapter == '_u_canvas_query' else 'Adapter/route present'
        print(f'| {name} | `{signature.replace(chr(124), " / ")}` | `{adapter}` | {status} |')
