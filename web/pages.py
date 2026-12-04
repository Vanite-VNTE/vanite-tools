"""Server-rendered, shareable explorer pages. Search and navigation also work without JS."""
import math
from datetime import datetime, timezone
from html import escape
from urllib.parse import quote
from vanite.sdk_mining import PUBLIC_V3, V3_NETWORK

NETWORK_LABEL = "Public testnet v3" if V3_NETWORK == PUBLIC_V3 else "Local testnet v3"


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


def table(headers, values, empty):
    if not values:
        return f'<p class="empty">{e(empty)}</p>'
    head = "".join(f'<th scope="col">{e(x)}</th>' for x in headers)
    body = "".join("<tr>" + "".join("<td>" + x + "</td>" for x in row) + "</tr>" for row in values)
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
                  for key,url,name in [("overview","/","Overview"),("blocks","/blocks","Blocks"),
                                       ("transactions","/transactions","Transactions"),("bounties","/bounties","Bounties")])
    status = meta["status"] if meta else "Testnet"
    status_css = "online" if status == "Live" else "pending"
    return f'''<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="theme-color" content="#091a29">
<meta name="description" content="Explore blocks, transactions, VNTE addresses and vanity bounties on Vanite {NETWORK_LABEL.lower()}.">
<link rel="icon" href="/assets/vanite.png"><link rel="stylesheet" href="/assets/explorer.css"><script defer src="/assets/explorer.js"></script>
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


def listing(kind, data, meta):
    items = data["items"]
    if kind == "blocks":
        title, content = "Blocks", blocktable(items)
    elif kind == "transactions":
        title, content = "Transactions", txtable(items)
    else:
        title = "Bounties"
        content = table(["Vanity pattern","Bounty ID","Reward","Opening block","Term"],
                        [(link("/bounty/"+t["bounty"],t["pattern"],"number"),identifier(t["bounty"],"bounty"),
                          coins(t["amount"])+" VNTE",blocklink(t["height"]),f'{t["lifetime"]:,} blocks') for t in items],
                        "No bounty openings in this selection.")
    footer = '<div class="pager">' + link("/"+kind,"Newest") + (link("/"+kind+"?before="+quote(data["next"]),"Older entries") if data["next"] else "") + '</div>'
    return layout(title, section("Canonical blocks" if kind=="blocks" else "Included transactions" if kind=="transactions" else "On-chain bounty openings", content) + footer, kind, meta)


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
               ("Status",e(d["status"].title())),("Reward",coins(d["amount"])+" VNTE"),
               ("Bounty ID",identifier(d["id"],full=True)),("Funder",identifier(d["funder"],"address",True)),
               ("Opening block",blocklink(d["opening"])),("Refund height",blocklink(d["refund"]) if d["refund"]<=d["at"] else e(f'#{d["refund"]:,}')),
               ("State at",blocklink(d["at"]))])) + section("Bounty activity",txtable(d["activity"]))
    return layout(title, body, active, meta)
