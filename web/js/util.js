"use strict";
/* Shared primitives, loaded before every view module below: three or more of them use each
   of these, so a view never has to depend on another view for a formatting helper. */
/* `'` is escaped too: the tree happens to quote every attribute with `"`, so a single quote was
   safe by coincidence rather than by rule — one single-quoted attribute would have broken out. */
function esc(s){ return (s||"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c])); }
/* The one loading placeholder: every view and modal that awaits a fetch paints THIS, never a
   "loading…" line - eleven sites each wrote their own and half of them were plain text. */
function spinHTML(){ return `<div class="pageSpin"><span class="spin"></span></div>`; }

/* Every /api/* call needs the login cookie (#217). One interceptor rather than ~50 call sites:
   a 401 means the same thing wherever it lands, and logged out every tab is dead, so it raises
   one full-page login screen instead of each view's error. Not dismissible: nothing behind it works. */
const _rawFetch=window.fetch.bind(window);
window.fetch=async (...a)=>{
  const res=await _rawFetch(...a);
  if(res.status===401 && String(a[0]).includes("/api/")) showLoggedOut();
  return res;
};
function showLoggedOut(){
  if(document.getElementById("loginOverlay")) return;
  const el=document.createElement("div");
  el.className="modalOverlay loginOverlay"; el.id="loginOverlay";
  el.innerHTML=`<div class="modalBox loginBox">
    <div class="modalHead"><div class="modalTitle"><b>Log in to Otto</b></div></div>
    <div class="modalBody">
      <p style="margin:0 0 14px">In a terminal in Otto's folder, run <code>./run.sh login</code> and open the link it prints.</p>
      <form class="aform" id="loginForm" autocomplete="on">
        <label for="loginToken">Or paste the token from <code>data/.api/token</code></label>
        <input type="password" id="loginToken" name="password" autocomplete="current-password" required>
        <div class="loginErr" id="loginErr" role="alert"></div>
        <button type="submit" class="btn approve">Log in</button>
      </form>
    </div></div>`;
  document.body.appendChild(el);
  document.getElementById("loginForm").addEventListener("submit", async e=>{
    e.preventDefault();
    const err=document.getElementById("loginErr");
    err.textContent="";
    try { await postJSON("/login", {token: val("loginToken")}); location.reload(); }
    catch(x){ err.textContent=x.message; }
  });
  document.getElementById("loginToken").focus();
}

function val(id){ return document.getElementById(id).value.trim(); }

/* Find one element by a data-* VALUE, comparing the attribute rather than building a selector.
   Interpolating CSS.escape into a quoted attribute selector is the forbidden form (ui.md, and
   a grep guard in UiAssetLayoutTests): CSS.escape is for IDENTIFIERS
   and injects backslashes a quoted attribute value does not have, so the match silently fails
   the moment a value stops being [a-z0-9-]. Same shape as tabs.js's focusPendingRun.
   `sel` narrows WHICH element type to match — several rows key a textarea and the button that
   saves it on the same attribute, so without it the answer is whichever comes first in the DOM. */
function byData(root, attr, value, sel){
  const els=(root||document).querySelectorAll((sel||"")+"["+attr+"]");
  for(const e of els){ if(e.getAttribute(attr)===value) return e; }
  return null;
}

/* Admin's collapsible sections: the title toggles its .asection.coll, and which ones you left
   open is remembered, so Admin doesn't re-collapse everything on every reload. Shared because a
   section rendered on its own (bench.js) lands after Admin's wiring ran. */
const SECTS="otto.admin.sections";
function sectsRead(){ try{ return JSON.parse(localStorage.getItem(SECTS))||{}; }catch(e){ return {}; } }
function sectsWrite(st){ try{ localStorage.setItem(SECTS,JSON.stringify(st)); }catch(e){} }
function wireSections(root){
  const remembered=sectsRead();
  root.querySelectorAll(".asection.coll[data-sect]").forEach(sec=>{
    if(remembered[sec.dataset.sect]) sec.classList.remove("collapsed");
  });
  enhanceToggles(root,".secttoggle",".asection","collapsed");
  root.querySelectorAll(".secttoggle").forEach(t=>{
    if(t.dataset.sectWired) return;            // idempotent, like enhanceToggles
    t.dataset.sectWired="1";
    t.addEventListener("click",()=>{
      const sec=t.closest(".asection"), st=sectsRead();
      if(!sec.dataset.sect) return;
      const open=!sec.classList.toggle("collapsed");
      if(open) st[sec.dataset.sect]=1; else delete st[sec.dataset.sect];
      sectsWrite(st);
    });
  });
  // A subsection (data-sub) remembers the opposite: which ones you CLOSED, under its own key.
  root.querySelectorAll(".asection[data-sub] > h3 .secttoggle").forEach(t=>{
    if(t.dataset.subWired) return;
    t.dataset.subWired="1";
    t.addEventListener("click",()=>{
      const sec=t.closest(".asection"), k="otto.admin.subclosed";
      let st={}; try{ st=JSON.parse(localStorage.getItem(k))||{}; }catch(e){}
      if(sec.classList.toggle("collapsed")) st[sec.dataset.sub]=1; else delete st[sec.dataset.sub];
      try{ localStorage.setItem(k,JSON.stringify(st)); }catch(e){}
    });
  });
}

/* Make click-only toggles keyboard-operable, in ONE place rather than in the ~20 templates
   that emit them. A <span>/<div> with a click handler is unreachable by keyboard and announces
   as nothing, which is how every collapsible section header on Admin/Events/Jobs/Audit and the
   board's attempt headers were built. Rewriting each template to a <button> would fight the
   flex layouts they sit in, so the affordance is added at bind time instead: role + tabindex
   make it focusable and announced, and Enter/Space forward to the element's existing click
   listeners (delegated ones included, since .click() bubbles).

   `aria-expanded` is synced after the handlers run, not during: several of these toggles are
   bound by delegation on an ancestor, so the class flip happens on the way up and reading it
   inline would report the state the section just left. */
function enhanceToggles(root, sel, box, openClass){
  // `openClass` is the class on `box` meaning EXPANDED. The two conventions in the tree are
  // opposite spellings of one state — `.asection.collapsed` and `.dbgatt.open` — so the
  // inversion lives here rather than at each call site.
  const inverted = openClass==="collapsed";
  (root||document).querySelectorAll(sel).forEach(t=>{
    if(t.dataset.kbd) return;                  // idempotent: renders re-run over live nodes
    t.dataset.kbd="1";
    t.setAttribute("role","button");
    t.setAttribute("tabindex","0");
    const sync=()=>{
      const b=t.closest(box);
      if(!b) return;
      const has=b.classList.contains(openClass);
      t.setAttribute("aria-expanded", String(inverted ? !has : has));
    };
    sync();
    t.addEventListener("click",()=>setTimeout(sync,0));
    t.addEventListener("keydown",e=>{
      if(e.key==="Enter"||e.key===" "){ e.preventDefault(); t.click(); }
    });
  });
}

/* The pill switch: a span, so it carries its own role, state and name. `attrs` is trusted markup;
   `label` is escaped here. */
function switchHTML(on, label, attrs, locked){
  return `<span class="switch${on?" on":""}${locked?" locked":""}" role="switch" tabindex="0" aria-checked="${!!on}"${
    locked?' aria-disabled="true"':""} aria-label="${esc(label)}" ${attrs||""}></span>`;
}
document.addEventListener("keydown",e=>{
  if((e.key!=="Enter" && e.key!==" ") || !e.target.matches(".switch,.riskpill,.htitle")) return;
  e.preventDefault(); if(e.repeat) return;
  e.target.click(); focusAgain(e.target);
});
function setSwitch(s, on){ s.classList.toggle("on",on); s.setAttribute("aria-checked",!!on); }
/* A repaint replaces the control that had focus, and focus falls to <body>. Follow it to its
   replacement: same id, or same class and data-* value. Stops as soon as anything else takes focus. */
let POINTED=0;   // a click anywhere, even on empty space, is the person choosing a new place
document.addEventListener("pointerdown",()=>{ POINTED++; }, true);
function focusAgain(el, tries=30, since=POINTED){
  const at=document.activeElement;
  if(since!==POINTED || (at && at!==document.body && at!==el)) return;
  if(!el.isConnected){
    const host=el.closest("[data-chat]")||el, id=[...host.attributes].find(x=>x.name.startsWith("data-"));
    const twin=el.id ? document.getElementById(el.id)
      : id && [...document.getElementsByClassName(host.classList[0])].find(x=>x.getAttribute(id.name)===id.value);
    if(twin){ (host===el?twin:twin.querySelector("."+el.classList[0])||twin).focus(); return; }
  }
  if(tries) setTimeout(()=>focusAgain(el, tries-1, since), 100);
}

/* Card timestamps: "14:06" today, "29 Jul 14:06" otherwise — the full ISO stays in the title. */
function shortWhen(iso){
  if(!iso) return "";
  const d=new Date(iso); if(isNaN(d)) return iso;
  const t=d.toLocaleTimeString([],{hour:"2-digit",minute:"2-digit"});
  return d.toDateString()===new Date().toDateString() ? t
    : d.toLocaleDateString([],{day:"numeric",month:"short"})+" "+t;
}
function fmtDur(ms){ ms=Math.max(0,ms); if(ms<1000) return Math.round(ms)+" ms"; const s=ms/1000; if(s<60) return s.toFixed(1)+" s"; const m=Math.floor(s/60),r=Math.round(s%60); return m+" m "+r+" s"; }

// Size a textarea to its content, bounded. For the one-per-line code fields: an argv of ten
// lines in a three-line box is a scrollbar the operator has to fight to read what they are
// approving. `scrollHeight` is 0 under `display:none`, so this must run while the field is
// VISIBLE — inside an open modal, never before it is shown (ui.md).
function growArea(el, maxPx){
  if(!el) return;
  const cap=maxPx||320;
  const fit=()=>{ el.style.height="auto"; el.style.height=Math.min(Math.max(el.scrollHeight+2, 96), cap)+"px"; };
  el.addEventListener("input", fit);
  fit();
}

/* THE mutating-request helper. 51 of the 58 POST/DELETE call sites hand-rolled
   `fetch(P,{method:"POST",headers:{…},body:JSON.stringify(…)})` and called `loadX()` on the very
   next line, so a 400 from validation, a 409 from the global pause or a 403 from `_csrf_ok` was
   read as success: the re-render simply painted the old value back and nothing was said. A
   refused write is a NORMAL outcome of a normal click here — the API is unauthenticated by
   design, so every mutating POST is origin-checked and every one of them can be turned down.

   It THROWS rather than returning a sentinel, because a falsy return is exactly what those 51
   sites already ignored. `data.error` is a failure even under 200: two routes answer that way
   (`/api/board/full`, `/api/wf/terminate`) and the client must not have to know which. */
async function postJSON(path, body){
  return _post(path, {"Content-Type":"application/json"}, JSON.stringify(body===undefined ? {} : body));
}

/* One file as the RAW body (`/api/attachments`), its name URI-encoded in a header. Same refusal
   contract as postJSON — it is the same helper underneath. */
async function postFile(path, file, name){
  return _post(path, {"Content-Type": file.type || "application/octet-stream",
                      "X-Filename": encodeURIComponent(name || file.name || "file")}, file);
}

async function _post(path, headers, body){
  let res, data;
  try {
    res = await fetch(path, {method:"POST", headers, body});
  } catch(e){ throw new Error("could not reach Otto — is the server still running?"); }
  try { data = await res.json(); } catch(e){ data = {}; }
  if(!res.ok || data.error){
    // The parsed body rides on the error: a refusal can carry state the caller must act on
    // (a 409 `paused:true` is how the header learns the pause was engaged in another tab), and
    // throwing it away would force that caller back to a hand-rolled fetch.
    const err=new Error(data.error || ("HTTP "+res.status));
    err.status=res.status; err.data=data;
    throw err;
  }
  return data;
}

/* Say that a save was refused, from anywhere, without the caller owning a status element.
   Most of the migrated sites are a switch or a row action with no place to put an inline
   message, and the alternative — staying silent — is the bug. Lives outside <main> (like the
   pause bar and the mascot) so a tab switch mid-request cannot unmount the message.

   `kind` is "err" (default) or "ok". Errors hold ~8s: a refusal is usually a sentence the
   operator has to act on, not a confirmation to glance at. */
function toast(msg, kind){
  const box=document.getElementById("toasts");
  if(!box){ console.error(msg); return; }
  const el=document.createElement("div");
  el.className="toast "+(kind==="ok"?"ok":"err");
  el.setAttribute("role", kind==="ok" ? "status" : "alert");
  // Clipped: several of these carry a raw backend error (a Temporal connect failure is ~400
  // characters of Rust transport detail), and a notice that fills the viewport is one nobody
  // reads. The full text stays on the title for a hover.
  const full=String(msg), short=full.length>240 ? full.slice(0,237)+"\u2026" : full;
  el.title=full;
  el.innerHTML=`<span>${esc(short)}</span><button class="tclose" title="Dismiss">&times;</button>`;
  const kill=()=>{ el.classList.add("going"); setTimeout(()=>el.remove(), 200); };
  el.querySelector(".tclose").addEventListener("click", kill);
  box.appendChild(el);
  setTimeout(kill, kind==="ok" ? 3500 : 8000);
}

/* Touch has no hover, so holding anything with a `title` shows it. Links keep their own menu. */
const HOLD_MS=500;
let HELD=null, HOLD_TIMER=0, HOLD_TIP=null;
function holdEnd(){ clearTimeout(HOLD_TIMER); HOLD_TIMER=0; if(HOLD_TIP){ HOLD_TIP.remove(); HOLD_TIP=null; } }
// Bound to the touched element too: a repaint can remove it mid-hold, and its events then never bubble here.
const HOLD_EVENTS={touchmove:holdMove, touchend:holdLift, touchcancel:holdDrop};
document.addEventListener("touchstart",e=>{
  holdEnd(); HELD=null;
  const el=e.target.closest("[title]"), at=e.touches[0];
  if(!el || !el.title || e.touches.length>1 || e.target.closest("a[href],input,textarea,select")) return;
  HELD={x:at.clientX, y:at.clientY, shown:false};
  for(const k in HOLD_EVENTS) e.target.addEventListener(k, HOLD_EVENTS[k], {passive:k!=="touchend"});
  HOLD_TIMER=setTimeout(()=>{
    HOLD_TIMER=0; if(!el.isConnected) return;
    HELD.shown=true;
    const tip=HOLD_TIP=document.createElement("div");
    tip.className="touchtip"; tip.setAttribute("role","status"); tip.textContent=el.title;
    document.body.appendChild(tip);
    const w=tip.offsetWidth, h=tip.offsetHeight, above=HELD.y-h-24;
    tip.style.left=Math.max(12, Math.min(HELD.x-w/2, innerWidth-w-12))+"px";
    tip.style.top=(above>12?above:HELD.y+28)+"px";
  }, HOLD_MS);
},{passive:true});
function holdMove(e){
  const at=e.touches[0];
  if(HELD && Math.hypot(at.clientX-HELD.x, at.clientY-HELD.y)>10) holdEnd();
}
function holdDrop(){ holdEnd(); HELD=null; }
// Holding asks what a control does; letting go must not also press it. The tip stays to be read.
function holdLift(e){
  if(!HELD || !HELD.shown) return holdDrop();
  e.preventDefault(); const tip=HOLD_TIP; setTimeout(()=>{ if(tip) tip.remove(); }, 6000);
  const was=HELD; setTimeout(()=>{ if(HELD===was) HELD=null; }, 50);          // after the browser's own contextmenu for this hold
}
document.addEventListener("contextmenu",e=>{ if(HOLD_TIMER || (HELD && HELD.shown)) e.preventDefault(); });

/* `postJSON` + `toast` in one line, for the overwhelmingly common shape: fire a save, re-render,
   say something only if it was refused. Returns true when the write landed, so a caller that
   must NOT re-render on failure can branch on it. `what` names the action in the message —
   "could not save the Slack config", not a bare status code. */
/* A modal form's save: a refusal lands in the form's own error slot, which stays open. */
async function postForm(path, body, errEl){
  try { await postJSON(path, body); return true; }
  catch(e){ errEl.textContent=e.message; return false; }
}

async function postOr(path, body, what){
  try { await postJSON(path, body); return true; }
  catch(e){ toast((what||"that action")+" failed: "+e.message); return false; }
}

/* The read-side companion. `fetch` resolves on a 500 just as happily as on a 200, so a loader
   that goes straight to `.json()` and then `d.items || []` renders a FAILED read as an empty
   store — an empty board, an empty chat list, a memory tab that says nothing is remembered. */
async function getJSON(path){
  let res, data;
  try { res = await fetch(path); }
  catch(e){ throw new Error("could not reach Otto — is the server still running?"); }
  try { data = await res.json(); } catch(e){ data = {}; }
  if(!res.ok || data.error){
    const err=new Error(data.error || ("HTTP "+res.status));
    err.status=res.status; err.data=data;
    throw err;
  }
  return data;
}

/* A fetch that cannot hang. A phone suspends a backgrounded page, and a request in flight at
   that moment may never settle on resume — a run watcher awaiting it froze the open chat until
   the app was quit. Aborting turns the hang into the ordinary failure every caller retries.
   The timer is never cleared: the signal also bounds the BODY read, and a late abort of a
   finished request is a no-op. */
function fetchT(url, ms){
  const ac=new AbortController();
  setTimeout(()=>ac.abort(), ms||15000);
  return fetch(url, {signal:ac.signal});
}

/* THE poller. Six module-level `setInterval`s ran at a fixed period for the life of the tab,
   each swallowing its own failures: with the server down, a BACKGROUNDED Board tab still hit
   `/api/*` at ~0.6 req/s forever, and said nothing. Two things a bare `setInterval` cannot do:

   - skip a tick while `document.hidden`, and fire once on the way back rather than waiting out
     the remainder of a period — returning to a tab is the moment its data is most stale;
   - back off on CONSECUTIVE failures, doubling to a 60s cap and resetting on the first success.

   `setTimeout` re-armed per tick, not `setInterval`: the delay is no longer constant.

   A tick has THREE outcomes, not two. It FAILED if it throws or resolves `false` — the loaders
   already paint their own error and return, so `false` is how one tells this helper what it
   just reported to the operator (the one place a falsy return is read rather than ignored;
   mutating writes still THROW, `postJSON`). It SKIPPED if it resolves `POLL_SKIP`, which leaves
   the delay untouched: a poller whose view is on another in-app tab attempts nothing, and
   counting that as a success resets a backoff the dead server has done nothing to earn.
   Anything else succeeded. */
const POLL_SKIP = Symbol("poll-skip");
function poll(fn, ms, cap, bg){   // `bg`: keep going in a hidden tab, at this slower period
  const ceiling=cap||60000;
  let delay=ms, timer=null, running=false, stopped=false;
  // `stopped`: a disposer called from INSIDE `fn` would otherwise be undone by the re-arm below.
  const arm=()=>{ clearTimeout(timer); if(!stopped) timer=setTimeout(tick, bg&&document.hidden?Math.max(delay,bg):delay); };
  async function tick(){
    // Disarmed FIRST, not just re-armed at the end: `fn` is awaited, so a tick fired by the
    // visibility handler leaves the scheduled one live across that await — and a slow fetch
    // outlasting the remaining delay is exactly when it fires, giving two concurrent polls.
    clearTimeout(timer);
    // Clearing the timer is not enough on its own: the visibility handler calls `tick` DIRECTLY,
    // so flipping away and back while a slow fetch is in flight re-enters it with nothing to
    // clear. Both would then write `delay`, and the loser's write is the one that stands.
    if(running) return;
    if(document.hidden && !bg){ arm(); return; }
    running=true;
    let out;
    try { out = await fn(); } catch(e){ out=false; }
    finally { running=false; }
    if(out!==POLL_SKIP) delay = out===false ? Math.min(delay*2, ceiling) : ms;
    arm();
  }
  // The backoff is deliberately NOT reset here: coming back to a tab says nothing about whether
  // the server came back, so a dead server gets one probe, not a return to full rate.
  const onVis=()=>{ if(!document.hidden) tick(); };
  document.addEventListener("visibilitychange", onVis);
  arm();
  // A disposer that left the listener attached would not be one: the next tab return calls
  // `tick`, which re-arms, and the poller is alive again.
  return ()=>{ stopped=true; clearTimeout(timer); document.removeEventListener("visibilitychange", onVis); };
}
