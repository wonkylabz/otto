"""GitHub notifications for whoever `gh` is signed in as: review requests, mentions, assignments,
CI failures on their PRs. Reads `GET /notifications`; never marks anything read."""
import json
import time
from datetime import datetime, timezone

NAME = "github"
LABEL = "GitHub"
HELP = "Your unread GitHub notifications (review requests, mentions, assignments), via gh."
_LIMIT = 50


def normalize(opts):
    return {"participating": bool((opts or {}).get("participating", True))}


def _iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ts(iso):
    try:
        return datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except (TypeError, ValueError):
        return None


def html_url(api_url, repo):
    """`https://api.github.com/repos/o/r/pulls/12` -> `https://github.com/o/r/pull/12`."""
    if not api_url:
        return f"https://github.com/{repo}" if repo else None
    path = api_url.split("/repos/", 1)[-1]
    return "https://github.com/" + path.replace("/pulls/", "/pull/").replace("/commits/", "/commit/")


def collect(opts, cursor):
    from board import _run          # the one gh transport for the GitHub ingress
    since = cursor if cursor is not None else time.time() - 86400
    args = ["gh", "api", f"notifications?since={_iso(since)}&per_page={_LIMIT}"
            + ("&participating=true" if (opts or {}).get("participating", True) else "")]
    rc, out, _err = _run(args, timeout=60)
    if rc != 0:
        return None
    try:
        data = json.loads(out or "[]")
    except ValueError:
        return None
    if isinstance(data, list) and len(data) >= _LIMIT:
        from ui import trace
        trace("SWEEP", f"github: {_LIMIT}+ notifications since last sweep — only the newest {_LIMIT} read")
    items, newest = [], since
    for n in data if isinstance(data, list) else []:
        ts = _ts(n.get("updated_at"))
        if ts is None or ts <= since:
            continue
        subj, repo = n.get("subject") or {}, (n.get("repository") or {}).get("full_name", "")
        reason, title = n.get("reason", ""), subj.get("title", "")
        items.append({"ref": f"{n.get('id')}@{n.get('updated_at')}", "ts": ts,
                      "title": f"{repo}: {title}"[:150],
                      "text": f"[{reason}] {subj.get('type', '')} in {repo}: {title}"[:600],
                      "link": html_url(subj.get("url"), repo)})
        newest = max(newest, ts)
    return items, newest
