"""Bounded JSON-RPC over HTTP or HTTPS."""
import http.client
import json
import math
import socket
import threading
import time
from urllib.parse import urlsplit

MAX_REQUEST = 1_048_576
MAX_RESPONSE = 17 * 1_048_576
MAX_JSON_NESTING = 64


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field")
        result[key] = value
    return result


def decode(raw):
    if not isinstance(raw, (str, bytes, bytearray)):
        raise ValueError("JSON input must be text")
    depth, quoted, escaped = 0, False, False
    for character in raw:
        code = ord(character) if isinstance(character, str) else character
        if quoted:
            if escaped:
                escaped = False
            elif code == 92:
                escaped = True
            elif code == 34:
                quoted = False
        elif code == 34:
            quoted = True
        elif code in (91, 123):
            depth += 1
            if depth > MAX_JSON_NESTING:
                raise ValueError("JSON nesting limit exceeded")
        elif code in (93, 125):
            depth -= 1
    def finite_float(text):
        value = float(text)
        if not math.isfinite(value):
            raise ValueError("nonfinite JSON number")
        return value
    try:
        return json.loads(raw, object_pairs_hook=_pairs,
                          parse_float=finite_float,
                          parse_constant=lambda value: (_ for _ in ()).throw(ValueError("nonfinite JSON")))
    except (RecursionError, OverflowError) as error:
        raise ValueError("JSON nesting limit exceeded") from error


def public_origin(url):
    if type(url) is not str or not url.isascii() or len(url) > 512 or any(
            ord(c) <= 32 or ord(c) == 127 or c == "\\" for c in url):
        raise ValueError("invalid public peer URL")
    parts = urlsplit(url)
    if (parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None
            or parts.password is not None or parts.path not in ("", "/") or parts.query or parts.fragment
            or parts.port == 0):
        raise ValueError("public peer must be an HTTP or HTTPS origin URL")
    return f"{parts.scheme}://{parts.netloc.lower()}"


def request(url, path, data, *, timeout=8, max_response=MAX_RESPONSE, max_request=MAX_REQUEST):
    """Bounded network I/O after connection, including slow headers and bodies.

    The OS DNS resolver cannot be interrupted here. Use configured IP addresses
    when a connection deadline must not depend on resolver behavior.
    """
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout must be a positive finite duration")
    if type(max_response) is not int or not 1 <= max_response <= MAX_RESPONSE:
        raise ValueError("invalid response limit")
    if type(max_request) is not int or not 1 <= max_request <= MAX_RESPONSE:
        raise ValueError("invalid request limit")
    parts = urlsplit(public_origin(url))
    connection = (http.client.HTTPSConnection(parts.hostname, parts.port, timeout=timeout)
                  if parts.scheme == "https" else http.client.HTTPConnection(parts.hostname, parts.port, timeout=timeout))
    deadline = time.monotonic() + timeout
    expired = threading.Event()
    timer = None
    response = None
    try:
        connection.connect()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("network request deadline exceeded while connecting")
        # Capture before getresponse: HTTP/1.0 may clear connection.sock while
        # the response file still retains the socket. Shutdown interrupts recv.
        connected_socket = connection.sock
        def interrupt():
            expired.set()
            try:
                connected_socket.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        timer = threading.Timer(remaining, interrupt)
        timer.name = "vanite-rpc-deadline"
        timer.daemon = True
        timer.start()
        headers = {"Accept": "application/json"}
        raw = None if data is None else canonical(data)
        if raw is not None:
            if len(raw) > max_request:
                raise ValueError("request too large")
            headers["Content-Type"] = "application/json"
        connection.request("GET" if data is None else "POST", path, body=raw, headers=headers)
        response = connection.getresponse()
        if response.status in (408, 429, 500, 502, 503, 504):
            raise ConnectionError(f"Endpoint temporarily unavailable (HTTP {response.status}).")
        if response.length is not None and response.length > max_response:
            raise ValueError("response too large")
        raw = response.read(max_response + 1)
        if len(raw) > max_response:
            raise ValueError("response too large")
        if response.length not in (None, 0):
            raise ValueError("malformed or incomplete HTTP response")
        value = decode(raw)
        if not isinstance(value, dict):
            raise ValueError("endpoint response must be a JSON object")
        if response.status != 200:
            raise ValueError(f"endpoint rejected request ({response.status}): {value.get('error', 'unknown error')}")
        if expired.is_set() or time.monotonic() >= deadline:
            raise TimeoutError("network request deadline exceeded")
        return value
    except (http.client.RemoteDisconnected, http.client.IncompleteRead) as error:
        raise ConnectionError("The connection closed before a complete response arrived.") from error
    except http.client.HTTPException as error:
        if expired.is_set():
            raise TimeoutError("network request deadline exceeded") from error
        raise ValueError("malformed or incomplete HTTP response") from error
    except (OSError, ValueError) as error:
        if expired.is_set():
            raise TimeoutError("network request deadline exceeded") from error
        raise
    finally:
        if timer is not None:
            timer.cancel()
            timer.join(timeout=1)
        if response is not None:
            response.close()
        connection.close()
