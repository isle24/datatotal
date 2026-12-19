import json
import secrets
from unittest.mock import Mock, patch

import pytest
from fastapi.testclient import TestClient

from server import main
from server.services import ai


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(main, "DASHBOARD_PASSWORD", "")
    main.login_failures.clear()
    yield TestClient(main.app, base_url="https://nas.test")
    main.login_failures.clear()


def test_all_browser_writes_check_origin_and_nonbrowser_clients_still_work(client):
    for headers in ({"Origin": "https://other.test"}, {"Origin": "null"},
                    {"Origin": "http://nas.test"}, {"Origin": "https://nas.test:8443"},
                    {"Sec-Fetch-Site": "cross-site"}):
        assert client.post("/api/auth/logout", headers=headers).status_code == 403
    with patch.object(main.collector, "clear_ai_history", return_value={"ok": True}) as clear:
        assert client.delete("/api/ai/history", headers={"Origin": "https://other.test"}).status_code == 403
        clear.assert_not_called()
        assert client.delete("/api/ai/history", headers={"Origin": "https://nas.test:443"}).status_code == 200
        assert client.delete("/api/ai/history").status_code == 200


def test_login_unicode_session_cache_and_lockout(client, monkeypatch):
    secret = "流量-" + secrets.token_hex()
    monkeypatch.setattr(main, "DASHBOARD_PASSWORD", secret)
    page = client.get("/login")
    assert "no-store" in page.headers["cache-control"]
    assert "frame-ancestors 'self'" in page.headers["content-security-policy"]
    assert "nonce-" in page.headers["content-security-policy"]
    assert page.headers["x-content-type-options"] == "nosniff"
    assert client.get("/api/health").status_code == 401
    response = client.post("/api/auth/login", json={"password": secret})
    assert response.status_code == 200
    cookie = response.headers["set-cookie"].lower()
    assert "httponly" in cookie and "secure" in cookie and "samesite=lax" in cookie
    assert client.get("/api/auth/status").json()["authenticated"]
    assert client.get("/api/auth/status").headers["cache-control"] == "no-store"
    assert client.post("/api/auth/logout").status_code == 200
    assert not client.get("/api/auth/status").json()["authenticated"]
    monkeypatch.setattr(main, "LOGIN_MAX_ATTEMPTS", 1)
    assert client.post("/api/auth/login", json={"password": ""}).status_code == 401
    limited = client.post("/api/auth/login", json={"password": ""})
    assert limited.status_code == 429
    assert 0 < int(limited.headers["retry-after"]) <= main.LOGIN_LOCK_SECONDS


def test_http_lan_cookie_and_private_validation_errors(client, monkeypatch):
    secret = secrets.token_urlsafe()
    monkeypatch.setattr(main, "DASHBOARD_PASSWORD", secret)
    lan = TestClient(main.app, base_url="http://nas.test")
    response = lan.post("/api/auth/login", json={"password": secret})
    assert "secure" not in response.headers["set-cookie"].lower()
    assert lan.get("/api/auth/status").json()["authenticated"]
    invalid = lan.post("/api/settings/ai", json={"apiKey": secret * 32})
    assert invalid.status_code == 422 and secret not in invalid.text
    assert invalid.json()["detail"][0]["loc"][-1] == "apiKey"


def test_notification_secrets_are_write_only_and_conflicting_edits_are_rejected():
    collector = main.TrafficCollector()
    collector.db = Mock()
    collector.db.get_labels.return_value = {}
    key, address = secrets.token_hex(), "https://notify.test/" + secrets.token_hex()
    collector.notification_channels = [main.sanitize_notification_channel(
        main.NotificationChannel(id="test", name="Alerts", type="iyuu", url=address, token=key))]
    value = collector.get_settings()
    assert key not in json.dumps(value, default=str)
    assert address not in json.dumps(value, default=str)
    assert value["notify"]["webhookEnabled"] and not value["notify"]["webhookUrl"]
    public = value["monitor"]["channels"][0]
    assert public["urlConfigured"] and public["tokenConfigured"]
    assert public["urlHost"] == "notify.test"
    public["name"] = "Updated"
    payload = main.NotificationChannelsPayload(channels=[public], expectedRevision=value["monitor"]["channelsRevision"])
    result = collector.update_notification_channels(payload)
    assert collector.notification_channels[0]["token"] == key
    assert collector.notification_channels[0]["url"] == address
    assert key not in json.dumps(result, default=str)
    with pytest.raises(main.HTTPException) as exc:
        collector.update_notification_channels(payload)
    assert exc.value.status_code == 409
    collector.update_notification_channels(main.NotificationChannelsPayload(
        channels=[public], clearUrls=["test"], clearTokens=["test"]))
    assert not collector.notification_channels[0]["url"]
    assert not collector.notification_channels[0]["token"]


def test_channel_type_change_does_not_reuse_a_different_recipient():
    collector = main.TrafficCollector()
    collector.db = Mock()
    collector.db.get_labels.return_value = {}
    collector.notification_channels = [{"id": "channel", "type": "iyuu", "token": secrets.token_hex()}]
    collector.update_notification_channels(main.NotificationChannelsPayload(
        channels=[{"id": "channel", "name": "new", "type": "meow"}]))
    assert not collector.notification_channels[0]["token"]


def test_ai_saved_key_only_reused_for_original_provider_and_base_url():
    key = secrets.token_urlsafe()
    current = ai.normalize_ai_settings({"apiKey": key, "baseUrl": "https://model.test/v1"})
    assert ai.normalize_ai_settings({"baseUrl": "https://model.test/v1/"}, current)["apiKey"] == key
    assert not ai.normalize_ai_settings({"baseUrl": "https://new.test/v1"}, current)["apiKey"]
    assert not ai.normalize_ai_settings({"provider": "claude"}, current)["apiKey"]
    for request in (ai._models_request(current), ai.build_ai_request(current, [])):
        assert request.get_header("Authorization")
        assert "Authorization" not in request.headers


def test_ai_address_change_requires_an_explicit_key_decision(client, monkeypatch):
    key = secrets.token_urlsafe()
    collector = main.TrafficCollector()
    collector.db = Mock()
    collector.db.get_labels.return_value = {}
    collector.ai_settings = ai.normalize_ai_settings({"apiKey": key})
    monkeypatch.setattr(main, "collector", collector)
    data = {"baseUrl": "https://other.test/v1"}
    with patch.object(main, "list_models") as models:
        assert client.post("/api/ai/models", json=data).status_code == 400
        models.assert_not_called()
    assert client.post("/api/settings/ai", json=data).status_code == 400
    assert collector.ai_settings["apiKey"] == key
    assert client.post("/api/settings/ai", json={**data, "clearApiKey": True}).status_code == 200
    assert not collector.ai_settings["apiKey"]


def test_private_arguments_masked_for_proc_and_older_process_history():
    for example in ("client --password ", "client --API_KEY=", "client --token ", "curl -u admin:"):
        current = example + secrets.token_urlsafe()
        assert main.public_cmdline(current) == "[redacted]"
        saved = main.process_key_for({"name": "client", "cmdline": current})
        assert main.parse_process_key(saved)["cmdline"] == "[redacted]"
    assert main.public_cmdline("demo --port 1234") == "demo --port 1234"


def test_ai_context_never_sends_startup_arguments_or_encoded_process_keys(monkeypatch):
    collector = main.TrafficCollector()
    collector.db = Mock()
    collector.db.query_history.return_value = {}
    collector.db.query_alerts.return_value = [{"evidence": [{"cmdline": "sensitive", "processKey": "encoded"}]}]
    collector.api_overview = lambda _view: {}
    collector.process_rank = lambda _period, _limit: {"processes": [{"name": "demo", "cmdline": "sensitive"}]}
    collector.docker_containers = lambda: {}
    monkeypatch.setattr(main, "system_status", lambda: {})
    context = collector.ai_context("overview")
    assert context["processTop30s"][0]["name"] == "demo"
    assert "sensitive" not in json.dumps(context)
    assert "encoded" not in json.dumps(context)


def test_invalid_ai_url_cannot_route_new_key_to_old_address(client, monkeypatch):
    collector = main.TrafficCollector()
    collector.db = Mock()
    monkeypatch.setattr(main, "collector", collector)
    data = {"baseUrl": "https://example.test/?query=invalid", "apiKey": secrets.token_urlsafe()}
    with patch.object(main, "list_models") as models:
        assert client.post("/api/ai/models", json=data).status_code == 400
        models.assert_not_called()
    assert client.post("/api/settings/ai", json=data).status_code == 400
    collector.db.set_setting.assert_not_called()


def test_settings_write_failure_is_visible_and_does_not_replace_saved_values():
    collector = main.TrafficCollector()
    collector.db = Mock()
    collector.db.set_setting.return_value = {"ok": False}
    old_ai, old_channels = collector.ai_settings, collector.notification_channels
    with pytest.raises(main.HTTPException) as failed:
        collector.update_ai_settings(main.AISettingsPayload(model="new"))
    assert failed.value.status_code == 500
    with pytest.raises(main.HTTPException) as failed:
        collector.update_notification_channels(main.NotificationChannelsPayload(channels=[]))
    assert failed.value.status_code == 500
    assert collector.ai_settings == old_ai and collector.notification_channels == old_channels


def test_capture_status_distinguishes_disabled_low_load_and_ready(monkeypatch):
    collector = main.TrafficCollector()
    monkeypatch.setattr(main, "COLLECTOR_MODE", "off")
    assert collector.capture_status() == {"ready": False, "mode": "off"}
    monkeypatch.setattr(main, "COLLECTOR_MODE", "auto")
    monkeypatch.setattr(main, "ENABLE_PACKET_CAPTURE", True)
    monkeypatch.setattr(main, "COLLECTOR_PROFILE", "low")
    assert collector.capture_status() == {"ready": False, "mode": "low"}
    collector.go_collector_available = True
    assert collector.capture_status({"captureReady": False}) == {"ready": False, "mode": "go"}
    assert collector.capture_status({"captureReady": True}) == {"ready": True, "mode": "go"}
