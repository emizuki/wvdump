from wvdump import fridaserver
from wvdump.errors import DeviceError, DeviceOfflineError
from wvdump.fridaserver import server_asset_name, release_url


def test_asset_name():
    assert server_asset_name("17.17.0", "arm64-v8a") == "frida-server-17.17.0-android-arm64.xz"


def test_release_url():
    url = release_url("17.17.0", "arm64-v8a")
    assert url == (
        "https://github.com/frida/frida/releases/download/17.17.0/"
        "frida-server-17.17.0-android-arm64.xz"
    )


class _ShellFake:
    serial = "emulator-5554"

    def __init__(self, script):
        self._script = script
        self.calls = []
        self.pushed = []

    def shell(self, cmd):
        self.calls.append(cmd)
        if cmd.startswith("sh -c"):
            return ""
        try:
            return next(self._script)
        except StopIteration:
            return ""

    class _Sync:
        def __init__(self, outer):
            self._outer = outer
        def push(self, local, remote):
            self._outer.pushed.append(remote)


def test_start_command_uses_sh_nohup(monkeypatch):
    monkeypatch.setattr(fridaserver, "_download", lambda *a: "local-bin")
    fake = _ShellFake(iter(["uid=0\n", "arm64-v8a\n"]))   # root, abi
    fake._sync = _ShellFake._Sync(fake)
    fake.sync = fake._sync
    monkeypatch.setattr(fridaserver, "server_running", lambda dev: True)
    fridaserver.ensure_frida_server(fake)
    # first shell call was id (root check), then getprop; server already
    # running -> no launch needed
    assert not any("nohup" in c for c in fake.calls)


def test_start_server_uses_shell_v2_when_available(monkeypatch):
    class Shell2Fake:
        serial = "emulator-5554"

        def __init__(self):
            self.shell2_calls = []
            self.calls = []

        def shell2(self, cmd, v2=False):
            self.shell2_calls.append((cmd, v2))
            class R:
                returncode = 0
                stderr = ""
            return R()

        def shell(self, cmd):
            self.calls.append(cmd)
            return ""

    fake = Shell2Fake()
    fridaserver._start_server(fake, fridaserver._REMOTE)

    assert fake.shell2_calls and fake.shell2_calls[0][1] is True
    assert "nohup" in fake.shell2_calls[0][0]
    assert not fake.calls


def test_ensure_frida_server_retries_when_server_dies(monkeypatch):
    monkeypatch.setattr(fridaserver, "_download", lambda *a: "local-bin")
    fake = _ShellFake(iter(["uid=0\n", "arm64-v8a\n"]))
    fake._sync = _ShellFake._Sync(fake)
    fake.sync = fake._sync
    # Stateful fake: the first launched server dies before its survival
    # check, so the retry launch is the one that stays up. Deriving state
    # from the launch count survives future refactors of the check order.
    per_launch = {"checks": 0}

    def running(dev):
        launches = sum("nohup" in call for call in fake.calls)
        if launches == 0:
            return False
        if launches == 1:
            per_launch["checks"] += 1
            return per_launch["checks"] == 1
        return True

    monkeypatch.setattr(fridaserver, "server_running", running)
    monkeypatch.setattr(fridaserver.time, "sleep", lambda s: None)
    fridaserver.ensure_frida_server(fake)
    launches = [c for c in fake.calls if "nohup" in c]
    assert len(launches) == 2


def test_ensure_frida_server_does_not_relaunch_if_server_survives_offline(
    monkeypatch,
):
    monkeypatch.setattr(fridaserver, "_download", lambda *a: "local-bin")
    fake = _ShellFake(iter(["uid=0\n", "arm64-v8a\n"]))
    fake._sync = _ShellFake._Sync(fake)
    fake.sync = fake._sync
    calls = {"n": 0}

    def flaky_running(dev):
        calls["n"] += 1
        if calls["n"] == 1:
            return False                        # initial "not running" check
        if calls["n"] == 2:
            raise DeviceOfflineError("device emulator-5554 went offline: closed")
        return True                             # survived the offline blip

    monkeypatch.setattr(fridaserver, "server_running", flaky_running)
    monkeypatch.setattr(fridaserver.time, "sleep", lambda s: None)

    fridaserver.ensure_frida_server(fake)

    launches = [c for c in fake.calls if "nohup" in c]
    assert len(launches) == 1


def test_ensure_frida_server_polls_past_old_30s_window(monkeypatch, capsys):
    monkeypatch.setattr(fridaserver, "_download", lambda *a: "local-bin")
    fake = _ShellFake(iter(["uid=0\n", "arm64-v8a\n"]))
    fake._sync = _ShellFake._Sync(fake)
    fake.sync = fake._sync
    # The old two-attempt 30 s poll could only probe 60 times before giving
    # up. A cold emulator slow enough to need probe 71 must now succeed.
    states = iter([False] * 70 + [True, True])
    monkeypatch.setattr(fridaserver, "server_running", lambda dev: next(states))
    sleeps = []
    monkeypatch.setattr(fridaserver.time, "sleep", lambda s: sleeps.append(s))

    fridaserver.ensure_frida_server(fake)

    out = capsys.readouterr().out
    assert "waiting for frida-server to start... 60s" in out
    assert sleeps.count(3.0) == 1


def test_ensure_frida_server_waits_out_offline_and_restarts(monkeypatch, capsys):
    monkeypatch.setattr(fridaserver, "_download", lambda *a: "local-bin")
    fake = _ShellFake(iter(["uid=0\n", "arm64-v8a\n"]))
    fake._sync = _ShellFake._Sync(fake)
    fake.sync = fake._sync
    calls = {"n": 0}

    def flaky_running(dev):
        calls["n"] += 1
        if calls["n"] == 1:
            return False                        # initial "not running" check
        if calls["n"] == 2:
            raise DeviceOfflineError("device emulator-5554 went offline: closed")
        if calls["n"] in (3, 4):
            return False                        # server died; still dead at retry top
        return True                             # restarted server + survival check

    monkeypatch.setattr(fridaserver, "server_running", flaky_running)
    monkeypatch.setattr(fridaserver.time, "sleep", lambda s: None)

    fridaserver.ensure_frida_server(fake)

    assert "waiting for the device to come back online" in capsys.readouterr().out
    assert "echo online" in fake.calls
    launches = [c for c in fake.calls if "nohup" in c]
    assert len(launches) == 2                   # initial launch + restart after offline


def test_server_running_raises_device_error_when_offline():
    class Offline:
        serial = "emulator-5554"
        def shell(self, cmd):
            from adbutils.errors import AdbError
            raise AdbError("device offline")
    try:
        fridaserver.server_running(Offline())
    except DeviceError as exc:
        assert "went offline" in str(exc)
    else:
        raise AssertionError("expected DeviceError")
