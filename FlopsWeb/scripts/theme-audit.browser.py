"""Local UI contrast audit. All API calls are fulfilled with synthetic data.
Run against Vite: python scripts/theme-audit.browser.py --phase before
No account, production API, or database is used. Admin fixture membership is
injected into the browser's served constants module only; source is unchanged.
"""
import io
from PIL import Image
import argparse
import json
import re
from pathlib import Path
from urllib.parse import urlparse
from playwright.sync_api import sync_playwright

SCAN = r'''() => {
 const rgba = s => {const m=s.match(/[\d.]+/g);return m ? [...m.map(Number).slice(0,3),m.length>3?+m[3]:1] : [0,0,0,0]};
 const blend=(a,b)=>a.slice(0,3).map((v,i)=>v*a[3]+b[i]*(1-a[3]));
 const lum=a=>a.slice(0,3).map(v=>{v/=255;return v<=.04045?v/12.92:((v+.055)/1.055)**2.4}).reduce((s,v,i)=>s+v*[.2126,.7152,.0722][i],0);
 const rows=[];
 const walker=document.createTreeWalker(document.body,NodeFilter.SHOW_TEXT);
 const entries=[];let n;while(n=walker.nextNode())if(n.textContent.trim())entries.push([n.parentElement,n.textContent.trim(),n]);
 for(const e of document.querySelectorAll('input,textarea'))if(e.value||e.placeholder)entries.push([e,e.value||e.placeholder,null]);
 for(const [e,text,node] of entries){
  if(!e||e.closest('script,style,svg,[aria-hidden="true"]'))continue;
  const s=getComputedStyle(e);if(s.visibility==='hidden'||s.display==='none')continue;
  const range=document.createRange();if(node)range.selectNodeContents(node);
  const rect=node?range.getBoundingClientRect():e.getBoundingClientRect();
  if(rect.width<=0||rect.height<=0||rect.bottom<=0||rect.top>=innerHeight||rect.right<=0||rect.left>=innerWidth)continue;
  const x=Math.max(0,Math.min(innerWidth-1,rect.left+Math.min(4,rect.width/2))),y=Math.max(0,Math.min(innerHeight-1,rect.top+Math.min(rect.height/2,8)));
  const top=document.elementFromPoint(x,y);if(top&&!e.contains(top)&&!top.contains(e))continue;
  const chain=[];for(let a=e;a;a=a.parentElement)chain.unshift(a);
  let bg=[255,255,255],opacity=1,complex=false;
  for(const a of chain){const cs=getComputedStyle(a);bg=blend(rgba(cs.backgroundColor),bg);opacity*=+cs.opacity;if(cs.backgroundImage!=='none')complex=true;}
  if(opacity===0)continue;
  const placeholder=!node&&!e.value;const fg=rgba(placeholder?getComputedStyle(e,'::placeholder').color:s.color);
  fg[3]*=opacity;const ink=blend(fg,bg),a=lum(ink),b=lum(bg),ratio=(Math.max(a,b)+.05)/(Math.min(a,b)+.05);
  const disabled=!!e.closest(':disabled,[aria-disabled="true"],.is-disabled');
  const selector=e.tagName.toLowerCase()+(e.id?'#'+e.id:'')+[...e.classList].map(c=>'.'+CSS.escape(c)).join('');
  rows.push({samplePoints:[.2,.5,.8].map(f=>[Math.round(Math.max(0,Math.min(innerWidth-1,rect.left+rect.width*f))),Math.round(Math.max(0,Math.min(innerHeight-1,rect.top+rect.height/2)))]),selector,text:text.slice(0,140),color:placeholder?getComputedStyle(e,'::placeholder').color:s.color,background:bg.map(Math.round),ratio:+ratio.toFixed(2),disabled,opacity,complex,placeholder});
 }
 return rows;
}'''

def scan(page):
    rows=page.evaluate(SCAN)
    complex_rows=[r for r in rows if r['complex']]
    if complex_rows:
        # Actual composited gradient/image backgrounds, with glyphs temporarily hidden.
        style=page.add_style_tag(content='* { color: transparent !important; text-shadow: none !important; -webkit-text-fill-color: transparent !important; } *::placeholder { color: transparent !important; }')
        try:
            pixels=Image.open(io.BytesIO(page.screenshot())).convert('RGB')
        finally:
            style.evaluate('(e)=>e.remove()')
        def luminance(rgb):
            vals=[v/255 for v in rgb]
            return sum((v/12.92 if v<=.04045 else ((v+.055)/1.055)**2.4)*w for v,w in zip(vals,[.2126,.7152,.0722]))
        for r in complex_rows:
            rgba=list(map(float,re.findall(r'[\d.]+',r['color'])))
            alpha=(rgba[3] if len(rgba)>3 else 1)*r['opacity']
            samples=[]
            for point in r['samplePoints']:
                bg=pixels.getpixel(tuple(point));ink=[v*alpha+b*(1-alpha) for v,b in zip(rgba[:3],bg)]
                a,b=luminance(ink),luminance(bg)
                samples.append(((max(a,b)+.05)/(min(a,b)+.05),bg))
            ratio,bg=min(samples)
            r.update(ratio=round(ratio,2),background=list(bg),backgroundMethod='composited screenshot, three glyph-free samples')
    for r in rows:r.pop('samplePoints')
    return rows

parser=argparse.ArgumentParser();parser.add_argument('--phase',default='after');parser.add_argument('--base',default='http://127.0.0.1:5187');parser.add_argument('--check', action='store_true');parser.add_argument('--paths', nargs='*');parser.add_argument('--output',default='/tmp/dark-audit');args=parser.parse_args()
out=Path(args.output);out.mkdir(parents=True,exist_ok=True)
paths=['/','/settings/prefs','/settings/notifications','/settings/models','/settings/usage','/settings/agents','/settings/devices','/settings/skills','/settings/integrations','/settings/about','/docs','/docs/what-is-flops','/docs/install-and-onboard','/en/docs','/intro','/login','/register','/forgot-password','/download','/download_frn','/admin','/tools-test']
paths += ['/admin?tab='+t for t in ['conversations','messages','contextCompress','resourceNodes','clawhubHot','flopsHub','desktop','android','cli','rnDesktop','rnCli','llmAnalytics','visionTest','server']]
paths += ['/c/audit-conversation']
if args.paths: paths=args.paths
results=[]
with sync_playwright() as p:
 browser=p.chromium.launch(executable_path='/home/ubuntu/.cache/ms-playwright/chromium-1194/chrome-linux/chrome',args=['--no-sandbox'])
 for theme in ['dark','light']:
  context=browser.new_context(viewport={'width':1440,'height':1000},color_scheme=theme)
  context.add_init_script(f"localStorage.setItem('flops.colorTheme',{json.dumps(theme)})")
  state={'public':False};errors=[]
  def route(r):
   u=urlparse(r.request.url);path=u.path
   if path.startswith('/api/'):
    data={}
    if path=='/api/validate_login':data={'ok':not state['public'],'user':None if state['public'] else {'id':'dark-audit-fixture','name':'主题审计'}}
    elif path.endswith('/agent-ids'):data={'agent_ids':['audit-agent']}
    elif path=='/api/agent/profile':data={'display_name':'审计助手','call_name':'测试用户'}
    elif path=='/api/agentf':data={'content':'# 人设\n这是一段用于暗色审计的 SOUL 正文。','max_chars':32000}
    elif path=='/api/conversations':data=[]
    elif path.startswith('/api/conversations/audit-conversation'):data={'id':'audit-conversation','title':'对比度审计对话','agent_id':'audit-agent','messages':[{'role':'user','content':'请检查暗色主题的阅读体验。'},{'role':'assistant','content':'这是审计回复。**重点文字**与普通正文都应清晰可读。\n\n- 第一项\n- 第二项\n\n```python\nprint(42)\n```'}]}
    elif path.endswith('/inbox/stream'):return r.fulfill(status=204)
    elif path.endswith('/usage-summary'):data={'monthly_totals':[{'month':'2026-10','prompt_tokens':1200,'completion_tokens':300,'estimated_cost_usd':0.12}],'daily':[{'date':'2026-10-25','has_data':True,'prompt_tokens':1200,'completion_tokens':300,'estimated_cost_usd':0.12}]}
    elif path.endswith('/apns/prefs'):data={'prefs':{}}
    elif path.endswith('/models/config'):data={'all_models':{'审计模型':'openrouter/audit-model'},'allowlist_ids':['openrouter/audit-model'],'allowlist_provider_keys':['openrouter'],'allowlist_provider_catalog':[{'key':'openrouter','label':'审计供应商'}],'provider_key_status':{'openrouter':{'configured':True}}}
    elif path=='/api/admin/users':data=[]
    elif path=='/api/admin/llm-analytics':data={'trends':[],'budget':[],'models':[],'overview':{},'range':{'start':'2026-10-19','end':'2026-10-25'},'accuracy':{},'available_models':[]}
    elif path.startswith('/api/admin/'):data={'users':[],'items':[],'total':0}
    return r.fulfill(json=data)
   if path=='/src/constants.js':
    response=r.fetch();body=re.sub(r'export const ADMIN_USER_IDS = \[[^\]]*\]',"export const ADMIN_USER_IDS = ['dark-audit-fixture']",response.text())
    return r.fulfill(response=response,body=body)
   if not r.request.url.startswith(args.base):return r.abort()
   r.continue_()
  context.route('**/*',route)
  context.route_web_socket('**/api/**', lambda ws: ws.close())
  page=context.new_page();page.on('pageerror',lambda e:errors.append(str(e)))
  for path in paths:
   state['public']=path in ['/login','/register','/forgot-password'];errors.clear()
   page.goto(args.base+path,wait_until='domcontentloaded');page.wait_for_timeout(1000)
   name=path.strip('/').replace('/','-').replace('?','-').replace('=','-') or 'chat'
   assert page.locator('#root').inner_text().strip(), f'Empty React page: {path} ({theme}), {errors}'
   rows=scan(page)
   # Audit scrollable regions as well as the initial viewport.
   scrolls=page.evaluate('''()=>[...document.querySelectorAll('*')].filter(e=>e.scrollHeight>e.clientHeight+40&&e.clientHeight>100&&['auto','scroll'].includes(getComputedStyle(e).overflowY)).map((e,i)=>{e.dataset.auditScroll=i;return i})''')
   for i in scrolls:
    for fraction in [.5,1]:
     page.locator(f'[data-audit-scroll="{i}"]').evaluate('(e,f)=>e.scrollTop=(e.scrollHeight-e.clientHeight)*f',fraction)
     rows+=scan(page)
    page.locator(f'[data-audit-scroll="{i}"]').evaluate('(e)=>e.scrollTop=0')
   unique={json.dumps(row,sort_keys=True):row for row in rows};rows=list(unique.values())
   page.screenshot(path=str(out/f'{args.phase}-{name}-{theme}.png'),full_page=True)
   effective=page.locator('html').get_attribute('data-theme')
   result={'path':path,'requestedTheme':theme,'effectiveTheme':effective,'textNodes':len(rows),'errors':errors.copy(),'rows':rows}
   results.append(result)
   (out/f'{args.phase}.json').write_text(json.dumps(results,ensure_ascii=False,indent=2))
   print(theme,path,'effective',effective,'nodes',len(rows),'low',sum(r['ratio']<4.5 and not r['disabled'] for r in rows),'errors',errors,flush=True)
   if path=='/settings/agents':
    for label in ['长期记忆','近期记忆','每日记忆','其他操作']:
     page.get_by_role('tab',name=label).click() if page.get_by_role('tab',name=label).count() else page.get_by_role('button',name=label,exact=True).click()
     page.wait_for_timeout(150)
     extra=scan(page);results.append({'path':path+'#'+label,'requestedTheme':theme,'effectiveTheme':effective,'textNodes':len(extra),'errors':[],'rows':extra})
     page.screenshot(path=str(out/f'{args.phase}-{name}-{label}-{theme}.png'))
  context.close()
 browser.close()
(out/f'{args.phase}.json').write_text(json.dumps(results,ensure_ascii=False,indent=2))

if args.check:
    problems=[(a['path'],a['requestedTheme'],r['selector'],r['ratio']) for a in results for r in a['rows'] if r['ratio']<4.5 and not r['disabled']]
    errors=[(a['path'],a['errors']) for a in results if a['errors'] or not a['textNodes']]
    assert not errors, errors
    assert not problems, problems
    print('PASS: every audited non-disabled visible text sample meets 4.5:1')
