(()=>{
 const root=document.querySelector('#juice-snapshot');if(!root)return;
 const $=q=>root.querySelector('[data-snapshot-'+q+']');let view,key=crypto.randomUUID(),busy=false;
 function render(){
  const c=view.configuration,p=view.preview;$('state').textContent=c?c.state+' · Last accepted cutoff '+c.last_cutoff+' · Remaining Big snapshot value $'+view.remaining_inventory_value+' · Unpaid Big snapshot obligations $'+view.unpaid_big_obligation:'No snapshot captured.';
  $('history').replaceChildren();
  for(const run of view.accepted_runs||[]){
   const row=document.createElement('p');row.textContent=run.start+' → '+run.cutoff+' · '+run.eligible_units+' units · Big $'+run.totals.BIG+' · Card pool $'+run.totals.CREDIT_CARD_POOL+' ';
   for(const report of run.reports){const a=document.createElement('a');a.href='/v2/funding-accounts/'+report.account_id+'/reports/'+report.id;a.textContent='Report #'+report.id+' ';row.append(a);}$('history').append(row);
  }
  $('rows').replaceChildren();if(!p){$('accept').disabled=true;return;}
  const groups={};for(const r of p.rows){const g=groups[r.variation_id]??={name:r.product,sku:r.sku,sold:0,big:0,pool:0,payment:0};g.sold+=Number(r.quantity);if(r.category==='BIG'){g.big+=Number(r.quantity);g.payment+=Number(r.cogs);g.big_cost=r.unit_cost;}else g.pool+=Number(r.quantity);}
  for(const [vid,item] of Object.entries(c.items)){
   const g=groups[vid]||{name:item.product,sku:item.sku,sold:0,big:0,pool:0,payment:0},tr=document.createElement('tr');
   for(const val of [g.name+' / '+(g.sku||vid),g.sold,g.big,g.pool,p.remaining[vid],'$'+(g.big_cost||[...(c.cost_adjustments||[])].reverse().find(a=>a.variation_id===vid)?.unit_cost||item.big_cost),'$'+g.payment.toFixed(2)]){const td=document.createElement('td');td.textContent=val;tr.append(td);}$('rows').append(tr);
  }
  $('total').textContent='Preview '+p.start+' through '+p.cutoff+' (exclusive). '+p.eligible_units+' units · Big $'+p.totals.BIG+' · Card pool $'+p.totals.CREDIT_CARD_POOL;
  $('error').textContent=p.errors.join('; ');$('accept').disabled=busy||p.errors.length>0||p.cutoff===c.last_cutoff;
 }
 async function refresh(cutoff){
  const r=await fetch('/management/purchasing/payments/juice-snapshot'+(cutoff?'?cutoff='+encodeURIComponent(cutoff):''));const data=await r.json();if(!r.ok)throw Error(data.detail||'Snapshot unavailable');view=data;render();
 }
 $('preview').addEventListener('click',()=>{const value=$('cutoff').value;if(!value){$('error').textContent='Choose a sales cutoff in your local time.';return;}key=crypto.randomUUID();refresh(new Date(value).toISOString()).catch(e=>$('error').textContent=e.message);});
 $('accept').addEventListener('click',async()=>{
  if(busy||!view?.preview)return;busy=true;render();
  try{const p=view.preview,r=await fetch('/management/purchasing/payments/juice-snapshot/accept',{method:'POST',headers:{'Content-Type':'application/json','X-CSRF-Token':root.dataset.csrf},
   body:JSON.stringify({version:view.configuration.version,cutoff:p.cutoff,preview_token:p.token,request_key:key,reason:'Owner accepted Monday snapshot allocation'})});
   const result=await r.json();if(!r.ok||!result.saved)throw Error(result.detail||'Acceptance was not acknowledged. Retry with the same request identity.');
   location.reload();
  }catch(e){$('error').textContent=e.message;}finally{busy=false;$('accept').disabled=false;}
 });
 refresh().catch(e=>$('error').textContent=e.message);
})();
