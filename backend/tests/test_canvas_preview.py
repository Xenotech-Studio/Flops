"""Read-only real DOM preview regression; no task service writes."""
import asyncio
import os
from pathlib import Path
import pytest

@pytest.mark.skipif(os.environ.get('FLOWTASK_PLACEMENT_E2E') != '1', reason='requires built renderer and Chrome')
def test_preview_regressions():
    asyncio.run(check_preview())

async def check_preview():
    from playwright.async_api import async_playwright
    bundle=Path(__file__).parents[2]/'FlopsWeb/dist/task-placement'
    async with async_playwright() as pw:
        browser=await pw.chromium.launch(channel='chrome',headless=True)
        try:
            page=await browser.new_page()
            await page.add_style_tag(content=(bundle/'placement.css').read_text())
            await page.add_script_tag(content=(bundle/'placement.js').read_text())
            result=await page.evaluate('''async () => {
                const t=(id,x,y,extra={})=>({id,title:id,type:'task',relPos:{x,y},childrenId:[],...extra});
                const siblings=[t('parent',0,0,{childrenId:['a','b','c']}),
                    ...['a','b','c'].map(id=>t(id,0,100,{primaryParentId:'parent'})),t('external',160,110)];
                const serialized=JSON.stringify(siblings);
                const before=await FlowtaskPlacement.getCanvasLayout({tasks:siblings});
                const after=await FlowtaskPlacement.previewCanvasChanges({tasks:siblings,operations:['a','b','c'].map(taskId=>({kind:'move',taskId,parentId:'parent'}))});
                if(JSON.stringify(siblings)!==serialized)throw Error('mutated source');
                const ext=after.nodes.find(n=>n.id==='external');
                if(ext.worldPosition.x!==160||ext.worldPosition.y!==110)throw Error('moved external');
                const chain=[t('parent',0,0),t('a',0,70,{title:'customize-runner: customize the local execution runner',primaryParentId:'parent'}),t('b',0,70,{primaryParentId:'a'}),t('c',0,70,{title:'context-window: managing conversation context windows',primaryParentId:'b'}),t('d',0,70,{primaryParentId:'c'})];
                chain.slice(0,-1).forEach((n,i)=>n.childrenId=[chain[i+1].id]);
                const cb=await FlowtaskPlacement.getCanvasLayout({tasks:chain});
                const ca=await FlowtaskPlacement.previewCanvasChanges({tasks:chain,operations:chain.slice(1).map(n=>({kind:'move',taskId:n.id,parentId:n.primaryParentId}))});
                return {siblingsBefore:before.issues.filter(i=>i.kind==='overlap').length,siblingsAfter:after.issues.length,
                    chainBefore:cb.issues.filter(i=>i.kind==='overlap').length,chainAfter:ca.issues.length,
                    unchanged:after.unchangedExistingPositions,readOnly:after.readOnly};
            }''')
            assert result=={'siblingsBefore':3,'siblingsAfter':0,'chainBefore':2,'chainAfter':0,'unchanged':True,'readOnly':True},result
        finally: await browser.close()

@pytest.mark.skipif(os.environ.get('FLOWTASK_PLACEMENT_E2E') != '1', reason='requires built renderer and Chrome')
def test_full_flowchart_regions_and_hidden_nodes():
    asyncio.run(check_regions())

async def check_regions():
    import json
    from playwright.async_api import async_playwright
    bundle=Path(__file__).parents[2]/'FlopsWeb/dist/task-placement'
    async with async_playwright() as pw:
        browser=await pw.chromium.launch(channel='chrome',headless=True)
        try:
            page=await browser.new_page()
            await page.add_style_tag(content=(bundle/'placement.css').read_text())
            await page.add_script_tag(content=(bundle/'placement.js').read_text())
            facts=await page.evaluate('''async()=>{
                const child=(id,parent,extra={})=>({id,title:id,type:'task',childrenId:[],primaryParentId:parent,relPos:{x:30,y:70},...extra});
                const edge=(order)=>({type:'chore',order,offset:{x:0,y:0}});
                const tasks=[
                    {id:'periodic',title:'periodic',type:'periodic_group',relPos:{x:0,y:0},childrenId:['old','middle','new'],childrenEdgeState:{old:edge(0),middle:edge(1),new:edge(2)},periodicZone:{recentLimit:2}},
                    child('old','periodic',{periodicSpawn:{occurrenceDate:'2026-09-22'}}),child('middle','periodic',{periodicSpawn:{occurrenceDate:'2026-10-13'}}),child('new','periodic',{periodicSpawn:{occurrenceDate:'2026-10-20'}}),
                    {id:'chore',title:'chore',type:'chore_area',relPos:{x:600,y:0},childrenId:['member'],childrenEdgeState:{member:edge(0)},choreZone:{filter:'all'}},
                    child('member','chore',{childrenId:['descendant']}),child('descendant','member',{title:'customize-runner: customize the local execution runner',relPos:{x:0,y:120}}),
                    {id:'collapsed',title:'collapsed',type:'milestone',relPos:{x:1200,y:0},childrenId:['hidden'],collapsible:true,collapsed:true},child('hidden','collapsed')];
                const original=JSON.stringify(tasks);
                const report=await FlowtaskPlacement.getCanvasLayout({tasks});
                if(JSON.stringify(tasks)!==original)throw Error('renderer changed input');
                return report;
            }''')
            by_id={n['id']:n for n in facts['nodes']}
            assert facts['measurementContext']=='isolated-flowchart-dom'
            assert by_id['old']['hidden'] and by_id['old']['hiddenReason']=='region_filter_or_recent_limit'
            assert by_id['hidden']['hidden'] and by_id['hidden']['hiddenReason']=='collapsed_ancestor'
            assert by_id['new']['worldPosition']['y'] < by_id['middle']['worldPosition']['y']
            assert by_id['descendant']['regionId']=='chore'
            for key in ('periodic','chore','member','descendant','collapsed'):
                assert by_id[key]['size']['source']=='measured'
                assert by_id[key]['measuredCardRect']['height']>0
            assert len(facts['regions'])==2
            Path('/tmp/perception-C-regions.json').write_text(json.dumps(facts,ensure_ascii=False,indent=2))
        finally: await browser.close()

@pytest.mark.skipif(os.environ.get('FLOWTASK_PLACEMENT_E2E') != '1', reason='requires built renderer and Chrome')
def test_optional_readonly_screenshot():
    asyncio.run(check_screenshot())

async def check_screenshot():
    from playwright.async_api import async_playwright
    bundle=Path(__file__).parents[2]/'FlopsWeb/dist/task-placement'
    async with async_playwright() as pw:
        browser=await pw.chromium.launch(channel='chrome',headless=True)
        try:
            page=await browser.new_page(viewport={'width':1440,'height':900})
            await page.context.set_offline(True)
            await page.add_style_tag(content=(bundle/'placement.css').read_text())
            await page.add_script_tag(content=(bundle/'placement.js').read_text())
            result=await page.evaluate('''async()=>FlowtaskPlacement.prepareCanvasScreenshot({tasks:[
                {id:'parent',title:'Canvas review — readonly',type:'task',childrenId:['child'],relPos:{x:0,y:0}},
                {id:'child',title:'Measured 150px card',type:'task',childrenId:[],relPos:{x:0,y:130},primaryParentId:'parent'}]})''')
            assert result['viewportStatus']=='not-user-viewport'
            assert result['canvas']=={'width':1440,'height':900}
            assert await page.locator('.react-flow__node').count()==2
            assert await page.locator('.ftc-root').evaluate('(e)=>getComputedStyle(e).visibility')=='visible'
            await page.screenshot(path='/tmp/perception-E-review.png')
        finally: await browser.close()
