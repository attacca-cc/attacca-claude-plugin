"""Talk to attacca-sidecar, the process that holds the plugin's Zyris connection. Stdlib only.

The hooks and the MCP server are short-lived Python processes; the sidecar is the one long-lived
process that owns the websocket and the `zc_` credential. It writes `<data>/sidecar.json`
(`{port, token, pid, server}`) and answers one JSON line per TCP connection on 127.0.0.1. When no
sidecar answers, `SidecarClient` starts one: from `ATTACCA_SIDECAR_BIN`, a development build in the
plugin's own `sidecar/target/release`, or the release binary for this plugin version, downloaded
once into `<data>/bin`.
"""

from __future__ import annotations

import json
import os
import platform
import socket
import subprocess
import sys
import time
import urllib.request

PLUGIN_VERSION = "0.4.0"
RELEASE_URL = (
    "https://github.com/attacca-cc/attacca-claude-plugin/releases/download/"
    "v{version}/attacca-sidecar-{target}{ext}"
)
MAX_ANSWER_BYTES = 4 << 20


class SidecarError(Exception):
    """The sidecar answered with an error, or could not be reached at all."""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def zyris_url(attacca_url: str) -> str:
    """`https://attacca.cc/api` -> `wss://attacca.cc/api/zyris/v1/ws` (http -> ws for local dev)."""
    base = attacca_url.strip().rstrip("/")
    if base.startswith("https://"):
        base = "wss://" + base[len("https://"):]
    elif base.startswith("http://"):
        base = "ws://" + base[len("http://"):]
    return base + "/zyris/v1/ws"


def release_target():
    """The release asset suffix for this machine, or None when no binary is published for it."""
    system = {"Linux": "linux", "Darwin": "macos", "Windows": "windows"}.get(platform.system())
    machine = platform.machine().lower()
    arch = {"x86_64": "x86_64", "amd64": "x86_64", "arm64": "aarch64", "aarch64": "aarch64"}.get(machine)
    if not system or not arch:
        return None
    return f"{system}-{arch}"


class SidecarClient:
    def __init__(self, attacca_url: str, data_dir: str, plugin_root: str = "", env=None):
        self.server = zyris_url(attacca_url)
        self.data_dir = data_dir
        self.plugin_root = plugin_root
        self.env = os.environ if env is None else env

    # -- calls -------------------------------------------------------------------------------

    def call(self, method: str, params=None, timeout: float = 10.0, start: bool = True):
        """One request. Starts the sidecar when none answers and `start` is set."""
        info = self._info()
        try:
            if info is None:
                raise ConnectionRefusedError("no sidecar.json")
            return self._send(info, method, params, timeout)
        except (OSError, ValueError) as exc:
            if not start:
                raise SidecarError("unreachable", str(exc)) from exc
        info = self.start(deadline=time.monotonic() + timeout)
        return self._send(info, method, params, timeout)

    def _send(self, info, method, params, timeout):
        request = {"token": info["token"], "method": method, "params": params or {}}
        with socket.create_connection(("127.0.0.1", int(info["port"])), timeout=timeout) as sock:
            sock.settimeout(timeout)
            sock.sendall((json.dumps(request) + "\n").encode("utf-8"))
            chunks, size = [], 0
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                chunks.append(chunk)
                size += len(chunk)
                if chunk.endswith(b"\n") or size > MAX_ANSWER_BYTES:
                    break
        answer = json.loads(b"".join(chunks).decode("utf-8"))
        if not isinstance(answer, dict):
            raise ValueError("sidecar answer is not an object")
        if "error" in answer:
            error = answer["error"] if isinstance(answer["error"], dict) else {}
            raise SidecarError(str(error.get("code", "error")), str(error.get("message", "")))
        return answer.get("result")

    def _info(self):
        try:
            with open(os.path.join(self.data_dir, "sidecar.json"), encoding="utf-8") as handle:
                info = json.load(handle)
        except (OSError, ValueError):
            return None
        # A sidecar for another server (the user changed attacca_url) is not ours to use.
        if not isinstance(info, dict) or info.get("server") != self.server:
            return None
        return info

    # -- starting one ----------------------------------------------------------------------------

    def start(self, deadline: float):
        binary = self.binary()
        os.makedirs(self.data_dir, mode=0o700, exist_ok=True)
        try:
            os.remove(os.path.join(self.data_dir, "sidecar.json"))
        except OSError:
            pass
        kwargs = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "close_fds": True,
        }
        if sys.platform == "win32":
            kwargs["creationflags"] = 0x00000008 | 0x00000200  # DETACHED_PROCESS | NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True  # outlive the hook that started it
        subprocess.Popen([binary, "--server", self.server, "--data", self.data_dir], **kwargs)
        while time.monotonic() < deadline:
            info = self._info()
            if info is not None:
                return info
            time.sleep(0.05)
        raise SidecarError("unreachable", "the sidecar did not start in time")

    def binary(self) -> str:
        override = self.env.get("ATTACCA_SIDECAR_BIN", "").strip()
        if override:
            return override
        ext = ".exe" if sys.platform == "win32" else ""
        if self.plugin_root:
            dev = os.path.join(self.plugin_root, "sidecar", "target", "release", "attacca-sidecar" + ext)
            if os.path.isfile(dev):
                return dev
        path = os.path.join(self.data_dir, "bin", f"attacca-sidecar-v{PLUGIN_VERSION}{ext}")
        if not os.path.isfile(path):
            self.download(path, ext)
        return path

    def download(self, path: str, ext: str) -> None:
        target = release_target()
        if target is None:
            raise SidecarError(
                "unsupported_platform",
                f"no sidecar binary for {platform.system()} {platform.machine()}; set ATTACCA_SIDECAR_BIN",
            )
        url = RELEASE_URL.format(version=PLUGIN_VERSION, target=target, ext=ext)
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        tmp = path + ".part"
        # shortcut: trusts HTTPS to github.com for integrity, no checksum; add a signed SHA256SUMS if releases move off GitHub.
        with urllib.request.urlopen(url, timeout=60) as response, open(tmp, "wb") as out:
            while True:
                chunk = response.read(1 << 16)
                if not chunk:
                    break
                out.write(chunk)
        os.chmod(tmp, 0o700)
        os.replace(tmp, path)
