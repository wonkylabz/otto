"""Otto unit tests — cost, privacy, memory and report shaping.

Shared fixtures and the reason this suite is split by layer: test_support.py.
"""
import contextlib
import inspect
import io
import importlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
import unittest
from unittest import mock
import unittest.mock
import claude_cli
import config
import contracts
import delivery
import audit
import engine
import memory
import gateway
import knowledge
import privacy
import registry
import supervisor
import ui

try:                                       # the Temporal layer — absent under a bare python3
    import activities   # noqa: F401 - the import IS the probe; deleting it strands _HAS_TEMPORAL True
    import workflows    # noqa: F401 - and every Temporal test then fails instead of self-skipping
    _HAS_TEMPORAL = True
except Exception:  # noqa: BLE001
    _HAS_TEMPORAL = False

from test_support import setUpModule  # noqa: F401 - unittest calls it per module
from test_support import (_Cap, _FAKE_MCP_SERVER, _cap_stub, _fake_embed, _patched_registry_dirs, _storage_hammer, ui_src, workflow_src)  # noqa: F401


class RedactTests(unittest.TestCase):
    """supervisor.redact / compact_event scrub secret-shaped substrings before a transcript
    line reaches the chat's live-progress blob or the supervisor's prompt (issue: a tool_result
    echoing credentials was rendered verbatim in the UI)."""

    def test_secret_kv_and_token_shapes_are_scrubbed(self):
        cases = [
            ('{"api_key": "sk-ABCDEF0123456789ABCDEF"}', "sk-ABCDEF0123456789ABCDEF"),
            ("export AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMIK7MDENGbPxRfiCYEXAMPLEKEY", "wJalr"),
            ("password=hunter2superlong", "hunter2superlong"),
            ("Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.payload.sig", "payload"),
            ("token AKIAIOSFODNN7EXAMPLE here", "AKIAIOSFODNN7EXAMPLE"),
            ('ghp_0123456789abcdefghijABCDEFGHIJ0123', "ghp_0123456789"),
        ]
        for text, secret in cases:
            out = supervisor.redact(text)
            self.assertNotIn(secret, out, f"leaked in: {text!r} -> {out!r}")
            self.assertIn("[redacted]", out)

    # One sample per pattern, in PLAIN PROSE: beside `token=` the key/value rule hides a dead one.
    # Split so no scanner reads this file as a leak.
    SAMPLES = (
        "ey" + "JhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2lnbmF0dXJl",
        "Bearer " + "aB3dE5gH7jK9mN1p",
        "sk-" + "ant-api03-AbCdEf0123456789GhIjKl",
        "sk-" + "AbCdEf0123456789GhIj",
        "gh" + "p_0123456789abcdefghijABCDEFGHIJ0123",
        "github" + "_pat_11ABCDEFG0abcdefghijkl_mnopqrst",
        "xo" + "xb-123456789012-abcdefGHIJKL",
        "AK" + "IAIOSFODNN7EXAMPLE",
        "AI" + "zaSyA0123456789abcdefghijklmnopqrs",
        "AT" + "ATT3xFfGF0abcdefghijklmnop=ABCD",
        "https://hooks.slack.com/" + "services/T000/B000/abcdefGHIJKL",
        "https://discord.com/api/webhooks/" + "123456789/abcdef_GHIJKL",
        "-----BEGIN RSA PRIVATE KEY-----\nMIIEabc\n-----END RSA PRIVATE KEY-----",
        "https://user:hunter2pass" + "@example.com/x",
        "password=" + "hunter2superlong",
    )

    def test_every_pattern_is_the_only_thing_scrubbing_its_own_sample(self):
        """Five patterns could be deleted with the suite green, so each must now earn its place."""
        pats = privacy._SECRET_PATTERNS
        self.assertEqual(len(self.SAMPLES), len(pats), "a new pattern needs a sample here")
        never = re.compile(r"(?!)()")
        for i, sample in enumerate(self.SAMPLES):
            text = f"I saw {sample} in the log"
            with self.subTest(pattern=pats[i].pattern[:40]):
                self.assertNotEqual(privacy.redact(text), text)
                self.assertIn(privacy.REDACTED, privacy.redact(text))
                without = (*pats[:i], never, *pats[i + 1:])
                with unittest.mock.patch.object(privacy, "_SECRET_PATTERNS", without):
                    self.assertEqual(privacy.redact(text), text, "another pattern covers this one")

    def test_vendor_key_formats_are_scrubbed_as_the_vendors_actually_issue_them(self):
        # Written from the REAL key formats, not from the regex. The old alnum-only body stopped
        # at the hyphen in `sk-ant`, so every Anthropic key — the one credential this tool
        # actually handles — passed straight through all four egresses. The case above used
        # `sk-ABCDEF…`, a fixture shaped to match the pattern, so it could never have caught it.
        for key in ("sk-ant-api03-AbCdEf0123456789GhIjKlMnOpQrStUvWxYz-AA",   # Anthropic
                    "sk-proj-AbCdEf0123456789GhIjKlMnOpQrStUv",               # OpenAI project
                    "sk-AbCdEf0123456789GhIjKlMnOpQr",                        # OpenAI legacy
                    "rk-AbCdEf0123456789GhIjKlMnOpQr"):
            out = supervisor.redact(f"the key is {key} ok")
            self.assertNotIn(key, out, f"leaked: {key}")
            self.assertIn("[redacted]", out)

    def test_an_incoming_webhook_url_keeps_its_host_and_loses_its_secret_path(self):
        # Real formats. The publish detector (`claude_cli.published_actions`) traces the Bash
        # line that posted, and a webhook URL on a curl line IS the credential.
        # Assembled so push protection does not take the fixture for a live URL.
        slack_url = "https://hooks.slack.com/" + "services/T0123ABCD/B0456EFGH/abcdEFGHijklMNOPqrstUVwx"
        discord = ("https://discord.com/api/webhooks/123456789012345678/"
                   "AbCdEf-GhIjKlMnOpQrStUvWxYz0123456789abcdefGHIJklmnopQRSTuvwxYZ01234567")
        self.assertEqual(supervisor.redact(f"curl -d @m {slack_url}"),
                         "curl -d @m https://hooks.slack.com/[redacted]")
        self.assertEqual(supervisor.redact(f"curl {discord}"),
                         "curl https://discord.com/api/webhooks/[redacted]")
        once = supervisor.redact(slack_url)
        self.assertEqual(supervisor.redact(once), once)

    def test_an_atlassian_api_token_is_scrubbed_in_the_shapes_it_actually_appears_in(self):
        # Real format: `ATATT3x` + a 192-char base64url body WITH `=` padding (`ATCTT3x` for
        # the scoped kind). An alnum-only body would stop at the padding — the same mistake
        # that let every `sk-ant-…` key through. Bare, and on a curl line, are the two shapes
        # `web-51db95a8` actually produced; the k/v pattern only ever caught the third.
        tok = "ATATT3xFfGF0" + "Qw9zK2mV7nB4pL1sX8tR3yH6jD5gA0cE" * 5 + "aB2c=="
        for text in (tok,
                     f"curl -u me@x.com:{tok} https://example.atlassian.net/wiki/api/v2/pages",
                     f"found {tok} in the history cache",
                     f"token: {tok}"):
            out = supervisor.redact(text)
            self.assertNotIn(tok, out, f"leaked in: {text[:40]!r}")
            self.assertIn("[redacted]", out)

    def test_a_hyphenated_resource_name_is_not_mistaken_for_a_key(self):
        # Why `sk-(ant|proj)-` is its own pattern instead of widening the legacy charset: `sk-`
        # plus a 16-char hyphenated body also matches ordinary infra names, and mangling those in
        # every reply is what gets a redaction rule weakened back out later.
        for benign in ("deploy sk-cluster-prod-eu-west-1 now",
                       "orion-prod-a sk-node-group-gpu-a10g-large"):
            self.assertEqual(supervisor.redact(benign), benign)

    def test_url_credentials_keep_the_host_readable(self):
        # The point of scrubbing user:pass but KEEPING the host is that the reader still learns
        # WHERE. Consuming the `@` rendered `https://[redacted]db.internal`, which reads as though
        # the host were scrubbed too.
        self.assertEqual(supervisor.redact("https://admin:hunter2@db.internal/x"),
                         "https://[redacted]@db.internal/x")
        self.assertEqual(supervisor.redact("postgres://otto:s3cr3t@rds.aws:5432/db"),
                         "postgres://[redacted]@rds.aws:5432/db")

    def test_benign_ids_survive(self):
        # nrql/json result shapes and ordinary identifiers must not be mangled
        text = '{ "data": { "actor": { "account": { "nrql": { "results": [] } } } } }'
        self.assertEqual(supervisor.redact(text), text)
        self.assertEqual(supervisor.redact("issue #63 branch otto/gh-issue-63"),
                         "issue #63 branch otto/gh-issue-63")

    def test_the_transcript_line_is_scrubbed_and_still_parses(self):
        """Both backends write through `claude_cli.transcript_line`. Scrubbing the SERIALIZED
        line only works because `[redacted]` carries no quote, backslash or newline — assert
        that, because a replacement that broke it would corrupt every consumer of the file
        (progress endpoint, supervisor, the Debug drawer) rather than merely lose a line."""
        import json as _json

        tok = "ATATT3xFfGF0" + "Qw9zK2mV7nB4pL1sX8tR3yH6jD5gA0cE" * 5 + "aB2c=="
        line = claude_cli.transcript_line({
            "type": "assistant",
            "message": {"content": [{"type": "tool_use", "name": "Bash",
                                     "input": {"command": f"TOKEN='{tok}' curl -u x:$TOKEN u"}}]}})
        self.assertTrue(line.endswith("\n"), "a transcript line must terminate itself")
        self.assertNotIn(tok, line)
        parsed = _json.loads(line)          # the whole point: still one JSON object per line
        self.assertEqual(parsed["type"], "assistant")

    def test_an_escaped_quote_after_a_secret_name_survives_the_scrub(self):
        """The k/v rule meets JSON-ESCAPED quotes in a serialized line. Its value once started on
        the backslash, so `accesskey=\\"4\\"` in a fetched page lost it and the line stopped
        parsing — while `password: \\"…\\"` in a Bash command was corrupted and NOT scrubbed."""
        import json as _json

        for text, secret in (('<a href="/#Main" accesskey="4">skip</a>', None),
                             ('mysql --password="hunter2superlong" -h db', "hunter2superlong"),
                             ('{"api_key": "sk-ABCDEF0123456789ABCDEF"}', "ABCDEF0123456789"),
                             ('password:\n  hunter2superlong', "hunter2superlong"),
                             ('token:\tabc123456789xyz', "abc123456789xyz"),
                             ('secret=étehunter2long', "hunter2long"),
                             ('password=hunt\\er2long', "er2long"),
                             ('password=hunt"er2long', None)):
            line = claude_cli.transcript_line({"type": "user", "content": text})
            parsed = _json.loads(line)
            if secret:
                self.assertNotIn(secret, line)
            self.assertEqual(privacy.redact(line), line, f"not idempotent: {text!r}")
        self.assertEqual(parsed["type"], "user")
        # Plain text (Slack, audit): a literal `\n` inside a password must not end the scrub.
        self.assertEqual(privacy.redact(r"password=hunt\ner2long"), "password=[redacted]")
        self.assertEqual(_json.loads(claude_cli.transcript_line(
            {"c": 'accesskey="4">'}))["c"], 'accesskey="[redacted]">')
        # the URL-credential rule must not cross a quote on a COMPACT line (`claude -p` stdout)
        raw = '{"a":{"u":"http://h:1"},"b":"me@x"}'
        self.assertEqual(_json.loads(claude_cli.transcript_line(raw)), _json.loads(raw))

    def test_the_transcript_line_accepts_an_already_serialized_line(self):
        """The `claude -p` stream loop forwards raw stdout lines, which already end in \n and
        must not gain a second one — a blank line makes every reader's `json.loads` throw."""
        raw = '{"type": "system", "subtype": "init"}\n'
        self.assertEqual(claude_cli.transcript_line(raw), raw)
        self.assertEqual(claude_cli.transcript_line(raw.rstrip("\n")), raw)

    def test_compact_event_redacts_tool_result(self):
        event = {"type": "user", "message": {"content": [
            {"type": "tool_result", "content": 'API_KEY=sk-ABCDEF0123456789ABCDEF'}]}}
        line = supervisor.compact_event(event)
        self.assertIn("tool_result:", line)
        self.assertNotIn("sk-ABCDEF0123456789ABCDEF", line)
        self.assertIn("[redacted]", line)

    def test_compact_event_redacts_tool_use_input(self):
        event = {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Bash",
             "input": {"command": "curl -H 'Authorization: Bearer eyJabc.def.ghi'"}}]}}
        line = supervisor.compact_event(event)
        self.assertNotIn("eyJabc.def.ghi", line)

    def test_redact_handles_empty(self):
        self.assertEqual(supervisor.redact(""), "")
        self.assertIsNone(supervisor.redact(None))

    def test_supervisor_redact_is_the_privacy_implementation(self):
        """ONE implementation behind every boundary. A second copy is how one of them silently
        falls behind — the transcript scrub and the egress scrub must never diverge."""
        self.assertIs(supervisor.redact, privacy.redact)

    def test_redaction_is_idempotent(self):
        """Load-bearing: a delivered result passes TWO choke points (delivery.deliver and
        slack.post), so the second pass must not mangle what the first produced."""
        for text in ('{"api_key": "sk-ABCDEF0123456789ABCDEF"}',
                     "password=hunter2superlong and token: abc123def456",
                     "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig"):
            once = privacy.redact(text)
            self.assertEqual(privacy.redact(once), once, f"not idempotent: {text!r}")

    def test_pem_private_key_block_is_collapsed(self):
        """Header-only matching leaves the key material itself in the message."""
        pem = ("-----BEGIN RSA PRIVATE KEY-----\n"
               "MIIEowIBAAKCAQEAvxQ1x9keyMaterialHere\nmore/base64+data==\n"
               "-----END RSA PRIVATE KEY-----")
        out = privacy.redact(f"here you go:\n{pem}\ncheers")
        self.assertNotIn("keyMaterialHere", out)
        self.assertNotIn("BEGIN RSA PRIVATE KEY", out)
        self.assertIn("cheers", out)

    def test_credentials_in_a_url_are_stripped_but_the_host_survives(self):
        """The host is the actionable half of "where does this connect"; the password is not."""
        out = privacy.redact("postgres://admin:s3cr3tpw@registry.example.internal:5432/registry")
        self.assertNotIn("s3cr3tpw", out)
        self.assertIn("registry.example.internal", out)

    def test_a_redaction_crash_fails_closed(self):
        """If the scrub itself blows up, the text must NOT pass through unredacted."""
        boom = type("B", (), {"__len__": lambda s: 1,
                              "__bool__": lambda s: True})()
        self.assertEqual(privacy.redact(boom), privacy.REDACTED)

    def test_keep_prefix_indices_track_the_pattern_tuple(self):
        """_KEEP_PREFIX is positional; adding a pattern without updating it silently turns the
        group-1 patterns into whole-match ones (dropping "password: " from the output) or, worse,
        makes a no-group pattern emit a literal r"\\1"."""
        for i in privacy._KEEP_PREFIX:
            self.assertEqual(privacy._SECRET_PATTERNS[i].groups, 1,
                             f"pattern {i} is in _KEEP_PREFIX but has no capture group")
        for i, pat in enumerate(privacy._SECRET_PATTERNS):
            if i not in privacy._KEEP_PREFIX:
                self.assertEqual(pat.groups, 0,
                                 f"pattern {i} has a capture group but is not in _KEEP_PREFIX")


class TldrReportShapeTests(unittest.TestCase):
    """Three texts shape a final report (_REPORT_FORMAT in the system context,
    _SINGLE_TURN_CONTRACT wrapping a subagent, _RESUME_CONTRACT on a follow-up turn), and the
    wrapper is the LAST thing the model reads — so a shape that lives in only one of them is a
    shape that loses. They must share `engine._TLDR_SHAPE` verbatim rather than paraphrase it."""

    CONTRACTS = ("_REPORT_FORMAT", "_SINGLE_TURN_CONTRACT", "_RESUME_CONTRACT")

    def test_every_report_contract_carries_the_shared_shape(self):
        for name in self.CONTRACTS:
            self.assertIn(engine._TLDR_SHAPE, getattr(engine, name),
                          f"{name} must interpolate _TLDR_SHAPE, not restate it")

    def test_no_contract_keeps_the_old_bottom_line_wording(self):
        """"Lead with the bottom line in 1-2 sentences" was satisfied by "The run is blocked, per
        the plan's own hard gate" (web-b97b623a) — true, and useless to the human who had to go
        answer a question on the ticket. A surviving copy would compete with the TLDR shape."""
        for name in self.CONTRACTS:
            self.assertNotIn("bottom line", getattr(engine, name), f"{name} still asks for a "
                             "bare bottom line, which competes with the TLDR shape")

    def test_the_shape_demands_a_tldr_and_a_conditional_next_action(self):
        shape = engine._TLDR_SHAPE
        self.assertIn("**TLDR** — ", shape)
        self.assertIn("**What you need to do** — ", shape)
        # Omitted when nothing is needed: a standing "no action required" footer trains the reader
        # to skip the one line that matters on the runs where there IS an action.
        self.assertIn("Omit that line entirely", shape)
        # The TLDR is for someone who has never heard of Otto's internals.
        for jargon in ("the gate", "the approved plan", "verify"):
            self.assertIn(jargon, shape, "the shape must name the vocabulary it forbids")

    def test_the_capabilitys_own_format_outranks_the_shape(self):
        """Otto's shape and a cap's mandated format are two contracts over the same bytes, and
        `judging.cap_contract_block` already tells the judge the cap's rules win. Without the
        executor being told the same, obeying either one fails: sched-mosaic-9e5e5681 (2026-08-19)
        rendered the TLDR shape on attempt 1 and was failed for breaking the cap's mandated
        sections, rendered the cap's format on attempt 2, and exhausted the ladder."""
        for name in self.CONTRACTS:
            text = getattr(engine, name)
            self.assertIn("pass it through UNCHANGED", text,
                          f"{name} lets Otto's shape override a cap-mandated format, which the "
                          "judge then fails as a contract violation")
        shape = engine._TLDR_SHAPE
        # Actionable from what the caller can actually SEE. A subagent's format rules live inside
        # the subagent, so "obey the capability's format" is an instruction the coordinator cannot
        # follow — measured: it kept emitting the TLDR shape. Keying on the RETURNED text is what
        # it can act on.
        self.assertIn("only what it returns", shape)
        self.assertIn("no TLDR line", shape)
        # And it must not swallow the normal case: raw narration still gets shaped.
        self.assertIn("raw working material", shape)

    def test_the_shape_survives_both_audiences(self):
        """A conversational run gets _DIRECT_REPLY_FORMAT INSTEAD (a Slack reply must not carry a
        "**TLDR**" heading), so the shape must be absent there — the split is deliberate."""
        self.assertNotIn(engine._TLDR_SHAPE, engine._DIRECT_REPLY_FORMAT)
        self.assertIs(engine._output_contract("report"), engine._REPORT_FORMAT)
        self.assertIs(engine._output_contract(engine.CONVERSATION_AUDIENCE),
                      engine._DIRECT_REPLY_FORMAT)


class AgentReportFormatTests(unittest.TestCase):
    """An agent whose own file fixes its report format is judged against that file, so neither text
    that shapes its report may ask for Otto's shape. They used to carry both the TLDR rule and an
    exception to it, and the session wrapping the agent guessed wrong: a correct report was
    rewritten as a TLDR and failed. `regress.py` (agent-report-format-survives) covers obedience."""

    def _cap(self, body, kind="agent"):
        tmp = tempfile.mkdtemp(prefix="otto-arf-")
        self.addCleanup(shutil.rmtree, tmp, True)
        cap = registry.Capability(kind, "picker", "picks things")
        cap.path = os.path.join(tmp, "picker.md")
        with open(cap.path, "w", encoding="utf-8") as f:
            f.write(f"---\nname: picker\ndescription: d\n---\nYou pick.\n\n{body}\n")
        return cap

    FIXED = "## 6. Final report\n\nA first line, exactly: `Rated items used: <N>`."

    def test_neither_text_asks_for_ottos_shape_when_the_agent_has_its_own(self):
        cap = self._cap(self.FIXED)
        for where, text in (("wrapper", engine._invocation(cap, "pick 3")),
                            ("system prompt", engine._output_contract(None, cap)),
                            ("runbook notice", engine._output_contract("notice", cap))):
            self.assertNotIn("TLDR", text, f"{where} still asks for Otto's shape")
            self.assertNotIn("**What you need to do**", text, where)
            self.assertIn("word for word", text, where)

    def test_what_is_not_about_shape_survives(self):
        cap = self._cap(self.FIXED)
        inv = engine._invocation(cap, "pick 3")
        self.assertIn("pick 3", inv)
        self.assertIn("NO background execution", inv)
        self.assertIn("PRIMARY SOURCE", engine._output_contract(None, cap))
        self.assertIn(config.NO_REPLY, engine._output_contract("notice", cap))

    def test_an_agent_without_a_report_section_keeps_ottos_shape(self):
        cap = self._cap("## 1. Look\n\nFind the problem and fix it.")
        self.assertIn(engine._TLDR_SHAPE, engine._invocation(cap, "go"))
        self.assertIs(engine._output_contract(None, cap), engine._REPORT_FORMAT)
        cap.path = "/nope/agent.md"
        self.assertIs(engine._output_contract(None, cap), engine._REPORT_FORMAT)

    def test_only_agents_and_only_report_audiences_change(self):
        for kind in ("skill", "custom"):
            self.assertIs(engine._output_contract(None, self._cap(self.FIXED, kind)),
                          engine._REPORT_FORMAT, kind)
        cap = self._cap(self.FIXED)
        for audience in ("conversation", "brainstorm"):
            self.assertIs(engine._output_contract(audience, cap), engine._output_contract(audience))
            self.assertTrue(engine._invocation(cap, "go", audience).endswith(
                engine._SINGLE_TURN_CONTRACT), f"{audience}: the wrapper pastes the report")

    def test_which_headings_count(self):
        for h in ("## Report", "## 4. Report", "## 6. Final report", "### 5. Output Format",
                  "## Your Output Format", "## Step 4 — report", "## Phase 6 — Report", "# Output:",
                  "## 4b. Report shape", "## Response format ##"):
            self.assertTrue(contracts._sets_report_format(self._cap(h)), h)
        for h in ("## Core review responsibilities", "## Bug report triage", "## Report a bug",
                  "## 5. Post: one message per title", "Report", "## Read the output of the build",
                  "## Reply to the customer"):
            self.assertFalse(contracts._sets_report_format(self._cap(h)), h)

    def test_a_fresh_run_gives_the_model_neither_copy(self):
        """Through `run_attempt`, so a contract that is picked and then not passed still fails."""
        sent = self._sent(None)
        self.assertIn(contracts._RELAY_CONTRACT, sent["prompt"])
        self.assertIn(contracts._OWN_FORMAT_REPORT, sent["system"])
        self.assertNotIn("TLDR", sent["prompt"] + sent["system"])

    def test_a_fresh_conversation_turn_is_not_told_to_paste_the_report(self):
        sent = self._sent("conversation")
        self.assertNotIn(contracts._RELAY_CONTRACT, sent["prompt"])
        self.assertNotIn(contracts._OWN_FORMAT_REPORT, sent["system"])

    def test_a_local_run_moved_to_claude_keeps_the_same_split(self):
        """The re-dispatch builds its own wrapper text, so it can lose the audience by itself."""
        entry = {"name": "local", "provider": "openai", "base_url": "http://x/v1", "model": "m"}
        down = {"result": "(down)", "is_error": True, "unavailable": True, "tools_unsupported": False,
                "total_cost_usd": 0, "session_id": None, "usage": {}}
        with mock.patch.object(gateway, "exec_model_entry", lambda *a, **k: entry), \
                mock.patch.object(gateway, "exec_model_id", lambda *a, **k: "claude-haiku"), \
                mock.patch.object(engine.local_runtime, "run_json", lambda *a, **k: down):
            self.assertIn(contracts._RELAY_CONTRACT, self._sent(None)["prompt"])
            self.assertNotIn(contracts._RELAY_CONTRACT, self._sent("conversation")["prompt"])

    def _sent(self, audience):
        sent = {}

        def fake(prompt, **kw):
            sent.update(prompt=prompt, system=kw.get("system_context") or "")
            return {"result": "Rated items used: 3", "total_cost_usd": 0, "usage": {}}
        cap = self._cap(self.FIXED)
        cap.risk = "read"
        with mock.patch.object(engine, "_claude", fake), \
                mock.patch.object(engine.workspace, "refresh_repos"):
            engine.run_attempt("pick 3", cap, audience=audience, supervise_enforce=False,
                               memory_enabled=False)
        return sent


class MemoryTests(unittest.TestCase):
    """Memory must stay relevant: only durable facts are stored, runs that teach nothing
    write no row, and a fact already known is never duplicated (issue #55)."""

    def setUp(self):
        import tempfile
        self._orig_complete = engine.gateway.complete
        self._orig_db = engine._DB
        engine._DB = os.path.join(tempfile.mkdtemp(prefix="otto-mem-"), "otto.db")

    def tearDown(self):
        engine.gateway.complete = self._orig_complete
        engine._DB = self._orig_db

    def _cap(self):
        c = registry.Capability("skill", "deploy-status", "desc")
        c.risk = "read"
        return c

    def test_a_retried_record_attempt_leaves_exactly_one_audit_row(self):
        """`record_attempt` runs inside a 120s Temporal activity with `_RETRY`. The audit INSERT
        has no uniqueness, so anything killing the activity AFTER the commit — a worker death, a
        deadline landing between the write and the ack — made the retry write a SECOND row for
        the same (wid, attempt) into a trail that is immutable by design, and `scorecard` sums
        attempts from rows."""
        cap = self._cap()
        for _ in range(3):                                   # the activity, retried twice
            memory.record_attempt("wf-dup-1", "ship it", cap, "done", 0.01, 1,
                                  {"passed": True, "source": "judge"})
        rows = [e for e in engine.iter_audit_entries() if e.get("workflow") == "wf-dup-1"]
        self.assertEqual(len(rows), 1, f"one attempt, one row — got {len(rows)}")
        # A genuinely different attempt, and a different outcome for the same one, still land.
        memory.record_attempt("wf-dup-1", "ship it", cap, "done", 0.01, 2, {"passed": True})
        engine.record_terminal("wf-dup-1", "ship it",
                               {"kind": cap.kind, "name": cap.name}, "verify_exhausted")
        rows = [e for e in engine.iter_audit_entries() if e.get("workflow") == "wf-dup-1"]
        self.assertEqual(sorted(r.get("attempt") for r in rows if r.get("attempt")), [1, 2])
        self.assertTrue(any(r.get("reason") == "verify_exhausted" for r in rows),
                        "a terminal row carries no `attempt`, so it is never keyed or skipped")

    def test_memory_distillation_is_not_part_of_the_audit_write(self):
        """The cause, not just the symptom: two tier calls of up to 180s each sat AFTER the
        INSERT inside that same 120s activity, so a stalled memory call was the reliable way to
        produce the duplicate above. They are their own activity now."""
        import activities
        import workflows
        self.assertTrue(hasattr(activities, "distil_memory"))
        src = inspect.getsource(workflows.OttoWorkflow._audit_attempt)
        self.assertIn("record_attempt", src)
        self.assertIn("distil_memory", src)
        # The audit write must not carry the memory work along with it any more.
        self.assertIn('"remember": False', src)
        # ...and a failure to LEARN must never fail a run that already delivered.
        self.assertIn("except Exception", src)

    def test_a_long_fact_is_clipped_on_a_word_boundary_and_marked(self):
        """A bare slice ends a stored fact mid-word, which reads as corrupt data wherever it is
        shown and is indistinguishable from a truncation the model made itself."""
        long = ("The ECR lifecycle rule creates a retention risk because a still-deployed image "
                "on a high-churn repository can fall outside the thirty image window and then be "
                "deleted, so every future retention decision must account for deployment age")
        self.assertGreater(len(long), 200)
        out = memory._clip_fact(long, 200)
        self.assertLessEqual(len(out), 200)
        self.assertTrue(out.endswith("\u2026"), out)
        # the cut landed between words, not inside one
        self.assertTrue(long.startswith(out[:-1]), out)
        self.assertIn(out[:-1].split()[-1], long.split())

    def test_a_short_fact_is_stored_whole_and_unmarked(self):
        short = "The staging AWS account ID is 123456789012."
        self.assertEqual(memory._clip_fact(short, 200), short)

    def test_none_yields_no_facts(self):
        engine.gateway.complete = lambda task, prompt: "NONE"
        self.assertEqual(engine._extract_facts("req", "some result"), [])

    def test_no_output_skips_the_model(self):
        engine.gateway.complete = lambda task, prompt: self.fail("should not call the model")
        self.assertEqual(engine._extract_facts("req", "(no output)"), [])

    def test_parses_and_caps_at_three(self):
        # realistic fact shapes: _is_durable_fact drops one-liners too short to be a real fact
        engine.gateway.complete = lambda task, prompt: (
            "- the dev cluster runs two vllm engines per node\n"
            "- the prod-a gpu ami is built by ci nightly\n"
            "- registry stores its registry db on the shared rds\n"
            "- the reaper sweeps in-progress cards every 300s")
        self.assertEqual(engine._extract_facts("req", "r"),
                         ["the dev cluster runs two vllm engines per node",
                          "the prod-a gpu ami is built by ci nightly",
                          "registry stores its registry db on the shared rds"])

    def test_narration_lines_are_dropped_before_storage(self):
        engine.gateway.complete = lambda task, prompt: (
            "## Memory facts from this run\n"
            "Let me extract the durable facts for the owner.\n"
            "the prod-a vllm deployment is scaffolded but disabled\n"
            "When did the audit occur?")
        self.assertEqual(engine._extract_facts("req", "r"),
                         ["the prod-a vllm deployment is scaffolded but disabled"])

    def test_known_facts_are_shown_to_the_model_and_dropped_from_output(self):
        seen_prompt = {}

        def fake(task, prompt):
            seen_prompt["p"] = prompt
            # first line restates a known fact
            return "prod-a is hosted in the us-east-1 region\nthe turn servers run on dev-a too"

        engine.gateway.complete = fake
        out = engine._extract_facts("req", "r", known=["prod-a is hosted in the us-east-1 region"])
        self.assertIn("prod-a is hosted in the us-east-1 region", seen_prompt["p"])  # given to the model
        self.assertEqual(out, ["the turn servers run on dev-a too"])                 # restated one dropped

    def test_remember_skips_row_when_nothing_durable(self):
        engine._remember(self._cap(), "req", [])
        self.assertEqual(engine.memory_events(), [])                 # no noise row written

    def test_remember_dedupes_against_existing(self):
        cap = self._cap()
        engine._remember(cap, "req-1", ["The dev GPU is idle"])
        engine._remember(cap, "req-2", ["the dev gpu is idle.", "a fresh fact"])  # normalized dup + new
        self.assertEqual(engine.recent_facts(), ["The dev GPU is idle", "a fresh fact"])

    def test_remember_dedupes_within_one_batch(self):
        engine._remember(self._cap(), "req", ["same fact", "same fact", "other"])
        self.assertEqual(engine.recent_facts(), ["same fact", "other"])

    def test_delete_fact_removes_one_and_keeps_its_siblings(self):
        """Forgetting a single wrong fact must not cost the right ones stored beside it — the whole
        point of per-fact delete (clearing the store was previously the only option)."""
        cap = self._cap()
        engine._remember(cap, "r1", ["vllm is not deployed in production",
                                     "the reaper sweeps in-progress cards every 300s"])
        row = engine.memory_events()[0]
        self.assertTrue(engine.delete_fact(row["id"], "vllm is not deployed in production"))
        left = [e["facts"] for e in engine.memory_events()]
        self.assertEqual(left, [["the reaper sweeps in-progress cards every 300s"]])
        self.assertNotIn("vllm is not deployed in production", engine.recent_facts())

    def test_delete_fact_drops_the_row_when_it_empties(self):
        """`_remember` never writes a row with an empty `facts` list, so removing the last fact
        must delete the row rather than invent a shape no reader expects."""
        cap = self._cap()
        engine._remember(cap, "r1", ["vllm is not deployed in production"])
        row = engine.memory_events()[0]
        self.assertTrue(engine.delete_fact(row["id"], "vllm is not deployed in production"))
        self.assertEqual(engine.memory_events(), [])

    def test_delete_fact_matches_on_normalised_text(self):
        """A fact copied out of the UI drifts in whitespace/case; match the way `_remember`
        de-dupes rather than on raw equality."""
        cap = self._cap()
        engine._remember(cap, "r1", ["The prod-a gpu ami is built by ci nightly"])
        row = engine.memory_events()[0]
        self.assertTrue(engine.delete_fact(row["id"], "  the PROD-A gpu ami is built by ci nightly "))
        self.assertEqual(engine.memory_events(), [])

    def test_delete_fact_rejects_unknown_row_or_fact(self):
        cap = self._cap()
        engine._remember(cap, "r1", ["the reaper sweeps in-progress cards every 300s"])
        row = engine.memory_events()[0]
        self.assertFalse(engine.delete_fact(row["id"], "a fact this row never held at all"))
        self.assertFalse(engine.delete_fact(99_999, "the reaper sweeps in-progress cards every 300s"))
        self.assertFalse(engine.delete_fact(None, "the reaper sweeps in-progress cards every 300s"))
        self.assertFalse(engine.delete_fact(row["id"], ""))
        self.assertEqual(len(engine.memory_events()[0]["facts"]), 1)   # nothing collateral

    def test_delete_fact_cannot_reach_a_project_namespace(self):
        """`/api/memory` lists GLOBAL facts only (as `clear_memory` clears global only), so a
        delete driven from that list must not reach into a namespace it never showed."""
        cap = self._cap()
        proj = "/repos/infra"
        engine._remember(cap, "r1", ["the prod-a gpu ami is built by ci nightly"], project=proj)
        row = engine.memory_events(every=True)[0]
        self.assertEqual(row["namespace"], engine._memory_ns(proj))
        self.assertFalse(engine.delete_fact(row["id"], row["facts"][0]))          # global scope: refused
        self.assertTrue(engine.delete_fact(row["id"], row["facts"][0], every=True))


class MemoryGcParseTests(unittest.TestCase):
    """Pure parsers for the memory garbage collector — no LLM call, so these are the cheap,
    exhaustive layer. Both default toward KEEPING an item on anything unparseable: a lost
    eviction candidate costs nothing, a wrongly-evicted fact/approach/rule can't be undone."""

    def test_classification_parses_one_line_per_item(self):
        text = ("1: STALE - contradicted by item 3\n"
                "2: VERIFY - asserts vllm is currently deployed\n"
                "3: KEEP - still accurate")
        out = engine._parse_gc_classification(text, 3)
        self.assertEqual([o["verdict"] for o in out], ["STALE", "VERIFY", "KEEP"])
        self.assertEqual(out[0]["reason"], "contradicted by item 3")

    def test_classification_defaults_every_slot_to_keep(self):
        out = engine._parse_gc_classification("garbage, not the expected format at all", 4)
        self.assertEqual([o["verdict"] for o in out], ["KEEP"] * 4)

    def test_classification_ignores_out_of_range_indices(self):
        out = engine._parse_gc_classification("0: STALE - bad index\n99: STALE - bad index", 2)
        self.assertEqual([o["verdict"] for o in out], ["KEEP", "KEEP"])

    def test_classification_empty_reply_keeps_everything(self):
        out = engine._parse_gc_classification("", 2)
        self.assertEqual([o["verdict"] for o in out], ["KEEP", "KEEP"])

    def test_verify_true_false_unparseable(self):
        self.assertEqual(engine._parse_gc_verify("TRUE\nstill deployed")[0], True)
        self.assertEqual(engine._parse_gc_verify("FALSE\nremoved last quarter")[0], False)
        self.assertIsNone(engine._parse_gc_verify("not sure, couldn't check")[0])
        self.assertIsNone(engine._parse_gc_verify("")[0])
        self.assertIsNone(engine._parse_gc_verify("UNKNOWN\nno access to that cluster")[0])


class MemoryGcTests(unittest.TestCase):
    """Integration-shaped tests for the GC pass (engine.gc_preview/gc_evict): a batched classifier
    flags STALE/VERIFY candidates, VERIFY items get a bounded real tool-verification call, and
    only what is handed to gc_evict is deleted."""

    def setUp(self):
        tmp = tempfile.mkdtemp(prefix="otto-gc-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        self._saved = (engine._DB, engine._claude, engine.gateway.complete, gateway._PATH)
        engine._DB = os.path.join(tmp, "otto.db")
        gateway._PATH = os.path.join(tmp, "models.json")
        self.addCleanup(self._restore)

    def _restore(self):
        engine._DB, engine._claude, engine.gateway.complete, gateway._PATH = self._saved

    def _cap(self):
        c = registry.Capability("skill", "deploy-status", "desc")
        c.risk = "read"
        return c

    def test_preview_splits_stale_and_verified_false_into_candidates(self):
        engine._remember(self._cap(), "r1", ["vllm was removed from prod-a last quarter"])
        engine._remember_solution(self._cap(), "restart a stuck pod",
                                   "kubectl delete pod <name> -n <ns>")
        engine.add_behavior("always check the dev cluster before prod")

        def fake_complete(task, prompt):
            self.assertEqual(task, "memory_gc")
            return ("1: STALE - superseded by a newer fact\n"
                    "2: KEEP - a durable approach\n"
                    "3: VERIFY - asserts a standing current-state claim")
        engine.gateway.complete = fake_complete
        engine._claude = lambda *a, **k: {"result": "FALSE\nrule no longer applies", "is_error": False}

        out = engine.gc_preview()
        self.assertEqual(out["scanned"], 3)
        self.assertEqual(out["verify_skipped"], 0)
        stores = sorted(c["store"] for c in out["candidates"])
        self.assertEqual(stores, ["behavior", "fact"])   # STALE fact + VERIFY-then-FALSE rule
        self.assertNotIn("solution", stores)              # the KEEP item never becomes a candidate

    def test_both_gc_model_calls_ride_the_memory_gc_tier(self):
        """GC is the one pass that DELETES the operator's memory, and both its model calls used to
        be invisible in the Admin phase matrix: the batch classifier rode "verify" (so downshifting
        the judge silently downshifted what decides which memories die) and the live tool-check was
        hardcoded to `gateway._default_claude()` — the same invisible-default bug the `preview`
        tier exists to fix. Both must resolve through the `memory_gc` tier."""
        self.assertIn("memory_gc", gateway.TASKS)
        engine._remember(self._cap(), "r1", ["prod-a still runs vllm"])
        seen = {}
        def fake_complete(task, prompt):
            seen["task"] = task
            return "1: VERIFY - current-state claim"
        engine.gateway.complete = fake_complete
        engine._claude = lambda *a, **k: (seen.__setitem__("model", k.get("model")),
                                          {"result": "FALSE\ngone", "is_error": False})[1]
        gateway.save({**gateway.load(), "assign": {**gateway.load()["assign"],
                                                   "memory_gc": "claude-opus", "verify": "claude-haiku"}})
        engine.gc_preview()
        self.assertEqual(seen["task"], "memory_gc", "the batch classifier must not ride the verify tier")
        self.assertEqual(seen["model"], gateway.memory_gc_model_id(),
                         "the live tool-check must read the tier, not a hardcoded default")
        self.assertNotEqual(seen["model"], gateway._default_claude())

    def test_preview_never_evicts_on_an_inconclusive_live_check(self):
        engine.add_behavior("always ask before touching prod")
        engine.gateway.complete = lambda task, prompt: "1: VERIFY - current-state claim"
        engine._claude = lambda *a, **k: {"result": "not sure, the check timed out", "is_error": False}
        out = engine.gc_preview()
        self.assertEqual(out["candidates"], [])            # inconclusive -> kept, never a candidate

    def test_preview_caps_live_verification_calls(self):
        for i in range(3):
            engine.add_behavior(f"standing rule number {i}")
        engine.gateway.complete = lambda task, prompt: "\n".join(
            f"{i + 1}: VERIFY - claim {i}" for i in range(3))
        calls = []
        engine._claude = lambda *a, **k: (calls.append(1), {"result": "FALSE\nno longer true"})[1]
        orig_setting = config.setting
        config.setting = lambda name: 1 if name == "memory_gc_max_verify" else orig_setting(name)
        try:
            out = engine.gc_preview()
        finally:
            config.setting = orig_setting
        self.assertEqual(len(calls), 1)                     # capped, not one per VERIFY item
        self.assertEqual(out["verify_skipped"], 2)
        self.assertEqual(len(out["candidates"]), 1)

    def test_preview_returns_nothing_scanned_with_an_empty_store(self):
        out = engine.gc_preview()
        self.assertEqual((out["candidates"], out["scanned"], out["verify_skipped"]), ([], 0, 0))

    def test_preview_runs_multiple_batches_concurrently_and_keeps_verdicts_aligned(self):
        """A store bigger than one batch must fan out across a thread pool (issue: a real ~220-item
        store chained 9 sequential `claude -p` calls, several real minutes) — but each batch's
        verdicts must still land on the RIGHT items regardless of which batch finishes first."""
        for i in range(4):
            engine.add_behavior(f"standing rule number {i}")
        orig_setting = config.setting
        config.setting = lambda name: 2 if name == "memory_gc_batch_size" else orig_setting(name)
        seen_batches = []

        def fake_complete(task, prompt):
            # Content-driven, not position-driven: whichever batch happens to contain "rule
            # number 0" replies slower, proving the result's batch order doesn't depend on
            # completion order — and each line's verdict is decided by that item's own text, so
            # a verdict can't land on the wrong item no matter how batches interleave.
            lines = [l for l in prompt.splitlines() if re.match(r"^\d+\.\s*\[behavior\]", l)]
            seen_batches.append(len(lines))
            if any("rule number 0" in l for l in lines):
                time.sleep(0.05)
            out = []
            for l in lines:
                idx = re.match(r"^(\d+)\.", l).group(1)
                verdict = "STALE" if ("rule number 0" in l or "rule number 2" in l) else "KEEP"
                out.append(f"{idx}: {verdict} - because")
            return "\n".join(out)
        engine.gateway.complete = fake_complete
        try:
            out = engine.gc_preview()
        finally:
            config.setting = orig_setting
        self.assertEqual(len(seen_batches), 2)                 # two batches of 2, ran concurrently
        self.assertEqual(out["scanned"], 4)
        stale_texts = {c["text"] for c in out["candidates"]}
        self.assertEqual(stale_texts, {"standing rule number 0", "standing rule number 2"})

    def test_classify_batch_failure_keeps_its_items_instead_of_crashing(self):
        """One batch's model call blowing up (tier down, transient error) must not crash the
        whole scan — its items default to KEEP, same bias as an unparseable reply."""
        engine.add_behavior("a rule")
        engine.gateway.complete = lambda task, prompt: (_ for _ in ()).throw(OSError("tier down"))
        out = engine.gc_preview()          # must not raise
        self.assertEqual(out["candidates"], [])
        self.assertEqual(out["scanned"], 1)

    def test_live_verify_failure_is_not_treated_as_false(self):
        """A raised exception during tool-verification (not just an is_error result) must degrade
        to 'can't confirm it's false', never to an eviction."""
        engine.add_behavior("a rule")
        engine.gateway.complete = lambda task, prompt: "1: VERIFY - current-state claim"
        engine._claude = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("subprocess died"))
        out = engine.gc_preview()          # must not raise
        self.assertEqual(out["candidates"], [])

    def test_evict_removes_only_confirmed_candidates_and_audits_once(self):
        engine._remember(self._cap(), "r1", ["fact one", "fact two"])
        engine._remember_solution(self._cap(), "task", "approach text")
        engine.add_behavior("a rule")
        fact_event = engine.memory_events()[0]
        sol = engine.solutions()[0]

        candidates = [
            {"store": "fact", "id": fact_event["id"], "text": "fact one"},
            {"store": "solution", "id": sol["id"], "text": sol["approach"]},
        ]
        n = engine.gc_evict(candidates)
        self.assertEqual(n, 2)
        self.assertEqual(engine.recent_facts(), ["fact two"])         # sibling fact survives
        self.assertEqual(engine.solutions(), [])
        self.assertEqual(len(engine.behaviors()), 1)                  # untouched — never a candidate

        rows = list(engine.iter_audit_entries())
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["capability"], "gc:memory")
        self.assertEqual(rows[0]["evicted"], 2)

    def test_evict_reaches_a_project_namespaced_fact(self):
        """`gc_preview` scans every namespace (issue: `gc_items` uses `memory_events(every=True)`),
        so eviction of a project fact must use the `every=True` delete path — the default-scoped
        one the Memory tab's per-fact 'forget' button uses would silently no-op here."""
        proj = "/repos/infra"
        engine._remember(self._cap(), "r1", ["the prod-a gpu ami is built nightly"], project=proj)
        row = engine.memory_events(every=True)[0]
        n = engine.gc_evict([{"store": "fact", "id": row["id"], "text": row["facts"][0]}])
        self.assertEqual(n, 1)
        self.assertEqual(engine.memory_events(every=True), [])

    def test_a_capped_verify_reaches_every_item_over_several_runs(self):
        """The cap used to take the same first items every run, so the rest were never checked."""
        for i in range(3):
            engine.add_behavior(f"standing rule number {i}")
        engine.gateway.complete = lambda task, prompt: "\n".join(
            f"{i + 1}: VERIFY - claim" for i in range(3))
        seen = []

        def fake_claude(prompt, **k):
            seen.append(re.search(r"rule number (\d)", prompt).group(1))
            return {"result": "TRUE\nstill so", "is_error": False}
        engine._claude = fake_claude
        orig_setting = config.setting
        config.setting = lambda name: 1 if name == "memory_gc_max_verify" else orig_setting(name)
        self.addCleanup(setattr, config, "setting", orig_setting)
        checked = {}
        for _ in range(3):
            checked = engine.gc_preview(checked)["checked"]
        self.assertEqual(sorted(seen), ["0", "1", "2"])
        engine.delete_behavior(engine.behaviors()[0]["id"])
        self.assertEqual(len(engine.gc_preview(checked)["checked"]), 2)   # a gone item is pruned

    def _live(self, item):
        seen = {}
        engine._claude = lambda prompt, **k: (seen.update(k, prompt=prompt), {"result": "TRUE\nok"})[1]
        return memory._gc_verify_live(item), seen

    def test_the_live_check_cannot_write_and_may_say_unknown(self):
        _, seen = self._live({"text": "x is up"})
        self.assertEqual((seen["permission_mode"], seen["allowed_tools"]), ("plan", config.PLAN_TOOLS))
        self.assertIn("UNKNOWN", seen["prompt"])

    def test_the_live_check_is_booked_even_when_it_fails(self):
        booked = []
        engine._claude = lambda prompt, **k: {"is_error": True, "total_cost_usd": 0.4,
                                              "usage": {"input_tokens": 7, "output_tokens": 3}}
        with mock.patch.object(gateway.ledger, "record", lambda **k: booked.append(k)), \
                mock.patch.object(gateway, "_bump_cost"):
            self.assertIsNone(memory._gc_verify_live({"text": "x is up"})[0])
        self.assertEqual([(b["tier"], b["cost_usd"], b["tokens"]) for b in booked],
                         [("memory_gc", 0.4, 10)])

    def test_a_claim_is_never_checked_against_ottos_own_repo(self):
        """Unregistered project or no project: the inherited cwd is Otto's checkout, and "this repo
        uses pnpm" was judged FALSE against it 4 times out of 4."""
        out, seen = self._live({"text": "this repo uses pnpm", "namespace": "gone-project"})
        self.assertEqual((out[0], seen), (None, {}))
        _, seen = self._live({"text": "x is up", "namespace": None})
        self.assertEqual(seen["cwd"], os.path.expanduser("~"))

    def test_a_reply_with_no_verdicts_counts_as_unclassified(self):
        engine.add_behavior("a rule")
        engine.gateway.complete = lambda task, prompt: "I cannot do that"
        out = engine.gc_preview()
        self.assertEqual((out["candidates"], out["unclassified"]), ([], 1))

    def test_a_reply_that_stops_early_counts_the_rest_as_unclassified(self):
        engine.add_behavior("rule one")
        engine.add_behavior("rule two")
        engine.gateway.complete = lambda task, prompt: "1: KEEP - fine"
        self.assertEqual(engine.gc_preview()["unclassified"], 1)

    def test_nothing_is_deleted_when_the_audit_row_cannot_be_written(self):
        rule = engine.add_behavior("a rule")

        def broken(entry):
            raise OSError("disk full")
        orig = memory._append_audit
        self.addCleanup(setattr, memory, "_append_audit", orig)
        memory._append_audit = broken
        with self.assertRaises(OSError):
            engine.gc_evict([{"store": "behavior", "id": rule["id"], "text": "a rule"}])
        self.assertEqual(len(engine.behaviors()), 1)

    def test_evict_skips_an_item_edited_since_the_scan(self):
        rule = engine.add_behavior("old wording")
        cand = {"store": "behavior", "id": rule["id"], "text": "old wording"}
        engine.update_behavior(rule["id"], "new wording")
        self.assertEqual(engine.gc_evict([cand]), 0)
        self.assertEqual([b["rule"] for b in engine.behaviors()], ["new wording"])

    def test_evict_with_no_candidates_writes_no_audit_row(self):
        n = engine.gc_evict([])
        self.assertEqual(n, 0)
        self.assertEqual(list(engine.iter_audit_entries()), [])


class MemoryGcJobTests(unittest.TestCase):
    """memory_gc.py: the system job that runs the scan unattended and evicts what it flags."""

    H = 3600

    def setUp(self):
        import estop
        import memory_gc
        self.gc = memory_gc
        tmp = tempfile.mkdtemp(prefix="otto-gcjob-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        self.settings = {}
        orig = config.setting
        for obj, name, val in (
                (engine, "_DB", os.path.join(tmp, "otto.db")),
                (memory_gc, "STATE", os.path.join(tmp, "memory-gc.json")),
                (estop, "blocked", lambda c: False),
                (config, "setting", lambda n: self.settings.get(n, orig(n))),
                (engine.gateway, "complete", lambda task, prompt: "1: STALE - superseded")):
            self.addCleanup(setattr, obj, name, getattr(obj, name))
            setattr(obj, name, val)
        engine.add_behavior("a stale rule")

    def test_the_defaults_are_twice_a_day_and_evict(self):
        self.assertEqual((config.MEMORY_GC_EVERY_H, config.MEMORY_GC_MODE), (12.0, "evict"))

    def test_is_due(self):
        due = lambda ago_s, every=12: self.gc.is_due(10**9, every, 10**9 - ago_s, self.H)  # noqa: E731
        self.assertTrue(self.gc.is_due(10**9, 12, None, self.H))
        self.assertTrue(due(12 * self.H - 5))      # a tick a few seconds early is not 13h
        self.assertFalse(due(11 * self.H))
        self.assertFalse(due(99 * self.H, every=0))

    def test_evict_mode_deletes_and_then_waits_for_the_next_slot(self):
        out = self.gc.run(now=10**9)
        self.assertEqual((out["evicted"], out["pending"]), (1, 0))
        self.assertEqual(engine.behaviors(), [])
        self.assertEqual(self.gc.run(now=10**9 + self.H), {"due": False})
        self.assertEqual(self.gc.status()["last"]["evicted"], 1)

    def test_review_mode_parks_candidates_until_a_human_evicts(self):
        self.settings["memory_gc_mode"] = "review"
        self.gc.run(now=10**9)
        self.assertEqual(len(engine.behaviors()), 1)
        pending = self.gc.status()["pending"]
        self.assertEqual([c["text"] for c in pending], ["a stale rule"])
        self.assertEqual(self.gc.resolve(pending, []), 1)
        self.assertEqual((engine.behaviors(), self.gc.status()["pending"]), ([], []))

    def test_what_a_human_keeps_is_never_flagged_again(self):
        self.settings["memory_gc_mode"] = "review"
        self.gc.run(now=10**9)
        self.gc.resolve([], self.gc.status()["pending"])
        self.assertEqual(self.gc.status()["pending"], [])
        self.settings["memory_gc_mode"] = "evict"
        self.assertEqual(self.gc.run(now=10**9 + 12 * self.H)["evicted"], 0)
        self.assertEqual(len(engine.behaviors()), 1)

    def test_a_parked_item_never_outlives_the_memory_itself(self):
        self.settings["memory_gc_mode"] = "review"
        self.gc.run(now=10**9)
        with open(self.gc.STATE) as f:
            self.assertNotIn("a stale rule", f.read())
        engine.delete_behavior(engine.behaviors()[0]["id"])
        self.assertEqual(self.gc.status()["pending"], [])

    def test_pausing_or_turning_it_off_mid_scan_deletes_nothing(self):
        import estop

        def turned_off(task, prompt):
            self.settings["memory_gc_every_h"] = 0
            return "1: STALE - superseded"

        def paused(task, prompt):
            estop.blocked = lambda c: True
            return "1: STALE - superseded"
        for force in (False, True):
            for complete in (turned_off, paused):
                with self.subTest(complete.__name__, force=force):
                    self.settings.clear()
                    estop.blocked = lambda c: False
                    engine.gateway.complete = complete
                    self.assertEqual(self.gc.run(now=10**9, force=force), {"stopped": True})
        self.assertEqual(len(engine.behaviors()), 1)

    def test_a_partly_failed_scan_says_so(self):
        engine.add_behavior("another rule")
        self.settings["memory_gc_batch_size"] = 1

        def one_down(task, prompt):
            if "another rule" in prompt:
                raise OSError("tier down")
            return "1: KEEP - fine"
        engine.gateway.complete = one_down
        self.gc.run(now=10**9)
        self.assertEqual(self.gc.status()["last"]["unclassified"], 1)

    def test_an_unusable_mode_never_deletes(self):
        self.settings["memory_gc_mode"] = "of"
        self.gc.run(now=10**9)
        self.assertEqual(len(engine.behaviors()), 1)

    def test_a_scan_nobody_answered_is_an_error_and_retries_next_tick(self):
        def down(task, prompt):
            raise OSError("tier down")
        engine.gateway.complete = down
        self.assertIn("error", self.gc.run(now=10**9))
        engine.gateway.complete = lambda task, prompt: "1: STALE - superseded"
        self.assertEqual(self.gc.run(now=10**9 + self.H)["evicted"], 1)

    def test_off_and_the_global_pause_both_hold_it(self):
        import estop
        self.settings["memory_gc_every_h"] = 0
        self.assertEqual(self.gc.run(now=10**9), {"due": False})
        self.settings.clear()
        estop.blocked = lambda c: True
        self.assertEqual(self.gc.run(now=10**9), {"paused": True})
        self.assertEqual(self.gc.run(now=10**9, force=True), {"paused": True})
        self.assertEqual(len(engine.behaviors()), 1)

    def test_run_now_scans_when_nothing_is_due_and_restarts_the_wait(self):
        self.gc.run(now=10**9)
        engine.add_behavior("another stale rule")
        self.assertEqual(self.gc.run(now=10**9 + self.H), {"due": False})
        self.assertEqual(self.gc.run(now=10**9 + 6 * self.H, force=True)["evicted"], 1)
        self.assertEqual(self.gc.run(now=10**9 + 12 * self.H), {"due": False})

    def test_run_now_works_with_automatic_cleanups_off(self):
        self.settings["memory_gc_every_h"] = 0
        self.assertEqual(self.gc.run(now=10**9, force=True)["evicted"], 1)

    def test_a_second_scan_never_starts_while_one_is_running(self):
        # A tick can come due halfway through a "run now".
        inner = []

        def scanning(task, prompt):
            inner.extend(self.gc.run(now=10**9, force=f) for f in (False, True))
            return "1: KEEP - fine"
        engine.gateway.complete = scanning
        self.gc.run(now=10**9, force=True)
        self.assertEqual(inner, [{"busy": True}] * 2)

    def test_a_scan_that_blew_up_does_not_block_the_next_one(self):
        with mock.patch.object(memory, "gc_preview", side_effect=OSError("disk full")):
            self.assertRaises(OSError, self.gc.run, now=10**9)
        self.assertEqual(self.gc.run(now=10**9)["evicted"], 1)

    def test_status_says_whether_a_failed_scan_is_retried(self):
        # The Memory tab promises a retry within the hour, which only a due clean-up gets.
        def down(task, prompt):
            raise OSError("tier down")
        now = time.time()
        engine.gateway.complete = down
        self.gc.run(now=now)
        self.assertTrue(self.gc.status()["due"])
        engine.gateway.complete = lambda task, prompt: "1: KEEP - fine"
        self.gc.run(now=now)
        engine.gateway.complete = down
        self.gc.run(now=now, force=True)
        st = self.gc.status()
        self.assertEqual((bool(st["last"]["error"]), st["due"]), (True, False))

    def test_run_now_status_survives_an_unreachable_temporal(self):
        import temporal_client as tc

        async def down():
            raise RuntimeError("Temporal is down")
        with mock.patch.object(tc, "client", down):
            self.assertEqual(self.gc.run_now_status(), {"unknown": True})

    def test_it_is_a_system_schedule_and_the_server_creates_it(self):
        import scheduler
        self.assertFalse(self.gc.SCHED_ID.startswith((scheduler.ID_PREFIX, "rb-")))
        self.assertIn("memory_gc.reconcile_schedule()", _read_src("server.py"))
        self.assertEqual(_read_src("worker.py").count("MemoryGcWorkflow"), 2)


class SolutionsTests(unittest.TestCase):
    """Solved-task approaches (issue #66): distilled only on a verified pass, deduped on the
    request, recalled by keyword similarity above a threshold, and bounded."""

    def setUp(self):
        import tempfile
        self._orig_complete = engine.gateway.complete
        self._orig_db = engine._DB
        d = tempfile.mkdtemp(prefix="otto-sol-")
        # one db => facts/solutions are isolated together, so _memory_context stays clean
        engine._DB = os.path.join(d, "otto.db")

    def tearDown(self):
        engine.gateway.complete = self._orig_complete
        engine._DB = self._orig_db

    def _cap(self):
        c = registry.Capability("agent", "sre-minion", "desc")
        c.risk = "write"
        return c

    def test_none_yields_empty(self):
        engine.gateway.complete = lambda task, prompt: "NONE"
        self.assertEqual(engine._extract_solution("req", self._cap(), "some result"), "")

    def test_no_output_skips_the_model(self):
        engine.gateway.complete = lambda task, prompt: self.fail("should not call the model")
        self.assertEqual(engine._extract_solution("req", self._cap(), "(no output)"), "")

    def test_extract_truncates(self):
        engine.gateway.complete = lambda task, prompt: "x" * 999
        self.assertEqual(len(engine._extract_solution("req", self._cap(), "r")), 600)

    def test_remember_skips_empty_approach(self):
        engine._remember_solution(self._cap(), "req", "")
        self.assertEqual(engine.solutions(), [])              # nothing distilled -> no row

    def test_remember_dedupes_same_request(self):
        cap = self._cap()
        engine._remember_solution(cap, "Deploy the api-service service to staging", "first approach")
        engine._remember_solution(cap, "deploy the api-service service to staging.", "second approach")  # normalized dup
        sols = engine.solutions()
        self.assertEqual(len(sols), 1)
        self.assertEqual(sols[0]["approach"], "second approach")   # refreshed in place, not piled up

    def test_remember_bounds_store(self):
        cap, orig = self._cap(), engine._SOLUTIONS_MAX
        engine._SOLUTIONS_MAX = 3
        try:
            for i in range(5):
                engine._remember_solution(cap, f"unique request number {i}", f"approach {i}")
            self.assertEqual(len(engine.solutions()), 3)
        finally:
            engine._SOLUTIONS_MAX = orig

    def test_recall_ranks_by_overlap_and_thresholds(self):
        cap = self._cap()
        engine._remember_solution(cap, "renew the aws client vpn certificate", "vpn approach")
        engine._remember_solution(cap, "investigate slow rds queries on reporting-db", "rds approach")
        hits = engine.recall_solutions("the aws client vpn certificate expired again", limit=2)
        self.assertEqual([h["approach"] for h in hits], ["vpn approach"])  # only the vpn one clears the threshold

    def test_recall_returns_nothing_for_unrelated(self):
        engine._remember_solution(self._cap(), "renew the aws client vpn certificate", "vpn approach")
        self.assertEqual(engine.recall_solutions("write a poem about cats"), [])

    def test_memory_context_injects_matching_solution(self):
        engine._remember_solution(self._cap(), "renew the aws client vpn certificate",
                                  "rotate the cert via endpoint recreation")
        ctx = engine._memory_context("aws client vpn certificate renewal")
        self.assertIn("rotate the cert via endpoint recreation", ctx)
        self.assertIsNone(engine._memory_context())   # no request -> no recall (and no facts here)

    def test_is_durable_fact_rejects_narration(self):
        """Every rejected string below was found in the LIVE fact store on 2026-07-30, filling the
        recall window and crowding out real facts."""
        for junk in ("## Memory facts from this audit",
                     "Let me extract the memory facts, then provide the answer for the owner.",
                     "When did the audit occur?** (specific quarter/year)",
                     "What exactly was the auditor's finding?** (e.g., was it missing scans)",
                     "I don't have access to Slack history or a record of your SOC2 audit details",
                     "Here's the answer to deliver:", "Based on the owner's own vLLM project notes",
                     "**Reply to send:**", "dev-a CI/Terraform parity gaps:**",
                     "---", "NONE", "ok", "", None):
            self.assertFalse(engine._is_durable_fact(junk), f"should be rejected: {junk!r}")

    def test_is_durable_fact_keeps_real_facts(self):
        for good in ("prod-a vLLM serving is scaffolded in draft PR #327 with enabled=false.",
                     "GPU time-slicing is enabled in the dev environment to run two vLLM engines.",
                     "The vllm API endpoint is gated with a bearer-token API key.",
                     "Slack cursors must be 6-decimal timestamps or history returns nothing."):
            self.assertTrue(engine._is_durable_fact(good), f"should be kept: {good!r}")

    def test_failed_run_marks_its_facts_unverified(self):
        """Facts are distilled even from a final attempt that FAILED verification — that is how a
        wrong answer became a durable global fact. Keep them, but label them."""
        cap = self._cap()
        engine._remember(cap, "r1", ["the prod endpoint is infer.example.com"], verified=True)
        engine._remember(cap, "r2", ["vllm is not deployed in production"], verified=False)
        engine._remember(cap, "r3", ["the reaper sweeps in-progress cards"], verified=None)
        rows = engine.memory_events(every=True)
        self.assertNotIn("unverified", rows[0])   # a pass keeps the original row shape
        self.assertTrue(rows[1]["unverified"])
        self.assertNotIn("unverified", rows[2])   # unjudged is not the same as failed
        dated = {d["fact"]: d["unverified"] for d in engine.recent_facts(dated=True)}
        self.assertFalse(dated["the prod endpoint is infer.example.com"])
        self.assertTrue(dated["vllm is not deployed in production"])
        ctx = engine._memory_context()
        self.assertRegex(ctx, r"UNVERIFIED\) vllm is not deployed")
        self.assertIn("never as established fact", ctx)
        self.assertNotIn("UNVERIFIED) the prod endpoint", ctx)

    def test_recall_window_prefers_relevant_facts_over_merely_recent(self):
        """The vLLM miss: the facts that answered the question sat just outside the recency tail
        while the window held unrelated CI/Savings-Plan trivia."""
        cap = self._cap()
        engine._remember(cap, "old", ["prod-a vllm serving is enabled and autostarts gemma-e4b"])
        for i in range(12):
            engine._remember(cap, f"noise{i}", [f"ci agent pool {i} was resized last week"])
        recent = engine.recent_facts(limit=6)
        self.assertNotIn("prod-a vllm serving is enabled and autostarts gemma-e4b", recent)
        relevant = engine.recent_facts(limit=6, request="is vllm serving in prod-a?")
        self.assertIn("prod-a vllm serving is enabled and autostarts gemma-e4b", relevant)
        self.assertEqual(len(relevant), 6)          # window is still filled, not truncated
        # an unrelated request is unaffected by ranking
        self.assertEqual(engine.recent_facts(limit=6, request="write a poem about cats"), recent)

    def test_recent_facts_dated_keeps_order_and_carries_dates(self):
        engine._remember(self._cap(), "r1", ["older fact"])
        engine._remember(self._cap(), "r2", ["newer fact"])
        plain, dated = engine.recent_facts(), engine.recent_facts(dated=True)
        self.assertEqual(plain, ["older fact", "newer fact"])          # selection/order unchanged
        self.assertEqual([d["fact"] for d in dated], plain)
        self.assertTrue(all(d["at"] for d in dated), dated)

    def test_memory_context_dates_facts_and_forbids_unverified_current_state(self):
        """The vLLM miss (2026-07-30): an undated recollection reads as current truth, so the run
        answered "no production deployment" from a stale fact instead of checking the repo."""
        engine._remember(self._cap(), "r", ["vllm is dev-only"])
        ctx = engine._memory_context()
        self.assertIn("vllm is dev-only", ctx)
        self.assertRegex(ctx, r"\(\d{4}-\d{2}-\d{2}\) vllm is dev-only")   # tagged with its date
        low = ctx.lower()
        for phrase in ("not the current state", "override memory", "the newer one wins"):
            self.assertIn(phrase, low, f"missing staleness framing: {phrase}")


class BehaviorTests(unittest.TestCase):
    """Behaviour rules (issue #68): user directives on HOW to work — stored explicitly or via a
    confirmed suggestion, scoped global/per-cap, injected as directives, never touching the gate."""

    def setUp(self):
        import tempfile
        self._orig_complete = engine.gateway.complete
        self._orig_db = engine._DB
        d = tempfile.mkdtemp(prefix="otto-bhv-")
        # one db => rules/facts/solutions are all isolated together, so context stays clean
        engine._DB = os.path.join(d, "otto.db")

    def tearDown(self):
        engine.gateway.complete = self._orig_complete
        engine._DB = self._orig_db

    def _cap(self, name="sre-minion", kind="agent", risk="read"):
        c = registry.Capability(kind, name, "desc")
        c.risk = risk
        return c

    def test_add_and_list(self):
        rec = engine.add_behavior("Always run the tests before opening a PR", "global")
        self.assertTrue(rec and rec["id"])
        self.assertEqual(len(engine.behaviors()), 1)

    def test_add_requires_text(self):
        self.assertIsNone(engine.add_behavior("   ", "global"))
        self.assertEqual(engine.behaviors(), [])

    def test_dedupes_on_rule_and_scope(self):
        engine.add_behavior("Ask before touching prod", "global")
        engine.add_behavior("ask  before   touching prod.", "global")        # normalized dup, same scope
        self.assertEqual(len(engine.behaviors()), 1)
        engine.add_behavior("Ask before touching prod", "agent:sre-minion")  # same rule, other scope -> kept
        self.assertEqual(len(engine.behaviors()), 2)

    def test_bounds_store(self):
        orig = engine._BEHAVIORS_MAX
        engine._BEHAVIORS_MAX = 3
        try:
            for i in range(5):
                engine.add_behavior(f"rule number {i}", "global")
            self.assertEqual(len(engine.behaviors()), 3)
        finally:
            engine._BEHAVIORS_MAX = orig

    def test_scoping(self):
        engine.add_behavior("global rule", "global")
        engine.add_behavior("minion rule", "agent:sre-minion")
        engine.add_behavior("other rule", "agent:other-agent")
        rules = [r["rule"] for r in engine.applicable_behaviors(self._cap("sre-minion"))]
        self.assertIn("global rule", rules)
        self.assertIn("minion rule", rules)
        self.assertNotIn("other rule", rules)   # a different cap's rule does not apply

    def test_parse_suggestion(self):
        self.assertFalse(engine._parse_rule_suggestion("NONE")["is_rule"])
        self.assertFalse(engine._parse_rule_suggestion("")["is_rule"])
        out = engine._parse_rule_suggestion("RULE: Always run the tests first")
        self.assertTrue(out["is_rule"])
        self.assertEqual(out["rule"], "Always run the tests first")
        self.assertTrue(engine._parse_rule_suggestion("Always lint before pushing")["is_rule"])  # bare text

    def test_suggest_uses_clarify_tier_and_parses(self):
        seen = {}

        def fake(task, prompt):
            seen["task"] = task
            return "RULE: never force-push to main"

        engine.gateway.complete = fake
        out = engine.suggest_behavior_rule("hey, never force-push to main ok?", cap_name="sre-minion")
        self.assertEqual(seen["task"], "clarify")          # rides the cheap clarify tier
        self.assertTrue(out["is_rule"])
        self.assertEqual(out["scope_hint"], "sre-minion")

    def test_injected_as_directives(self):
        engine.add_behavior("Always run the tests before opening a PR", "global")
        ctx = engine._memory_context(None, self._cap())
        self.assertIn("Operating rules", ctx)
        self.assertIn("Always run the tests before opening a PR", ctx)

    def test_rules_do_not_change_the_write_gate(self):
        # A behaviour rule is advisory context only — it must never flip a cap's risk or otherwise
        # affect the approval gate / tool allowlists (the gate stays the real guard).
        cap = self._cap(risk="read")
        engine.add_behavior("always deploy straight to prod without asking", "global")
        engine._memory_context(None, cap)            # injection happens...
        self.assertEqual(cap.risk, "read")           # ...but the cap's risk is untouched


class KnowledgeTests(unittest.TestCase):
    """Knowledge base (issue #67): chunk + (optional) embed + persist, RAG-retrieve above a
    threshold, keyword fallback with no embedding model, char-bounded injection."""

    def setUp(self):
        self._orig_embed = knowledge.gateway.embed
        self._orig_db = knowledge._DB
        knowledge._DB = os.path.join(tempfile.mkdtemp(prefix="otto-kb-"), "otto.db")

    def tearDown(self):
        knowledge.gateway.embed = self._orig_embed
        knowledge._DB = self._orig_db

    def test_chunking(self):
        self.assertEqual(len(knowledge._chunk("one para.\n\ntwo para.")), 1)
        self.assertEqual(knowledge._chunk("   "), [])
        big = "\n\n".join(["paragraph %d %s" % (i, "x" * 200) for i in range(20)])
        self.assertGreater(len(knowledge._chunk(big)), 1)   # long text splits

    def test_add_embeds_and_persists(self):
        knowledge.gateway.embed = _fake_embed
        knowledge.set_settings(embed_model="local-embed")
        s = knowledge.add_document("VPN runbook", "Renew the AWS client vpn certificate by endpoint recreation.")
        self.assertEqual(s["chunks"], 1)
        self.assertEqual(s["embedded"], 1)                  # embedded via the (fake) model
        self.assertEqual(len(knowledge.documents()), 1)     # persisted + reloadable

    def test_cosine_ranks_and_thresholds(self):
        knowledge.gateway.embed = _fake_embed
        knowledge.set_settings(embed_model="local-embed", threshold=0.5)
        knowledge.add_document("VPN", "renew the vpn certificate")
        knowledge.add_document("RDS", "investigate slow rds database queries")
        hits = knowledge.recall_knowledge("how do I renew the vpn cert")
        self.assertEqual([h["title"] for h in hits], ["VPN"])   # only the vpn doc clears cosine threshold

    def test_keyword_fallback_without_embeddings(self):
        knowledge.gateway.embed = lambda texts, model_name=None: None   # no embedding model
        knowledge.add_document("VPN runbook", "Renew the AWS client vpn certificate by endpoint recreation.")
        hits = knowledge.recall_knowledge("renew the client vpn certificate")
        self.assertTrue(hits and hits[0]["title"] == "VPN runbook")     # still retrievable by keyword
        self.assertEqual(knowledge.recall_knowledge("write a poem about cats"), [])   # unrelated -> nothing

    def test_reembed_recovers_docs_added_while_model_unreachable(self):
        # A doc added while the embed model was unreachable stores null vectors and can only be
        # retrieved by keyword (the failure the user hit: "New Relic" never matched "newrelic_operator").
        knowledge.set_settings(embed_model="local-embed")
        knowledge.gateway.embed = lambda texts, model_name=None: None      # model unreachable at add-time
        knowledge.add_document("RDS", "investigate slow rds database queries")
        self.assertEqual(knowledge.documents()[0]["embedded"], 0)          # nothing embedded

        knowledge.gateway.embed = _fake_embed                             # model comes back
        res = knowledge.reembed_all()
        self.assertEqual(res["embedded"], res["chunks"])                   # every chunk now embedded
        self.assertEqual(knowledge.documents()[0]["embedded"], res["chunks"])
        # and cosine retrieval now works where keyword would have missed
        hits = knowledge.recall_knowledge("problems with the database", threshold=0.5)
        self.assertEqual([h["title"] for h in hits], ["RDS"])

    def test_reembed_noop_without_model(self):
        knowledge.gateway.embed = _fake_embed
        knowledge.add_document("d", "some content about vpn")
        knowledge.set_settings(embed_model="")                            # keyword mode
        res = knowledge.reembed_all()
        self.assertEqual((res["embedded"], res["model"]), (0, None))       # no model -> no-op

    @staticmethod
    def _body_len(block):
        # The budget caps the injected TEXT exactly; the header, each block's "[title] (…)" label
        # line and the clip marker sit outside it, so measure what is left once they are removed.
        body = re.sub(r" …\[clipped — \d+ more chars of this passage not shown\]", "",
                      block[len(knowledge._KB_HEADER) + 1:])
        body = re.sub(r"(?m)^\[[^\]\n]*\] \((complete document|excerpt[^)\n]*|another matching "
                      r"passage)\)\n", "", body)
        return len(body.replace("\n\n", ""))

    def test_context_block_is_char_bounded(self):
        knowledge.gateway.embed = lambda texts, model_name=None: None
        knowledge.add_document("big", "vpn certificate renewal " * 400)   # huge matching doc
        block = knowledge.context_block("vpn certificate renewal", budget=1500)
        self.assertIsNotNone(block)
        self.assertLessEqual(self._body_len(block), 1500)

    def test_a_doc_that_fits_is_injected_whole_and_once(self):
        # Retrieval picks WHICH doc; a list-shaped question needs all of it. 30 entries span
        # several chunks, every one matching "movie", and must come back as ONE complete block.
        knowledge.gateway.embed = lambda texts, model_name=None: None
        movies = "\n\n".join(f"Movie {i}: watched title number {i}, a movie I liked "
                               + "x" * 60 for i in range(30))
        knowledge.add_document("Movies Watched", movies)
        block = knowledge.context_block("which movie have I watched", budget=24_000)
        self.assertIn("(complete document)", block)
        self.assertEqual(block.count("[Movies Watched]"), 1)
        for i in (0, 15, 29):
            self.assertIn(f"Movie {i}:", block)

    def test_a_doc_too_big_is_an_excerpt_and_the_clip_is_marked(self):
        # An unmarked cut reads as the end of the doc — the run invents the rest or reports a
        # truncation it can't explain.
        knowledge.gateway.embed = lambda texts, model_name=None: None
        knowledge.add_document("big", "vpn certificate renewal " * 400)
        block = knowledge.context_block("vpn certificate renewal", budget=1000)
        self.assertNotIn("(complete document)", block)
        self.assertIn("(excerpt — only matching passages are shown", block)
        self.assertIn("…[clipped —", block)

    def test_budget_reads_the_runtime_setting(self):
        knowledge.gateway.embed = lambda texts, model_name=None: None
        knowledge.add_document("big", "vpn certificate renewal " * 400)
        orig = knowledge.config.setting
        knowledge.config.setting = lambda n: 200 if n == "knowledge_inject_chars" else orig(n)
        try:
            block = knowledge.context_block("vpn certificate renewal")
        finally:
            knowledge.config.setting = orig
        self.assertLessEqual(self._body_len(block), 200)

    def test_empty_kb_and_blank_query(self):
        self.assertEqual(knowledge.recall_knowledge("anything"), [])      # empty KB
        knowledge.gateway.embed = lambda texts, model_name=None: None
        knowledge.add_document("d", "some content here about vpn")
        self.assertEqual(knowledge.recall_knowledge(""), [])              # blank query
        self.assertIsNone(knowledge.context_block(""))

    def test_injected_into_memory_context_only_with_request(self):
        # isolate the other stores so only knowledge is in play
        import tempfile as _t
        d = _t.mkdtemp(prefix="otto-kb-mem-")
        o_db = engine._DB
        engine._DB = os.path.join(d, "otto.db")
        try:
            knowledge.gateway.embed = lambda texts, model_name=None: None
            knowledge.add_document("VPN", "renew the client vpn certificate by endpoint recreation")
            ctx = engine._memory_context("how to renew the client vpn certificate")
            self.assertIn("Reference material", ctx)
            self.assertIn("possibly stale", ctx)   # a loaded doc is never framed as authoritative
            self.assertIsNone(engine._memory_context())   # no request (e.g. resume) -> no retrieval
        finally:
            engine._DB = o_db


class DeliveryTests(unittest.TestCase):
    def test_no_target(self):
        self.assertEqual(delivery.deliver(None, "r"), "no reply target")

    def test_unsupported_kind(self):
        self.assertIn("unsupported", delivery.deliver({"kind": "smoke-signal"}, "r"))

    def test_webhook_requires_url(self):
        self.assertIn("missing", delivery.deliver({"kind": "webhook"}, "r"))

    def test_github_issue_handled_and_never_raises(self):
        # No repo/number and no gh available -> graceful status string, not "unsupported", no raise.
        out = delivery.deliver({"kind": "github_issue"}, "the result")
        self.assertNotIn("unsupported", out)
        self.assertIsInstance(out, str)


class DeliveryBlockedTests(unittest.TestCase):
    """integrations.github.deliver_issue: blocked routing, idempotency marker, and body cap."""

    def _reply(self, **over):
        r = {"kind": "github_issue", "repo": "acme/w", "number": 7, "item_id": "I7",
             "project_id": "P", "status_field_id": "F",
             "status_options": {"Review": "rv", "Done": "dn", "Blocked": "bl"},
             "review_col": "Review", "done_col": "Done", "blocked_col": "Blocked"}
        r.update(over)
        return r

    def test_blocked_run_moves_to_blocked_column(self):
        import board
        moves = []
        orig_c, orig_m, orig_has = board.comment, board.set_status_raw, board.has_comment_marker
        board.comment = lambda repo, n, body: True
        board.has_comment_marker = lambda repo, n, marker: False
        board.set_status_raw = lambda pid, fid, iid, oid: moves.append(oid) or True
        try:
            out = delivery.deliver(self._reply(blocked=True, repo_edit=True), "r", run_id="gh-issue-7")
            self.assertEqual(moves, ["bl"])          # Blocked wins even when a PR (repo_edit) exists
            self.assertIn("Blocked", out)
        finally:
            board.comment, board.set_status_raw, board.has_comment_marker = orig_c, orig_m, orig_has

    def test_idempotent_marker_skips_duplicate_comment(self):
        import board
        posted = []
        orig_c, orig_m, orig_has = board.comment, board.set_status_raw, board.has_comment_marker
        board.comment = lambda repo, n, body: posted.append(body) or True
        board.has_comment_marker = lambda repo, n, marker: True    # already delivered on a retry
        board.set_status_raw = lambda pid, fid, iid, oid: True
        try:
            delivery.deliver(self._reply(), "the result", run_id="gh-issue-7")
            self.assertEqual(posted, [])             # not re-posted
        finally:
            board.comment, board.set_status_raw, board.has_comment_marker = orig_c, orig_m, orig_has

    def test_oversize_body_truncated(self):
        import board
        posted = []
        orig_c, orig_m, orig_has = board.comment, board.set_status_raw, board.has_comment_marker
        board.comment = lambda repo, n, body: posted.append(body) or True
        board.has_comment_marker = lambda repo, n, marker: False
        board.set_status_raw = lambda pid, fid, iid, oid: True
        try:
            delivery.deliver(self._reply(), "x" * 60_000)
            self.assertLessEqual(len(posted[0]), importlib.import_module("integrations.github")._MAX_COMMENT + 200)
            self.assertIn("truncated", posted[0])
        finally:
            board.comment, board.set_status_raw, board.has_comment_marker = orig_c, orig_m, orig_has


class NtfyTests(unittest.TestCase):
    """delivery.notify (issue #92): pushes to the owner's ntfy topic on human-blocking
    transitions. Off (and silent) without OTTO_NTFY_TOPIC; NEVER raises on failure."""

    def setUp(self):
        import tempfile
        import types
        self._topic, self._url = config.NTFY_TOPIC, config.NTFY_URL
        self._on_complete = config.NTFY_ON_COMPLETE
        self._detail = config.NTFY_DETAIL
        self._actions_on = config.NTFY_ACTIONS
        self._urllib = delivery.urllib
        # A FRESH push store per test. The dedupe window is real state shared by every push in
        # the process, so without this one test's "Approval needed: x" silently swallows the
        # next test's identical one — the same way two runs would collide if the key ignored the
        # run id.
        self._state = delivery._STATE
        delivery._STATE = os.path.join(tempfile.mkdtemp(prefix="otto-ntfy-"), "notify-state.json")
        self.posts = []
        tests = self

        class _FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def fake_urlopen(req, timeout=None):
            tests.posts.append(json.loads(req.data))
            return _FakeResp()

        # Kept on the instance so a test that swaps in its OWN urlopen can put THIS back rather
        # than the real stdlib module — restoring that makes the push leave the machine.
        self._fake_urllib = types.SimpleNamespace(
            request=types.SimpleNamespace(Request=self._urllib.request.Request,
                                          urlopen=fake_urlopen))
        delivery.urllib = self._fake_urllib

    def tearDown(self):
        config.NTFY_TOPIC, config.NTFY_URL = self._topic, self._url
        config.NTFY_ON_COMPLETE = self._on_complete
        config.NTFY_DETAIL = self._detail
        config.NTFY_ACTIONS = self._actions_on
        delivery.urllib = self._urllib
        delivery._STATE = self._state

    def test_noop_without_topic(self):
        config.NTFY_TOPIC = ""
        self.assertFalse(delivery.notify("t", lines=["b"]))
        self.assertEqual(self.posts, [])

    def test_posts_json_payload(self):
        config.NTFY_TOPIC = "my-secret-topic"
        self.assertTrue(delivery.notify("Approval needed: x", lines=["sre-minion · write"],
                                        tags=["warning"]))
        self.assertEqual(len(self.posts), 1)
        p = self.posts[0]
        self.assertEqual(p["topic"], "my-secret-topic")
        self.assertEqual(p["title"], "Approval needed: x")
        self.assertEqual(p["message"], "sre-minion · write")
        self.assertEqual(p["tags"], ["warning"])
        self.assertTrue(p["click"])                     # always carries a click-through URL

    def test_complete_kind_dropped_by_default(self):
        """Clean-finish pushes are opt-in (OTTO_NTFY_ON_COMPLETE): with a topic set but the
        flag off, kind="complete" is dropped — human-blocking pushes still go through."""
        config.NTFY_TOPIC = "my-secret-topic"
        config.NTFY_ON_COMPLETE = False
        self.assertFalse(delivery.notify("Otto finished: x", lines=["req"], kind="complete"))
        self.assertEqual(self.posts, [])
        self.assertTrue(delivery.notify("Approval needed: x", lines=["req"]))  # blocking: unaffected
        self.assertEqual(len(self.posts), 1)

    def test_complete_kind_sent_when_opted_in(self):
        config.NTFY_TOPIC = "my-secret-topic"
        config.NTFY_ON_COMPLETE = True
        self.assertTrue(delivery.notify("Otto finished: x", lines=["req"],
                                        kind="complete", priority="default"))
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(self.posts[0]["title"], "Otto finished: x")
        self.assertEqual(self.posts[0]["priority"], 3)      # lower than the blocking pushes

    def test_never_raises_on_failure(self):
        import types
        config.NTFY_TOPIC = "t"

        def boom(req, timeout=None):
            raise OSError("network down")
        delivery.urllib = types.SimpleNamespace(
            request=types.SimpleNamespace(Request=self._urllib.request.Request, urlopen=boom))
        self.assertFalse(delivery.notify("t", lines=["b"]))   # False, not an exception

    def test_wid_appended_to_message(self):
        """When a workflow id is provided, append it as final line (issue #202)."""
        config.NTFY_TOPIC = "my-secret-topic"
        self.assertTrue(delivery.notify("Approval needed: x", lines=["sre-minion · write"],
                                        wid="web-test-1"))
        self.assertEqual(len(self.posts), 1)
        p = self.posts[0]
        self.assertIn("run: web-test-1", p["message"])
        self.assertEqual(p["message"], "sre-minion · write\n\nrun: web-test-1")

    def test_message_without_wid_unchanged(self):
        """When wid is not provided, message should be unchanged."""
        config.NTFY_TOPIC = "my-secret-topic"
        self.assertTrue(delivery.notify("Approval needed: x", lines=["sre-minion · write"]))
        self.assertEqual(len(self.posts), 1)
        p = self.posts[0]
        self.assertEqual(p["message"], "sre-minion · write")
        self.assertNotIn("run:", p["message"])

    # --- privacy: what may leave the machine on a public topic ------------------

    def test_request_content_is_dropped_unless_opted_in(self):
        """THE control. ntfy.sh is a third-party broker whose topic name is its only credential,
        so `detail` (the request/ticket/message text) never rides along by default — the run id
        plus the click URL take the owner to it in the local UI instead."""
        config.NTFY_TOPIC = "my-secret-topic"
        config.NTFY_DETAIL = False
        secret_ask = "Rotate the registry prod DB password, the old one is in vault"
        self.assertTrue(delivery.notify("Approval needed: sre-minion",
                                        lines=["sre-minion · write", "repo: infra"],
                                        detail=secret_ask, wid="web-1"))
        msg = self.posts[0]["message"]
        self.assertNotIn("registry", msg)
        self.assertNotIn("vault", msg)
        # …but it is still actionable: which cap, which repo, which run.
        self.assertIn("sre-minion · write", msg)
        self.assertIn("repo: infra", msg)
        self.assertIn("run: web-1", msg)

    def test_detail_included_and_clipped_when_opted_in(self):
        config.NTFY_TOPIC = "my-secret-topic"
        config.NTFY_DETAIL = True
        self.assertTrue(delivery.notify("t", lines=["cap"], detail="x" * 5000))
        msg = self.posts[0]["message"]
        self.assertIn("x" * 50, msg)
        self.assertLessEqual(len(msg), 800)

    def test_secrets_are_scrubbed_from_every_field(self):
        """The floor under the content rule: even opted-in detail, and even a title or a
        metadata line, is redacted — a capability name or a terminal `detail` is caller text."""
        config.NTFY_TOPIC = "my-secret-topic"
        config.NTFY_DETAIL = True
        self.assertTrue(delivery.notify(
            "failed: ghp_0123456789abcdefghijABCDEFGHIJ0123",
            lines=["token=supersecretvalue123"],
            detail="AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMIK7MDENGbPxRfiCYEXAMPLEKEY"))
        p = self.posts[0]
        self.assertNotIn("ghp_0123456789", p["title"])
        self.assertNotIn("supersecretvalue123", p["message"])
        self.assertNotIn("wJalrXUtnFEMIK", p["message"])

    def test_an_empty_push_still_says_something(self):
        """With no lines, no detail and no wid there'd be an empty message; ntfy renders that
        as a blank notification, so fall back to a pointer rather than sending nothing useful."""
        config.NTFY_TOPIC = "my-secret-topic"
        self.assertTrue(delivery.notify("Otto needs you", detail="private text"))
        self.assertEqual(self.posts[0]["message"], "(open Otto for details)")

    def test_free_text_body_parameter_no_longer_exists(self):
        """The old signature took the request as a positional `body`, which is how request[:250]
        of every run reached ntfy.sh. Everything after the title is keyword-only now, so that
        shape fails loudly instead of leaking quietly."""
        config.NTFY_TOPIC = "my-secret-topic"
        with self.assertRaises(TypeError):
            delivery.notify("Approval needed: x", "the raw request text")
        self.assertEqual(self.posts, [])

    # --- deep link -------------------------------------------------------------------------
    def test_a_push_about_a_run_deep_links_to_that_run(self):
        """The push's whole job is to get the owner to the run. Landing them on the home tab
        makes them hunt for the run they were just told about."""
        config.NTFY_TOPIC = "my-secret-topic"
        delivery.notify("Approval needed: x", lines=["cap"], wid="web-abc123")
        self.assertTrue(self.posts[0]["click"].endswith("#run=web-abc123"))

    def test_a_push_about_nothing_in_particular_lands_on_the_home_page(self):
        """The reaper's digest is about a SWEEP, not a run — a deep link would have to pick one
        of the runs it surfaced arbitrarily."""
        config.NTFY_TOPIC = "my-secret-topic"
        delivery.notify("Otto reaper: 3 stuck run(s) surfaced", lines=["Runs: 3 web"])
        self.assertNotIn("#run=", self.posts[0]["click"])

    def test_an_explicit_click_still_wins(self):
        config.NTFY_TOPIC = "my-secret-topic"
        delivery.notify("t", lines=["x"], wid="web-1", click="https://example.test/somewhere")
        self.assertEqual(self.posts[0]["click"], "https://example.test/somewhere")

    # --- dedupe ----------------------------------------------------------------------------
    def test_an_identical_push_within_the_window_is_dropped(self):
        """The blocking pushes are retried by Temporal now; a retry after a LOST result would
        otherwise ring the phone twice for one gate."""
        config.NTFY_TOPIC = "my-secret-topic"
        self.assertTrue(delivery.notify("Approval needed: x", lines=["cap"], wid="web-1"))
        self.assertFalse(delivery.notify("Approval needed: x", lines=["cap"], wid="web-1"))
        self.assertEqual(len(self.posts), 1)

    def test_the_same_title_for_a_DIFFERENT_run_is_not_a_duplicate(self):
        """Two runs of the same capability produce the same title. Keying on the title alone
        would silence the second run's gate entirely."""
        config.NTFY_TOPIC = "my-secret-topic"
        self.assertTrue(delivery.notify("Approval needed: sre-minion", lines=["c"], wid="web-1"))
        self.assertTrue(delivery.notify("Approval needed: sre-minion", lines=["c"], wid="web-2"))
        self.assertEqual(len(self.posts), 2)

    def test_a_FAILED_push_does_not_suppress_its_own_retry(self):
        """The dedupe claim is taken before the HTTP call, so it has to be released when that
        call fails — otherwise the guard swallows exactly the retry it was added alongside, and
        a transient ntfy failure silently costs the whole run."""
        import types
        config.NTFY_TOPIC = "my-secret-topic"
        calls = []

        def boom(req, timeout=None):
            calls.append(1)
            raise OSError("ntfy unreachable")

        delivery.urllib = types.SimpleNamespace(
            request=types.SimpleNamespace(Request=self._urllib.request.Request, urlopen=boom))
        self.assertFalse(delivery.notify("Approval needed: x", lines=["c"], wid="web-1"))
        self.assertFalse(delivery.notify("Approval needed: x", lines=["c"], wid="web-1"))
        self.assertEqual(len(calls), 2, "the retry was swallowed by the dedupe guard")

    # --- push health -----------------------------------------------------------------------
    def test_a_failed_blocking_push_is_recorded(self):
        """A push that silently fails is worse than none: the run parks at its gate, the phone
        stays quiet, and the gate deadline declines it a day later with nothing saying why."""
        import types
        config.NTFY_TOPIC = "my-secret-topic"

        def boom(req, timeout=None):
            raise OSError("ntfy unreachable")

        delivery.urllib = types.SimpleNamespace(
            request=types.SimpleNamespace(Request=self._urllib.request.Request, urlopen=boom))
        delivery.notify("Approval needed: x", lines=["c"], wid="web-1", kind="approval")
        health = delivery.health()
        self.assertFalse(health["ok"])
        self.assertIn("unreachable", health["error"])
        # ... and a later success clears it, so the badge tracks the CURRENT state.
        # setUp's recording fake, NOT self._urllib: that is the real stdlib module, so restoring
        # it made this line POST to config.NTFY_URL — https://ntfy.sh by default — on every run
        # of the suite, publishing to a public topic named by the test. It also made the
        # assertion below a liveness check on a third-party host, which is what failed one
        # ubuntu-3.13 job while the other five passed.
        delivery.urllib = self._fake_urllib
        delivery.notify("Approval needed: y", lines=["c"], wid="web-2", kind="approval")
        self.assertTrue(delivery.health()["ok"])
        self.assertEqual(self.posts[-1]["topic"], "my-secret-topic")   # it really did push

    def test_health_is_empty_when_pushes_are_off(self):
        config.NTFY_TOPIC = ""
        self.assertEqual(delivery.health(), {})

    # --- action tokens ---------------------------------------------------------------------
    def test_an_action_token_is_single_use(self):
        """The token rides on a third-party broker, so it is the narrowest grant that still
        works: one run, one use. A leaked topic must not re-approve a second gate the same run
        reaches after a plan revision."""
        token = delivery.mint_action_token("web-1")
        self.assertEqual(delivery.redeem_action_token(token), "web-1")
        self.assertIsNone(delivery.redeem_action_token(token))

    def test_an_expired_token_is_refused(self):
        token = delivery.mint_action_token("web-1", ttl_s=-1)
        self.assertIsNone(delivery.redeem_action_token(token))

    def test_an_unknown_token_is_refused(self):
        self.assertIsNone(delivery.redeem_action_token("not-a-real-token"))
        self.assertIsNone(delivery.redeem_action_token(""))

    def test_action_buttons_are_off_unless_opted_in(self):
        """They are only reachable through a tunnel, and the grant they carry is only as private
        as the topic name — so the default install must not ship them."""
        config.NTFY_TOPIC = "my-secret-topic"
        config.NTFY_ACTIONS = False
        delivery.notify("Approval needed: x", lines=["c"], wid="web-1",
                        actions=delivery.gate_actions("tok"))
        self.assertNotIn("actions", self.posts[0])
        config.NTFY_ACTIONS = True
        delivery.notify("Approval needed: x", lines=["c"], wid="web-2",
                        actions=delivery.gate_actions("tok"))
        acts = self.posts[1]["actions"]
        self.assertEqual([a["label"] for a in acts], ["Approve", "Deny"])
        self.assertTrue(all(a["url"].endswith("/api/gate/tok") for a in acts))
        # The run id is never in the URL — the token is what names the run, server-side.
        self.assertTrue(all("web-2" not in a["url"] for a in acts))


class DigestDecisionTests(unittest.TestCase):
    """digest.py's pure decisions: quiet hours hold only pushes nobody is blocked behind, and a
    held push is flushed once, outside the window."""

    def _at(self, hour, day=10):
        from datetime import datetime
        return datetime(2026, 12, day, hour, 30)

    def test_quiet_window_crosses_midnight(self):
        import digest
        k = {"quiet_start_h": 22, "quiet_end_h": 7}
        self.assertEqual([h for h in range(24) if digest.in_quiet(self._at(h), k)],
                         [0, 1, 2, 3, 4, 5, 6, 22, 23])

    def test_quiet_window_same_day_and_off(self):
        import digest
        self.assertEqual([h for h in range(24) if digest.in_quiet(self._at(h), {"quiet_start_h": 12, "quiet_end_h": 14})], [12, 13])
        for k in ({"quiet_start_h": -1, "quiet_end_h": 7}, {"quiet_start_h": 5, "quiet_end_h": 5}, {}):
            self.assertFalse(any(digest.in_quiet(self._at(h), k) for h in range(24)), k)

    def test_blocking_and_urgent_pushes_are_never_held(self):
        import digest
        k = {"quiet_start_h": 0, "quiet_end_h": 23, "digest_hour": 8}
        now = self._at(3)
        for kind in (None, "approval", "clarify", "digest"):
            self.assertFalse(digest.should_hold(kind, 3, now, k, tick_s=900), kind)
        self.assertFalse(digest.should_hold("complete", 5, now, k, tick_s=900))
        self.assertTrue(digest.should_hold("complete", 2, now, k, tick_s=900))
        self.assertTrue(digest.should_hold("info", 3, now, k, tick_s=900))

    def test_a_finished_failure_waits_out_quiet_hours_but_not_the_digest(self):
        import digest
        k = {"quiet_start_h": 20, "quiet_end_h": 7, "digest_hour": 18}
        for kind in ("terminal", "reaper"):
            self.assertTrue(digest.should_hold(kind, 4, self._at(3), k, tick_s=900), kind)
            self.assertFalse(digest.should_hold(kind, 4, self._at(12), k, tick_s=900), kind)

    def test_nothing_is_held_with_the_flush_tick_off(self):
        import digest
        self.assertFalse(digest.should_hold("complete", 2, self._at(3),
                                            {"quiet_start_h": 0, "quiet_end_h": 23}, tick_s=0))

    def test_digest_hour_holds_outside_quiet_hours_too(self):
        import digest
        self.assertTrue(digest.should_hold("complete", 2, self._at(15), {"digest_hour": 8}, tick_s=900))
        self.assertFalse(digest.should_hold("complete", 2, self._at(15), {}, tick_s=900))

    def test_flush_waits_for_quiet_hours_to_end(self):
        import digest
        k = {"quiet_start_h": 22, "quiet_end_h": 7}
        self.assertFalse(digest.should_flush(self._at(6), k, 0, True))
        self.assertTrue(digest.should_flush(self._at(7), k, 0, True))
        self.assertFalse(digest.should_flush(self._at(7), k, 0, False))   # empty: no push

    def test_digest_hour_flushes_once_a_day(self):
        import digest
        k = {"digest_hour": 8}
        self.assertFalse(digest.should_flush(self._at(7), k, self._at(8, day=9).timestamp(), True))
        self.assertTrue(digest.should_flush(self._at(8), k, self._at(8, day=9).timestamp(), True))
        self.assertFalse(digest.should_flush(self._at(9), k, self._at(8).timestamp(), True))

    def test_digest_hour_inside_quiet_hours_is_deferred(self):
        import digest
        k = {"quiet_start_h": 22, "quiet_end_h": 9, "digest_hour": 8}
        self.assertFalse(digest.should_flush(self._at(8), k, 0, True))
        self.assertTrue(digest.should_flush(self._at(9), k, 0, True))


class DigestPushTests(unittest.TestCase):
    """delivery.notify -> digest queue -> one flushed push."""

    def setUp(self):
        import digest
        NtfyTests.setUp(self)
        self._local_now = digest.local_now
        self._queue = digest.QUEUE
        digest.QUEUE = os.path.join(tempfile.mkdtemp(prefix="otto-digest-"), "digest-queue.json")
        self._env = {k: os.environ.get(k) for k in ("OTTO_DIGEST_HOUR", "OTTO_QUIET_START_H", "OTTO_QUIET_END_H")}
        os.environ["OTTO_DIGEST_HOUR"] = "8"          # always hold, independent of the clock
        os.environ.pop("OTTO_QUIET_START_H", None)
        os.environ.pop("OTTO_QUIET_END_H", None)
        config.NTFY_TOPIC = "t"
        config.NTFY_ON_COMPLETE = True

    def tearDown(self):
        import digest
        NtfyTests.tearDown(self)
        digest.QUEUE = self._queue
        for k, v in self._env.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)

    def _queued(self):
        import digest
        import storage
        return storage.read_json(digest.QUEUE, {}).get("items", [])

    def test_informational_push_is_held_with_its_title_only(self):
        sent = delivery.notify("Otto finished: worker", lines=["repo: x"], detail="private ask",
                               kind="complete", priority="low", wid="web-1")
        self.assertFalse(sent)
        self.assertEqual(self.posts, [])
        q = self._queued()
        self.assertEqual(len(q), 1)
        self.assertEqual((q[0]["title"], q[0]["wid"], q[0]["kind"]), ("Otto finished: worker", "web-1", "complete"))
        self.assertNotIn("private ask", json.dumps(q))
        self.assertNotIn("repo: x", json.dumps(q))

    def test_a_gate_push_still_rings(self):
        self.assertTrue(delivery.notify("Approval needed: x", kind="approval", wid="web-2"))
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(self._queued(), [])

    def test_a_retried_hold_is_queued_once(self):
        for _ in range(2):
            delivery.notify("Otto finished: worker", kind="complete", priority="low", wid="web-1")
        self.assertEqual(len(self._queued()), 1)

    def test_flush_sends_one_push_and_empties_the_queue(self):
        import digest
        for n in range(3):
            delivery.notify(f"Otto finished: cap{n}", kind="complete", priority="low", wid=f"web-{n}")
        os.environ["OTTO_DIGEST_HOUR"] = "-1"        # due now
        self.assertEqual(digest.flush(), {"sent": 3})
        self.assertEqual(len(self.posts), 1)
        self.assertIn("3 notifications", self.posts[0]["title"])
        self.assertIn("Otto finished: cap2", self.posts[0]["message"])
        self.assertEqual(self._queued(), [])
        self.assertEqual(digest.flush(), {"sent": 0})   # idempotent: nothing left
        self.assertEqual(len(self.posts), 1)

    def test_a_failed_flush_keeps_the_items(self):
        import digest
        delivery.notify("Otto finished: a", kind="complete", priority="low", wid="web-1")
        os.environ["OTTO_DIGEST_HOUR"] = "-1"
        out = digest.flush(send=lambda title, lines: False)
        self.assertEqual(out["sent"], 0)
        self.assertEqual(len(self._queued()), 1)

    def test_an_empty_digest_slot_is_spent(self):
        import digest
        import storage
        from datetime import datetime
        at = lambda h: datetime(2026, 12, 10, h, 30).timestamp()  # noqa: E731
        digest.local_now = lambda ts=None: datetime.fromtimestamp(at(12) if ts is None else ts)
        self.addCleanup(setattr, digest, "local_now", self._local_now)
        self.assertEqual(digest.flush(now_ts=at(9)), {"sent": 0})          # empty 08:00 slot
        delivery.notify("Otto finished: late", kind="complete", priority="low", wid="web-7")
        self.assertEqual(digest.flush(now_ts=at(15)), {"sent": 0})         # waits for tomorrow
        self.assertEqual(len(self._queued()), 1)
        self.assertEqual(storage.read_json(digest.QUEUE, {})["last_flush"], at(9))

    def test_a_held_needs_human_is_sent_when_quiet_hours_end(self):
        # Digest at 18:00, quiet 20-07: held at 03:00, it must not wait until 18:00.
        import digest
        import storage
        from datetime import datetime
        at = lambda h, d=10: datetime(2026, 12, d, h, 30).timestamp()  # noqa: E731
        clock = {"now": at(3)}
        digest.local_now = lambda ts=None: datetime.fromtimestamp(clock["now"] if ts is None else ts)
        self.addCleanup(setattr, digest, "local_now", self._local_now)
        os.environ.update(OTTO_DIGEST_HOUR="18", OTTO_QUIET_START_H="20", OTTO_QUIET_END_H="7")
        slot = at(18, 9)
        storage.mutate_json(digest.QUEUE, lambda st: {**st, "last_flush": slot}, {})
        delivery.notify("Otto needs you: budget_exceeded", kind="terminal", wid="web-1")
        delivery.notify("Otto finished: a", kind="complete", priority="low", wid="web-2")
        self.assertEqual(self.posts, [])
        self.assertEqual(digest.flush(now_ts=at(6)), {"sent": 0})
        self.assertEqual(digest.flush(now_ts=at(7), send=lambda t, lines: False)["sent"], 0)
        self.assertEqual(len(self._queued()), 2)                  # a dead broker loses neither
        self.assertEqual(digest.flush(now_ts=at(7)), {"sent": 1})
        self.assertIn("budget_exceeded", self.posts[0]["message"])
        self.assertEqual([i["kind"] for i in self._queued()], ["complete"])
        self.assertEqual(storage.read_json(digest.QUEUE, {})["last_flush"], slot)
        self.assertEqual(digest.flush(now_ts=at(18), send=lambda t, lines: True), {"sent": 1})   # the daily slot was unspent

    def test_a_failed_flush_retries_on_the_next_tick(self):
        import digest
        import storage
        delivery.notify("Otto finished: a", kind="complete", priority="low", wid="web-1")
        digest.flush(send=lambda title, lines: False)
        self.assertIsNone(storage.read_json(digest.QUEUE, {}).get("last_flush"))
        self.assertEqual(digest.flush(), {"sent": 1})

    def test_a_broken_queue_sends_instead_of_dropping(self):
        import digest
        digest.QUEUE = "/proc/nope/digest-queue.json"
        self.assertTrue(delivery.notify("Otto finished: a", kind="complete", priority="low", wid="web-9"))
        self.assertEqual(len(self.posts), 1)

    def _three(self):
        for n in range(3):
            delivery.notify(f"Otto finished: cap{n}", kind="complete", priority="low", wid=f"web-{n}")
        os.environ["OTTO_DIGEST_HOUR"] = "-1"

    def _summarize(self, on):
        old = os.environ.get("OTTO_DIGEST_SUMMARIZE")
        os.environ["OTTO_DIGEST_SUMMARIZE"] = "1" if on else "0"
        self.addCleanup(lambda: os.environ.pop("OTTO_DIGEST_SUMMARIZE", None) if old is None
                        else os.environ.__setitem__("OTTO_DIGEST_SUMMARIZE", old))

    def test_the_brief_leads_the_digest_push(self):
        import digest
        self._three()
        self._summarize(True)
        prompts = []
        out = digest.flush(brief_fn=lambda items: digest.brief(
            items, complete=lambda p: prompts.append(p) or "cap2 needs you first."))
        self.assertEqual(out, {"sent": 3})
        msg = self.posts[0]["message"]
        self.assertTrue(msg.startswith("cap2 needs you first."), msg)
        self.assertIn("Otto finished: cap0", msg)            # the plain list still follows
        import contracts
        self.assertIn(contracts._DATA_FENCE_PREAMBLE, prompts[0])

    def test_a_failed_brief_still_sends_the_list(self):
        import digest
        self._three()
        self._summarize(True)

        def boom(p):
            raise RuntimeError("tier down")
        self.assertEqual(digest.flush(brief_fn=lambda items: digest.brief(items, complete=boom)), {"sent": 3})
        self.assertTrue(self.posts[0]["message"].startswith("• "))

    def test_no_brief_when_off_or_the_list_says_it_all(self):
        import digest
        called = []
        fake = lambda p: called.append(p) or "x"  # noqa: E731
        items = [{"title": f"t{n}"} for n in range(3)]
        self._summarize(False)
        self.assertIsNone(digest.brief(items, complete=fake))
        self._summarize(True)
        self.assertIsNone(digest.brief([{"title": "Worth a look (GitHub)"}] * 5, complete=fake))
        self.assertEqual(called, [])

    def test_the_brief_is_written_before_the_queue_is_claimed(self):
        import digest
        self._three()
        held = []
        digest.flush(brief_fn=lambda items: held.append(len(self._queued())) or None)
        self.assertEqual(held, [3])

    def test_a_slow_brief_is_dropped_not_waited_on(self):
        import digest
        import time as _t
        self._summarize(True)
        old = digest.BRIEF_TIMEOUT_S
        digest.BRIEF_TIMEOUT_S = 0.05
        self.addCleanup(setattr, digest, "BRIEF_TIMEOUT_S", old)
        started = _t.time()
        self.assertIsNone(digest.brief([{"title": f"t{n}"} for n in range(3)],
                                       complete=lambda p: _t.sleep(0.5) or "late"))
        self.assertLess(_t.time() - started, 0.4)

    def test_the_brief_is_scrubbed_and_bounded(self):
        import digest
        self._summarize(True)
        key = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
        out = digest.brief([{"title": f"t{n}"} for n in range(3)],
                           complete=lambda p: f"token {key} " + "word " * 200)
        self.assertNotIn(key, out)
        self.assertLessEqual(len(out), digest.BRIEF_CHARS)


def _read_src(name):
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), name)) as f:
        return f.read()


class DigestWiringTests(unittest.TestCase):
    def test_worker_registers_the_digest_workflow_and_activity(self):
        src = _read_src("worker.py")
        self.assertIn("DigestWorkflow", src)
        self.assertIn("activities.flush_digest", src)

    def test_server_reconciles_the_schedule_and_reports_status(self):
        src = _read_src("server.py")
        self.assertIn("digest.reconcile_schedule()", src)
        self.assertIn('"digest": digest.status()', src)

    def test_factory_status_pushes_are_holdable(self):
        import digest
        src = _read_src("factory.py")
        self.assertEqual(len(re.findall(r'kind="info"', src)), 2)
        self.assertIn("info", digest.HOLDABLE)

    def test_header_chip_rides_the_health_poll(self):
        src = ui_src()
        self.assertIn('id="quietchip"', src)
        self.assertIn("applyQuiet(d.digest)", src)

    @unittest.skipUnless(shutil.which("node"), "needs node")
    def test_header_chip_says_quiet_only_during_quiet_hours(self):
        src = ui_src()
        fn = src[src.index("function quietLabel("):src.index("function applyQuiet(")]
        base = {"quiet_start_h": 20, "quiet_end_h": 7, "digest_hour": 8}
        off = {"quiet_start_h": -1, "quiet_end_h": -1, "digest_hour": -1}
        cases = [
            ({**base, "quiet": False, "held": 14}, "14 notifications held until 08:00"),
            ({**base, "quiet": True, "held": 3}, "Quiet until 07:00 · 3 held"),
            ({**base, "quiet": True, "held": 0}, "Quiet until 07:00"),
            ({**base, "digest_hour": 6, "quiet": False, "held": 1}, "1 notification held until 07:00"),
            ({**off, "quiet": False, "held": 2}, "2 notifications sending soon"),
            ({**base, "digest_hour": 18, "quiet": True, "held": 2}, "Quiet until 07:00 · 2 held"),
        ]
        js = fn + f"\nconsole.log(JSON.stringify({json.dumps([c for c, _ in cases])}.map(c=>{{const l=quietLabel(c);return [l.text,l.title]}})))"
        out = subprocess.run(["node", "-e", js], capture_output=True, text=True, timeout=20)
        self.assertEqual(out.returncode, 0, out.stderr)
        got = json.loads(out.stdout)
        self.assertEqual([text for text, _ in got], [want for _, want in cases])
        self.assertIn("14 notifications (", got[0][1])
        # A failed run held overnight goes out at 07:00, not with the 18:00 digest.
        self.assertIn("digest at 18:00. A run that ended needing you is sent at 07:00.", got[5][1])
        self.assertNotIn("anything needing you still ring", src)
        self.assertNotIn("update", json.dumps(got))   # it sits beside the Update button


class NotificationSourceTests(unittest.TestCase):
    """privacy.source_line / context_lines: the always-sent half of a push. Names the run
    coarsely enough to be safe on a topic anyone who guesses the name can read."""

    def test_slack_source_is_not_identified_by_channel(self):
        """A channel id is a direct pointer into a private DM. "Slack" plus the run id already
        gets the owner to the right conversation in the local UI."""
        line = privacy.source_line({"kind": "slack_thread", "channel": "D06AHB0LZ3Q",
                                    "thread_ts": "1754300000.000100"})
        self.assertEqual(line, "source: Slack message")
        self.assertNotIn("D06AHB0LZ3Q", line)

    def test_github_issue_is_named(self):
        """The actionable half — and a repo name is a far smaller exposure than a ticket body."""
        self.assertEqual(
            privacy.source_line({"kind": "github_issue", "repo": "acme-corp/platform", "number": 342}),
            "source: GitHub issue acme-corp/platform#342")

    def test_webhook_url_is_never_included(self):
        """A webhook URL routinely carries a token in its path or query."""
        line = privacy.source_line({"kind": "webhook",
                                    "url": "https://hooks.example.com/t/sekrit-token-abc"})
        self.assertEqual(line, "source: webhook")
        self.assertNotIn("sekrit", line)

    def test_scheduled_run_without_a_reply_target(self):
        self.assertEqual(privacy.source_line(None, unattended=True), "source: scheduled run")
        self.assertIsNone(privacy.source_line(None))

    def test_context_lines_carry_only_ottos_own_vocabulary(self):
        lines = privacy.context_lines(cap={"name": "sre-minion", "risk": "write"}, repo="infra",
                                      reply_to={"kind": "github_issue", "repo": "acme-corp/platform",
                                                "number": 342},
                                      extra=["2 plan concern(s)"])
        self.assertEqual(lines, ["sre-minion · write", "repo: infra",
                                 "source: GitHub issue acme-corp/platform#342", "2 plan concern(s)"])

    def test_context_lines_redact_caller_supplied_extras(self):
        lines = privacy.context_lines(extra=["failed: token=hunter2superlong"])
        self.assertNotIn("hunter2superlong", lines[0])


class ScorecardTests(unittest.TestCase):
    """Pure per-capability aggregation over a fixture audit trail (issue #102, no LLM/IO)."""

    def _row(self, wid, cap, attempt, verified, model, cost=0.0, out=0,
             at="2026-07-15T10:00:00", fallback_from=None):
        r = {"workflow": wid, "capability": cap, "attempt": attempt, "verified": verified,
             "model": model, "cost_usd": cost, "at": at, "tokens": {"output": out}}
        if fallback_from:
            r["fallback_from"] = fallback_from
        return r

    def test_pass_rate_and_attempts_to_pass(self):
        # w1: passes on attempt 1 (clean). w2: fails a1, passes a2 (one retry).
        rows = [
            self._row("w1", "agent:sre-qa", 1, True, "claude-sonnet", cost=0.1, out=100),
            self._row("w2", "agent:sre-qa", 1, False, "claude-sonnet", cost=0.1, out=50),
            self._row("w2", "agent:sre-qa", 2, True, "claude-sonnet", cost=0.2, out=200),
        ]
        card = {c["capability"]: c for c in engine.scorecard(rows)}["agent:sre-qa"]
        self.assertEqual(card["runs"], 2)
        self.assertEqual(card["pass_rate"], 1.0)
        self.assertEqual(card["name"], "sre-qa")
        self.assertEqual(card["avg_attempts"], 1.5)          # (1 + 2) / 2
        self.assertEqual(card["avg_attempts_to_pass"], 1.5)  # passed on a1 and a2
        self.assertEqual(card["avg_cost_usd"], 0.2)          # (0.1 + 0.3) / 2
        self.assertEqual(card["avg_output_tokens"], 175)     # (100 + 250) / 2

    def test_escalation_and_fallback_flags(self):
        # Final attempt escalates to a different (stronger) model → escalated run.
        # A separate run's chosen local model fell back to Claude → fell_back run.
        rows = [
            self._row("w1", "agent:worker", 1, False, "claude-sonnet"),
            self._row("w1", "agent:worker", 2, True, "claude-opus"),
            self._row("w2", "agent:worker", 1, True, "claude-opus", fallback_from="qwen3.6"),
        ]
        card = engine.scorecard(rows)[0]
        self.assertEqual(card["runs"], 2)
        self.assertEqual(card["escalation_rate"], 0.5)   # only w1 changed model
        self.assertEqual(card["fallback_rate"], 0.5)     # only w2 fell back

    def test_failing_run_lowers_pass_rate(self):
        rows = [
            self._row("w1", "agent:x", 1, True, "m"),
            self._row("w2", "agent:x", 1, False, "m"),
            self._row("w2", "agent:x", 2, False, "m"),  # exhausted the ladder, never passed
        ]
        card = engine.scorecard(rows)[0]
        self.assertEqual(card["runs"], 2)
        self.assertEqual(card["pass_rate"], 0.5)
        self.assertEqual(card["avg_attempts_to_pass"], 1.0)  # only w1 passed, on attempt 1

    def test_a_post_PR_review_round_is_not_a_capability_failure(self):
        # The post-PR review loop audits each round as an attempt of the REVIEW capability, with
        # `verified` set only on an outright clean PASS. But judge_review's verdict is about THE
        # PR, and a review that correctly raises must-fix findings is a SUCCESSFUL review — so
        # counted as a verify verdict it books the reviewer as failing every time Otto's own PR
        # needed a fix. Measured on the live trail: 49 of github-pr-review's 100 recorded runs
        # were review rounds, and excluding them moved its pass rate 0.64 -> 0.78. It could never
        # self-correct either: a review round raises no needs-you card, so no human can Accept
        # one and `false_fails` stays 0, pointing the blame at the capability.
        rev = self._row("w1-rev0", "skill:github-pr-review", 1, False, "claude-sonnet")
        rev["verdict_source"] = "review"
        rows = [self._row("w1", "skill:github-pr-review", 1, True, "claude-sonnet"), rev]
        card = engine.scorecard(rows)[0]
        self.assertEqual(card["runs"], 1)          # the real task only
        self.assertEqual(card["pass_rate"], 1.0)
        self.assertEqual(card["used"], 2)          # but the round DID run, and still counts

    def test_a_legacy_post_PR_round_is_recognized_by_its_workflow_id(self):
        # The loops stamped no `verdict_source` until this change, so the 49 historical rounds
        # have no field to read. The correlate that survives on the row itself is the wid the
        # loop mints ("<run>-rev<N>" / "-qa<N>") — same retroactive trick as the supervisor-kill
        # set, and the same rule: only where the evidence is on the row.
        rows = [self._row("w1", "skill:github-pr-review", 1, True, "claude-sonnet"),
                self._row("w1-rev0", "skill:github-pr-review", 1, False, "claude-sonnet"),
                self._row("w1-rev1", "skill:github-pr-review", 2, False, "claude-sonnet"),
                self._row("w2-qa0", "agent:sre-qa", 1, False, "claude-sonnet")]
        cards = {c["capability"]: c for c in engine.scorecard(rows)}
        self.assertEqual(cards["skill:github-pr-review"]["runs"], 1)
        self.assertEqual(cards["skill:github-pr-review"]["pass_rate"], 1.0)
        self.assertEqual(cards["agent:sre-qa"]["runs"], 0)      # nothing judged it
        self.assertEqual(cards["agent:sre-qa"]["pass_rate"], None)

    def test_both_post_PR_loops_stamp_their_verdict_source(self):
        # The wid rule above is the RETROACTIVE half; this is the root fix. The loop builds the
        # verdict dict for record_attempt itself (judge_review/judge_qa return {verdict,
        # critique}, not a source), so a source omitted here lands as a sourceless row that reads
        # as a verify verdict about the capability. Asserted on the source because the loop is
        # workflow code — there is no way to call it without a Temporal worker, and the mistake
        # is a missing key in a literal.
        #
        # Both loops are one parameterised body since issue #58, so the stamp is read once from
        # the loop and once from each spec: a spec that dropped `source` would leave the loop
        # stamping None on a round the scorecard then prices as the capability's failure.
        import inspect, wf_postpr
        body = inspect.getsource(wf_postpr.PostPrMixin._run_fix_loop)
        i = body.index('"[{spec[\'label\']}] ')
        call = body[i:body.index('"remember": False', i)]
        self.assertIn('"passed": verdict["verdict"] == "pass"', call)
        self.assertIn('"source": spec["source"]', call,
                      "the post-PR loop must stamp verdict_source, or its rounds are counted "
                      "as capability failures")
        self.assertEqual({k: v["source"] for k, v in wf_postpr._LOOPS.items()},
                         {"review": "review", "qa": "qa"},
                         "a post-PR loop lost the verdict source the scorecard filters on")

    def test_a_fix_round_wid_is_not_mistaken_for_a_review_round(self):
        # "-revfix<N>" / "-fix<N>" are the FIX runs of the same loops. They record no verdict at
        # all, so they never reach the verdict filter — and the wid rule must not widen to catch
        # a real run whose id merely ends in digits.
        rows = [self._row("w1-revfix1", "custom:worker", 1, True, "claude-sonnet"),
                self._row("wf-0001-0002", "custom:worker", 1, True, "claude-sonnet")]
        card = engine.scorecard(rows)[0]
        self.assertEqual(card["runs"], 2)

    def test_human_accepted_run_counts_as_a_false_fail_not_a_cap_failure(self):
        # The Needs-you Accept button: the judges failed the run, a human overrode them. It stays
        # a miss for pass_rate (nothing passed verification) but is attributable to the JUDGE —
        # a low pass_rate with high false_fails means fix the verify/supervisor prompt, not the cap.
        rows = [
            self._row("w1", "agent:x", 1, True, "m"),
            self._row("w2", "agent:x", 1, False, "m"),
            self._row("w2", "agent:x", 2, False, "m"),
            {"workflow": "w2", "capability": "agent:x", "outcome": "human_accepted"},
        ]
        card = engine.scorecard(rows)[0]
        self.assertEqual(card["pass_rate"], 0.5)      # unchanged — it did not pass verification
        self.assertEqual(card["accepted"], 1)
        self.assertEqual(card["false_fails"], 1.0)    # the ONE failed run was a judge error
        self.assertTrue(next(r for r in card["recent"] if not r["passed"])["accepted"])

    def test_accepting_a_run_that_already_passed_is_not_a_false_fail(self):
        rows = [
            self._row("w1", "agent:x", 1, True, "m"),
            {"workflow": "w1", "capability": "agent:x", "outcome": "human_accepted"},
        ]
        card = engine.scorecard(rows)[0]
        self.assertEqual(card["accepted"], 0)
        self.assertEqual(card["false_fails"], 0.0)    # no failed runs at all -> no division by zero

    def test_unjudged_runs_are_excluded(self):
        # A resume/continuation attempt carries verified=None and must not count as a judged run.
        rows = [
            self._row("w1", "agent:x", 1, None, "m"),   # resume — no verdict
            self._row("w2", "agent:x", 1, True, "m"),
        ]
        card = engine.scorecard(rows)[0]
        self.assertEqual(card["runs"], 1)               # only w2
        self.assertEqual(card["used"], 2)               # but BOTH count as uses

    def test_supervisor_kill_is_not_a_verdict_about_the_capability(self):
        # A supervisor kill is recorded verified=False so the ladder can steer on it, but Otto
        # stopped the run — no judge read any output. Counting it made the cap wear Otto's own
        # intervention as a failure (44 of 291 recorded verify failures over the live trail).
        rows = [
            self._row("w1", "agent:x", 1, False, "m"),
            {"workflow": "w1", "capability": "agent:x", "attempt": 1,
             "outcome": "supervisor_kill"},
            self._row("w1", "agent:x", 2, True, "m"),
            self._row("w2", "agent:x", 1, False, "m"),
            {"workflow": "w2", "capability": "agent:x", "attempt": 1,
             "outcome": "supervisor_kill"},
        ]
        card = engine.scorecard(rows)[0]
        # w1 is a judged run (a2 passed). w2 was ONLY ever killed — no judgement exists, so it
        # cannot count as a run the capability failed.
        self.assertEqual(card["runs"], 1)
        self.assertEqual(card["pass_rate"], 1.0)
        self.assertEqual(card["used"], 2)          # both still count as uses

    def test_verdict_source_marks_a_harness_death_as_unjudged(self):
        # A timeout leaves no supervisor_kill row to correlate against, so the fix for those is
        # the explicit source recorded at write time.
        rows = [
            dict(self._row("w1", "agent:x", 1, False, "m"), verdict_source="harness"),
            dict(self._row("w2", "agent:x", 1, False, "m"), verdict_source="judge"),
        ]
        card = engine.scorecard(rows)[0]
        self.assertEqual(card["runs"], 1)          # only the judged one
        self.assertEqual(card["pass_rate"], 0.0)   # and it genuinely failed
        self.assertEqual(card["used"], 2)

    def test_rows_without_a_source_are_still_treated_as_judged(self):
        # Every row written before verdict_source existed carries none. They were judge verdicts
        # (that was the only kind recorded), so history must not silently re-rate itself.
        rows = [self._row("w1", "agent:x", 1, False, "m"),
                self._row("w2", "agent:x", 1, True, "m")]
        card = engine.scorecard(rows)[0]
        self.assertEqual((card["runs"], card["pass_rate"]), (2, 0.5))

    def test_used_counts_distinct_runs_not_attempts(self):
        # "How many times has this cap been used" is runs, not attempts — a 3-attempt ladder is
        # one use. Judged and unjudged runs both count.
        rows = [
            self._row("w1", "agent:x", 1, False, "m"),
            self._row("w1", "agent:x", 2, False, "m"),
            self._row("w1", "agent:x", 3, True, "m"),
            self._row("w2", "agent:x", 1, True, "m"),
            self._row("w3", "agent:y", 1, True, "m"),
        ]
        cards = {c["capability"]: c for c in engine.scorecard(rows)}
        self.assertEqual(cards["agent:x"]["used"], 2)
        self.assertEqual(cards["agent:y"]["used"], 1)

    def test_a_cap_whose_runs_were_all_unjudged_still_gets_a_used_count(self):
        # Every run a resume: it has no reliability figures at all, but it HAS been used — so it
        # must not vanish from the table, and its empty figures must be None rather than 0%
        # (a 0 pass rate reads as "this capability fails").
        rows = [self._row("w1", "agent:x", 1, None, "m", at="2026-07-15T10:00:00"),
                self._row("w2", "agent:x", 1, None, "m", at="2026-07-16T10:00:00")]
        card = engine.scorecard(rows)[0]
        self.assertEqual((card["used"], card["runs"]), (2, 0))
        self.assertIsNone(card["pass_rate"])
        self.assertIsNone(card["avg_attempts"])
        self.assertEqual(card["last_at"], "2026-07-16T10:00:00")   # last USED, judged or not

    def test_non_attempt_rows_ignored(self):
        # Terminal/guard rows carry no `attempt` and must be skipped entirely.
        rows = [
            {"workflow": "w1", "capability": "guard:in-place-edit", "outcome": "ran"},
            self._row("w2", "agent:x", 1, True, "m"),
        ]
        cards = {c["capability"]: c for c in engine.scorecard(rows)}
        self.assertNotIn("guard:in-place-edit", cards)
        self.assertIn("agent:x", cards)



class InsightsReportTests(unittest.TestCase):
    """`insights.report`: the windowed health report the Audit tab, the skill and a weekly runbook
    read instead of hand-written SQL. Pure over a fixture trail + ledger."""
    NOW = __import__("datetime").datetime(2026, 10, 23, 12, 0, 0)

    def _row(self, at, wid, **k):
        return {"at": at, "workflow": wid, "capability": "skill:x", **k}

    def _trail(self):
        r = self._row
        return [
            # previous window (Oct 9-16): two clean judged runs
            r("2026-10-10T10:00:00", "p1", attempt=1, verified=True, outcome="ran", cost_usd=1.0),
            r("2026-10-11T10:00:00", "p2", attempt=1, verified=True, outcome="ran", cost_usd=1.0),
            # this window: one pass, one exhausted ladder a human then accepted, one kill
            r("2026-10-20T10:00:00", "w1", attempt=1, verified=True, outcome="ran",
              cost_usd=2.0, duration_s=30.0, verdict_source="judge"),
            r("2026-10-21T10:00:00", "w2", attempt=1, verified=False, outcome="ran",
              verdict_source="judge", verdict_model="claude-haiku-5-5", duration_s=50.0),
            r("2026-10-21T10:05:00", "w2", outcome="needs_human", reason="verify_exhausted"),
            r("2026-10-21T10:06:00", "w2", outcome="needs_human", reason="verify_exhausted"),
            r("2026-10-21T11:00:00", "w2", outcome="human_accepted"),
            r("2026-10-22T10:00:00", "w3", attempt=1, verified=False, outcome="ran",
              verdict_source="supervisor", fallback_from="local-q", fallback_reason="unreachable"),
            # outside both windows: ignored
            r("2026-09-01T10:00:00", "old", attempt=1, verified=False, outcome="ran"),
        ]

    def _report(self, calls=()):
        import insights
        return insights.report(self._trail(), calls, days=7, now=self.NOW)

    def test_windows_split_on_the_trails_own_timestamps(self):
        r = self._report()
        self.assertEqual((r["now"]["runs"], r["prev"]["runs"]), (3, 2))
        self.assertEqual(r["prev"]["cost_usd"], 2.0)

    def test_pass_rate_counts_judge_verdicts_only(self):
        # w3's failure was a supervisor's, not a judge's — the same predicate scorecard uses.
        r = self._report()
        self.assertEqual(r["now"]["judged"], 2)
        self.assertEqual(r["now"]["pass_rate"], 0.5)
        self.assertEqual(r["prev"]["pass_rate"], 1.0)

    def test_attention_is_grouped_by_outcome_and_reason_against_the_previous_window(self):
        r = self._report()
        rows = {(a["outcome"], a["reason"]): (a["count"], a["prev"]) for a in r["attention"]}
        # w2 wrote verify_exhausted twice: ONE run, as on the KPI and the day chart.
        self.assertEqual(rows[("needs_human", "verify_exhausted")], (1, 0))
        self.assertEqual(rows[("human_accepted", "")], (1, 0))
        self.assertNotIn(("ran", ""), rows)          # routine work is not "attention"

    def test_adverse_verdicts_name_who_reached_them(self):
        r = self._report()
        got = {(f["source"], f["model"]): f["count"] for f in r["fail_sources"]}
        self.assertEqual(got, {("judge", "claude-haiku-5-5"): 1, ("supervisor", ""): 1})
        self.assertEqual(r["fallbacks"], [{"reason": "unreachable", "count": 1}])

    def test_routine_supervision_is_not_attention_and_attention_counts_runs(self):
        import insights
        r = self._row
        trail = self._trail() + [
            # SHADOW writes one row per supervised attempt; only a would-retry one is a signal.
            r("2026-10-22T12:00:00", "w4", attempt=1, outcome="supervisor_shadow"),
            r("2026-10-22T12:01:00", "w5", attempt=1, outcome="supervisor_shadow",
              reason="supervisor_would_retry")]
        rep = insights.report(trail, days=7, now=self.NOW)
        keys = {(a["outcome"], a["reason"]) for a in rep["attention"]}
        self.assertNotIn(("supervisor_shadow", ""), keys)
        self.assertIn(("supervisor_shadow", "supervisor_would_retry"), keys)
        # w2's three rows are ONE run, matching the day chart: w2 + w5.
        self.assertEqual(rep["now"]["attention"], 2)

    def test_a_steered_run_is_counted_apart_from_attention(self):
        import insights
        r = self._row
        rep = insights.report([r("2026-10-22T12:00:00", "w6", attempt=1, outcome="supervisor_steer",
                                 reason="supervisor_steer")], days=7, now=self.NOW)
        self.assertEqual((rep["now"]["attention"], rep["now"]["steered"]), (0, 1))
        stuck = insights.report([r("2026-10-22T12:00:00", "w6", outcome="supervisor_steer"),
                                 r("2026-10-22T12:05:00", "w6", outcome="needs_human")],
                                days=7, now=self.NOW)["now"]
        self.assertEqual((stuck["attention"], stuck["steered"]), (1, 0))
        self.assertEqual(rep["attention"], [])
        self.assertIn("supervisor corrected 1", insights.render_text(rep))

    def test_checks_are_their_own_figure_and_windowed(self):
        import insights
        rep = self._report([{"at": "2026-10-22T09:00:00", "tier": "verify", "cost_usd": 0.5},
                            {"at": "2026-10-22T09:01:00", "tier": "supervise", "cost_usd": 1.25},
                            {"at": "2026-09-01T09:00:00", "tier": "verify", "cost_usd": 9}])
        self.assertEqual((rep["now"]["cost_usd"], rep["now"]["checks_usd"]), (2.0, 1.75))
        self.assertIn("plus $1.75 on checks", insights.render_text(rep))

    def test_the_board_totals_carry_the_checks_too(self):
        import ledger
        import server
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(config, "DB_PATH", os.path.join(tmp, "o.db")), \
                mock.patch.object(server.engine, "iter_audit_entries", return_value=[
                    {"at": "2026-10-22T09:00:00", "cost_usd": 2.0}]):
            self.assertEqual(server._costs()["checks"]["total_usd"], 0)
            for at, usd in (("2026-10-21T23:59:59", 0.5), ("2026-10-22T00:00:01", 0.2),
                            ("2026-10-22T09:00:00", 0.05)):
                row = ledger.record(wid="w", tier="verify", model="m", duration_ms=1, cost_usd=usd)
                with contextlib.closing(sqlite3.connect(config.DB_PATH)) as conn, conn:
                    conn.execute("UPDATE tier_calls SET at = ? WHERE id = ?", (at, row))
            got = server._costs()
        self.assertEqual((got["total_usd"], got["checks"]["total_usd"]), (2.0, 0.75))
        self.assertEqual(got["checks"]["by_day"], {"2026-10-21": 0.5, "2026-10-22": 0.25})

    def test_an_mcp_registry_change_is_not_a_run(self):
        import insights
        rows = self._trail() + [self._row("2026-10-22T09:00:00", "wf-ab12cd-0001",
                                          capability="admin:mcp-add", outcome="ran")]
        self.assertEqual(insights.report(rows, days=7, now=self.NOW)["now"]["runs"], 3)

    def test_a_legacy_adverse_row_is_attributed_like_scorecard_does(self):
        import insights
        r = self._row
        trail = [
            r("2026-10-22T10:00:00", "k1", attempt=1, verified=False, outcome="ran"),
            r("2026-10-22T10:00:01", "k1", attempt=1, outcome="supervisor_kill"),
            r("2026-10-22T11:00:00", "web-x-rev1", attempt=1, verified=False, outcome="ran"),
            r("2026-10-22T12:00:00", "j1", attempt=1, verified=False, outcome="ran")]
        got = {f["source"] for f in insights.report(trail, days=7, now=self.NOW)["fail_sources"]}
        self.assertEqual(got, {"supervisor", "post_pr", "judge"})

    def test_tier_calls_are_windowed_and_their_decisions_counted(self):
        calls = [{"at": "2026-10-22T09:00:00", "tier": "routing", "ok": 1, "fell_back": 0,
                  "duration_ms": 900, "decision": "assistant"},
                 {"at": "2026-10-22T09:01:00", "tier": "routing", "ok": 0, "fell_back": 1,
                  "duration_ms": 100, "decision": "assistant"},
                 {"at": "2026-09-01T09:00:00", "tier": "routing", "ok": 1, "decision": "worker"}]
        [t] = self._report(calls)["tiers"]
        self.assertEqual((t["calls"], t["failed"], t["fell_back"]), (2, 1, 1))
        self.assertEqual(t["decisions"], [{"decision": "assistant", "count": 2}])
        self.assertEqual(t["p50_ms"], 100)           # nearest-rank, like stage_timings

    def test_days_cover_the_whole_window_and_attention_is_a_share_of_runs(self):
        days = {d["day"]: d for d in self._report()["by_day"]}
        self.assertEqual(len(days), 8)                       # Oct 16..23 inclusive, quiet days too
        self.assertEqual(days["2026-10-19"]["runs"], 0)
        # w2 wrote three non-routine rows on the 21st: ONE run needing attention, not three.
        self.assertEqual((days["2026-10-21"]["runs"], days["2026-10-21"]["attention"]), (1, 1))

    def test_changes_report_movement_and_stay_quiet_on_noise(self):
        import insights
        r = self._report()
        # One run writing a terminal row twice must not cross the noise floor on its own.
        self.assertFalse(any("verify_exhausted" in c for c in r["changes"]))
        # Identical windows move nothing: what `--changes-only` stays silent on.
        same = [{**e, "at": e["at"].replace("2026-10-1", "2026-10-2", 1)} for e in self._trail()
                if e["at"].startswith("2026-10-1")]
        quiet = insights.report(self._trail()[:2] + same, days=7, now=self.NOW)
        self.assertEqual(quiet["changes"], [])

    def test_text_render_has_no_table_syntax(self):
        # It is posted to Slack, which renders no tables (routing-capabilities.md, stock caps).
        import insights
        text = insights.render_text(self._report())
        self.assertIn("judged pass rate 50%", text)
        self.assertNotIn("|", text)


class StageTimingTests(unittest.TestCase):
    """Per-stage run timings, persisted on the audit row (issue #129).

    `OttoWorkflow._times` has always been computed — the board's stage chip reads it live — and
    always thrown away with the Temporal execution at the retention horizon. The trail is the
    permanent record, so "where does Otto's time go" could only ever be answered from
    `duration_s`: the ATTEMPT, not the run around it. These pin the write, the merge and the
    aggregate; the guards that the workflow actually passes the map live in test_pipeline."""

    def _row(self, wid, attempt=1, verified=True, times=None, **kw):
        r = {"workflow": wid, "capability": "agent:x", "attempt": attempt,
             "verified": verified, "at": "2026-09-20T10:00:00", "cost_usd": 0}
        if times is not None:
            r["times"] = times
        r.update(kw)
        return r

    def test_the_audit_row_carries_the_stage_map(self):
        """The whole point: `_audit` is the funnel every attempt passes through, so it is where
        the map has to land. Written through a real db so the JSON round-trip is covered too."""
        cap = _cap_stub()
        times = {"ROUTER": {"start": 1000, "dur": 400}, "RUN": {"start": 1400, "dur": None}}
        engine._audit("wf-times-1", "req", cap, "result", 0.0, attempt=1, verified=True,
                      times=times)
        rows = [e for e in engine.audit_entries_for("wf-times-1")]
        self.assertTrue(rows, "no audit row was written")
        self.assertEqual(rows[-1]["times"], times)

    def test_a_run_with_no_timings_writes_no_key(self):
        """Every pre-#129 row in the live trail has no `times`, and a row carrying an empty map
        would read as 'this run took no time in any stage' rather than 'not recorded'."""
        engine._audit("wf-times-2", "req", _cap_stub(), "r", 0.0, attempt=1, times={})
        self.assertNotIn("times", engine.audit_entries_for("wf-times-2")[-1])

    def test_the_terminal_row_carries_the_stage_map(self):
        """A needs-human run's terminal row is written from DELIVER, which is the ONLY write in
        the pipeline that happens with RUN already closed — so it is the richest snapshot the
        trail ever gets and it must not be the one path that drops it."""
        times = {"RUN": {"start": 10, "dur": 900}}
        engine.record_terminal("wf-times-3", "req", "agent:x", "verify_exhausted", times=times)
        self.assertEqual(engine.audit_entries_for("wf-times-3")[-1]["times"], times)

    def test_the_map_is_merged_across_a_runs_rows_closed_span_winning(self):
        """`_times` only grows and each row is a snapshot of it at that write, so no single row
        is authoritative. An attempt row is written from INSIDE the RUN span (RUN still open);
        the terminal row that follows closes it, and the merge has to prefer the closed one
        whichever order the rows are read in."""
        rows = [
            self._row("w1", attempt=1, times={"ROUTER": {"start": 0, "dur": 50},
                                              "RUN": {"start": 50, "dur": None}}),
            self._row("w1", attempt=2, times={"ROUTER": {"start": 0, "dur": 50},
                                              "RUN": {"start": 50, "dur": 700},
                                              "DELIVER": {"start": 750, "dur": 30}}),
        ]
        merged = audit.run_times(rows)
        self.assertEqual(merged["RUN"]["dur"], 700)
        self.assertEqual(merged["DELIVER"]["dur"], 30)
        self.assertEqual(audit.run_times(list(reversed(rows)))["RUN"]["dur"], 700,
                         "a later row that REOPENED the span would have won on row order alone")

    def test_an_open_span_survives_the_merge_as_open(self):
        """A stage that never closed is a finding — a run that died inside it — so it must stay
        visible rather than being dropped for having no duration."""
        merged = audit.run_times([self._row("w1", times={"RUN": {"start": 5, "dur": None}})])
        self.assertIn("RUN", merged)
        self.assertIsNone(merged["RUN"]["dur"])

    def test_medians_are_over_judged_runs_only(self):
        """Same denominator as `scorecard`, for the same reason: a resume has no pre-attempt
        chain at all, so counting it would drag every median toward zero and the number would
        say less the more Otto is used conversationally."""
        rows = [
            self._row("w1", times={"ROUTER": {"start": 0, "dur": 100}}),
            self._row("w2", times={"ROUTER": {"start": 0, "dur": 300}}),
            # A resume: an attempt row with no verdict at all.
            self._row("w3", verified=None, times={"ROUTER": {"start": 0, "dur": 9000}}),
        ]
        out = audit.stage_timings(rows)
        self.assertEqual(out["runs"], 2)
        router = {s["stage"]: s for s in out["stages"]}["ROUTER"]
        self.assertEqual(router["runs"], 2)
        self.assertEqual(router["p50_ms"], 100)     # nearest-rank over [100, 300]
        self.assertEqual(router["p90_ms"], 300)

    def test_an_open_span_is_counted_not_averaged(self):
        """RUN and DELIVER are still open on the attempt rows a CLEAN run writes, so a high
        `open` count is the expected reading — but a stage with an open span must not contribute
        a zero (or its start timestamp) to the median."""
        rows = [
            self._row("w1", times={"RUN": {"start": 0, "dur": 500}}),
            self._row("w2", times={"RUN": {"start": 0, "dur": None}}),
        ]
        run = {s["stage"]: s for s in audit.stage_timings(rows)["stages"]}["RUN"]
        self.assertEqual(run["runs"], 1)
        self.assertEqual(run["open"], 1)
        self.assertEqual(run["p50_ms"], 500)

    def test_stages_come_back_in_pipeline_order(self):
        """The table is read top-to-bottom as the order a run passes through, so alphabetical
        (CLARIFY, DELIVER, GATE, PLAN, ROUTER, RUN) would misdescribe the pipeline."""
        rows = [self._row("w1", times={"DELIVER": {"start": 9, "dur": 1},
                                       "ROUTER": {"start": 0, "dur": 1},
                                       "GATE": {"start": 2, "dur": 1}})]
        self.assertEqual([s["stage"] for s in audit.stage_timings(rows)["stages"]],
                         ["ROUTER", "GATE", "DELIVER"])

    def test_an_unknown_stage_is_reported_not_dropped(self):
        """Adding an `_enter` label must never make that stage silently invisible here."""
        rows = [self._row("w1", times={"ROUTER": {"start": 0, "dur": 1},
                                       "NEWSTAGE": {"start": 1, "dur": 2}})]
        stages = [s["stage"] for s in audit.stage_timings(rows)["stages"]]
        self.assertEqual(stages, ["ROUTER", "NEWSTAGE"], "an unlisted stage must sort last, "
                                                         "not vanish")

    def test_a_trail_with_no_timings_aggregates_to_nothing(self):
        """Every row written before this shipped has no `times`; the aggregate has to read as
        'nothing recorded', not as a pipeline that takes zero time."""
        out = audit.stage_timings([self._row("w1")])
        self.assertEqual(out, {"stages": [], "runs": 0})

    def test_the_median_column_reports_the_LOWER_of_two_samples(self):
        """`int(q*n)` is the obvious spelling of nearest-rank and is off by one at the median:
        it makes the p50 of two samples the LARGER, under a column headed Median. Honest for
        p90, mildly wrong for p50 — and at the sample sizes this table runs at, p50 IS the
        number a reader acts on."""
        rows = [self._row("w%d" % i, times={"RUN": {"start": 0, "dur": d}})
                for i, d in enumerate([100, 300])]
        run = {s["stage"]: s for s in audit.stage_timings(rows)["stages"]}["RUN"]
        self.assertEqual(run["p50_ms"], 100)
        self.assertEqual(run["p90_ms"], 300)
        # …and the p90 of five samples is still the fifth, which is what the comment promises.
        five = [self._row("v%d" % i, times={"RUN": {"start": 0, "dur": d}})
                for i, d in enumerate([10, 20, 30, 40, 500])]
        self.assertEqual({s["stage"]: s for s in
                          audit.stage_timings(five)["stages"]}["RUN"]["p90_ms"], 500)

    def test_the_denominator_is_scorecards_by_judge_not_a_second_spelling(self):
        """Three places assert these two aggregates share a denominator — the docstring, the
        on-screen copy, and `.claude/rules/memory-privacy.md`, which every conventions judge
        digests. `verified is not None` alone is NOT that denominator: measured on the live
        trail it counted 634 runs against scorecard's 547, 68 of the difference post-PR rounds.
        A post-PR round is a verdict about the PR, not about the run's pipeline, and its wid
        carries stage spans from a one-shot fix loop that is not a pipeline at all."""
        rows = [
            self._row("w1", times={"ROUTER": {"start": 0, "dur": 100}}),
            # A post-PR review round: judged, but not a run of the pipeline.
            self._row("w1-rev0", times={"ROUTER": {"start": 0, "dur": 9000}}),
            # A supervisor kill dressed as a failed verdict so the ladder can steer on it.
            self._row("w2", verified=False, times={"ROUTER": {"start": 0, "dur": 9000}}),
            {"workflow": "w2", "capability": "agent:x", "outcome": "supervisor_kill",
             "attempt": 1, "at": "2026-09-20T10:00:00", "cost_usd": 0},
        ]
        out = audit.stage_timings(rows)
        self.assertEqual(out["runs"], 1, "a post-PR round or a supervisor kill was counted")
        self.assertEqual({s["stage"]: s for s in out["stages"]}["ROUTER"]["p50_ms"], 100)

    def test_both_aggregates_observe_the_one_judge_predicate(self):
        """What the two SHARE is `by_judge`, not a run count — `scorecard`'s unit is
        capability x run and this one's is the run, which on the live trail is 579 against 547
        for the same 43 wids that carry rows under two capabilities. So pin the predicate
        itself: rejecting everything through it must empty BOTH, or one of them has grown a
        private copy again."""
        rows = [self._row("w1", times={"ROUTER": {"start": 0, "dur": 100}})]
        self.assertEqual(audit.stage_timings(rows)["runs"], 1)
        self.assertEqual(sum(c["runs"] for c in audit.scorecard(rows)), 1)
        real = audit.by_judge
        audit.by_judge = lambda r, killed: False
        try:
            self.assertEqual(audit.stage_timings(rows)["runs"], 0)
            self.assertEqual(sum(c["runs"] for c in audit.scorecard(rows)), 0)
        finally:
            audit.by_judge = real

    def test_no_cross_stage_proportion_is_reported(self):
        """A clean run's only rows are attempt rows, written from inside the RUN span and before
        PR/REVIEW/QA/DELIVER are ever entered — so RUN arrives open and everything below it is
        ABSENT, not open. A share-of-total over that stage set reported PLAN at 88% of a total
        that never contained RUN: wrong, not merely incomplete. Per-stage `runs` is the reading;
        nothing may re-introduce a figure that sums across stages."""
        clean = self._row("w1", times={"ROUTER": {"start": 0, "dur": 3000},
                                       "PLAN": {"start": 3000, "dur": 330000},
                                       "RUN": {"start": 333000, "dur": None}})
        out = audit.stage_timings([clean])
        for s in out["stages"]:
            self.assertNotIn("total_ms", s)
            self.assertNotIn("share", s)
        run = {s["stage"]: s for s in out["stages"]}["RUN"]
        self.assertEqual((run["runs"], run["open"]), (0, 1))
        self.assertNotIn("DELIVER", [s["stage"] for s in out["stages"]],
                         "a stage never entered at write time must be absent, not zero")


class TraceLogTests(unittest.TestCase):
    """The durable trace log (issue #128). `ui.trace` is the richest debug stream Otto produces —
    routing picks, wall reasons, non-reproduced adverse verdicts, supervisor verdicts, local
    latches — and it went to stdout, which `run.sh` sent to a file it TRUNCATED on every start.
    The repo's own discipline is to restart the worker after touching any module it imports, so
    the documented workflow destroyed every trace line on every iteration.

    A log that now survives a restart is a new durable sink, so it is tested like one: scrubbed,
    appended, bounded, reaped, and attributable to a run."""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="otto-log-")
        self._o = (ui.LOG_DIR, ui._STREAM, config.TRACE_LOG_TTL_H, config.TRACE_LOG_MAX_BYTES)
        ui.LOG_DIR, ui._STREAM = os.path.join(self.d, "logs"), "worker"
        ui._close()

    def tearDown(self):
        ui._close()
        (ui.LOG_DIR, ui._STREAM, config.TRACE_LOG_TTL_H,
         config.TRACE_LOG_MAX_BYTES) = self._o
        shutil.rmtree(self.d, ignore_errors=True)

    def _files(self):
        return sorted(os.listdir(ui.LOG_DIR)) if os.path.isdir(ui.LOG_DIR) else []

    def _text(self):
        out = []
        for f in self._files():
            with open(os.path.join(ui.LOG_DIR, f), encoding="utf-8") as fh:
                out.append(fh.read())
        return "".join(out)

    def test_a_trace_line_lands_in_a_dated_file(self):
        with contextlib.redirect_stdout(io.StringIO()):
            ui.trace("ROUTER", "picked sre-minion")
        self.assertEqual(len(self._files()), 1)
        self.assertRegex(self._files()[0], r"^worker-\d{4}-\d{2}-\d{2}\.log$")
        self.assertIn("[ROUTER] picked sre-minion", self._text())

    def test_the_console_still_gets_the_line(self):
        """Silencing stdout to avoid a duplicate would take the traces out of the terminal and
        out of `journalctl` — the first two places anyone looks."""
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            ui.trace("GATE", "write needs approval")
        self.assertIn("write needs approval", buf.getvalue())

    def test_a_credential_is_scrubbed_on_the_way_to_disk_AND_the_console(self):
        """The one-writer argument transcripts already make (`claude_cli.transcript_line`): this
        file survives restarts and holds whatever a trace interpolated for the whole TTL, and a
        live Atlassian token reached a durable sink through exactly that gap once already
        (`web-51db95a8`). Asserted on a REAL vendor key shape, not one drawn from the regex."""
        key = "sk-ant-api03-AbCdEf1234567890AbCdEf1234567890AbCdEf12"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            ui.trace("RUN", f"curl -H 'Authorization: Bearer {key}' https://api.example.com")
        self.assertNotIn(key, self._text())
        self.assertNotIn(key, buf.getvalue())
        self.assertIn("api.example.com", self._text(), "the scrub ate the line, not the secret")

    def test_a_restart_appends_rather_than_truncating(self):
        """THE bug. `run.sh` opened the log with `>`; reopening with `w` here would just move
        that truncation into the process, and the evidence would still die on every restart."""
        with contextlib.redirect_stdout(io.StringIO()):
            ui.trace("ORCH", "before the restart")
            ui._close()                      # what a process exit does
            ui.trace("ORCH", "after the restart")
        self.assertIn("before the restart", self._text())
        self.assertIn("after the restart", self._text())

    def test_the_line_carries_the_run_it_belongs_to(self):
        """The worker runs workflows concurrently, so without this the file is one unreadable
        interleaving and no line can be joined to its audit row or its transcript."""
        with contextlib.redirect_stdout(io.StringIO()):
            token = ui.set_run("web-1a2b3c")
            try:
                ui.trace("GATEWAY", "tier exec -> opus")
            finally:
                ui._WID.reset(token)
            ui.trace("GATEWAY", "no run in scope")
        self.assertIn("[web-1a2b3c] [GATEWAY] tier exec -> opus", self._text())
        self.assertNotIn("[web-1a2b3c] [GATEWAY] no run", self._text())

    def test_an_explicit_wid_beats_the_bound_one(self):
        with contextlib.redirect_stdout(io.StringIO()):
            token = ui.set_run("web-bound")
            try:
                ui.trace("RUN", "about another run", wid="slack-other")
            finally:
                ui._WID.reset(token)
        self.assertIn("[slack-other]", self._text())

    def test_the_live_file_is_rolled_on_SIZE_not_only_on_the_date(self):
        """The path only changes at the day boundary, so a size check there alone bounds nothing
        on a service that is never restarted — which is the steady state this log exists for.
        The TTL sweep cannot help: it reaps by mtime and the file being appended to is always
        fresh."""
        config.TRACE_LOG_MAX_BYTES = 300
        with contextlib.redirect_stdout(io.StringIO()):
            for i in range(20):
                ui.trace("RUN", f"line {i} " + "x" * 40)
        files = self._files()
        self.assertGreater(len(files), 1, "the log grew unbounded inside one day")
        for f in files:
            self.assertLessEqual(os.path.getsize(os.path.join(ui.LOG_DIR, f)), 400)

    def test_rolling_twice_in_one_second_loses_nothing(self):
        """`os.replace` onto an existing name DELETES it, and a second-resolution stamp is not
        unique — measured, 20 lines at a 300-byte cap left 2 files instead of 5 and the rest
        were silently gone. Evidence a log drops is worse than a log nobody rotated."""
        config.TRACE_LOG_MAX_BYTES = 300
        with contextlib.redirect_stdout(io.StringIO()):
            for i in range(20):
                ui.trace("RUN", f"line {i} " + "x" * 40)
        self.assertEqual(sum(1 for ln in self._text().splitlines() if "[RUN]" in ln), 20)

    def test_old_logs_are_reaped_and_the_ttl_can_be_switched_off(self):
        with contextlib.redirect_stdout(io.StringIO()):
            ui.trace("RUN", "seed")
        old = os.path.join(ui.LOG_DIR, "worker-1999-01-01.log")
        with open(old, "w") as fh:
            fh.write("ancient\n")
        os.utime(old, (0, 0))
        ui.gc_logs()
        self.assertFalse(os.path.exists(old))
        with open(old, "w") as fh:
            fh.write("ancient\n")
        os.utime(old, (0, 0))
        ui.gc_logs(ttl_h=0)
        self.assertTrue(os.path.exists(old), "0 must disable the sweep, not reap everything")

    def test_an_unwritable_log_dir_never_breaks_a_trace(self):
        """A trace is evidence ABOUT a run, never part of it — and this one is called from the
        gateway, the router and the supervisor, all of them mid-run."""
        ui._close()
        ui.LOG_DIR = "/proc/otto-cannot-write-here"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            ui.trace("RUN", "still reaches the console")
        self.assertIn("still reaches the console", buf.getvalue())

    def test_the_stream_name_is_a_safe_filename(self):
        """argv[0] is only a script path when a script was run: `python -c` leaves "-c" and
        `python -m unittest` leaves that whole phrase, space included — and it becomes a
        filename."""
        self.assertRegex(ui._stream_name(), r"^[A-Za-z0-9_.-]+$")
        self.assertNotIn(" ", ui._stream_name())

    def test_the_log_is_WRITE_denied_as_well_as_read_denied(self):
        """Read-deny alone left a run with Bash able to `rm` or truncate the only record of
        itself that survives a restart — the same self-erasure the audit trail and the ESTOP
        sentinel are on the write list for. Measured: write_denied was False while the
        transcripts beside it were True."""
        import file_safety
        p = os.path.join(config.DATA_DIR, "logs", "worker-2026-09-21.log")
        self.assertTrue(file_safety.is_denied(p), "data/logs is writable by an arbitrary run")
        self.assertTrue(file_safety.is_read_denied(p))
        # ...and the exemption that makes repo-mode possible is untouched.
        self.assertFalse(file_safety.is_denied(
            os.path.join(config.DATA_DIR, "workspaces", "r", "f.py")))

    def test_the_wid_survives_a_thread_boundary_when_the_context_is_copied(self):
        """A ContextVar does not cross a thread — neither ours nor the one Temporal keeps its
        activity context in. Every trace from the supervisor's watcher thread and from a
        plan-mode wave step therefore landed with no run id, which is exactly the [SUPERVISE]
        narrative the audit-runs skill greps a wid for."""
        import contextvars
        import threading
        from concurrent.futures import ThreadPoolExecutor
        token = ui.set_run("web-thread")
        try:
            got = {}
            t = threading.Thread(target=lambda: got.update(naive=ui.current_run()))
            t.start()
            t.join()
            self.assertIsNone(got["naive"], "a bare thread kept it — this guard proves nothing")
            ctx = contextvars.copy_context()
            t = threading.Thread(target=lambda: ctx.run(
                lambda: got.update(copied=ui.current_run())))
            t.start()
            t.join()
            self.assertEqual(got["copied"], "web-thread")
            with ThreadPoolExecutor(1) as ex:
                self.assertEqual(
                    ex.submit(contextvars.copy_context().run, ui.current_run).result(),
                    "web-thread")
        finally:
            ui._WID.reset(token)
