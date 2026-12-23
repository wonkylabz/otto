"use strict";
/* ---- board tab (read-only live view of Temporal workflows) ---- */
/* Counter on the Board tab: how many runs are waiting on a HUMAN (approval, clarification,
   needs-human, failed). Fed by loadBoard's own data while the tab is open (its 3.5s poll);
   a slower /api/needs-you poll below keeps it fresh from any other tab. */
const PAGE_TITLE=document.title;
let _needs=0;
const NEEDS_STATUS=document.createElement("div");   // in place before it speaks, or it isn't read
NEEDS_STATUS.className="sr-only"; NEEDS_STATUS.setAttribute("role","status");
document.body.appendChild(NEEDS_STATUS);
function setBoardBadge(n){
  // The tab title is the one thing visible from another tab; the status line is for a screen
  // reader, and only when the count goes UP.
  document.title=n?`(${n>99?"99+":n}) ${PAGE_TITLE}`:PAGE_TITLE;
  const s=NEEDS_STATUS;
  if(n>_needs) s.textContent=`${n} ${n===1?"run needs":"runs need"} you`;
  else if(n<_needs) s.textContent="";
  _needs=n;
  const b=document.getElementById("tabbadge-board");
  if(!b) return;
  b.hidden=!n;
  b.textContent=n>99?"99+":String(n);
}
/* Warning badge on the Admin tab: how many ENABLED MCP servers are broken (failed / need
   auth) PLUS how many LLM models last failed (unreachable / mis-configured / rejecting calls),
   so a config error like the one that derailed a session is visible before you run. Both count
   into the one badge on purpose — it means "something in Configuration needs you", and a model
   that only works because Claude keeps covering for it is exactly as invisible as a dead MCP
   server was. The title says which. */
function setAdminBadge(mcp, models){
  const b=document.getElementById("tabbadge-admin");
  if(!b) return;
  const n=(mcp||0)+(models||0);
  b.hidden=!n;
  b.textContent=n>99?"99+":String(n);
  const parts=[];
  if(mcp) parts.push(`${mcp} MCP server${mcp>1?"s":""}`);
  if(models) parts.push(`${models} LLM model${models>1?"s":""}`);
  for(const [k,v] of [["models",models],["mcp",mcp]])   // the sections' own counts go red too
    document.querySelectorAll(`[data-sect="${k}"] .sectcount, [data-sub="${k}"] .sectcount`).forEach(c=>c.classList.toggle("bad",!!v));
  b.title=n?`${parts.join(" and ")} ${n>1?"need":"needs"} attention`:"";
}
/* The badge reads fresh health every tick but the Admin table was painted once at load, so a run
   failing a model afterwards lit the badge beside a green pill and no reason. When the broken set
   changes under an open Admin panel, reload it. */
let _brokenKey=null;
function syncModelHealth(broken){
  const key=broken.map(b=>b.name).sort().join("\n");
  const was=_brokenKey; _brokenKey=key;
  const v=document.getElementById("adminview");
  if(was===null||was===key||!v||v.hidden||typeof loadAdmin!=="function") return;
  // Not under a form being typed in or a drag in flight — a reload would eat either.
  if(v.contains(document.activeElement)&&/^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement.tagName)) { _brokenKey=was; return; }
  if(typeof dragHoldsRender==="function"&&dragHoldsRender()) { _brokenKey=was; return; }
  loadAdmin();
}
async function pollAdminBadge(){
  try{
    const d=await (await fetch("/api/health")).json();
    setAdminBadge((d.mcp||{}).unhealthy||0, (d.models||{}).unhealthy||0);
    syncModelHealth((d.models||{}).broken||[]);
    // Same tick keeps the pause current, so a pause engaged from the CLI, another tab, or a
    // `touch data/ESTOP` shows up here within 15s without this page owning a poller.
    applyEstop(d.estop);
    applyFactory(d.factory);
    applyQuiet(d.digest);
    applyUpdate(d.update);
  }catch(e){ return false; }   // `poll` backs off — a badge is not worth a toast
}
poll(pollAdminBadge, 15000);
pollAdminBadge();
async function pollBoardBadge(){
  const bv=document.getElementById("boardview");
  if(bv && !bv.hidden && !document.hidden) return POLL_SKIP;   // Board tab open — loadBoard owns the badge AND the mascot
  try{
    const d=await (await fetchT("/api/needs-you")).json();
    // Unknown is not zero: keep the last count, and back off.
    if(d.error || !d.temporal || (d.health||{}).connected===false) return false;
    const c=d.counts||{}, bk=d.buckets||{};
    setBoardBadge((c.needs_human||0)+(c.awaiting_clarification||0)+(c.awaiting_approval||0)+(c.failed||0));
    // Same payload, no extra request: this is how Otto knows about a Slack or scheduled run
    // while you are sat on the Admin tab.
    mascotFleet({run:bk.in_flight||[],
                 waiting:(c.awaiting_approval||0)+(c.awaiting_clarification||0),
                 needs:(c.needs_human||0)+(c.failed||0)});
  }catch(e){ return false; }
}
poll(pollBoardBadge, 15000, 60000, 60000);   // the title is read from OTHER tabs
pollBoardBadge();
// A run "needs a look" when it ended needing a human: verify/QA/budget flagged it (needs_human),
// it was delivered unverified, or the workflow failed outright. Those are pulled OUT of the
// Finished column into a dedicated "Needs a look" column so nothing rots silently — not "Needs
// review", which a review_fail card sat under and read as the code-REVIEW stage. Distinct
// from "Awaiting your input": that's a run still IN FLIGHT, paused on an approve/deny or
// clarification signal to continue — "Needs a look" is already done/dead and won't move on
// its own (a button press files it under Finished, labelled with the decision). Module-level (not just loadBoard-local)
// so the card detail modal can reuse the same labels/hints.
const BOARD_SEEN=new Set();
const NEEDS_LABEL={verify_exhausted:"unverified",published_unverified:"posted, unverified",qa_fail:"QA failed",qa_inconclusive:"QA inconclusive",
                   review_fail:"review findings",review_inconclusive:"review inconclusive",merge_failed:"merge refused",factory_no_pr:"no PR",
                   budget_exceeded:"over budget",workflow_error:"run failed",delivery_failed:"delivery failed",
                   workflow_dead:"worker died",stuck_timeout:"timed out",
                   local_fallback_disabled:"model failed, no fallback",
                   claude_auth_expired:"Claude login expired",claude_usage_limit:"usage limit",
                   terminated:"stopped by you",gate_timeout:"approval expired",
                   merge_unreviewed:"unreviewed fix",harness_exhausted:"harness kept dying"};
const NEEDS_HINT={verify_exhausted:"Didn't pass automated verification after all attempts — read the result, then Retry, or press Judge was wrong if the result is good.",
                  published_unverified:"Failed verification AFTER it had already posted or filed something outside Otto, so it wasn't retried — a retry posts it again. Check what went out and what the judge objected to (Debug).",
                  qa_fail:"Post-PR QA found real problems on the draft PR — review its findings, then Retry.",
                  qa_inconclusive:"Post-PR QA couldn't reach a verdict — check the draft PR yourself.",
                  review_fail:"The PR code review still has unaddressed findings after all fix rounds — review the draft PR, then Retry.",
                  review_inconclusive:"The PR code review couldn't reach a verdict — check the draft PR yourself.",
                  factory_no_pr:"Factory mode: the ticket ended without a pull request (usually a missing prerequisite). The line stops until the next sprint rewrites or re-orders it.",
                  merge_failed:"Factory mode: review and QA passed but GitHub refused the merge (a conflict or a branch rule) — resolve it on the PR, then merge by hand.",
                  budget_exceeded:"Hit its cost/token ceiling before finishing — Retry to give it a fresh budget.",
                  workflow_error:"The run crashed — read the error below, then Retry.",
                  delivery_failed:"It finished but the result couldn't be delivered — check the target, then Retry.",
                  workflow_dead:"The worker process died mid-run — safe to Retry.",
                  local_fallback_disabled:"The model's endpoint couldn't do the work and OTTO_LOCAL_FALLBACK=0 forbids Claude from covering for it — nothing ran. The result names the endpoint — fix it (or flip the flag), then Retry.",
                  claude_auth_expired:"Claude rejected our credentials, so nothing ran — the subscription session on the worker host expired. Run `claude /login` there (or fix ANTHROPIC_API_KEY), then Retry.",
                  stuck_timeout:"Ran past its time limit without finishing — Retry or investigate.",
                  "usage limit":"Claude's usage limit was spent, so it stopped — nothing was wrong with the work. Retry once the limit has reset.",
                  "stopped by you":"You terminated this run. Mark it as seen, or Retry to run it again.",
                  "approval expired":"Nobody approved it before the gate's deadline, so it was declined. Retry to ask again.",
                  "unreviewed fix":"Factory mode: QA's fix commits didn't pass a fresh review, so it wasn't merged — read the PR, then merge it or Retry.",
                  "harness kept dying":"The run kept crashing before any judge read it — not a verdict on the work. Retry.",
                  unverified:"Delivered but never passed verification — read the result, then Retry, or press Judge was wrong if the result is good.",
                  "run failed":"The workflow ended in a failed/terminated state — Debug shows what was recorded; then Retry."};
/* The ONE button a card suggests, and why: Retry when the cause is gone or was never the work
   (a limit, a crash, findings to fix); Mark as seen when nothing is left to decide. No suggestion
   where only reading the result or the PR can tell, so never "Judge was wrong" —
   picking for the human there would make the highlight mean "click this" (user-reported: "it's
   unclear when I should accept, dismiss or retry"). */
const NEEDS_ACT={"usage limit":"retry","Claude login expired":"retry","run failed":"retry","worker died":"retry",
                 "harness kept dying":"retry","timed out":"retry","delivery failed":"retry","over budget":"retry",
                 "approval expired":"retry","QA failed":"retry","review findings":"retry",
                 "model failed, no fallback":"retry","stopped by you":"seen"};
// The two verdict buttons say what they RECORD: "Accept" and "Dismiss" both read as "ok, got it".
const ACT_LABEL={retry:"Retry",wrong:"Judge was wrong",seen:"Mark as seen"};
const HANDLED_LABEL={accepted:"you said the judge was wrong",seen:"seen",retried:"retried",stopped:"stopped by you"};
// A factory sprint is never retried by hand (no Retry button), so the reason's own hint — which
// says "Retry" for a usage limit — contradicted the card it sat on.
const SPRINT_HINT="A factory sprint: the factory starts its next one by itself (after a usage limit, once it resets). Nothing to retry here.";
function needsSuggestion(it){
  if(it.replaced_by) return {act:"seen", why:`a later run of this work (${it.replaced_by}) took over`};
  if(it.no_retry) return {act:"seen", why:"the factory runs its own next sprint"};
  const act=NEEDS_ACT[it._needs];
  return act?{act, why:""}:null;
}
// Poll-flicker guard: the 3.5s board poll used to rebuild the whole board (and the health strip)
// on every tick even when nothing had changed, visibly flashing every card. We now fingerprint
// the render-affecting fields and skip the DOM rebuild when the signature is unchanged, so a
// quiet poll is invisible (mirrors loadChatList). A real state change moves the signature and
// repaints normally; a full (non-silent) load always repaints and reseeds the signature.
let _boardSig=null, _healthSig=null;
const _boardSignature=d=>JSON.stringify({t:d.temporal,ui:d.ui,items:(d.items||[]).map(it=>[
  it.id,it.run_id,it.status,it.phase,it.stage,it.verified,it.needs_human,it.pr,it.outcome,it.model,
  it.fallback_from,it.fallback_reason,it.retried_to,it.handled,it.question,it.risk,it.risk_reason,it.cap,
  it.repo,it.in_place,it.scheduled,it.chat_key,it.start,it.end,it.replaced_by,
  it.workstream&&it.workstream.id,it.workstream&&it.workstream.title,it.ws_suggest&&it.ws_suggest.id,it.kind,it.archived]),ws:BOARD_WS,mode:BOARD_MODE});
let _boardPress=0;   // ms timestamp of a press held on the board; 0 = none
document.addEventListener("pointerdown",e=>{ _boardPress=e.target.closest("#boardview")?Date.now():0; },true);
document.addEventListener("pointerup",()=>{ _boardPress=0; },true);
document.addEventListener("pointercancel",()=>{ _boardPress=0; },true);
async function loadBoard(silent){
  const el=document.getElementById("boardview");
  if(!silent) el.innerHTML=spinHTML();
  let data;
  // getJSON, not a bare fetch: a 500 resolves like a 200, so `data.temporal` came back falsy
  // and a failed read rendered as the "start Otto with ./run.sh" panel — the wrong diagnosis.
  try { data=await getJSON("/api/board"); }
  catch(e){ if(!silent) el.innerHTML=`<p class="err">Couldn't load the board (${esc(e.message)}).</p>`; return false; }
  if(!data.temporal){
    el.innerHTML=`<div class="phead"><h1>Swarm board</h1><p class="sub">Needs Temporal — start Otto with <code>./run.sh</code>.</p></div>`;
    _boardSig=null;
    return;
  }
  const sig=_boardSignature(data);
  if(silent && sig===_boardSig){ if(BOARD_MODE==="workstreams") renderWorkstreamsView(el, true); else loadBoardHealth(); return; }  // nothing changed — no DOM churn
  if(silent && _boardPress && Date.now()-_boardPress<5000) return;   // a rebuild between mousedown and mouseup drops the click; sig stays stale so the next poll repaints
  _boardSig=sig;
  const needsYou=it=>{
    if(it.needs_human) return NEEDS_LABEL[it.needs_human]||"needs a look";
    // A repo-mode run that opened a draft PR is DONE — the PR is the deliverable and its review
    // happens on GitHub, so a failed automated verify is advisory, not an Otto hold (it shows a
    // soft "unverified" badge in Finished instead). Only an unverified run with no PR to catch a
    // bad result lands in "Needs a look".
    if(it.status==="COMPLETED" && it.verified===false && !it.pr) return "unverified";
    if(it.status!=="COMPLETED" && it.status!=="RUNNING") return "run failed";
    return null;
  };
  const cols={needs:[],running:[],waiting:[],done:[]};
  const byId={};
  (data.items||[]).forEach(it=>{
    byId[it.id]=it;
    const nn=needsYou(it);
    // A card a button was pressed on is filed under Finished, keeping why it had been flagged.
    if(it.handled&&it.status!=="RUNNING"){ it._was=nn; cols.done.push(it); }
    else if(nn){ it._needs=nn; cols.needs.push(it); }
    else if(it.status==="RUNNING") (/(awaiting)/.test(it.phase||"")?cols.waiting:cols.running).push(it);
    else cols.done.push(it);
  });
  // A closed run is filed by WHEN IT FINISHED. The server's window is ordered by start time, so
  // a long run started first but closed last would otherwise sit below results that landed before
  // it — the newest thing to finish must be the top card. Running cards keep start order.
  const closedAt=it=>it.end||it.start||"";
  cols.done.sort((a,b)=>closedAt(b).localeCompare(closedAt(a)));
  cols.needs.sort((a,b)=>closedAt(b).localeCompare(closedAt(a)));
  setBoardBadge(cols.needs.length+cols.waiting.length);
  mascotFleet({run:cols.running, waiting:cols.waiting.length, needs:cols.needs.length});
  // The badge and the mascot stay live whichever view is up; the Workstreams view is the list.
  if(BOARD_MODE==="workstreams") return renderWorkstreamsView(el, silent);
  // The badge and the mascot count EVERY run; a workstream filter narrows only the columns.
  if(BOARD_WS) for(const k in cols) cols[k]=cols[k].filter(it=>it.workstream&&it.workstream.id===BOARD_WS);
  // The ticket/issue a card belongs to: `owner/repo#N` links to GitHub (an issue URL redirects
  // to a PR of the same number), `jira:KEY` has no host on record so it is a plain label.
  const ticketChips=(refs=[])=>refs.slice(0,2).map(r=>{
    if(r.startsWith("jira:")) return `<span class="bchip ticket" title="Jira ticket this run belongs to">${esc(r.slice(5))}</span>`;
    const m=/^(.+)\/([^/#]+)#(\d+)$/.exec(r);
    if(!m) return `<span class="bchip ticket">${esc(r)}</span>`;
    return `<a class="bchip ticket" href="https://github.com/${esc(m[1])}/${esc(m[2])}/issues/${m[3]}" target="_blank" rel="noopener" title="${esc(r)} — the issue/PR this run belongs to">${esc(m[2])}#${m[3]}</a>`;
  }).join('')+(refs.length>2?`<span class="bchip" title="${esc(refs.slice(2).join(', '))}">+${refs.length-2}</span>`:'');
  // A fan-out child is "<parent>-sN" (swarm) or "<parent>-dN" (Slack delegate): the id IS the link.
  const famOf=id=>{ const m=/^(.+)-([sd])(\d+)$/.exec(id||""); return m?{parent:m[1],kind:m[2],n:+m[3]}:null; };
  const kids={};
  (data.items||[]).forEach(it=>{ const f=famOf(it.id); if(f) (kids[f.parent]=kids[f.parent]||[]).push(it); });
  const famRoot=it=>{ const f=famOf(it.id); return f?f.parent:(kids[it.id]?it.id:null); };
  const famChip=it=>{
    const f=famOf(it.id), root=famRoot(it);
    if(!root) return '';
    const tag=root.replace(/[^a-z0-9]/gi,'').slice(-4);
    let h=0; for(const c of root) h=(h*31+c.charCodeAt(0))|0;
    const cls=`bchip fam fam-${Math.abs(h)%6}`, sibs=kids[root]||[];
    // Highest N seen, not a count: a sibling that scrolled out of the window still exists.
    const swarm=Math.max(0,...sibs.map(k=>famOf(k.id)).filter(x=>x.kind==='s').map(x=>x.n));
    if(!f){
      const done=sibs.filter(k=>k.status==="COMPLETED"&&!k._needs&&!k._was).length;
      const what=swarm?`${swarm} sub-task${swarm>1?'s':''} (${done} done)`:'delegated';
      return `<span class="${cls}" role="button" tabindex="0" data-famchip="${esc(root)}" title="parent run ${esc(root)} — hover to light up its sub-tasks, click to jump to the first: ${esc(sibs.map(k=>k.id).join(', '))}">&#8649; ${esc(tag)} · ${what}</span>`;
    }
    const what=f.kind==='d'?'delegate':`sub-task ${f.n}/${swarm}`;
    return `<span class="${cls}" role="button" tabindex="0" data-famchip="${esc(root)}" title="${what} of run ${esc(root)} — ${byId[root]?'click to jump to it':'parent is not on the board right now'}">&#8627; ${esc(tag)} · ${what}</span>`;
  };
  const card=it=>{
    const failed=it.status!=="COMPLETED" && it.status!=="RUNNING" && !it.handled;
    const risk=it.risk?`<span class="badge ${esc(it.risk)}">${esc(it.risk)}</span>`:"";
    // Temporal deletes a closed execution at the namespace retention TTL; past that the card is
    // served from Otto's own durable archive (`archived`) and its history link would 404, so the
    // link is dropped and a chip says where the card is coming from instead of leaving a dead one.
    const link=(data.ui&&!it.archived)?`${data.ui}/namespaces/default/workflows/${encodeURIComponent(it.id)}/${encodeURIComponent(it.run_id)}/history`:null;
    const archived=it.archived?`<span class="bchip" title="Temporal no longer holds this run's history \u2014 the card is served from Otto's own board archive, kept for the retention window in Admin \u2192 Runtime settings">archived</span>`:'';
    // verified===false is either a "Needs a look" card (it._needs → its own ⚠ badge) or a
    // done-with-PR card (the `advisory` link below) — so `sub` stays a plain "done" here.
    const sub=it.phase || (it.status==="COMPLETED"?(it.verified===true?"done · verified":"done"):it.status.toLowerCase());
    // in flight RIGHT NOW — RUNNING but not parked at the gate and not held for a human.
    const live=it.status==="RUNNING" && !it._needs && !/awaiting/.test(it.phase||"");
    const askApprove=/awaiting approval/.test(it.phase||"");
    const askClarify=/awaiting clarification/.test(it.phase||"");
    const repo=it.repo?`<span class="bchip repo" title="ran in an isolated clone of this repo">&#9095; ${esc(it.repo)}</span>`:'';
    // Execution model of the newest attempt (from the transcript meta). Long served ids like
    // "google/gemma-4-26B-A4B-it" keep only their basename; a "local ·" / "hosted ·" prefix
    // says WHICH CLASS of model served it — Otto's own runtime drives both a model on this box
    // and a frontier vendor API, and they are not the same thing to read. No kind (Claude, or a
    // transcript predating the field) takes no prefix; `a → b` marks a FALLBACK (the chosen
    // model couldn't run this attempt — reason in the tooltip; the full record lives in Audit).
    const mshort=(it.model||'').split('/').pop();
    const fbshort=(it.fallback_from||'').split('/').pop();
    const mtitle=it.fallback_from
      ?`chosen model '${it.fallback_from}' couldn't run this attempt — ${it.fallback_reason||'no reason recorded'}. Ran on ${it.model} instead (details in the Audit tab).`
      :`execution model of the newest attempt${it.kind==='local'?" — running on Otto's local agent runtime (no claude -p)":(it.kind==='hosted'?" — running on a hosted frontier model via Otto's agent runtime (no claude -p)":' — via claude -p')}`;
    const model=it.model?`<span class="bchip model ${it.kind==='local'?'local':(it.kind==='hosted'?'hosted':'')} ${it.fallback_from?'bfell':''}" title="${esc(mtitle)}">${it.fallback_from?esc(fbshort)+' → ':''}${it.kind==='local'?'local · ':(it.kind==='hosted'?'hosted · ':'')}${esc(mshort)}</span>`:'';
    const inplace=it.in_place?`<span class="bchip warn" title="edited a live checkout outside a workspace">&#9888; in-place edit</span>`:'';
    // WHICH stage of the pipeline this run is in. `phase` collapses everything before the first
    // attempt to a bare "running", so a card sat unchanged through routing, a 15-minute plan
    // preview and the gate — which reads as a stalled run rather than a working one.
    const STAGE_HELP={ROUTER:"choosing which capability handles this",
      CLARIFY:"deciding whether to ask a clarifying question first",
      DECOMPOSE:"checking whether this is really several independent sub-tasks",
      PLAN:"writing the plan you'll be asked to approve (read-only pass, up to 15 min)",
      GATE:"waiting on a human decision at the write gate",
      RUN:"executing the capability — running it, judging the result, retrying if needed",
      PR:"pushing the branch and opening the draft PR",
      REVIEW:"reviewing the PR's diff, and fixing what the review asks for",
      QA:"empirically validating the PR, and fixing what QA finds",
      MERGE:"factory mode: merging the PR now that review and QA both passed",
      DELIVER:"recording the run and delivering the result"};
    const stage=(it.status==="RUNNING"&&it.stage)
      ?`<span class="bchip stage s-${esc(it.stage.toLowerCase())}" title="${esc(STAGE_HELP[it.stage]||'current pipeline stage')}">${esc(it.stage.toLowerCase())}</span>`:'';
    const hint=it._needs?(it.no_retry?SPRINT_HINT:NEEDS_HINT[it._needs]||NEEDS_HINT[it.needs_human]):null;
    const sug=it._needs?needsSuggestion(it):null;
    const sugCls=a=>sug&&sug.act===a?' suggested':'';
    const needs=it._needs?`<span class="bchip warn" title="${esc(hint||'this run needs a look')}">&#9888; ${esc(it._needs)}</span>`:'';
    const handled=it.handled&&it.status!=="RUNNING"?`<span class="bchip" title="what you decided on this card${it._was?` \u2014 it had been flagged: ${esc(it._was)}`:''}">&#10003; ${esc(HANDLED_LABEL[it.handled]||it.handled)}${it._was&&it.handled!=="stopped"?` &middot; was: ${esc(it._was)}`:''}</span>`:'';
    // A completed repo-mode run that opened a draft PR but didn't pass automated verify is DONE
    // (not held) — show a soft advisory so the human knows to review the PR extra carefully.
    const advisory=(!it._needs && it.status==="COMPLETED" && it.verified===false && it.pr)
      ?`<a class="bchip warn" href="${esc(it.pr)}" target="_blank" rel="noopener" title="automated verification didn't pass — review this draft PR carefully before merging">&#9888; unverified — review PR &#8599;</a>`:'';
    // Retry starts a brand-new, unrelated workflow — the original card otherwise gives no sign
    // it did anything. Persisted server-side (survives reloads/polls) so it stays visible.
    const retriedLink=it.retried_to&&data.ui?`${data.ui}/namespaces/default/workflows/${encodeURIComponent(it.retried_to)}`:null;
    const retried=it.retried_to?`<div class="bretried">✓ retried as ${retriedLink?`<a href="${retriedLink}" target="_blank" rel="noopener">${esc(it.retried_to)}</a>`:esc(it.retried_to)} — see it under Running/Awaiting/Finished above</div>`:'';
    // The card only has room for a clipped preview — clicking it (or "Read full result") opens
    // the full, comfortably-laid-out text in a modal instead of squinting at a cramped 3-line box.
    const truncated=(it.outcome||"").endsWith("…");
    const statusCls=it.verified===true?'ok':(failed?'bad':(it._needs?'warn':''));
    const wsc=it.workstream?wsChip(it.workstream):wsSuggestChip(it.chat_key, it.ws_suggest, true);
    // Alerts (needs/advisory/in-place) sit above; everything else is a LABELLED row so each fact says
    // what it is — a bare row of chips never did.
    const chips=[needs,handled,advisory,inplace].filter(Boolean).join('');
    const prow=(k,v)=>v?`<div class="bp"><div class="bk">${k}</div><div class="bv">${v}</div></div>`:'';
    const tk=ticketChips(it.tickets);
    const props=[prow('Tickets',tk),prow('Workstream',wsc),prow('Run',[stage,famChip(it),it.scheduled?'<span class="bchip">scheduled</span>':''].filter(Boolean).join('')),
      prow('Model',model),prow('Repo',repo),prow('Source',archived)].join('');
    // A tone per column for the card's left rail, and `fresh` only on a card this tab has not
    // painted before: the board REBUILDS on every change, so an entrance on every card would
    // replay the whole board each time one run moved.
    const tone=it._needs?'t-needs':askApprove||askClarify?'t-wait':live?'t-live':it.verified===true?'t-ok':'t-done';
    const fresh=BOARD_SEEN.size&&!BOARD_SEEN.has(it.id)?' fresh':'';
    return `<div class="bcard ${tone}${fresh} ${failed?'failed':''}" data-run="${esc(it.id)}"${famRoot(it)?` data-fam="${esc(famRoot(it))}"`:''}>
      <div class="bhead"><div class="btop"><span class="bcap">${esc(it.cap||'—')}</span>${risk}</div>
      <div class="bstatus${live?' live':''}"><span class="bdot ${statusCls}"></span>${esc(sub)}${live?'<span class="bell"><i>.</i><i>.</i><i>.</i></span>':''}</div></div>
      <div class="bchips">${chips}</div>
      ${props?`<div class="bprops">${props}</div>`:''}
      ${sug?`<div class="bhint">Suggested: <b>${ACT_LABEL[sug.act]}</b>${sug.why?` &mdash; ${esc(sug.why)}`:''}</div>`:''}
      ${hint?`<div class="bhint">${esc(hint)}</div>`:''}
      ${askApprove&&it.risk_reason?`<div class="bhint">why: ${esc(it.risk_reason)}</div>`:''}
      ${it.outcome?`${hint?'<div class="boutlabel">Result</div>':''}<div class="bout ${truncated?'clip':''}" data-expand="${esc(it.id)}" title="Click to read the full result">${renderMD(it.outcome)}</div>${truncated?`<div class="bmore" data-expand="${esc(it.id)}">Read full result →</div>`:''}`:''}
      ${retried}
      ${askClarify?`${it.question?`<div class="bquestion">&#10022; ${esc(it.question)}</div>`:''}<div class="bclarify"><input type="text" data-clarinput="${esc(it.id)}" placeholder="Type your answer to continue…" /><button class="btn approve sm" data-clarify="${esc(it.id)}">Send</button></div>`:''}
      ${askApprove?gateBlock(it):''}
      ${it._needs?`<div class="bapprove">${it.no_retry?'':`<button class="btn approve sm${sugCls('retry')}" data-retry="${esc(it.id)}">${it.retried_to?'Retry again':'Retry'}</button>`}<button class="btn accept sm" data-accept="${esc(it.id)}" title="The result is good and the automated check was wrong. Counts against the judge, and later runs reuse this run's approach.">${ACT_LABEL.wrong}</button><button class="btn decline sm${sugCls('seen')}" data-dismiss="${esc(it.id)}" title="You've read it and there is nothing to do. Records no opinion on the result or the judge.">${ACT_LABEL.seen}</button></div>`:''}
      <div class="bfoot"><span class="bwhen" title="${esc(it.end?`finished ${it.end} \u00b7 started ${it.start||'?'}`:`started ${it.start||'?'}`)}">${esc(shortWhen(it.end||it.start))}</span>${it.status==="RUNNING"&&!it._needs?`<button class="btn danger sm" data-terminate="${esc(it.id)}" title="hard-stop this run now — no cleanup, the card moves to Finished">Terminate</button>`:''}<a href="#" class="bdebug" data-debug="${esc(it.id)}" title="attempts, verify critiques, transcript, failure reason"><span class="bdeco">🔍 </span>Debug</a>${it.chat_key?`<a href="#" data-openchat="${esc(it.chat_key)}" title="open this run's conversation">Chat</a><a href="#" data-wsassign="${esc(it.chat_key)}" data-wscur="${esc(it.workstream?it.workstream.id:'')}" title="file this run's chat under a workstream">${it.workstream?'Move':'+ Workstream'}</a>`:''}${link?`<a href="${link}" target="_blank" rel="noopener">Temporal<span class="bdeco"> ↗</span></a>`:''}</div>
    </div>`;
  };
  // An empty column says what its emptiness MEANS: nothing waiting on you is good news, and a
  // bare "none" read the same in all four.
  const EMPTY={wait:"nothing waiting on you", run:"nothing running", needs:"all clear", done:"nothing finished yet"};
  const col=(title,items,cls,tip)=>`<div class="bcol bc-${cls}${items.length?'':' empty'}">
    <div class="bcolhead ${cls}" title="${tip}">${title} <span class="bcount">${items.length}</span></div>
    ${items.map(card).join("") || `<p class="memempty bempty">${EMPTY[cls]||"none"}</p>`}</div>`;
  el.innerHTML=`
    ${boardHead("Live Temporal runs, refreshed automatically.")}
    ${wsFilterBar(data.items||[])}
    <div class="board">
      ${col("Awaiting you",cols.waiting,"wait","paused mid-flight — approve, deny, or answer the clarification")}
      ${col("Running",cols.running,"run","in flight now")}
      ${col("Needs a look",cols.needs,"needs","finished or died needing a look — your decision files the card under Finished")}
      ${col("Finished",cols.done,"done","done, with each card's verify verdict")}
    </div>`;
  // Seeded on the first paint (so opening the tab animates nothing), then grows with each card.
  (data.items||[]).forEach(it=>BOARD_SEEN.add(it.id));
  loadBoardHealth();
  wireBoardHead(el);
  wireWorkstreams(el, ()=>loadBoard());
  wireFamilies(el);
  el.querySelectorAll("[data-plan]").forEach(x=>x.addEventListener("click",e=>{ e.preventDefault(); openPlanModal(byId[x.dataset.plan]); }));
  el.querySelectorAll("[data-approve]").forEach(b=>b.addEventListener("click",()=>boardSignal(b.dataset.approve,true,b.dataset.rev)));
  el.querySelectorAll("[data-deny]").forEach(b=>b.addEventListener("click",()=>boardSignal(b.dataset.deny,false,b.dataset.rev)));
  el.querySelectorAll("[data-clarify]").forEach(b=>b.addEventListener("click",()=>boardClarify(b.dataset.clarify,b)));
  el.querySelectorAll("[data-clarinput]").forEach(i=>i.addEventListener("keydown",e=>{
    if(e.key==="Enter"){ e.preventDefault(); const b=byData(el,"data-clarify",i.dataset.clarinput); if(b) boardClarify(i.dataset.clarinput,b); }
  }));
  el.querySelectorAll("[data-retry]").forEach(b=>b.addEventListener("click",()=>needsYouRetry(b.dataset.retry,b)));
  el.querySelectorAll("[data-accept]").forEach(b=>b.addEventListener("click",()=>needsYouAccept(b.dataset.accept,b)));
  el.querySelectorAll("[data-dismiss]").forEach(b=>b.addEventListener("click",()=>needsYouDismiss(b.dataset.dismiss)));
  el.querySelectorAll("[data-terminate]").forEach(b=>b.addEventListener("click",()=>boardTerminate(b.dataset.terminate,b)));
  el.querySelectorAll("[data-expand]").forEach(x=>x.addEventListener("click",e=>{ e.preventDefault(); openCardModal(byId[x.dataset.expand], data.ui); }));
  el.querySelectorAll("[data-debug]").forEach(a=>a.addEventListener("click",e=>{ e.preventDefault(); const it=byId[a.dataset.debug]; openRunDebug(a.dataset.debug, it&&it.cap, data.ui); }));
  el.querySelectorAll("[data-openchat]").forEach(a=>a.addEventListener("click",async e=>{
    e.preventDefault();
    const key=a.dataset.openchat;
    // The board card's chat_key IS the chat thread id for unattended runs (board: gh-issue-N,
    // schedule: chat-<sid>). Confirm the thread exists, then open it (which switches to the
    // Chat tab and refreshes the sidebar).
    let chat; try { chat=await (await fetch("/api/chats/get?id="+encodeURIComponent(key))).json(); } catch(err){ chat=null; }
    if(chat&&chat.id) openChat(key);
    else toast("No conversation was recorded for this run.");
  }));
  focusPendingRun();
}
async function loadBoardHealth(){
  const box=document.getElementById("board-health");
  if(!box) return;
  let d;
  try { d=await (await fetch("/api/board-health")).json(); } catch(e){ return; }
  const h=d.health; if(!h) return;
  const dot=(ok,label,title)=>`<span class="hchip ${ok?'ok':'bad'}" title="${esc(title||'')}">${ok?'●':'○'} ${esc(label)}</span>`;
  const poll=h.board_poll||{}, reaper=h.reaper||{};
  const bits=[dot(h.connected,"Temporal","worker + server connection")];
  if(h.board_enabled){
    bits.push(dot(poll.exists && !poll.paused, "Board poll",
      poll.last_run?("last poll "+shortWhen(poll.last_run)):"no recent poll"));
    bits.push(dot(reaper.exists && !reaper.paused, "Reaper",
      reaper.last_run?("last sweep "+shortWhen(reaper.last_run)):"stuck-card sweeper"));
  }
  // Spend observability (from the audit log) — today's and all-time cost.
  const c=d.costs||{};
  const today=new Date().toLocaleDateString("sv");   // YYYY-MM-DD, local like the trail's own days
  const ck=c.checks||{}, ckToday=(ck.by_day&&ck.by_day[today])||0;
  const runsToday=(c.by_day&&c.by_day[today])||0;
  bits.push(`<span class="hchip" title="notional API-equivalent spend today: $${runsToday.toFixed(2)} on runs, $${ckToday.toFixed(2)} on checks (routing, judging, supervising, memory)">$ ${(runsToday+ckToday).toFixed(2)} today</span>`);
  bits.push(`<span class="hchip" title="notional API-equivalent spend, all runs in the audit log">$ ${(c.total_usd||0).toFixed(2)} total on runs</span>`);
  if(ck.total_usd) bits.push(`<span class="hchip" title="routing, judging, supervising and memory calls; only the last ${ck.keep_days} days are kept">$ ${ck.total_usd.toFixed(2)} on checks</span>`);
  const b=c.budget||{};
  if(b.hard_tokens||b.hard_usd)
    bits.push(`<span class="hchip" title="per-run hard budget ceiling">budget: ${b.hard_tokens?b.hard_tokens+' tok':''}${b.hard_usd?(' $'+b.hard_usd):''}/run</span>`);
  const html=`<div class="healthstrip">${bits.join("")}</div>`;
  // Skip the repaint only when unchanged AND the strip is already painted — a full board
  // rebuild recreates an EMPTY #board-health, so we must repaint into it even if the html
  // string matches the last one.
  if(html===_healthSig && box.innerHTML) return;
  _healthSig=html;
  box.innerHTML=html;
}
/* The gate card's plan and its decision. The board offers Approve/Deny for a run whose reader
   may have no chat at all — an API-submitted web-* run never gets one, because the browser owns
   chat creation — so this is frequently the ONLY surface the decision is made on. It therefore
   has to show what is being decided: the plan, the critic's concerns, and which model wrote it.
   It carried the buttons without the plan (measured on web-0d73ed71), which is a one-click
   approval of an unread write. Mirrors the chat gate's one hard rule too: a plan made only of
   questions proposes no operations, so there is nothing to approve and the button is disabled
   rather than offering a blind yes. */
function gateBlock(it){
  const plan=(it.plan||"").trim();
  const {questions, rest}=splitPlanQuestions(plan);
  const cs=(it.plan_concerns||[]).filter(c=>c&&String(c).trim());
  const by=it.plan_model?` · by ${esc(String(it.plan_model).split("/").pop())}`:'';
  let h='';
  if(rest) h+=`<div class="boutlabel">Plan${by}</div>`
           +`<div class="bout clip" data-plan="${esc(it.id)}" title="Click to read the whole plan">${renderMD(rest)}</div>`
           +`<div class="bmore" data-plan="${esc(it.id)}">Read the whole plan →</div>`;
  else if(!plan) h+=`<div class="bhint">⚠ No plan preview is available for this run — approving runs it blind.</div>`;
  if(questions.length) h+=`<div class="bquestion">&#10022; ${questions.map(q=>esc(q)).join("<br>")}</div>`;
  if(cs.length) h+=`<div class="bhint" data-plan="${esc(it.id)}">⚠ ${cs.length} concern${cs.length>1?'s':''} with this plan — click to read ${cs.length>1?'them':'it'}.</div>`;
  // A plan that is only questions has nothing concrete to approve; the chat gate disables
  // Approve for exactly this case, and a board that still offered it would be the softer door.
  const dis=(questions.length&&!rest)?` disabled title="This plan only asks a question — it proposes no operations. Answer it in the run's chat, or deny."`:'';
  const rev=it.plan_revisions==null?'':` data-rev="${esc(String(it.plan_revisions))}"`;
  return h+`<div class="bapprove"><button class="btn approve sm" data-approve="${esc(it.id)}"${rev}${dis}>Approve</button>`
          +`<button class="btn decline sm" data-deny="${esc(it.id)}"${rev}>Deny</button></div>`;
}
/* The whole plan, rendered straight from the card's own data. openCardModal can't serve this:
   it fetches /api/board/full, which refuses a RUNNING run — and a gate card is always RUNNING. */
function openPlanModal(it){
  if(!it) return;
  const modal=document.getElementById("cardModal"), title=document.getElementById("cardModalTitle"),
        body=document.getElementById("cardModalBody");
  const by=it.plan_model?' · written by '+esc(String(it.plan_model).split("/").pop()):'';
  title.innerHTML=`<b>${esc(it.cap||'—')}</b> · plan awaiting your approval<br>${esc(it.id)}${it.repo?' · repo: '+esc(it.repo):''}${by}`;
  const cs=(it.plan_concerns||[]).filter(c=>c&&String(c).trim());
  const con=cs.length?`<div class="modalHint">⚠ ${cs.length} concern${cs.length>1?'s':''} with this plan`
      +`<ul>${cs.map(c=>`<li>${renderMD(String(c).trim())}</li>`).join("")}</ul></div>`:'';
  body.innerHTML=con+`<div class="result">${renderMD(it.plan||"(no plan preview was produced — approving runs it blind)")}</div>`;
  modal.hidden=false;
}
async function boardSignal(id, ok, rev){
  // A swallowed failure here is the worst of the set: the run stays parked at its gate while
  // the repaint tells you it was released, and the next thing anyone sees is a run that "hung".
  // `rev` is the plan round this card painted — the workflow refuses the decision (409) if the
  // plan moved on since (OttoWorkflow.decide).
  const revision=(rev===undefined||rev==="") ? null : Number(rev);
  await postOr("/api/wf/signal",{id,signal:"approve",value:ok,revision},
               ok?"approving this run":"declining this run");
  loadBoard(true);
}
// Answer an awaiting-clarification run straight from the board. Sends the provide_clarification
// signal (same one the chat's clarify card uses) so a run paused mid-flight can be unblocked
// without hunting for its originating chat — the board is often where it's noticed first, and
// an interactive web-* run has no chat_key / "Open conversation" link back.
async function boardClarify(id, btn){
  const card=btn.closest(".bcard");
  const input=card&&byData(card,"data-clarinput",id);
  const answer=(input&&input.value||"").trim();
  if(!answer){ if(input) input.focus(); return; }
  btn.disabled=true; btn.textContent="Sending…"; if(input) input.disabled=true;
  try { await postJSON("/api/wf/signal",{id,signal:"clarify",value:answer}); }
  catch(e){ btn.disabled=false; btn.textContent="Send"; if(input) input.disabled=false; toast("Couldn't send the answer: "+e.message); return; }
  loadBoard(true);   // repaint: the run leaves "Awaiting your input" and resumes under Running
}
/* "Needs a look" card actions (#116): a dead/unverified run has no other way to act on it from
   Otto itself — Retry re-submits the same request as a brand-new run (fresh routing,
   verification, and approval gate). Every button FILES the card under Finished with the decision
   on it, never removes it: a card that vanished left no sign of which button was pressed. */
async function needsYouRetry(id,btn){
  if(btn){ btn.disabled=true; btn.textContent="Retrying…"; }
  try { await postJSON("/api/needs-you/retry",{id}); }
  catch(e){ toast("Couldn't retry: "+e.message); if(btn){ btn.disabled=false; btn.textContent="Retry"; } return; }
  loadBoard(true);   // repaint: the retried run appears under Running with its new id
}
// Parent and children often sit in different columns, so hovering a family chip dims every other card.
function wireFamilies(el){
  const board=el.querySelector(".board"); if(!board) return;
  const members=root=>[...board.querySelectorAll(".bcard[data-fam]")].filter(c=>c.dataset.fam===root);
  board.querySelectorAll("[data-famchip]").forEach(ch=>{
    const root=ch.dataset.famchip;
    ch.addEventListener("mouseenter",()=>{ board.classList.add("famhi"); members(root).forEach(c=>c.classList.add("famon")); });
    ch.addEventListener("mouseleave",()=>{ board.classList.remove("famhi"); members(root).forEach(c=>c.classList.remove("famon")); });
    const jump=e=>{
      e.preventDefault();
      const own=ch.closest(".bcard"), fam=members(root);
      const target=own&&own.dataset.run===root?fam.find(c=>c!==own):byData(board,"data-run",root,".bcard");
      if(!target) return toast("That run isn't shown on the board right now (scrolled out of the window or filtered out).");
      target.scrollIntoView({block:"center",behavior:"smooth"});
      target.classList.remove("famflash"); void target.offsetWidth; target.classList.add("famflash");
    };
    ch.addEventListener("click",jump);
    ch.addEventListener("keydown",e=>{ if(e.key==="Enter"||e.key===" ") jump(e); });
  });
}
async function boardTerminate(id,btn){
  if(!await askConfirm("Terminate this run? It stops immediately — no cleanup, no result — and the card moves to Finished. This can't be undone (you can Retry the same request later from the audit trail).",{ok:"Terminate",danger:true})) return;
  if(btn){ btn.disabled=true; btn.textContent="Terminating…"; }
  try { await postJSON("/api/wf/terminate",{id}); }
  catch(e){ toast("Couldn't terminate: "+e.message); if(btn){ btn.disabled=false; btn.textContent="Terminate"; } return; }
  loadBoard(true);
}
/* "Judge was wrong" and "Mark as seen" are opposite records: the first is the one label Otto can't
   produce for itself (scorecard false-fail rate + solutions) and can't be undone, so it asks. */
async function needsYouAccept(id,btn){
  if(!await askConfirm("Record that the judge was wrong? This says the result is good: it counts against the judge, and later runs reuse this run's approach. It can't be undone. If you only want the card out of the way, use Mark as seen.",{ok:ACT_LABEL.wrong})) return;
  if(btn){ btn.disabled=true; btn.textContent="Saving\u2026"; }
  try { await postJSON("/api/needs-you/accept",{id}); }
  catch(e){ toast("Couldn't record that: "+e.message); if(btn){ btn.disabled=false; btn.textContent=ACT_LABEL.wrong; } return; }
  loadBoard(true);
}
async function needsYouDismiss(id){
  if(!await askConfirm("Mark this run as seen? The card moves to Finished. It records no opinion on the result.",{ok:ACT_LABEL.seen})) return;
  if(!await postOr("/api/needs-you/dismiss",{id},"marking this run as seen")) return;
  loadBoard(true);
}
/* Card detail modal: a board card only has room for a clipped 2-3 line preview (illegible for
   anything but the shortest results) — clicking it fetches the run's FULL, untruncated result
   (not shipped in the polled /api/board list to keep that endpoint light) and shows it laid out
   like a chat message. */
function closeCardModal(){ _dbgStop(); document.getElementById("cardModal").hidden=true; }
async function openCardModal(it,ui){
  if(!it) return;
  _dbgStop();
  const modal=document.getElementById("cardModal"), title=document.getElementById("cardModalTitle"),
        body=document.getElementById("cardModalBody");
  const link=ui?`${ui}/namespaces/default/workflows/${encodeURIComponent(it.id)}/${encodeURIComponent(it.run_id)}/history`:null;
  title.innerHTML=`<b>${esc(it.cap||'—')}</b><br>${esc(it.id)}${it.repo?' · repo: '+esc(it.repo):''}${link?` · <a href="${link}" target="_blank" rel="noopener">Temporal ↗</a>`:''}`;
  const hint=it._needs?(it.no_retry?SPRINT_HINT:NEEDS_HINT[it._needs]||NEEDS_HINT[it.needs_human]):null;
  body.innerHTML=(hint?`<div class="modalHint">⚠ ${esc(hint)}</div>`:'')+spinHTML();
  modal.hidden=false;
  let r;
  try { r=await (await fetch("/api/board/full?id="+encodeURIComponent(it.id))).json(); }
  catch(e){ body.innerHTML=(hint?`<div class="modalHint">⚠ ${esc(hint)}</div>`:'')+`<p class="err">Couldn't load the full result (${esc(e.message)}).</p>`; return; }
  const hintHtml=hint?`<div class="modalHint">⚠ ${esc(hint)}</div>`:'';
  if(r.error){ body.innerHTML=hintHtml+`<p class="err">${esc(r.error)}</p>`; return; }
  if(r.status==="RUNNING"){ body.innerHTML=hintHtml+`<p class="sub">Still running — the full result isn't available until it finishes.</p>`; return; }
  body.innerHTML=hintHtml+`<div class="result">${renderMD(r.result||"(no output)")}</div>`;
}
// Run-detail debug drawer (#96): one place to see WHY a run did what it did — every verify
// attempt with its critique, the compacted execution transcript (tool calls + results), model/
// backend/fallback, and the terminal reason. Reuses the cardModal shell; all data from
// /api/run/detail (audit + content logs + transcripts — works even after the workflow is gone).
function _dbgLineHtml(l){
  const cls=/^tool_use/.test(l)?"tu":(/^tool_result/.test(l)?"tr":(/^thinking:/.test(l)?"th":"as"));
  return `<span class="${cls}">${esc(l)}\n</span>`;   // newline INSIDE the span, so a hidden line leaves no gap
}
function _dbgTraceHtml(a){
  const events=a.events||[];
  const note=(a.thinking_hidden&&!events.some(l=>/^thinking:/.test(l)))
    ?`<div class="sub dbgthnote">Thinking isn't exposed for this attempt — the Claude CLI sent it empty.</div>`:'';
  if(!events.length) return note+`<div class="dbgtrace" data-dbgtrace="${a.attempt}"></div>`
    +`<div class="sub" data-dbgempty>${a.live?'Waiting for the first event…':'No transcript captured (already swept, or the attempt never started).'}</div>`;
  return note+`<div class="dbgtrace" data-dbgtrace="${a.attempt}">`+events.map(_dbgLineHtml).join("")+`</div>`;
}
// One run's stage breakdown, from the audit trail (issue #129) — the same `_times` map the
// live board chip reads, but PERSISTED, so it is still here after the Temporal execution has
// aged out. A stage whose span never closed is shown as open rather than dropped: RUN and
// DELIVER close after the last audit write, so "open" is the honest reading, not missing data.
function _dbgStagesHtml(times, order){
  const names=Object.keys(times||{});
  if(!names.length) return "";
  const rank=s=>{ const i=(order||[]).indexOf(s); return i<0?999:i; };
  names.sort((a,b)=>rank(a)-rank(b)||a.localeCompare(b));
  const fmt=ms=>ms<10000?(ms/1000).toFixed(1)+"s":(ms<60000?Math.round(ms/1000)+"s"
              :Math.floor(ms/60000)+"m "+Math.round((ms%60000)/1000)+"s");
  const closed=names.filter(n=>times[n]&&times[n].dur!=null);
  const max=Math.max(1,...closed.map(n=>times[n].dur));
  return `<div class="dbgsec">stage timings</div><div class="dbgmeta">`+names.map(n=>{
    const t=times[n]||{};
    if(t.dur==null) return `<span class="k" title="this span never closed">${esc(n)} · open</span>`;
    return `<span class="k" title="${Math.round(100*t.dur/max)}% of the longest stage">${esc(n)} · ${fmt(t.dur)}</span>`;
  }).join(" &nbsp;·&nbsp; ")+`</div>`;
}
// Live refresh (#164): while the run is in flight the drawer polls — the live attempt by cursor
// (only new lines are appended, so an expanded section and scroll survive), the run otherwise.
let DBG_STOP=null, DBG_GEN=0;
function _dbgStop(){ DBG_GEN++; if(DBG_STOP){ DBG_STOP(); DBG_STOP=null; } }
function _dbgThinkingOn(){ try { return localStorage.getItem("ottoDbgThinking")==="1"; } catch(e){ return false; } }
async function openRunDebug(wid, capLabel, ui){
  if(!wid) return;
  _dbgStop();
  const gen=DBG_GEN;
  const modal=document.getElementById("cardModal"), title=document.getElementById("cardModalTitle"),
        body=document.getElementById("cardModalBody");
  const link=ui?`${ui}/namespaces/default/workflows/${encodeURIComponent(wid)}/history`:null;
  title.innerHTML=`<b>${esc(capLabel||'run')}</b> · debug<br>${esc(wid)}${link?` · <a href="${link}" target="_blank" rel="noopener">Temporal ↗</a>`:''}`;
  body.innerHTML=spinHTML();
  modal.hidden=false;
  let r;
  try { r=await (await fetch("/api/run/detail?id="+encodeURIComponent(wid))).json(); }
  catch(e){ body.innerHTML=`<p class="err">Couldn't load run detail (${esc(e.message)}).</p>`; return; }
  if(gen!==DBG_GEN) return;
  // A dead worker leaves an attempt that looks live on disk forever; only Temporal can say.
  const wfEnded=async()=>{ const st=await (await fetchT("/api/wf?id="+encodeURIComponent(wid))).json();
    return st.state==="unreachable"?null:(st.state==="done"||st.state==="failed"); };
  let ended=false, ticks=0;
  if(r.found&&r.attempts.some(a=>a.live)){ try { ended=!!(await wfEnded()); } catch(e){} }
  if(gen!==DBG_GEN) return;
  _dbgRender(body, r, null, ended);
  if(ended) return;
  let live=r.found?r.attempts.find(a=>a.live):null;
  const rerender=async()=>{
    const d=await (await fetch("/api/run/detail?id="+encodeURIComponent(wid))).json();
    if(gen!==DBG_GEN) return;
    const open=new Set([...body.querySelectorAll(".dbgatt.open")].map(x=>x.dataset.att)), top=body.scrollTop;
    _dbgRender(body, d, open, ended);
    body.scrollTop=top;
    r=d; live=d.found?d.attempts.find(a=>a.live):null;
  };
  DBG_STOP=poll(async()=>{
    if(gen!==DBG_GEN || modal.hidden){ _dbgStop(); return POLL_SKIP; }
    if(live && ++ticks%5===0){
      const e=await wfEnded();
      if(gen!==DBG_GEN) return POLL_SKIP;
      if(e){ ended=true; await rerender(); _dbgStop(); return true; }
    }
    if(live){
      const ev=await (await fetch(`/api/run/events?id=${encodeURIComponent(wid)}&attempt=${live.attempt}&since=${live.events_next}`)).json();
      if(gen!==DBG_GEN) return POLL_SKIP;
      if(!ev.found) return false;
      if(ev.events.length){
        const tr=body.querySelector(`[data-dbgtrace="${live.attempt}"]`);
        if(tr){
          const pinned=tr.scrollTop+tr.clientHeight>=tr.scrollHeight-24;
          tr.insertAdjacentHTML("beforeend", ev.events.map(_dbgLineHtml).join(""));
          if(pinned) tr.scrollTop=tr.scrollHeight;
          const empty=tr.parentNode.querySelector("[data-dbgempty]"); if(empty) empty.remove();
        }
        live.events_next=ev.next;
      }
      if(!ev.live || ev.newer) await rerender();   // attempt finished (verdict, cost) or a new one began
      return true;
    }
    // Between attempts, or before the first: only Temporal knows whether the run is still going.
    const e=await wfEnded();
    if(gen!==DBG_GEN) return POLL_SKIP;
    if(e===null) return false;
    if(e){ ended=true; await rerender(); _dbgStop(); return true; }
    await rerender();
    return true;
  }, 3000);
}
// Every run of the same ticket (reviews, QA, fixes, re-runs), oldest first; a row opens that run.
function _dbgStoryHtml(st, wid){
  if(!st||st.wids.length<2) return "";
  const cls={pass:"pass",fail:"fail",needs_human:"fail",denied:"fail"};
  const words=s=>s.closing&&s.reason?s.reason:s.state;
  const h=st.headline;
  return `<div class="dbgsec">whole ticket · ${st.wids.length} runs${st.cost_usd?` · $${st.cost_usd.toFixed(2)}`:''}</div>
    <div class="dbgnow"><b>Now: ${esc(h.text)}</b> (${esc(h.label)})${h.detail?`<br>${esc(h.detail)}`:''}</div>
    <div class="dbgstory">`+st.steps.map(s=>
      `<button type="button" class="dbgstep${s.wid===wid?' on':''}" data-dbgwid="${esc(s.wid)}" title="${esc(s.detail||s.wid)}">
        <span class="when">${esc((s.at||"").slice(5,16).replace("T"," "))}</span><span class="what">${esc(s.label)}</span>
        <span class="dbgverd ${cls[s.state]||"none"}">${esc(words(s).replaceAll("_"," "))}</span></button>`).join("")+`</div>`;
}
function _dbgRender(body, r, openSet, ended){
  if(r.found&&ended) r.attempts.forEach(a=>{ a.live=false; });
  if(!r.found){ body.innerHTML=`<p class="sub">No audit record found for this run yet.</p>`; return; }
  const meta=[];
  if(r.cap) meta.push(`<span class="k">${esc(r.cap)}</span>${r.risk?' · '+esc(r.risk):''}`);
  if(r.repo) meta.push(`repo: <span class="k">${esc(r.repo)}</span>`);
  const done=r.attempts.filter(a=>!a.live&&!a.plan);
  if(r.needs_human) meta.push(`status: <span class="k" style="color:var(--warn)">needs human — ${esc(r.needs_human)}</span>`);
  else if(r.attempts.some(a=>a.live)) meta.push(`status: <span class="k">running</span>`);
  else if(done.length) { const v=done[done.length-1].verified; meta.push(`status: <span class="k">${v===true?'verified':(v===false?'completed (unverified)':'done')}</span>`); }
  const totCost=r.attempts.reduce((s,a)=>s+(a.cost_usd||0),0), nAtt=r.attempts.filter(a=>!a.plan).length;
  meta.push(`${nAtt} attempt${nAtt===1?'':'s'}`+(totCost?` · $${totCost.toFixed(2)}`:''));
  meta.push(`<label class="dbgthtoggle" title="Model reasoning between tool calls — verbose"><input type="checkbox" data-dbgthink${_dbgThinkingOn()?' checked':''}> show thinking</label>`);
  const hint=r.needs_human?(NEEDS_HINT[NEEDS_LABEL[r.needs_human]]||NEEDS_HINT[r.needs_human]):null;
  const atts=r.attempts.map(a=>{
    const v=a.live?'<span class="dbgverd live">● live</span>'
      :a.plan?'<span class="dbgverd none">plan</span>'
      :(a.verified===true?'<span class="dbgverd pass">✓ verify pass</span>'
      :(a.verified===false?'<span class="dbgverd fail">✗ verify fail</span>':'<span class="dbgverd none">no verify</span>'));
    const fb=a.fallback_from?` · <span title="${esc((a.fallback_reason||'')+(a.fallback_detail?` (${a.fallback_detail})`:''))}">${esc((a.fallback_from||'').split('/').pop())} ⇢ ${esc((a.model||'').split('/').pop())}</span>`:(a.model?` · ${esc((a.model||'').split('/').pop())}`:'');
    const dur=a.duration_s!=null?` · ${a.duration_s}s`:'';
    const cost=a.cost_usd?` · $${(a.cost_usd).toFixed(2)}`:'';
    const isOpen=openSet?openSet.has(String(a.attempt)):(a.verified===false||a.live);   // failed + live expanded by default
    return `<div class="dbgatt${isOpen?' open':''}" data-att="${a.attempt}"><div class="dbgatt-h" data-dbgtoggle>
        <span class="an">${a.plan?'plan preview':'attempt '+a.attempt}</span>${v}<span>${fb}${dur}${cost}${a.backend?' · '+esc(a.backend):''}</span>
      </div><div class="dbgbody">
        ${a.critique?`<div class="dbgsec">verify critique</div><div class="dbgcrit">${esc(a.critique)}</div>`:''}
        <div class="dbgsec">${a.plan?'plan':'execution'} transcript</div>${_dbgTraceHtml(a)}${a.events_truncated?'<div class="sub">(transcript truncated)</div>':''}
        ${a.result?`<div class="dbgsec">attempt result</div><div class="dbgresult">${esc((a.result||'').slice(0,4000))}</div>`:''}
      </div></div>`;
  }).join("");
  body.classList.toggle("dbgthink", _dbgThinkingOn());
  body.innerHTML=(hint?`<div class="modalHint">⚠ ${esc(hint)}</div>`:'')
    +`<div class="dbgmeta">${meta.join(" &nbsp;·&nbsp; ")}</div>`
    +_dbgStoryHtml(r.story, r.wid)
    +_dbgStagesHtml(r.times, r.stage_order)
    +(r.request?`<div class="dbgsec">request</div><div class="dbgresult" style="margin-bottom:14px">${esc((r.request||'').slice(0,2000))}</div>`:'')
    +(r.terminal&&r.terminal.detail?`<div class="dbgsec">terminal detail</div><div class="dbgresult" style="margin-bottom:14px">${esc((r.terminal.detail||'').slice(0,2000))}</div>`:'')
    +(atts||`<p class="sub">No attempts recorded yet — the run is still in flight, or it ended before executing.</p>`);
  body.querySelectorAll("[data-dbgtoggle]").forEach(h=>h.addEventListener("click",()=>h.closest(".dbgatt").classList.toggle("open")));
  enhanceToggles(body,"[data-dbgtoggle]",".dbgatt","open");
  body.querySelectorAll("[data-dbgwid]").forEach(b=>b.addEventListener("click",()=>openRunDebug(b.dataset.dbgwid,null,null)));
  const th=body.querySelector("[data-dbgthink]");
  if(th) th.addEventListener("change",()=>{
    try { localStorage.setItem("ottoDbgThinking", th.checked?"1":"0"); } catch(e){}
    body.classList.toggle("dbgthink", th.checked);
  });
}
document.getElementById("cardModalClose").addEventListener("click",closeCardModal);
document.getElementById("cardModal").addEventListener("click",e=>{ if(e.target.id==="cardModal") closeCardModal(); });
document.addEventListener("keydown",e=>{ if(e.key==="Escape" && !document.getElementById("cardModal").hidden) closeCardModal(); });
