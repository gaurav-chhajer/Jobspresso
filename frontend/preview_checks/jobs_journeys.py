"""Deterministic synthetic journeys, plus real pointer/keyboard browser checks.

Run from the repository root. This tests the local fixture, not production capacity
or human satisfaction. Requires the already installed Playwright and Edge.
"""
import json
import time
from pathlib import Path
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / '.taste-skill' / 'jobs-journeys'
OUT.mkdir(parents=True, exist_ok=True)
URL = (ROOT / 'frontend/jobs-explorer-preview.html').as_uri()
JOURNEY = r'''(i) => {
 const errors=[]; const assert=(ok,msg)=>{if(!ok)errors.push(msg)};
 const click=s=>document.querySelector(s).click();
 const set=(id,v)=>{const e=document.getElementById(id);e.value=v;e.dispatchEvent(new Event(id==='query'?'input':'change',{bubbles:true}))};
 const ids=()=>[...document.querySelectorAll('[data-select]')].map(e=>Number(e.dataset.select));
 const check=(predicate)=>{const expected=jobs.filter(predicate).length;assert(filtered.length===expected,'Result count mismatch');assert(ids().every(id=>predicate(jobs[id])),'Unrelated job in results');assert(ids().length<=25,'Page exceeds 25 rows')};
 click('#clear');click('[data-tab="all"]');saved.clear();persist();render();
 const kind=i%10, variant=Math.floor(i/10);
 if(kind===0){const term=['Python','REACT','  SQL  ','python flask','Brewline'][variant%5];set('query',term);const words=term.trim().toLowerCase().split(/\s+/);check(j=>words.every(w=>[j.title,j.company,j.location,...j.skills].join(' ').toLowerCase().includes(w)));}
 if(kind===1){const loc=['Remote','Bengaluru','Mumbai','Hyderabad'][variant%4];set('location',loc);set('type',variant%2?'Full-time':'Internship');check(j=>j.location===loc&&j.type===(variant%2?'Full-time':'Internship'));}
 if(kind===2){set('query','no-such-vacancy-'+i);assert(ids().length===0,'Empty search leaked jobs');assert(!!document.querySelector('#recover'),'No empty recovery');click('#recover');assert(ids().length===25,'Recovery failed');}
 if(kind===3){const id=ids()[variant%25];click('[data-save="'+id+'"]');click('[data-tab="saved"]');assert(ids().length===1&&ids()[0]===id,'Saved role missing');click('[data-save="'+id+'"]');assert(ids().length===0,'Unsave failed');assert(document.activeElement!==document.body,'Focus lost on unsave');}
 if(kind===4){const first=ids();click('#next');assert(!ids().some(id=>first.includes(id)),'Duplicate across adjacent pages');assert(page===2,'Next page failed');click('#prev');assert(JSON.stringify(ids())===JSON.stringify(first),'Previous page unstable');}
 if(kind===5){set('sort','score');const scores=filtered.map(j=>j.score??-1);assert(scores.every((n,k)=>!k||scores[k-1]>=n),'Score order incorrect');page=Math.ceil(filtered.length/25);render();assert(visible.every(j=>j.score===null),'Unscored roles not at end');}
 if(kind===6){set('location','Remote');set('age','1');click('[data-tab="recommended"]');check(j=>j.recommended&&j.location==='Remote'&&j.days<=1);click('[data-tab="all"]');check(j=>j.location==='Remote'&&j.days<=1);}
 if(kind===7){set('location','Mumbai');set('type','Internship');click('[data-remove="location"]');assert(document.getElementById('type').value==='Internship','Removing one filter cleared another');check(j=>j.type==='Internship');}
 if(kind===8){const id=ids()[variant%25];click('[data-select="'+id+'"]');assert(selected===id,'Wrong detail');assert(document.getElementById('detail-title').textContent===jobs[id].title,'Wrong detail title');click('#back');assert(document.activeElement.dataset.select===String(id),'Return focus lost');assert(!document.getElementById('layout').classList.contains('show-detail'),'Back failed');}
 if(kind===9){set('query','<img src=x onerror=alert(1)>');assert(!document.querySelector('#chips img'),'Search HTML injection');assert(!document.querySelector('#list img'),'Empty state HTML injection');click('#clear');set('sort','new');assert(filtered.every((j,k)=>!k||filtered[k-1].days<=j.days),'Date order incorrect');}
 assert(document.documentElement.scrollWidth<=innerWidth+1,'Horizontal overflow');
 return {journey:i+1,kind,errors,renderMs:window.lastRenderMs};
}'''

def main():
    report={'synthetic_journeys':1000,'catalogue_size':2400,'simultaneous_users':False,'failures':[],'browser_checks':[]}
    started=time.monotonic()
    with sync_playwright() as p:
        browser=p.chromium.launch(channel='msedge',headless=True)
        try:
            context=browser.new_context(viewport={'width':1440,'height':900},reduced_motion='reduce')
            page=context.new_page()
            page_errors=[]
            page.on('pageerror',lambda error:page_errors.append(str(error)))
            page.goto(URL)
            times=[]
            for i in range(1000):
                if i%250==0:
                    width=[1440,768,390,320][i//250]
                    page.set_viewport_size({'width':width,'height':900})
                result=page.evaluate(JOURNEY,i)
                times.append(result['renderMs'])
                if result['errors']:report['failures'].append(result)
                if (i+1)%100==0:print(f'{i+1}/1000 journeys; failures={len(report["failures"])}',flush=True)
            for width in [1440,768,390,320]:
                page.set_viewport_size({'width':width,'height':900})
                page.goto(URL.split('#')[0])
                page.locator('[data-tab="all"]').click()
                page.locator('#query').fill('python flask')
                if width<=760:
                    page.locator('#filter-toggle').click()
                page.locator('#location').select_option('Remote')
                page.locator('[data-select]').first.click()
                if width<=760:
                    page.locator('#back').click()
                    assert page.locator('[data-select]').first.evaluate('(e)=>e===document.activeElement')
                page.locator('#theme').click()
                page.locator('#clear').click()
                page.locator('[data-tab="recommended"]').focus()
                page.keyboard.press('ArrowRight')
                assert page.locator('[data-tab="all"]').get_attribute('aria-selected')=='true'
                if width<=760:
                    page.locator('#filter-toggle').click()
                page.screenshot(path=str(OUT/f'jobs-{width}.png'))
                report['browser_checks'].append({'width':width,'pointer_keyboard':'passed'})
            page.locator('[data-save]').first.click()
            page.locator('#query').fill('Python')
            page.reload()
            assert page.locator('#query').input_value()=='Python'
            assert page.evaluate('saved.size')>0
            report['reload_persistence']='passed'
            report['page_errors']=page_errors
            report['render_ms']={'median':sorted(times)[500],'p95':sorted(times)[950],'maximum':max(times)}
            context.close()
        finally:
            browser.close()
    report['elapsed_seconds']=round(time.monotonic()-started,2)
    report['passed']=1000-len(report['failures'])
    (OUT/'report.json').write_text(json.dumps(report,indent=2),encoding='utf-8')
    print(json.dumps(report,indent=2))
    return 1 if report['failures'] or report['page_errors'] else 0

if __name__=='__main__':
    raise SystemExit(main())
