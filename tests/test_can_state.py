"""Unit tests for shared can_state.py builders, state machine, and systemd unit hygiene."""

from __future__ import annotations

import pathlib
import unittest

from can_frame import CanFrame, make_frame
from can_state import (
    DCC_TURNOUT_BASE,
    MM2_TURNOUT_BASE,
    CanLayoutState,
    decode_track_proto,
    make_accessory_cmd,
    make_loco_dir_cmd,
    make_loco_func_cmd,
    make_loco_speed_cmd,
    make_lokliste_request,
    make_status_query,
    make_system_cmd,
    make_system_query,
)

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


class TestCanStateBuilders(unittest.TestCase):
    def test_system_and_query_builders(self) -> None:
        go = CanFrame.from_bytes(make_system_cmd(0x01, uid=0x474747C7, hash_val=0x4712))
        self.assertEqual(go.command, 0x00)
        self.assertEqual(go.hash_val, 0x4712)
        self.assertEqual(go.dlc, 5)
        self.assertEqual(go.data[:5], bytes.fromhex("474747c701"))

        q = CanFrame.from_bytes(make_system_query(hash_val=0x4713))
        self.assertEqual(q.command, 0x00)
        self.assertEqual(q.hash_val, 0x4713)
        self.assertEqual(q.dlc, 4)
        self.assertEqual(q.data[:4], b"\x00\x00\x00\x00")

        st = CanFrame.from_bytes(make_status_query(0x474747C7, 1, hash_val=0x4713))
        self.assertEqual(st.command, 0x00)
        self.assertEqual(st.dlc, 6)
        self.assertEqual(st.data[:6], bytes.fromhex("474747c70b01"))

        lok = CanFrame.from_bytes(make_lokliste_request(hash_val=0x4712))
        self.assertEqual(lok.command, 0x20)
        self.assertEqual(lok.dlc, 8)
        self.assertEqual(lok.data, b"lokliste")

    def test_loco_and_accessory_builders_and_validation(self) -> None:
        self.assertEqual(
            int.from_bytes(
                CanFrame.from_bytes(make_loco_speed_cmd(0x4005, 1500)).data[4:6], "big"
            ),
            1000,
        )
        self.assertEqual(
            int.from_bytes(
                CanFrame.from_bytes(make_loco_speed_cmd(0x4005, -25)).data[4:6], "big"
            ),
            0,
        )

        with self.assertRaises(ValueError):
            make_loco_dir_cmd(0x4005, 0)
        with self.assertRaises(ValueError):
            make_loco_dir_cmd(0x4005, 4)

        with self.assertRaises(ValueError):
            make_loco_func_cmd(0x4005, -1, True)
        with self.assertRaises(ValueError):
            make_loco_func_cmd(0x4005, 32, True)

        acc = CanFrame.from_bytes(make_accessory_cmd(DCC_TURNOUT_BASE, 0, 1, hash_val=0x4712))
        self.assertEqual(acc.command, 0x0B)
        self.assertEqual(acc.hash_val, 0x4712)
        self.assertEqual(int.from_bytes(acc.data[0:4], "big"), DCC_TURNOUT_BASE)
        self.assertEqual(acc.data[4:6], b"\x00\x01")

    def test_decode_track_proto(self) -> None:
        self.assertEqual(decode_track_proto(0x07), "MM2+mfx+DCC")
        self.assertEqual(decode_track_proto(0x05), "MM2+DCC")
        self.assertEqual(decode_track_proto(0x00), "0x00")


class TestCanLayoutState(unittest.TestCase):
    def test_devices_system_power_overload_and_telemetry(self) -> None:
        st = CanLayoutState("127.0.0.1", 15731)
        t = 100.0

        self.assertIsNone(st.gleisbox_uid())
        st.handle_frame(CanFrame.from_bytes(bytes.fromhex("0031830008474747c701460010")), t)
        self.assertEqual(st.gleisbox_uid(), 0x474747C7)
        self.assertEqual(st.devices[0x474747C7].name, "Gleisbox")

        # GO -> duplicate GO is chatter -> HALT -> OVERLOAD -> STOP
        st.handle_frame(CanFrame.from_bytes(bytes.fromhex("00018300050000000001000000")), t + 1)
        self.assertEqual(st.track_power, "GO")
        self.assertFalse(st.events[-1]["chatter"])

        st.handle_frame(CanFrame.from_bytes(bytes.fromhex("00018300050000000001000000")), t + 2)
        self.assertTrue(st.events[-1]["chatter"])

        st.handle_frame(CanFrame.from_bytes(bytes.fromhex("00018300050000000002000000")), t + 3)
        self.assertEqual(st.track_power, "HALT")

        st.handle_frame(CanFrame.from_bytes(bytes.fromhex("0001830005000000000a000000")), t + 4)
        self.assertEqual(st.track_power, "OVERLOAD")

        st.handle_frame(CanFrame.from_bytes(bytes.fromhex("00018300050000000000000000")), t + 5)
        self.assertEqual(st.track_power, "STOP")

        # Track protocol & telemetry
        st.handle_frame(CanFrame.from_bytes(bytes.fromhex("00018300060000000008070000")), t + 6)
        self.assertEqual(st.track_proto, 0x07)

        st.handle_frame(CanFrame.from_bytes(bytes.fromhex("0001830008474747c70b030597")), t + 7)
        self.assertEqual(st.telemetry[3], 0x0597)

    def test_lokliste_lokomotive_hook_and_loco_chatter(self) -> None:
        loaded_counts: list[int] = []

        class HookedState(CanLayoutState):
            def on_roster_loaded(self, count: int) -> None:
                loaded_counts.append(count)

        st = HookedState("127.0.0.1", 15731, default_loco_direction=1)
        t = 50.0

        # Stream a lokliste
        payload = b"[lokliste]\n.idx=0\n.name=BR 80 X-MAS\n.uid=0x4005\n"
        hdr = make_frame(0x21, len(payload).to_bytes(4, "big") + b"\x00\x00\x00", hash_val=0x2B71, dlc=7)
        st.handle_frame(CanFrame.from_bytes(hdr), t)
        for i in range(0, len(payload), 8):
            chunk = payload[i : i + 8].ljust(8, b"\x00")
            st.handle_frame(CanFrame.from_bytes(make_frame(0x21, chunk, hash_val=0x2B71, dlc=8)), t)

        self.assertEqual(loaded_counts, [1])
        self.assertEqual(st.locos[0x4005].name, "BR 80 X-MAS")
        self.assertEqual(st.locos[0x4005].direction, 1)

        # Single [lokomotive] rename stream
        single = b"[lokomotive]\n.uid=0x4005\n.name=BR 80 Renamed\n"
        hdr2 = make_frame(0x21, len(single).to_bytes(4, "big") + b"\x00\x00", hash_val=0x2B71, dlc=6)
        st.handle_frame(CanFrame.from_bytes(hdr2), t + 1)
        for i in range(0, len(single), 8):
            chunk = single[i : i + 8].ljust(8, b"\x00")
            st.handle_frame(CanFrame.from_bytes(make_frame(0x21, chunk, hash_val=0x2B71, dlc=8)), t + 1)
        self.assertEqual(st.locos[0x4005].name, "BR 80 Renamed")

        # Speed change -> clean; repeat same speed -> chatter; loco emergency stop -> speed=0
        spd_frame = CanFrame.from_bytes(
            make_frame(0x04, (0x4005).to_bytes(4, "big") + (400).to_bytes(2, "big"), response=True, dlc=6)
        )
        st.handle_frame(spd_frame, t + 2)
        self.assertEqual(st.locos[0x4005].speed, 400)
        self.assertFalse(st.events[-1]["chatter"])

        st.handle_frame(spd_frame, t + 3)
        self.assertTrue(st.events[-1]["chatter"])

        lstop = CanFrame.from_bytes(
            make_frame(0x00, (0x4005).to_bytes(4, "big") + b"\x03", response=True, dlc=5)
        )
        st.handle_frame(lstop, t + 4)
        self.assertEqual(st.locos[0x4005].speed, 0)
        self.assertFalse(st.events[-1]["chatter"])

    def test_mfx_turnouts_and_upstream_freshness(self) -> None:
        st = CanLayoutState("127.0.0.1", 15731)
        t = 200.0

        # MFX discovery is chatter; MFX bind response is clean and registers 0x4000 | sid
        st.handle_frame(
            CanFrame.from_bytes(make_frame(0x01, bytes.fromhex("7df84e2320"), dlc=5)), t
        )
        self.assertTrue(st.events[-1]["chatter"])

        st.handle_frame(
            CanFrame.from_bytes(
                make_frame(0x02, bytes.fromhex("7df84e230005"), response=True, dlc=6)
            ),
            t + 1,
        )
        self.assertIn(0x4005, st.locos)
        self.assertFalse(st.events[-1]["chatter"])

        # Dynamic MM2 turnout added automatically when observed on the bus
        mm2_uid = MM2_TURNOUT_BASE + 7  # MM2 #8
        st.handle_frame(
            CanFrame.from_bytes(
                make_frame(0x0B, mm2_uid.to_bytes(4, "big") + b"\x01\x01", response=True, dlc=6)
            ),
            t + 2,
        )
        self.assertIn(mm2_uid, st.turnouts)
        self.assertEqual(st.turnouts[mm2_uid].proto, "MM2")
        self.assertEqual(st.turnouts[mm2_uid].address, 8)
        self.assertEqual(st.turnouts[mm2_uid].position, 1)

        # upstream_up freshness window (10s)
        self.assertIsNone(st.upstream_up(t + 2))
        st.bridge_status = {"marklin": {"upstream_connected": False}}
        st.bridge_status_ts = t + 2
        self.assertFalse(st.upstream_up(t + 5))
        self.assertIsNone(st.upstream_up(t + 15))

        # rx_rate sliding window (5s)
        self.assertGreater(st.rx_rate(t + 2), 0.0)
        self.assertEqual(st.rx_rate(t + 20), 0.0)


class TestSystemdServiceUnits(unittest.TestCase):
    def test_service_files_use_unix_lf_and_priority_isolation(self) -> None:
        bridge_bytes = (REPO_ROOT / "marklin-bridge.service").read_bytes()
        web_bytes = (REPO_ROOT / "marklin-webpanel.service").read_bytes()

        self.assertNotIn(b"\r\n", bridge_bytes, "marklin-bridge.service must use Unix LF")
        self.assertNotIn(b"\r\n", web_bytes, "marklin-webpanel.service must use Unix LF")

        bridge_text = bridge_bytes.decode("utf-8")
        web_text = web_bytes.decode("utf-8")
        self.assertIn("Nice=-10", bridge_text)
        self.assertIn("Nice=10", web_text)
        self.assertIn("CPUQuota=50%", web_text)
        self.assertIn("MemoryMax=128M", web_text)
        self.assertIn("--log-file /run/marklin-webpanel/webpanel.log", web_text)


if __name__ == "__main__":
    unittest.main()
