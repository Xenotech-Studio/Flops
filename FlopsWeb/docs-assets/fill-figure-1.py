from pathlib import Path
import html,re,tokenize,io,keyword,json
base=Path(__file__).resolve().parent
repo=base.parents[1]
p=base/'figure-1.html'
s=p.read_text()
s=re.sub(r'/\* Density only:.*?(?=</style>)','',s,flags=re.S)
s=s.replace('<link rel="stylesheet" href="../../FlopsDesktop/src/flops-chat-ui/chat-ui.css">','')
s=s.replace('<html lang="zh-CN">','<html lang="zh-CN" data-theme="dark">')
lines=(repo/'FlopsDesktop/python_core/tests/test_terminal_text.py').read_text().splitlines()
# Tokenize the complete file, retaining source offsets and continuous line numbers.
colors={tokenize.STRING:'#CE9178',tokenize.COMMENT:'#6A9955',tokenize.NUMBER:'#B5CEA8',tokenize.OP:'#D4D4D4'}
spans={}
prev=''
for t in tokenize.generate_tokens(io.StringIO('\n'.join(lines)).readline):
 color=colors.get(t.type)
 if t.type==tokenize.NAME:
  color='#569CD6' if keyword.iskeyword(t.string) else '#DCDCAA' if prev=='def' or t.string in ('assertEqual','normalize_text','decode_scrollback','encode','join','read_text','splitlines','strip','startswith','assertIn','main') else '#4EC9B0' if prev=='class' else '#9CDCFE'
 if color and t.start[0]==t.end[0]:spans.setdefault(t.start[0],[]).append((t.start[1],t.end[1],color))
 if t.type not in (tokenize.NL,tokenize.NEWLINE,tokenize.INDENT,tokenize.DEDENT):prev=t.string
out=[]
for n in range(196,224):
 line=lines[n-1]; pos=0; rendered=''
 for a,b,c in spans.get(n,[]):
  rendered+=html.escape(line[pos:a])+f'<span style="color:{c}">'+html.escape(line[a:b])+'</span>';pos=b
 rendered+=html.escape(line[pos:])
 out.append(f'<span class="code-line" data-line="{n}"><span class="ln">{n}</span>{rendered}</span>')
s=re.sub(r'<pre class="code">.*?</pre>',lambda m:'<pre class="code">'+'\n'.join(out)+'</pre>',s,flags=re.S)
paths=['python_core','python_core/executor']+[f'python_core/executor/{x}' for x in ['__init__.py','bg_task_registry.py','file_stream.py','remote.py','run_summary.py','shell_runner.py','terminal.py','terminal_text.py','tree_grep.py']]+['python_core/tests']+[f'python_core/tests/{x}' for x in ['__init__.py','test_agentf_kagent_wire.py','test_anchor_parity.py','test_cli_core_stop.py','test_executor_reconnect.py','test_runtime_lifecycle.py','test_terminal_text.py']]+['python_core/shared','python_core/client','python_core/runtime.py','python_core/requirements.txt']
rows=''
for path in paths:
 f=repo/'FlopsDesktop'/path
 assert f.exists(),f
 folder=f.is_dir();expanded=path in ['python_core','python_core/executor','python_core/tests']
 rows+=f'<div class="tree-node {"selected" if f.name=="test_terminal_text.py" else ""}" data-path="{path}" style="padding-left:{14*path.count("/")}px">{("⌄ ▱ " if expanded else "› ▱ ") if folder else "◇ "}{f.name}</div>'
s=re.sub(r'<div class="indent">⌄ ▱ python_core.*?</div></div></div></div>',rows+'</div>',s,count=1,flags=re.S)
log=(base/'figure-1-verification/terminal-density-output.txt').read_text().splitlines()
excerpt=[log[5]]+log[40:49]+[log[-1]]
terminal='\n'.join(html.escape(x).replace('FlopsDesktop/python_core/tests/test_terminal_text.py::','<span class="logpath">FlopsDesktop/python_core/tests/test_terminal_text.py::</span>') for x in excerpt)
s=re.sub(r'(<div class="output"><pre>).*?(</pre>)',lambda m:m[1]+terminal+m[2],s,count=1,flags=re.S)
card=(base/'figure-1-verification/command-card.html').read_text()
request='帮我检查家里电脑上的项目，必要时调用 Codex，跑完测试告诉我结果，先不要提交代码。'
progress='我来检查一下项目，先跑一遍测试看看当前状态。'
result='42 项测试全部通过。'
summary='这组测试通过，未发现需要修改的地方。没有修改或提交代码。'
card=card.replace('FlopsDesktop/python_core/', 'my-app/python_core/')
card+='<div class="test-duration" data-en="pytest duration: 0.07s">pytest 耗时：0.07s</div>'
conversation=f'<div class="chat-user" data-message="user">{request}</div><div class="chat-reply" data-message="assistant"><small>Flops</small><p>{progress}</p></div><div class="command-record" data-message="tool">{card}</div><div class="chat-reply" data-message="assistant"><p>{result}</p></div><div class="chat-reply" data-message="assistant"><p>{summary}</p></div>'
s=re.sub(r'(<div class="desktop-chat">).*?(<div class="desktop-composer">)',lambda m:m[1]+conversation+m[2],s,count=1,flags=re.S)
mobile=f'<div class="user" data-message="user">{request}</div><div class="assistant" data-message="assistant"><div class="role">Flops</div>{progress}</div><div class="command-record" data-message="tool">{card}</div><div class="assistant" data-message="assistant">{result}</div><div class="assistant" data-message="assistant">{summary}</div>'
s=re.sub(r'(<div class="messages">).*?(<div class="composer">)',lambda m:m[1]+mobile+'</div>'+m[2],s,count=1,flags=re.S)
s=s.replace('class="conversation-tab">terminal_text ', 'class="conversation-tab">my-app ')
s=s.replace('<b>terminal_text</b>', '<b>my-app</b>')
s=s.replace('⌄ ▱ FlopsDesktop <span class="device">', '⌄ ▱ my-app <span class="device">')
css='''\n/* Density only: hardware and three-column geometry retained. */
:root{--color-bg:#1e1e1e;--color-bg-muted:#262626;--color-border:#3e3e3e;--color-text-body:#c6c6c6;--color-text-muted:#969696}
.code-line{display:inline-block;min-width:100%}.code-line[data-line="202"]{background:#ffffff0a}
.screen .tree-node{height:26px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.logpath{display:none}.screen .output pre{line-height:13px}.screen .desktop-chat{padding-top:24px}
.screen .chat-reply{margin-top:18px}.command-record{max-width:450px;margin:18px auto 0}
.test-duration{font-size:12px;color:#969696;margin-top:4px}.messages .command-record{margin:8px 12px}.messages .command-record svg{width:14px;height:14px}.messages .tool-card-exec-scroll{max-height:108px}.messages .tool-card-exec-prompt{white-space:normal;overflow-wrap:anywhere}.messages .assistant{font-size:15px;line-height:22px}.screen .command-record svg{width:14px;height:14px}.messages .assistant{padding:8px 12px}.messages .user{margin-bottom:8px}
'''
s=s.replace('</style>',css+'</style><link rel="stylesheet" href="../../FlopsDesktop/src/flops-chat-ui/chat-ui.css">')
translations={request:'Check the project on my home computer. Use Codex if needed, run tests and report the results. Do not commit code yet.',progress:'I’ll check the project and run the tests first.',result:'All 42 tests passed.',summary:'This test suite passed, with no changes indicated. No code was changed or committed.'}
for zh,en in translations.items():
 s=s.replace(zh,'<span data-en="'+html.escape(en,quote=True)+'">'+zh+'</span>')
p.write_text(s)
(base/'figure-1-verification/tree-paths.json').write_text(json.dumps(paths,indent=2)+'\n')
