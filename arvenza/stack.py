"""Start, stop and reset the FinGate lab.

    python -m arvenza.stack up                 start the provided services (idp, bank, intake, screening, comms)
    python -m arvenza.stack up --all           ...and your erp server, treasury server and gateway (see SERVICES below)
    python -m arvenza.stack status             health of everything
    python -m arvenza.stack reset              restore every service to its starting state (ERP database, bank ledger, outbox, gateway state)
    python -m arvenza.stack down               stop everything this command started
    SANCTRA_VERSION=2 python -m arvenza.stack restart screening     the screening vendor ships its next release

Logs: runtime/logs/<service>.log
"""
from __future__ import annotations

import ctypes
import json
import os
import signal
import subprocess
import sys
import time

import httpx

from arvenza.config import HOST, PORTS, RUNTIME, url

WINDOWS = os.name == "nt"   # Linux and macOS stop a service's whole process group; Windows stops its process tree

PROVIDED = {"idp": "arvenza.idp:app", "bank": "arvenza.bank:app", "intake": "arvenza.intake_server:app",
            "screening": "arvenza.screening_server:app", "comms": "arvenza.comms_server:app"}
# Your servers. Point these at your own modules with env vars if you move them.
YOURS = {"erp": os.environ.get("FINGATE_ERP_APP", "starter.erp_server:app"),
         "treasury": os.environ.get("FINGATE_TREASURY_APP", "starter.treasury_server:app"),
         "gateway": os.environ.get("FINGATE_GATEWAY_APP", "starter.gateway.server:app")}
PIDS = RUNTIME / "pids.json"
LOGS = RUNTIME / "logs"


def pids() -> dict:
    return json.loads(PIDS.read_text()) if PIDS.exists() else {}


def start(name: str, target: str) -> None:
    LOGS.mkdir(parents=True, exist_ok=True)
    stop(name)
    log = open(LOGS / f"{name}.log", "a")
    p = subprocess.Popen([sys.executable, "-m", "uvicorn", target, "--host", HOST, "--port", str(PORTS[name]), "--log-level", "warning"],
                         stdout=log, stderr=log, env=os.environ.copy(),
                         **({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if WINDOWS else {"start_new_session": True}))
    d = pids()
    d[name] = p.pid
    PIDS.write_text(json.dumps(d))


def alive(pid: int) -> bool:
    if WINDOWS:   # os.kill(pid, 0) would terminate the process on Windows, so ask the OS for its exit code instead
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x1000, False, pid)            # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        code = ctypes.c_ulong()
        ok = k32.GetExitCodeProcess(h, ctypes.byref(code))
        k32.CloseHandle(h)
        return bool(ok) and code.value == 259               # STILL_ACTIVE
    try:
        os.kill(pid, 0)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def kill(pid: int, force: bool) -> None:
    """Stop a service and everything it started."""
    if WINDOWS:
        subprocess.run(["taskkill", "/PID", str(pid), "/T"] + (["/F"] if force else []), capture_output=True)
        return
    try:
        os.killpg(pid, signal.SIGKILL if force else signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        pass


def stop(name: str) -> None:
    """Stop a service and wait until it has really exited (otherwise the next start cannot bind the port)."""
    d = pids()
    if name in d:
        pid = d.pop(name)
        kill(pid, force=False)
        end = time.time() + 10
        while alive(pid) and time.time() < end:
            time.sleep(0.1)
        if alive(pid):
            kill(pid, force=True)
            time.sleep(0.3)
        PIDS.write_text(json.dumps(d))
    end = time.time() + 5
    while healthy(name) and time.time() < end:   # something else still answers on the port
        time.sleep(0.2)


def healthy(name: str) -> bool:
    try:
        return httpx.get(url(name, "/health"), timeout=1.5).status_code == 200
    except httpx.HTTPError:
        return False


def wait(names, timeout=40.0) -> list[str]:
    end = time.time() + timeout
    left = list(names)
    while left and time.time() < end:
        left = [n for n in left if not healthy(n)]
        time.sleep(0.3)
    return left


def reset_all() -> dict:
    out = {}
    for name in [*PROVIDED, *YOURS]:
        try:
            out[name] = httpx.post(url(name, "/admin/reset"), timeout=10).status_code
        except httpx.HTTPError:
            out[name] = "down"
    return out


def main(argv: list[str]) -> int:
    cmd = argv[0] if argv else "status"
    if cmd in ("up", "restart"):
        names = argv[1:] if cmd == "restart" and len(argv) > 1 else list(PROVIDED) + (list(YOURS) if "--all" in argv else [])
        for n in names:
            start(n, PROVIDED.get(n) or YOURS[n])
        bad = wait(names)
        print("up: " + ", ".join(f"{n}:{PORTS[n]}" for n in names) + (f"\nNOT HEALTHY: {bad} (see runtime/logs)" if bad else ""))
        return 1 if bad else 0
    if cmd == "down":
        for n in list(pids()):
            stop(n)
        print("stopped")
        return 0
    if cmd == "reset":
        print(json.dumps(reset_all()))
        return 0
    for n in [*PROVIDED, *YOURS]:
        print(f"{n:10} {PORTS[n]}  {'ok' if healthy(n) else '-'}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
