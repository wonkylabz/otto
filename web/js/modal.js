"use strict";
/* ---- config-form modal (Schedules + Events "edit"/"configure") ----
   Returns the body element the caller fills, so a form function keeps its existing shape: it wrote
   into an inline <div id="…-form">, now it writes into here. closeFormModal() is what every cancel
   and every successful save calls. */
function openFormModal(title){
  const m=document.getElementById("formModal");
  document.getElementById("formModalTitle").innerHTML=title;
  const body=document.getElementById("formModalBody");
  body.innerHTML="";
  // The box is shared, so reset the widened variant the runbook editor opts into — otherwise the
  // next small form (an event rule, a param prompt) inherits its width and looks broken.
  m.querySelector(".modalBox").classList.remove("wideModalBox");
  FORM_MODAL_THEN=null;   // a close hook belongs to the session it was armed in, never the next one
  FORM_MODAL_SESSION++;
  m.hidden=false;
  return body;
}
function closeFormModal(){
  document.getElementById("formModal").hidden=true;
  document.getElementById("formModalBody").innerHTML="";   // drop stale inputs + their listeners
  const then=FORM_MODAL_THEN, sess=FORM_MODAL_SESSION; FORM_MODAL_THEN=null;
  // Deferred past the closing form's own follow-up (its reload) — and dropped if that follow-up
  // opened another modal meanwhile, so the hook never paints over it.
  if(then) setTimeout(()=>{ if(sess===FORM_MODAL_SESSION) then(); },0);
}
/* One-shot: run `fn` when the form open NOW closes, saved or cancelled — how a setup guide hands
   off to a card's own configure form and comes back to re-check it. Arm it AFTER the form opens:
   any openFormModal clears it, so a form replaced by another never fires a stale hook. */
let FORM_MODAL_THEN=null, FORM_MODAL_SESSION=0;
function afterFormModal(fn){ FORM_MODAL_THEN=fn; }
document.getElementById("formModalClose").addEventListener("click",closeFormModal);
document.getElementById("formModal").addEventListener("click",e=>{ if(e.target.id==="formModal") closeFormModal(); });
document.addEventListener("keydown",e=>{ if(e.key==="Escape" && !document.getElementById("formModal").hidden) closeFormModal(); });

/* ---- keyboard focus for every .modalOverlay ----
   Watched rather than called: overlays open by flipping `hidden` from many files. The confirm box
   below is excluded, because it already runs its own. */
const FOCUS_BACK=new WeakMap();
let MODAL_TITLES=0, FOCUS_NOW=null, FOCUS_BEFORE=null;   // current focus, and the last one in a different overlay
const overlayOf=el=>el&&el.closest?el.closest(".modalOverlay"):null;
document.addEventListener("focusin",e=>{
  if(overlayOf(e.target)!==overlayOf(FOCUS_NOW)) FOCUS_BEFORE=FOCUS_NOW;
  FOCUS_NOW=e.target;
});
function overlayOpened(m){
  if(FOCUS_BACK.has(m)) return;
  const at=document.activeElement, box=m.querySelector(".modalBox");
  FOCUS_BACK.set(m, m.contains(at)?FOCUS_BEFORE:at);
  if(!box) return;
  box.setAttribute("role","dialog"); box.setAttribute("aria-modal","true"); box.tabIndex=-1;
  const title=box.querySelector(".modalTitle");
  if(title){ title.id=title.id||"modalTitle"+(++MODAL_TITLES); box.setAttribute("aria-labelledby",title.id); }
  if(!m.contains(at)) box.focus();   // the box, never a button: Enter must not approve a plan
}
function overlayClosed(m){
  if(!FOCUS_BACK.has(m)) return;
  const from=FOCUS_BACK.get(m), at=document.activeElement; FOCUS_BACK.delete(m);
  if(!from || (at && at!==document.body && !m.contains(at))) return;
  if(at && m.contains(at)) at.blur();
  if(from.isConnected) from.focus();   // a save may already have repainted it away
  focusAgain(from);
}
function topOverlay(){
  return [...document.querySelectorAll(".modalOverlay:not([hidden]):not(.askOverlay)")].pop();
}
const overlayWatch=new MutationObserver(recs=>{
  const seen=new Set();
  for(const r of recs)
    for(const n of r.type==="attributes"?[r.target]:[...r.addedNodes,...r.removedNodes]) seen.add(n);
  for(const m of seen){
    if(!m.matches || !m.matches(".modalOverlay:not(.askOverlay)")) continue;
    if(m.isConnected) watchOverlay(m);
    if(m.isConnected && !m.hidden) overlayOpened(m); else overlayClosed(m);
  }
});
function watchOverlay(m){ overlayWatch.observe(m,{attributes:true, attributeFilter:["hidden"]}); }
overlayWatch.observe(document.body,{childList:true});   // every overlay is a direct child of <body>
document.querySelectorAll(".modalOverlay:not(.askOverlay)").forEach(watchOverlay);
document.addEventListener("keydown",e=>{
  if(e.key!=="Tab" || ASK_DONE) return;
  const m=topOverlay(); if(!m) return;
  // Chrome tabs to a scroll area with no controls in it; say so, or the list below misses it.
  for(const x of m.querySelectorAll("[data-scrollstop]")){ x.removeAttribute("tabindex"); delete x.dataset.scrollstop; }
  for(const x of m.querySelectorAll(".modalBody, .modalBody *"))
    if((x.scrollHeight>x.clientHeight+1 && /auto|scroll/.test(getComputedStyle(x).overflowY)
        || x.scrollWidth>x.clientWidth+1 && /auto|scroll/.test(getComputedStyle(x).overflowX))
       && !x.querySelector("a[href],button,input,select,textarea,summary,[tabindex]")){ x.tabIndex=0; x.dataset.scrollstop="1"; }
  const picked=new Set([...m.querySelectorAll("input[type=radio]:checked")].map(r=>r.name));
  const f=[...m.querySelectorAll("a[href],button,input,select,textarea,summary,[tabindex]")].filter(x=>
    !x.disabled && x.tabIndex>=0 && x.getClientRects().length &&
    !(x.type==="radio" && !x.checked && picked.has(x.name)));
  if(!f.length){ e.preventDefault(); return; }
  const at=document.activeElement, first=f[0], last=f[f.length-1];
  const outside=!m.contains(at), box=at===m.querySelector(".modalBox");
  if(e.shiftKey ? (outside||box||at===first) : (outside||at===last)){
    e.preventDefault();
    // Focus lost to <body> means the body was repainted (a wizard step): carry on from there.
    const next=at===document.body && f.find(x=>x.closest(".modalBody"));
    (e.shiftKey?last:next||first).focus(); }
}, true);

/* ---- in-app confirm / prompt ----
   Native confirm()/alert()/prompt() are banned: Chrome can return false in 0ms without ever
   painting the dialog, so a destructive button silently does nothing. Resolves true/false (or the
   text / null). Its own overlay, above formModal, so asking never wipes an open form. */
let ASK_DONE=null, ASK_FROM=null;
document.body.insertAdjacentHTML("beforeend",`<div class="modalOverlay askOverlay" id="askModal" hidden>
  <div class="modalBox askBox" role="dialog" aria-modal="true"><div class="modalBody">
    <p class="askMsg" id="askMsg"></p>
    <textarea class="askInput" id="askInput" rows="4" hidden></textarea>
    <div class="askActions"><button class="btn decline sm" id="askCancel">Cancel</button><button class="btn approve sm" id="askOk">OK</button></div>
  </div></div></div>`);
function askModal(msg, {ok="OK", danger=false, text=null}={}){
  if(ASK_DONE) ASK_DONE(null);   // a second ask supersedes an unanswered one
  const m=document.getElementById("askModal"), okBtn=document.getElementById("askOk");
  const input=document.getElementById("askInput");
  document.getElementById("askMsg").textContent=msg;
  okBtn.textContent=ok;
  okBtn.className="btn sm "+(danger?"danger":"approve");
  input.hidden=text===null; input.value=text??"";
  ASK_FROM=ASK_FROM||document.activeElement;
  m.hidden=false;
  (text===null?okBtn:input).focus();
  return new Promise(resolve=>{
    ASK_DONE=v=>{ ASK_DONE=null; m.hidden=true; resolve(v);
      const from=ASK_FROM; ASK_FROM=null; if(from && from.isConnected) from.focus(); };
  });
}
function askAnswer(yes){
  if(!ASK_DONE) return;
  const input=document.getElementById("askInput");
  ASK_DONE(yes ? (input.hidden ? true : input.value) : (input.hidden ? false : null));
}
function askConfirm(msg, opts){ return askModal(msg, opts); }
function askText(msg, value, opts){ return askModal(msg, {...opts, text:value||""}); }
document.getElementById("askOk").addEventListener("click",()=>askAnswer(true));
document.getElementById("askCancel").addEventListener("click",()=>askAnswer(false));
document.getElementById("askModal").addEventListener("click",e=>{ if(e.target.id==="askModal") askAnswer(false); });
document.addEventListener("keydown",e=>{
  if(!ASK_DONE) return;
  if(e.key==="Escape"){ e.stopImmediatePropagation(); askAnswer(false); }
  else if(e.key==="Tab"){   // trap focus: Space on a control under the scrim would still fire it
    const f=[...document.querySelectorAll("#askModal textarea:not([hidden]), #askModal button")];
    const i=f.indexOf(document.activeElement);
    e.preventDefault(); f[(i+(e.shiftKey?-1:1)+f.length)%f.length].focus(); }
  else if(e.key==="Enter" && document.getElementById("askInput").hidden){ e.preventDefault(); askAnswer(true); }
}, true);
