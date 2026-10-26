import React from 'react';
import {renderToStaticMarkup} from 'react-dom/server';
import ExecCommandCard from '../../FlopsDesktop/src/flops-chat-ui/ToolBlock/cards/ExecCommandCard.jsx';
import {readFileSync,writeFileSync} from 'node:fs';
const log=readFileSync('FlopsWeb/docs-assets/figure-1-verification/terminal-density-output.txt','utf8');
const block={tool_name:'shell',status:'completed',arguments:{command:'python -m pytest -v -p no:cacheprovider FlopsDesktop/python_core/tests/test_terminal_text.py'},result:{stdout:log.trim().split('\n').at(-1).replace(/^=+ | =+$/g, ''),exit_code:0}};
writeFileSync('FlopsWeb/docs-assets/figure-1-verification/command-card.html',renderToStaticMarkup(<ExecCommandCard block={block} cardKey="figure" toolCardViewMode={{figure:'full'}} setToolCardMode={()=>{}} stickyExpandVisibleByKey={{}} fileCardScrollRefs={{current:{}}}/>));
