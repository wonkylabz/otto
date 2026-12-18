**Review of PR #42: Fix Thinking=false to send reasoning_effort off**

> **Scope:** `Thinking=false` now sends `reasoning_effort: "off"` next to `enable_thinking: false`. `Thinking=true` and unset are unchanged. Tests are rewritten to compare the decoded JSON.
> **Blast radius:** Low. The change is one request field in `openaiclient`, and only for callers that set `Thinking=false`, which is the picker.

I read the diff in `workflows/src/openaiclient/client.go` and `client_test.go` and grepped the repo for other `chat_template_kwargs` users. I did not run the tests or the model.

**[praise][testing]** The tests assert exact decoded-JSON equality for all three cases (false, true, unset), which is stricter than the old substring check.

**[nitpick]** `workflows/src/openaiclient/client.go:73-76` — The fix is correct and minimal. One caveat: `reasoning_effort: "off"` goes to every endpoint that receives `Thinking=false`, including prd-eu's qwen38. vLLM normally ignores template kwargs a template doesn't use, so I don't expect a failure. This is unconfirmed, as the PR notes.

**[nitpick]** `tools/llm-probe/main.go:105` — The `-no-reasoning` preset still sends only `{"enable_thinking":false}`. Against Qwen4 with a server default of `xhigh`, that preset would hit the same "conflict thinking settings" error. It is a separate tool, so it can be a follow-up. The PR2 plan already touches the `llm-probe` skill.

I found no must-fix or should-fix issues.

Approve

PASS
