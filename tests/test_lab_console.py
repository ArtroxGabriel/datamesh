import datamesh_pb2
from fastapi.testclient import TestClient

from common.security import DatagramSecurity, SecurityError, seal
from gateway.service import GatewayCoordinator
from gateway.storage import TelemetryStorage
from lab import attacker, controller
from scripts.attacks.lab_attack import CapturedPacket, dissect_packet
from sources.temperature.main import create_lab_control_app
from sources.temperature.sensor import TemperatureSensor


def test_gateway_security_rejection_is_available_in_tcp_response(monkeypatch):
    class Reject:
        def decode(self, _data):
            raise SecurityError("replay detected")

    coordinator = GatewayCoordinator(storage=TelemetryStorage(":memory:"))
    monkeypatch.setattr(coordinator, "_udp_security", Reject())
    try:
        coordinator.handle_udp_datagram(b"replay", ("127.0.0.1", 1234))
        result = coordinator.handle_client_request(
            datamesh_pb2.ClientRequest(action=datamesh_pb2.GET_SECURITY_EVENTS)
        )
        round_trip = datamesh_pb2.ClientResponse.FromString(result.SerializeToString())
        assert round_trip.security_mode == "secure"
        assert round_trip.security_events[0].message == "replay detected"
    finally:
        coordinator.close()


def test_anomaly_endpoint_requires_lab_token(monkeypatch):
    sensor = TemperatureSensor(device_id="temp-test")
    calls = []
    monkeypatch.setattr(sensor, "trigger_anomaly", lambda temp_c: calls.append(temp_c))
    app = create_lab_control_app(sensor, "secret")
    client = TestClient(app)
    assert client.post("/anomaly").status_code == 403
    assert calls == []
    assert client.post("/anomaly", headers={"X-Lab-Token": "secret"}).status_code == 200
    assert calls == [38.8]


def test_controller_only_accepts_fixed_scenarios_and_local_host(monkeypatch):
    monkeypatch.setattr(
        controller, "snapshot", lambda: {"ready": True, "security": {"mode": "secure"}}
    )
    calls = []
    monkeypatch.setattr(
        controller, "fetch", lambda url, body: calls.append((url, body)) or {"started": True}
    )
    client = TestClient(controller.app, base_url="http://localhost:8081")
    assert client.post("/api/run", json={"scenario": "other"}).status_code == 400
    result = client.post("/api/run", json={"scenario": "replay", "automatic": False})
    assert result.status_code == 200
    assert calls[0][1] == {"scenario": "replay", "automatic": False, "mode": "secure"}
    assert client.get("/api/state", headers={"Host": "example.org"}).status_code == 403
    assert (
        client.post(
            "/api/run", headers={"Origin": "https://example.org"}, json={"scenario": "sniff"}
        ).status_code
        == 403
    )


def test_menu_endpoint_and_actions_on_port_8082(monkeypatch):
    docker_calls = []
    monkeypatch.setattr(
        controller, "docker_run", lambda *args, **_kw: docker_calls.append(args) or ""
    )
    monkeypatch.setattr(controller, "snapshot", lambda: {"security": {"mode": "secure"}})
    client = TestClient(controller.app, base_url="http://127.0.0.1:8082")
    assert "Menu Operacional" in client.get("/").text
    assert client.post("/api/action", json={"action": "unknown"}).status_code == 400
    assert (
        client.post("/api/action", json={"action": "stop_source", "target": "gateway"}).status_code
        == 400
    )
    assert (
        client.post(
            "/api/action", json={"action": "add_source", "source_type": "temp", "target": "../bad"}
        ).status_code
        == 400
    )
    headers = {"Origin": "http://127.0.0.1:8082"}
    assert (
        client.post("/api/action", headers=headers, json={"action": "pdu_overload"}).status_code
        == 200
    )
    assert (
        client.post("/api/action", headers=headers, json={"action": "stack_up"}).status_code == 200
    )
    assert (
        client.post(
            "/api/action",
            headers=headers,
            json={"action": "add_source", "source_type": "temp", "target": "temp-02-curie"},
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/api/action",
            headers=headers,
            json={"action": "remove_source", "target": "temp-02-curie"},
        ).status_code
        == 200
    )
    assert any("USR1" in c and "pdu" in c for c in docker_calls)
    assert any("up" in c for c in docker_calls)
    assert any("datamesh-extra-temp-02-curie" in c and "run" in c for c in docker_calls)
    assert any("datamesh-extra-temp-02-curie" in c and "rm" in c for c in docker_calls)
    auto_resp = client.post(
        "/api/action",
        headers=headers,
        json={"action": "add_source", "source_type": "pdu", "param": "1850"},
    )
    assert auto_resp.status_code == 200
    assert auto_resp.json()["target"].startswith("pdu-02-")
    assert (
        client.post(
            "/api/action",
            headers=headers,
            json={"action": "anomaly", "target": "temp-01-turing"},
        ).status_code
        == 200
    )
    assert any("USR1" in c and "temperature" in c for c in docker_calls)


def test_dissect_packet_plaintext_and_encrypted():
    plain_proto = datamesh_pb2.TelemetryPacket(
        device_id="temp-01-turing",
        device_type=datamesh_pb2.TEMPERATURE_SENSOR,
        timestamp_ms=1_700_000_000_000,
        is_alert=True,
        temperature=datamesh_pb2.TemperatureTelemetry(temperature_c=38.8),
    ).SerializeToString()
    plain_cap = CapturedPacket(
        src_ip="172.30.53.12",
        src_port=45123,
        dst_ip="172.30.53.10",
        dst_port=9998,
        protocol="UDP",
        size_bytes=len(plain_proto),
        captured_ms=1_700_000_000_010,
        payload=plain_proto,
    )
    plain_info = dissect_packet(plain_cap)
    assert plain_info is not None
    assert plain_info["encrypted"] is False
    assert plain_info["src"] == "172.30.53.12:45123"
    assert plain_info["dst"] == "172.30.53.10:9998"
    assert plain_info["fields"]["temperature_c"] == 38.8
    assert plain_info["fields"]["is_alert"] is True
    assert "temp-01-turing" in plain_info["hex_dump"]

    sealed = seal(
        DatagramSecurity.TELEMETRY,
        "temp-01-turing",
        42,
        1_700_000_000_000,
        plain_proto,
        b"k" * 32,
    )
    enc_cap = CapturedPacket(
        src_ip="172.30.53.12",
        src_port=45124,
        dst_ip="172.30.53.10",
        dst_port=9998,
        protocol="UDP",
        size_bytes=len(sealed),
        captured_ms=1_700_000_000_020,
        payload=sealed,
    )
    enc_info = dissect_packet(enc_cap)
    assert enc_info is not None
    assert enc_info["encrypted"] is True
    assert enc_info["fields"] is None
    assert enc_info["header"]["magic"] == "DMS2"
    assert enc_info["header"]["sender"] == "temp-01-turing"
    assert enc_info["header"]["sequence"] == 42
    assert len(enc_info["nonce_hex"]) == 24
    assert len(enc_info["hmac_hex"]) == 64
    assert "DMS2" in enc_info["hex_dump"]


def test_stop_endpoints_and_console_stages(monkeypatch):
    attacker_client = TestClient(attacker.app)
    monkeypatch.setattr(attacker, "active", None)
    assert attacker_client.post("/stop").status_code == 409

    attacker.stop_signal.clear()
    monkeypatch.setattr(attacker, "active", {"state": "replaying"})
    assert attacker_client.post("/stop").status_code == 200
    assert attacker.stop_signal.is_set()

    stop_calls = []
    monkeypatch.setattr(
        controller, "fetch", lambda url, body: stop_calls.append((url, body)) or {"stopped": True}
    )
    ctrl_client = TestClient(controller.app, base_url="http://127.0.0.1:8081")
    html = ctrl_client.get("/").text
    assert "1 · Inspecionar Telemetria (Sniff)" in html
    assert "2 · Replay + Anomalia" in html
    assert "3 · Controlar AC (Hijack)" in html
    assert 'id="sniff-type"' in html
    assert 'id="sniff-device"' in html
    assert 'id="hijack-power"' in html
    assert 'id="hijack-temp"' in html
    assert 'id="hijack-fan"' in html
    assert ctrl_client.post("/api/stop").status_code == 200
    assert stop_calls == [(controller.ATTACKER + "/stop", {})]


def test_replay_payload_refreshes_timestamp_only_in_plaintext():
    original_proto = datamesh_pb2.TelemetryPacket(
        device_id="temp-01-turing",
        device_type=datamesh_pb2.TEMPERATURE_SENSOR,
        timestamp_ms=1_600_000_000_000,
        is_alert=False,
        temperature=datamesh_pb2.TemperatureTelemetry(temperature_c=24.2),
    ).SerializeToString()

    rebuilt, new_ts = attacker._build_replay_payload(original_proto, encrypted=False)
    assert new_ts is not None and new_ts > 1_600_000_000_000
    parsed = datamesh_pb2.TelemetryPacket.FromString(rebuilt)
    assert parsed.timestamp_ms == new_ts
    assert parsed.device_id == "temp-01-turing"
    assert round(parsed.temperature.temperature_c, 1) == 24.2
    assert parsed.is_alert is False

    raw_enc = b"DMS2-opaque-encrypted-bytes"
    untouched, enc_ts = attacker._build_replay_payload(raw_enc, encrypted=True)
    assert untouched == raw_enc
    assert enc_ts is None


def test_sniff_filters_and_hijack_params_forwarding_and_validation(monkeypatch):
    monkeypatch.setattr(
        controller, "snapshot", lambda: {"ready": True, "security": {"mode": "insecure"}}
    )
    forwarded = []
    monkeypatch.setattr(
        controller, "fetch", lambda url, body: forwarded.append((url, body)) or {"started": True}
    )
    ctrl_client = TestClient(controller.app, base_url="http://127.0.0.1:8081")

    assert (
        ctrl_client.post(
            "/api/run",
            json={
                "scenario": "sniff",
                "filter_device_type": "RACK_PDU",
                "filter_device_id": "pdu-01-tesla",
            },
        ).status_code
        == 200
    )
    assert forwarded[0][1]["filter_device_type"] == "RACK_PDU"
    assert forwarded[0][1]["filter_device_id"] == "pdu-01-tesla"

    assert (
        ctrl_client.post(
            "/api/run",
            json={
                "scenario": "hijack",
                "power_on": True,
                "target_temp_c": 19.5,
                "fan_speed_pct": 85,
            },
        ).status_code
        == 200
    )
    assert forwarded[1][1]["power_on"] is True
    assert forwarded[1][1]["target_temp_c"] == 19.5
    assert forwarded[1][1]["fan_speed_pct"] == 85

    att_client = TestClient(attacker.app)
    monkeypatch.setattr(attacker, "active", None)
    assert (
        att_client.post(
            "/run",
            json={"scenario": "sniff", "mode": "insecure", "filter_device_type": "INVALID"},
        ).status_code
        == 400
    )
    assert (
        att_client.post(
            "/run",
            json={"scenario": "hijack", "mode": "insecure", "fan_speed_pct": 150},
        ).status_code
        == 400
    )
