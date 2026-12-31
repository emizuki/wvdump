import argparse
import base64
import json

import pytest
from pywidevine.license_protocol_pb2 import ClientIdentification

from wvdump import adb, cli, fridaserver, pipeline
from wvdump.errors import (
    DeviceError,
    DeviceOfflineError,
    NoWidevineProcess,
    UnsupportedCdm,
)
from wvdump.models import ContentKey, CaptureTemplate

def test_run_keys_writes_keys_json(tmp_path, monkeypatch):
    wvd = tmp_path / "device.wvd"; wvd.write_bytes(b"WVD")
    cap = tmp_path / "capture.json"
    cap.write_text(json.dumps(CaptureTemplate("AAAA", "https://lic", {}).to_dict()))
    out = tmp_path / "keys.json"

    monkeypatch.setattr(
        pipeline, "fetch_keys",
        lambda wvd_bytes, tmpl: [ContentKey("eb67", "100b", "CONTENT")],
    )
    keys = pipeline.run_keys(str(wvd), str(cap), str(out))
    assert keys == [ContentKey("eb67", "100b", "CONTENT")]
    assert json.loads(out.read_text())[0]["kid"] == "eb67"


class _FakeDevice:
    serial = "emulator-5554"


class _FakeSession:
    """Stands in for WidevineSession: records handlers registered via .on()
    and, on .run(), synchronously fires the messages a real device would
    have emitted -- no Frida/adb involved."""

    def __init__(self, agent_source, device_name=None):
        self._handlers = {}

    def on(self, kind, handler):
        self._handlers[kind] = handler

    def attach_all(self, invoke=None):
        pass

    def run(self, timeout=None, until=None):
        client_id = ClientIdentification()
        client_id.type = ClientIdentification.TokenType.DRM_DEVICE_CERTIFICATE
        client_id.token = b"real-provisioning-token"
        self._handlers["device_client_id"](
            {"data": base64.b64encode(client_id.SerializeToString()).decode()}, None
        )
        self._handlers["device_rsa_key"](
            {"data": base64.b64encode(b"wrapped-rsa-key-bytes").decode()}, None
        )


class _FakeHookCountSession:
    """Records whether the run loop was entered and reports hook counts."""

    def __init__(self, agent_source, device_name=None, *, native, provisioning=None):
        self._native = native
        self._provisioning = provisioning
        self.ran = False
        self.invoked = []

    def on(self, kind, handler):
        pass

    def attach_all(self, invoke=None):
        return self._native

    def invoke(self, export_name):
        self.invoked.append(export_name)
        return self._provisioning

    def run(self, timeout=None, until=None):
        self.ran = True


def test_run_device_fails_fast_when_no_cdm_exports_are_hookable(tmp_path, monkeypatch):
    session = _FakeHookCountSession(
        None, native=[{"hooked": 0, "modules": ["libwvhidl.so"]}]
    )
    monkeypatch.setattr(pipeline, "WidevineSession", lambda *a, **kw: session)

    with pytest.raises(UnsupportedCdm) as excinfo:
        pipeline.run_device(_FakeDevice(), str(tmp_path), timeout=30)

    assert "CDM exports not found" in str(excinfo.value)
    assert "statically links the CDM" in str(excinfo.value)
    assert not session.ran


def test_run_device_no_known_cdm_library_uses_distinct_message(tmp_path, monkeypatch):
    session = _FakeHookCountSession(None, native=[{"hooked": 0, "modules": []}])
    monkeypatch.setattr(pipeline, "WidevineSession", lambda *a, **kw: session)

    with pytest.raises(UnsupportedCdm) as excinfo:
        pipeline.run_device(_FakeDevice(), str(tmp_path), timeout=30)

    message = str(excinfo.value)
    assert "no known Widevine CDM library" in message
    assert "statically links the CDM" not in message
    assert not session.ran


def test_run_device_static_cdm_detected_from_widevine_apex_path(tmp_path, monkeypatch):
    session = _FakeHookCountSession(
        None,
        native=[
            {
                "hooked": 0,
                "modules": [],
                "widevine_modules": ["libcrypto.so"],
            }
        ],
    )
    monkeypatch.setattr(pipeline, "WidevineSession", lambda *a, **kw: session)

    with pytest.raises(UnsupportedCdm) as excinfo:
        pipeline.run_device(_FakeDevice(), str(tmp_path), timeout=30)

    assert "statically links the CDM" in str(excinfo.value)
    assert not session.ran


def test_run_device_reprovision_continues_when_key_sniff_has_no_exports(
    tmp_path, monkeypatch, capsys
):
    session = _FakeHookCountSession(
        None,
        native=[{"hooked": 7, "modules": ["libwvhidl.so"]}],
        provisioning=[{"hooked": 0}],
    )
    monkeypatch.setattr(pipeline, "WidevineSession", lambda *a, **kw: session)
    monkeypatch.setattr(adb, "reprovision_widevine", lambda dev: ["vendor.drm-widevine-hal-1-1"])
    monkeypatch.setattr(fridaserver, "server_running", lambda dev: True)

    result = pipeline.run_device(
        _FakeDevice(), str(tmp_path), timeout=0.05, reprovision=True
    )

    assert result == str(tmp_path)
    assert session.ran
    assert "provisioning key sniff found no hookable exports" in capsys.readouterr().out


def test_cmd_device_returns_1_when_static_cdm_is_unsupported(monkeypatch, capsys):
    class FakeDev:
        serial = "emulator-5554"

    monkeypatch.setattr(adb, "pick_device", lambda serial=None: FakeDev())
    monkeypatch.setattr(fridaserver, "ensure_frida_server", lambda dev: None)

    def fail_fast(dev, out_dir, timeout=10.0, reprovision=False):
        raise UnsupportedCdm("CDM exports not found -- this build statically links the CDM")

    monkeypatch.setattr(pipeline, "run_device", fail_fast)

    rc = cli.main(["device", "--out", "out"])

    captured = capsys.readouterr()
    assert rc == 1
    assert "CDM exports not found" in captured.err
    assert "CDM exports not found" not in captured.out


def test_main_turns_device_errors_into_clean_exit_1(monkeypatch, capsys):
    def offline(serial=None):
        raise DeviceError("device emulator-5554 went offline: closed")

    monkeypatch.setattr(adb, "pick_device", offline)

    assert cli.main(["device", "--out", "out"]) == 1
    captured = capsys.readouterr()
    assert "went offline" in captured.err
    assert "Traceback" not in captured.err


def test_cmd_auto_returns_1_when_static_cdm_is_unsupported(monkeypatch, capsys):
    class FakeDev:
        serial = "emulator-5554"

    monkeypatch.setattr(adb, "pick_device", lambda serial=None: FakeDev())
    monkeypatch.setattr(fridaserver, "ensure_frida_server", lambda dev: None)

    def fail_fast(dev, package, out_dir):
        raise UnsupportedCdm("CDM exports not found -- this build statically links the CDM")

    monkeypatch.setattr(pipeline, "run_auto", fail_fast)

    rc = cli.main(["auto", "--package", "com.x"])

    captured = capsys.readouterr()
    assert rc == 1
    assert "CDM exports not found" in captured.err


def test_hooks_all_zero_only_when_every_process_reported_zero():
    assert pipeline._hooks_all_zero([{"hooked": 0}])
    assert pipeline._hooks_all_zero([{"hooked": 0}, {"hooked": 0}])
    assert not pipeline._hooks_all_zero([{"hooked": 0}, {"hooked": 2}])
    assert not pipeline._hooks_all_zero([{"hooked": 0}, None])
    assert not pipeline._hooks_all_zero(None)
    assert not pipeline._hooks_all_zero([])


def test_run_session_with_recovery_restarts_frida_after_offline(monkeypatch):
    clock = {"t": 0.0}
    sessions = []
    state = {"done": False}

    class FakeSession:
        def __init__(self, index):
            self.index = index
            self.runs = 0

        def run(self, timeout=None, until=None):
            self.runs += 1
            clock["t"] += timeout
            if self.index == 2:
                state["done"] = True

        def close(self):
            pass

    def make_session():
        session = FakeSession(len(sessions) + 1)
        sessions.append(session)
        return session

    calls = {"server": 0, "ensure": 0}

    def fake_server_running(dev):
        calls["server"] += 1
        if calls["server"] == 1:
            raise DeviceOfflineError("device emulator-5554 went offline: closed")
        return False

    def fake_ensure(dev):
        calls["ensure"] += 1

    monkeypatch.setattr(fridaserver, "server_running", fake_server_running)
    monkeypatch.setattr(fridaserver, "ensure_frida_server", fake_ensure)

    result = pipeline._run_session_with_recovery(
        _FakeDevice(),
        make_session,
        timeout=5.0,
        until=lambda: state["done"],
        poll_seconds=1.0,
        clock=lambda: clock["t"],
    )

    assert result is sessions[-1]
    assert len(sessions) == 2
    assert calls["ensure"] == 1
    assert state["done"]
    assert clock["t"] <= 5.0


def test_run_session_with_recovery_does_not_extend_deadline(monkeypatch):
    clock = {"t": 0.0}
    sessions = []

    class FakeSession:
        def run(self, timeout=None, until=None):
            clock["t"] += timeout

        def close(self):
            pass

    def make_session():
        session = FakeSession()
        sessions.append(session)
        return session

    monkeypatch.setattr(fridaserver, "server_running", lambda dev: False)
    monkeypatch.setattr(fridaserver, "ensure_frida_server", lambda dev: None)

    pipeline._run_session_with_recovery(
        _FakeDevice(),
        make_session,
        timeout=5.0,
        until=lambda: False,
        poll_seconds=2.0,
        clock=lambda: clock["t"],
    )

    assert clock["t"] == 5.0
    assert len(sessions) == 3


def test_run_session_with_recovery_stops_gracefully_when_reattach_fails(
    monkeypatch, capsys
):
    clock = {"t": 0.0}
    sessions = []
    calls = {"make": 0}

    class FakeSession:
        def __init__(self):
            self.closed = False

        def run(self, timeout=None, until=None):
            clock["t"] += timeout

        def close(self):
            self.closed = True

    def make_session():
        calls["make"] += 1
        if calls["make"] > 1:
            raise NoWidevineProcess("no DRM/Widevine process found")
        session = FakeSession()
        sessions.append(session)
        return session

    monkeypatch.setattr(fridaserver, "server_running", lambda dev: False)
    monkeypatch.setattr(fridaserver, "ensure_frida_server", lambda dev: None)

    result = pipeline._run_session_with_recovery(
        _FakeDevice(),
        make_session,
        timeout=10.0,
        until=lambda: False,
        poll_seconds=1.0,
        clock=lambda: clock["t"],
    )

    assert result is sessions[0]
    assert sessions[0].closed
    assert "re-attach failed" in capsys.readouterr().out
    assert clock["t"] < 10.0


def test_run_session_with_recovery_stops_gracefully_when_restart_fails(
    monkeypatch, capsys
):
    clock = {"t": 0.0}
    sessions = []

    class FakeSession:
        def __init__(self):
            self.closed = False

        def run(self, timeout=None, until=None):
            clock["t"] += timeout

        def close(self):
            self.closed = True

    def make_session():
        session = FakeSession()
        sessions.append(session)
        return session

    def fail_restart(dev):
        raise pipeline.FridaError("frida-server did not start within 90s")

    monkeypatch.setattr(fridaserver, "server_running", lambda dev: False)
    monkeypatch.setattr(fridaserver, "ensure_frida_server", fail_restart)

    result = pipeline._run_session_with_recovery(
        _FakeDevice(),
        make_session,
        timeout=10.0,
        until=lambda: False,
        poll_seconds=1.0,
        clock=lambda: clock["t"],
    )

    assert result is sessions[0]
    assert sessions[0].closed
    out = capsys.readouterr().out
    assert "restart failed" in out
    assert "re-attach failed" not in out
    assert clock["t"] < 10.0


def test_run_session_with_recovery_stops_gracefully_when_static_cdm_detected(
    monkeypatch, capsys
):
    clock = {"t": 0.0}
    sessions = []
    calls = {"make": 0}

    class FakeSession:
        def run(self, timeout=None, until=None):
            clock["t"] += timeout

        def close(self):
            pass

    def make_session():
        calls["make"] += 1
        if calls["make"] > 1:
            raise UnsupportedCdm("CDM exports not found -- static CDM")
        session = FakeSession()
        sessions.append(session)
        return session

    monkeypatch.setattr(fridaserver, "server_running", lambda dev: False)
    monkeypatch.setattr(fridaserver, "ensure_frida_server", lambda dev: None)

    result = pipeline._run_session_with_recovery(
        _FakeDevice(),
        make_session,
        timeout=10.0,
        until=lambda: False,
        poll_seconds=1.0,
        clock=lambda: clock["t"],
    )

    assert result is sessions[0]
    assert "re-attach failed" in capsys.readouterr().out
    assert clock["t"] < 10.0


def test_run_device_falls_back_when_wvd_build_fails(tmp_path, monkeypatch):
    """Reproduces the live-integration finding: a captured RSA key that is
    wrapped/non-importable makes save_wvd raise ValueError (pywidevine's
    RSA.importKey rejects it) -- run_device must not let that escape, and
    must save the raw artifacts it did capture instead of crashing."""
    monkeypatch.setattr(pipeline, "WidevineSession", _FakeSession)

    def _raise_not_importable(identity, path):
        raise ValueError("RSA key format is not supported")

    monkeypatch.setattr(pipeline, "save_wvd", _raise_not_importable)

    result = pipeline.run_device(_FakeDevice(), str(tmp_path))  # must not raise

    assert result == str(tmp_path)
    assert not (tmp_path / "device.wvd").exists()
    assert (tmp_path / "license_request.bin").exists()
    assert (tmp_path / "device_rsa_key.bin").read_bytes() == b"wrapped-rsa-key-bytes"


class _FakeNeverReadySession:
    """Stands in for WidevineSession in the capture path: attach_app is a
    no-op (as if hookJava silently found no Java bridge -- see agent.js's
    hookJava guard) and run() never fires any pssh/license_url/headers
    message, so the CaptureCollector never becomes ready."""

    def __init__(self, agent_source, device_name=None):
        pass

    def on(self, kind, handler):
        pass

    def attach_app(self, package, invoke=None, spawn=True):
        pass

    def run(self, timeout=None, until=None):
        pass

    def close(self):
        pass


def test_run_capture_returns_cleanly_when_never_ready(tmp_path, monkeypatch):
    """Reproduces the live-integration finding: on Frida 17 without the Java
    bridge bundled, hookJava can't hook anything, so the capture never
    completes. run_capture must not raise IncompleteIdentity in that case --
    it should log and return None without writing capture.json."""
    monkeypatch.setattr(pipeline, "WidevineSession", _FakeNeverReadySession)
    monkeypatch.setattr(fridaserver, "server_running", lambda dev: True)
    out = tmp_path / "capture.json"

    result = pipeline.run_capture(
        _FakeDevice(), "com.example.app", str(out), timeout=0.05
    )  # must not raise

    assert result is None
    assert not out.exists()


def _capture_args() -> argparse.Namespace:
    return argparse.Namespace(
        serial=None, package="com.example.app", out="out/capture.json",
        timeout=15.0, stream=False, out_dir=None, fetch_keys=False, wvd=None,
    )


def test_cmd_capture_does_not_claim_wrote_on_incomplete_capture(monkeypatch, capsys):
    """Reproduces the whole-branch-review finding: run_capture returning
    None (nothing written) must not be followed by a false 'wrote ...' line."""
    monkeypatch.setattr(adb, "pick_device", lambda serial: _FakeDevice())
    monkeypatch.setattr(fridaserver, "ensure_frida_server", lambda dev: None)
    monkeypatch.setattr(pipeline, "run_capture", lambda dev, package, out, timeout=15.0: None)

    rc = cli._cmd_capture(_capture_args())

    assert rc == 0
    assert "wrote" not in capsys.readouterr().out


def test_cmd_capture_reports_wrote_on_success(monkeypatch, capsys):
    monkeypatch.setattr(adb, "pick_device", lambda serial: _FakeDevice())
    monkeypatch.setattr(fridaserver, "ensure_frida_server", lambda dev: None)
    monkeypatch.setattr(
        pipeline, "run_capture", lambda dev, package, out, timeout=15.0: out
    )

    rc = cli._cmd_capture(_capture_args())

    assert rc == 0
    assert "wrote out/capture.json" in capsys.readouterr().out


def test_cmd_capture_resolves_timeout_defaults_per_mode(tmp_path, monkeypatch):
    calls = {}

    class FakeDev:
        serial = "emulator-5554"

    monkeypatch.setattr(adb, "pick_device", lambda serial=None: FakeDev())
    monkeypatch.setattr(fridaserver, "ensure_frida_server", lambda dev: None)

    def fake_run_capture(dev, package, out, timeout):
        calls["single_timeout"] = timeout
        return None

    def fake_run_capture_stream(dev, package, out_dir, timeout, wvd, on_keys):
        calls["stream_timeout"] = timeout
        calls["stream_wvd"] = wvd
        calls["stream_on_keys"] = on_keys

    monkeypatch.setattr(pipeline, "run_capture", fake_run_capture)
    monkeypatch.setattr(pipeline, "run_capture_stream", fake_run_capture_stream)

    args = cli.build_parser().parse_args(["capture", "--package", "com.x"])
    rc = cli.main(["capture", "--package", "com.x"])
    assert rc == 0 and calls["single_timeout"] == 15.0

    calls.clear()
    rc = cli.main(["capture", "--package", "com.x", "--stream"])
    assert rc == 0 and calls["stream_timeout"] == 1800.0 and calls["stream_wvd"] is None

    calls.clear()
    rc = cli.main(["capture", "--package", "com.x", "--stream", "--timeout", "42"])
    assert rc == 0 and calls["stream_timeout"] == 42.0


def test_cmd_capture_fetch_keys_requires_wvd(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(adb, "pick_device", lambda serial=None: _FakeDevice())
    monkeypatch.setattr(fridaserver, "ensure_frida_server", lambda dev: None)
    rc = cli.main(["capture", "--package", "com.x", "--stream", "--fetch-keys"])
    assert rc == 2
    assert "--fetch-keys requires --wvd" in capsys.readouterr().err


def test_cmd_capture_stream_writes_deduped_keys(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(adb, "pick_device", lambda serial=None: _FakeDevice())
    monkeypatch.setattr(fridaserver, "ensure_frida_server", lambda dev: None)
    captured = {}

    def fake_run_capture_stream(dev, package, out_dir, timeout, wvd, on_keys):
        captured["out_dir"] = out_dir
        captured["on_keys"] = on_keys
        on_keys([ContentKey("aaaa", "0101", "CONTENT")])
        on_keys([ContentKey("aaaa", "0101", "CONTENT"), ContentKey("bbbb", "0202", "CONTENT")])

    monkeypatch.setattr(pipeline, "run_capture_stream", fake_run_capture_stream)
    out_dir = tmp_path / "stream"
    wvd = tmp_path / "device.wvd"; wvd.write_bytes(b"WVD")
    rc = cli.main(["capture", "--package", "com.x", "--stream", "--fetch-keys",
                   "--wvd", str(wvd), "--out-dir", str(out_dir)])
    assert rc == 0
    assert "aaaa:0101" in capsys.readouterr().out
    keys = json.loads((out_dir / "keys.json").read_text())
    assert len(keys) == 2


def _keys_args(**kw) -> argparse.Namespace:
    base = dict(wvd="d.wvd", capture=None, captures=None, pssh=None, url=None,
                header=None, out="out/keys.json")
    base.update(kw)
    return argparse.Namespace(**base)


def test_cmd_keys_direct_input_builds_template(monkeypatch, capsys):
    captured = {}

    def fake(wvd_path, template, out_path):
        captured["template"] = template
        return [ContentKey("dd", "04", "CONTENT")]

    monkeypatch.setattr(pipeline, "run_keys_from_template", fake)
    rc = cli._cmd_keys(_keys_args(pssh="AAAA", url="https://lic",
                                  header=["Authorization: Bearer x"]))

    assert rc == 0
    tmpl = captured["template"]
    assert (tmpl.pssh, tmpl.url) == ("AAAA", "https://lic")
    assert tmpl.headers == {"Authorization": "Bearer x"}
    assert "dd:04" in capsys.readouterr().out


def test_cmd_keys_requires_capture_or_pssh_url(capsys):
    rc = cli._cmd_keys(_keys_args())  # neither --capture nor --pssh/--url
    assert rc == 2
    assert "provide --capture" in capsys.readouterr().err


def test_device_out_dir_sanitizes_serial():
    assert cli._device_out_dir("out", "emulator-5554") == "out/emulator-5554"
    assert cli._device_out_dir("out", "192.168.0.5:5555") == "out/192.168.0.5_5555"


def test_capture_timeout_defaults_per_mode():
    p = cli.build_parser()
    a1 = p.parse_args(["capture", "--package", "com.x"])
    assert a1.timeout is None
    a2 = p.parse_args(["capture", "--package", "com.x", "--stream"])
    assert a2.timeout is None
    a3 = p.parse_args(["capture", "--package", "com.x", "--timeout", "42"])
    assert a3.timeout == 42


def test_parser_has_stream_and_captures_flags():
    p = cli.build_parser()
    args = p.parse_args(["capture", "--package", "com.x", "--stream",
                         "--fetch-keys", "--wvd", "d.wvd",
                         "--out-dir", "stream", "--timeout", "60"])
    assert args.stream and args.fetch_keys
    assert args.wvd == "d.wvd" and args.out_dir == "stream" and args.timeout == 60
    args2 = p.parse_args(["keys", "--wvd", "d.wvd", "--captures", "stream",
                          "--out", "keys.json"])
    assert args2.captures == "stream"


def test_keys_captures_writes_and_prints(tmp_path, monkeypatch, capsys):
    wvd = tmp_path / "device.wvd"; wvd.write_bytes(b"WVD")
    d = tmp_path / "stream"; d.mkdir()
    (d / "capture-0001.json").write_text(json.dumps(
        CaptureTemplate("AAAA", "https://lic", {}).to_dict()))

    monkeypatch.setattr(
        pipeline, "fetch_keys",
        lambda wvd_bytes, tmpl: [ContentKey("eb67", "100b", "CONTENT")],
    )
    out = tmp_path / "keys.json"
    rc = cli.main(["keys", "--wvd", str(wvd), "--captures", str(d),
                   "--out", str(out)])
    assert rc == 0
    assert "eb67:100b" in capsys.readouterr().out
    assert json.loads(out.read_text())[0]["kid"] == "eb67"
