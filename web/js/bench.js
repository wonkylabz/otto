"use strict";
/* Admin -> Model benchmark. The report is `bench_report.build`'s dict, drawn here and nowhere else
   derived: nothing in this file recomputes a rate, a verdict or a delta. Rendered into
   renderAdmin's template, so these are only called at render time, never at load. */
const BENCH_COLORS=["--accent","--stg-plan","--stg-review","--stg-qa","--stg-router","--stg-pr"];
const BENCH_AREAS={route:"Routing",intent:"Write intent",judge:"Judge stability",verify:"Verify judge",
  followup:"Follow-ups",rules:"Rules lookup",no:"Silent replies",frontman:"Slack frontman",fastlane:"Fast lane",
  planner:"Planning",slack:"Slack",critic:"Plan critic",qa:"QA",memory:"Memory",handoff:"Handoff"};
let BENCH_STOP=null, BENCH_STATE={models:[],runs:[],status:null,incumbent:"",cand:"",base:null,n:"1"};

const benchShort=l=>String(l).replace(/^.*\//,"").replace(/^claude-/,"");
const benchArea=a=>BENCH_AREAS[a]||a;
const benchPct=x=>Math.round(x*100)+"%";
const benchMoney=c=>c===0 ? "free" : "$"+(+c.toPrecision(2));
// A self-hosted model that was busy but has no node price has an UNKNOWN cost, not a zero one.
const benchUnpriced=m=>m.node_ms>0 && !m.usd_per_hour && !m.api_usd;
const benchCost=m=>benchUnpriced(m) ? "no price" : benchMoney(m.cost_usd);
function benchCostTip(m){
  const parts=[];
  if(m.api_usd) parts.push("$"+(+m.api_usd.toPrecision(2))+" API");
  if(m.usd_per_hour) parts.push("$"+(+m.node_usd.toPrecision(2))+" node ("+(m.node_ms/60000).toFixed(1)+" min at $"+m.usd_per_hour+"/h)");
  if(!parts.length) parts.push(benchUnpriced(m)?"node was busy "+(m.node_ms/60000).toFixed(1)+" min but no node price is set":"no API spend");
  if(m.fallback_usd) parts.push("not counted: $"+(+m.fallback_usd.toPrecision(2))+" Claude spent answering for it");
  return parts.join(" + ");
}
const benchSecs=ms=>(ms/1000).toFixed(1)+"s";

function benchSection(){
  return `    <div class="asection coll collapsed" data-sect="bench"><h3><span class="secttoggle" title="collapse / expand">
        <span class="gcaret">&#9662;</span>Model benchmark<span class="sectcount" id="bench-count"></span></span>
        <span class="runspin" id="bench-hspin"></span></h3>
      <div class="asection-body">
      <p class="sub" style="margin:0 0 8px">Replays Otto's own incidents (routing, write-intent, judge, clarify&hellip;) on a model and scores it against the one you run today.</p>
      <div id="bench-pick"></div>
      <div id="bench-report"></div>
      </div>
    </div>`;
}

function wireBench(el){
  if(BENCH_STOP){ BENCH_STOP(); BENCH_STOP=null; }
  loadBench();
}

// run_id -> {id, at, labels[]} from the per-(run, model) summaries the server lists
function benchRuns(){
  const m=new Map();
  (BENCH_STATE.runs||[]).forEach(r=>{
    const x=m.get(r.run_id)||{id:r.run_id, at:r.at, labels:[]}; x.labels.push(r.label); m.set(r.run_id,x); });
  return [...m.values()];
}
function benchLastCost(label){
  const rs=(BENCH_STATE.runs||[]).filter(r=>r.label===label).sort((a,b)=>String(b.at).localeCompare(String(a.at)));
  return rs.length ? rs[0].cost_usd : null;
}

async function loadBench(runId){
  const pick=document.getElementById("bench-pick"); if(!pick) return;
  let d; try { d=await getJSON("/api/bench"); }
  catch(e){ pick.innerHTML=`<span class="err">${esc(e.message)}</span>`; return; }
  const S=BENCH_STATE;
  Object.assign(S,{models:d.models, runs:d.runs, status:d.status, incumbent:d.incumbent, prices:d.prices||{}});
  const labels=d.models.map(m=>m.label);
  if(!labels.includes(S.cand)) S.cand=(labels.find(l=>l!==d.incumbent)||labels[0]||"");
  if(S.base===null || (S.base && !labels.includes(S.base))) S.base=d.incumbent;
  document.getElementById("bench-count").textContent=(d.runs||[]).length ? benchRuns().length+" runs" : "";
  drawBenchPick();
  drawBenchProgress();
  const running=d.status && d.status.state==="running";
  if(running && !BENCH_STOP) BENCH_STOP=poll(benchTick, 3000);
  const all=benchRuns();
  // While a run is going its own results are still empty: keep showing the last finished comparison.
  const done=all.filter(r=>!(running && r.id===d.status.run_id));
  const want=runId || ((done.find(r=>r.labels.length>1)||done[0])||{}).id || "";
  await loadBenchReport(want);
}

async function benchTick(){
  const box=document.getElementById("bench-progress");
  if(!box || !box.isConnected){ if(BENCH_STOP){ BENCH_STOP(); BENCH_STOP=null; } return POLL_SKIP; }
  let d; try { d=await getJSON("/api/bench"); } catch(e){ return false; }
  BENCH_STATE.status=d.status; BENCH_STATE.runs=d.runs;
  drawBenchProgress();
  if(!d.status || d.status.state!=="running"){
    if(BENCH_STOP){ BENCH_STOP(); BENCH_STOP=null; }
    await loadBench(d.status&&d.status.run_id);
  }
}

// ---- the Run block: three dropdowns and the button that uses them, side by side
function benchOpt(m, sel){
  return `<option value="${esc(m.label)}" ${sel?"selected":""}>${esc(benchShort(m.label))}${m.label===BENCH_STATE.incumbent?" (current)":""}${m.local?" · local":""}</option>`;
}
function drawBenchPick(){
  const el=document.getElementById("bench-pick"); if(!el) return;
  const S=BENCH_STATE, busy=S.status&&S.status.state==="running";
  const dis=busy?"disabled":"";
  el.innerHTML=subsect("benchrun","Run",S.models.length+" models",`<div class="brunbox">
    <div class="brun">
      <label class="bfield"><span>Model to test</span><select id="bench-cand" ${dis}>${S.models.map(m=>benchOpt(m,m.label===S.cand)).join("")}</select></label>
      <label class="bfield"><span>Compare against</span><select id="bench-base" ${dis}><option value="" ${S.base===""?"selected":""}>nothing, just score it</option>${S.models.filter(m=>m.label!==S.cand).map(m=>benchOpt(m,m.label===S.base)).join("")}</select></label>
      <label class="bfield narrow"><span>Repeat each case</span><select id="bench-n" ${dis}>${["1","2","3"].map(n=>`<option ${S.n===n?"selected":""}>${n}</option>`).join("")}</select></label>
      <button class="btn approve brungo" id="bench-go" ${dis}>${busy?'<span class="spin"></span>Benchmarking&hellip;':"Run benchmark"}</button>
    </div>
    <div id="bench-prices"></div>
    <p class="bnote bhint" id="bench-est"></p>
    <div id="bench-progress"></div></div>`);
  const sel=id=>el.querySelector(id);
  sel("#bench-cand").addEventListener("change",e=>{ S.cand=e.target.value; if(S.base===S.cand) S.base=""; drawBenchPick(); drawBenchProgress(); });
  sel("#bench-base").addEventListener("change",e=>{ S.base=e.target.value; drawBenchPick(); drawBenchProgress(); });
  sel("#bench-n").addEventListener("change",e=>{ S.n=e.target.value; });
  sel("#bench-go").addEventListener("click", startBench);
  wireSections(el);
  drawBenchHint();
}

function benchPicked(){
  const S=BENCH_STATE;
  return [S.cand, ...(S.base&&S.base!==S.cand?[S.base]:[])].filter(Boolean);
}
function drawBenchHint(){
  const el=document.getElementById("bench-est"); if(!el) return;
  const S=BENCH_STATE;
  const picked=benchPicked().map(l=>S.models.find(m=>m.label===l)).filter(Boolean);
  const paid=picked.filter(m=>!m.local), local=picked.filter(m=>m.local);
  const known=paid.map(m=>benchLastCost(m.label));
  const lines=[];
  if(paid.length) lines.push(known.every(c=>c!==null)
    ? "Claude cost about $"+(known.reduce((a,b)=>a+b,0)*(parseInt(S.n,10)||1)).toFixed(2)+", from each model's last run."
    : "Claude models spend real tokens; the cost shows here once each has run once. About 60 cases per model.");
  el.textContent=lines.join(" ");
  const box=document.getElementById("bench-prices"); if(!box) return;
  box.innerHTML=local.map(m=>`<label class="bprice"><span class="bnote">${esc(benchShort(m.label))} node price</span>
      <span class="bpin">$<input type="number" min="0" step="0.01" data-price="${esc(m.label)}" value="${S.prices&&S.prices[m.label]||""}" placeholder="0.00"> per hour</span></label>`).join("")
    +(local.length?`<p class="bnote">Local models have no per-call price, so a run is priced from the time the node was busy at what it costs per hour. Leave it empty and the cost shows as unknown.</p>`:"");
  box.querySelectorAll("[data-price]").forEach(i=>i.addEventListener("change", async ()=>{
    const v=parseFloat(i.value||"0");
    if(!(await postOr("/api/bench/price",{model:i.dataset.price, usd_per_hour:v}, "saving the node price"))) return;
    S.prices=S.prices||{}; if(v>0) S.prices[i.dataset.price]=v; else delete S.prices[i.dataset.price];
    if(S.run) loadBenchReport(S.run, S.vs);
  }));
}

async function startBench(){
  const S=BENCH_STATE, models=benchPicked();
  if(!models.length) return;
  const n=parseInt(S.n||"1",10);
  const paid=models.filter(l=>(S.models.find(m=>m.label===l)||{}).local===false);
  const ok=await askConfirm(`Benchmark ${models.map(benchShort).join(" and ")} on about 60 cases each`
    +(paid.length?`. ${paid.map(benchShort).join(" and ")} will spend real tokens.`:". No token cost.")
    +" It runs in the background; you can leave this page.");
  if(!ok) return;
  let res; try { res=await postJSON("/api/bench/run",{models, repeats:n}); }
  catch(e){ toast("benchmark failed to start: "+e.message); return; }
  await loadBench(res.run);
}

function drawBenchProgress(){
  const el=document.getElementById("bench-progress"), hs=document.getElementById("bench-hspin");
  const s=BENCH_STATE.status, running=s&&s.state==="running";
  if(hs) hs.innerHTML=running?`<span class="spin"></span>running ${s.done}/${s.total}`:"";
  if(!el) return;
  if(running){
    const pct=s.total?Math.round(100*s.done/s.total):0;
    el.innerHTML=`<div class="bprog"><span class="runspin"><span class="spin"></span>Benchmarking <b>${esc(benchShort(s.label||""))}</b> &middot; ${s.done} of ${s.total} cases</span>
      <i class="bmeter wide"><b style="width:${pct}%;background:var(--accent)"></b></i></div>`;
  } else if(s&&(s.state==="failed"||s.state==="died")){
    el.innerHTML=`<div class="hwarns"><span class="hwarn bad">last run ${esc(s.state)}${s.error?": "+esc(s.error):""} &middot; partial results kept</span></div>`;
  } else el.innerHTML="";
}

// ---- results
async function loadBenchReport(runId, vs){
  const out=document.getElementById("bench-report"); if(!out) return;
  if(!runId){ out.innerHTML=subsect("benchres","Results",0,`<p class="bnote">No runs yet. Pick a model above and press Run benchmark.</p>`); wireSections(out); return; }
  let r; try { r=await getJSON("/api/bench/report?run="+encodeURIComponent(runId)+(vs?"&vs="+encodeURIComponent(vs):"")); }
  catch(e){ out.innerHTML=`<p class="err">${esc(e.message)}</p>`; return; }
  BENCH_STATE.run=runId; BENCH_STATE.vs=vs;
  const runs=benchRuns();
  const runOpts=runs.map(x=>`<option value="${esc(x.id)}" ${x.id===runId?"selected":""}>${esc(shortWhen(x.at))} &middot; ${esc(x.labels.map(benchShort).join(" + "))}</option>`).join("");
  const vsOpts=r.models.length>1?`<label class="bnote">Baseline <select id="bench-vs">${r.models.map(m=>`<option value="${esc(m.label)}" ${m.label===r.base?"selected":""}>${esc(benchShort(m.label))}</option>`).join("")}</select></label>`:"";
  const busy=BENCH_STATE.status&&BENCH_STATE.status.state==="running";
  out.innerHTML=subsect("benchres","Results",r.models.length,
    `<div class="hhead"><label class="bnote">Run <select id="bench-runsel">${runOpts}</select></label>${vsOpts}
      <span class="bdel"><button class="addbtn" id="bench-del" ${busy?"disabled":""} title="Delete the results of the run shown">Delete this run</button>
      <button class="addbtn" id="bench-clear" ${busy?"disabled":""} title="Delete every benchmark result (node prices are kept)">Clear all</button></span></div>`+benchReportHTML(r));
  wireSections(out);
  out.querySelector("#bench-runsel").addEventListener("change",e=>loadBenchReport(e.target.value));
  const vsSel=out.querySelector("#bench-vs");
  if(vsSel) vsSel.addEventListener("change",()=>loadBenchReport(runId, vsSel.value));
  out.querySelector("#bench-del").addEventListener("click",()=>benchDelete({run:runId},
    "Delete the results of run "+shortWhen((runs.find(x=>x.id===runId)||{}).at)+" ("+r.models.map(m=>benchShort(m.label)).join(", ")+")?"));
  out.querySelector("#bench-clear").addEventListener("click",()=>benchDelete({all:true},
    "Delete every benchmark result? Node prices are kept."));
}

async function benchDelete(body, msg){
  if(!(await askConfirm(msg))) return;
  if(!(await postOr("/api/bench/delete", body, "deleting the results"))) return;
  BENCH_STATE.run=null;
  await loadBench();
}

function benchColor(r, label){
  const i=r.models.findIndex(m=>m.label===label);
  return `var(${BENCH_COLORS[(i<0?0:i)%BENCH_COLORS.length]})`;
}

const benchTps=v=>v==null?"&ndash;":v+" tok/s";
const benchVal={accuracy:benchPct, cost:benchMoney, speed:benchSecs, throughput:benchTps};

function benchReportHTML(r){
  if(!r.models.length) return `<p class="bnote">This run has no results yet.</p>`;
  const cmp=Object.entries(r.compare||{}).map(([cand,c])=>benchCompare(r,cand,c)).join("");
  const only=r.models.length===1?`<p class="bnote">Only one model in this run, so there is nothing to compare it with. Run it again with a model to compare against.</p>${benchSolo(r.models[0])}`:"";
  const skipped=r.models.filter(m=>m.unmeasured).map(m=>`${esc(m.label)}: ${m.unmeasured}`).join(", ");
  const warn=skipped?`<p class="bnote">&#9888; Not scored, the model was unreachable (${skipped} cases). These are left out of every number below; re-run to measure them.</p>`:"";
  return `${warn}${only}${cmp}
    ${r.models.length>1?`<div class="brow2"><div class="hcard"><h4>Side by side</h4>${benchMinis(r)}</div>
    <div class="hcard"><h4>Cost vs accuracy <span class="bnote">Each dot is a model; top-left is best. A ring means no other model is both cheaper and at least as accurate.</span></h4>${benchScatter(r)}</div></div>`:""}
    <div class="hcard"><h4>Where each model struggles <span class="bnote">Green passes, red fails. Counts are attempts passed / tried.</span></h4>${benchHeat(r)}</div>
    ${benchLost(r)}`;
}

function benchSolo(m){
  const tile=(k,v)=>`<div class="kpi"><div class="klabel">${k}</div><div class="kval">${v}</div></div>`;
  return `<div class="kpis">${tile("Accuracy",benchPct(m.rate))}${tile("Cost of the run",benchCost(m))}${tile("Speed per call",benchSecs(m.ms_p50))}${tile("Output tokens/s",benchTps(m.tok_s))}</div>`;
}

// One candidate vs the baseline: a verdict, one sentence a person would say, and three tiles.
function benchCompare(r, cand, c){
  const badge={BETTER:"on",SAME:"off",WORSE:"warn"}[c.verdict];
  const t=Object.fromEntries(c.metrics.map(m=>[m.key,m]));
  const acc=t.accuracy.text+(t.accuracy.text==="as accurate"?" as ":" than ")+benchShort(r.base);
  const cost=t.cost.text==="about the same"?"about the same cost":t.cost.text;
  const spd=t.speed.text==="about the same"?"about the same speed":t.speed.text;
  const tiles=c.metrics.map(m=>`<div class="kpi"><div class="klabel">${esc(m.label)}</div>
      <div class="kval" ${m.key==="cost"?`title="${esc(benchCostTip(c.cand))}"`:""}>${m.key==="cost"?benchCost(c.cand):benchVal[m.key](m.cand)}</div>
      <div class="kdelta ${m.tone==="flat"?"":m.tone}" ${m.key==="cost"?`title="baseline: ${esc(benchCostTip(c.base))}"`:""}>${esc(m.text)} &middot; baseline ${m.key==="cost"?benchCost(c.base):benchVal[m.key](m.base)}</div></div>`).join("");
  return `<div class="hcard bcmp">
    <div class="bcmphead"><span class="badge ${badge}">${esc(c.verdict)}</span><b>${esc(benchShort(cand))}</b><span class="bnote">against ${esc(benchShort(r.base))} on ${c.shared} shared cases</span></div>
    <p class="bsay"><b>${esc(benchShort(cand))}</b> is ${esc(acc)}, ${esc(cost)} and ${esc(spd)}.</p>
    <div class="kpis">${tiles}</div></div>`;
}

// Small multiples: one bar per model on one metric, so the eye compares lengths, not numbers.
function benchMinis(r){
  const metric=(title,hint,get,fmt,scale)=>{
    const mx=scale||Math.max(...r.models.map(get),1e-9);
    return `<div class="bmini"><div class="bminih">${title} <span class="bnote">${hint}</span></div>`+r.models.map(m=>`
      <div class="bminir"><span class="bname" title="${esc(m.label)}">${esc(benchShort(m.label))}</span>
      <i class="bmeter"><b style="width:${Math.max(2,Math.round(100*get(m)/mx))}%;background:${benchColor(r,m.label)}"></b></i>
      <span class="bval" title="${esc(fmt===benchMoney?benchCostTip(m):"")}">${fmt===benchMoney?benchCost(m):fmt(get(m))}</span></div>`).join("")+`</div>`;
  };
  return `<div class="bminis">${metric("Accuracy","higher is better",m=>m.rate,benchPct,1)}
    ${metric("Cost of the run","lower is better",m=>m.cost_usd,benchMoney)}
    ${metric("Speed per call","lower is better",m=>m.ms_p50,benchSecs)}
    ${metric("Output tokens/s","higher is better, prefill included",m=>m.tok_s||0,v=>v?benchTps(v):"&ndash;")}</div>`;
}

// Four equal steps of 1, 2, 2.5 or 5 x 10^k that cover the largest cost: ticks read $0.03, not $0.027
function benchNiceMax(mx){
  const mag=Math.pow(10,Math.floor(Math.log10(mx/4)));
  for(const k of [1,2,2.5,5,10]) if(4*k*mag>=mx*1.05) return 4*k*mag;
  return mx;
}

function benchScatter(r){
  const pw=600, ph=290, pl=62, pb=50, pt=14, pr=22;
  const mxc=benchNiceMax(Math.max(...r.models.map(m=>m.cost_usd),0.004));
  const X=c=>pl+(pw-pl-pr)*(c/mxc), Y=p=>pt+(ph-pt-pb)*(1-p);
  const hgrid=[0,.25,.5,.75,1].map(p=>`<line x1="${pl}" x2="${pw-pr}" y1="${Y(p)}" y2="${Y(p)}" class="bgrid"/><text x="${pl-8}" y="${Y(p)+4}" text-anchor="end">${p*100}%</text>`).join("");
  const vgrid=[0,.25,.5,.75,1].map(f=>`<line x1="${X(mxc*f)}" x2="${X(mxc*f)}" y1="${pt}" y2="${ph-pb}" class="bgrid"/><text x="${X(mxc*f)}" y="${ph-pb+16}" text-anchor="${f===1?'end':f===0?'start':'middle'}">${f===0?"$0":benchMoney(mxc*f)}</text>`).join("");
  const axes=`<line x1="${pl}" x2="${pl}" y1="${pt}" y2="${ph-pb}" class="baxis"/><line x1="${pl}" x2="${pw-pr}" y1="${ph-pb}" y2="${ph-pb}" class="baxis"/>
    <text x="${(pl+pw-pr)/2}" y="${ph-6}" text-anchor="middle" class="btitle">Cost of the whole run &#8594;</text>
    <text transform="translate(13 ${(pt+ph-pb)/2}) rotate(-90)" text-anchor="middle" class="btitle">Pass rate &#8594;</text>`;
  // Two models can land on one spot: nudge the later label down so both stay readable.
  const ly={}, placed=[];
  [...r.models].sort((a,b)=>Y(a.rate)-Y(b.rate)).forEach(m=>{
    let y=Y(m.rate)+4;
    placed.forEach(q=>{ if(Math.abs(q.y-y)<14 && Math.abs(q.x-X(m.cost_usd))<150) y=q.y+14; });
    placed.push({x:X(m.cost_usd), y}); ly[m.label]=y; });
  const pts=r.models.map(m=>{
    const x=X(m.cost_usd), flip=x>pw*0.6;   // a label near the right edge goes left of its dot
    return `<g><title>${esc(m.label)}: ${benchPct(m.rate)} for ${esc(benchCost(m))}</title>
    ${m.frontier?`<circle cx="${x}" cy="${Y(m.rate)}" r="10" class="bring"/>`:""}
    <circle cx="${x}" cy="${Y(m.rate)}" r="6" style="fill:${benchColor(r,m.label)}"/>
    <text x="${flip?x-14:x+14}" y="${ly[m.label]}" text-anchor="${flip?'end':'start'}" class="blab">${esc(benchShort(m.label).slice(0,24))}</text></g>`; }).join("");
  return `<svg class="bsvg" viewBox="0 0 ${pw} ${ph}" role="img" aria-label="Scatter plot: cost of the run on the horizontal axis, pass rate on the vertical axis, one point per model">${hgrid}${vgrid}${axes}${pts}</svg>`;
}

function benchHeat(r){
  const areas=[...new Set(r.models.flatMap(m=>Object.keys(m.areas)))].sort((a,b)=>benchArea(a).localeCompare(benchArea(b)));
  const head=r.models.map(m=>`<th class="num" title="${esc(m.label)}">${esc(benchShort(m.label))}</th>`).join("");
  const rows=areas.map(a=>`<tr><td>${esc(benchArea(a))}</td>`+r.models.map(m=>{
    const c=m.areas[a]; if(!c) return `<td class="num dim">&ndash;</td>`;
    const p=Math.round(c.rate*100);
    return `<td class="num bcell" style="background:color-mix(in srgb,color-mix(in srgb,var(--ok) ${p}%,var(--danger)) 30%,transparent)" title="${c.passes}/${c.n} attempts over ${c.cases} cases${c.low_sample?' (few cases)':''}"><b>${p}%</b> <span class="dim">${c.passes}/${c.n}</span></td>`;
  }).join("")+`</tr>`).join("");
  return `<table class="htable bheat"><thead><tr><th>Area</th>${head}</tr></thead><tbody>${rows}</tbody></table>`;
}

function benchLost(r){
  const what=r.what||{};
  const blocks=Object.entries(r.compare||{}).filter(([,c])=>c.lost.length).map(([cand,c])=>`
    <details class="blost"><summary><b>${esc(benchShort(cand))}</b> failed ${c.lost.length} case${c.lost.length===1?"":"s"} that ${esc(benchShort(r.base))} passed</summary>
      <ul class="hchanges">${c.lost.map(id=>`<li>${esc(what[id]||id)} <code>${esc(id)}</code></li>`).join("")}</ul></details>`).join("");
  return blocks?`<div class="hcard"><h4>Cases lost</h4>${blocks}</div>`:"";
}
