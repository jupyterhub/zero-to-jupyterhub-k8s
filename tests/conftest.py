"""conftest.py has a special meaning to pytest

ref: https://docs.pytest.org/en/latest/writing_plugins.html#conftest-py-plugins
"""

import os
import textwrap
import uuid
from functools import partialmethod

import pytest
import requests
import yaml
from requests.adapters import HTTPAdapter
from urllib3.util import Retry


def pytest_configure(config):
    """
    A pytest hook, see:
    https://docs.pytest.org/en/2.7.3/plugins.html#_pytest.hookspec.pytest_configure
    """
    # Ignore InsecureRequestWarning associated with https:// web requests
    config.addinivalue_line("filterwarnings", "ignore:Unverified HTTPS request")
    # register our custom markers
    config.addinivalue_line(
        "markers", "netpol: mark test that require network policy enforcement"
    )


@pytest.fixture(scope="module")
def admin_api_token():
    base_dir = os.path.dirname(os.path.dirname(__file__))
    with open(os.path.join(base_dir, "dev-config.yaml")) as f:
        y = yaml.safe_load(f)
    token = y["hub"]["services"]["test"]["apiToken"]
    return token


@pytest.fixture(scope="module")
def scoped_api_token():
    """This token is granted a limited scope"""
    base_dir = os.path.dirname(os.path.dirname(__file__))
    with open(os.path.join(base_dir, "dev-config.yaml")) as f:
        y = yaml.safe_load(f)
    token = y["hub"]["services"]["test-with-scoped-access"]["apiToken"]
    return token


@pytest.fixture(scope="module")
def request_data(admin_api_token):
    hub_url = os.environ.get("HUB_URL", "https://local.jovyan.org:30443")
    return {
        "token": admin_api_token,
        "hub_url": f'{hub_url.rstrip("/")}/hub/api',
        "headers": {"Authorization": f"token {admin_api_token}"},
        "test_timeout": 60,
        "request_timeout": 25,
    }


@pytest.fixture(scope="module")
def pebble_acme_ca_cert():
    """
    Acquires Pebble's ephemeral root certificate that when trusted implies trust
    to the ACME client's certificates. We can use the response of this function
    when we make web requests with the requests library.

        requests.get(..., verify=<True|False|path_to_certificate>)

    If HUB_URL is http:// return False since no certificate is required
    """
    if os.getenv("HUB_URL", "").startswith("http://"):
        return False

    # 'localhost' may resolve to an ipv6 address which may not be supported on older K3S
    # 127.0.0.1 is more reliable
    response = requests.get("https://127.0.0.1:32444/roots/0", verify=False, timeout=10)
    if not response.ok:
        return True

    base_dir = os.path.dirname(os.path.dirname(__file__))
    cert_path = os.path.join(base_dir, "ci/ephemeral-pebble-acme-ca.crt")
    with open(cert_path, "w+") as f:
        f.write(response.text)
    return cert_path


class JupyterRequest:
    def __init__(self, request_data, pebble_acme_ca_cert):
        self.request_data = request_data
        self.pebble_acme_ca_cert = pebble_acme_ca_cert
        self.session = requests.Session()
        # retry ConnectionRefused to give the Hub a chance to respond
        # backoff is [0.1, 0.2, 0.4, 0.8, 1.6, 3.2, 5, 5]
        # total timeout is 6.3 + 5 * (total - 6) = 6.3 + 20 = 26.3
        retries = Retry(
            total=10,
            backoff_factor=0.1,
            backoff_max=5,
            allowed_methods={"GET", "POST", "PUT", "DELETE", "HEAD"},
        )
        self.session.mount(request_data["hub_url"], HTTPAdapter(max_retries=retries))

    def _setup_kwargs(self, kwargs):
        kwargs["headers"] = kwargs.get("headers", self.request_data["headers"])
        kwargs["timeout"] = kwargs.get("timeout", self.request_data["request_timeout"])

    def request(self, method, api, **kwargs):
        self._setup_kwargs(kwargs)
        return self.session.request(
            method,
            self.request_data["hub_url"] + api,
            verify=self.pebble_acme_ca_cert,
            **kwargs,
        )

    get = partialmethod(request, "GET")
    post = partialmethod(request, "POST")
    put = partialmethod(request, "PUT")


@pytest.fixture(scope="function")
def api_request(request_data, pebble_acme_ca_cert):
    return JupyterRequest(request_data, pebble_acme_ca_cert)


@pytest.fixture(scope="function")
def jupyter_user(api_request):
    """
    A temporary unique JupyterHub user
    """
    username = "testuser-" + str(uuid.uuid4())
    r = api_request.post("/users/" + username)
    assert r.status_code == 201
    yield username
    r = api_request.delete("/users/" + username)
    assert r.status_code == 204


@pytest.fixture(scope="module")
def extra_files_test_command():
    return textwrap.dedent("""
        ls -l /tmp/binaryData.txt | grep -- -rw-rw-rw- || exit 1
        ls -l /tmp/dir1/binaryData.txt | grep -- -rw-rw-rw- || exit 2
        ls -l /tmp/stringData.txt | grep -- -rw-rw-rw- || exit 3
        ls -l /tmp/dir1/stringData.txt | grep -- -rw-rw-rw- || exit 4
        ls -l /etc/test/data.yaml | grep -- -r--r--r-- || exit 5
        ls -l /etc/test/data.yml | grep -- -r--r--r-- || exit 6
        ls -l /etc/test/data.json | grep -- -r--r--r-- || exit 7
        ls -l /etc/test/data.toml | grep -- -r--r--r-- || exit 8
        cat /tmp/binaryData.txt | grep -- "hello world" || exit 9
        cat /tmp/stringData.txt | grep -- "hello world" || exit 10
        """).strip()
