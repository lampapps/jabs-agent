import logging
import smtplib

import pytest

from app import mailer, settings
from app.config import EmailConfig


class FakeSMTP:
    instances: list = []

    def __init__(self, server, port, timeout=None, context=None):
        self.kind = type(self).__name__
        self.logged_in, self.sent, self.tls = None, [], False
        FakeSMTP.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def starttls(self, context=None):
        self.tls = True

    def login(self, user, password):
        self.logged_in = (user, password)

    def send_message(self, message):
        self.sent.append(message)


class FakeSMTPSSL(FakeSMTP):
    pass


@pytest.fixture(autouse=True)
def fake_smtp(monkeypatch):
    FakeSMTP.instances.clear()
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSMTPSSL)


def email(**overrides) -> EmailConfig:
    return EmailConfig(smtp_server="smtp.example.com", to_addrs=["a@example.com"], **overrides)


def login_env(monkeypatch):
    monkeypatch.setenv("JABS_SMTP_USERNAME", "me@example.com")
    monkeypatch.setenv("JABS_SMTP_PASSWORD", "secret")


def test_the_login_comes_from_the_username_and_password_variables(monkeypatch):
    login_env(monkeypatch)
    assert mailer.send(email(), "Subject", "Body") is True
    server = FakeSMTP.instances[0]
    assert server.logged_in == ("me@example.com", "secret") and server.sent[0]["From"] == "me@example.com"
    assert server.tls  # STARTTLS before the login


def test_implicit_tls_on_port_465(monkeypatch):
    login_env(monkeypatch)
    assert mailer.send(email(smtp_port=465, use_tls=False), "S", "B") is True
    server = FakeSMTP.instances[0]
    assert server.kind == "FakeSMTPSSL" and server.logged_in == ("me@example.com", "secret")


def test_login_is_refused_without_tls(monkeypatch, caplog):
    login_env(monkeypatch)
    with caplog.at_level(logging.ERROR):
        assert mailer.send(email(use_tls=False), "S", "B") is False
    assert FakeSMTP.instances == []  # not even connected
    assert "without TLS" in caplog.text and "secret" not in caplog.text


def test_no_login_means_plain_send_is_allowed_without_tls(monkeypatch):
    monkeypatch.setenv("JABS_SMTP_USERNAME", "me@example.com")  # a username alone is not a login
    assert mailer.send(email(use_tls=False, from_addr="x@example.com"), "S", "B") is True
    server = FakeSMTP.instances[0]
    assert server.logged_in is None and not server.tls


def test_the_older_short_names_are_ignored(monkeypatch):
    monkeypatch.setenv("JABS_SMTP_USER", "old")
    monkeypatch.setenv("JABS_SMTP_PASS", "oldpw")
    assert settings.smtp_login() == ("", "")


def test_no_login_variables_mean_no_login(monkeypatch):
    assert settings.smtp_login() == ("", "")
    assert mailer.send(email(), "S", "B") is False  # and then no sender address either
