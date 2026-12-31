"""Download, push, and run a matching frida-server on the device."""
from __future__ import annotations
import lzma
import time
from pathlib import Path

import httpx

from wvdump.errors import DeviceError, DeviceOfflineError, FridaError

_ARCH = {"arm64-v8a": "arm64", "armeabi-v7a": "arm", "x86_64": "x86_64", "x86": "x86"}
_REMOTE = "/data/local/tmp/frida-server-wvdump"
# A cold emulator can take well over 30 s to page in the ~110 MB frida-server
# binary. Poll long enough for that (with progress), still require the server
# to stay up, and retry once if the process exits right after launch.
_START_POLL_SECONDS = 90
_SURVIVE_SECONDS = 3
_OFFLINE_WAIT_SECONDS = 60
_START_ATTEMPTS = 2


def _frida_arch(abi: str) -> str:
    try:
        return _ARCH[abi]
    except KeyError as exc:
        raise FridaError(f"unsupported abi: {abi}") from exc


def server_asset_name(version: str, abi: str) -> str:
    return f"frida-server-{version}-android-{_frida_arch(abi)}.xz"


def release_url(version: str, abi: str) -> str:
    return (
        f"https://github.com/frida/frida/releases/download/{version}/"
        f"{server_asset_name(version, abi)}"
    )


def _download(version: str, abi: str, cache: Path) -> Path:
    cache.mkdir(parents=True, exist_ok=True)
    binary = cache / f"frida-server-{version}-android-{_frida_arch(abi)}"
    if binary.exists():
        return binary
    resp = httpx.get(release_url(version, abi), follow_redirects=True, timeout=120)
    if resp.status_code != 200:
        raise FridaError(f"download failed ({resp.status_code}) for {release_url(version, abi)}")
    binary.write_bytes(lzma.decompress(resp.content))
    return binary


def _is_offline(exc: DeviceError) -> bool:
    # DeviceOfflineError is the typed path; the message check also covers
    # callers/older shells that raise a plain DeviceError for transport loss.
    return isinstance(exc, DeviceOfflineError) or "offline" in str(exc).lower()


def _wait_for_device(dev, timeout: float = _OFFLINE_WAIT_SECONDS) -> None:
    """Block until adb answers for `dev` again after a transient offline."""
    from wvdump.adb import shell_checked
    attempts = max(1, int(timeout))
    for second in range(attempts):
        try:
            shell_checked(dev, "echo online")
            return
        except DeviceError:
            if second == attempts - 1:
                raise
            time.sleep(1.0)
            if (second + 1) % 10 == 0:
                print(
                    f"[wvdump] waiting for device "
                    f"{getattr(dev, 'serial', '?')} to come back online...",
                    flush=True,
                )


def _with_offline_retry(dev, fn):
    """Run fn(); if adb went offline, wait for the device and retry once."""
    from wvdump.adb import shell_checked
    try:
        return fn()
    except DeviceError as exc:
        if not _is_offline(exc):
            raise
        print(
            f"[wvdump] {exc}; waiting for the device to come back online...",
            flush=True,
        )
        try:
            shell_checked(dev, "echo online")
        except DeviceError:
            _wait_for_device(dev)
        return fn()


def server_running(dev) -> bool:
    from wvdump.adb import shell_checked
    return "frida-server" in shell_checked(dev, "ps -A")


def _start_server(dev, remote: str) -> None:
    from adbutils.errors import AdbError
    from wvdump.adb import shell_checked
    cmd = f"sh -c 'nohup {remote} >/dev/null 2>&1 < /dev/null &'"
    shell2 = getattr(dev, "shell2", None)
    if shell2 is not None:
        # Legacy `shell:` connections (adbutils.dev.shell()) kill background
        # children when the connection closes, so a nohup'd frida-server
        # dies instantly. shell_v2 does not; use it when available.
        try:
            result = shell2(cmd, v2=True)
        except (AdbError, ConnectionError, TimeoutError) as exc:
            raise DeviceOfflineError(
                f"device {dev.serial} went offline: {exc}"
            ) from exc
        returncode = getattr(result, "returncode", 0)
        if returncode not in (0, None):
            stderr = getattr(result, "stderr", "") or ""
            raise FridaError(
                f"failed to launch frida-server (rc={returncode}): {stderr.strip()}"
            )
        return
    shell_checked(dev, cmd)


def ensure_frida_server(dev, version: str = "17.17.0") -> None:
    from wvdump.adb import device_abi, ensure_root, push_checked, shell_checked
    _with_offline_retry(dev, lambda: ensure_root(dev))
    abi = _with_offline_retry(dev, lambda: device_abi(dev))
    try:
        if server_running(dev):
            return
    except DeviceError as exc:
        if not _is_offline(exc):
            raise
        print(
            f"[wvdump] {exc}; waiting for the device to come back online...",
            flush=True,
        )
        _wait_for_device(dev)
        try:
            if server_running(dev):
                return
        except DeviceError:
            pass
    local = _download(version, abi, Path.home() / ".cache" / "wvdump")
    _with_offline_retry(dev, lambda: push_checked(dev, str(local), _REMOTE))
    _with_offline_retry(dev, lambda: shell_checked(dev, f"chmod 755 {_REMOTE}"))

    poll_seconds = _START_POLL_SECONDS
    for attempt in range(_START_ATTEMPTS):
        if attempt > 0:
            # The previous attempt may have broken out of its poll after a
            # transient offline blip. If frida-server survived it, reuse it
            # instead of spawning a second instance that cannot bind.
            try:
                if server_running(dev):
                    return
            except DeviceError as exc:
                if not _is_offline(exc):
                    raise
                print(
                    f"[wvdump] {exc}; waiting for the device to come back "
                    "online...",
                    flush=True,
                )
                _wait_for_device(dev)
                try:
                    if server_running(dev):
                        return
                except DeviceError:
                    pass
        _with_offline_retry(dev, lambda: _start_server(dev, _REMOTE))
        for second in range(1, poll_seconds + 1):
            time.sleep(1.0)
            try:
                running = server_running(dev)
            except DeviceError as exc:
                if not _is_offline(exc):
                    raise
                print(
                    f"[wvdump] {exc}; waiting for the device to come back "
                    "online...",
                    flush=True,
                )
                _wait_for_device(dev)
                # A device that went offline usually took frida-server with
                # it. Reuse it if it survived, otherwise restart on retry.
                try:
                    if server_running(dev):
                        time.sleep(_SURVIVE_SECONDS)
                        if server_running(dev):
                            return
                except DeviceError:
                    pass
                break
            if running:
                # Require the server to STAY up for a few more seconds -- a
                # process that dies right after its launcher shell exits is
                # not actually serving.
                time.sleep(_SURVIVE_SECONDS)
                try:
                    if server_running(dev):
                        return
                except DeviceError as exc:
                    if not _is_offline(exc):
                        raise
                    print(
                        f"[wvdump] {exc}; waiting for the device to come back "
                        "online...",
                        flush=True,
                    )
                    _wait_for_device(dev)
                break
            if second % 10 == 0:
                print(
                    f"[wvdump] waiting for frida-server to start... {second}s",
                    flush=True,
                )
    raise FridaError(
        f"frida-server did not start within {poll_seconds}s per attempt"
    )
