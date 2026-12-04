const base='/management/purchasing/juice-head-transition';
const $=id=>document.getElementById(id);
let view;
function message(text,error=false){$('message').textContent=text;$('message').className=error?'error':'';}
function cell(row,text){const td=document.createElement('td');td.textContent=text;row.append(td);return td;}
async function load(){
 const response=await fetch(base+'/data',{credentials:'same-origin'});
 const data=await response.json();if(!response.ok)throw Error(data.detail||'Snapshot unavailable');view=data;
 const c=view.configuration,state=c?.state||'NOT CAPTURED';$('state').textContent=state;
 $('summary').textContent=c?'Snapshot '+c.snapshot_at+'. Remaining Big value: $'+view.remaining_inventory_value+'. Accepted Big obligations unpaid: $'+view.unpaid_big_obligation+'.':'No snapshot has been captured.';
 $('rows').replaceChildren();
 for(const [vid,item] of Object.entries(c?.items||view.candidates)){
  const tr=document.createElement('tr');cell(tr,item.product+' / '+(item.sku||vid));
  cell(tr,item.opening_quantity??'Not captured');cell(tr,item.remaining_quantity??'Not captured');cell(tr,item.big_cost??'Unknown');
  const input=document.createElement('input');input.type='number';input.min='0';input.step='.0001';input.dataset.variation=vid;
  input.setAttribute('aria-label','Streamline accounting cost for '+item.product);input.value=view.candidates[vid]?.streamline_cost??'';
  input.disabled=['ACTIVE','COMPLETE'].includes(state);cell(tr,'').append(input);
  cell(tr,view.candidates[vid]?.offer?'Approved offer available':'Approved purchasing offer required');$('rows').append(tr);
 }
 $('card').replaceChildren();for(const a of view.card_accounts){const option=document.createElement('option');option.value=a.id;option.textContent=a.name;$('card').append(option);}
 for(const [id,enabled] of Object.entries({prepare:!c||state==='PENDING',approve:state==='PENDING',activate:state==='APPROVED',adjust:!!c&&state!=='PENDING'}))$(id).disabled=!view.configuration_enabled||!enabled;
}
async function command(action,fields){
 const csrf=document.cookie.split('; ').find(c=>c.startsWith('csrf_token='))?.split('=').slice(1).join('=');
 const response=await fetch(base+'/'+action,{method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json','X-CSRF-Token':decodeURIComponent(csrf||'')},body:JSON.stringify({version:view.configuration?.version||0,...fields})});
 const data=await response.json();if(!response.ok)throw Error(data.detail||'Snapshot action failed');await load();message('Saved. No payment recorded.');
}
function action(id,fn){$(id).addEventListener('click',()=>Promise.resolve().then(fn).catch(e=>message(e.message,true)));}
action('prepare',()=>command('prepare',{last_pre_switch_batch_id:Number($('batch').value)}));
action('approve',()=>command('approve',{baseline_token:view.configuration.baseline_token,inventory_verified:$('verified').checked,reason:$('reason').value}));
action('activate',()=>{const items={};for(const input of document.querySelectorAll('[data-variation]'))items[input.dataset.variation]={offer:view.candidates[input.dataset.variation]?.offer,streamline_cost:input.value};
 return command('activate',{baseline_token:view.configuration.baseline_token,items,card_account_id:Number($('card').value),reason:$('reason').value});});
action('adjust',()=>command('adjust_cost',{variation_id:$('adjustVariation').value,unit_cost:$('adjustCost').value,reason:$('reason').value}));
load().catch(e=>message(e.message,true));
