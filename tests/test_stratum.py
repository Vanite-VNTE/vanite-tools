import json
from pathlib import Path
import socket
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from vanite import cli, protocol, stratum, transport
from vanite.miner_gui import initial_options, save_options
from vanite.mining_session import Options
from vanite.sdk_mining import LOCAL_V3, PUBLIC_V3


def job(chain, height=1):
    header = protocol.Header(1, chain, height, bytes(32), bytes(32), 1, bytes(20),
                             protocol.encode(protocol.G), bytes(16), 1)
    return [protocol.challenge(header)[0].hex(), header.serialize().hex(), "0" + "f" * 39, True]


class StratumTests(unittest.TestCase):
    def test_endpoint_transport_and_old_settings(self):
        for value in ("https://pool.example:3443", "stratum+tls://host", "stratum+tls://user@host:3443",
                      "stratum+tls://host:0", "stratum+tcp://host:123/test"):
            with self.assertRaises(ValueError):
                stratum.endpoint(value)
        with self.assertRaises(ValueError):
            Options(mode="tls", pool=stratum.ENDPOINTS["tcp"]).checked()
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            file = folder / PUBLIC_V3.chain_id.hex() / "desktop-miner.json"
            file.parent.mkdir()
            file.write_text(json.dumps({"backend": "gpu", "personal_search": True, "prefix": "bee"}))
            solo = initial_options(folder, PUBLIC_V3)
            self.assertEqual((solo.mode, solo.prefix, solo.backend), ("solo", "bee", "gpu"))
            save_options(file, Options(mode="tls", pool="stratum+tls://pool.example:4444", rig="my-rig"))
            self.assertEqual(initial_options(folder, PUBLIC_V3).rig, "my-rig")

    def test_cli_modes_and_custom_endpoint(self):
        for args, expected in (([], "solo"), (["--mode", "tcp"], "tcp"),
                               (["--pool", "stratum+tls://custom.test:9443", "--rig", "r1"], "tls")):
            with patch.object(sys, "argv", ["vanite-miner", *args]), patch("vanite.mining_session.run_session") as run:
                cli.miner()
                options = run.call_args.args[2].checked()
                self.assertEqual(options.mode, expected)
                if expected == "tls":
                    self.assertEqual((options.pool, options.rig), ("stratum+tls://custom.test:9443", "r1"))

    def test_job_validation(self):
        params = job(PUBLIC_V3.chain_id)
        parsed = stratum.Job.parse(params, PUBLIC_V3.chain_id, 16)
        self.assertEqual(parsed.preheader.hex(), params[1])
        for invalid in ([*params[:2], "1" + "f" * 39, True], ["f" * 64, *params[1:]],
                        [*params[:2], "0" * 40, True], [*params[:3], 1]):
            with self.assertRaises(ValueError):
                stratum.Job.parse(invalid, PUBLIC_V3.chain_id, 16)
        with self.assertRaises(ValueError):
            stratum.Job.parse(params, LOCAL_V3.chain_id, 16)
        with self.assertRaises(ValueError):
            stratum.Job.parse(params, PUBLIC_V3.chain_id, 256)

    def test_interleaved_job_and_share_ack_use_assigned_counter(self):
        name = "0x" + "ab" * 20 + ".rig-1"
        first, second = job(PUBLIC_V3.chain_id), job(PUBLIC_V3.chain_id, 2)
        received = []
        def server(sock):
            with sock, sock.makefile("rb") as src:
                def reply(value):
                    sock.sendall(transport.canonical(value) + b"\n")
                for result in (([[], "f00001", 5]), True, True):
                    req = json.loads(src.readline())
                    received.append(req)
                    if req["method"] == "mining.authorize":
                        reply({"method": "mining.set_difficulty", "params": [16]})
                        raw = transport.canonical({"method": "mining.notify", "params": first}) + b"\n"
                        sock.sendall(raw[:8])
                        sock.sendall(raw[8:])
                    if req["method"] == "mining.submit":
                        reply({"method": "mining.notify", "params": second})
                    reply({"id": req["id"], "result": result, "error": None})
        client, peer = socket.socketpair()
        thread = threading.Thread(target=server, args=(peer,), daemon=True)
        thread.start()
        with client:
            session = stratum.Session(client, PUBLIC_V3.chain_id, threading.Event())
            session.login(name)
            self.assertEqual(session.job.ident, first[0])
            self.assertEqual(session.start, 0xf000010000000000)
            stats = {"shares_accepted": 0}
            stratum.submit(session, name, session.job, session.start + 1, lambda _: None, stats)
            self.assertEqual(stats["shares_accepted"], 1)
            self.assertEqual(session.valid_jobs, [second[0]])
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(received[0]["params"], ["vanite/1"])
        self.assertEqual(received[1]["params"], [name, "x"])
        self.assertEqual(received[2]["params"], [name, first[0], "f000010000000001"])
