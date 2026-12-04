"""Read-only WSGI frontend for the Vanite chain index."""
from collections import OrderedDict
import ipaddress
import json
import logging
import os
import threading
import time
from contextlib import closing
from http import HTTPStatus
from pathlib import Path
from urllib.parse import parse_qs

from . import data, pages
from .chain import Index, Node, UpstreamError, connect

STATIC = Path(__file__).with_name("static")
ASSETS = {"explorer.css":"text/css", "explorer.js":"text/javascript", "vanite.png":"image/png"}
SECTIONS = {"blocks", "transactions", "bounties"}
RECORDS = {"block", "tx", "address", "bounty"}


class Explorer:
    def __init__(self, index):
        self.index = index
        self.clients = OrderedDict()
        self.lock = threading.Lock()

    def allow_lookup(self, peer):
        try:
            ip = ipaddress.ip_address(peer)
            ip = getattr(ip, 'ipv4_mapped', None) or ip
            key = str(ipaddress.ip_network((ip, 64), strict=False)) if ip.version == 6 else str(ip)
        except ValueError:
            key = "unknown"
        with self.lock:
            now = time.monotonic()
            while self.clients and next(iter(self.clients.values()))[1] <= now - 60:
                self.clients.popitem(last=False)
            if key not in self.clients and len(self.clients) >= 4096:
                raise data.PageError(429, "Lookup capacity is busy. Try again shortly.")
            credit, last = self.clients.pop(key, (6, now))
            credit = min(6, credit + (now - last) / 4)
            self.clients[key] = (max(0, credit - 1) if credit >= 1 else credit, now)
            if credit < 1:
                raise data.PageError(429, "Your lookup limit was reached. Try again shortly.")

    def route(self, db, path, query, api, peer):
        meta = data.state(db)
        parts = path.strip("/").split("/")
        if path in ("/readyz", "/status"):
            ready = meta["status"] == "Live"
            return (503 if path == "/readyz" and not ready else 200), meta, []
        if path == "/":
            overview = data.overview(db, meta)
            return 200, overview if api else pages.overview(overview), []
        if path == "/search":
            value = query.get("q", [""])[0]
            if len(value) > 80:
                raise data.PageError(400, "The search term is too long.")
            matches = data.search(db, value)
            if api:
                return 200, {"matches":[{"type":name,"url":url} for name,url in matches]}, []
            if len(matches) == 1:
                return 303, "", [("Location", matches[0][1])]
            choices = "".join("<li>" + pages.link(url,name) + "</li>" for name,url in matches)
            return 200, pages.layout("Search results", '<p class="longid">'+pages.e(value)+'</p><ul class="choices">'+choices+'</ul>', meta=meta,query=value), []
        if len(parts) == 1 and parts[0] in SECTIONS:
            kind, before = parts[0], query.get("before", [""])[0]
            if kind == "blocks":
                values = data.block_page(db, before)
            elif kind == "transactions":
                values = data.activity(db, before)
            else:
                values = data.activity(db, before, where="t.kind='Open bounty'")
            return 200, values if api else pages.listing(kind, values, meta), []
        if len(parts) == 2 and parts[0] in RECORDS:
            kind, value = parts
            if kind in ("address", "bounty"):
                self.allow_lookup(peer)
            record = data.lookup(db, self.index.node, kind, value, meta)
            return 200, record if api else pages.record(kind, record, meta), []
        raise data.PageError(404, "This page does not exist.")

    def __call__(self, env, start):
        path = env["PATH_INFO"]
        api = path == "/api" or path.startswith("/api/") or path in ("/readyz","/healthz")
        code, extra, cache = 200, [], "no-store"
        content_type = "application/json" if api else "text/html"
        try:
            if env["REQUEST_METHOD"] not in ("GET", "HEAD"):
                extra.append(("Allow","GET, HEAD"))
                raise data.PageError(405, "This explorer accepts read-only requests.")
            if len(path) > 160 or len(env.get("QUERY_STRING","")) > 260:
                raise data.PageError(400, "The requested URL is too long.")
            if path.startswith("/assets/") and path[8:] in ASSETS:
                name = path[8:]
                body, content_type, cache = (STATIC/name).read_bytes(), ASSETS[name], "public, max-age=300"
            elif path == "/healthz":
                body = {"service":"vanite-explorer","up":True}
            else:
                if api and path.startswith("/api"):
                    path = path[4:] or "/"
                with closing(connect(self.index.path)) as db:
                    db.execute("PRAGMA query_only=ON")
                    db.execute("BEGIN")
                    code, body, extra = self.route(db, path, parse_qs(env.get("QUERY_STRING",""),max_num_fields=8), api, env.get("REMOTE_ADDR", ""))
        except (data.PageError, UpstreamError, ValueError) as exc:
            code = exc.code if isinstance(exc,data.PageError) else 503 if isinstance(exc,UpstreamError) else 400
            message = str(exc) if isinstance(exc,(data.PageError,UpstreamError)) else "Invalid request."
            if code in (429, 503):
                extra.append(("Retry-After","8"))
            body = {"error":message} if api else pages.layout(HTTPStatus(code).phrase,
                     '<p class="notice">'+pages.e(message)+'</p>'+pages.link("/","Back to overview","view"))
        except Exception:
            logging.exception("Explorer request failed")
            code = 500
            body = {"error":"The explorer could not complete this request."} if api else pages.layout("Request failed",'<p>Please try again shortly.</p>')
        if isinstance(body, (dict,list)):
            body = json.dumps(body, ensure_ascii=False, separators=(",",":")).encode("utf-8")
            content_type = "application/json"
        elif isinstance(body, str):
            body = body.encode("utf-8")
        headers = [("Content-Type",content_type + ("" if content_type == "image/png" else "; charset=utf-8")),
                   ("Content-Length",str(len(body))),("Cache-Control",cache),("X-Content-Type-Options","nosniff"),
                   ("Referrer-Policy","same-origin"),("X-Frame-Options","DENY"),
                   ("Content-Security-Policy","default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")]
        start(f"{code} {HTTPStatus(code).phrase}", headers+extra)
        return [b"" if env["REQUEST_METHOD"]=="HEAD" else body]


def main():
    from waitress import serve
    path = Path(os.getenv("VANITE_INDEX", "index-v3.sqlite3"))
    path.parent.mkdir(parents=True, exist_ok=True)
    index = Index(path, Node(os.getenv("VANITE_RPC","http://127.0.0.1:9946")))
    threading.Thread(target=index.run, name="chain-index", daemon=True).start()
    proxy = os.getenv("VANITE_TRUSTED_PROXY")
    options = {}
    if proxy:
        options.update(trusted_proxy=str(ipaddress.ip_address(proxy)), trusted_proxy_count=1,
                       trusted_proxy_headers={"x-forwarded-for"})
    serve(Explorer(index), host=os.getenv("VANITE_BIND","127.0.0.1"), port=int(os.getenv("PORT","8080")),
          threads=6, connection_limit=96, channel_timeout=20, max_request_header_size=12288,
          max_request_body_size=1024, ident="Vanite Explorer", **options)


if __name__ == "__main__":
    main()
