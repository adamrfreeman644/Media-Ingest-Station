import fs from 'node:fs';
import vm from 'node:vm';
import assert from 'node:assert/strict';
import {webcrypto} from 'node:crypto';
const html=fs.readFileSync(new URL('./scan_wizard.html',import.meta.url),'utf8');
const body=html.match(/<script>\s*([\s\S]*?)<\/script>/)[1];
const E=new Map(),log=[];let events={},posted=null,job='ripping',onTimer,failFirst=true;let status='empty';
class El{
 constructor(id){this.id=id;this.value='';this.children=[];this.handlers={};this.dataset={};this.hidden=false;this.textContent='';this.disabled=false;this.attrs={};this.head={setAttribute(){},focus(){}}}
 append(...n){this.children.push(...n)}
 replaceChildren(...n){this.children=n}
 get lastElementChild(){return this.children.at(-1)}
 setAttribute(k,v){this.attrs[k]=v}
 querySelector(){return this.head}
 addEventListener(k,v){this.handlers[k]=v}
 focus(){}
 blur(){}
 getAttribute(k){return this.attrs[k]}
 reportValidity(){return true}
}
for(const m of html.matchAll(/ id=([\w-]+)/g))E.set(m[1],new El(m[1]));
const get=id=>E.get(id);
get('type').value='movie';get('disc').value=get('count').value='1';
const document={getElementById:get,createElement:id=>new El(id),hidden:false};
const location={search:'?embedded=1&drive=A',origin:'http://test',assign:x=>{posted=x}};
const window={parent:{postMessage:(x,o)=>{posted={x,o}}},confirm:()=>true,scrollTo(){}};
let actions=0;
async function fetch(url,opts){
 log.push([url,opts]);
 let body,code=200;
 if(url.startsWith('/api/barcode/'))body=[{title:'Test & Film',year:2004,media_type:'movie',source:'Test'}];
 else if(url==='/api/rip-node/status')body={storage:{ok:true},drives:[{label:'A',state:status}]};
 else if(url.endsWith('/eject')){actions++;body={ok:true}}
 else if(url==='/api/wizard/rip'){if(failFirst){failFirst=false;throw Error('Network mistake')}body={job_id:'j-1'};}
 else if(url==='/api/wizard/jobs/j-1')body={state:job,progress:job==='added'?100:20};
 else throw Error(url);
 return {ok:code===200,status:code,json:async()=>body};
}
const URLMock={createObjectURL:()=> 'blob:demo',revokeObjectURL(){}};
vm.runInNewContext(body,{window,document,location,URLSearchParams,URL:URLMock,fetch,crypto:{getRandomValues:b=>webcrypto.getRandomValues(b)},AbortController,setTimeout,clearTimeout,setInterval:fn=>{onTimer=fn}});
const flush=()=>new Promise(r=>setImmediate(r));
const click=async id=>{get(id).handlers.click({});await flush()};
const noFinal=()=>assert.equal(log.filter(([u])=>u==='/api/photos'||u==='/api/wizard/rip').length,0);
assert.equal(get('p0').hidden,false);
assert.equal(get('barcode').getAttribute('inputmode'),'none');
await click('keypad');assert.equal(get('barcode').getAttribute('inputmode'),'numeric');
await click('keypad');assert.equal(get('barcode').getAttribute('inputmode'),'none');
get('barcode').value='123';await click('clear-barcode');assert.equal(get('barcode').value,'');
await click('manual');assert.equal(get('p1').hidden,false);
await click('back');assert.equal(get('p0').hidden,false);
get('barcode').value='123456789012';
await get('barcode').handlers.keydown({key:'Enter',preventDefault(){}});
assert.equal(get('candidates').children.length,1);
get('candidates').children[0].handlers.click();
assert.equal(get('p1').hidden,false);
assert.equal(get('next').disabled,false);
assert.equal(get('front'),undefined);assert.equal(get('back-photo'),undefined);
assert.equal(get('title').value,'Test & Film');
assert.equal(get('year').value,2004);
assert.match(get('google').href,/Test%20%26%20Film/);
await click('next');assert.equal(get('p2').hidden,false);
await click('next');assert.equal(get('p3').hidden,false);
assert.equal(get('next').disabled,true);
assert.equal(get('trays').children[0].attrs['aria-pressed'],'true');
await click('eject');assert.equal(actions,1);noFinal();
status='disc-ready';await click('rescan');
assert.equal(get('next').disabled,false);
await click('next');assert.equal(get('p4').hidden,false);noFinal();
assert.equal(get('next').textContent,'RIP');
await click('next');assert.equal(get('next').textContent,'Check / retry RIP');assert.equal(get('back').disabled,true);
let starts=log.filter(([u])=>u==='/api/wizard/rip');assert.equal(starts.length,1);
const request=JSON.parse(starts[0][1].body);assert.equal(request.drive,'A');assert.equal(request.release.title,'Test & Film');assert.equal(request.release.first_disc,1);assert.match(request.request_id,/^[a-f\d]{8}-[a-f\d]{4}-4/);
await click('next');starts=log.filter(([u])=>u==='/api/wizard/rip');assert.equal(starts[0][1].body,starts[1][1].body);
assert.equal(log.filter(([u])=>u==='/api/photos').length,0);assert.equal('photos' in request.release,false);
assert.equal(get('p5').hidden,false);assert.equal(get('job-title').textContent,'Ripping');assert.equal(get('job-progress').value,20);
job='added';onTimer();await flush();assert.equal(get('job-title').textContent,'Rip finished');
await click('close');assert.equal(posted.o,'http://test');assert.equal(posted.x.type,'wyse-wizard-close');
console.log('PASS: scanner-first input and opt-in keypad, manual or barcode entry, no photo upload, drive readiness gating, explicit RIP, retry idempotence, progress and close');
