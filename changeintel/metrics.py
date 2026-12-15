"""Prometheus metrics for the engine (`GET /metrics`), written in the text exposition format by hand so the
engine needs no extra dependency.

- ci_http_requests_total{method,route,status}        API requests (route is the template, e.g. /runs/{rid})
- ci_http_request_duration_seconds{method,route}     API latency histogram
- ci_runs{state}                                     runs per state, read from the store at scrape time
- ci_index_age_seconds                               how old the latest code index is
- ci_llm_gateway_enabled                             1 when runs go through LiteLLM
"""
from __future__ import annotations

import threading
import time

BUCKETS = (0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30)
STATES = ("analyzing", "awaiting_approval", "approved", "implementing", "ready_for_pr", "needs_review", "publishing",
          "pr_created", "paused_limit", "rejected", "failed")


def _esc(v: str) -> str:
    return str(v).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _labels(**kw) -> str:
    return "{" + ",".join(f'{k}="{_esc(v)}"' for k, v in kw.items()) + "}" if kw else ""


class HttpMetrics:
    def __init__(self):
        self._lock = threading.Lock()
        self.requests: dict[tuple[str, str, str], int] = {}
        self.hist: dict[tuple[str, str], list] = {}        # (method, route) -> [bucket counts..., sum, count]

    def observe(self, method: str, route: str, status: int, seconds: float) -> None:
        with self._lock:
            k = (method, route, str(status))
            self.requests[k] = self.requests.get(k, 0) + 1
            h = self.hist.setdefault((method, route), [0] * len(BUCKETS) + [0.0, 0])
            for i, b in enumerate(BUCKETS):
                if seconds <= b:
                    h[i] += 1
            h[-2] += seconds
            h[-1] += 1

    def lines(self) -> list[str]:
        out = ["# HELP ci_http_requests_total Engine API requests.", "# TYPE ci_http_requests_total counter"]
        with self._lock:
            for (m, r, s), n in sorted(self.requests.items()):
                out.append(f"ci_http_requests_total{_labels(method=m, route=r, status=s)} {n}")
            out += ["# HELP ci_http_request_duration_seconds Engine API latency.",
                    "# TYPE ci_http_request_duration_seconds histogram"]
            for (m, r), h in sorted(self.hist.items()):
                for i, b in enumerate(BUCKETS):
                    out.append(f"ci_http_request_duration_seconds_bucket{_labels(method=m, route=r, le=b)} {h[i]}")
                out.append(f"ci_http_request_duration_seconds_bucket{_labels(method=m, route=r, le='+Inf')} {h[-1]}")
                out.append(f"ci_http_request_duration_seconds_sum{_labels(method=m, route=r)} {round(h[-2], 6)}")
                out.append(f"ci_http_request_duration_seconds_count{_labels(method=m, route=r)} {h[-1]}")
        return out


def render(http: HttpMetrics, store, repo_slug: str | None, gateway_enabled: bool) -> str:
    counts = {s: 0 for s in STATES}
    for row in store.conn().execute("SELECT state, COUNT(*) AS n FROM runs GROUP BY state"):
        counts[row["state"]] = row["n"]
    out = ["# HELP ci_runs Ticket runs per state.", "# TYPE ci_runs gauge"]
    out += [f"ci_runs{_labels(state=s)} {n}" for s, n in sorted(counts.items())]
    snap = store.latest_snapshot(repo_slug) if repo_slug else None
    created = snap.get("created_at") if snap else None
    if created:
        out += ["# HELP ci_index_age_seconds Age of the latest code index.", "# TYPE ci_index_age_seconds gauge",
                f"ci_index_age_seconds {round(time.time() - float(created), 1)}"]
    out += ["# HELP ci_llm_gateway_enabled 1 when model calls go through LiteLLM.", "# TYPE ci_llm_gateway_enabled gauge",
            f"ci_llm_gateway_enabled {1 if gateway_enabled else 0}"]
    out += http.lines()
    return "\n".join(out) + "\n"
