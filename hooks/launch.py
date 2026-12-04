"""Find attacca-sidecar, downloading it on first use, and become it. Standard library only.

    python3 -I -S launch.py hook <session-start|prompt-submit|stop>
    python3 -I -S launch.py mcp

Everything the plugin does runs in the attacca-sidecar binary; Python only gets it there, because
Claude Code can run `python3` on every platform it supports. On POSIX the interpreter replaces
itself with the binary (exec), so it is gone a few milliseconds after it starts. The binary is, in
order: ATTACCA_SIDECAR_BIN; a development build in this repository's sidecar/target/release; or
the release asset for this plugin version, downloaded once into ${CLAUDE_PLUGIN_DATA}/bin.
"""

import os
import platform
import sys

PLUGIN_VERSION = "0.4.0"
RELEASE_URL = (
    "https://github.com/attacca-cc/attacca-claude-plugin/releases/download/"
    "v{version}/attacca-sidecar-{target}{ext}"
)
EXT = ".exe" if os.name == "nt" else ""
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def data_dir():
    return os.environ.get("CLAUDE_PLUGIN_DATA") or os.path.join(
        os.path.expanduser("~"), ".cache", "attacca-claude-plugin"
    )


def release_target():
    """The release asset suffix for this machine, or None when none is published for it."""
    system = {"Linux": "linux", "Darwin": "macos", "Windows": "windows"}.get(platform.system())
    arch = {"x86_64": "x86_64", "amd64": "x86_64", "arm64": "aarch64", "aarch64": "aarch64"}.get(
        platform.machine().lower()
    )
    return f"{system}-{arch}" if system and arch else None


def download(path):
    import urllib.request

    target = release_target()
    if target is None:
        raise RuntimeError(f"no sidecar binary for {platform.system()} {platform.machine()}; set ATTACCA_SIDECAR_BIN")
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    # The hook and the MCP server can both arrive here at session start: each writes its own file.
    tmp = f"{path}.{os.getpid()}.part"
    # shortcut: trusts HTTPS to github.com for integrity, no checksum; add a signed SHA256SUMS if releases move off GitHub.
    url = RELEASE_URL.format(version=PLUGIN_VERSION, target=target, ext=EXT)
    with urllib.request.urlopen(url, timeout=60) as response, open(tmp, "wb") as out:
        while chunk := response.read(1 << 16):
            out.write(chunk)
    os.chmod(tmp, 0o700)
    os.replace(tmp, path)


def binary(may_download):
    override = os.environ.get("ATTACCA_SIDECAR_BIN", "").strip()
    if override:
        return override
    dev = os.path.join(ROOT, "sidecar", "target", "release", "attacca-sidecar" + EXT)
    if os.path.isfile(dev):
        return dev
    path = os.path.join(data_dir(), "bin", f"attacca-sidecar-v{PLUGIN_VERSION}{EXT}")
    if not os.path.isfile(path):
        if not may_download:
            return None
        download(path)
    return path


def main():
    args = sys.argv[1:]
    # Session start and the MCP server may wait for a download; the per-turn hooks never do.
    may_download = args[:1] == ["mcp"] or args[:2] == ["hook", "session-start"]
    try:
        path = binary(may_download)
    except Exception as exc:  # noqa: BLE001 - fail open: a hook must never fail the prompt
        if os.environ.get("ATTACCA_DEBUG"):
            sys.stderr.write(f"[attacca] no sidecar binary: {exc}\n")
        return 0
    if path is None:
        return 0
    if os.name == "nt":
        # shortcut: Windows has no exec, so the interpreter stays for the binary's lifetime.
        import subprocess

        return subprocess.call([path] + args)
    os.execv(path, [path] + args)


if __name__ == "__main__":
    sys.exit(main())
