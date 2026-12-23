#!/usr/bin/env python3
"""The whole unittest suite, in parallel: `./.venv/bin/python run_tests.py`.

One process per test file, the big ones split by class, because the suite mostly waits. It runs
what `python -m unittest` runs and fails if the two would not add up."""
import argparse
import concurrent.futures
import os
import re
import subprocess
import sys
import time
import unittest

ROOT = os.path.dirname(os.path.abspath(__file__))
CHUNK = 50          # tests per process, never splitting a class


def _leaves(suite):
    for t in suite:
        if isinstance(t, unittest.TestSuite):
            yield from _leaves(t)
        else:
            yield t


def plan(names=None):
    """`[(label, [unittest targets], tests)]`, covering every discovered test exactly once."""
    loader = unittest.TestLoader()
    suite = loader.loadTestsFromNames(names) if names else loader.discover(ROOT)
    per_class = {}
    for t in _leaves(suite):
        c = type(t)
        # A file that failed to import becomes a _FailedTest: rerun it by name so it fails there.
        key = ((t._testMethodName, t._testMethodName) if c.__module__ == "unittest.loader"
               else (c.__module__, f"{c.__module__}.{c.__qualname__}"))
        per_class[key] = per_class.get(key, 0) + 1
    chunks, open_chunk = [], {}
    for (module, target), n in per_class.items():
        cur = open_chunk.get(module)
        if cur is None or cur[2] + n > CHUNK:
            cur = open_chunk[module] = [module, [], 0]
            chunks.append(cur)
        cur[1].append(target)
        cur[2] += n
    return [tuple(c) for c in chunks]


def _run(chunk):
    label, targets, want = chunk
    t0 = time.time()
    p = subprocess.run([sys.executable, "-m", "unittest", *targets], cwd=ROOT, text=True,
                       stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    m = re.findall(r"^Ran (\d+) tests?", p.stdout, re.M)
    ran = int(m[-1]) if m else 0
    skipped = re.findall(r"^OK \(.*?skipped=(\d+)", p.stdout, re.M)
    return (label, p.returncode == 0 and ran == want, ran, want, time.time() - t0, p.stdout,
            int(skipped[-1]) if skipped else 0)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("names", nargs="*", help="modules or classes (default: everything)")
    ap.add_argument("-j", type=int, default=min(16, 2 * (os.cpu_count() or 2)),
                    help="processes at once (default: %(default)s)")
    a = ap.parse_args(argv)
    t0, total, bad, skips = time.time(), 0, 0, 0
    chunks = plan(a.names)
    with concurrent.futures.ThreadPoolExecutor(a.j) as ex:
        for f in concurrent.futures.as_completed([ex.submit(_run, c) for c in chunks]):
            label, ok, ran, want, secs, out, skipped = f.result()
            total, skips = total + ran, skips + skipped
            print(f"{'ok  ' if ok else 'FAIL'} {label} {ran} tests {secs:.1f}s", flush=True)
            if not ok:
                bad += 1
                print(out if ran == want else f"{out}\nran {ran} tests, expected {want}", flush=True)
    print(f"\n{total} tests in {time.time() - t0:.0f}s: {'FAILED' if bad else 'OK'} (skipped={skips})")
    return 1 if bad or not total else 0


if __name__ == "__main__":
    sys.exit(main())
