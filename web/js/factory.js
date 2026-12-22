"use strict";
/* The Factory tab (factory.py): one repo and the GitHub board as a self-driving loop. Status and
   activity repaint on a poll; Setup repaints only while it has no unsaved edits. */
let FACTORY={state:{}, repos:[], board:"", temporal:false, mcps:[]};
let FACTORY_DIRTY=false, FACTORY_BUSY=false, FACTORY_SEQ=0, FACTORY_PAGE=0;
const FV_PAGE=12;

const FACTORY_EVENTS={enabled:"Setup saved", started:"Started", on_hold:"Paused by you", merged:"PR merged",
  sprint:"Sprint started", playtest:"Playtest", playtest_skipped:"Playtest skipped", done_refused:"Not finished yet",
  sprint_blocked:"Sprint blocked", unshipped:"Tickets reopened", blind:"Couldn't read progress",
  paused:"Waiting on Claude", resumed:"Resumed", resume_deferred:"Resume delayed", held:"Tickets moved to Blocked"};
const FACTORY_STOPS={manual:"turned off by you", budget:"budget spent", stalled:"too many sprints without a merge",
  done:"the product is done", schedule_failed:"the schedule could not be created"};
const stopWhy=r=>FACTORY_STOPS[r]||r;

async function loadFactory(){
  const host=document.getElementById("factoryview"), seq=++FACTORY_SEQ;
  if(!document.getElementById("fv-status")) host.innerHTML=spinHTML();
  let d;
  try {
    const r=await fetchT("/api/factory");
    d=await r.json();
    if(!r.ok) throw new Error(d.error||"HTTP "+r.status);
  } catch(e){
    if(seq===FACTORY_SEQ && !document.getElementById("fv-status"))
      host.innerHTML=`<p class="err">Couldn't load the factory (${esc(e.message)}).</p>`;
    return false;
  }
  if(seq!==FACTORY_SEQ) return;      // an older read must not repaint over a newer one
  FACTORY={state:d.state||{}, repos:d.repos||[], board:d.board||"", temporal:!!d.temporal, mcps:d.mcps||[]};
  applyFactory(FACTORY.state);
  if(!document.getElementById("fv-status")){
    host.innerHTML=`<div class="phead"><h1>Factory</h1>
        <p class="sub">Give Otto a repo and a goal. It plans the tickets, builds them, tests them and <b>merges the PRs without asking you</b>.</p></div>
      <section class="fv-card" id="fv-status" aria-label="Factory status"></section>
      <div class="fv-cols">
        <section class="fv-card"><h2>Setup</h2><div id="fv-setup"></div></section>
        <section class="fv-card fv-activity"><h2>Activity</h2><div id="fv-log"></div></section>
      </div>`;
  }
  paintFactory("fv-status", factoryStatusHTML(), bindFactoryStatus);
  paintFactory("fv-log", factoryLogHTML(), bindFactoryLog);
  if(!FACTORY_DIRTY && !FACTORY_BUSY) paintFactory("fv-setup", factorySetupHTML(), bindFactorySetup);
  paintFactoryBoard();
}

/* Only when the markup moved: a poll must not drop focus or a hover for nothing. */
function paintFactory(id, html, bind){
  const el=document.getElementById(id);
  if(el._painted===html) return;
  el._painted=html; el.innerHTML=html;
  if(bind) bind(el);
}

function factoryMode(s){
  if(!s.enabled){
    const r=/^stopped: (.*)$/.exec(s.status||"");
    return {cls:"off", label:"Off", say:r?`Last factory stopped: ${stopWhy(r[1])}.`:"Fill in Setup below to begin."};
  }
  if(s.held) return {cls:"held", label:"On hold", say:"Set up, but starting nothing. Press Start when you're ready."};
  if(s.paused) return s.paused.reason==="claude_auth_expired"
    ? {cls:"wait", label:"Waiting for Claude login", say:"Log in to Claude again on this machine; it then resumes by itself."}
    : {cls:"wait", label:"Waiting on Claude limit", say:"It resumes by itself when the usage limit resets."};
  return {cls:"run", label:"Running", say:"Tickets run and PRs merge with no approval."};
}

function factoryStatusHTML(){
  const s=FACTORY.state, m=factoryMode(s), on=!!s.enabled;
  const btns=!on?"":(s.held
      ? `<button class="btn approve" id="mode-start" title="Start running sprints and tickets now">Start</button>`
      : `<button class="btn accept" id="mode-hold" title="Stop starting new work. Runs already going finish; settings, budget and counters are kept.">Pause</button>`)
    +`<button class="btn danger" id="mode-manual">Turn off</button>`;
  const known=s.spent_usd!==null && s.spent_usd!==undefined, budget=+s.budget_usd||0;
  const stat=(n,label,tip)=>`<div title="${esc(tip)}"><b>${esc(""+n)}</b><span>${esc(label)}</span></div>`;
  const run=!s.started_at?"":`
    <div class="fv-money"><span><b>${known?"$"+(+s.spent_usd).toFixed(2):"Unknown"}</b> spent of $${esc(""+budget)}</span>
      <progress max="${budget||1}" value="${known?Math.min(+s.spent_usd,budget):0}" aria-label="Budget spent"></progress></div>
    <div class="fv-stats">
      ${stat(s.sprint_n||0,"sprints","A sprint plans the next few tickets")}
      ${stat(s.merged||0,"PRs merged","Merged after passing review and QA")}
      ${stat(`${s.idle_sprints||0} of ${s.max_idle_sprints}`,"sprints without a merge","The factory stops itself when this fills up")}
      ${stat(s.playtest_verdict==="clean"?"Clean":s.playtest_verdict==="defects"?"Defects":"None yet","last playtest","Otto uses the product like a real user after merges")}
    </div>`;
  const blind=on&&s.blind_ticks?`<p class="fv-warn">Otto couldn't read the board or the spend on the last ${esc(""+s.blind_ticks)} check(s).</p>`:"";
  return `<div class="fv-top"><span class="fv-state ${m.cls}">${esc(m.label)}</span>
      <div class="fv-what">${s.repo?`<b>${esc(s.slug||s.repo)}</b>`:""}<span>${esc(m.say)}</span></div>
      <div class="fv-btns">${on?`<button class="btn decline" id="mode-board">View Board</button>`:""}${btns}</div></div>${blind}${run}`;
}

function bindFactoryStatus(el){
  const bind=(id,fn)=>{ const b=el.querySelector("#"+id);
    if(b) b.addEventListener("click",async()=>{ b.disabled=true; try{ await fn(); } finally{ b.disabled=false; } }); };
  bind("mode-board",()=>activateTab("board"));
  bind("mode-start",async()=>{
    let r;
    try { r=await postJSON("/api/factory/start",{}); }
    catch(e){ toast("starting the factory failed: "+e.message); return; }
    if(r&&r.state&&r.state.warning) toast(r.state.warning);
    await loadFactory();
  });
  bind("mode-hold",async()=>{
    if(await postOr("/api/factory/hold",{},"pausing the factory")) await loadFactory();
  });
  bind("mode-manual",async()=>{
    if(!await askConfirm("Turn the factory off?\n\nIt stops for good and your board settings go back to how they were. Turning it on again starts a new factory with fresh counters. Runs already going finish.\n\nTo stop for a while, use Pause instead.",{ok:"Turn off",danger:true})) return;
    if(await postOr("/api/factory/disable",{},"turning the factory off")) await loadFactory();
  });
}

function factoryLogHTML(){
  const all=FACTORY.state.history||[], n=all.length;
  FACTORY_PAGE=Math.max(0,Math.min(FACTORY_PAGE,Math.ceil(n/FV_PAGE)-1));
  const from=FACTORY_PAGE*FV_PAGE, to=Math.min(from+FV_PAGE,n);
  const rows=all.slice(from,to).map(h=>{
    const ev=h.event||"", d=h.detail||"", stop=/^stopped:(.*)$/.exec(ev);
    const name=stop?`Stopped: ${stopWhy(stop[1])}`:(FACTORY_EVENTS[ev]||ev);
    const pr=/^https:\/\/github\.com\/[\w.-]+\/([\w.-]+\/pull\/\d+)$/.exec(d);
    return `<li><time title="${esc(h.at)}">${esc(shortWhen(h.at))}</time><div><b>${esc(name)}</b>`
      +(pr?`<a href="${esc(d)}" target="_blank" rel="noopener">${esc(pr[1].replace("/pull/"," #"))}</a>`:d?`<span>${esc(d)}</span>`:"")
      +`</div></li>`;
  }).join("");
  const pager=n>FV_PAGE?`<div class="apager"><button class="addbtn" data-fpage="-1"${from?"":" disabled"}>‹ Newer</button>
      <span class="sub">${from+1}–${to} of ${n}</span>
      <button class="addbtn" data-fpage="1"${to<n?"":" disabled"}>Older ›</button></div>`:"";
  return rows?`<ol class="fv-log">${rows}</ol>${pager}`:`<p class="sub">Nothing yet. Sprints, merges and stops show up here.</p>`;
}

function bindFactoryLog(el){
  el.querySelectorAll("[data-fpage]").forEach(b=>b.addEventListener("click",()=>{
    FACTORY_PAGE+=+b.dataset.fpage;
    paintFactory("fv-log", factoryLogHTML(), bindFactoryLog);
    const same=el.querySelector(`[data-fpage="${b.dataset.fpage}"]`);
    (same.disabled?el.querySelector("[data-fpage]:not([disabled])"):same).focus();
  }));
}

function factorySetupHTML(){
  const s=FACTORY.state, on=!!s.enabled, allow=s.mcp_allow||[];
  const names=s.repo&&!FACTORY.repos.includes(s.repo)?[s.repo,...FACTORY.repos]:FACTORY.repos;
  const opts=names.map(r=>`<option value="${esc(r)}"${r===s.repo?" selected":""}>${esc(r)}</option>`).join("");
  const num=(id,label,v,min,tip)=>`<div><label for="${id}">${label}</label><input id="${id}" type="number" min="${min}" step="1" value="${esc(""+v)}">
      <span class="sk-help">${tip}</span></div>`;
  const mcps=FACTORY.mcps.map(m=>`<label class="mtoggle"><input type="checkbox" class="ff-mcp" value="${esc(m.name)}"${allow.includes(m.name)?" checked":""}> ${esc(m.display)}</label>`).join("");
  const need=factoryNeed();
  return `<form class="aform fv-form" id="fv-form">
    ${need?`<p class="fv-warn">${esc(need)}</p>`:""}
    <h3><i>1</i>GitHub board</h3>
    <div id="fv-board"></div>
    <h3><i>2</i>What to build</h3>
    <label for="ff-repo">Repo</label>
    <select id="ff-repo" ${on?"disabled":""}>${opts||'<option value="">No repos registered</option>'}</select>
    <span class="sk-help">${on?"Turn the factory off to change the repo.":"An empty repo starts a new project. One with code gets finished or extended."}</span>
    <label for="ff-seed">What should it build?</label>
    <textarea id="ff-seed" class="prosearea" placeholder="A browser roguelike where you play a lighthouse keeper…">${esc(s.seed||"")}</textarea>
    <span class="sk-help">Becomes <code>GOALS.md</code> in the repo. If that file already exists it's kept, so edit it there to change direction.</span>
    <h3><i>3</i>Spending limit</h3>
    ${num("ff-budget","Total budget (USD)",s.budget_usd||"",1,"The factory stops when it has spent this much.")}
    <h3><i>4</i>Tools it may use</h3>
    <span class="sk-help">Nobody approves its actions, so leave mail, chat and home servers off.</span>
    <div class="fv-mcps">${mcps||'<span class="sk-help">No MCP servers enabled.</span>'}</div>
    <details><summary>Advanced</summary><div class="fv-adv">
      ${num("ff-wip","Tickets at once",s.wip||1,1,"1 lets each ticket build on the last merge.")}
      ${num("ff-tickets","New tickets per sprint",s.max_tickets||5,1,"The most one sprint may plan.")}
      ${num("ff-every","Check for work every (minutes)",Math.round((s.sprint_every_s||1800)/60),5,"How often it looks for a sprint to start.")}
      ${num("ff-idle","Give up after",s.max_idle_sprints||3,1,"Sprints in a row with nothing merged.")}
    </div></details>
    <div class="ferr" id="ff-err" role="alert"></div>
    <div class="factions"><button type="submit" class="btn approve" id="ff-save">${on?"Save changes":"Save setup"}</button>
      <button type="button" class="btn decline" id="ff-reset" hidden>Discard changes</button></div>
    ${on?"":'<span class="sk-help">Saving starts nothing. The factory waits on hold until you press Start.</span>'}
  </form>`;
}

const factoryNeed=()=>!FACTORY.temporal?"The factory needs Temporal. Start Otto with ./run.sh."
  :!FACTORY.repos.length&&!FACTORY.state.repo?"Register a repo first: Admin → Project repos.":"";

/* The board step paints apart from the form around it, so connecting a board shows up without
   dropping unsaved edits. Locked while on: turning off restores the board config saved at the start. */
function paintFactoryBoard(){
  const s=FACTORY.state, on=!!s.enabled, m=/\/(?:orgs|users)\/([^/]+)\/projects\/(\d+)/.exec(FACTORY.board);
  paintFactory("fv-board", FACTORY.board
    ? `<div class="fv-board"><span class="fv-ok">Connected</span>
        <a href="${esc(FACTORY.board)}" target="_blank" rel="noopener">${esc(m?`${m[1]} / project ${m[2]}`:FACTORY.board)}</a>
        ${on?"":`<button type="button" class="addbtn" data-board>Change</button>`}</div>
      <span class="sk-help">${on?"Turn the factory off to change the board.":"The factory plans and tracks its tickets here."}</span>`
    : `<div class="fv-board"><span class="fv-no">Not connected</span>
        <button type="button" class="btn approve sm" data-board>Connect board</button>
        <button type="button" class="addbtn" data-guide="github">Show me how</button></div>
      <span class="sk-help">The factory plans and tracks its tickets on a GitHub Projects board. It needs columns for ready, in progress, review, done and blocked.</span>`,
    el=>{ const b=el.querySelector("[data-board]"); if(b) b.addEventListener("click",()=>openFactoryBoard(b)); });
  syncFactorySave();
}

/* The Events tab's own form, handed fresh config: it may never have loaded, and would save blanks. */
async function openFactoryBoard(btn){
  btn.disabled=true;
  try {
    const d=await getJSON("/api/board-config");
    BOARD_CFG=d.config||{}; BOARD_URL=d.url||"";
    showBoardForm();
    afterFormModal(loadFactory);
  } catch(e){ toast("couldn't open the board settings: "+e.message); }
  finally { btn.disabled=false; }
}

function syncFactorySave(){
  const save=document.getElementById("ff-save");
  if(FACTORY_BUSY) return;
  save.disabled=!!factoryNeed() || !FACTORY.board || (!!FACTORY.state.enabled && !FACTORY_DIRTY);
  save.title=FACTORY.board?"":"Connect a board first (step 1)";
}

function bindFactorySetup(el){
  const form=el.querySelector("form"), save=el.querySelector("#ff-save"), reset=el.querySelector("#ff-reset");
  form.addEventListener("input",()=>{ FACTORY_DIRTY=true; reset.hidden=false; syncFactorySave(); });
  reset.addEventListener("click",resetFactorySetup);
  form.addEventListener("submit",e=>{ e.preventDefault(); if(!save.disabled) saveFactory(form); });
}

function resetFactorySetup(){
  FACTORY_DIRTY=false;
  const el=document.getElementById("fv-setup"), open=el.querySelector("details").open;
  el._painted=null;
  paintFactory("fv-setup", factorySetupHTML(), bindFactorySetup);
  el.querySelector("details").open=open;
  paintFactoryBoard();
}

async function saveFactory(form){
  const s=FACTORY.state, err=document.getElementById("ff-err"), btn=document.getElementById("ff-save");
  err.textContent="";
  if(!val("ff-seed")){ err.textContent="Say what the factory should build."; return; }
  if(!(+val("ff-budget")>0)){ err.textContent="Set a budget above $0."; return; }
  // The API keeps seconds; an interval left alone goes back exactly as stored.
  const mins=+val("ff-every")||30, was=s.sprint_every_s||1800;
  const body={repo:val("ff-repo")||s.repo, seed:document.getElementById("ff-seed").value,
    budget_usd:+val("ff-budget"), wip:+val("ff-wip")||1, sprint_every_s:mins===Math.round(was/60)?was:mins*60,
    max_idle_sprints:+val("ff-idle")||3, max_tickets:+val("ff-tickets")||5,
    mcp_allow:[...form.querySelectorAll(".ff-mcp:checked")].map(c=>c.value)};
  const label=btn.textContent, locked=[...form.elements].filter(x=>!x.disabled);
  FACTORY_BUSY=true; locked.forEach(x=>{ x.disabled=true; });
  btn.innerHTML='<span class="spin"></span>Saving…';
  const ok=await postForm("/api/factory/enable", body, err);
  FACTORY_BUSY=false; locked.forEach(x=>{ x.disabled=false; });
  btn.textContent=label;
  if(!ok) return;
  toast("Factory setup saved","ok");
  await loadFactory();
  resetFactorySetup();
}

poll(()=>document.getElementById("factoryview").hidden?POLL_SKIP:loadFactory(), 15000);
