"""WSGI frontend for the Vanite chain index and opt-in testnet faucet."""
from collections import OrderedDict
import ipaddress
import json
import logging
import os
import re
import threading
import time
from contextlib import closing
from http import HTTPStatus
from pathlib import Path
from urllib.parse import parse_qs

from . import data, network, pages
from .chain import Index, Node, UpstreamError, connect
from .faucet import ClaimError, Faucet, client_ip

STATIC = Path(__file__).with_name("static")
ASSETS = {"explorer.css":"text/css", "explorer.js":"text/javascript", "vanite.png":"image/png"}
SECTIONS = {"blocks", "transactions", "bounties"}
RECORDS = {"block", "tx", "address", "bounty"}


class Explorer:
    def __init__(self, index, faucet=None, *, proxied=False):
        self.index = index
        self.faucet = faucet
        self.proxied = proxied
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
        if path == "/network":
            selected = query.get("blocks", [str(network.DEFAULT_WINDOW)])
            if len(selected) != 1 or selected[0] not in {str(n) for n in network.WINDOWS}:
                raise data.PageError(400, "Choose a window of 60, 360 or 1,440 blocks.")
            values = network.statistics(db, meta["height"], int(selected[0]))
            values["hash"] = meta["hash"]
            return 200, values if api else pages.network_page(values, meta), []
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
                selected = query.get("status", ["all" if api else "open"])
                if len(selected) != 1 or selected[0] not in data.BOUNTY_FILTERS:
                    raise data.PageError(400, "Choose open, claimed, expired, refunded or all.")
                status = selected[0]
                if status == "open":
                    where, args = "t.height+t.lifetime>? AND t.status=?", (meta["height"], status)
                elif status == "all":
                    where, args = "", ()
                else:
                    where, args = "t.status=?", (status,)
                values = data.activity(db, before, where, args, source="bounty_openings")
                values["filter"] = status
            return 200, values if api else pages.listing(kind, values, meta), []
        if len(parts) == 2 and parts[0] in RECORDS:
            kind, value = parts
            if kind in ("address", "bounty"):
                self.allow_lookup(peer)
            record = data.lookup(db, self.index.node, kind, value, meta)
            return 200, record if api else pages.record(kind, record, meta), []
        raise data.PageError(404, "This page does not exist.")

    def faucet_page(self, env, path):
        if self.faucet is None:
            raise data.PageError(503, "This explorer has no faucet configured.")
        if path != "/faucet":
            match = re.fullmatch(r"/faucet/receipt/([0-9a-f]{32})", path)
            if not match:
                raise data.PageError(404, "This faucet page does not exist.")
            return 200, pages.faucet_receipt(self.faucet.receipt(match[1])), []
        state = self.faucet.info()
        ip = client_ip(env, self.proxied)
        now = int(time.time())
        token = self.faucet.token(ip, now)
        if env["REQUEST_METHOD"] != "POST":
            return 200, pages.faucet(state, token), []
        if env.get("CONTENT_TYPE", "").split(";")[0].strip() != "application/x-www-form-urlencoded":
            raise data.PageError(415, "Submit the receiving address through the faucet form.")
        size = env.get("CONTENT_LENGTH", "")
        if not size.isdecimal() or not 0 < int(size) <= 512:
            raise data.PageError(400, "Invalid faucet form size.")
        values = parse_qs(env["wsgi.input"].read(int(size)).decode("ascii"), strict_parsing=True,
                          max_num_fields=2, keep_blank_values=True)
        if set(values) != {"address", "token"} or any(len(v) != 1 for v in values.values()):
            raise data.PageError(400, "The faucet needs one receiving address.")
        if not self.faucet.valid_token(ip, values["token"][0], now):
            raise data.PageError(403, "Your faucet form expired or your connection changed. Reload the faucet and try again.")
        address = values["address"][0]
        try:
            ident = self.faucet.reserve(ip, address, now)
        except ClaimError as exc:
            headers = [("Retry-After", str(exc.retry))] if exc.retry else []
            return exc.code, pages.faucet(self.faucet.info(), token, recipient=address, error=str(exc),
                                          retry=now + exc.retry if exc.retry else None, receipt=exc.receipt), headers
        return 303, "", [("Location", "/faucet/receipt/" + ident)]

    def __call__(self, env, start):
        path = env["PATH_INFO"]
        api = path == "/api" or path.startswith("/api/") or path in ("/readyz","/healthz")
        code, extra, cache = 200, [], "no-store"
        content_type = "application/json" if api else "text/html"
        try:
            methods = ("GET", "HEAD", "POST") if path == "/faucet" else ("GET", "HEAD")
            if env["REQUEST_METHOD"] not in methods:
                extra.append(("Allow",", ".join(methods)))
                raise data.PageError(405, "This page does not accept that request method.")
            if len(path) > 160 or len(env.get("QUERY_STRING","")) > 260:
                raise data.PageError(400, "The requested URL is too long.")
            if path.startswith("/assets/") and path[8:] in ASSETS:
                name = path[8:]
                body, content_type, cache = (STATIC/name).read_bytes(), ASSETS[name], "public, max-age=300"
            elif path == "/healthz":
                body = {"service":"vanite-explorer","up":True}
            elif path == "/faucet" or path.startswith("/faucet/"):
                code, body, extra = self.faucet_page(env, path)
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
    faucet_db = os.getenv("VANITE_FAUCET_DB")
    app = Explorer(index, Faucet(Path(faucet_db)) if faucet_db else None, proxied=bool(proxy))
    serve(app, host=os.getenv("VANITE_BIND","127.0.0.1"), port=int(os.getenv("PORT","8080")),
          threads=6, connection_limit=96, channel_timeout=20, max_request_header_size=12288,
          max_request_body_size=1024, ident="Vanite Explorer", **options)


if __name__ == "__main__":
    main()
