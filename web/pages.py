"""Server-rendered, shareable explorer pages. Search and navigation also work without JS."""
import hashlib
import math
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from html import escape
from pathlib import Path
from urllib.parse import urlencode
from vanite.sdk_mining import PUBLIC_V3, V3_NETWORK
from .data import BOUNTY_FILTERS
from .network import WINDOWS

NETWORK_LABEL = "Public testnet v3" if V3_NETWORK == PUBLIC_V3 else "Local testnet v3"
STATIC = Path(__file__).with_name("static")
ASSET_VERSIONS = {name: hashlib.sha256((STATIC / name).read_bytes()).hexdigest()[:12]
                  for name in ("explorer.css", "explorer.js")}


def e(value):
    return escape(str(value), quote=True)


def link(url, label, cls=""):
    return f'<a href="{e(url)}" class="{e(cls)}">{e(label)}</a>'


def identifier(value, kind=None, full=False):
    if not value:
        return "—"
    label = value if full else value[:9] + "…" + value[-6:]
    tag = f'<code title="{e(value)}">{e(label)}</code>'
    return f'<a href="/{kind}/{e(value)}">{tag}</a>' if kind else tag


def coins(value):
    if value is None:
        return "—"
    whole, fraction = divmod(int(value), 100000000)
    return f"{whole:,}" + (f".{fraction:08d}".rstrip("0") if fraction else "")


def blocklink(n):
    return link("/block/" + str(n), f"#{n:,}", "number")


def clock(stamp):
    d = datetime.fromtimestamp(stamp, timezone.utc)
    return f'<time datetime="{d.isoformat()}" title="{d:%Y-%m-%d %H:%M:%S} UTC">{d:%b %d, %H:%M:%S} UTC</time>'


def table(headers, values, empty, *, keep_headers=False):
    if not values and not keep_headers:
        return f'<p class="empty">{e(empty)}</p>'
    head = "".join(f'<th scope="col">{e(x)}</th>' for x in headers)
    body = "".join("<tr>" + "".join("<td>" + x + "</td>" for x in row) + "</tr>" for row in values)
    if not body:
        body = f'<tr><td class="empty" colspan="{len(headers)}">{e(empty)}</td></tr>'
    return f'<div class="scrolltable" tabindex="0" role="region" aria-label="{e(headers[0])} table"><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>'


def blocktable(items):
    return table(["Height","Block hash","Miner","Transactions","Time"],
                 [(blocklink(b["height"]), identifier(b["hash"], "block"), identifier(b["miner"], "address"),
                   e(b["tx_count"]), clock(b["stamp"])) for b in items], "No blocks indexed yet.")


def txtable(items):
    return table(["Transaction","Action","Block","Sender","Amount"],
                 [(identifier(t["hash"], "tx"), e(t["kind"]), blocklink(t["height"]), identifier(t["sender"], "address"),
                   coins(t["amount"]) + " VNTE" if t["amount"] is not None else "—") for t in items],
                 "No transactions in this selection.")


def details(pairs):
    return '<dl class="details">' + "".join(f"<div><dt>{e(label)}</dt><dd>{value}</dd></div>" for label,value in pairs) + "</dl>"


def section(title, content, more=None):
    action = link(*more, cls="view") if more else ""
    return f'<section class="sheet"><div class="section-head"><h2>{e(title)}</h2>{action}</div>{content}</section>'


def layout(title, body, selected="", meta=None, live=False, query=""):
    nav = "".join(f'<a href="{url}"' + (' aria-current="page"' if key == selected else "") + f'>{name}</a>'
                  for key,url,name in [("overview","/","Overview"),("network","/network","Network"),("blocks","/blocks","Blocks"),
                                       ("transactions","/transactions","Transactions"),("bounties","/bounties","Bounties"),
                                       ("faucet","/faucet","Faucet")])
    status = meta["status"] if meta else "Testnet"
    status_css = "online" if status == "Live" else "pending"
    return f'''<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="theme-color" content="#091a29">
<meta name="description" content="Explore blocks, transactions, VNTE addresses and vanity bounties on Vanite {NETWORK_LABEL.lower()}.">
<link rel="icon" href="/assets/vanite.png"><link rel="stylesheet" href="/assets/explorer.css?v={ASSET_VERSIONS['explorer.css']}"><script defer src="/assets/explorer.js?v={ASSET_VERSIONS['explorer.js']}"></script>
<title>{e(title)} · Vanite Explorer</title></head><body><a class="skip" href="#main">Skip to content</a>
<header><div class="wrap mast"><a class="brand" href="/"><span class="mark" aria-hidden="true"></span>Vanite <span class="brand-sub">Explorer</span></a>
<nav aria-label="Main navigation">{nav}</nav><span class="net-tag">{NETWORK_LABEL}</span></div></header>
<main id="main" class="wrap"><div class="heading"><h1>{e(title)}</h1>
<form action="/search" role="search"><label for="q">Search the chain</label><div class="search"><input id="q" name="q" type="search" placeholder="Block, transaction, address or bounty" value="{e(query)}" required maxlength="80" spellcheck="false" autocomplete="off"><button>Search</button></div></form></div>
<div id="content"{' data-live="true"' if live else ''}>{body}</div></main>
<footer><div class="wrap foot"><span>Vanite <b>/</b> {NETWORK_LABEL}</span><span id="network-state" class="{status_css}">{e(status)}</span>
<a href="https://vanite.org/">Project website</a><a href="https://github.com/Vanite-VNTE/vanite-tools">Source on GitHub</a></div></footer></body></html>'''


def metrics(items):
    return '<dl class="metrics">' + "".join(f'<div><dt>{e(k)}</dt><dd>{v}</dd></div>' for k,v in items) + '</dl>'


def faucet(state, token, *, recipient="", error="", receipt=None, retry=None):
    active = state["online"] and state["funded"] and bool(token)
    hint = ""
    if not state["online"]:
        hint = "The faucet is connecting to its node. Check back shortly."
    elif not state["funded"]:
        hint = "Waiting for funding. Refresh this page after the faucet is topped up."
    feedback = ""
    if error:
        message = e(error)
        if retry:
            message += " You can claim again at " + clock(retry) + "."
        if receipt:
            message += " " + link("/faucet/receipt/" + receipt, "View your claim")
        feedback = f'<p id="claim-error" class="notice" role="alert">{message}</p>'
    form = f'''<form class="claim-form" method="post" action="/faucet">
<p id="claim-limit">Claim <strong>100 test VNTE</strong> once every 24 hours per IP address. The faucet pays the transaction fee.</p>
<label for="recipient">Your Vanite receiving address</label>
<input id="recipient" name="address" value="{e(recipient)}" required minlength="42" maxlength="42" pattern="0x[0-9a-fA-F]{{40}}" autocomplete="off" autocapitalize="none" spellcheck="false" placeholder="0x…" aria-describedby="claim-limit{' claim-error' if error else ''}">
<input type="hidden" name="token" value="{e(token)}">
{feedback}{'<p class="notice" role="status">'+e(hint)+'</p>' if hint else ''}
<button type="submit"{'' if active else ' disabled'}>Claim 100 test VNTE</button></form>'''
    funding = details([("Faucet balance", coins(state["balance"]) + " test VNTE"),
                       ("Funding address", identifier(state["address"], "address", full=True))])
    return layout("Testnet faucet", section("Request test VNTE", form) + section("Fund the faucet", funding), "faucet")


def faucet_receipt(claim):
    status = claim["status"]
    messages = {"queued": "Your request is queued for the faucet.",
                "signed": "Your transfer is pending confirmation on the testnet.",
                "paid": "The faucet sent 100 test VNTE to your address.",
                "failed": "The payout did not complete. You can make a new claim."}
    fields = [("Receiving address", identifier(claim["recipient"], "address", full=True)),
              ("Payout", "100 test VNTE")]
    if claim["txid"] and status == "paid":
        fields.append(("Transaction", identifier(claim["txid"], "tx", full=True)))
    if status == "paid":
        fields.append(("Next claim", clock(claim["finished"] + 86400)))
    target = "/faucet/receipt/" + claim["id"]
    action = (link(target, "Refresh claim status", "view") if status in ("queued", "signed") else
              link("/faucet", "Back to faucet", "view"))
    body = '<p role="status">' + e(messages[status]) + '</p>' + details(fields) + action
    return layout("Faucet claim", section("Claim status", '<div class="claim-result">' + body + '</div>'), "faucet")


def overview(data):
    meta, points = data["network"], data["intervals"]
    mean = sum(p["seconds"] for p in points) / len(points) if points else None
    mean_label = f"{mean:.1f} s" if mean is not None else "—"
    stats = metrics([("Indexed height",blocklink(meta["height"])), ("Total issuance",coins(meta["issuance"]["total_issuance"])+' <small>VNTE</small>'),
                     ("Indexed transactions",f'{data["transaction_count"]:,}'),("Connected peers",str(meta["peers"]))])
    if points:
        ceiling = max(60, math.ceil(max(p["seconds"] for p in points)/60)*60)
        bars = []
        for p in points:
            level = max(1, min(20, round(p["seconds"] * 20 / ceiling)))
            label = f'Block {p["height"]:,} · {p["seconds"]} seconds'
            bars.append(f'<a class="bar h{level}" href="/block/{p["height"]}" title="{e(label)}" aria-label="{e(label)}"></a>')
        graph = f'<div class="plot"><div class="axis"><span>{ceiling} s</span><span>{ceiling//2} s</span><span>0 s</span></div><div class="bars">{"".join(bars)}</div></div><div class="range"><span>#{points[0]["height"]:,}</span><span>#{points[-1]["height"]:,}</span></div>'
    else:
        graph = '<p>Block intervals will appear after the next block.</p>'
    chart = f'''<section class="chart"><div class="chart-text"><h2>Block intervals</h2>
<strong>{mean_label}</strong><p>Average over {len(points)} intervals<br> Target interval 60 s</p></div><div class="graph">{graph}</div></section>'''
    badge = f'<p class="chain-status"><span class="dot {"on" if meta["status"] == "Live" else ""}"></span>{e(meta["status"])} · Node height {meta["node_height"]:,} · Checked {clock(meta["checked"])}</p>'
    body = badge + stats + chart + section("Latest blocks",blocktable(data["blocks"]),("/blocks","All blocks"))
    body += section("Latest transactions",txtable(data["transactions"]),("/transactions","All transactions"))
    return layout("Chain overview", body, "overview", meta, live=True)


def hash_measure(value, *, rate=False, scale_for=None):
    if value is None:
        return "—"
    number = Decimal(str(value))
    magnitude = number if scale_for is None else Decimal(str(scale_for))
    for prefix in ("", "k", "M", "G", "T", "P", "E", "Z", "Y", "R", "Q"):
        if magnitude < Decimal("999.995") or prefix == "Q":
            rounded = number.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            return f"{rounded:,.2f} {prefix}H" + ("/s" if rate else "")
        number /= 1000
        magnitude /= 1000


def network_chart(samples, key, title):
    rate = key == "hashrate"
    values = [sample[key] for sample in samples]
    bottom, top = min(values), max(values)
    margin = max((top - bottom) * .08, top * .02)
    low, high = max(0, bottom - margin), top + margin
    start, end = samples[0]["start_time"], samples[-1]["end_time"]
    trace, targets = [], []
    x = 0
    for sample in samples:
        next_x = 600 * (sample["end_time"] - start) / (end - start)
        y = 160 * (high - sample[key]) / (high - low)
        trace.append((f"M0 {y:.3f}" if not trace else f"V{y:.3f}") + f"H{next_x:.3f}")
        label = f'#{sample["from_height"]:,}–#{sample["to_height"]:,} · {hash_measure(sample[key], rate=rate)}'
        targets.append(f'<rect x="{x:.3f}" y="0" width="{next_x-x:.3f}" height="160"><title>{e(label)}</title></rect>')
        x = next_x
    axis = "".join(f"<span>{hash_measure(v, rate=rate, scale_for=high)}</span>" for v in (high, (high + low) / 2, low))
    def tick(stamp):
        date = datetime.fromtimestamp(stamp, timezone.utc)
        label = date.strftime("%H:%M:%S" if end - start < 120 else "%b %d %H:%M")
        return f'<time datetime="{date.isoformat()}">{label}</time>'
    desc = f'{title} ranges from {hash_measure(bottom, rate=rate)} to {hash_measure(top, rate=rate)}.'
    return f'''<figure class="trend"><figcaption id="{key}-title">{title}</figcaption>
<div class="trend-plot"><div class="trend-axis" aria-hidden="true">{axis}</div>
<svg viewBox="0 0 600 160" preserveAspectRatio="none" role="img" aria-labelledby="{key}-title {key}-desc">
<desc id="{key}-desc">{desc}</desc><path class="trend-grid" d="M0 0H600 M0 80H600 M0 160H600"/>
<path class="trend-line" d="{"".join(trace)}"/><g class="trend-targets">{"".join(targets)}</g></svg>
<div class="trend-times">{tick(start)}{tick(end)}</div></div></figure>'''


def network_page(values, meta):
    nav = "".join(f'<a href="/network?blocks={n}"' + (' aria-current="true"' if n == values["window"] else "")
                  + f'>{n:,}</a>' for n in WINDOWS)
    controls = f'<div class="network-windows" role="group" aria-label="Block window"><span>Block window</span>{nav}</div>'
    status = f'<p class="chain-status">{e(meta["status"])} · Indexed through {blocklink(meta["height"])} · {clock(values["end_time"])}</p>'
    count = values["block_count"]
    stats = metrics([("Average network hashrate", hash_measure(values["hashrate"], rate=True)),
                     ("Next block difficulty", hash_measure(values["next_difficulty"])),
                     ("Average difficulty", hash_measure(values["mean_difficulty"])),
                     ("Average block time", f'{values["elapsed_seconds"] / count:,.2f} s' if count else "—")])
    body = '<div class="network-toolbar">' + status + controls + '</div>' + stats
    if not count:
        body += '<p class="notice">Network averages and charts begin with the first mined block.</p>'
        return layout("Network", body, "network", meta, live=True)
    size = values["blocks_per_sample"]
    grouping = "Each point covers one block." if size == 1 else f"Each point covers up to {size} consecutive blocks."
    body += (f'<p class="caption">Based on {count:,} canonical block{"s" if count != 1 else ""}. {grouping} '
             'Hashrate is total block work divided by elapsed time. Chart times are UTC.</p>')
    samples = values["samples"]
    body += ('<div class="network-charts">' + network_chart(samples, "hashrate", "Network hashrate")
             + network_chart(samples, "mean_difficulty", "Average mining difficulty") + '</div>')
    body += '<details class="network-data sheet"><summary>View chart data</summary>'
    body += table(["Ending block", "End time (UTC)", "Blocks", "Average hashrate", "Average difficulty"],
                  [(blocklink(s["to_height"]), clock(s["end_time"]), str(s["to_height"] - s["from_height"] + 1),
                    hash_measure(s["hashrate"], rate=True), hash_measure(s["mean_difficulty"])) for s in reversed(samples)], "")
    return layout("Network", body + "</details>", "network", meta, live=True)


def bounty_badge(status):
    return f'<span class="bounty-status {e(status)}">{e(status.title())}</span>'


def bounty_url(status):
    return "/bounties" if status == "open" else "/bounties?" + urlencode({"status": status})


def listing(kind, data, meta):
    items = data["items"]
    newest = "/" + kind
    if kind == "blocks":
        title, heading, content = "Blocks", "Canonical blocks", blocktable(items)
    elif kind == "transactions":
        title, heading, content = "Transactions", "Included transactions", txtable(items)
    else:
        title, heading = "Bounties", "On-chain bounties"
        selected = data["filter"]
        newest = bounty_url(selected)
        filters = []
        for status in BOUNTY_FILTERS:
            current = ' aria-current="page"' if status == selected else ""
            label = "All statuses" if status == "all" else status.title()
            filters.append(f'<a href="{e(bounty_url(status))}"{current}>{e(label)}</a>')
        content = '<div class="bounty-filters" role="group" aria-label="Filter bounties by status">' + "".join(filters) + '</div>'
        empty = "No bounties in this selection." if selected == "all" else f"No {selected} bounties in this selection."
        content += table(["Vanity pattern", "Status", "Bounty ID", "Reward", "Opening block", "Term"],
                         [(link("/bounty/"+t["bounty"], t["pattern"], "number"), bounty_badge(t["status"]),
                           identifier(t["bounty"], "bounty"), coins(t["amount"])+" VNTE",
                           blocklink(t["height"]), f'{t["lifetime"]:,} blocks') for t in items],
                         empty, keep_headers=True)
    pager = link(newest, "Newest")
    if data["next"]:
        older = newest + ("&" if "?" in newest else "?") + urlencode({"before": data["next"]})
        pager += link(older, "Older entries")
    return layout(title, section(heading, content) + '<div class="pager">' + pager + '</div>', kind, meta)


def record(kind, d, meta):
    if kind == "block":
        title = f'Block #{d["height"]:,}'
        pairs = [("Block hash",identifier(d["hash"],full=True)),("Timestamp",clock(d["stamp"])),
                 ("Reward address",identifier(d["miner"],"address",True)),("Parent block",identifier(d["parent"],"block",True) if d["height"] else "Genesis"),
                 ("State root",identifier(d["root"],full=True)),("Extrinsics root",identifier(d["extrinsics_root"],full=True))]
        nav = '<div class="pager">'
        if d["height"]:
            nav += link("/block/"+str(d["height"]-1),"Previous block")
        if d["height"] < meta["height"]:
            nav += link("/block/"+str(d["height"]+1),"Next block")
        body = section("Block details",details(pairs)) + section(f'Transactions ({d["tx_count"]})',txtable(d["transactions"])) + nav + "</div>"
        active = "blocks"
    elif kind == "tx":
        title, active = "Transaction", "transactions"
        pairs = [("Action",e(d["kind"])),("Extrinsic hash",identifier(d["hash"],full=True)),("Vanite transaction ID",identifier(d["wire_id"],full=True)),
                 ("Included in",blocklink(d["height"])),("Index in block",e(d["pos"])),("Block time",clock(d["stamp"])),
                 ("Sender",identifier(d["sender"],"address",True))]
        if d["recipient"]:
            pairs.append(("Recipient",identifier(d["recipient"],"address",True)))
        if d["amount"] is not None:
            pairs.append(("Amount",coins(d["amount"])+" VNTE"))
        if d["fee"] is not None:
            pairs.extend([("Fee",coins(d["fee"])+" VNTE"),("Nonce",e(d["nonce"]))])
        if d["bounty"]:
            pairs.append(("Bounty",identifier(d["bounty"],"bounty",True)))
        body = section("Transaction details",details(pairs))
    elif kind == "address":
        title, active = "Address", ""
        body = f'<p class="longid">{identifier(d["address"],full=True)}</p>'
        body += metrics([("Spendable",coins(d["free"])+" <small>VNTE</small>"),("Held",coins(d["held"])+" <small>VNTE</small>"),
                         ("Account nonce",e(d["nonce"])),("Blocks mined",str(d["mined_count"]))])
        body += f'<p class="caption">Balances at {blocklink(d["at"])}.</p>'
        body += section("Recent transactions",txtable(d["recent"])) + section("Recent blocks mined",blocktable(d["mined"]))
    else:
        title, active = "Vanity bounty", "bounties"
        body = section("Bounty details",details([("Pattern",e(d["kind"].title()+" · "+d["pattern"])),
               ("Status",bounty_badge(d["listing_status"])),("Reward",coins(d["amount"])+" VNTE"),
               ("Bounty ID",identifier(d["id"],full=True)),("Funder",identifier(d["funder"],"address",True)),
               ("Opening block",blocklink(d["opening"])),("Refund height",blocklink(d["refund"]) if d["refund"]<=d["at"] else e(f'#{d["refund"]:,}')),
               ("State at",blocklink(d["at"]))])) + section("Bounty activity",txtable(d["activity"]))
    return layout(title, body, active, meta)
