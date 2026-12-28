"""Check local Compose or native dashboards after loading the synthetic demo."""
import base64
import json
import os
import sys
import time
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, HTTPRedirectHandler, ProxyHandler, build_opener


class NoRedirect(HTTPRedirectHandler):
    """Keep local Grafana credentials on the configured instance."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


HTTP = build_opener(NoRedirect, ProxyHandler({}))


def local_url(name, port):
    url = os.getenv(name, f"http://127.0.0.1:{port}").rstrip("/")
    target = urlsplit(url)
    if target.scheme not in ("http", "https") or target.hostname not in ("127.0.0.1", "::1", "localhost"):
        raise ValueError(f"{name} must point to a local instance")
    return url


def fetch(url, auth=None):
    headers = {"Authorization": auth} if auth else {}
    with HTTP.open(Request(url, headers=headers), timeout=5) as response:
        return json.load(response)


def query(url, expr, auth=None):
    result = fetch(url + "/api/v1/query?" + urlencode({"query": expr}), auth)
    if result["status"] != "success":
        raise RuntimeError(f"query failed for {expr}")
    return result["data"]["result"]


def require(ok, detail):
    if not ok:
        raise RuntimeError(detail)


def check():
    prom = local_url("PROMETHEUS_URL", 9090)
    grafana = local_url("GRAFANA_URL", 3000)
    user = os.getenv("GF_SECURITY_ADMIN_USER", "admin")
    password = os.getenv("GF_SECURITY_ADMIN_PASSWORD", "admin")
    auth = "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()
    for metric in ('up{job="spec-eval"} == 1', 'sde_report_pairs{experiment="demo"} > 0'):
        require(query(prom, metric), "No samples yet for " + metric)
    groups = fetch(prom + "/api/v1/rules")["data"]["groups"]
    rules = [r for g in groups if g["name"] == "sde-observation" for r in g["rules"]]
    require(rules and all(r["health"] == "ok" for r in rules), "Rules not evaluated successfully yet")
    require(fetch(grafana + "/api/health")["database"] == "ok", "Grafana DB not ready")
    total = 0
    datasource = grafana + "/api/datasources/proxy/uid/sde-prom"
    sample = query(datasource, 'sde_report_pairs{experiment="demo"} > 0', auth)
    require(sample, "Demo not reachable through the Grafana datasource")
    case = sample[0]["metric"]
    for name in ("sde-report", "sde-live"):
        dashboard = fetch(grafana + "/api/dashboards/uid/" + name, auth)["dashboard"]
        require(dashboard["uid"] == name and dashboard["panels"], "Dashboard missing " + name)
        populated = 0
        for panel in dashboard["panels"]:
            for target in panel.get("targets", []):
                expr = target["expr"].replace("$__rate_interval", "1m").replace("${engine:regex}", ".+")
                for key in ("experiment", "workload", "qps", "source"):
                    expr = expr.replace("${" + key + ":raw}", "dataset" if key == "source" else case[key])
                require("$" not in expr, "Unresolved dashboard variable in " + expr)
                populated += bool(query(prom, expr))
                total += 1
        if name == "sde-report":
            require(populated >= 10, "Insufficient static report evidence")
    return f"Verified Prometheus scrape, alert rules, Grafana datasource, two dashboards and {total} PromQL targets."


if __name__ == "__main__":
    deadline = time.monotonic() + int(os.getenv("SDE_VERIFY_TIMEOUT", "90"))
    while True:
        try:
            print(check())
            break
        except (OSError, RuntimeError, KeyError, ValueError) as exc:
            if time.monotonic() >= deadline:
                sys.exit(f"Stack check failed: {exc}")
            print(f"Waiting for stack ({exc})", file=sys.stderr, flush=True)
            time.sleep(3)
