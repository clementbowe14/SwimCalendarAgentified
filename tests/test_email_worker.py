from unittest.mock import ANY, Mock, call

import httpx
import pytest
from sqlalchemy.exc import SQLAlchemyError

from app import db, notifications
from app.resend_email import ResendEmailProvider
from scripts import email_worker


@pytest.fixture(autouse=True)
def local_configuration(monkeypatch):
    monkeypatch.setenv("SWIM_ENV", "test")
    monkeypatch.setenv("SWIM_ENABLE_DEMO_AUTH", "false")
    monkeypatch.setenv("SWIM_ENABLE_DEMO_DATA", "false")
    monkeypatch.setenv("SWIM_RESEND_API_KEY", "re_synthetic_worker")
    monkeypatch.setenv("SWIM_EMAIL_FROM", "Dayweave <swim@example.com>")
    monkeypatch.setenv("SWIM_CLIENT_INVITE_ORIGIN", "https://schedule.example.com")
    monkeypatch.setenv("SWIM_DATABASE_URL", "postgresql+psycopg://127.0.0.1/email_worker_test")
    monkeypatch.setattr(httpx, "AsyncClient", Mock(side_effect=AssertionError("Transport opened")))


@pytest.fixture()
def worker_calls(monkeypatch):
    calls = Mock()
    monkeypatch.setattr(db, "_reject_deployed_demo_artifacts", calls.demo_guard)
    monkeypatch.setattr(notifications, "process_one", calls.process_one)
    monkeypatch.setattr(notifications, "restore_verified_unsent_email", calls.restore)
    monkeypatch.setattr(email_worker, "sleep", calls.sleep)
    return calls


def test_check_validates_configuration_only(monkeypatch, worker_calls, capsys):
    monkeypatch.setenv("SWIM_ENABLE_DEMO_AUTH", "true")
    monkeypatch.setenv("SWIM_ENABLE_DEMO_DATA", "true")
    assert email_worker.main(["--check"]) == 0
    assert worker_calls.mock_calls == []
    assert "configuration syntax is valid" in capsys.readouterr().out
    httpx.AsyncClient.assert_not_called()


@pytest.mark.parametrize(
    ("variable", "value"),
    [
        ("SWIM_RESEND_API_KEY", None),
        ("SWIM_RESEND_API_KEY", "re_synthetic_invalid\nkey"),
        ("SWIM_EMAIL_FROM", None),
        ("SWIM_EMAIL_FROM", "synthetic sender <private-example>"),
        ("SWIM_EMAIL_FROM", "Synthetic\r\n <swim@example.com>"),
        ("SWIM_CLIENT_INVITE_ORIGIN", "https://synthetic:secret@schedule.example.com"),
        ("SWIM_CLIENT_INVITE_ORIGIN", "http://schedule.example.com"),
        ("SWIM_CLIENT_INVITE_ORIGIN", "https://<client-origin>"),
        ("SWIM_CLIENT_INVITE_ORIGIN", "https://{CLIENT_ORIGIN}"),
        ("SWIM_CLIENT_INVITE_ORIGIN", "https://invalid_hostname.example.com"),
        ("SWIM_CLIENT_INVITE_ORIGIN", "https://192.0.2.256"),
        ("SWIM_CLIENT_INVITE_ORIGIN", "https://[v1.example.test]"),
        ("SWIM_CLIENT_INVITE_ORIGIN", "https://[::1]example.test"),
        ("SWIM_CLIENT_INVITE_ORIGIN", "https://xn--a.example.test"),
        ("SWIM_DATABASE_URL", None),
        ("SWIM_DATABASE_URL", " "),
        ("SWIM_DATABASE_URL", "postgresql+psycopg:/dayweave"),
        ("SWIM_DATABASE_URL", "postgresql+psycopg://127.0.0.1"),
        ("SWIM_DATABASE_URL", "postgresql+psycpog://127.0.0.1/dayweave"),
        ("SWIM_DATABASE_URL", "postgresql+psycopg://127.0.0.1:0/dayweave"),
        ("SWIM_DATABASE_URL", "postgresql+psycopg://127.0.0.1:70000/dayweave"),
        ("SWIM_DATABASE_URL", "postgresql+psycopg:///dayweave?host=local&port=70000"),
        ("SWIM_DATABASE_URL", "postgresql+psycopg:///dayweave?host=main:70000&host=fallback"),
        ("SWIM_DATABASE_URL", "postgresql+psycopg:///dayweave?host=main,fallback&port=5432,0"),
        ("SWIM_DATABASE_URL", "postgresql+psycopg:///dayweave?host=main:0"),
        ("SWIM_DATABASE_URL", "postgresql+psycopg:///dayweave?host=main:5432&host=fallback:0"),
        ("SWIM_DATABASE_URL", "sqlite:///example.db"),
        ("SWIM_ENV", None),
        ("SWIM_ENV", "unsupported-environment"),
    ],
)
def test_configuration_errors_are_redacted(monkeypatch, worker_calls, capsys, variable, value):
    if value is None:
        monkeypatch.delenv(variable)
    else:
        monkeypatch.setenv(variable, value)
    assert email_worker.main(["--check"]) == 1
    stderr = capsys.readouterr().err
    assert variable in stderr
    if value is not None and value.strip():
        assert value not in stderr
    assert worker_calls.mock_calls == []
    httpx.AsyncClient.assert_not_called()


@pytest.mark.parametrize("origin", [None, "http://127.0.0.1:3001"])
def test_check_requires_a_trusted_origin_for_deployments(monkeypatch, worker_calls, capsys, origin):
    monkeypatch.setenv("SWIM_ENV", "production")
    if origin is None:
        monkeypatch.delenv("SWIM_CLIENT_INVITE_ORIGIN")
    else:
        monkeypatch.setenv("SWIM_CLIENT_INVITE_ORIGIN", origin)
    assert email_worker.main(["--check"]) == 1
    assert "SWIM_CLIENT_INVITE_ORIGIN" in capsys.readouterr().err
    assert worker_calls.mock_calls == []


def test_check_accepts_numeric_origins_and_postgres_socket_parameters(monkeypatch, worker_calls):
    monkeypatch.setenv("SWIM_CLIENT_INVITE_ORIGIN", "http://[::1]:3001")
    monkeypatch.setenv("SWIM_DATABASE_URL", "postgresql+psycopg:///dayweave?host=/tmp&port=55432")
    assert email_worker.main(["--check"]) == 0
    monkeypatch.setenv("SWIM_CLIENT_INVITE_ORIGIN", "https://192.0.2.1")
    monkeypatch.setenv("SWIM_DATABASE_URL", "postgresql+psycopg:///dayweave?host=main:5432&host=fallback")
    assert email_worker.main(["--check"]) == 0
    monkeypatch.setenv("SWIM_CLIENT_INVITE_ORIGIN", "https://xn--bcher-kva.example")
    assert email_worker.main(["--check"]) == 0
    monkeypatch.setenv("SWIM_CLIENT_INVITE_ORIGIN", "https://qa--booking.xn--bcher-kva.example")
    assert email_worker.main(["--check"]) == 0
    monkeypatch.setenv("SWIM_DATABASE_URL", "postgresql+psycopg:///dayweave?host=main,fallback&port=5432,")
    assert email_worker.main(["--check"]) == 0
    assert worker_calls.mock_calls == []
    httpx.AsyncClient.assert_not_called()


@pytest.mark.parametrize("variable", ["SWIM_ENABLE_DEMO_AUTH", "SWIM_ENABLE_DEMO_DATA"])
def test_sending_refuses_demo_flags(monkeypatch, worker_calls, capsys, variable):
    monkeypatch.setenv(variable, " YeS ")
    assert email_worker.main(["--once"]) == 1
    assert variable in capsys.readouterr().err
    assert worker_calls.mock_calls == []


def test_sending_requires_an_explicit_database(monkeypatch, worker_calls, capsys):
    monkeypatch.delenv("SWIM_DATABASE_URL")
    assert email_worker.main(["--once"]) == 1
    assert "SWIM_DATABASE_URL" in capsys.readouterr().err
    assert worker_calls.mock_calls == []
    httpx.AsyncClient.assert_not_called()


def test_sending_refuses_an_unknown_environment(monkeypatch, worker_calls, capsys):
    monkeypatch.setenv("SWIM_ENV", "synthetic-environment")
    assert email_worker.main(["--once"]) == 1
    stderr = capsys.readouterr().err
    assert "SWIM_ENV" in stderr
    assert "synthetic-environment" not in stderr
    assert worker_calls.mock_calls == []


@pytest.mark.parametrize("environment", ["local", "staging", "production"])
def test_sending_refuses_persisted_demo_artifacts(monkeypatch, worker_calls, capsys, environment):
    monkeypatch.setenv("SWIM_ENV", environment)
    worker_calls.demo_guard.side_effect = RuntimeError("Synthetic raw database details")
    assert email_worker.main(["--once"]) == 1
    stderr = capsys.readouterr().err
    assert "SWIM_DATABASE_URL" in stderr
    assert "demo authentication and invite artifacts" in stderr
    assert "Synthetic raw database details" not in stderr
    assert worker_calls.mock_calls == [call.demo_guard()]


@pytest.mark.parametrize("processed", [True, False])
def test_once_checks_the_database_then_processes_email_only(worker_calls, processed):
    worker_calls.process_one.return_value = processed
    assert email_worker.main(["--once"]) == 0
    assert worker_calls.mock_calls == [call.demo_guard(), call.process_one(ANY, channel="email")]
    assert isinstance(worker_calls.process_one.call_args.args[0], ResendEmailProvider)


@pytest.mark.parametrize("queued", [False, True])
def test_restore_mode_only_queues_verified_legacy_email(worker_calls, queued, capsys):
    delivery_id = "cbd42474-de92-4518-8aca-9a408ab1034c"
    worker_calls.restore.return_value = queued
    exit_code = email_worker.main(["--restore-verified-unsent", delivery_id])
    result = capsys.readouterr()
    assert exit_code == (0 if queued else 1)
    assert result.out == ("Verified legacy email queued.\n" if queued else "")
    assert delivery_id not in result.err
    assert worker_calls.mock_calls == [call.demo_guard(), call.restore(delivery_id)]
    httpx.AsyncClient.assert_not_called()


def test_restore_mode_does_not_display_a_malformed_id(worker_calls, capsys):
    assert email_worker.main(["--restore-verified-unsent", "synthetic-recipient@example.com"]) == 1
    assert capsys.readouterr().err == "Enter a valid email delivery ID.\n"
    assert worker_calls.mock_calls == []
    httpx.AsyncClient.assert_not_called()


@pytest.mark.parametrize("extra", ["3149fbec-6f37-4cb4-8693-dfe08a762da3", "synthetic-recipient@example.com"])
def test_worker_argument_errors_hide_extra_values(worker_calls, capsys, extra):
    with pytest.raises(SystemExit) as error:
        email_worker.main(["--restore-verified-unsent", "cbd42474-de92-4518-8aca-9a408ab1034c", extra])
    assert error.value.code == 2
    stderr = capsys.readouterr().err
    assert "Invalid email worker arguments." in stderr
    assert extra not in stderr
    assert "cbd42474-de92-4518-8aca-9a408ab1034c" not in stderr
    assert worker_calls.mock_calls == []
    httpx.AsyncClient.assert_not_called()


def test_polling_checks_the_database_and_waits_between_attempts(worker_calls):
    worker_calls.process_one.side_effect = [True, False, KeyboardInterrupt]
    assert email_worker.main([]) == 130
    assert worker_calls.mock_calls == [
        call.demo_guard(),
        call.process_one(ANY, channel="email"),
        call.sleep(1),
        call.process_one(ANY, channel="email"),
        call.sleep(5),
        call.process_one(ANY, channel="email"),
    ]


def test_database_errors_are_redacted(worker_calls, capsys):
    worker_calls.demo_guard.side_effect = SQLAlchemyError("Synthetic raw database details")
    assert email_worker.main(["--once"]) == 1
    stderr = capsys.readouterr().err
    assert "SWIM_DATABASE_URL" in stderr
    assert "Synthetic raw database details" not in stderr
    assert worker_calls.mock_calls == [call.demo_guard()]
