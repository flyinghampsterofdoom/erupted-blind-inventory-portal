const test=require('node:test'),assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path'),vm=require('node:vm');
let root=path.resolve(__dirname,'..');
if(!fs.existsSync(path.join(root,'app/static/v2/juice-head-transition.js')))root=path.resolve(root,'../persistent/current-source');
class Element{
 constructor(){this.children=[];this.listeners={};this.dataset={};this.value='';this.checked=false;this.disabled=false;this.textContent='';}
 append(c){this.children.push(c)} replaceChildren(){this.children=[]}
 setAttribute(k,v){this[k]=v} addEventListener(k,fn){this.listeners[k]=fn}
}
const tick=()=>new Promise(r=>setImmediate(r));
const item={product:'Juice Head X',sku:'X',opening_quantity:'25',remaining_quantity:'15',big_cost:'5',
 streamline_cost:'3.80',offer:{variation_id:'internal',supplier_id:'stream',payload:{expected_unit_cost:'3.80'}}};
test('Owner snapshot preparation requires the accepted week and sends CSRF without a payment',async()=>{
 const els=new Map(),el=k=>{if(!els.has(k))els.set(k,new Element());return els.get(k)},calls=[];
 const state={configuration:null,candidates:{X:item},configuration_enabled:true,card_accounts:[{id:10,name:'Card'}]};
 const document={getElementById:el,createElement:()=>new Element(),cookie:'csrf_token=csrf',
  querySelectorAll:()=>el('rows').children.flatMap(r=>r.children).flatMap(c=>c.children).filter(c=>c.dataset.variation)};
 const fetch=async(url,opts={})=>{if(opts.method){calls.push({url,opts,payload:JSON.parse(opts.body)});return {ok:false,json:async()=>({detail:'Review accepted week'})}}return {ok:true,json:async()=>state}};
 vm.runInNewContext(fs.readFileSync(path.join(root,'app/static/v2/juice-head-transition.js'),'utf8'),{document,fetch,Error});await tick();
 el('batch').value='9';await el('prepare').listeners.click();
 assert.equal(calls[0].payload.last_pre_switch_batch_id,9);assert.equal(calls[0].opts.headers['X-CSRF-Token'],'csrf');
 assert.equal(el('activate').disabled,true);assert.match(el('message').textContent,/Review accepted week/);
 assert.ok(!calls.some(c=>c.url.endsWith('/payments')));
});
async function panel(errors=[]){
 const els=new Map(),el=k=>{if(!els.has(k))els.set(k,new Element());return els.get(k)},host=new Element();host.dataset.csrf='csrf';
 host.querySelector=selector=>el(selector.match(/data-snapshot-([^\]]+)/)[1]);
 const p={token:'token',start:'2026-10-11T00:00:00Z',cutoff:'2026-10-18T00:00:00Z',errors,eligible_units:'19',
  remaining:{X:'15',Y:'8',Z:'0'},totals:{BIG:'92.00',CREDIT_CARD_POOL:'3.80'},
  rows:[{variation_id:'X',product:'X',sku:'X',category:'BIG',quantity:'10',cogs:'50',unit_cost:'5'},
    {variation_id:'Y',product:'Y',sku:'Y',category:'BIG',quantity:'5',cogs:'30',unit_cost:'6'},
    {variation_id:'Z',product:'Z',sku:'Z',category:'BIG',quantity:'3',cogs:'12',unit_cost:'4'},
    {variation_id:'Z',product:'Z',sku:'Z',category:'CREDIT_CARD_POOL',quantity:'1',cogs:'3.80'}]};
 const state={configuration:{id:'snap',version:4,state:'ACTIVE',last_cutoff:p.start,items:{X:item,Y:{...item,product:'Y',sku:'Y'},Z:{...item,product:'Z',sku:'Z'}}},preview:p,unpaid_big_obligation:'0.00'};
 const calls=[];let reloads=0;
 vm.runInNewContext(fs.readFileSync(path.join(root,'app/static/v2/juice-head-snapshot.js'),'utf8'),{
  document:{querySelector:()=>host,createElement:()=>new Element()},crypto:{randomUUID:()=> 'stable-id'},
  fetch:async(url,opts={})=>{if(opts.method){calls.push({url,opts,payload:JSON.parse(opts.body)});return {ok:true,json:async()=>({saved:true})}}return {ok:true,json:async()=>state}},
  location:{reload:()=>reloads++},Date,Error,Number});
 await tick();return {el,calls,reloads:()=>reloads};
}
test('Monday panel displays XYZ partition and accepts allocation separately from payment',async()=>{
 const ui=await panel();
 assert.deepEqual(ui.el('rows').children.map(r=>r.children.slice(1,4).map(c=>c.textContent)),[[10,10,0],[5,5,0],[4,3,1]]);
 assert.deepEqual(ui.el('rows').children.map(r=>r.children.at(-2).textContent),['$5','$6','$4']);
 assert.match(ui.el('total').textContent,/Big \$92.00/);
 await ui.el('accept').listeners.click();
 assert.equal(ui.calls[0].payload.preview_token,'token');
 assert.equal(ui.calls[0].payload.request_key,'stable-id');
 assert.equal(ui.calls[0].opts.headers['X-CSRF-Token'],'csrf');
 assert.equal(ui.calls[0].url,'/management/purchasing/payments/juice-snapshot/accept');
 assert.equal(ui.reloads(),1);
});
test('Manual review blocker disables snapshot acceptance',async()=>{
 const ui=await panel(['Late Square sale requires manual review']);
 assert.equal(ui.el('accept').disabled,true);assert.match(ui.el('error').textContent,/manual review/);
});
