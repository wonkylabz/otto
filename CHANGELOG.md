# Changelog

Notable changes to Otto, newest first. The format is
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and Otto versions follow
[semantic versioning](https://semver.org/spec/v2.0.0.html) as `docs/releasing.md` defines it
for a service you clone and run.

Entries are written for an **operator upgrading a running install**: what changes for them,
and what they must do about it. The commit log already holds the engineering narrative — a
changelog that restates it is a second copy of `git log`.

## [Unreleased]

## [0.19.6] - 2027-01-01

### Fixed

- **An agent that sets its own report format now gets to keep it.** If an agent's file says how its final report must look, for example a required first line, Otto sometimes rewrote that report as a TLDR. It then failed the run for not following the agent's format, even though the work was right. Otto now checks the agent's file for a section titled `Report`, `Final report`, `Output format` or similar, and passes that report on unchanged. Agents without such a section still get the TLDR, and replies in a live conversation are written as before. Restart the worker to pick it up.

## [0.19.5] - 2026-12-29

### Fixed

- **A local model no longer spends its run waiting for a web page that is blocking it.** One run fetched the same blocked page every two minutes until its time ran out. When a page has given the same answer for five minutes, Otto now refuses to fetch it again and tells the model to use another source, or to answer and say what it could not open. A new answer from the page, or anything new the model finds out, starts the five minutes again. Waiting for CI with `gh` is not affected. To change the limit, set `OTTO_LOCAL_PAGE_WAIT_S`, in seconds (`0` = off). Restart the worker to pick it up.
- **A local model now sees what a command printed before its time ran out.** A command stopped at the two-minute limit returned only the timeout, so the model often ran it again to learn how far it got. Restart the worker to pick it up.

## [0.19.4] - 2026-12-26

### Changed

- **A new chat starts answering sooner.** Before the model starts, Otto brings your registered repos up to date, at most every 15 minutes. It did this one repo at a time, so with ten repos each new chat could wait about 15 seconds, even for a question that had nothing to do with code. It now updates up to eight at once. Restart the worker to pick it up.

### Fixed

- **A local model can now read the web pages it opens.** It was given the first 8,000 characters of a page's raw code, which on most modern sites is scripts and no content. It now gets the page's text, with the links it can follow, and is told when a page was cut short or needs JavaScript to show anything. Restart the worker to pick it up.
- **A local model no longer keeps guessing web addresses.** With nothing readable to go on, one run tried 35 dead addresses in a row. After five failed pages in a row, it can only open addresses it has actually been shown, or a site's front page, until one loads. To change the limit, set `OTTO_LOCAL_FETCH_FAIL_LIMIT` (`0` = off). Restart the worker to pick it up.
- **A local model's lists now reach MCP tools as lists.** It often sends a list as text, such as `"[\"light\"]"`. The tool then searched for that exact text, found nothing, and the model wasted a turn. Home Assistant lookups by several domains were the common case. Restart the worker to pick it up.

## [0.19.3] - 2026-12-25

### Added

- **Run the memory clean-up whenever you want.** Admin → Runtime settings → Memory & knowledge has a **run now** button under the hours between clean-ups. It checks the whole memory straight away, even with automatic clean-ups turned off, and says what it did when it ends. The next automatic one is counted from it. It uses as many model calls as an automatic one. Only one runs at a time, and none starts while Otto is paused. Restart the server and the worker, and reload the page, to pick it up.

## [0.19.2] - 2026-12-24

### Changed

- **For contributors: CI retries by itself when GitHub has no macOS machine free.** Those jobs never started, but they still turned the whole run red. A run where a job started and failed is never retried. Nothing to do on a running install.

### Fixed

- **A board card's buttons fit on one row on a phone again.** 0.19.0 made phone buttons bigger, which wrapped each card's footer onto two rows. The time now has its own line above them. With the large text size on a small phone, a card with five buttons can still wrap. Reload the page to pick it up.
- **Text lines up with what sits beside it on a phone.** This covers the Memory page's clean-up note and counts, sheet titles, notices and the badges in section headers. The answer box on a card no longer pushes Send past the card's edge at the large text size.
- **Hints on a board card no longer have a large gap above them**, on any screen size.

## [0.19.1] - 2026-12-23

### Security

- **A run can no longer leave agent instructions for its own retry, follow-up or judge.** Otto removes `AGENTS.md`, `CLAUDE.md`, `.claude` and similar files from a run's folder before the next turn. A run could avoid that by creating a `.git`, making the folder read-only, or leaving a process behind that put them back. Each turn now gets a new folder at the same path, with the run's other files moved into it. A folder where another turn is still running is cleaned in place instead, so a process there can put them back until that turn ends. On macOS, or on Linux without `bwrap`, a leftover process can still put them back. Git's own settings in a `.git` are kept. This covers runs with no repo of their own; repo runs keep their repo's files. If such a run clones a repo straight into its folder, that repo's own copies are removed too, so check a commit made from there for deletions. Restart the worker to pick it up.
- **A run now ends when its own process does.** A process it left behind could hold the output open and keep the run, and the worker slot it uses, waiting past its time limit. A local model's file tools could also wait forever on a named pipe; they now refuse one. Restart the worker to pick it up.

## [0.19.0] - 2026-12-23

### Security

- **A local model can no longer read Otto's stored keys with Grep.** Pointed at one protected file, such as `data/models.json`, the tool printed the matching lines, API keys included. Searching the folder was already refused. If a local model has run on untrusted input, consider rotating the keys in `data/models.json`. Restart the worker to pick it up.
- **A run can no longer edit Otto itself.** A run with no repo of its own used to start inside Otto's checkout, which is the running service, and nothing stopped it from changing the code there. One factory run left five stray files in it. Each of those runs now starts in a folder of its own under `~/.otto/scratch`, removed after a week without use, and Otto's own files are write-protected for every run that isn't started in the checkout on purpose (on macOS, a Claude run's protection is Claude Code's own deny rules, which a script can still get around). Existing chats keep their history. Files a run saves by relative path now land in that folder. Restart the worker to pick it up.

### Added

- **`regress.py` now checks the memory clean-up, clarifying questions, and text that tries to trick Otto.** Run it before and after editing a prompt. `--unfenced` shows how much Otto's data markers help against an attack. Nothing changes for a running install.
- **See a ticket's whole story in one place.** A ticket's reviews, QA rounds, fixes and re-runs are separate runs, and Debug showed only the one you opened, so a card could read "verify pass" while the round that failed was somewhere else. Debug now starts with where the ticket stands and why, then lists every run in order; click one to open it. `./run.sh why 159` prints the same from a terminal (an issue number, an issue URL or any run id). The worker's `[TERMINAL]` log line now names the cause too. Restart the server and the worker, and reload the page, to pick it up.

### Changed

- **The board's "Accept" is now "Judge was wrong", and "Dismiss" is "Mark as seen".** Both old names read as "ok, got it", but Accept records that the automated check was wrong and lets later runs reuse the approach. It now says so and asks first. A "posted, unverified" card no longer suggests it, and now explains what happened.
- **A card stays on the board after you press a button.** Retry, Judge was wrong, Mark as seen and Terminate now move it to Finished, labelled with what you chose and why it had been flagged. Cards you dismissed before the upgrade stay hidden. Restart the server and reload the page to pick up both.
- **For contributors: `./.venv/bin/python run_tests.py` runs the whole suite in parallel**, in about 30 seconds on a 16-thread laptop. CI uses it, checks the UI's JavaScript for undefined names, and runs macOS only when a change touches something that behaves differently there, plus once a day. Nothing to do on a running install.
- **Otto's own checks on Claude read about 95% less text.** Routing, clarifying, sorting memories and the other checks that use no tools sent Claude Code's full instructions and tool list with every question. They now send only the question and a short instruction. Restart the worker and the server to pick it up.
- **More of Otto's safety checks are now covered by tests.** Declining a plan, deciding before the plan is up, five kinds of secret Otto scrubs (among them Slack, GitHub and Google keys), four protected files and two hard-budget stops could all have broken without a test failing. None of them was broken. Nothing to do.
- **Otto loads faster over a VPN or a phone connection.** Pages, scripts and lists are now compressed, so a page load is about a third of its former size. Nothing changes on the machine Otto runs on. Restart the server to pick it up.
- **Otto now cleans its own memory, twice a day, and deletes what it finds.** The garbage collector used to run only when you clicked the bin on the Memory tab, and waited for you to confirm. It now runs by itself, removes facts, approaches and rules that are stale or no longer true, and the Memory tab shows what the last clean-up did. The bin is gone. The removed text stays in Audit. The first clean-up runs within an hour of the upgrade. To keep confirming by hand, set Admin → Runtime settings → Memory GC mode to `review` (what you untick there is never flagged again); to change how often it runs, set the hours between clean-ups (`0` = off). Each clean-up spends model calls on your whole memory store. Restart the server and the worker to pick it up.
- **The Memory tab now looks like the other tabs.** Facts, approaches and rules use the same section headers and cards as Events and Jobs, with "Clear" and "+ Add rule" in the header. When a card holds several facts, each has its own row and ×. Deleting an approach or a rule now asks first. Reload the page to pick it up.
- **Factory has its own tab.** It moves out of Admin → Mode. The tab shows whether the factory is off, on hold, running or waiting on Claude, what it has spent, and a paged log of what it did. Setup starts with the GitHub board (the same settings as Events → Board queue, locked while the factory is on), then asks for the repo, the goal, a budget and the MCP servers it may use; the rest is under Advanced. Reload the page to pick it up.
- **"Back to Manual" is now "Turn off", and asks first.** Use Pause to stop for a while: turning the factory off and on again starts a new one with fresh counters.
- **The FACTORY label in the header is now a dot on the Factory tab**, visible from every tab: solid green while it runs, an amber ring while it is on hold.

### Fixed

- **A run that posts through a skill is no longer failed for "not using the skill".** A skill posts with the ordinary Slack tool, and the judge saw only that tool, so runs that followed their instructions ended "posted, unverified". The judge is now told which skills the run loaded. Restart the worker to pick it up.
- **Runs no longer fail with "Disk quota exceeded" when `/tmp` is small.** On many Linux systems `/tmp` lives in memory, and one large download, such as Terraform's providers, could fill it for every run. Claude runs now keep their temporary files on the main disk, under `~/.otto/scratch`, with one folder per working folder, removed a day after its last use. A run can still read and write `/tmp` by name. To choose the place yourself, set `TMPDIR`. Restart the worker to pick it up.
- **A webhook retried straight away is no longer refused as a duplicate.** When Otto ignored or rejected an event, it answered before it had finished letting go of that delivery, so an instant retry could get a 409. Restart Otto to pick it up.
- **`./run.sh login` and the setup skill now find the right Otto.** The login command offered the install token to every local port from 8765 up until one accepted it, and the skill could pick another program that happens to run a `server.py`. Otto now records the port it took. Restart Otto once after updating, or `./run.sh login` reports that it is not running.
- **The doctor checks the Temporal that Otto actually starts**, in `~/.temporalio/bin`. It used to warn when that one was missing from your PATH, and suggested a way of running Otto without Temporal that no longer exists.
- **The browser tab shows how many runs need you**, as in "(2) Otto", also while you are on another tab, and a screen reader announces a new one.
- **The chat says what the supervisor actually did.** It always claimed the supervisor never intervenes, although by default it corrects or restarts a run that goes off course, and a correction showed as "on track".
- **On a narrow window the chat names the stage a run is in**, such as "picking a capability", instead of only "Working…". Reload the page and restart the worker to pick these up.
- **Dialogs keep the keyboard.** With a form or an approval open, Tab used to move through the page behind it. It now stays in the dialog, and closing it returns you to where you were. Reload the page.
- **Switches, risk labels and chats work from the keyboard**, and screen readers now get a name for each switch, model choice and runtime setting. Reload the page.
- **A finished run is no longer lost to a bookkeeping error.** If the supervisor's own Audit row could not be written, the whole attempt failed even though its work was done. It now logs the error and keeps the result. Restart the worker to pick it up.
- **The stuck-run sweep says when it could not look.** When it could not list runs it used to report that nothing was stuck; the worker log now says so. Restart the worker to pick it up.
- **Old repo clones are deleted on schedule.** They were only cleaned up when the next clone was made, so a quiet install kept gigabytes of them. The stuck-run sweep now removes them too (not if you set `OTTO_REAPER_SECONDS=0`). A clone is also kept longer than before, about six days by default, because one waiting for your approval could be deleted after a day and fail the run once you approved it. A higher `OTTO_WORKSPACE_TTL_H` keeps them longer still. Restart the worker to pick it up.
- **Approve, Deny and the buttons on jobs and board cards are easier to hit on a phone.** They are now at least 44px tall, and notices appear at the top of the screen, where they no longer cover Send. Reload the page.
- **Hold a control on a touch screen to see what it does.** The help was only available by hovering. Letting go doesn't press the control. Reload the page.
- **Small text is easier to read.** Some colours in nine of the ten themes, including the default, were too faint on their background; they are slightly stronger now. Setting names, board column counts and "0 used" labels are no longer faded. Reload the page.
- **Notices have a solid background again.** The page behind showed through their text. Reload the page.
- **Theme cards no longer have a line through their name** in Admin → Appearance. Reload the page.
- **Spend now includes Otto's own checks.** Routing, judging, supervising and memory calls were left out of the Board and Audit totals. The Board's "today" figure now counts them, and both tabs show them as their own amount. The checks memory clean-up runs against your repos were not recorded anywhere; they are from now on. Restart the server and the worker, and reload the page.
- **"Attention" no longer counts runs the supervisor corrected by itself.** They were most of the number, though nobody had to do anything. They are now shown beside it as "corrected". A corrected run that still needed you stays in "Attention". Expect the figure to drop. Restart the server and reload the page.
- **One stuck board poll can no longer stop the board queue.** Every other background check had a time limit; this one did not, so a poll that never finished meant no ticket was picked up again until someone ended it by hand. It is now cut off after 30 minutes (or ten poll intervals, if that is longer). Restart the server to pick it up.
- **An incomplete save no longer wipes your settings.** A save with content missing, from your own script or from the page after a failed load, could reset every capability switch, delete all webhook rules or Slack triggers, or put the Board, Slack, PR review and sweep settings back to defaults, and still answer "ok". Those four now change only the settings you send. Capability switches, webhook rules and Slack triggers are still saved as a whole, so a request without them, or with none that is valid, is refused with a reason. Restart the server and reload the page to pick it up.
- **The page opens when its address has something after a `?`**, as links shared from some apps do. It answered "not found". Restart the server to pick it up.
- **Events now says what each missing optional Slack permission is for.** Every one was described as "private channels stay invisible", even the one that only adds the reaction. Reload the page.
- **The Board's "run failed" hint points to Debug**, where the reason is, instead of the audit log. Reload the page.
- **The README covers what it left out:** every setting that skips your approval, what Otto needs installed, what a first request looks like, and what happens to a code change after it runs. Its screenshots show the current version.
- **Data health no longer flags a project workstream as sprawl.** A workstream you filed many ticket chats under (one ticket each) showed up in Audit → Data as "N refs (> 10)" with no fix, and came back with every new ticket. A chat that names too many tickets is still flagged, with its Detach fix. Restart the server to pick it up.
- **A long QA or review report is now judged whole.** The judge read only its first 6,000 characters, so it stopped good PRs for a report that "cuts off" or a check it "never shows". It now reads 12,000, and a longer report keeps its start and its closing verdict, with the cut marked. Restart the worker to pick it up.
- **The factory no longer pushes "Otto needs you" for a ticket it is about to retry itself.** The Needs-you board already hid those cards, but the phone push never checked. A reason the factory can't handle, a held factory or a stopped one still pushes. Restart the worker to pick it up.
- **Quiet hours now hold "Otto needs you", stuck-run and "factory stopped" pushes.** They are about runs that are already over, so they arrive as one push when quiet hours end, without waiting for the daily digest hour. Approvals and questions still ring at any hour, because a run is waiting on them. Restart the worker to pick it up.
- **A review finding that turned out to be a false alarm no longer blocks the ticket.** A reviewer that marked a `[bug]` finding "resolved, no change needed" or "resolved by verification, not by change" still had it counted as open, because "no" and "not" read as hedges. The PR went to a fix round with nothing to fix and ended `review_inconclusive`, so the card sat in Blocked and the board queued every later ticket behind it. Wording about how a finding was resolved no longer counts against it; "resolved, but…" still does. Restart the worker to pick it up.
- **A follow-up review now states each earlier finding's status on a line of its own.** Otto had to read "resolved" out of prose, and some wordings slipped past it, so an approved PR went to a fix round with nothing to fix and then to Needs you. Restart the worker to pick it up.
- **The "File under a workstream" window shows what is selected.** "A new workstream" was picked by default but sat below the visible part of the list, so nothing looked selected. It now has its own row under the list, the name box appears only when you pick it, and the chat's current workstream is scrolled into view. Reload the page to pick it up.
- **Running the test suite no longer fills `/tmp`.** Every full run left about 350 `otto-*` directories behind, and on a machine that runs it often they used up the `/tmp` quota, which makes file writes fail for everything else there, live runs included. Each run now removes its own files, and any left by a run that was killed more than a week ago. Directories from earlier versions stay until you delete them: `find /tmp -maxdepth 1 -type d -name 'otto-*' -mtime +1`, once no tests are running, lists them.
- **The memory garbage collector gets to every item it needs to check live.** Past the per-run cap (15) it re-checked the same first items on every run and never reached the rest. It now starts with the ones it checked longest ago. It also keeps an item it can't confirm either way, where it used to call that false, and the check can no longer run commands that change things. Restart the worker to pick it up.
- **Saving the board settings no longer resets the ones the form doesn't show.** A `qa_label` or `approval_default` set by hand in `data/board.json` went back to its default on every save from Events → Board queue. Reload the page to pick it up.
- **The header now says "29 notifications held until 18:00" instead of "29 updates held".** It sat next to the Update button and read as if Otto had 29 versions to install. The digest push on your phone uses the same word. Reload the page for the header, and restart the worker for the push.

## [0.18.4] - 2026-12-22

### Fixed

- **A local model that goes in circles is stopped from repeating itself.** Some local runs made the same tool calls over and over, getting the same output each time (up to 38 times in one QA run, and a fifth of all local tool calls in one week). After 4 calls in a row that return nothing new, Otto now refuses a call it has already answered and tells the model to use the result it has. Any new call, changed result, file edit or supervisor correction lifts it, and a command that waits with `sleep` is never refused. `OTTO_LOCAL_REPEAT_LIMIT` changes the number; `0` turns it off. Restart the worker to pick it up.
- **A PR is no longer blocked over a `[bug]` finding the follow-up review already marked fixed.** Otto only saw the status right after the finding's title. A review that put it in a separate list, or at the end of the finding ("… now sets it. Resolved."), sent the card to Blocked as INCONCLUSIVE or spent another fix round. Both now count. A qualified status such as "Resolved, but the fix is incomplete" used to count as closed and no longer does. Restart the worker to pick it up.
- **The header no longer says QUIET when quiet hours are off.** The chip showed "QUIET · 14" all day whenever notifications were waiting for the daily digest. It now reads "14 updates held until 08:00", or "Quiet until 07:00 · 3 held" during quiet hours. Reload the page to pick it up.

## [0.18.3] - 2026-12-21

### Changed

- **A new chat now opens with a plain "Hi!".** The longer "I'm Otto…" welcome and its three suggestion chips are gone. Reload the page to pick it up.

### Fixed

- **Shell commands in local and Codex runs no longer fail at random with `bwrap: Can't find source path …/otto.db-shm`.** The sandbox hid Otto's database files one by one, as they existed when each command was prepared. SQLite deletes those files whenever it closes the database, so a command could die before it ran (29 times in one week), and a file SQLite recreated mid-run was readable. The sandbox now hides `data/` as a whole and binds back only the clones, the run's own folder and its uploads. Restart the worker to pick it up.
- **A run can read a hidden file as empty again, instead of failing.** Hidden files such as `~/.netrc` are covered with `/dev/null`, but the sandbox mounted it so it couldn't be opened ("permission denied"). Every `terraform init` inside a run failed while reading `~/.netrc`, so QA could never run a Terraform repo's tests. The hidden file now reads as empty, and writes to it are discarded. Restart the worker to pick it up.
- **Runs can no longer use your gcloud login.** `~/.config/gcloud` is now hidden from every run, like `~/.netrc` and the 1Password config. A factory run had planned against a live Terraform state bucket with the operator's Owner credentials and left a stale lock. Repo checks already hid it. A run that relied on gcloud must now get access another way. Restart the worker to pick it up.
- **A fix round that only edits the PR description no longer stops the run.** When QA or review asked for a change to the description, the fix round made it but had nothing to commit, and Otto stopped the run as INCONCLUSIVE ("pushed nothing"). Otto now checks whether the description was edited during the round and, if so, judges the PR again. Restart the worker to pick it up.
- **A follow-up review that marks a `[bug]` finding resolved no longer blocks the PR.** The re-review lists earlier findings with their tags and writes "— resolved" after each. Otto read those as still open, the fix round had nothing to change, and the card went to Blocked as INCONCLUSIVE. A finding marked resolved, fixed or addressed, even after an emoji like "— ✅ Resolved", now counts as closed; "not resolved" still fails. Restart the worker to pick it up.

## [0.18.2] - 2026-12-19

### Fixed

- **A review that ends "Approve with suggestions" no longer stalls the PR.** With your own review skill as the review capability, Otto also asked for a PASS/CHANGES line. The reviewer wrote both, and the two lines could disagree. The review loop now reads your skill's own closing line. Plain `[suggestion]`s pass. A finding tagged `[bug]` (for example `[suggestion][bug]`) or `[blocking]` sends a fix round. Restart the worker to pick it up.
- **A local model's "Thinking Process:" reasoning is no longer taken as its answer.** Some local models (for example qwen4 served by litert-lm) sometimes put their reasoning in the reply under a `Thinking Process:` heading. Otto's plan, clarify and memory steps, and local runs, took that as the answer. Otto now treats it as reasoning and asks the model once more for just the answer. If the model still only reasons, Claude takes over as before. Restart the worker to pick it up.
- **The judges no longer read rules-file frontmatter as rules.** If a repo Otto works on scopes its `.claude/rules/*.md` files with `paths:` frontmatter, the glob list was fed to the conventions digest along with the rules. Now only the rules are. The digest rebuilds once on its own. Restart the worker to pick it up.

### Changed

- **Contributors: Otto's own `.claude/rules/*.md` files now load only when you work on their layer.** Each file now names its layer's files in `paths:` frontmatter. Without it, Claude Code loaded all nine into every session in this repo. A new rules file must carry `paths:` too, or the test suite fails (`docs/maintaining-docs.md`).

## [0.18.1] - 2026-12-18

### Fixed

- **More Claude Code plugin capabilities are found.** Otto now also picks up a plugin's slash commands (`commands/*.md`, for example `claude-md-management:revise-claude-md`) and skills kept in a folder the plugin's `plugin.json` names (for example the `ui-ux-pro-max:*` skills). A skill with no `name:` takes its folder's name. New ones start enabled, so switch off any you don't want routed to in Admin. Restart the worker and server to pick it up.
- **Capability descriptions no longer swallow frontmatter fields.** A key with a hyphen (`argument-hint`, `allowed-tools`, `disable-model-invocation`) was appended to the description the router reads. Now it is read as its own field.

### Changed

- Admin → Capabilities marks plugin capabilities with a **CLAUDE** badge instead of **USER**.

## [0.18.0] - 2026-12-18

### Added

- **Tell the attention sweep what matters to you, and get a digest brief.** Events → Attention sweep → configure has a "What's worth a ping" box: write it in your own words (for example "never ping me about dependency bumps") and the sweep's judge follows it on every sweep. Admin → Runtime settings → Notifications → **Digest brief** leads the digest push with a few sentences on what most likely needs you first, written by the Triage model from the same lines the push lists. It is skipped when the list is short, and if the model call fails the plain list goes out alone. Off by default; restart the worker and server to pick it up.

- **Attention sweep.** Events → Attention sweep: Otto reads the sources you tick (your GitHub notifications via `gh`, and Slack channels you list to watch) every few hours, and a model decides which new items are worth a ping. The rest go into the digest push, and noise is dropped. It never replies, posts or starts a run. A ping is held by quiet hours unless it is urgent. A new **Triage** column in Admin → LLM models picks the model that judges (a cheap or local one is fine). Off by default; restart the worker and server to pick it up.

- **Quiet hours and a daily push digest.** Admin → Runtime settings → Notifications: set quiet hours and/or a digest hour, and pushes you don't need to act on (a run finishing, the factory pausing or resuming) are held and sent as one summary push instead of one at a time. Approvals, questions and needs-you pushes always ring. A muted QUIET chip in the header shows how many are waiting. Off by default; `OTTO_DIGEST_TICK_S=0` turns off the check that sends them, and then nothing is held. Restart the worker and server to pick it up.

- **Model benchmark shows output tokens/s.** Each model gets a tokens-per-second figure: the tokens it generated over the time it was busy answering, prompt processing included. It appears in the comparison tiles, the side-by-side bars and `bench.py report`. Runs from before this show "not measured".

- **`bench.py` — benchmark a new model on Otto's own work.** `bench.py run --model <pool label>` serves every cheap tier (router, clarify, verify, supervise, memory, preview) from that model over the regression corpus and the judge fixtures, recording pass rate, time and cost; `bench.py report --vs <incumbent>` prints a BETTER/SAME/WORSE verdict per area. Admin → Model benchmark does the same from the page: tick the models, run, and read verdict cards, pass-rate bars, a cost-vs-accuracy plot and a per-area heatmap; local models (Qwen etc.) are benched too, and a case Claude answered in their place scores 0. A local model's cost is the time its node was busy at a $/hour you set per model (unset shows "no price", never "free"), and what a Claude fallback spent is never charged to it. Old runs can be deleted one at a time or all at once. Spends tokens on Claude models; changes no setting.
- Admin → LLM models has a **Fall** column: pick the Claude model a run lands on when its own pick can't serve it (a failing local model, or a resumed Claude session). It used to be the first sonnet, or the top Claude row on a resume.

### Changed

- Board cards are restructured: name, status and risk badge on one header line; alerts (needs a look, unverified, in-place edit) as chips; tickets, workstream, run, model and repo as labelled fields; an inset result panel; and a ruled footer with Debug/Chat/Temporal as buttons. Tag corners are square with a mild tinted background, and delegation/stage colours are kept.
- Board: **Terminate** moved from its own row into the card footer, beside Debug.
- **Audit tab tidied.** The runs-per-day chart is full width, splits each day into routine runs and runs needing attention, and labels counts and gridlines. The separate Pipeline timings and Claude fallback rate sections are gone; their numbers live in the Stages and Tier calls tabs (Tier calls gains a Spend column). "What changed" is gone too: each cause shows its change against the previous window on its own row. Tiles say "no earlier data" instead of "▲ from 0" when the previous window is empty, and empty breakdown tabs are hidden.

### Fixed

- **Model benchmark: one network blip no longer sinks a local model's score.** A single timeout marked the model down for 2 minutes, and every case after it failed instantly as if the model had answered wrong. Each case now gets a fresh shot, a case the model couldn't be reached on is retried once, and if it still can't be reached it is shown as "not scored" and left out of the pass rate and the comparison instead of counted as a fail.
- Chats list: titles now render inline markdown and Slack formatting (`:emoji:`, `<url|label>`) instead of showing it raw.
- **A missed cron fire is dropped instead of run weeks late.** If the machine (or the worker) was down when a runbook was due, Temporal started that old fire on the next boot: a month off left every schedule running its November job in December. Now a fire more than six hours late is skipped, so a laptop waking mid-morning still gets that morning's run; `OTTO_SCHEDULE_CATCHUP_S` changes the window. Takes effect on the next restart, which re-applies it to every existing schedule.
- **The code-review judge no longer fails a clean review.** It used to second-guess the reviewer, upgrading its nitpicks or failing the PR for tests the review didn't run, which sent a fix round with nothing to fix and parked the PR as inconclusive. It now judges only the findings the reviewer raised.
- **Audit → Data flags Admin overrides left on a renamed capability.** Re-registering a repo under a new name renames its capabilities, so their risk/enabled/MCP overrides silently stopped applying (a `write` cap ran as `read` and lost Edit). The new `orphaned_cap_override` finding offers **Re-key** when one installed capability is the same cap under its new name, otherwise **Remove override**.
- **A run card no longer shows a doubled separator above its footer.** The properties row's bottom border and the footer's top border stacked.
- **The reaper no longer re-alerts a stuck board card it cannot move to Blocked.** When the move fails (no Blocked column, or `gh` failing), a hung card used to get a new Needs-you entry and push on every sweep; now it is surfaced once, retried quietly, and named in a warning log line each sweep instead of disappearing.
- A chat's **requests run / approvals / session cost** footer now counts every run in that chat, including scheduled, Slack and board runs and runs that finished with no tab open. Before, it counted only runs a browser tab watched finish. Older chats are back-filled once from the audit trail on first start.
- **A local model's shell can no longer modify Otto's protected files.** Its Bash could still delete `data/ESTOP` (releasing the global pause), append an MCP server to `~/.claude.json`, or edit a registered repo's live checkout in place; those paths are now read-only inside the shell. Creating `data/ESTOP` from a run is still possible, as that only pauses Otto.

## [0.17.5] - 2026-12-15

### Fixed

- Admin: the warning badge no longer lights up beside a green model pill with no reason shown. An open Admin panel now reloads when a model starts or stops failing.

## [0.17.4] - 2026-11-23

### Added

- **Pull to refresh** in the web UI. Otto installed to a phone's home screen has no browser reload, so quitting the app was the only way to re-read it. Pull down from the top of the chat to re-read the open chat and reconnect to a running reply; on other tabs it reloads the page. Ships on a browser refresh.

### Fixed

- On a phone, an open chat could stop updating: new replies never appeared until the app was quit and reopened. The phone pauses the app in the background, and the reply's live view could hang waiting on a request that never finished. Requests now time out and retry, the live view reconnects when the app comes back, and an open chat whose server copy has new messages (a reply that finished while you were away, a turn sent from another device, a scheduled run posting to the thread) is reloaded on its own. Ships on a browser refresh.

## [0.17.3] - 2026-11-21

### Added

- The Slack admin MCP server (`slack_mcp.py`) can now send **direct messages**. `post_message` and `channel_history` accept a person (`@name` or a user id) as well as a channel, and a new `list_users` tool looks people up. A name matching more than one person is refused with the candidates listed, never guessed; a bare name always means a channel. Add the `users:read` and `im:write` scopes to the Slack app (`im:history` to read a DM back), reinstall it and replace the token. No restart needed — the server is spawned per run.

### Fixed

- On a local model, a tool call that failed was recorded as if it had succeeded. A Slack post refused by Slack therefore counted as sent: the run stopped in Needs you as "published, unverified" instead of retrying, and the judge failed its truthful "nothing was sent" report. Failed calls — including a Bash command exiting non-zero — are now recorded as errors, as they already were on Claude. Needs a worker restart.

- Stopping a GitHub board run by hand no longer leaves **two** entries in Needs you. The stop already recorded one, but the card stayed In Progress, so the stuck-run sweep later recorded a second one (`workflow_dead`, with no capability). The sweep still moves the card to Blocked, but it no longer adds a second entry. Needs a worker restart.

## [0.17.2] - 2026-11-15

### Fixed

- Admin → LLM models: the **Vision** and **Turns** columns disappeared on a phone or any window under ~1010px wide, so a model could not be marked vision-capable there. They now stay visible and the table scrolls sideways instead. Ships on a browser refresh.

## [0.17.1] - 2026-11-14

### Fixed

- The web UI could stay half-loaded forever (console: `poll is not defined`), most often on a busy Mac such as right after boot: the server queued only 5 connections, so part of the ~35 scripts and styles a page load requests at once were reset and the browser never retried them. It now queues 128. Needs a restart to take effect.

## [0.17.0] - 2026-11-13

### Added

- Chat sidebar: **drag a chat to reorder it**. The order is saved on the server, so it follows you across browsers; chats started after your last drag appear on top, a chat with a task running rises to the top until it finishes and then returns to where you put it, pinned chats still float first, and dragging is off while a search is filtering the list. The **↻** button next to Clear returns the list to newest first. Display only — nothing about a chat or its run changes. Needs a restart to pick up the new route.

- Admin → Appearance → **Text size**: Small (the size Otto always had), Medium and Big. Per browser, like the theme, and applied to every tab on desktop and phone. Ships on a browser refresh.

- Admin → Project repos → **+ Add project repo** now lists every GitHub repo your `gh` login can reach (personal, organisation and collaborator; archived ones are left out). Filter, tick one or several, and they are cloned one after another. Pasting a URL still works, and is the fallback when `gh` cannot list. Needs a restart to pick up the new route.

### Changed

- **Pipeline timings** and the **Claude fallback rate** (with the judging spend) moved from Admin to the Audit tab, as two collapsible sections above the trail: they are readings, not configuration. Admin → **Base tool allowlists** is removed; it was a read-only list that changed nothing. Ships on a browser refresh.

- Memory tab: the **Garbage collector** section is now a bin icon beside the fact/approach/rule counts. Click it to scan; when the scan finishes a count appears next to it, and clicking the count opens the candidates to review and evict. Nothing is deleted until you evict, as before. Ships on a browser refresh.

- The rules that pick which backend serves an attempt (Claude, local or Codex) moved out of the
  attempt runner into one module, `dispatch.py`. Same behaviour; a restart picks it up.
- The mascot is hidden on the Board tab instead of shrinking into its corner. A refresh picks it up.

## [0.16.0] - 2026-11-12

### Added

- Five more themes in Admin → Appearance, drawn from the same Figma colour-combination library as the first five: Ocean Tide, Cherry Blossom, Cozy Campfire, Evening Rose and Emerald Odyssey. Per browser, as before.
- The regression corpus now covers the repo-conventions judge: a pair of cases checks that a convention the request asked to break fails the run, and that the same output passes with no repo rules in view.

### Changed

- The header is restyled: a raised bar, the tabs as one centred pill group with an icon each (the active tab is filled), the capability counters as chips, and Setup, Update and Pause as matching pills. Phone layout is unchanged.
- Chat: Run options now start collapsed (your earlier open/closed choice is reset once), the workflow pipeline rail has a collapse button, and the chat list is wider with two-line titles.
- On the Board, an undragged Otto sits small in the bottom-right corner instead of over the cards. Everywhere else he keeps his Chat position; a spot you dragged him to is kept.
- Events: a warning on a switched-off Slack card (missing scopes, a refused token) is shown at full contrast instead of dimmed with the card.
- Memory: each entry's source line sits under its facts, and the forget/edit/delete controls are larger.
- Audit: the runs-per-day bars are filled and the attention share is red; the smallest labels across the app are now 11px.
- The web server's POST routes moved out of `server.py` into four modules by area (runs, integrations, memory, admin). No route or behaviour changed; the service needs its usual restart after updating.
- The header no longer shows the "N capabilities" and "read · write" chips. Admin → Capabilities still shows `enabled / total`.
- **Factory mode's PM and playtest are stricter about the product's UI.** The PM now readies a design-system ticket (with screenshot criteria at 1280px and 390px, both themes) before feature screens, tickets unmet Definition-of-Done items before polish (at most two polish tickets a sprint), and checks open and closed issues and PRs before filing, so it stops duplicating tickets. The playtest now fails a feature a user can't reach from the interface, and layout problems such as walls of repeated text or mid-word wrapping. The playtest is told to give one line of evidence per page before a `CLEAN`. Takes effect on the next sprint after a worker restart.

### Fixed

- The **FACTORY** header chip was unreadable in dark themes (dark text on a dark pill) and hidden at narrow widths; it now keeps its amber fill everywhere.
- Running the test suite without `temporalio` (a bare `python3`) now includes one failure that names the command to use, and the docs no longer claim that run comes back green.

## [0.15.0] - 2026-11-11

### Added

- Saving the Factory mode form shows a spinner on the button while the save is in flight, instead of a greyed-out button that read as a hang.
- The mascot's dab is redrawn as an actual dab: one arm thrown straight out, the other folded across a face turned into the elbow.
- The mascot fills an idle minute: after 40s of quiet he reads, juggles, grills and fails at the flute in turn, and once asleep he dreams — a thought bubble showing one stored memory at a time (click it to open Memory). Note the dream puts memory text in the corner of every tab; hide him in Admin → Appearance if you share your screen.
- Data health findings have a **Fix** button in the Audit tab's Data tab (remove a stale model pin, detach a chat, re-derive labels, delete an empty workstream), so they no longer need code or a hand-edited store.
- Board cards that a request fanned out into (swarm sub-tasks and Slack delegates) now carry a **family chip** shared with their parent: a short tag, one colour, and "sub-task 2/3" or "3 sub-tasks (1 done)". Hovering it dims every card outside the family; clicking it jumps to the parent.

### Fixed

- The mascot's dab (and any other one-off reaction) is held when a run finishes in a background tab and plays when you come back, instead of playing to nobody.
- A job that had nothing to report no longer posts to its Slack destination when the run picked up a footer note (for example the general worker's "no isolated workspace" warning): the silence stands and the note stays on the run's record.
- A model pin left behind by a renamed capability is reported as **orphaned** instead of "model not in the pool", which pointed at a capability that runs fine. A chat taken out of workstreams no longer reports too many refs, since it can't spread them.

## [0.14.0] - 2026-11-10

### Added

- The Audit tab's Health section has a **Data** tab, and `insights.py` ends with a data health report. It flags stored data that no longer matches what it is built from (workstream and chat labels, missing workstreams, model picks pointing at removed models), the kind of bug that never fails a run.

### Fixed

- The **edited live checkout** warning no longer blames a run for commits you made yourself in that repo while it was running. A repo is flagged only if the run's own commands touched it.
- **Workstreams** no longer pile up every issue and PR their chats mention. Only the links in a chat's opening request and the PRs Otto actually opened or updated count, and a workstream's labels now shrink when a chat leaves it. Existing workstreams are cleaned up on the next restart.
- When the assistant hands a task off, its reply now always includes the link to the PR that task opened.

## [0.13.0] - 2026-11-10

### Added

- Jobs have a **Re-use one chat for every run** option (off by default). When on, every run of that job lands in the same chat instead of opening a new one.

### Fixed

- A link at the end of a sentence in a reply no longer includes the trailing period or comma, so it opens the right page.

## [0.12.1] - 2026-11-09

### Fixed

- **A chat's message count is no longer cut off** when it carries a workstream chip; the chip
  shortens instead. A board card's workstream suggestion keeps its dismiss × when the title is long.

### Changed

- **The header shows only the version** — the "agentic ops · live backend" tagline is gone.

## [0.12.0] - 2026-11-09

### Added

- **Search and clear the chat list.** A search box above the chats matches titles, capabilities,
  workstreams and message text. **Clear** deletes every chat except pinned ones and ones with a
  task still running.
- **Create and delete workstreams from the Workstreams view.** **+ Add workstream** names one and
  picks its chats; the × on a row deletes it. Its chats are kept.
- **Export only part of a snapshot.** Export now asks which stores to include (jobs, events,
  models…), all ticked by default. Importing a partial snapshot leaves the stores it lacks alone.

### Fixed

- **Returning to a chat whose task is still running no longer says "Resuming…"**, which read as
  if the task had paused. It now says the task is still working.
- **Opening a chat no longer moves it to the top of the list.** Only new activity in a chat does.
- **The factory reopens a ticket closed without merged code only once.** If it is closed as
  completed again, for example as superseded by another ticket, it now stays closed. It still
  holds back the factory's done verdict until it is closed as "not planned".
- **A run on a local model has more time left for its final answer.** It is now made to answer
  at 80% of its time limit instead of 90%, so a long review is less likely to time out with
  nothing reported. Set `OTTO_LOCAL_FORCE_REPORT_AT` to change this.
- **A local run's transcript now records the instructions Otto gave it alongside the request**,
  so you can see what a run was told when debugging it.

**Restart the worker** to pick these up.

## [0.11.1] - 2026-11-08

### Changed

- **A retried factory ticket continues its open PR instead of closing it and starting over.** Only
  a PR that conflicts with the base is rebuilt. **Restart the worker** to pick this up.
- **Code review reruns only look at the fix.** After the first round, a review reads what changed
  since the last one and raises only a must-fix on those lines. Anything else is listed as a
  follow-up, and factory mode files those as an issue after the merge. Reviewers also read a clone
  of the PR instead of fetching files one at a time, except one set up in a project's own repo,
  which keeps working there. **Restart the worker** to pick this up.

### Fixed

- **Factory sprints are told how long they have.** A sprint unblocks first, writes tickets from
  what it has read, and one that runs short reports what's left for the next.
- **A PR you merge by hand counts for the factory**, so the line isn't read as idle.
- **A factory ticket can no longer reach Done without merged code.** One closed as completed with
  no merged PR is reopened and sent to Blocked, and it holds back the factory's done verdict. An
  existing ticket like this will reappear once. Dropped tickets now close as "not planned".
- **A board PR with a long description closes its ticket when merged.** The closing line was being
  cut off, so a ticket stayed open after you merged its PR by hand.
- **A code ticket about a calendar no longer moves off your local model.** In a repo run, only
  wording that points at someone's calendar counts, such as "my calendar" or "Google Calendar".
  Other runs behave as before. **Restart the worker** to pick this up.
- **Your own chat messages now render markdown.** A message, or the ticket a board run started
  from, showed as one flat block with its headings, lists and line breaks lost; it now renders
  the same way Otto's replies do. A browser refresh picks this up.
- **Code blocks no longer vanish from rendered text.** A fence in a ticket saved with Windows line
  endings, or one sharing a line with other text, showed as a blank. Literal asterisks such as
  `2*3` or `rm *.log *.tmp` are also no longer turned into italics.

## [0.11.0] - 2026-11-06

### Added

- **Board cards show the ticket they belong to.** A card is labelled with the GitHub issue/PR or
  Jira ticket its run is about (from the request's links, the PR Otto opened, or the board issue
  that started it); a GitHub label links to it. **Restart the server** to pick this up.
- **Knowledge documents can be uploaded as files** (Knowledge → + Add document). Pick or drop
  PDFs, Word `.docx` or text files (several at once, each shown as a removable chip); each becomes
  its own document titled after the file, and a retry resends only the files that failed. PDF
  support needs the new `pypdf` requirement: **re-run `./install.sh`** (until then a PDF is
  refused with a reason, everything else works). Scanned PDFs have no text and are refused.

### Fixed

- **Scrolling up in Chat while Otto is replying no longer snaps back to the bottom.** The chat
  follows new text only while you're already at the bottom; sending a message still jumps down.
- **A local model's stream that fails partway is retried instead of ending the run**: an error sent
  inside the stream goes through the same classification as an HTTP status, and a stream cut off
  with no end marker no longer counts as a finished reply.
- **A code review or QA round that dies on a local backend gets one re-run on Claude**, as a dead
  fix round already did, rather than parking the PR as inconclusive. **Restart the worker** to pick
  this up.
- **A local model server dropping the connection no longer ends a run in seconds.** Otto now backs
  off and retries, including on TLS endpoints, and an outage that outlasts the retries shows as
  the server being unreachable, not a harness failure. **Restart the worker** to pick this up.
- **Review and QA rounds are no longer stopped by a word in an earlier round's report.** A fix
  report mentioning a "calendar day" read as a Google Calendar task, so the round moved off local
  or, with Claude fallback off, stopped the review. Your own request still counts.

## [0.10.0] - 2026-11-04

### Changed

- **Slack triggers can fire on people, not just bots** (Events → Triggers). A new *Who can fire it*
  picks listed bots, listed people, or anyone in the channel, so a channel like #access-requests
  can start runs. Human modes ignore joins, edits, bot posts and the reading account's own posts.
  An *anyone* trigger never auto-approves writes, and a run a person starts is always checked for
  write intent, retries included, so it can't slip past approval on a read-only route.
- Slack trigger matching takes plain phrases (*Only posts containing* / *Skip posts containing*,
  whole words, any case); the regexes moved under *Advanced*. A trigger can carry an optional
  title, shown on its card. Existing triggers keep working unchanged.
- Every version is now published as a GitHub Release with its changelog notes, so the
  repo's Releases panel lists what each tag shipped. Nothing changes on an install.
- The chat uses the full width of its pane instead of a narrow off-centre column; each side's
  bubbles hug their content and stop at 80% (question and approval cards still fill that
  width; on a phone Otto's replies stay full width), replies read larger with more line
  spacing, and the composer's placeholder sits level with its buttons.

### Fixed

- **A `git pull` no longer crashes runs started before the worker restarts.** Workflow code
  now loads once at startup like the rest, so an update takes effect on restart. Restart the
  worker.

## [0.9.1] - 2026-11-03

### Changed

- Delivery, the push notification's source line and the Slack/board bookkeeping hooks now
  dispatch through `integrations/`. Same behaviour, same stores, same schedules; a restart
  picks it up.
- `integrations/` declares which module owns each reply-target kind (Slack, GitHub,
  webhook). Declarations only this release; nothing dispatches through it yet.
- Guards ahead of the integrations refactor: one recorded poll history is replayed against
  all three poll workflows, and a test ratchets the core's per-vendor `reply_to` branches so they can
  only fall. Nothing operational changed.
- README rewritten as a short front page with screenshots; the long-form sections (repo
  mode, factory mode, phone access, backends, configuration, secrets) moved to
  `docs/guide.md`. Nothing operational changed.

### Fixed

- **A request naming one of your open PRs only to close or ignore it no longer works on it.**
  Otto checked that PR's branch out and reviewed the wrong diff; it now starts a fresh branch.
  Restart the worker.
- **A review or QA fix round that changes nothing now stops the loop for you.** Otto used to
  re-review the same unchanged PR until the round budget ran out. Restart the worker.
- **A chat follow-up whose task Otto wrote over several lines now runs.** Otto answered "say it
  in full" whenever its hand-off spanned more than one line, as long tasks with a requirements
  list do. Runs started before the upgrade keep the old behaviour; a restart picks it up.
- **A chat hand-off over the 8000-character limit is now logged** in the worker log, instead
  of only answering "say it in full". Nothing else changes.
- **A long chat no longer stops Otto from taking on a task.** A follow-up asking for work
  answered "I couldn't turn that into a task" once the conversation was long: the hand-off
  accepted at most 2000 characters and silently dropped longer ones. The limit is now 8000.
  A restart picks it up.
- **The mascot no longer waves in his sleep.** The welcome-back greeting fires only from the
  idle pose; a sleeping Otto stays asleep.
- **Saving Otto to a phone's home screen now installs the Otto icon** instead of a generic
  tile: a web manifest (`/manifest.webmanifest`, standalone display) and PNG icons under
  `/icons/` for both Android and iOS.
- **Every loading placeholder is the spinner.** Eleven views and modals painted the word
  "loading…" while they fetched; all of them now share the same spinner (`spinHTML`).

## [0.9.0] - 2026-10-31

### Added

- **Workstreams.** Group every chat about one ticket or PR. Chats that link the same GitHub
  issue/PR or Jira ticket group by themselves; a chat sharing a rare word with a workstream's name
  gets a one-click "Name?" suggestion; anything else is filed from its Swarm card
  (**+ Workstream**). Swarm board's title now switches to a **Workstreams** view listing them all,
  each opening a timeline of its chats, including runs the board no longer shows. A card's
  workstream chip filters the board to it. Existing chats join as they are next written.

### Fixed

- **Fast chat asks what you mean again.** An ambiguous message ("what is this alert?") gets the
  question box, as it does with Fast chat off, instead of a slow tool search that ends in "I can't
  tell". The question is checked at the same time as the existing write check, so it adds no wait.

## [0.8.7] - 2026-10-30

### Added

- **Fast chat** (Admin → Runtime settings → Routing, off by default). Web chat replies straight
  away, like Claude Code: the assistant answers in one turn, with no routing, clarify, plan preview
  or judge. Work that needs a change is handed off to a normal routed run, which still shows its
  plan and waits for your approval. A pinned `/capability`, a repo pick or plan mode takes the full
  path as before. A message that asks for a change skips the quick answer and goes straight to the
  approval path, and a quick answer that dies on a local model is retried once on Claude. In a chat
  running on Codex, a follow-up that asks for a change tells you to start a new chat instead.

### Fixed

- **A local-model Bash call that starts a background process (`cmd &`) returns at once** instead of blocking until the tool timeout, which then killed that process — a server started in one call is now still running in the next. Background jobs live for the rest of that run and are stopped when it ends. Output they write afterwards is read and dropped, so it can't fill memory or crash the process. A long result keeps its first and last lines, so a command's own final line isn't lost behind a server's startup logs. Output that isn't valid text no longer crashes the call.

## [0.8.6] - 2026-10-30

### Changed

- **The web UI works on a phone.** Below 680px wide:
  - The tabs become a bottom bar: Chat, Board, Jobs, Audit, and More for the rest.
  - The chat list becomes a collapsible strip above the conversation. It used to be hidden
    with no way to reach it.
  - Run options start collapsed and close when you send.
  - Admin's wide tables become cards, and a section's buttons show only once it is open.
  - Empty board columns shrink to a row of count tiles.
  - Forms and the plan approval open as bottom sheets.

  Nothing changes on a desktop. To reach Otto from a phone, follow the README's "From your
  phone" section: put Otto behind a private tunnel such as `tailscale serve`, add that URL to
  `OTTO_ALLOWED_ORIGINS` and `OTTO_CLICK_URL`, and restart.

## [0.8.5] - 2026-10-30

### Changed

- **Post-PR fix rounds run on your local model.** They used to go to Claude whatever you
  assigned, so a local-only install could not fix its own review or QA findings. They now run
  on the execution model you picked. If a local round fails and Claude fallback is on, that one
  round is re-run on Claude; with fallback off (`OTTO_LOCAL_FALLBACK=0`) it stays local.

### Fixed

- **Local runs deliver their report instead of timing out.** A local model told to wrap up
  kept calling tools until the deadline, and the run returned only "(timed out)". Three
  turns after that notice, or once 90% of the run's time is used, it is offered no tools and
  must answer. Tune with `OTTO_LOCAL_WRAP_UP_GRACE_TURNS` and `OTTO_LOCAL_FORCE_REPORT_AT`.
- **A worker restart during review or QA no longer fails the run.** A run whose PR was already
  open showed up as `workflow_error`; it now stops as review/QA inconclusive and says why.

Restart the worker to pick these up.

## [0.8.4] - 2026-10-29

### Fixed

- **Local models run on macOS.** A local execution model used to stop every run with "no
  working `bwrap`", since `bwrap` is Linux-only. On a Mac the run's shell is now sandboxed by
  macOS's own `sandbox-exec`: it still cannot read Otto's keys, `.env` or other credential
  stores, nor the Keychain where Claude's login lives. `gh` keeps working, and `ps`/`top` do not
  (use `pgrep`). Codex still needs `bwrap`. Restart the worker to pick it up.

## [0.8.3] - 2026-10-29

### Fixed

- **`regress.py` no longer writes into your audit trail.** Its plan-preview cases recorded rows
  under the run id `preview`, which the scorecard and `insights.py` counted as real runs and
  spend. Rows written before this fix stay, because the trail is immutable; filter out the
  `preview` run id when you read it.

## [0.8.2] - 2026-10-29

### Changed

- **Each card in "Needs a look" says what to do next.** It leads with "Suggested: Retry",
  "Accept" or "Dismiss" and highlights that button. It suggests Retry when the cause has passed
  (a usage limit, a crash, review findings to fix), Dismiss when a later run already took over or
  you stopped the run, and Accept only for a result that was posted but not verified. Where only
  reading the PR can tell, it suggests nothing.
- **A card a later run has already handled leaves "Needs a look" by itself.** Once the ticket's
  next run, or a Retry, finishes cleanly, the old card is hidden.

## [0.8.1] - 2026-10-28

### Changed

- **Plans for a deny or restriction add an observation window only when they need one.** When
  the repo already shows who can reach the thing (a bucket or IAM policy, an allowlist, a
  NetworkPolicy), the plan checks those callers directly. A window is kept only for callers
  the code cannot show, and the plan now says why it needs one. Restart the worker to pick it up.

## [0.8.0] - 2026-10-28

### Changed

- **Saving the Factory config no longer starts the factory.** A new factory is saved on hold;
  press **Start** in Admin → Mode once the GitHub events are wired. **Pause** stops new sprints
  and tickets but keeps the budget, counters and board settings, and runs already going finish.
  A factory already running when you upgrade keeps running.

### Fixed

- **QA can build and render test pages.** Every PR workspace now has a git-ignored
  `.otto-scratch/` folder, and the QA tester is told to use it (not `/tmp`) and to try a
  headless browser before calling a layout claim unobservable, and to rerun a check whose
  output it lost rather than report it as done. Its `/tmp` setups were refused
  mid-run, which marked rendering checks inconclusive.
- **Otto's runs no longer pick up your interactive permission mode.** Each run now passes an
  explicit permission mode, so a `"defaultMode": "auto"` in `~/.claude/settings.json` no longer
  puts an auto-mode check in front of every shell command an unattended run makes. Your own
  `permissions.deny` rules still apply, and the QA tester is told not to use `rm -rf`
  (`npm ci` already gives a clean install).
- **A board run that fails outright now stays in Blocked.** Its "something went wrong" reply
  moved the card on to the review column, so when the factory resumed after a usage limit it
  found nothing to re-queue and a product manager retry was spent on it instead.
- **A factory stop can no longer leak one more ticket.** A board poll running at the moment the
  factory stopped (at its budget, say) started the next Ready card as an ordinary board run,
  outside the budget and with every MCP server. The poll now re-checks both switches just before
  it starts each run.
- **A running factory no longer sends its failed runs to Needs-you.** Its sprints already retry
  a Blocked ticket twice and then close it with a reason, so those cards only waited for someone
  to dismiss them. They show again if the factory is paused or stops, and a stop notifies you.
- **A factory sprint card in Needs-you has no Retry button.** A retried sprint ran as an
  ordinary run beside the factory's own sprints, outside its budget and WIP cap, and worked the
  same tickets. The card now clears itself once the factory's next sprint has run.
- **A Needs-you entry now records why it stopped.** Failed merges and review or QA findings
  now save their cause in the audit trail. Before, the trail showed only the reason code.
- **Board runs for the same issue number in different repos no longer share a run.** A board
  run's id and chat thread now include the issue's repo (`gh-issue-2-owner-repo`). Before this,
  issue #2 in two repos shared one chat thread and one audit history, and one could wait for the
  other to finish. Cards already In Progress keep their old id and the reaper still finds them.
  Old chat threads stay where they are; a re-readied card starts a new thread.
- **One ticket, one open PR.** A run stopped by Claude's usage limit no longer pushes its
  half-finished work as a PR. When a board card runs again, its new PR closes the earlier run's
  PR (the branch is kept, so you can reopen it). Retry on a board card now starts the card's next
  run instead of a separate one, and refuses while the card is already running again.
- **A usage limit hit while judging is reported as the usage limit.** It used to show as
  `workflow_error`, which looked like an Otto bug and invited a Retry that hit the same limit.
- **The `needs-human` label now lands on repos that didn't have it.** Otto creates the label
  when it is missing. Before this, a stuck or failed ticket in such a repo got no label.
  **Restart the worker after upgrading.**

## [0.7.3] - 2026-10-27

### Fixed

- **Code review and QA can now compare a PR against its base branch.** Each workspace Otto
  cloned for a PR was missing the commit where the branch split off, so `git diff main...HEAD`
  failed with "no merge base". QA marked clean PRs inconclusive and they landed in Needs you.
  **Restart the worker after upgrading.**

## [0.7.2] - 2026-10-27

### Fixed

- **An approved plan that edits one of your repos now runs in a clone and opens a draft PR.**
  When a request didn't name the repo but the plan you approved did ("in `infra`, change
  `frankfurt.tf`"), the run had no clone, couldn't write to your checkout, and delivered nothing.
  **Restart the worker after upgrading.**

## [0.7.1] - 2026-10-25

### Fixed

- **A run that posts something is judged on what it posted.** A capability whose instructions
  set the format of a Slack message, comment or ticket was failed when its closing summary
  didn't repeat that format, even though the posts met it. Because a run that has already
  posted is never retried, these runs landed in Needs you. **Restart the worker after upgrading.**

## [0.7.0] - 2026-10-23

### Added

- **A health report on the Audit tab.** Runs, judged pass rate, what needs attention and why,
  how often you overruled the judge, and spend, each against the previous 7 or 30 days, with a
  per-day chart and breakdowns by cause, judge, capability, stage and tier call. The same report
  runs from a terminal: `./.venv/bin/python insights.py --since 7d` (`--changes-only` prints
  nothing in a quiet week, so it suits a weekly cron). **Restart the server after upgrading.**
- **The audit trail is paged**, 50 actions at a time; totals still cover the whole trail.
- **An `otto-setup` skill.** In a Claude Code session in the Otto checkout, ask it to "set up
  Otto" and it configures models, repos, MCP servers, jobs, events and Slack through Otto's own
  API. It never asks you to paste a secret.

### Changed

- **Each job firing and each webhook event opens its own chat thread.** Jobs used to pile every
  firing into one chat, and webhook runs recorded no chat at all. **Restart the worker after
  upgrading.**
- **Routing and judge decisions are kept 30 days** (was 7), so the health report can compare a
  full month. `OTTO_TIER_LEDGER_TTL_H` still overrides it.
- **The board's "Needs review" column is now "Needs a look"** — a failed code review lands
  there, and the old name read as the review stage. Each column has its own colour, new cards
  animate in, and empty columns are all the same size.
- **The `audit-runs` skill starts from the health report** and reads which judge failed a run.
- Otto waves hello, shows hearts when clicked, and plans on a landscape whiteboard.

## [0.6.3] - 2026-10-22

### Fixed

- **Buttons that ask "are you sure?" work again.** Evict selected, forget, remove, terminate,
  clear and post-review could silently do nothing in Chrome because the browser cancelled its own
  confirmation popup without showing it. They now ask in an in-app dialog. Takes effect on a page
  refresh.

## [0.6.2] - 2026-10-22

### Fixed

- **A project capability no longer edits your own checkout.** A write run of a capability that
  lives in a registered repo's `.claude/` now works in an isolated clone of that repo and opens
  a draft PR — including runbook, schedule and Slack runs, which used to run in (and branch and
  commit on) the live checkout. **Restart the worker after upgrading.**

## [0.6.1] - 2026-10-22

### Changed

- **A runbook's Request is now a multi-line box.** Long requests wrap instead of scrolling
  sideways in Jobs → Add/Edit runbook. Multi-line fields in every form also get the same
  border as the other inputs, and Notes is no longer capped at five lines. Takes effect on a
  page refresh.

### Fixed

- **PR descriptions are no longer cut off mid-sentence.** A long request now shows its first
  line in the body, and the full text sits in a collapsed "Full request" block. A long run
  summary ends on a word with a visible "(truncated)" note. **Restart the worker after
  upgrading.**
- **Post-PR review and QA rounds no longer move the goalposts.** Each re-review is now told what
  earlier rounds found and what each fix did, so it checks those first and can't silently ask
  to undo a fix it asked for. Before, a PR could use up every round and land on Needs-you with
  findings that contradicted the round before. **Restart the worker after upgrading.**

## [0.6.0] - 2026-10-21

### Added

- **Chat replies stream as they are written.** The answer appears in the chat while the model
  is still generating it, instead of only once the whole run finishes (Claude and local models;
  not Codex). Memory learning now happens after the reply, and several pre-run checks run side
  by side, so a turn starts and ends sooner. **Restart the worker after upgrading.**
- **Slack triggers take an *ignore* pattern** (Events → Triggers). A post it matches never
  starts a run, whatever *match* says — e.g. `(?i)\bis closed\b` stops an alert's closing post
  from opening a full investigation.
- **A Models step in the setup wizard** explains what each phase does, which deserve a strong
  model, and flags local/hosted models with no turn limit (they get the default of 60).
- **Local models can use an agent's skills.** An agent's `skills:` are listed to the run and a
  `Skill` tool loads them, instead of the model rebuilding each one from scratch in the shell.

### Changed

- **A local run near its turn or time budget is told to wrap up and report** (at 75%,
  `OTTO_LOCAL_WRAP_UP_AT`), and its last turn has no tools — so it returns what it found rather
  than a bare "hit the turn budget" error.
- **In Brainstorm, a follow-up stays in the brainstorm.** Asking it to "go do it" no longer
  hands off to a write task; start a new run for that.

### Fixed

- **Board buttons (Terminate, Retry, Approve, Dismiss) work on the first click** — a background
  refresh landing mid-click used to swallow it.

## [0.5.0] - 2026-10-18

### Added

- **Skip approval in chosen Slack channels** (Events → Slack bot → *Skip approval in these
  channels*). A request from you or an approver that needs only tools you ticked *safe* already
  ran without a gate in a DM; listing a channel the bot reads allows the same there. Only list
  channels nobody else posts in — anyone posting there can steer a run nobody approves. Empty by
  default, so existing installs are unchanged.

### Fixed

- **A Slack request Otto hands off to a write task shows its approval in the chat.** Reopening
  that conversation used to show "running" with no plan to read, approve or revise.
- **An approval only counts for the plan you saw.** The chat, board, Slack and ntfy buttons now
  refuse a decision if the gate was already decided elsewhere, a revised plan is being written,
  or a newer plan replaced the one you were shown. Before, approving during a "Request changes"
  round ran the revised plan unread, and a late Decline could overturn an approval. A refused
  decision says so instead of reporting it as applied. An ntfy button tapped while the worker is
  restarting stays usable.

**Upgrading:** restart the worker (`./run.sh`) along with the server. Until it restarts, every
approval is refused.

## [0.4.0] - 2026-10-18

### Added

- **Onboarding and a guided tour** (header → Setup). On first load Otto asks what you'll use it
  for, how to trade cost against quality, and what it should reach (Slack, email, calendar,
  GitHub…). It shows the exact runtime-settings changes before applying them, lists which
  integrations are connected and where to connect the rest, then tours the UI. Skippable, and
  safe to re-run: applying the same answers twice changes nothing. Existing installs see it once
  on their next page load — Skip dismisses it.
- **Slack and GitHub setup guides** (Events → *setup guide* on each section). Step-by-step:
  creating the Slack app and its scopes, adding the token, choosing who Otto answers; signing in
  `gh`, connecting a project board, PR reviews and repos. Each step shows whether it's already
  done on this install and opens the existing configure form; the guide resumes at the first
  step still to do.

## [0.3.0] - 2026-10-17

### Added

- **Factory mode** (Admin → Mode → Start factory). Point it at an empty registered repo with a
  seed idea — or at one with code, saying what to finish or add — and a budget, and a PM plans tickets on your GitHub board, the worker builds
  them one at a time, and a PR that passes review **and** QA merges itself. It writes a
  `GOALS.md` and a cited `SPEC.md`, playtests `main` after each merge, and stops on its budget,
  a stall or a clean DONE — notifying you each time. A spent Claude usage limit pauses it until
  Claude answers again. **Before enabling:** your `gh` login needs the `project` scope
  (`gh auth refresh -h github.com -s project`), the board needs Ready, In progress, In review,
  Done and **Blocked** columns, and you choose which MCP servers its runs may use (none by
  default). Back to Manual restores your board settings.

### Changed

- **A board card moved back to Ready runs again.** It used to sit in Ready forever after its
  first run; each re-run is now a new generation (`gh-issue-N-r1`, `-r2`…).
- **A PR built from a board ticket closes that issue when it merges.** Board PRs used to leave
  their issue open.
- **QA runs inside a fresh clone of the PR**, so it can run the repo's own tests and lint, and
  its report lists every acceptance criterion with its evidence. PRs used to come back
  INCONCLUSIVE for checks QA was never able to run, or simply didn't name.
- **A criterion only CI can prove (e.g. "passes in CI") no longer makes QA inconclusive** when
  QA ran the same commands locally and they passed.

### Fixed

- **A column added to the board is seen straight away.** The board's columns were cached for
  an hour, so a column added after Otto first read the board stayed invisible to it.

### Security

- **The API now requires a login.** Every `/api/*` route needs this install's token, so a run's
  own shell can no longer approve its own gate, release the pause or read your stores over
  `localhost` (#217, #3). **After upgrading, restart Otto, then run `./run.sh login` and open the
  link** (or paste `data/.api/token` into the login screen). Each browser gets a session you can
  revoke in Admin → Browser sessions. **Scripts calling the API must send
  `X-Otto-Token: $(cat data/.api/token)`**, and a JSON body must be sent as
  `Content-Type: application/json` or it is refused with 415. Webhooks and ntfy gate buttons
  are unchanged.
- **`claude -p` runs now start under `bwrap`**, which hides the token from them. Install
  bubblewrap if `python3 doctor.py` warns `api token mask`; without it a run can still read the
  token.
- `/api/wf/signal` only accepts `approve`, `clarify` and `revise_plan`; anything else is a 400.

### Changed

- **The models list can be dragged into order.** Each row has a grip on the right; drag it to
  rearrange the pool, the same way the Jobs tab reorders. The order is cosmetic with one
  exception the grip's tooltip names: between two models of the same tier, the higher row wins —
  escalation, downshift and the Claude fallback each take the first entry whose id matches their
  tier, so ordering two opus rows decides which one they use. Dropping a row does not reload the
  panel, so the page stays where you were reading.
- **Claude models can be removed from the pool.** The × was hidden on those rows; it is there
  now, and the picker adds them back. Two guards come with it: the last entry of all is refused
  (an empty pool is refilled with the default tiers on the next read, so the delete would look
  like it did nothing), and removing the last *Claude* row asks first, naming the model that
  Claude fallback, escalation and the plan preview will use instead — a model id that no row in
  the table shows.

### Changed

- **Adding a model checks the id before it saves.** A typed model id used to be stored
  unchecked, so a typo landed in the pool with a green "saved" and an empty health column — and
  Claude, Codex and hosted entries are only probed when you ask, so nothing contradicted it
  until you pressed `test` on the row. Add now runs that probe first and shows the failure in
  the form. It is advice, not a gate: press Add again to store the entry anyway, which you want
  for a server that is temporarily down or a vendor that serves an id it does not list.
- **`test` on a Codex row stops reporting a missing endpoint.** A Codex entry is not supposed to
  have one (`codex exec` signs in itself); the row now reports whether the CLI runs.

### Added

- **Admin lists the Claude models for you.** "+ Add Claude" in the LLM models section offers
  the Claude tiers as picks instead of asking you to type a model id from memory. With
  `ANTHROPIC_API_KEY` set the list is live from the Anthropic API; without one there is nothing
  to enumerate (Claude runs through the CLI's own login), so it shows Otto's built-in list and
  says so on the panel.

### Fixed

- **Adding Fable in Admin now works.** A one-off migration for a since-revived model was
  stripping every pool entry whose name or id contained `fable` on every read, so the model
  saved without an error and was gone by the time the page reloaded. Fable is also offered as a
  Claude tier now (`claude-fable` -> `claude-fable-5-1`). An entry you added before this fix was
  stored, only hidden, so it reappears on upgrade with nothing to re-enter.

- **A browser tab left open no longer polls Otto forever when the server is down.** The UI's
  timers now pause while the tab is in the background and back off when a read fails (doubling
  to 60s, back to full rate on the first success), instead of holding a fixed rate for the life
  of the tab. Nothing to do: a hidden tab refreshes the moment you switch back to it.

## [0.2.0] - 2026-09-19

### Changed

- **The approval plan can be written by a non-Claude model.** The PLAN phase (Admin → phase
  matrix) accepts a local or hosted model: Otto now has a read-only plan mode of its own, so
  the pick runs for real instead of silently falling through to Sonnet.
  **If your `data/models.json` already had a non-Claude model assigned to `preview`,** it was
  being ignored and Sonnet wrote every plan — after this upgrade that assignment starts taking
  effect, and your plans will change. Re-tick the PLAN column if you want Sonnet back. This
  phase has no retry ladder above it and its output is what you approve, so pick deliberately.
- The plan pass's shell is confined by `bwrap` (read-only filesystem, scratch `/tmp`, Otto's
  own state masked) where the kernel supports it, and by an argv-only command allowlist where
  it does not — the transcript records which served each run. Neither confines the network:
  the approval gate is still what stands between a plan pass and a remote write.

- **An MCP server you add is now stored inactive until you activate it.** Registering one
  writes a command line that Otto spawns on your machine as you, so adding it and allowing it
  to run are now two steps: Admin → MCP servers shows a new server with the exact command line
  and an Activate button. **Servers already in `data/mcp-servers.json` keep working** — the new
  flag is only applied to what is added from here on, including profile/bundle imports. Adds,
  activations and removals are recorded in the audit trail.

### Added

- The running version is shown beside the wordmark in the header, with the commit sha in its
  tooltip, and served by `/api/health` — so "which build is this?" is answerable from the
  browser during a support conversation.
- This changelog, and `docs/releasing.md`: what Otto's version number promises an operator,
  and `release.py` to cut a release from it.

### Fixed

- **The swarm board no longer calls a hosted frontier model "local".** A card's model chip
  names the class of model that served the attempt — `local ·` for a model on your own
  endpoint, `hosted ·` for a vendor API — instead of prefixing both "local ·" because Otto's
  own runtime drives them the same way. Finished runs keep the label they were recorded with.
- **A killed run no longer leaves its commands running.** `claude -p`, the local runtime's Bash
  tool and each MCP server now get their own process group, and every kill path signals the
  group. Before this, a watchdog or supervisor abort firing mid `Bash(terraform apply …)` killed
  only the CLI — the command itself, and Claude Code's own MCP servers, kept running while the
  ladder started a retry in the same workspace. **If you have been restarting the worker to
  clear stray `npx`/`node` processes, that should stop being necessary.**
- **A finished turn is no longer reported as a timeout.** The watchdog stayed armed while the
  CLI was shutting down, so a turn that had completed and been billed could come back as
  `(timed out)` with a cost of 0 — and burn a harness retry re-running work that had succeeded.
  A `result` now outranks the watchdog; the late kill is still recorded in the transcript.
- **An MCP server that fails to start is shut down instead of left running.** A handshake that
  timed out, or a tool listing that failed, leaked the server process for the life of the worker.
- **A pinned chat is no longer deleted when the history is trimmed.** The store keeps the 100
  most recent chats; the trim ranked purely by recency while the sidebar floats pins to the
  top, so a pinned thread left idle long enough dropped off the end and took its messages with
  it. Pinned chats are now exempt from the cap and spend no slot against it — the 100 counts
  unpinned chats. **Anything already trimmed is gone**; this only stops it happening again.

### Removed

- **The two one-shot migration scripts are gone** (`migrate_to_sqlite.py`, `migrate_model_ids.py`).
  Both predate the first public release: Otto has stored its history in `data/otto.db` and
  recorded canonical model ids since 0.1.0, so there is no install for either to run against.
  If yours still has the frozen `data/*.json`, `data/*.log` and `otto.db.pre-*` files the first
  of them read, `docs/operating.md` now says which ones are safe to archive and which one
  (`schedules.json`) is still read at startup.

### Security

- **Error text from the server is escaped before it reaches the page.** Thirteen of the UI's
  catch blocks wrote a failed request's error straight into `innerHTML`, and several server
  errors echo a field of the request back (`unknown capability '<name>'`) — so a crafted
  request could put markup on the page of whoever triggered it. Nothing for an operator to do;
  the API is still unauthenticated and local-only, which is what bounded this to begin with.

- **A GitHub ticket or PR title can no longer break out of its own data fence.** Text Otto did
  not write — an issue body from the board queue, a pull request title from the review queue —
  is wrapped in a fence and labelled as data rather than instructions. The fence was written
  three times and only one copy escaped a closing marker found inside the text, so a ticket
  containing `"""` ended it early and whatever followed read as instructions to the run.
  All three now share one implementation. Nothing for an operator to do; the capability's
  static risk and the approval gate were, and remain, the real guard.

## [0.1.0] - 2026-09-04

Initial public release.

- Chat UI that routes a request to one of your own Claude Code subagents or skills, clarifies
  when it must, gates writes behind an approval preview, and runs it via `claude -p`.
- Durable run pipeline on Temporal: verify → retry → escalate, LLM supervisor, per-run cost
  budget, and stuck-run recovery that surfaces to a human instead of vanishing.
- Five ingresses — web chat, Temporal schedules, webhooks, GitHub board, Slack — plus GitHub
  PR reviews.
- Isolated repo workspaces: clone, branch, draft PR, then bounded code-review and QA rounds.
- Memory, solutions, behaviours, knowledge and an immutable audit trail in SQLite.
- Model gateway with a local (OpenAI-compatible) backend beside the Claude one, MCP over
  stdio, and file-safety guardrails on both.

[Unreleased]: https://github.com/wonkylabz/otto/compare/v0.19.6...HEAD
[0.19.6]: https://github.com/wonkylabz/otto/compare/v0.19.5...v0.19.6
[0.19.5]: https://github.com/wonkylabz/otto/compare/v0.19.4...v0.19.5
[0.19.4]: https://github.com/wonkylabz/otto/compare/v0.19.3...v0.19.4
[0.19.3]: https://github.com/wonkylabz/otto/compare/v0.19.2...v0.19.3
[0.19.2]: https://github.com/wonkylabz/otto/compare/v0.19.1...v0.19.2
[0.19.1]: https://github.com/wonkylabz/otto/compare/v0.19.0...v0.19.1
[0.19.0]: https://github.com/wonkylabz/otto/compare/v0.18.4...v0.19.0
[0.18.4]: https://github.com/wonkylabz/otto/compare/v0.18.3...v0.18.4
[0.18.3]: https://github.com/wonkylabz/otto/compare/v0.18.2...v0.18.3
[0.18.2]: https://github.com/wonkylabz/otto/compare/v0.18.1...v0.18.2
[0.18.1]: https://github.com/wonkylabz/otto/compare/v0.18.0...v0.18.1
[0.18.0]: https://github.com/wonkylabz/otto/compare/v0.17.5...v0.18.0
[0.17.5]: https://github.com/wonkylabz/otto/compare/v0.17.4...v0.17.5
[0.17.4]: https://github.com/wonkylabz/otto/compare/v0.17.3...v0.17.4
[0.17.3]: https://github.com/wonkylabz/otto/compare/v0.17.2...v0.17.3
[0.17.2]: https://github.com/wonkylabz/otto/compare/v0.17.1...v0.17.2
[0.17.1]: https://github.com/wonkylabz/otto/compare/v0.17.0...v0.17.1
[0.17.0]: https://github.com/wonkylabz/otto/compare/v0.16.0...v0.17.0
[0.16.0]: https://github.com/wonkylabz/otto/compare/v0.15.0...v0.16.0
[0.15.0]: https://github.com/wonkylabz/otto/compare/v0.14.0...v0.15.0
[0.14.0]: https://github.com/wonkylabz/otto/compare/v0.13.0...v0.14.0
[0.13.0]: https://github.com/wonkylabz/otto/compare/v0.12.1...v0.13.0
[0.12.1]: https://github.com/wonkylabz/otto/compare/v0.12.0...v0.12.1
[0.12.0]: https://github.com/wonkylabz/otto/compare/v0.11.1...v0.12.0
[0.11.1]: https://github.com/wonkylabz/otto/compare/v0.11.0...v0.11.1
[0.11.0]: https://github.com/wonkylabz/otto/compare/v0.10.0...v0.11.0
[0.10.0]: https://github.com/wonkylabz/otto/compare/v0.9.1...v0.10.0
[0.9.1]: https://github.com/wonkylabz/otto/compare/v0.9.0...v0.9.1
[0.9.0]: https://github.com/wonkylabz/otto/compare/v0.8.7...v0.9.0
[0.8.7]: https://github.com/wonkylabz/otto/compare/v0.8.6...v0.8.7
[0.8.6]: https://github.com/wonkylabz/otto/compare/v0.8.5...v0.8.6
[0.8.5]: https://github.com/wonkylabz/otto/compare/v0.8.4...v0.8.5
[0.8.4]: https://github.com/wonkylabz/otto/compare/v0.8.3...v0.8.4
[0.8.3]: https://github.com/wonkylabz/otto/compare/v0.8.2...v0.8.3
[0.8.2]: https://github.com/wonkylabz/otto/compare/v0.8.1...v0.8.2
[0.8.1]: https://github.com/wonkylabz/otto/compare/v0.8.0...v0.8.1
[0.8.0]: https://github.com/wonkylabz/otto/compare/v0.7.3...v0.8.0
[0.7.3]: https://github.com/wonkylabz/otto/compare/v0.7.2...v0.7.3
[0.7.2]: https://github.com/wonkylabz/otto/compare/v0.7.1...v0.7.2
[0.7.1]: https://github.com/wonkylabz/otto/compare/v0.7.0...v0.7.1
[0.7.0]: https://github.com/wonkylabz/otto/compare/v0.6.3...v0.7.0
[0.6.3]: https://github.com/wonkylabz/otto/compare/v0.6.2...v0.6.3
[0.6.2]: https://github.com/wonkylabz/otto/compare/v0.6.1...v0.6.2
[0.6.1]: https://github.com/wonkylabz/otto/compare/v0.6.0...v0.6.1
[0.6.0]: https://github.com/wonkylabz/otto/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/wonkylabz/otto/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/wonkylabz/otto/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/wonkylabz/otto/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/wonkylabz/otto/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/wonkylabz/otto/releases/tag/v0.1.0
