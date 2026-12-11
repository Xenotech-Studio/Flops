"""Explicit developer-only JS oracle. Never imported by production geometry.

Run after Web build: python backend/tests/generate_flowtask_layout_goldens.py
Replaces reviewed synthetic goldens, NOT the pinned source hashes. A changed JS
hash requires reviewing the Python rules before updating sources.json.
"""
import asyncio
import argparse
import hashlib
import subprocess
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / 'backend/tests/fixtures/flowtask-layout'


def task(id, title=None, **extra):
    return dict(id=id, title=title or id, type='task', childrenId=[], relPos=dict(x=0,y=0), **extra)


def cases():
    nodes = [task('card-'+str(i), title, fontSize=font) for i,(title,font) in enumerate([
        ('Short',14),('customize-runner: customize the local execution runner',14),
        ('context-window: managing conversation context windows',14),('重写：停止任务并接收用户输入（05）',14),
        ('中文 English 混排标题\n第二行',14),('项目总结',18),('First\nSecond\n',14),('一期基础框架搭建\n',14),
        ('This_is_one_unbreakable_identifier_with_no_spaces',14),('Markdown is plain **text**',14)])]
    nodes.append({**task('milestone','里程碑'), 'type':'milestone','collapsible':True,'collapsed':True,'icon':'🎯','childrenId':['hidden']})
    nodes.append({**task('hidden'), 'primaryParentId':'milestone','relPos':{'x':0,'y':100}})
    for i,n in enumerate(nodes):
        if n['id']!='hidden':n['relPos']={'x':i*260,'y':0}
    edge=lambda order:dict(type='chore',order=order,offset=dict(x=0,y=0))
    regions=[{**task('periodic'),'type':'periodic_group','childrenId':['old','middle','new'],
        'childrenEdgeState':{n:edge(i) for i,n in enumerate(['old','middle','new'])},'periodicZone':{'recentLimit':2}},
        *[{**task(n),'primaryParentId':'periodic','periodicSpawn':{'occurrenceDate':date},'relPos':dict(x=90,y=88)} for n,date in [('old','2026-09-22'),('middle','2026-10-13'),('new','2026-10-20')]],
        {**task('chore'),'type':'chore_area','relPos':dict(x=600,y=0),'childrenId':['member','done'],
         'childrenEdgeState':{'member':edge(0),'done':edge(1)},'choreZone':{'filter':'hide_done'}},
        {**task('member'),'primaryParentId':'chore','childrenId':['desc']},
        {**task('desc','customize-runner: customize the local execution runner'),'primaryParentId':'member','relPos':dict(x=0,y=120)},
        {**task('done'),'primaryParentId':'chore','done':True}]
    return [{'name':'cards-and-collapse','tasks':nodes},{'name':'regions-and-subtrees','tasks':regions}]


async def main(refresh_sources=False):
    bundle=ROOT/'FlopsWeb/dist/task-placement'
    manifest=json.loads((bundle/'manifest.json').read_text())
    sources=json.loads((ROOT/'backend/agent/tools/flowtask/layout_model/sources.json').read_text())
    core=ROOT/'FlopsWeb/src/flowtask-core'
    checkout=subprocess.check_output(['git','-C',str(core),'rev-parse','HEAD'],text=True).strip()
    dirty=subprocess.check_output(['git','-C',str(core),'status','--porcelain'],text=True).strip()
    if dirty or manifest['coreCommit'] != checkout:
        raise RuntimeError('Renderer must be rebuilt from the current clean checkout, including when refreshing sources')
    for filename,key in [('placement.js','bundleSha256'),('placement.css','cssSha256')]:
        if hashlib.sha256((bundle/filename).read_bytes()).hexdigest()!=manifest[key]:
            raise RuntimeError('Mixed renderer artifact: '+filename)
    if (not refresh_sources and manifest['coreCommit']!=sources['coreCommit']) or manifest['sourceDirty']:
        raise RuntimeError('Build clean pinned core before regenerating goldens')
    from playwright.async_api import async_playwright
    async with async_playwright() as pw:
        browser=await pw.chromium.launch(channel='chrome',headless=True)
        try:
            locale = 'zh-CN'
            page=await browser.new_page(viewport={'width':1440,'height':900},locale=locale,timezone_id='Asia/Shanghai')
            # Browser locale alone leaves the document language unset for CJK line breaking.
            await page.set_content(f'<html lang="{locale}"></html>')
            await page.add_style_tag(content=(bundle/'placement.css').read_text())
            await page.add_script_tag(content=(bundle/'placement.js').read_text())
            if refresh_sources:
                # Explicit maintenance only, never a test auto-update or runtime fallback.
                core=ROOT/'FlopsWeb/src/flowtask-core'
                sources['coreCommit']=subprocess.check_output(['git','-C',str(core),'rev-parse','HEAD'],text=True).strip()
                sources['files']={name:hashlib.sha256((core/name).read_bytes()).hexdigest() for name in sources['files']}
                sources['arialAdvances14']=await page.evaluate("""()=>{const c=document.createElement('canvas').getContext('2d');c.font='14px Arial';return Object.fromEntries(Array.from({length:95},(_,i)=>{const s=String.fromCharCode(i+32);return [s,c.measureText(s).width]}))}""")
                (ROOT/'backend/agent/tools/flowtask/layout_model/sources.json').write_text(json.dumps(sources,indent=2)+'\n')
            rows=[]
            for case in cases():
                report=await page.evaluate('tasks=>FlowtaskPlacement.getCanvasLayout({tasks})',case['tasks'])
                rows.append({**case,'expected':[{'id':n['id'],'position':n['worldPosition'],'size':{k:n['size'][k] for k in ('width','height')},'hidden':n['hidden']} for n in report['nodes']]})
            # Candidate math oracle is independent of measurement and has zero tolerance.
            nearby_source=(ROOT/'FlopsWeb/src/flowtask-core/graph/nearbyPlacement.js').read_text().replace('export function','function')
            placements=[]
            for spec in [dict(parent=dict(x=0,y=0,width=150,height=91),siblings=[],obstacles=[dict(x=0,y=0,width=150,height=91),dict(x=0,y=101,width=150,height=70)],size=dict(width=150,height=49)),
                         dict(parent=dict(x=0,y=0,width=150,height=70),siblings=[dict(x=160,y=80,width=150,height=49)],obstacles=[dict(x=0,y=0,width=150,height=70),dict(x=0,y=80,width=150,height=500)],size=dict(width=150,height=70))]:
                expected=await page.evaluate('(spec)=>{'+nearby_source+';return findNearbyPlacement(spec)}',spec)
                placements.append(dict(input=spec,expected=expected))
            FIXTURES.mkdir(parents=True,exist_ok=True)
            (FIXTURES/'golden.json').write_text(json.dumps({'coreCommit':sources['coreCommit'],'oracle':'local Chromium actual core; synthetic data; never a runtime dependency','cases':rows,'placements':placements},ensure_ascii=False,indent=2)+'\n')
        finally:await browser.close()

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--refresh-sources',action='store_true',help='Only after reviewing/updating Python rules; changes pinned hashes and font calibration')
    asyncio.run(main(parser.parse_args().refresh_sources))
