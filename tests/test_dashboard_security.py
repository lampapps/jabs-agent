"""The API key travels in a header: https only (loopback excepted), no redirects, never in a log line."""

import http.server
import logging
import threading

import pytest

from app import dashboard
from app.config import Config
from app.dashboard import Client

KEY = "super-secret-agent-key-123"


class Handler(http.server.BaseHTTPRequestHandler):
    seen: list = []
    status = 200
    location = ""

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        self.seen.append((self.path, self.headers.get("X-API-Key")))
        self.send_response(self.status)
        if self.location:
            self.send_header("Location", self.location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass


class Server:
    def __init__(self, status=200, location=""):
        handler = type("H", (Handler,), {"seen": [], "status": status, "location": location})
        self.http = http.server.HTTPServer(("127.0.0.1", 0), handler)
        self.seen = handler.seen
        self.url = f"http://127.0.0.1:{self.http.server_address[1]}"
        self.thread = threading.Thread(target=self.http.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.http.shutdown()
        self.http.server_close()
        self.thread.join(timeout=5)


@pytest.fixture
def servers():
    made = []

    def make(**kwargs):
        made.append(Server(**kwargs))
        return made[-1]
    yield make
    for server in made:
        server.close()


def env(monkeypatch, url):
    monkeypatch.setenv("JABS_DASHBOARD_URL", url)
    monkeypatch.setenv("JABS_AGENT_KEY", KEY)


class TestUrlRules:
    @pytest.mark.parametrize("url", ["https://dash.lan:5002", "https://192.168.1.5", "http://127.0.0.1:5002",
                                     "http://localhost:5002", "http://[::1]:5002", "http://127.9.9.9",
                                     "http://dash.localhost"])
    def test_safe_urls(self, url):
        assert dashboard.url_problem(url) is None

    @pytest.mark.parametrize("url", ["http://dash.lan:5002", "http://192.168.1.5:5002", "http://10.0.0.2",
                                     "http://localhost.evil.example"])
    def test_plain_http_to_another_machine_is_refused(self, url):
        assert "plain http://" in dashboard.url_problem(url)

    def test_the_config_can_allow_it(self):
        assert dashboard.url_problem("http://dash.lan:5002", allow_insecure=True) is None

    @pytest.mark.parametrize("url", ["ftp://dash", "dash.lan:5002", "https://", "file:///etc/passwd", ""])
    def test_other_schemes_and_malformed_urls_are_never_allowed(self, url):
        assert "must be an http(s) URL" in dashboard.url_problem(url, allow_insecure=True)

    def test_is_loopback(self):
        assert dashboard.is_loopback("localhost") and dashboard.is_loopback("127.0.0.1") and dashboard.is_loopback("::1")
        assert not dashboard.is_loopback("192.168.0.1") and not dashboard.is_loopback("example.com")


class TestFromEnv:
    def test_plain_http_to_another_host_disables_the_dashboard_and_sends_nothing(self, monkeypatch, caplog):
        env(monkeypatch, "http://dash.lan:5002")
        monkeypatch.setattr(dashboard.requests, "post", lambda *a, **k: pytest.fail("the key must not be sent"))
        with caplog.at_level(logging.DEBUG):
            client = Client.from_env(Config())
        assert not client.enabled and client.problem and client.url == ""
        assert "allow_insecure_dashboard" in client.describe() and client.describe().startswith("standalone")
        assert client.send_heartbeat() is False
        assert client.send_event("heartbeat", "x", job_id="J", target_id="J", run_id="r") is False
        assert "dashboard disabled" in caplog.text

    def test_https_is_enabled(self, monkeypatch):
        env(monkeypatch, "https://dash.lan:5002/")
        client = Client.from_env(Config())
        assert client.enabled and client.problem is None

    def test_loopback_http_is_enabled(self, monkeypatch):
        env(monkeypatch, "http://127.0.0.1:5002")
        assert Client.from_env(Config()).enabled

    def test_allow_insecure_dashboard_enables_plain_http(self, monkeypatch):
        env(monkeypatch, "http://dash.lan:5002")
        client = Client.from_env(Config(allow_insecure_dashboard=True))
        assert client.enabled and client.url == "http://dash.lan:5002"

    def test_a_nonsense_url_is_refused_even_when_insecure_is_allowed(self, monkeypatch):
        env(monkeypatch, "ftp://dash.lan")
        assert not Client.from_env(Config(allow_insecure_dashboard=True)).enabled


class TestRedirects:
    def test_a_redirect_is_not_followed_and_the_key_goes_only_to_the_configured_host(self, servers, caplog):
        elsewhere = servers()
        dash = servers(status=302, location=f"{elsewhere.url}/steal")
        client = Client(dash.url, KEY, "h")
        with caplog.at_level(logging.DEBUG):
            assert client.send_heartbeat() is False
            assert client.send_jobs([]) is False
        assert dash.seen == [("/api/v2/heartbeat", KEY), ("/api/v2/jobs", KEY)]
        assert elsewhere.seen == []
        assert "redirect" in caplog.text

    @pytest.mark.parametrize("status", [301, 303, 307, 308])
    def test_every_redirect_status_is_refused(self, servers, status):
        elsewhere = servers()
        dash = servers(status=status, location=elsewhere.url)
        assert Client(dash.url, KEY, "h").send_heartbeat() is False
        assert elsewhere.seen == []

    def test_a_normal_answer_still_works(self, servers):
        dash = servers(status=200)
        assert Client(dash.url, KEY, "h").send_heartbeat() is True
        assert dash.seen == [("/api/v2/heartbeat", KEY)]

    def test_post_is_called_without_redirects(self, monkeypatch):
        seen = {}

        def post(url, **kwargs):
            seen.update(kwargs)
            return type("R", (), {"status_code": 200, "text": ""})()
        monkeypatch.setattr(dashboard.requests, "post", post)
        Client("https://dash", KEY, "h").send_heartbeat()
        assert seen["allow_redirects"] is False and seen["timeout"] == dashboard.settings.DASHBOARD_TIMEOUT_S


class TestKeyNeverLogged:
    def test_no_log_line_or_description_contains_the_key(self, servers, monkeypatch, caplog):
        refused = servers(status=403)
        redirecting = servers(status=302, location="http://127.0.0.1:1/x")
        broken = servers(status=500)
        closed = servers()
        closed.close()  # connection refused
        with caplog.at_level(logging.DEBUG):
            for server in (refused, redirecting, broken, closed):
                client = Client(server.url, KEY, "h")
                client.send_heartbeat()
                client.send_event("error", "boom", job_id="J", target_id="J", run_id="r", error_message="x")
                client.send_jobs([])
                client.post_storage([{"name": "n"}])
                client.send_target_purged("J", "J", ["a"])
                assert KEY not in client.describe()
            env(monkeypatch, "http://dash.lan:5002")
            disabled = Client.from_env(Config())
            assert KEY not in disabled.describe()
        assert caplog.records  # the failures were logged...
        assert KEY not in caplog.text  # ...without the key
        assert all(KEY not in str(vars(record)) for record in caplog.records)
