from __future__ import annotations

import json
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "skills" / "flight-planner" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import scrape_gflights as sg


class ScrapeGflightsTests(unittest.TestCase):
    def test_build_tfs_and_flight_url(self) -> None:
        ow_url = sg.flight_url("JFK", "LIS", "2027-07-01", cabin="economy", cheapest=True)
        self.assertIn("https://www.google.com/travel/flights/search?tfs=", ow_url)
        self.assertIn("tfu=EgoIABAAGAAgAigB", ow_url)

        rt_tfs = sg.build_tfs("JFK,EWR", "LIS", "2027-07-01", ret_date="2027-07-10", cabin="business", cheapest=False)
        oj_tfs = sg.build_tfs(
            "JFK", "LIS", "2027-07-01",
            ret_date="2027-07-10", ret_orig="BCN", ret_dest="EWR",
        )
        self.assertNotEqual(rt_tfs, oj_tfs)
        self.assertTrue(len(rt_tfs) > 20)
        self.assertTrue(len(oj_tfs) > 20)

    def test_unpack_query(self) -> None:
        q1 = sg._unpack_query(["JFK", "LIS", "2027-07-01"])
        self.assertEqual(q1, {
            "orig": "JFK", "dest": "LIS", "date": "2027-07-01",
            "cabin": "economy", "ret_date": None, "ret_orig": None, "ret_dest": None,
        })
        q2 = sg._unpack_query(["JFK", "LIS", "2027-07-01", "business", "2027-07-10", "BCN", "EWR"])
        self.assertEqual(q2["ret_orig"], "BCN")
        self.assertEqual(q2["ret_dest"], "EWR")
        q3 = sg._unpack_query({"orig": "SFO", "dest": "NRT", "date": "2027-08-01", "ret_date": "2027-08-15"})
        self.assertEqual(q3["cabin"], "economy")
        self.assertEqual(q3["ret_date"], "2027-08-15")

    def test_ws_frames_short_16bit_fragmented_and_ping(self) -> None:
        s_client, s_server = socket.socketpair()
        try:
            client = sg._SocketStream(s_client)
            server = sg._SocketStream(s_server)

            # Client -> Server masked short frame
            sg.ws_send_frame(client, b"hello", opcode=0x1)
            fin, op, payload = sg.ws_recv_frame(server)
            self.assertTrue(fin)
            self.assertEqual(op, 0x1)
            self.assertEqual(payload, b"hello")

            # Server -> Client 16-bit extended payload (500 bytes), unmasked
            big = b"A" * 500
            server.write_all(sg.ws_encode_frame(big, opcode=0x1, fin=True, mask=False))
            op2, recv_big = sg.ws_recv_message(client)
            self.assertEqual(op2, 0x1)
            self.assertEqual(recv_big, big)

            # Fragmented text frames + interleaved PING from server
            server.write_all(sg.ws_encode_frame(b"part1-", opcode=0x1, fin=False, mask=False))
            server.write_all(sg.ws_encode_frame(b"ping!", opcode=0x9, fin=True, mask=False))
            server.write_all(sg.ws_encode_frame(b"part2", opcode=0x0, fin=True, mask=False))

            op3, msg = sg.ws_recv_message(client)
            self.assertEqual(op3, 0x1)
            self.assertEqual(msg, b"part1-part2")

            # Verify client automatically sent masked PONG back to server
            fin_p, op_p, pong_payload = sg.ws_recv_frame(server)
            self.assertTrue(fin_p)
            self.assertEqual(op_p, 0xA)
            self.assertEqual(pong_payload, b"ping!")
        finally:
            s_client.close()
            s_server.close()

    def test_url_only_cli(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            spec = tmp_dir / "queries.json"
            out = tmp_dir / "urls.json"
            spec.write_text(json.dumps([
                ["JFK", "LIS", "2027-07-01"],
                {"orig": "JFK", "dest": "LIS", "date": "2027-07-01", "ret_date": "2027-07-10", "ret_orig": "BCN", "ret_dest": "JFK"},
            ]))
            proc = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "scrape_gflights.py"), str(spec), str(out), "--url-only"],
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertIn("Wrote 2 Google Flights URLs", proc.stdout)
            records = json.loads(out.read_text())
            self.assertEqual(len(records), 2)
            for rec in records:
                self.assertTrue(rec["url"].startswith("https://www.google.com/travel/flights/search?tfs="))


if __name__ == "__main__":
    unittest.main()
