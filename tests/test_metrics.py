import json
import os
import subprocess
from functools import lru_cache

import pytest
import requests
import yaml

RELEASE_NAME = os.getenv("HELM_RELEASE", "jupyterhub")
METRICS_URL = os.environ.get("METRICS_URL", "http://local.jovyan.org:30050")


@lru_cache
def get_values():
    values_yaml = subprocess.check_output(
        [
            "helm",
            "get",
            "values",
            RELEASE_NAME,
        ]
    )
    return yaml.safe_load(values_yaml)


@pytest.fixture(scope="session")
def metrics_port():
    values = get_values()
    return (
        values.get("hub", {})
        .get("config", {})
        .get("JupyterHub", {})
        .get("metrics_port", None)
    )


def kubectl_json(*args):
    json_output = subprocess.check_output(["kubectl", "--output=json", *args])
    return json.loads(json_output)


def test_metrics_resources(metrics_port, api_request):
    try:
        metrics_service = kubectl_json("get", "service", "hub-metrics")
    except subprocess.CalledProcessError:
        metrics_service = None
    try:
        metrics_netpol = kubectl_json("get", "netpol", "hub-metrics")
    except subprocess.CalledProcessError:
        metrics_netpol = None
    hub_service = kubectl_json("get", "service", "hub")
    hub_deployment = kubectl_json("get", "deployment", "hub")
    hub_port_list = hub_deployment["spec"]["template"]["spec"]["containers"][0]["ports"]
    hub_ports = {port["name"]: port for port in hub_port_list}
    if not metrics_port:
        assert metrics_service is None
        assert metrics_netpol is None
        # verify regular metrics endpoint
        r = api_request.get("/metrics")
        assert r.status_code == 200
        # verify prometheus annotations on hub
        annotations = hub_service["metadata"]["annotations"]
        assert annotations.get("prometheus.io/path") == "/hub/metrics"
        assert annotations.get("prometheus.io/scrape") == "true"
        assert annotations.get("prometheus.io/port") == "8081"
        # verify hub_deployment
        assert "metrics" not in hub_ports
    else:
        assert metrics_service is not None
        assert metrics_netpol is not None
        # verify regular metrics endpoint is disabled
        r = api_request.get("/metrics")
        assert r.status_code == 404
        # verify prometheus annotations on metrics service
        annotations = metrics_service["metadata"]["annotations"]
        assert annotations.get("prometheus.io/path") == "/metrics"
        assert annotations.get("prometheus.io/scrape") == "true"
        assert annotations.get("prometheus.io/port") == str(metrics_port)
        # verify prometheus annotations not on metrics service
        hub_annotations = hub_service["metadata"]["annotations"]
        assert "prometheus.io/path" not in hub_annotations
        assert "prometheus.io/scrape" not in hub_annotations
        assert "prometheus.io/port" not in hub_annotations

        # verify hub deployment
        assert "metrics" in hub_ports
        assert hub_ports["metrics"]["containerPort"] == metrics_port

        # verify service selector
        assert metrics_service["spec"]["selector"]["app"] == "jupyterhub"
        assert metrics_service["spec"]["selector"]["component"] == "hub"

        # verify netpol selectors
        ingress = metrics_netpol["spec"]["ingress"]
        assert len(ingress) == 1
        rule = ingress[0]
        assert rule["from"] == [
            {
                "podSelector": {
                    "matchLabels": {"hub.jupyter.org/network-access-metrics": "true"}
                }
            }
        ]
        assert rule["ports"] == [{"port": "metrics", "protocol": "TCP"}]
        # verify netpol selector
        assert (
            metrics_netpol["spec"]["podSelector"]["matchLabels"]["app"] == "jupyterhub"
        )
        assert (
            metrics_netpol["spec"]["podSelector"]["matchLabels"]["component"] == "hub"
        )

        # make sure it works
        r = requests.get(METRICS_URL + "/metrics")
        assert r.status_code == 200
