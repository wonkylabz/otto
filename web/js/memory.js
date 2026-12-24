"use strict";
/* ---- memory tab ---- */
/* All three stores used to render every row at once — ~90 fact events + up to 200 approaches +
   50 rules is a page you scroll forever. Each store is now a collapsible section (open state
   remembered, facts open by default) with its own search + source filter, and a long list paints
   MEM_PAGE rows at a time behind "show more" so the DOM stays small on a 200-row store. */
const MEM_PAGE=20;
const MEM_SECTS="otto.memory.sections";
let MEM={facts:[],sols:[],rules:[]};
const MEM_SHOWN={facts:MEM_PAGE,sols:MEM_PAGE,rules:MEM_PAGE};
/* Garbage collector: a system job on the server (memory_gc.py). This is its last status; in review
   mode `pending` holds what it flagged, waiting for a human. */
let GC={pending:[]};

const memSrc=o=>((o.capability||o.scope||"")+"").split(":").pop();
const memQ=k=>{const e=document.getElementById(k+"-q");return e?e.value.trim().toLowerCase():"";};
const memPick=k=>{const e=document.getElementById(k+"-src");return e?e.value:"";};
function memHits(key){
  const q=memQ(key), src=memPick(key);
  return MEM[key].filter(o=>(!src||memSrc(o)===src)
    && (!q||(o.text+" "+(o.request||"")+" "+memSrc(o)).toLowerCase().includes(q)));
}
/* Source filter options, by descending frequency so the caps you actually run are on top. */
function memSrcOptions(key,label){
  const n={};
  MEM[key].forEach(o=>{const c=memSrc(o); if(c) n[c]=(n[c]||0)+1;});
  return `<option value="">${label}</option>`+Object.entries(n).sort((a,b)=>b[1]-a[1])
    .map(([c,k])=>`<option value="${esc(c)}">${esc(c)} (${k})</option>`).join("");
}
function memTools(key,placeholder,srcLabel){
  return `<div class="captools">
    <input class="capsearch" id="${key}-q" type="text" placeholder="${placeholder}" autocomplete="off">
    <select class="setsel" id="${key}-src">${memSrcOptions(key,srcLabel)}</select>
    <span class="memstat memcount" id="${key}-n"></span></div>`;
}
const MEM_NOUN={facts:"runs",sols:"approaches",rules:"rules"};
/* Facts stored before memory._clip_fact landed were cut with a bare 200-char slice, so they end
   mid-word ("...retention decisions must a") and read as corrupt rather than clipped. The text is
   gone from the store and can't be recovered, so mark the cut at render time. Presentation only —
   nothing rewrites the row. Newer facts already carry their own marker and are left alone. */
const FACT_CUT=200;
function factText(f){
  f=String(f||"");
  return (f.length===FACT_CUT && !/[\u2026.!?)"`\]]$/.test(f)) ? f.replace(/[ ,;:-]+$/,"")+"\u2026" : f;
}
/* Shared tail for every store list: the count label and, when the filter still matches more than
   is painted, one button that reveals the next chunk. */
function memPaint(key,rows,empty){
  const hits=memHits(key), shown=hits.slice(0,MEM_SHOWN[key]), rest=hits.length-shown.length;
  const n=document.getElementById(key+"-n");
  const noun=MEM_NOUN[key]||"rows";
  if(n) n.textContent=hits.length===MEM[key].length?`${hits.length} ${noun}`
    :`${hits.length} of ${MEM[key].length} ${noun}`;
  const list=document.getElementById(key+"-list");
  if(!list) return;
  list.innerHTML=(shown.map(rows).join("")||`<p class="memempty">${empty}</p>`)
    +(rest>0?`<button class="linkbtn memmore" data-more="${key}">show ${Math.min(rest,MEM_PAGE)} more &middot; ${rest} left</button>`:"");
  const more=list.querySelector("[data-more]");
  if(more) more.addEventListener("click",()=>{ MEM_SHOWN[key]+=MEM_PAGE; memRender(key); });
  return list;
}
/* Clamp any body taller than the cap; a click on it expands that one row. Must run while the
   section is VISIBLE — scrollHeight is 0 inside a display:none body, which reads as "fits". */
function memClamp(root){
  if(!root) return;
  root.querySelectorAll(".approach, .rule").forEach(b=>{
    if(b.dataset.clamp || b.scrollHeight<=88) return;
    b.dataset.clamp="1";
    b.classList.add("clamped"); b.title="click to expand";
    b.addEventListener("click",()=>{ b.classList.remove("clamped"); b.removeAttribute("title"); });
  });
}
function memRender(key){
  if(key==="facts"){
    /* One "forget" per FACT, not per row: a run stores up to 3 facts together, so the handle is
       the row id + that fact's text (see engine.delete_fact). Clearing the store was the only
       option before, which meant one wrong fact cost every right one. */
    const list=memPaint("facts",e=>`<div class="job">
      ${(e.facts||[]).map(f=>`<div class="fact"><span class="ftext">${esc(factText(f))}</span><button class="remove factdel" data-id="${esc(String(e.id||""))}" data-fact="${esc(f)}" title="forget this one fact" aria-label="forget this one fact">&times;</button></div>`).join("")}
      <div class="jstatus">learned from <b>${esc(memSrc(e))}</b> · <span title="${esc(e.at||'')}">${esc(shortWhen(e.at))}</span> · &ldquo;${esc((e.request||'').slice(0,70))}&rdquo;</div>
    </div>`,"Nothing matches.");
    if(list) list.querySelectorAll(".factdel").forEach(b=>b.addEventListener("click",async()=>{
      if(!await askConfirm("Forget this fact?\n\n"+b.dataset.fact,{ok:"Forget",danger:true})) return;
      if(!await postOr("/api/memory/delete",{id:b.dataset.id,fact:b.dataset.fact},"forgetting that fact")) return;
      mascotEvict(1);
      loadMemory();
    }));
  } else if(key==="sols"){
    const list=memPaint("sols",s=>`<div class="job">
      <div class="jtop"><div class="approach">${renderMD(s.approach||"")}</div>
        <div class="jactions"><button class="remove soldel" data-id="${esc(s.id||'')}" title="delete this approach" aria-label="delete this approach">&times;</button></div></div>
      <div class="jstatus">approach from <b>${esc(memSrc(s))}</b> · <span title="${esc(s.at||'')}">${esc(shortWhen(s.at))}</span> · &ldquo;${esc((s.request||'').slice(0,70))}&rdquo;</div>
    </div>`,"Nothing matches.");
    if(list) memClamp(list);
    if(list) list.querySelectorAll(".soldel").forEach(b=>b.addEventListener("click",async()=>{
      if(!await askConfirm("Delete this approach?",{ok:"Delete",danger:true})) return;
      await postOr("/api/solutions/delete",{id:b.dataset.id},"deleting that approach");
      loadMemory();
    }));
  } else {
    const list=memPaint("rules",b=>`<div class="job">
      <div class="jtop"><div class="rule">${renderMD(b.rule||"")}</div>
        <div class="jactions"><button class="addbtn ruleedit" data-id="${esc(b.id||'')}" data-rule="${esc(b.rule||'')}">edit</button>
          <button class="remove ruledel" data-id="${esc(b.id||'')}" title="delete this rule" aria-label="delete this rule">&times;</button></div></div>
      <div class="jstatus">applies to <b>${esc(memSrc(b))}</b> · <span title="${esc(b.at||'')}">${esc(shortWhen(b.at))}</span></div>
    </div>`,"Nothing matches.");
    if(list){
      memClamp(list);
      list.querySelectorAll(".ruledel").forEach(b=>b.addEventListener("click",async()=>{
        if(!await askConfirm("Delete this rule?",{ok:"Delete",danger:true})) return;
        await postOr("/api/behaviors/delete",{id:b.dataset.id},"deleting that rule");
        loadMemory();
      }));
      list.querySelectorAll(".ruleedit").forEach(b=>b.addEventListener("click",async()=>{
        const next=await askText("Edit rule:",b.dataset.rule,{ok:"Save"}); if(next===null) return;
        await postOr("/api/behaviors/update",{id:b.dataset.id,rule:next},"saving that rule");
        loadMemory();
      }));
    }
  }
}
/* `countTitle` exists because the badge does NOT always count rows: one memory row holds up to
   3 facts (each with its own "forget" button), so the facts badge counts FACTS — matching the
   page header — while sols/rules genuinely count rows. */
function memSection(key,title,lede,count,action,body,open,countTitle){
  return `<section class="asection coll${open?"":" collapsed"}" data-sect="${key}">
    <h3><span class="secttoggle" title="collapse / expand"><span class="gcaret">&#9662;</span>${title}<span class="sectcount" title="${countTitle||"rows in this list"}">${count}</span></span>
      ${action}</h3>
    <div class="asection-body"><p class="sub">${lede}</p>${body}</div></section>`;
}

/* One eviction candidate: which store it came from, the flagged text, why, and a checkbox
   (pre-checked — reviewing then unchecking the rare false positive is less friction than having
   to opt every real one in). The whole row is the click target, and visibly dims once unchecked
   so "will this be evicted?" reads at a glance. `data-i` indexes back into GC.pending, not a filtered/paged view. */
function gcRow(c,i){
  return `<label class="gccand">
    <input type="checkbox" class="gcpick" data-i="${i}" checked>
    <span class="gcbody">
      <span class="rscope">${esc(c.store||"")}</span> <span class="ftext">${esc(c.text||"")}</span>
      <div class="esrc">${esc(c.reason||"")}${c.context?` &middot; &ldquo;${esc((c.context||"").slice(0,70))}&rdquo;`:""}</div>
    </span>
  </label>`;
}
/* The header says what the last clean-up did. In review mode the count is the door to the modal. */
function gcCtl(){
  const l=GC.last, n=GC.pending.length;
  if(n) return `<button class="gccount has" id="gc-count" title="review what the garbage collector flagged; nothing is deleted until you evict">${n} to review</button>`;
  if(GC.every_h===undefined) return "";   // the status read failed: say nothing rather than "off"
  // Off still shows the last one: "run now" works with automatic clean-ups off.
  if(!GC.every_h&&!l) return `<span class="memstat" title="Turn it on in Admin → Runtime settings → Memory &amp; knowledge">auto clean-up off</span>`;
  const off=GC.every_h?"":" · auto off";
  if(!l) return `<span class="memstat">first clean-up within the hour</span>`;
  const when=esc(shortWhen(new Date(l.at*1000).toISOString()));
  if(l.error) return `<span class="memstat" title="${esc(l.error)}.${GC.due?" It tries again within the hour.":""}">clean-up failed · ${when}${off}</span>`;
  const did=GC.mode!=="evict"?"nothing to review":l.evicted?`${l.evicted} evicted`:"nothing stale";
  return `<span class="memstat" title="Garbage collector: checked ${l.scanned} item(s), ${GC.every_h?`every ${GC.every_h}h`:"automatic clean-ups are off"}. The removed text is in Audit. Change it in Admin → Runtime settings.">last clean-up ${when} · ${did}${l.unclassified?` · ${l.unclassified} not checked`:""}${off}</span>`;
}
function showGcModal(){
  const c=openFormModal("<b>Garbage collector</b><br>flagged as stale or no longer true &mdash; nothing is deleted until you evict. What you untick is kept and not flagged again.");
  document.querySelector("#formModal .modalBox").classList.add("wideModalBox");
  const l=GC.last||{};
  const meta=`Scanned ${l.scanned||0} item(s)`+(l.verify_skipped?`, ${l.verify_skipped} left for next run (verification cap)`:"")+".";
  c.innerHTML=`<div class="aform">
    <div class="memhead"><span class="memstat">${meta}</span><button class="linkbtn" id="gc-selall">select all</button><button class="linkbtn" id="gc-selnone">select none</button></div>
    <div id="gc-list">${GC.pending.map(gcRow).join("")}</div>
    <div class="ferr" id="gc-err"></div>
    <div class="factions"><button class="btn approve" id="gc-evict">Evict ticked, keep the rest</button>
      <button class="btn decline" id="gc-close">Close</button></div>
  </div>`;
  document.getElementById("gc-close").onclick=closeFormModal;
  document.getElementById("gc-evict").onclick=evictGC;
  document.getElementById("gc-selall").onclick=()=>gcSetAll(true);
  document.getElementById("gc-selnone").onclick=()=>gcSetAll(false);
  c.querySelectorAll(".gcpick").forEach(cb=>cb.addEventListener("change",()=>{
    cb.closest(".gccand").classList.toggle("gcunchecked",!cb.checked);
  }));
}
function gcSetAll(checked){
  document.querySelectorAll(".gcpick").forEach(cb=>{
    cb.checked=checked;
    cb.closest(".gccand").classList.toggle("gcunchecked",!checked);
  });
}
async function evictGC(){
  const chosen=on=>[...document.querySelectorAll(".gcpick")].filter(el=>el.checked===on).map(el=>GC.pending[+el.dataset.i]);
  const picks=chosen(true), keep=chosen(false);
  if(picks.length && !await askConfirm(`Evict ${picks.length} item(s)? This can't be undone (the audit trail keeps a record).`,{ok:"Evict",danger:true})) return;
  // The modal is still open and covers the toasts, so a refusal goes in its own error slot.
  if(!await postForm("/api/memory/gc/evict",{candidates:picks,keep},document.getElementById("gc-err"))) return;
  if(picks.length) mascotEvict(picks.length);
  closeFormModal(); loadMemory();
}
function wireGC(){
  const cnt=document.getElementById("gc-count");
  if(cnt) cnt.addEventListener("click",showGcModal);
}

/* What Otto dreams about while he sleeps (mascot.js). ONE read per nap, never a poller, and it
   lives here because this file owns /api/memory - the mascot block is guarded against opening
   requests of its own. A failed read is an empty night, not an error on screen. */
async function memoryDreams(){
  let d; try { d=await getJSON("/api/memory"); } catch(e){ return []; }
  const out=[];
  (d.events||[]).forEach(e=>(e.facts||[]).forEach(f=>out.push(factText(f))));
  return out;
}

async function loadMemory(){
  const el=document.getElementById("memoryview");
  el.innerHTML=spinHTML();
  let data, sdata, bdata, gcs;
  try {
    [data, sdata, bdata, gcs] = await Promise.all([
      fetch("/api/memory").then(r=>r.json()),
      fetch("/api/solutions").then(r=>r.json()),
      fetch("/api/behaviors").then(r=>r.json()),
      fetch("/api/memory/gc/status").then(r=>r.json()).catch(()=>({})),
    ]);
  }
  catch(e){ el.innerHTML=`<p class="err">Couldn't load memory (${esc(e.message)}).</p>`; return; }
  GC={...gcs,pending:gcs.pending||[]};
  // `text` is the searchable body of each row, normalised so one filter works over all three.
  MEM.facts=(data.events||[]).filter(e=>(e.facts||[]).length).map(e=>({...e,text:(e.facts||[]).join(" ")}));
  MEM.sols=(sdata.solutions||[]).map(s=>({...s,text:s.approach||""}));
  MEM.rules=(bdata.behaviors||[]).map(b=>({...b,text:b.rule||"",capability:b.scope}));
  Object.keys(MEM_SHOWN).forEach(k=>MEM_SHOWN[k]=MEM_PAGE);
  let openState={}; try { openState=JSON.parse(localStorage.getItem(MEM_SECTS))||{facts:1}; } catch(e){ openState={facts:1}; }
  el.innerHTML=`
    <div class="phead"><h1>Persistent memory</h1>
      <p class="sub">What Otto carries into later runs. Every action is in <b>Audit</b>.</p>
      <span class="gcctl" id="gc-ctl">${gcCtl()}</span>
      <span class="pside memstat"><b>${data.facts_total||0}</b> facts · <b>${sdata.count||0}</b> approaches · <b>${bdata.count||0}</b> rules</span></div>
    ${memSection("facts","Learned facts","Distilled from finished runs, injected as context on the next one.",data.facts_total||0,
      `<button class="clearbtn" id="mem-clear">Clear facts</button>`,
      `${memTools("facts","Search facts, requests or capability…","every capability")}
       <div id="facts-list"></div>`, openState.facts, "facts stored")}
    ${memSection("sols","Solved-task approaches","Methods from verified runs, replayed as worked examples on similar requests.",sdata.count||0,
      `<button class="clearbtn" id="sol-clear">Clear approaches</button>`,
      `${memTools("sols","Search approaches…","every capability")}
       <div id="sols-list"></div>`, openState.sols)}
    ${memSection("rules","Behaviour rules","Directives injected into runs, globally or per capability. Advisory: never changes the gate or tools.",bdata.count||0,
      `<button class="addbtn addnew" id="bx-add">+ Add rule</button>`,
      `${memTools("rules","Search rules…","every scope")}
      <div id="rules-list"></div>`, openState.rules)}`;
  ["facts","sols","rules"].forEach(k=>{
    memRender(k);
    const q=document.getElementById(k+"-q"), src=document.getElementById(k+"-src");
    const redraw=()=>{ MEM_SHOWN[k]=MEM_PAGE; memRender(k); };
    if(q) q.addEventListener("input",redraw);
    if(src) src.addEventListener("change",redraw);
  });
  enhanceToggles(el,".secttoggle",".asection","collapsed");
  el.querySelectorAll(".secttoggle").forEach(t=>t.addEventListener("click",()=>{
    const sec=t.closest(".asection"), open=!sec.classList.toggle("collapsed");
    if(open) memClamp(sec.querySelector(".asection-body"));
    let st={}; try { st=JSON.parse(localStorage.getItem(MEM_SECTS))||{}; } catch(e){}
    if(open) st[sec.dataset.sect]=1; else delete st[sec.dataset.sect];
    try { localStorage.setItem(MEM_SECTS,JSON.stringify(st)); } catch(e){}
  }));
  const cb=document.getElementById("mem-clear");
  if(cb) cb.addEventListener("click",async()=>{
    if(!await askConfirm("Clear working memory? The audit trail is kept.",{ok:"Clear",danger:true})) return;
    await postOr("/api/memory/clear",{},"clearing working memory"); loadMemory();
  });
  const sc=document.getElementById("sol-clear");
  if(sc) sc.addEventListener("click",async()=>{
    if(!await askConfirm("Clear all stored solution approaches?",{ok:"Clear",danger:true})) return;
    await postOr("/api/solutions/clear",{},"clearing the solutions store"); loadMemory();
  });
  const addRule=document.getElementById("bx-add");
  if(addRule) addRule.addEventListener("click",showBehaviorRuleForm);
  wireGC();
}

/* "+ Add rule" opens the shared config-form modal. NOT `showRuleForm` — events.js already owns
   that name for its webhook rules, and every script here shares one global scope, so the file
   that loads last would silently answer both buttons., like every other add control in the app
   (ui.md). The paste box used to sit open above the list, so the section led with an empty
   textarea and mentioned how many rules were stored underneath it, in passing. */
function showBehaviorRuleForm(){
  const c=openFormModal("<b>New behaviour rule</b><br>a directive injected into runs &mdash; advisory, never a gate");
  c.innerHTML=`<div class="aform">
    <label>Rule</label>
    <textarea id="bx-rule" rows="3" placeholder="e.g. Always run the tests before opening a PR"></textarea>
    <label>Scope</label><select id="bx-scope">${scopeOptions('global')}</select>
    <div class="ferr" id="bx-err"></div>
    <div class="factions"><button class="btn approve" id="bx-save">Add rule</button>
      <button class="btn decline" id="bx-cancel">Cancel</button></div>
  </div>`;
  document.getElementById("bx-rule").focus();
  document.getElementById("bx-cancel").onclick=closeFormModal;
  document.getElementById("bx-save").onclick=async()=>{
    const rule=(document.getElementById("bx-rule").value||"").trim();
    if(!rule){ document.getElementById("bx-err").textContent="write the rule first"; return; }
    const scope=document.getElementById("bx-scope").value||"global";
    // The form has its own error slot and is still open, so a refusal belongs in it — and the
    // modal must NOT close, or the typed rule is gone along with the message.
    try { await postJSON("/api/behaviors/add",{rule,scope}); }
    catch(e){ document.getElementById("bx-err").textContent=e.message; return; }
    closeFormModal(); loadMemory();
  };
}

/* Build <option>s for a behaviour-rule scope picker: Global + each enabled capability
   (value = "<kind>:<name>", matching engine.applicable_behaviors). */
function scopeOptions(sel){
  const g=`<option value="global"${sel==='global'?' selected':''}>Global — every run</option>`;
  const caps=(CAPS_LIST||[]).filter(c=>c.enabled!==false).map(c=>{
    const v=`${c.kind}:${c.name}`;
    return `<option value="${esc(v)}"${sel===v?' selected':''}>${esc(c.name)}</option>`;
  }).join("");
  return g+caps;
}
