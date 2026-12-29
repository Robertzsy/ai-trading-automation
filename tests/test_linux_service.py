import logging

import pytest
import yaml

from engine import linux_service, main


@pytest.fixture
def service_env(monkeypatch, tmp_path):
    state = tmp_path / "state"
    credentials = tmp_path / "credentials"
    credentials.mkdir()
    monkeypatch.setenv("STATE_DIRECTORY", str(state))
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(credentials))
    monkeypatch.setenv("INVESTMENT_API_PORT", "18790")
    monkeypatch.setenv("ATA_WEB_PORT", "14567")
    return state, credentials


def test_service_uses_systemd_credentials_and_keeps_api_on_loopback(service_env, monkeypatch):
    state, credentials = service_env
    (credentials / "ata_ATA_ACCESS_TOKEN").write_text("fixture-engine-token\n", encoding="utf-8")
    (credentials / "ata_DEEPSEEK_API_KEY").write_text("fixture-model-key\n", encoding="utf-8")
    monkeypatch.setenv("NOTIFY_WEBHOOK_URL", "inherited-value")
    monkeypatch.setenv("INVESTMENT_API_HOST", "0.0.0.0")
    monkeypatch.setenv("INVESTMENT_ENGINE_URL", "https://ignored.example")
    monkeypatch.setenv("DSH_HOME", str(state.parent / "other-home"))

    env = linux_service.service_environment()

    assert env["ATA_SERVER_MODE"] == "1"
    assert env["ATA_ACCESS_TOKEN"] == "fixture-engine-token"
    assert env["DEEPSEEK_API_KEY"] == "fixture-model-key"
    assert env["NOTIFY_WEBHOOK_URL"] == ""
    assert env["DSH_HOME"] == env["AI_TRADING_AUTOMATION_DATA_DIR"] == str(state)
    assert env["INVESTMENT_API_HOST"] == "127.0.0.1"
    assert env["INVESTMENT_ENGINE_URL"] == "http://127.0.0.1:18790"
    assert env["DSH_PERMISSION_MODE"] == "read-only"


def test_missing_systemd_token_fails_closed(service_env, monkeypatch):
    monkeypatch.setenv("ATA_ACCESS_TOKEN", "inherited-value")
    with pytest.raises(ValueError, match="ATA_ACCESS_TOKEN"):
        linux_service.service_environment()


def test_private_web_hostname_does_not_change_loopback_listener():
    command = linux_service._web_command({
        "ATA_WEB_PORT": "14567",
        "ATA_WEB_TRUSTED_HOST": "Ata-Research.tail123.ts.net",
    })
    assert command[command.index("--host") + 1] == "127.0.0.1"
    assert command[command.index("--port") + 1] == "14567"
    assert command[command.index("--trusted-host") + 1] == "ata-research.tail123.ts.net"
    assert "--trusted-host" not in linux_service._web_command({"ATA_WEB_PORT": "14567"})


@pytest.mark.parametrize("value", ["*.ts.net", "https://test.ts.net", "test.ts.net:443", "-test.ts.net"])
def test_private_web_requires_one_exact_hostname(value):
    with pytest.raises(ValueError, match="ATA_WEB_TRUSTED_HOST"):
        linux_service._web_command({"ATA_WEB_PORT": "14567", "ATA_WEB_TRUSTED_HOST": value})


def test_server_seeds_disabled_rounds_without_overwriting_config(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_TRADING_AUTOMATION_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ATA_SERVER_MODE", "1")
    log = logging.getLogger(__name__)

    main._ensure_data_layout(log)

    path = tmp_path / "config" / "config.yaml"
    seeded = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert seeded["schedule"]["auto_rounds_enabled"] is False
    assert seeded["autonomous"]["operation_mode"] == "manual"
    settings = "schedule:\n  auto_rounds_enabled: true\n"
    path.write_text(settings, encoding="utf-8")
    main._ensure_data_layout(log)
    assert path.read_text(encoding="utf-8") == settings
