#!/usr/bin/env python3
"""Prototype for static-CDM (API 34+) extraction without native exports.

Strategy (issue #3 option 2):
  1. Trigger the provisioning relay through the helper app while attached to
     the Widevine HAL process.
  2. Capture the Java-layer license request (`MediaDrm.getKeyRequest().getData()`)
     written by the helper; parse ClientIdentification out of it locally.
  3. Watch for the plaintext DER RSA key during provisioning via libc
     memcpy/memmove hooks and writable-memory scans (symbol-free), then build
     and validate a `.wvd` if both pieces are found.

Run on a connected emulator (API 28 or API 34) with a rootable adb shell and
the helper APK installed:
    bash tools/provision-trigger/build.sh
    adb install -r tools/provision-trigger/build/provision-trigger.apk
    uv run python tools/prototype_static_cdm.py --out out/static-prototype
"""
from __future__ import annotations
import argparse
import base64
import sys
from pathlib import Path

from Crypto.PublicKey import RSA
from pywidevine.device import Device
from pywidevine.license_protocol_pb2 import (
    ClientIdentification,
    DrmCertificate,
    SignedDrmCertificate,
)

from wvdump.adb import ensure_root, pick_device, reprovision_widevine
from wvdump.agent import AGENT_SOURCE
from wvdump.device import build_wvd, extract_client_id
from wvdump.fridaserver import ensure_frida_server
from wvdump.models import DeviceIdentity
from wvdump.session import WidevineSession

HELPER_PACKAGE = "com.wvdump.provisiontrigger"
HELPER_ACTIVITY = f"{HELPER_PACKAGE}/.MainActivity"
HELPER_REQUEST_PATH = (
    f"/sdcard/Android/data/{HELPER_PACKAGE}/files/license_request.bin"
)
DEFAULT_PSSH = (
    "AAAATHBzc2gAAAAA7e+LqXnWSs6jyCfc1R0h7QAAACwSEAARIjNEVWZ3iJmqu8zd7v8a"
    "Bnd2ZHVtcCIQd3ZkdW1wLXByb3Zpc2lvbg=="
)


def _start_helper(dev, pssh: str) -> None:
    ensure_root(dev)
    dev.shell(f"am force-stop {HELPER_PACKAGE}")
    dev.shell(
        f"am start -n {HELPER_ACTIVITY} --es pssh {pssh}"
    )


def _certificate_public_key(client_id_bytes: bytes):
    """Extract the RSA public key pinned by the ClientIdentification cert."""
    cid = ClientIdentification()
    cid.ParseFromString(client_id_bytes)
    signed = SignedDrmCertificate()
    signed.ParseFromString(cid.token)
    cert = DrmCertificate()
    cert.ParseFromString(signed.drm_certificate)
    if cert.algorithm != DrmCertificate.RSA:
        return None
    return RSA.import_key(cert.public_key)


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--serial")
    parser.add_argument("--out", default="out/static-prototype")
    parser.add_argument("--pssh", default=DEFAULT_PSSH)
    parser.add_argument("--scan-seconds", type=float, default=8.0)
    parser.add_argument("--interval-ms", type=int, default=20)
    parser.add_argument("--no-reprovision", action="store_true",
                        help="skip wiping credentials/restarting the DRM HAL")
    args = parser.parse_args(argv)

    dev = pick_device(args.serial)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    ensure_frida_server(dev)

    # Make sure the helper APK is installed before wiping anything.
    if HELPER_PACKAGE not in dev.shell(f"pm list packages {HELPER_PACKAGE}"):
        print(
            f"helper APK not installed: build/install tools/provision-trigger first",
            file=sys.stderr,
        )
        return 2

    if not args.no_reprovision:
        services = reprovision_widevine(dev)
        print(f"[proto] forced fresh provision (restarted {services})", flush=True)

    rsa_candidates: list[tuple[bytes, dict]] = []
    license_requests: list[bytes] = []
    logs: list[str] = []

    def on_log(payload, data):
        msg = str(payload.get("message", ""))
        logs.append(msg)
        print(f"[agent] {msg}", flush=True)

    def on_rsa(payload, data):
        raw = base64.b64decode(payload["data"])
        rsa_candidates.append((raw, dict(payload)))
        print(
            f"[proto] RSA candidate: {len(raw)} bytes "
            f"plaintext={payload.get('plaintext')}",
            flush=True,
        )

    def on_client_id(payload, data):
        raw = base64.b64decode(payload["data"])
        license_requests.append(raw)
        print(f"[proto] device_client_id message: {len(raw)} bytes", flush=True)

    session = WidevineSession(AGENT_SOURCE, device_name=dev.serial)
    session.on("device_rsa_key", on_rsa)
    session.on("device_client_id", on_client_id)
    session.on("log", on_log)

    hook_results = session.attach_all(invoke="hookNative")
    print(f"[proto] hookNative results: {hook_results}", flush=True)
    start_results = session.invoke("startStaticWatch", args.interval_ms)
    print(f"[proto] startStaticWatch results: {start_results}", flush=True)

    # Start the helper after the watch is armed; if it already provisioned
    # on the previous run the CDM may still be provisioned (no-reprovision).
    _start_helper(dev, args.pssh)
    first = max(1.0, args.scan_seconds / 2)
    session.run(timeout=first)
    try:
        scan_results = session.invoke("scanStaticMemory")
        print(f"[proto] scanStaticMemory results: {scan_results}", flush=True)
    except Exception as exc:
        print(f"[proto] scanStaticMemory failed: {exc}", flush=True)
    session.run(timeout=max(0.0, args.scan_seconds - first))
    try:
        print(f"[proto] stopStaticWatch: {session.invoke('stopStaticWatch')}",
              flush=True)
    except Exception as exc:
        print(f"[proto] stopStaticWatch failed: {exc}", flush=True)

    # Pull the helper's Java-layer license request and recover ClientIdentification.
    remote_req = HELPER_REQUEST_PATH
    try:
        req_bytes = dev.sync.read_bytes(remote_req)
        (out / "license_request.bin").write_bytes(req_bytes)
        license_requests.append(req_bytes)
        print(f"[proto] pulled license request ({len(req_bytes)} bytes)", flush=True)
    except Exception as exc:
        print(f"[proto] could not pull {remote_req}: {exc}", flush=True)

    client_id = None
    for raw in license_requests:
        try:
            client_id = extract_client_id(raw)
            (out / "client_id.bin").write_bytes(client_id)
            print(f"[proto] recovered ClientIdentification ({len(client_id)} bytes)",
                  flush=True)
            break
        except Exception as exc:
            print(f"[proto] extract_client_id failed on {len(raw)} bytes: {exc}",
                  flush=True)

    unique_candidates = []
    for raw, meta in rsa_candidates:
        if raw not in unique_candidates:
            unique_candidates.append(raw)
    candidates_dir = out / "candidates"
    candidates_dir.mkdir(exist_ok=True)
    for index, raw in enumerate(unique_candidates, 1):
        (candidates_dir / f"candidate-{index:03d}.bin").write_bytes(raw)

    cert_pub = None
    if client_id:
        try:
            cert_pub = _certificate_public_key(client_id)
            print(
                "[proto] certificate public key: "
                f"{cert_pub.size_in_bits()}-bit RSA" if cert_pub else
                "[proto] certificate is not RSA",
                flush=True,
            )
        except Exception as exc:
            print(f"[proto] could not parse certificate public key: {exc}",
                  flush=True)

    if client_id and unique_candidates:
        for index, raw in enumerate(unique_candidates, 1):
            try:
                key = RSA.import_key(raw)
            except Exception as exc:
                print(f"[proto] candidate {index} ({len(raw)} bytes): not RSA: {exc}",
                      flush=True)
                continue
            if not key.has_private():
                print(f"[proto] candidate {index} ({len(raw)} bytes): public key, skipped",
                      flush=True)
                continue
            if cert_pub is not None and (key.n != cert_pub.n or key.e != cert_pub.e):
                print(f"[proto] candidate {index} ({len(raw)} bytes): "
                      "valid private key but does not match certificate, skipped",
                      flush=True)
                continue
            try:
                wvd = build_wvd(DeviceIdentity(client_id=client_id, private_key=raw))
                loaded = Device.loads(wvd)
                assert loaded.private_key.has_private()
                assert cert_pub is None or loaded.private_key.n == cert_pub.n
                path = out / f"device-{index}.wvd"
                path.write_bytes(wvd)
                print(f"[proto] VALID .wvd written: {path} ({len(wvd)} bytes)",
                      flush=True)
                return 0
            except Exception as exc:
                print(f"[proto] candidate {index} did not build a .wvd: {exc}",
                      flush=True)
    else:
        print(
            "[proto] insufficient data: "
            f"client_id={'yes' if client_id else 'no'} "
            f"rsa_candidates={len(unique_candidates)}",
            flush=True,
        )
    (out / "logs.txt").write_text("\n".join(logs))
    return 1


if __name__ == "__main__":
    sys.exit(_main())
