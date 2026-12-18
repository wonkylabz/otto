"use strict";
/* ---- Events → Attention sweep: reads the sources ticked here on a schedule; a model decides
   which new items are worth a ping, which wait for the digest, which are noise. Read-only:
   the sweep never replies, posts or starts a run. ---- */
let SWEEP_CFG={}, SWEEP_SOURCES=[];
const SWEEP_VERDICT={PING:"ping",DIGEST:"digest",IGNORE:"ignored"};

async function loadSweep(){
  const host=document.getElementById("sweep-section");
  if(!host) return;
  let d;
  try { d=await (await fetch("/api/sweep")).json(); }
  catch(e){ host.innerHTML=`<p class="err">Couldn't load the sweep (${esc(e.message)}).</p>`; return; }
  SWEEP_CFG=d.config||{}; SWEEP_SOURCES=d.sources||[];
  const c=SWEEP_CFG, sch=d.schedule||{}, last=d.last||null;
  const on=Object.entries(c.sources||{}).filter(([,o])=>o.enabled).map(([n])=>(SWEEP_SOURCES.find(s=>s.name===n)||{label:n}).label);
  let status, cls, label;
  if(!d.temporal){ status=`<span class="warn">needs Temporal (run via ./run.sh)</span>`; cls="warn"; label="no Temporal"; }
  else if(!c.enabled){ status=`<span class="warn">disabled</span>`; cls="off"; label="off"; }
  else if(!on.length){ status=`<span class="warn">no source ticked</span> &mdash; configure picks what it reads`; cls="warn"; label="no sources"; }
  else {
    status=`every <b>${esc(String(Math.round((c.every_s||10800)/60)))} min</b>`
      +(sch.next_run?` · next <b title="${esc(sch.next_run)}">${esc(shortWhen(sch.next_run))}</b>`:` · <span class="warn">no schedule yet</span>`)
      +(last?` · last ${esc(shortWhen(new Date(last.at*1000).toISOString()))}: ${esc(String(last.counts?.PING||0))} ping, ${esc(String(last.counts?.DIGEST||0))} digest, ${esc(String(last.counts?.IGNORE||0))} ignored`:` · not run yet`)
      +(last&&last.source_errors&&last.source_errors.length?` · <span class="warn">couldn't read ${esc(last.source_errors.join(", "))}</span>`:"");
    cls="on"; label="on";
  }
  setIntegBadge("sweep-badge",cls,label);
  const rows=(d.recent||[]).filter(r=>r.verdict!=="IGNORE").slice(0,8).map(r=>`<div class="jstatus">
      <b>${esc(SWEEP_VERDICT[r.verdict]||r.verdict)}${r.urgent?' · urgent':''}</b> · ${r.link?`<a href="${esc(r.link)}" target="_blank" rel="noopener">${esc(r.title||r.source)}</a>`:esc(r.title||r.source)}
      ${r.reason?`<span class="sub"> &mdash; ${esc(r.reason)}</span>`:""}</div>`).join("");
  host.innerHTML=`<p class="sub" style="margin:10px 0 10px">Reads ${on.length?`<b>${esc(on.join(", "))}</b>`:"the sources you tick"} on a schedule and pings you only about what looks like it needs you.
      The rest goes into the digest push (Admin &rarr; Runtime settings &rarr; Notifications), and noise is dropped. It never replies, posts or starts a run.</p>
    <div class="job ${c.enabled?'':'off'}"><div class="jtop"><span class="switch ${c.enabled?'on':''}" data-togglesweep="1" title="enable / disable the sweep"></span>
      <span class="jcron">attention sweep</span></div>
      <div class="jstatus">${status}</div></div>
    ${rows?`<p class="sub" style="margin:8px 0 4px">Recent:</p>${rows}`:""}`;
  document.getElementById("sweep-edit").onclick=showSweepForm;
  host.querySelector("[data-togglesweep]").onclick=async()=>{
    await postOr("/api/sweep",{config:{...c, enabled:!c.enabled}},"switching the sweep");
    loadSweep();
  };
}

function showSweepForm(){
  const c=SWEEP_CFG, src=c.sources||{};
  const f=openFormModal("<b>Attention sweep</b><br>what it reads, and how often");
  const gh=src.github||{}, sl=src.slack||{};
  f.innerHTML=`<div class="aform">
    <label><input type="checkbox" id="sw-enabled"> Enabled</label>
    <div class="frow">
      <div><label>Every (minutes, 15 or more)</label><input id="sw-every" type="number" min="15"></div>
      <div><label>Most items judged per sweep</label><input id="sw-max" type="number" min="1" max="200"></div>
    </div>
    <label><input type="checkbox" id="sw-gh"> <b>GitHub</b> &mdash; ${esc((SWEEP_SOURCES.find(s=>s.name==="github")||{}).help||"")}</label>
    <label style="margin-left:22px"><input type="checkbox" id="sw-gh-part"> Only threads I'm part of (participating)</label>
    <label><input type="checkbox" id="sw-sl"> <b>Slack</b> &mdash; ${esc((SWEEP_SOURCES.find(s=>s.name==="slack")||{}).help||"")}</label>
    <label>Channels to watch &mdash; one channel id per line (a label after it is fine)</label>
    <textarea id="sw-sl-ch" placeholder="C0123ABCD  #alerts"></textarea>
    <label>Read as</label>
    <select id="sw-sl-id"><option value="user">your user token</option><option value="bot">the bot token</option></select>
    <label>What's worth a ping &mdash; your own words, read on every sweep</label>
    <textarea id="sw-prefs" maxlength="1500" placeholder="Always ping me about production alerts and review requests. Never ping about dependency bumps."></textarea>
    <div class="ferr" id="sw-err"></div>
    <div class="factions"><button class="btn approve" id="sw-save">Save</button><button class="btn decline" id="sw-cancel">Cancel</button></div>
  </div>`;
  document.getElementById("sw-enabled").checked=!!c.enabled;
  document.getElementById("sw-every").value=Math.round((c.every_s||10800)/60);
  document.getElementById("sw-max").value=c.max_items||40;
  document.getElementById("sw-gh").checked=!!gh.enabled;
  document.getElementById("sw-gh-part").checked=gh.participating!==false;
  document.getElementById("sw-sl").checked=!!sl.enabled;
  document.getElementById("sw-sl-ch").value=(sl.channels||[]).join("\n");
  document.getElementById("sw-sl-id").value=sl.identity==="bot"?"bot":"user";
  document.getElementById("sw-prefs").value=c.preferences||"";
  document.getElementById("sw-cancel").onclick=closeFormModal;
  document.getElementById("sw-save").onclick=async()=>{
    const channels=document.getElementById("sw-sl-ch").value.split("\n").map(s=>s.trim()).filter(Boolean);
    const slackOn=document.getElementById("sw-sl").checked;
    if(slackOn && !channels.length){ document.getElementById("sw-err").textContent="list at least one channel to watch, or untick Slack"; return; }
    const config={enabled:document.getElementById("sw-enabled").checked,
      every_s:Math.max(15,+document.getElementById("sw-every").value||180)*60,
      max_items:Math.max(1,+document.getElementById("sw-max").value||40),
      sources:{github:{enabled:document.getElementById("sw-gh").checked, participating:document.getElementById("sw-gh-part").checked},
               slack:{enabled:slackOn, channels, identity:document.getElementById("sw-sl-id").value}},
      preferences:document.getElementById("sw-prefs").value.trim()};
    try { await postJSON("/api/sweep",{config}); }
    catch(e){ document.getElementById("sw-err").textContent=e.message; return; }
    closeFormModal(); loadSweep();
  };
}
