"""Keep dashboard sources, PromQL contracts, provisioning, and alert fixtures in sync."""
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy"
GRAFANA = DEPLOY / "grafana"
PROM = DEPLOY / "prometheus"
BUILDER = runpy.run_path(str(DEPLOY / "build_dashboards.py"))
PROMTOOL = os.getenv("PROMTOOL") or shutil.which("promtool")


def read_yaml(path):
    return yaml.safe_load(path.read_text(encoding="utf8"))


def targets(board):
    for panel in board["panels"]:
        for target in panel.get("targets", []):
            yield target


def test_configs_and_provisioning():
    services = read_yaml(ROOT / "docker-compose.yml")["services"]
    for service in services.values():
        assert all(port.startswith("127.0.0.1:") for port in service["ports"])
        assert not service.get("privileged")
    assert "9108" in services["collector"]["command"]
    assert "--engines" in read_yaml(DEPLOY / "compose.engines.yml")["services"]["collector"]["command"]
    assert "profile-exporter" in read_yaml(DEPLOY / "compose.profile.yml")["services"]
    cfg = read_yaml(PROM / "prometheus.yml")
    assert cfg["scrape_configs"][0]["static_configs"][0]["targets"] == ["collector:9108"]
    assert all((PROM / f).is_file() for f in cfg["rule_files"])
    rule = read_yaml(PROM / "rules.yml")["groups"][0]["rules"]
    assert any(r.get("alert") == "SDECollectorUnavailable" for r in rule)
    assert all('source="online"' in r["expr"] for r in rule if r.get("record"))
    ds = read_yaml(GRAFANA / "provisioning/datasources/sde.yml")["datasources"][0]
    assert ds["url"] == "http://prometheus:9090" and ds["uid"] == BUILDER["DS"]["uid"]
    path = read_yaml(GRAFANA / "provisioning/dashboards/sde.yml")["providers"][0]["options"]["path"]
    assert any(f":{path}:ro" in mount for mount in services["grafana"]["volumes"])


@pytest.mark.parametrize("name", ["report", "live"])
def test_dashboard_contract(name):
    board = json.loads((GRAFANA / "dashboards" / (name + ".json")).read_text(encoding="utf8"))
    assert board == BUILDER[name](), "rebuild with python3 deploy/build_dashboards.py"
    assert board["uid"] == "sde-" + name
    used = set()
    for panel in board["panels"]:
        pos = panel["gridPos"]
        assert 0 <= pos["x"] < pos["x"] + pos["w"] <= 24 and pos["h"] > 0
        for x in range(pos["x"], pos["x"] + pos["w"]):
            for y in range(pos["y"], pos["y"] + pos["h"]):
                assert (x, y) not in used
                used.add((x, y))
    for q in targets(board):
        assert q["datasource"] == BUILDER["DS"]
        if name == "report":
            assert q["instant"] and "rate(" not in q["expr"]
            assert "sde_report_" in q["expr"] or "sde_offline_" in q["expr"]
        elif "sde_engine_" in q["expr"]:
            assert "engine:regex" in q["expr"] and "source:raw" not in q["expr"]
        elif "sde_profile_" not in q["expr"] and "node_textfile_" not in q["expr"]:
            assert all(f"{key}:raw" in q["expr"] for key in ("source", "experiment", "workload"))
            assert "rate(" in q["expr"]


@pytest.mark.skipif(not PROMTOOL, reason="set PROMTOOL to run the Prometheus parser and alert tests")
def test_promtool(tmp_path):
    for command in (["check", "config", "prometheus.yml"], ["test", "rules", "rules.test.yml"]):
        subprocess.run([PROMTOOL, *command], cwd=PROM, check=True)
    rules = []
    for name in ("report", "live"):
        for q in targets(BUILDER[name]()):
            expr = q["expr"].replace("$__rate_interval", "1m").replace("${engine:regex}", ".+")
            for var in ("source", "experiment", "workload", "qps"):
                expr = expr.replace("${" + var + ":raw}", "sample")
            assert "$" not in expr
            rules.append({"record": f"test_panel_{len(rules)}", "expr": expr})
    path = tmp_path / "dashboard-rules.yml"
    path.write_text(yaml.safe_dump({"groups": [{"name": "dashboards", "rules": rules}]}), encoding="utf8")
    subprocess.run([PROMTOOL, "check", "rules", str(path)], check=True)
