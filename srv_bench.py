"""Admin -> Model benchmark routes: pool + runs, one report, start a run.

A mixin of `server.Handler`. The bench runs as its OWN process (`bench.py run`), never in the
server or a Temporal worker: it spends real tokens, takes minutes, and re-points the record sinks
at a temp dir for its cases — none of which belongs in a request thread. Results and progress
meet this module only through `bench_store` (the db), so there is no second channel to drift.
"""
import json
import os
import re
import subprocess
import sys
import threading
import time
from urllib.parse import parse_qs, urlparse

import bench_report
import bench_store
import config
import estop
import gateway

from facade import srv as _srv

_START = threading.Lock()
_ONLY = re.compile(r"^[\w-]{0,40}$")


class BenchRoutes:
    def _get_bench(self):
        """GET /api/bench — what can be benched, past runs, and the one in flight."""
        cfg = gateway.load()
        pool = [{"label": m["name"], "provider": gateway.backend_of(m),
                 "local": gateway.backend_of(m) != "claude"} for m in cfg.get("pool") or []
                if gateway.backend_of(m) in ("claude", "local")
                and not re.search(r"embed", m["name"], re.I)]
        self._send(200, json.dumps({
            "models": pool, "incumbent": gateway._model_for("routing", cfg)["name"],
            "runs": bench_store.runs(), "status": bench_store.status(),
            "prices": bench_store.prices()}))

    def _get_bench_report(self):
        """GET /api/bench/report?run=ID&vs=label — `bench_report.build`, the CLI's own dict."""
        q = parse_qs(urlparse(self.path).query)
        run_id = (q.get("run") or [""])[0]
        if not run_id:
            known = bench_store.runs(1)
            run_id = known[0]["run_id"] if known else ""
        by = {}
        for r in bench_store.rows(run_id=run_id) if run_id else []:
            by.setdefault(r["label"], []).append(r)
        vs = (q.get("vs") or [""])[0] or (next(iter(by)) if len(by) > 1 else None)
        rep = bench_report.build(by, vs, bench_store.prices())
        rep["run"] = run_id
        rep["what"] = {r["case_id"]: r["what"] for rows in by.values() for r in rows if r.get("what")}
        rep["cases"] = {lbl: [{k: r.get(k) for k in ("case_id", "area", "n", "passes", "ms", "fell_back",
                                                      "unmeasured")}
                              for r in rows] for lbl, rows in by.items()}
        self._send(200, json.dumps(rep))

    def _post_bench_price(self, body):
        """POST /api/bench/price {model, usd_per_hour} — what a model's node costs per hour (0 clears)."""
        label = (body.get("model") or "").strip()
        if label not in [m["name"] for m in gateway.load().get("pool") or []]:
            self._send(400, json.dumps({"error": "not a pool model"})); return
        try:
            usd = float(body.get("usd_per_hour") or 0)
        except (TypeError, ValueError):
            usd = -1
        if not 0 <= usd <= 1000:
            self._send(400, json.dumps({"error": "price must be between 0 and 1000 USD per hour"})); return
        bench_store.set_price(label, usd)
        self._send(200, json.dumps({"ok": True, "prices": bench_store.prices()}))

    def _post_bench_delete(self, body):
        """POST /api/bench/delete {run} | {all: true} — drop old results. Never one still running."""
        with _START:   # a run cannot claim the slot between the running-check and the delete
            cur = bench_store.status()
            running = cur if cur and cur["state"] == "running" else None
            run_id = (body.get("run") or "").strip()
            if body.get("all"):
                if running:
                    self._send(409, json.dumps({"error": "a bench is running; wait for it to finish"})); return
                n = bench_store.clear()
            elif re.match(r"^[\w-]{1,40}$", run_id):
                if running and running["run_id"] == run_id:
                    self._send(409, json.dumps({"error": "that run is still going"})); return
                n = bench_store.delete_run(run_id)
                try:
                    os.remove(os.path.join(config.DATA_DIR, "logs", f"bench-{run_id}.log"))
                except OSError:
                    pass
            else:
                self._send(400, json.dumps({"error": "give a run id, or all: true"})); return
        self._send(200, json.dumps({"ok": True, "deleted": n}))

    def _post_bench_run(self, body):
        """POST /api/bench/run {models:[label…], run?, repeats?, only?} — bench them in turn."""
        if estop.blocked("bench"):
            self._send(409, json.dumps({"error": "paused: the global stop is engaged"})); return
        labels = [str(x).strip() for x in body.get("models") or []][:6]
        pool = [m["name"] for m in gateway.load().get("pool") or []]
        # Labels come from the trusted pool, never straight into argv.
        if not labels or any(lb not in pool for lb in labels):
            self._send(400, json.dumps({"error": "pick one or more pool models"})); return
        only = (body.get("only") or "").strip()
        run_id = (body.get("run") or "").strip() or bench_store.new_run_id()
        try:
            repeats = max(1, min(5, int(body.get("repeats") or 1)))
        except (TypeError, ValueError):
            repeats = 1
        if not _ONLY.match(only) or not re.match(r"^[\w-]{1,40}$", run_id):
            self._send(400, json.dumps({"error": "bad run id or case prefix"})); return
        with _START:
            cur = bench_store.status()
            if cur and cur["state"] == "running":
                self._send(409, json.dumps({"error": "a bench is already running",
                                            "status": cur})); return
            os.makedirs(os.path.join(config.DATA_DIR, "logs"), exist_ok=True)
            log = open(os.path.join(config.DATA_DIR, "logs", f"bench-{run_id}.log"), "ab")
            try:
                subprocess.Popen(
                    [sys.executable, os.path.join(_srv().HERE, "bench.py"), "run",
                     *[x for lb in labels for x in ("--model", lb)],
                     "--run", run_id, "-n", str(repeats), "--only", only],
                    cwd=_srv().HERE, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                    start_new_session=True)
            finally:
                log.close()
            # Hold the lock until the child owns the slot, or a double-click starts two.
            for _ in range(40):
                st = bench_store.status()
                if st and st["run_id"] == run_id:
                    break
                time.sleep(0.1)
        self._send(200, json.dumps({"ok": True, "run": run_id, "status": bench_store.status()}))
