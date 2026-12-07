"""Manage the optional Desktop full node and its verified local connection."""
from collections import deque
from dataclasses import dataclass, replace
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import threading
from time import strftime

from . import transport
from .ownership import FileLease
from .sdk_mining import LOCAL_V3, PUBLIC_V3, SdkMiningNode, rpc_hash


def profile(network):
    if network == PUBLIC_V3:
        return "public-v3"
    if network == LOCAL_V3:
        return "local-v3"
    raise ValueError("The bundled node supports Vanite testnet v3.")


def binary_path():
    name = "vanite-node.exe" if os.name == "nt" else "vanite-node"
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent / "node" / name
    configured = os.environ.get("VANITE_NODE")
    return Path(configured).resolve() if configured else Path(__file__).resolve().parents[2] / "vanite-node" / "target" / "release" / name


@dataclass(frozen=True)
class NodeState:
    phase: str = "Stopped"
    note: str = "Start the node to download and validate the blockchain on this computer."
    height: int | None = None
    target: int | None = None
    peers: int | None = None
    url: str = ""

    @property
    def ready(self):
        return self.phase == "Synced"


def probe(node, network):
    head = node.tip()
    if rpc_hash(node.rpc("chain_getBlockHash", 0)) != network.chain_id:
        raise ValueError("The local RPC returned a different genesis.")
    health = node.rpc("system_health")
    sync = node.rpc("system_syncState")
    peers, syncing = health["peers"], health["isSyncing"]
    height, highest = head["height"], sync["highestBlock"]
    if type(peers) is not int or peers < 0 or type(syncing) is not bool or type(highest) is not int or highest < 0:
        raise ValueError("The local node returned invalid sync information.")
    target = max(height, highest)
    if network == PUBLIC_V3 and not peers:
        phase, note = "Finding peers", "Connecting to the public testnet."
    elif syncing or height < target or (network == PUBLIC_V3 and height == 0):
        phase, note = "Syncing", "Downloading and validating blocks."
    else:
        phase, note = "Synced", "The local chain is ready for wallet requests and solo work."
    return NodeState(phase, note, height, target, peers, node.url)


def _probe_request(url, path, data, **kwargs):
    return transport.request(url, path, data, **{**kwargs, "timeout": 2})


def _stdio(name, mode):
    stream = getattr(sys, name, None)
    if stream is not None:
        return stream.buffer
    # PyInstaller windowed applications can have redirected OS handles but no Python streams.
    import ctypes
    import msvcrt
    from ctypes import wintypes
    get_handle = ctypes.windll.kernel32.GetStdHandle
    get_handle.restype = wintypes.HANDLE
    handle = get_handle(-10 if name == "stdin" else -11)
    flags = os.O_BINARY | (os.O_RDONLY if mode == "rb" else os.O_WRONLY)
    return os.fdopen(msvcrt.open_osfhandle(handle, flags), mode, buffering=0)


def _stop_child(child):
    if child.poll() is not None:
        return
    if os.name == "nt":
        import ctypes
        kernel = ctypes.windll.kernel32
        # This dedicated helper attaches only to its own child's hidden console.
        kernel.FreeConsole()
        if kernel.AttachConsole(child.pid):
            kernel.SetConsoleCtrlHandler(None, True)
            kernel.GenerateConsoleCtrlEvent(0, 0)
    else:
        child.terminate()
    try:
        child.wait(timeout=20)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait()


def supervise(chain, directory):
    """A closed Desktop pipe also shuts down the node if the GUI crashes."""
    if chain not in ("local-v3", "public-v3"):
        raise ValueError("Unknown Desktop chain.")
    control, output = _stdio("stdin", "rb"), _stdio("stdout", "wb")
    directory = Path(directory).resolve()
    try:
        with FileLease(directory / "desktop-node", busy_message="Another Desktop is using this node data folder."):
            flags = {}
            if os.name == "nt":
                startup = subprocess.STARTUPINFO()
                startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                startup.wShowWindow = 0
                flags = {"creationflags": subprocess.CREATE_NEW_CONSOLE, "startupinfo": startup}
            with socket.socket() as reservation:
                reservation.bind(("127.0.0.1", 0))
                port = reservation.getsockname()[1]
            args = [str(binary_path()), "--chain", chain, "--base-path", str(directory), "--database", "paritydb",
                    "--sync", "full", "--experimental-rpc-endpoint", f"listen-addr=127.0.0.1:{port},cors=http://localhost",
                    "--port", "0", "--no-mdns", "--no-prometheus", "--no-telemetry"]
            child = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT, **flags)
            try:
                output.write(f"Desktop RPC http://127.0.0.1:{port}\n".encode())
                output.flush()
                stop = threading.Event()

                def watch_parent():
                    try:
                        os.read(control.fileno(), 1)
                    finally:
                        stop.set()

                threading.Thread(target=watch_parent, daemon=True).start()
                while child.poll() is None and not stop.wait(.25):
                    pass
            finally:
                _stop_child(child)
            return child.returncode
    except BrokenPipeError:
        return 0
    except (ValueError, OSError) as exc:
        output.write((str(exc) + "\n").encode("utf-8", "replace"))
        output.flush()
        return 1


class ManagedNode:
    def __init__(self, network, directory):
        self.network, self.directory = network, Path(directory)
        self.state = NodeState()
        self.lock = threading.Lock()
        self.lines = deque(maxlen=80)
        self.activity = deque(maxlen=30)
        self.thread = self.host = None
        self.stopping = threading.Event()

    @property
    def running(self):
        return self.thread is not None and self.thread.is_alive()

    def snapshot(self, *, detailed=True):
        with self.lock:
            return self.state, tuple(self.lines if detailed else self.activity)

    def _record(self, message):
        line = f"{strftime('%H:%M:%S')}  {message}"
        self.activity.append(line)
        self.lines.append(line)

    def start(self):
        if self.running:
            return
        if not binary_path().is_file():
            raise ValueError("The bundled node is missing. Extract the complete Desktop archive.")
        chain = profile(self.network)
        with self.lock:
            self.lines.clear()
            self.activity.clear()
            self.state = NodeState("Starting", "Opening the chain database.")
            self._record(f"Starting · {self.state.note}")
            self.stopping.clear()
        self.thread = threading.Thread(target=self._monitor, args=(chain,), name="desktop-node")
        self.thread.start()

    def stop(self):
        with self.lock:
            if self.running:
                self.stopping.set()
                self.state = replace(self.state, phase="Stopping", note="Saving the chain database.")
                if self.host and not self.host.stdin.closed:
                    self.host.stdin.close()

    def _monitor(self, chain):
        command = [sys.executable]
        if not getattr(sys, "frozen", False):
            command += ["-m", "vanite.desktop"]
        url = ""
        host = None
        reader = None
        failure = ""
        try:
            host = subprocess.Popen(command + ["--node-host", chain, str(self.directory)], stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            with self.lock:
                self.host = host
                if self.stopping.is_set():
                    host.stdin.close()

            def read_logs():
                nonlocal url
                for raw in host.stdout:
                    line = re.sub(r"\x1b\[[0-9;]*m", "", raw.decode("utf-8", "replace")).strip()
                    if not line:
                        continue
                    with self.lock:
                        self.lines.append(line[:1000])
                    match = re.fullmatch(r"Desktop RPC (http://127\.0\.0\.1:\d+)", line)
                    if match:
                        url = match[1]

            reader = threading.Thread(target=read_logs, name="desktop-node-log", daemon=True)
            reader.start()
            checks = 0
            while host.poll() is None and not self.stopping.is_set():
                if url:
                    try:
                        view = probe(SdkMiningNode(url, self.network.chain_id, request=_probe_request), self.network)
                        checks = checks + 1 if view.ready else 0
                        if checks == 1:
                            view = replace(view, phase="Checking", note="Confirming the selected chain tip.")
                    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
                        checks = 0
                        view = NodeState("Checking", str(exc), url=url)
                    with self.lock:
                        if not self.stopping.is_set():
                            if view.phase != self.state.phase:
                                tip = f" · block {view.height:,}" if view.height is not None else ""
                                self._record(f"{view.phase}{tip} · {view.note}")
                            self.state = view
                self.stopping.wait(1.5)
            host.wait()
        except (OSError, ValueError) as exc:
            failure = str(exc)
        finally:
            if host:
                if not host.stdin.closed:
                    host.stdin.close()
                host.wait()
                if reader:
                    reader.join()
                host.stdout.close()
            with self.lock:
                self.host = None
                if self.stopping.is_set():
                    self.state = NodeState()
                    self._record("Stopped")
                else:
                    note = failure or f"The node process exited (code {host.returncode if host else 'unknown'}). See the node log."
                    self.state = NodeState("Stopped unexpectedly", note)
                    self._record(f"{self.state.phase} · {note}")
