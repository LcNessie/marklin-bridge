"""Regression tests for webpanel.py (CAN builders, state, and real loopback HTTP/CAN)."""

from __future__ import annotations

import asyncio
import json
import socket
import time
import unittest
import urllib.error
import urllib.request

from can_frame import CanFrame, make_frame
from webpanel import (
    DCC_TURNOUT_BASE,
    WEBPANEL_HASH,
    MarklinWebPanel,
    WebPanelState,
    make_accessory_cmd,
    make_loco_dir_cmd,
    make_loco_func_cmd,
    make_loco_speed_cmd,
    make_status_query,
    make_system_cmd,
)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class TestWebPanelBuilders(unittest.TestCase):
    def test_system_and_telemetry_frames(self) -> None:
        go = CanFrame.from_bytes(make_system_cmd(0x01))
        self.assertEqual(go.command, 0x00)
        self.assertEqual(go.hash_val, WEBPANEL_HASH)
        self.assertEqual(go.dlc, 5)
        self.assertEqual(go.data[:5], b"\x00\x00\x00\x00\x01")

        q = CanFrame.from_bytes(make_status_query(0x474747C7, 3))
        self.assertEqual(q.command, 0x00)
        self.assertEqual(q.dlc, 6)
        self.assertEqual(q.data[:6], bytes.fromhex("474747c70b03"))

    def test_loco_and_accessory_frames(self) -> None:
        spd = CanFrame.from_bytes(make_loco_speed_cmd(0x4009, 500))
        self.assertEqual(spd.command, 0x04)
        self.assertEqual(spd.dlc, 6)
        self.assertEqual(int.from_bytes(spd.data[0:4], "big"), 0x4009)
        self.assertEqual(int.from_bytes(spd.data[4:6], "big"), 500)

        # Clamps speed to 0..1000
        self.assertEqual(
            int.from_bytes(CanFrame.from_bytes(make_loco_speed_cmd(0x4009, 9999)).data[4:6], "big"),
            1000,
        )
        self.assertEqual(
            int.from_bytes(CanFrame.from_bytes(make_loco_speed_cmd(0x4009, -50)).data[4:6], "big"),
            0,
        )

        d = CanFrame.from_bytes(make_loco_dir_cmd(0x4009, 2))
        self.assertEqual(d.command, 0x05)
        self.assertEqual(d.dlc, 5)
        self.assertEqual(d.data[4], 2)

        fn = CanFrame.from_bytes(make_loco_func_cmd(0x4009, 0, True))
        self.assertEqual(fn.command, 0x06)
        self.assertEqual(fn.dlc, 6)
        self.assertEqual(fn.data[4:6], b"\x00\x01")

        acc = CanFrame.from_bytes(make_accessory_cmd(DCC_TURNOUT_BASE + 2, 1, 1))
        self.assertEqual(acc.command, 0x0B)
        self.assertEqual(int.from_bytes(acc.data[0:4], "big"), 0x3802)
        self.assertEqual(acc.data[4:6], b"\x01\x01")


class TestWebPanelState(unittest.TestCase):
    def test_turnout_map_matches_winterwonderland(self) -> None:
        st = WebPanelState("127.0.0.1", 15731, 0)
        snap = st.snapshot()
        names = {t["address"]: (t["label"], t["name"]) for t in snap["turnouts"]}
        self.assertEqual(names[1], ("W1", "Lower Left (Yard Entry)"))
        self.assertEqual(names[2], ("W2", "Lower Left Inner (Yard Split)"))
        self.assertEqual(names[3], ("W3", "Upper Left (Top Outside Siding)"))
        self.assertEqual(names[4], ("W4", "Lower Right (Bottom Outside Siding)"))
        self.assertEqual(names[5], ("W5", "Upper Right (Top Inner Siding)"))

    def test_handles_real_can_frames_and_lokliste(self) -> None:
        st = WebPanelState("127.0.0.1", 15731, 0)
        now = time.monotonic()

        # Real captured Gleisbox + MS2 ping replies
        st.handle_frame(CanFrame.from_bytes(bytes.fromhex("0031830008474747c701460010")), now)
        st.handle_frame(CanFrame.from_bytes(bytes.fromhex("00312b71084d56e82705060033")), now)
        self.assertEqual(st.gleisbox_uid(), 0x474747C7)

        # System GO + telemetry Ch1/Ch3/Ch4
        st.handle_frame(CanFrame.from_bytes(bytes.fromhex("00018300050000000001000000")), now)
        st.handle_frame(CanFrame.from_bytes(bytes.fromhex("0001830008474747c70b01002f")), now)
        st.handle_frame(CanFrame.from_bytes(bytes.fromhex("0001830008474747c70b030597")), now)
        st.handle_frame(CanFrame.from_bytes(bytes.fromhex("0001830008474747c70b040040")), now)

        # Lokliste config stream
        payload = b"[lokliste]\n.idx=0\n.name=260 106-0 DB\n.uid=0x4009\n"
        header = make_frame(0x21, len(payload).to_bytes(4, "big") + b"\x00\x00\x00", hash_val=0x2B71, dlc=7)
        st.handle_frame(CanFrame.from_bytes(header), now)
        for i in range(0, len(payload), 8):
            chunk = payload[i : i + 8].ljust(8, b"\x00")
            st.handle_frame(CanFrame.from_bytes(make_frame(0x21, chunk, hash_val=0x2B71, dlc=8)), now)

        # Live loco speed + dir + F0 updates
        st.handle_frame(
            CanFrame.from_bytes(make_frame(0x04, (0x4009).to_bytes(4, "big") + (350).to_bytes(2, "big"), response=True, dlc=6)),
            now,
        )
        st.handle_frame(
            CanFrame.from_bytes(make_frame(0x05, (0x4009).to_bytes(4, "big") + b"\x02", response=True, dlc=5)),
            now,
        )
        st.handle_frame(
            CanFrame.from_bytes(make_frame(0x06, (0x4009).to_bytes(4, "big") + b"\x00\x01", response=True, dlc=6)),
            now,
        )

        snap = st.snapshot()
        self.assertEqual(snap["track_power"], "GO")
        self.assertEqual(snap["telemetry"]["current_raw"], 0x002F)
        self.assertEqual(snap["telemetry"]["voltage_raw"], 0x0597)
        self.assertEqual(len(snap["locos"]), 1)
        loco = snap["locos"][0]
        self.assertEqual(loco["name"], "260 106-0 DB")
        self.assertEqual(loco["speed"], 350)
        self.assertEqual(loco["direction"], 2)
        self.assertEqual(loco["funcs"], [0])


class TestWebPanelLoopback(unittest.IsolatedAsyncioTestCase):
    async def test_http_api_and_turnout_coil_release(self) -> None:
        received: list[CanFrame] = []

        async def fake_bridge(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                while True:
                    raw = await reader.readexactly(13)
                    received.append(CanFrame.from_bytes(raw))
            except (asyncio.IncompleteReadError, ConnectionError):
                pass
            finally:
                writer.close()

        bridge_srv = await asyncio.start_server(fake_bridge, "127.0.0.1", 0)
        bridge_port = bridge_srv.sockets[0].getsockname()[1]
        web_port = _free_port()

        panel = MarklinWebPanel(
            bridge_host="127.0.0.1",
            bridge_port=bridge_port,
            status_port=0,
            web_host="127.0.0.1",
            web_port=web_port,
            read_only=False,
        )
        task = asyncio.create_task(panel.run())
        await asyncio.sleep(0.25)

        try:
            # 1. GET / returns webpanel.html with all 5 SVG turnout nodes
            def _get(path: str) -> tuple[int, str]:
                with urllib.request.urlopen(f"http://127.0.0.1:{web_port}{path}", timeout=2.0) as r:
                    return r.status, r.read().decode("utf-8")

            def _post(path: str, body: dict) -> tuple[int, dict]:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{web_port}{path}",
                    data=json.dumps(body).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=2.0) as r:
                    return r.status, json.loads(r.read().decode("utf-8"))

            status, html = await asyncio.to_thread(_get, "/")
            self.assertEqual(status, 200)
            for idx in range(1, 6):
                self.assertIn(f'id="node-{idx}"', html)
            self.assertIn('id="btn-loco-stop"', html)
            self.assertIn('id="btn-loco-zero"', html)
            self.assertIn('id="btn-fullscreen"', html)
            self.assertIn('/manifest.webmanifest', html)

            status, manifest_text = await asyncio.to_thread(_get, "/manifest.webmanifest")
            self.assertEqual(status, 200)
            manifest = json.loads(manifest_text)
            self.assertEqual(manifest["display"], "standalone")
            self.assertEqual(manifest["icons"][0]["src"], "/icon.svg")

            status, icon_svg = await asyncio.to_thread(_get, "/icon.svg")
            self.assertEqual(status, 200)
            self.assertTrue(icon_svg.startswith("<svg "))

            status, st_text = await asyncio.to_thread(_get, "/api/state")
            self.assertEqual(status, 200)
            st_json = json.loads(st_text)
            self.assertTrue(st_json["bridge"]["connected"])

            # 2. Throw W1 -> expects both energize (pwr=1) and auto-release (pwr=0) after 200ms
            received.clear()
            status, res = await asyncio.to_thread(_post, "/api/turnout", {"address": 1, "position": "toggle"})
            self.assertEqual(status, 200)
            self.assertTrue(res["ok"])
            await asyncio.sleep(0.35)

            acc_frames = [f for f in received if f.command == 0x0B]
            self.assertEqual(len(acc_frames), 2)
            self.assertEqual(int.from_bytes(acc_frames[0].data[0:4], "big"), 0x3800)
            self.assertEqual(acc_frames[0].data[4:6], b"\x01\x01")
            self.assertEqual(acc_frames[1].data[4:6], b"\x01\x00")

            # 3. Loco speed (incl. smooth 0%) + direction + function + instant loco e-stop
            received.clear()
            await asyncio.to_thread(_post, "/api/loco/speed", {"uid": 0x4009, "speed": 250})
            await asyncio.to_thread(_post, "/api/loco/speed", {"uid": 0x4009, "speed": 0})
            await asyncio.to_thread(_post, "/api/loco/dir", {"uid": 0x4009, "direction": 2})
            await asyncio.to_thread(_post, "/api/loco/func", {"uid": 0x4009, "fn": 0, "on": True})
            await asyncio.to_thread(_post, "/api/loco/stop", {"uid": 0x4009})
            await asyncio.sleep(0.1)

            cmds = [f.command for f in received]
            self.assertIn(0x04, cmds)
            self.assertIn(0x05, cmds)
            self.assertIn(0x06, cmds)
            self.assertTrue(
                any(f.command == 0x04 and int.from_bytes(f.data[4:6], "big") == 0 for f in received)
            )
            self.assertTrue(
                any(f.command == 0x00 and f.dlc == 5 and f.data[4] == 0x03 for f in received)
            )
        finally:
            panel.stop_event.set()
            await task
            bridge_srv.close()
            await bridge_srv.wait_closed()

    async def test_read_only_blocks_writes_with_403(self) -> None:
        async def _close_immediately(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
            w.close()
            await w.wait_closed()

        bridge_srv = await asyncio.start_server(_close_immediately, "127.0.0.1", 0)
        bridge_port = bridge_srv.sockets[0].getsockname()[1]
        web_port = _free_port()

        panel = MarklinWebPanel(
            bridge_host="127.0.0.1",
            bridge_port=bridge_port,
            status_port=0,
            web_host="127.0.0.1",
            web_port=web_port,
            read_only=True,
        )
        task = asyncio.create_task(panel.run())
        await asyncio.sleep(0.2)

        try:
            def _try_power() -> int:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{web_port}/api/power",
                    data=b'{"state":"GO"}',
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                try:
                    with urllib.request.urlopen(req, timeout=2.0) as r:
                        return r.status
                except urllib.error.HTTPError as exc:
                    code = exc.code
                    exc.close()
                    return code

            code = await asyncio.to_thread(_try_power)
            self.assertEqual(code, 403)
        finally:
            panel.stop_event.set()
            await task
            bridge_srv.close()
            await bridge_srv.wait_closed()


if __name__ == "__main__":
    unittest.main()
