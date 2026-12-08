import assert from 'node:assert/strict';
import {readFile,mkdir,writeFile} from 'node:fs/promises';
import {pathToFileURL} from 'node:url';
import {resolve} from 'node:path';
const {chromium}=await import(pathToFileURL(process.argv[2]).href);
const artifacts=resolve(process.argv[4]);
const root=resolve('app/purchasing_v4/emergency_static'),api='/api/purchasing-v4/emergency-stock';
const assets=JSON.parse(await readFile('app/purchasing_v4/worksheet_static/assets.json','utf8'));
const names=['Sample Mint','Sample Blueberry','Sample Watermelon','Sample Peach','Sample Tobacco','Sample Grape'];
let records=Array.from({length:1322},(_,i)=>{const emergency=i%5!==4,key='sample-'+i;const stores=[2,4,6,9].map((sid,n)=>({store_id:String(sid),name:['Andresen','HWY 99','Longview','SR 503'][n],required:true,qoh:n===0?1:27,movement:{14:14+n,28:28+n,42:42+n,56:56+n},daily:1,days:n===0&&emergency?1:27,pending_po:n===0?12:0,emergency:n===0&&emergency,critical:n===0&&emergency,status:n===0&&emergency?'Emergency':'Adequate',issues:[],observed_at:new Date().toISOString()}));return {key,variation_id:key,square_variation_id:key,product:names[i%names.length],variant:'Synthetic test variant '+String(i+1).padStart(4,'0'),sku:i===1||i===2?'DUPLICATE':'SKU'+String(i+1).padStart(5,'0'),vendor:i%2?'Sample Vendor B':'Sample Vendor A',vendor_id:i%2?'B':'A',barcodes:[String(i+1).padStart(6,'0')],qoh:82,movement:{14:61,28:117,42:174,56:230},daily:4,days:i===0?20.5:emergency?5:20.5,pending_po:12,status:emergency?'Emergency':'Adequate',issues:[],stores,emergency,active_emergency:emergency,critical:emergency,ignored:false,no_reorder:false,product_version:0,ignore_version:0,urgency_days:1};});


for(const r of records){
 r.effective_qoh=r.qoh;r.qoh_complete=true;r.action='Review replenishment at flagged stores';
 r.velocity_basis={label:'126-day sales',confidence:'observed',scope:'complete'};
 for(const store of r.stores){store.effective_qoh=store.qoh;store.action=store.emergency?'Review replenishment: less than 7 days':'Monitor stock';store.velocity_basis={label:'126-day sales',confidence:'observed'};}
}
records[1].issues=['LIMITED_SALES_HISTORY'];
records[1].velocity_basis={label:'5-day sales',confidence:'limited',scope:'complete'};
Object.assign(records[1].stores[1],{issues:records[1].issues,velocity_basis:{label:'5-day sales',confidence:'limited'}});
records[2].issues=['NEGATIVE_QOH'];records[2].qoh=53;records[2].effective_qoh=55;
Object.assign(records[2].stores[2],{issues:['NEGATIVE_QOH'],status:'Out of stock',qoh:-2,effective_qoh:0,days:0,emergency:true,critical:true,action:'Review replenishment: out of stock'});
records[3].issues=['STORE_CARRYING_SCOPE_UNKNOWN','UNCLASSIFIED_<img src=x onerror=alert(1)>'];records[3].days=null;records[3].daily=null;records[3].qoh=55;records[3].effective_qoh=55;
Object.assign(records[3].stores[3],{required:null,qoh:0,effective_qoh:0,issues:records[3].issues,status:'Confirm carrying status',action:'Confirm whether this store carries the product',days:null});

let preferences={version:0,value:{}},lastQuery,lastIgnore;
const browser=await chromium.launch({executablePath:process.argv[3],headless:true,timeout:15000,args:['--single-process','--in-process-gpu','--no-zygote','--disable-gpu','--disable-crash-reporter','--no-sandbox']});
try{
console.log('Confined headless browser launched');
const context=await browser.newContext({viewport:{width:1760,height:1000}});
const page=await context.newPage();const errors=[];page.on('pageerror',e=>errors.push(e.message));
await context.route('**/*',async route=>{const request=route.request(),url=new URL(request.url()),path=url.pathname;
if(path==='/purchasing-v4/emergency-stock'){return route.fulfill({contentType:'text/html',body:(await readFile(root+'/index.html','utf8')).replace('{{V4CSS}}',assets.css)});}
if(path.startsWith(api+'/assets/')){const name=path.split('/').pop();return route.fulfill({contentType:name.endsWith('.css')?'text/css':'text/javascript',body:await readFile(root+'/'+name,'utf8')});}
if(path.startsWith('/worksheet-assets/'))return route.fulfill({contentType:'text/css',body:await readFile('app/purchasing_v4/worksheet_static/'+assets.css,'utf8')});
let body;
if(path===api+'/preferences'){if(request.method()==='POST'){preferences={version:preferences.version+1,value:request.postDataJSON().value};}body=preferences;}
else if(path===api+'/status'){body={status:'SUCCEEDED',last_success:new Date().toISOString(),published_id:'synthetic-browser-fixture',error:null,evidence:{oldest_inventory:new Date().toISOString()}};}
else if(path===api+'/rows'){lastQuery=Object.fromEntries(url.searchParams);const q=url.searchParams;let filtered=records;const term=q.get('search')??'',exact=records.filter(r=>r.sku===term||r.barcodes.includes(term));if(term)filtered=exact.length?exact:filtered.filter(r=>(r.product+' '+r.variant).toLowerCase().includes(term.toLowerCase()));if(q.get('vendor'))filtered=filtered.filter(r=>r.vendor_id===q.get('vendor'));if(q.get('store_id'))filtered=filtered.filter(r=>r.stores.some(s=>s.store_id===q.get('store_id')&&(q.get('status')!=='active'||s.emergency)));if(q.get('status')==='active')filtered=filtered.filter(r=>r.emergency&&!r.ignored&&!r.no_reorder&&!r.stale);if(q.get('status')==='ignored')filtered=filtered.filter(r=>r.ignored);if(q.get('status')==='no_reorder')filtered=filtered.filter(r=>r.no_reorder);if(q.get('status')==='issues')filtered=[];const offset=Number(q.get('offset')??0);body={rows:filtered.slice(offset,offset+100).map(r=>({...r,active_emergency:r.emergency&&!r.ignored&&!r.no_reorder&&!r.stale,issues:r.stale?[...r.issues,'STALE_EVALUATION']:r.issues,status:r.no_reorder?'No Longer Ordered':r.ignored?'Ignored':r.stale?'Insufficient Data':r.status})),total:filtered.length,identifier_match:exact.length>0,ambiguous_identifier:exact.length>1,vendors:[{id:'A',name:'Sample Vendor A'},{id:'B',name:'Sample Vendor B'}],stores:[{id:2,name:'Andresen'},{id:4,name:'HWY 99'},{id:6,name:'Longview'},{id:9,name:'SR 503'}],can_change_purchasing:true};}
else if(path===api+'/ignore'){lastIgnore=request.postDataJSON();for(const item of lastIgnore.items){const r=records.find(r=>r.variation_id===item.variation_id);r.ignored=lastIgnore.mode!=='RESTORE';r.ignore_version++;r.expires_at=lastIgnore.expires_on?lastIgnore.expires_on+'T08:00:00Z':null;}body={changed:lastIgnore.items.length};}
else if(path===api+'/purchasing-status'){const command=request.postDataJSON();for(const item of command.items){const r=records.find(r=>r.variation_id===item.variation_id);r.no_reorder=command.no_reorder;r.product_version++;}body={saved:true};}
else throw Error('Unexpected browser network request: '+path);
return route.fulfill({contentType:'application/json',body:JSON.stringify(body)});});
const began=performance.now();await page.goto('http://127.0.0.1:55486/purchasing-v4/emergency-stock');
await page.locator('[data-select]').first().waitFor();const firstPaintMs=performance.now()-began;
assert.equal(await page.locator('#head th').count(),14);assert((await page.locator('#head .product').boundingBox()).width>=160);assert.equal(await page.locator('[data-select]').count(),100);
assert.match(await page.locator('#count').innerText(),/of 1058 products/);

const problem=page.locator('#rows > tr:has([data-select="sample-1"])');
assert.match(await problem.locator('.status-cell').innerText(),/Emergency at Andresen/);
assert.match(await problem.locator('.status-cell').innerText(),/HWY 99: limited sales history/);
assert.doesNotMatch(await problem.locator('.status-cell').innerText(),/Data issue/);
await problem.locator('.status-details').click();
assert.match(await page.locator('.detail').innerText(),/Missing days are excluded/);
assert.match(await page.locator('.detail').innerText(),/HWY 99/);
assert.doesNotMatch(await page.locator('.detail').innerText(),/INSUFFICIENT_CONFIRMED_AVAILABLE_DAYS/);
await mkdir(artifacts,{recursive:true});await page.screenshot({path:artifacts+'/coverage-details.png'});
await problem.locator('.status-details').click();
const negative=page.locator('#rows > tr:has([data-select="sample-2"])');
assert.match(await negative.locator('.status-cell').innerText(),/Longview: -2 units recorded/);
assert.equal(await negative.locator('td').nth(3).innerText(),'55');
await negative.locator('.status-details').click();
assert.match(await page.locator('.detail').innerText(),/Zero is used for effective stock/);
await negative.locator('.status-details').click();
const unknown=page.locator('#rows > tr:has([data-select="sample-3"])');
assert.match(await unknown.locator('.status-cell').innerText(),/SR 503: carrying status unverified/);
await unknown.locator('.status-details').click();
assert.equal(await page.locator('.detail img').count(),0);
assert.match(await page.locator('.detail').innerText(),/UNCLASSIFIED_<img/);
await unknown.locator('.status-details').click();

await page.locator('[data-expand]').first().click();assert.match(await page.locator('.detail').innerText(),/Andresen/);assert.match(await page.locator('.detail').innerText(),/20/);
assert.equal(await page.locator('#rows > tr').first().locator('td').nth(3).innerText(),'82');
await page.locator('[data-expand]').first().click();
await mkdir(artifacts,{recursive:true});
await page.screenshot({path:artifacts+'/desktop.png'});
await page.locator('#store').selectOption('2');await page.waitForFunction(()=>document.querySelector('#count').textContent.includes('1058'));assert.equal(await page.locator('#rows > tr').first().locator('td').nth(3).innerText(),'82');
await page.locator('#search').fill('DUPLICATE');await page.waitForFunction(()=>document.querySelector('#match').textContent.includes('multiple'));assert.equal(await page.locator('[data-select]').count(),2);
await page.locator('#vendor').selectOption('A');await page.waitForFunction(()=>document.querySelector('#count').textContent.includes('of 1 products'));assert.equal(await page.locator('[data-select]').count(),1);
await page.locator('#search').fill('');await page.locator('#vendor').selectOption('');await page.locator('#store').selectOption('');await page.waitForFunction(()=>document.querySelectorAll('[data-select]').length===100);
await page.locator('[data-select]').first().check();await page.locator('[data-bulk="TEMPORARY"]').click();assert.equal(await page.locator('#expiry').getAttribute('required'),'');await page.locator('#expiry').fill('2099-01-01');await page.locator('#confirm').click();await page.waitForFunction(()=>!document.querySelector('#action').open);assert.equal(lastIgnore.expires_on,'2099-01-01');assert.equal(lastIgnore.items.length,1);
await page.locator('#status').selectOption('ignored');await page.waitForFunction(()=>document.querySelectorAll('[data-select]').length===1);await page.locator('[data-select]').first().check();await page.locator('[data-bulk="RESTORE"]').click();await page.locator('#confirm').click();await page.waitForFunction(()=>!document.querySelector('#action').open);assert.equal(lastIgnore.mode,'RESTORE');
await page.locator('#status').selectOption('active');await page.waitForFunction(()=>document.querySelectorAll('[data-select]').length===100);
await page.locator('#select-all').check();assert.match(await page.locator('#selected').innerText(),/^100 selected/);
await page.locator('#next').click();await page.waitForFunction(()=>document.querySelector('#count').textContent.startsWith('101'));await page.locator('[data-select]').first().click();assert.match(await page.locator('#error').innerText(),/at most 100/);
await page.locator('[data-sort="qoh"]').click();await page.waitForTimeout(150);assert.equal(lastQuery.sort,'qoh');
await page.setViewportSize({width:390,height:844});await page.waitForTimeout(100);assert(await page.evaluate(()=>document.documentElement.scrollWidth<=window.innerWidth+1));
await page.screenshot({path:artifacts+'/mobile.png'});

records[0].stale=true;await page.locator('#status').selectOption('all');
await page.waitForFunction(()=>document.querySelector('[data-select="sample-0"]')?.closest('tr').querySelector('.status-cell').textContent.includes('Saved check is stale'));
const staleRow=page.locator('#rows > tr:has([data-select="sample-0"])');
assert.doesNotMatch(await staleRow.locator('.status-cell').innerText(),/Emergency at/);
assert.match(await staleRow.locator('.status-cell').innerText(),/saved check is stale/);

assert.deepEqual(errors,[]);
await writeFile(artifacts+'/browser.json',JSON.stringify({synthetic:true,catalogProducts:1322,renderedRows:100,firstPaintMs:Math.round(firstPaintMs),checks:['observed-sales basis and limited history','negative stock clamped with raw count and action','unknown carrying scope','unknown-code HTML escaping','stale check never shown as a current emergency','14 columns','bounded rows','company totals preserved under store filter','exact ambiguous identifier','intersecting filters','temporary expiry','bulk restoration','100-product cap','sorting','mobile overflow'],pageErrors:errors},null,2));
console.log(JSON.stringify({browser:'PASS',firstPaintMs:Math.round(firstPaintMs),catalogProducts:1322,renderedRows:100,pageErrors:errors}));
await context.close();
}finally{await browser.close();}
