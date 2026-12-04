
const test=require('node:test'),assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path'),vm=require('node:vm');
class Element{
 constructor(){this.children=new Map();this.listeners={};this.dataset={};this.value='';this.textContent='';this.hidden=false;this.disabled=false;this.checked=false;this.open=false;this.validity={valid:true};this.parentElement={lastChild:{textContent:''}};}
 querySelector(k){if(!this.children.has(k))this.children.set(k,new Element());return this.children.get(k);}
 querySelectorAll(){return [];}
 addEventListener(k,fn){this.listeners[k]=fn;}
 replaceChildren(){} append(){}
}
function setup({pending=null,historical=false,unknownLegacy=false}={}){
 const root=new Element();root.dataset={owner:'1',csrf:'csrf'};
 const rows=['big','streamline','card1','card2'].map((role,i)=>({role,label:role,name:role,account_id:[11,12,10,20][i],recommended:['0.00','0.00','10.00','20.00'][i],verified_amount:'0.00',unavailable:null,status:'valid',retired:role==='streamline',explanation:'Reviewed',issue_count:0,unresolved_cogs:'0.00',balance:'1000.00'}));
 const rec={monday:'2026-12-07',token:'current',rows,streamline_retired:true,legacy_streamline_cogs:'0.00',gross_card_pool:'30.00',card_balances:{card1:'1000',card2:'2000'},facts:[],issues:[],excluded:[],historical_limitations:[],detected_sale_units:'1',merchandise_sale_units:'1'};
 const data={recommendation:rec,latest:null,payables:{big:{value:'0',credits:'0'},streamline:{value:'0',credits:'0'}},inventory_values:{},card_exposures:{card1:{balance:'1000'},card2:{balance:'2000'}}};
 if(historical){const frozen=JSON.parse(JSON.stringify(rec));frozen.rows.forEach(r=>{delete r.retired;});delete frozen.streamline_retired;data.latest={id:9,request_key:'old',recommendations:frozen,entries:frozen.rows.map(r=>({role:r.role,actual:'0.00'}))};}
 if(unknownLegacy)data.payables.streamline.value=null;
 const bootstrap={textContent:JSON.stringify(data)},document={querySelector:k=>k==='#monday-payments'?root:bootstrap,createElement:()=>new Element(),createTextNode:s=>({textContent:s})};
 const stash=new Map(pending?[['erupted-monday:1:2026-12-07',JSON.stringify(pending)]]:[]);
 const calls=[],location={href:''};
 const context={document,Intl,Number,Error,JSON,Date,crypto:{randomUUID:()=> 'stable-request'},location,
 localStorage:{getItem:k=>stash.get(k)||null,setItem:(k,v)=>stash.set(k,v),removeItem:k=>stash.delete(k)},
 fetch:async(url,options)=>{calls.push({url,payload:JSON.parse(options.body)});return {ok:true,json:async()=>({saved:true,request_key:'stable-request',monday:rec.monday,batch_id:100})};}};
 vm.runInNewContext(fs.readFileSync(path.resolve(__dirname,'../app/static/v2/monday-payments.js'),'utf8'),context);
 return {root,calls,rec,location,stash};
}
test('Retired Streamline is hidden and three visible payments can be saved',async()=>{
 const ui=setup(),row=ui.root.querySelector('[data-role="streamline"]');
 assert.equal(row.hidden,true);
 assert.equal(ui.root.querySelector('[name="streamline"]').value,'0.00');
 assert.equal(ui.root.querySelector('[name="streamline"]').disabled,true);
 assert.equal(ui.root.querySelector('[data-save]').disabled,false);
 await ui.root.querySelector('[data-save]').listeners.click();
 assert.equal(ui.calls.length,1);assert.equal(ui.calls[0].payload.amounts.streamline,'0.00');
 assert.equal(ui.calls[0].payload.amounts.big,'0.00');
 assert.equal(ui.calls[0].payload.amounts.card1,'10.00');
 assert.match(ui.location.href,/monday=2026-12-07/);
});
test('An old unsent Streamline amount is retained and requires explicit clearing',async()=>{
 const pending={amounts:{big:'0',streamline:'15.00',card1:'10',card2:'20'},key:'stable-request',correcting:null,token:'current',accounts:['big','streamline','card1','card2'].map((role,i)=>({role,account_id:[11,12,10,20][i],name:role}))};
 const ui=setup({pending});
 assert.equal(ui.root.querySelector('[data-role="streamline"]').hidden,false);
 assert.equal(ui.root.querySelector('[name="streamline"]').value,'15.00');
 await ui.root.querySelector('[data-save]').listeners.click();
 assert.equal(ui.calls.length,0);
 assert.match(ui.root.querySelector('[data-error]').textContent,/Clear its unsent actual amount/);
 assert.equal(ui.root.querySelector('[name="streamline"]').value,'15.00');
 ui.root.querySelector('[name="streamline"]').value='0.00';
 await ui.root.querySelector('[data-save]').listeners.click();
 assert.equal(ui.calls.length,1);
 assert.equal(ui.calls[0].payload.amounts.streamline,'0.00');
});
test('An earlier four-account batch remains visible and frozen',()=>{
 const ui=setup({historical:true});
 assert.equal(ui.root.querySelector('[data-role="streamline"]').hidden,false);
 assert.equal(ui.root.querySelector('[data-save]').disabled,true);
 assert.match(ui.root.querySelector('[data-state]').textContent,/Recommendations frozen/);
});

test('Unknown historical Streamline debt stays visible rather than becoming zero',()=>{
 const ui=setup({unknownLegacy:true});
 const row=ui.root.querySelector('[data-role="streamline"]');
 assert.equal(row.hidden,false);
 assert.equal(row.querySelector('[data-balance]').textContent,'Incomplete');
 assert.equal(ui.root.querySelector('[data-save]').disabled,false);
 assert.equal(ui.root.querySelector('[name="streamline"]').value,'0.00');
});

test('A retired blank draft field becomes the zero audit entry and does not block active payments',async()=>{
 const pending={amounts:{big:'0',streamline:'',card1:'10',card2:'20'},key:'stable-request',correcting:null,token:'current',accounts:['big','streamline','card1','card2'].map((role,i)=>({role,account_id:[11,12,10,20][i],name:role}))};
 const ui=setup({pending});
 assert.equal(ui.root.querySelector('[name="streamline"]').value,'0.00');
 assert.equal(ui.root.querySelector('[data-role="streamline"]').hidden,true);
 await ui.root.querySelector('[data-save]').listeners.click();
 assert.equal(ui.calls.length,1);
 assert.equal(ui.calls[0].payload.amounts.streamline,'0.00');
});
