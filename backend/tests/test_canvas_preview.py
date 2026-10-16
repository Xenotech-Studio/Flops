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
