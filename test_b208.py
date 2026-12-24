import unittest, sys
from pathlib import Path

ROOT = Path(__file__).parent / "custom_components/tuya_ble_lock"
sys.path.append(str(ROOT))
import device_profiles as profiles
import ast, asyncio
from types import SimpleNamespace


def load_function(filename, name, **scope):
    source = (ROOT / filename).read_text()
    tree = ast.parse(source)
    fn = next(f for f in ast.walk(tree) if getattr(f, "name", None) == name)
    exec(compile(ast.Module(body=[fn], type_ignores=[]), filename, "exec"), scope)
    return scope[name]


class B208Tests(unittest.TestCase):
    def test_other_profiles_never_export_keys(self):
        coord = SimpleNamespace(profile={"entities": {}})
        entry = SimpleNamespace(
            runtime_data=SimpleNamespace(coordinators={"fixture": coord})
        )
        setup = load_function(
            "sensor.py",
            "async_setup_entry",
            _DIAG_KEYS=[("login_key", "Key", "key")],
            TuyaBLEDiagnosticSensor=lambda *_: "secret",
        )
        added = []
        asyncio.run(setup(None, entry, added.extend))
        self.assertEqual(added, [])

    def test_reconnect_sequence(self):
        import struct
        from unittest.mock import AsyncMock, Mock

        scope = dict(CMD_PAIR=1, SEC_SESSION_KEY=5)
        run = load_function(
            "ble_session.py",
            "_reconnect_once",
            **scope,
            confirmed_reconnect=load_function(
                "ble_session.py", "confirmed_reconnect", **scope
            ),
            struct=struct,
            _LOGGER=Mock(),
            WRITE_UUID="w",
            NOTIFY_UUID="n",
            CMD_DEVICE_INFO=0,
            SEC_LOGIN_KEY=4,
            BleakClientWithServiceCache=object,
            establish_connection=AsyncMock(
                return_value=Mock(is_connected=True, start_notify=AsyncMock())
            ),
        )
        for ack, expected in [(8, True), (7, False)]:
            session = SimpleNamespace(
                _keys={},
                _ble_device=object(),
                _device_uuid="u" * 16,
                _login_key=b"k" * 6,
                _virtual_id=b"v" * 22,
                _on_disconnect=None,
                _on_notify=None,
                _notif_buf=[],
                _resolve_gatt_uuids=lambda: ("w", "n"),
                async_disconnect=AsyncMock(),
                _send_encrypted=AsyncMock(side_effect=[7, 8]),
                _derive_session=Mock(),
                _dispatch_dp_reports=Mock(),
                _monitor_reply=AsyncMock(
                    side_effect=[
                        [
                            dict(
                                cmd=0,
                                ack_sn=7,
                                sec_flag=4,
                                data=bytes(5) + b"\x01" + bytes(6),
                            )
                        ],
                        [dict(cmd=1, ack_sn=ack, sec_flag=5, data=b"\0")],
                    ]
                ),
            )
            self.assertEqual(asyncio.run(run(session)), expected)
            self.assertEqual(session.is_connected, expected)
            self.assertEqual(session._dispatch_dp_reports.called, expected)

    def test_late_advertisement_starts_once(self):
        update = load_function("ble_session.py", "set_ble_device")
        session = SimpleNamespace(_ble_device=None)
        self.assertTrue(update(session, "first"))
        self.assertFalse(update(session, "second"))
        self.assertEqual(session._ble_device, "second")

    def test_monitor_setup(self):
        from unittest.mock import AsyncMock, Mock

        mac = "02:00:00:00:00:01"
        dev = SimpleNamespace(
            id="example-device01",
            category="jtmspro",
            name="fixture",
            product_id="0w6ulw3t",
            local_key="k" * 16,
            uuid="u" * 16,
        )
        entry = SimpleNamespace(
            runtime_data=SimpleNamespace(
                manager=SimpleNamespace(device_map={dev.id: dev})
            )
        )
        store = Mock(devices={}, async_load=AsyncMock(), async_add_device=AsyncMock())
        flow = Mock(
            _async_current_entries=lambda: [],
            async_set_unique_id=AsyncMock(),
            async_create_entry=lambda **kw: kw,
        )
        flow.hass.config_entries.async_entries.return_value = [entry]
        info = SimpleNamespace(
            address=mac,
            service_uuids=["0000fd50-0000-1000-8000-00805f9b34fb"],
            service_data={},
            manufacturer_data={},
        )
        bluetooth = Mock(async_last_service_info=Mock(return_value=info))
        self.assertIn("async_step_monitor", (ROOT / "config_flow.py").read_text())
        step = load_function(
            "config_flow.py",
            "async_step_monitor",
            bluetooth=bluetooth,
            DeviceStore=lambda _: store,
            monitor_record=profiles.monitor_record,
        )
        result = asyncio.run(
            step(flow, dict(device_id=dev.id, address=mac, confirm=True))
        )
        self.assertEqual(result["data"], {"monitor_hub": True})
        store.async_add_device.assert_awaited_once()
        info.service_uuids = []
        asyncio.run(step(flow, dict(device_id=dev.id, address=mac, confirm=True)))
        store.async_add_device.assert_awaited_once()

    def test_monitor_blocks_writes(self):
        send = load_function(
            "ble_session.py",
            "_send_encrypted",
            CMD_DEVICE_INFO=0,
            CMD_PAIR=1,
            SEC_LOGIN_KEY=4,
            SEC_SESSION_KEY=5,
            SEC_NONE=0,
        )
        session = SimpleNamespace(_monitor_only=True, _keys={})
        for cmd, flag in [(2, 5), (0, 0), (1, 4)]:
            with self.assertRaises(PermissionError):
                asyncio.run(send(session, cmd, b"", flag))

    def test_monitor_filters_reports(self):
        seen = []
        session = SimpleNamespace(
            _monitor_only=True,
            is_connected=False,
            _dp_report_callback=seen.extend,
            _extract_dps_from_frame=lambda f: [dict(id=8, raw=b"1")],
        )
        from unittest.mock import Mock

        dispatch = load_function(
            "ble_session.py", "_dispatch_dp_reports", SEC_SESSION_KEY=5, _LOGGER=Mock()
        )
        dispatch(session, [dict(cmd=3, sec_flag=5)])
        self.assertEqual(seen, [])
        session.is_connected = True
        dispatch(session, [dict(cmd=3, sec_flag=0), dict(cmd=3, sec_flag=5)])
        self.assertEqual(len(seen), 1)

    def test_selected_monitor(self):
        mac = "02:00:00:00:00:01"
        dev = SimpleNamespace(
            id="example-device01",
            category="jtmspro",
            name="fixture",
            product_id="0w6ulw3t",
            local_key="k" * 16,
            uuid="u" * 16,
        )
        entry = SimpleNamespace(
            runtime_data=SimpleNamespace(
                manager=SimpleNamespace(device_map={dev.id: dev})
            )
        )
        build = getattr(profiles, "monitor_record", None)
        self.assertTrue(callable(build))
        record = build([entry], dev.id, mac, mac, {})
        self.assertNotIn("local_key", record)
        self.assertIsNone(build([entry], dev.id, mac, mac, {mac: record}))
        self.assertIsNone(build([entry], dev.id, mac, mac, {"other": record}))
        self.assertIsNone(build([entry], dev.id, mac, "other", {}))
        self.assertIsNone(build([entry], "unknown", mac, mac, {}))

    def test_fd50_starts_before_idle_timeout(self):
        from unittest.mock import AsyncMock, Mock

        events = []

        class Sent(Exception):
            pass

        async def send(cmd, data, flag):
            events.append(("request", cmd, flag))
            raise Sent

        client = Mock(services=[], stop_notify=AsyncMock(), start_notify=AsyncMock())
        clock = Mock(monotonic=lambda: len(events))
        session = SimpleNamespace(
            _keys={},
            _ble_device=SimpleNamespace(address="test"),
            async_disconnect=AsyncMock(),
            _resolve_gatt_uuids=lambda: ("w", "n"),
            _notif_buf=[],
            _on_disconnect=None,
            _on_notify=None,
            _send_encrypted=send,
        )
        import struct

        run = load_function(
            "ble_session.py",
            "_reconnect_once",
            _LOGGER=Mock(),
            struct=struct,
            time=clock,
            asyncio=Mock(sleep=AsyncMock(side_effect=lambda n: events.append(n))),
            establish_connection=AsyncMock(return_value=client),
            BleakClientWithServiceCache=object,
            WRITE_UUID="w",
            NOTIFY_UUID="n",
            SEC_SESSION_KEY=5,
            CMD_DEVICE_INFO=0,
            SEC_LOGIN_KEY=4,
        )
        asyncio.run(run(session))
        self.assertEqual(events[-1], ("request", 0, 4))
        self.assertLess(sum(events[:-1]), 1)

    def test_reconnect_requires_session_ack(self):
        scope = {"CMD_PAIR": 1, "SEC_SESSION_KEY": 5}
        names = [
            n.name
            for n in ast.parse((ROOT / "ble_session.py").read_text()).body
            if isinstance(n, ast.FunctionDef)
        ]
        self.assertIn("confirmed_reconnect", names)
        check = load_function("ble_session.py", "confirmed_reconnect", **scope)
        ok = dict(cmd=1, sec_flag=5, data=b"\x00", ack_sn=12)
        self.assertTrue(check([ok], 12))
        self.assertFalse(check([], 12))
        for change in [
            dict(cmd=2),
            dict(data=b""),
            dict(data=b"\x02"),
            dict(sec_flag=0),
            dict(ack_sn=11),
        ]:
            self.assertFalse(check([{**ok, **change}], 12))

    def test_sharing_lookup(self):
        def lookup(entries):
            return profiles.from_sharing(entries, "example-device01")

        dev = SimpleNamespace(
            id="example-device01",
            category="jtmspro",
            name="fixture",
            product_id="0w6ulw3t",
            local_key="k" * 16,
            uuid="u" * 16,
        )
        entry = SimpleNamespace(
            runtime_data=SimpleNamespace(
                manager=SimpleNamespace(device_map={dev.id: dev})
            )
        )
        self.assertIsNone(lookup([]))
        self.assertEqual(lookup([entry])["device_id"], dev.id)
        self.assertIsNone(profiles.from_sharing([entry], "another-device"))
        dev.category = "other"
        self.assertIsNone(lookup([entry]))
        dev.category = "jtmspro"
        dev.local_key = ""
        self.assertIsNone(lookup([entry]))

    def test_entity_platforms(self):
        p = profiles._load_profile_sync("0w6ulw3t")
        entry = SimpleNamespace(
            runtime_data=SimpleNamespace(
                coordinators={"fixture": SimpleNamespace(profile=p)}
            )
        )
        added = []
        for platform in ("sensor", "lock", "switch"):
            setup = load_function(
                platform + ".py",
                "async_setup_entry",
                TuyaBLEBatterySensor=lambda *_: "battery",
                MotorReport=lambda *_: "motor",
            )
            asyncio.run(setup(None, entry, added.extend))
        self.assertEqual(added, ["battery", "motor"])

    def test_no_status_writes(self):
        from unittest.mock import AsyncMock, Mock

        session = Mock(
            _collect=AsyncMock(return_value=[]), async_send_dp_raw=AsyncMock()
        )
        coord = SimpleNamespace(
            _profile=profiles._load_profile_sync("0w6ulw3t"), _session=session
        )
        asyncio.run(
            load_function("coordinator.py", "_fetch_status", _LOGGER=Mock())(coord)
        )
        session._collect.assert_awaited_once()
        session.async_send_dp_raw.assert_not_called()

    def test_raw_motor(self):
        self.assertEqual(profiles.parse_dp_value(b"\x01", "motor_report"), 1)
        self.assertIsNone(profiles.parse_dp_value(b"\x02", "motor_report"))

    def test_read_only(self):
        p = profiles._load_profile_sync("0w6ulw3t")
        self.assertEqual(set(p["entities"]), {"battery_sensor"})
        self.assertNotIn("trigger_dp", p["entities"]["battery_sensor"])
        self.assertFalse(p.get("services"))
        self.assertTrue(p["monitor_only"])
        self.assertEqual(p["state_map"]["47"]["key"], "motor_report")

    def test_identity(self):
        def check(mac, info):
            return profiles.verified_device(
                mac, info, "02:00:00:00:00:01", "example-device01"
            )

        info = dict(
            device_id="example-device01",
            product_id="0w6ulw3t",
            uuid="a" * 16,
            local_key="b" * 16,
        )
        self.assertTrue(check("02:00:00:00:00:01", info))
        self.assertFalse(check("02:00:00:00:00:02", info))
        for k in info:
            self.assertFalse(check("02:00:00:00:00:01", {**info, k: ""}))

    def test_battery(self):
        parse = lambda b: profiles.parse_dp_value(b, "battery_percent")
        self.assertEqual(parse(b"\x00\x00\x00\x41"), 65)
        for bad in [b"", b"\xff", b"\x00\x00\x00\x65"]:
            self.assertIsNone(parse(bad))
