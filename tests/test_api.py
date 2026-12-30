"""Tests for the soundbar API client against a fake soundbar."""

import asyncio
import json
import sys
import unittest
from pathlib import Path
from typing import ClassVar

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "custom_components" / "samsung_soundbar_ip"))

import aiohttp
from api import (  # noqa: E402
    SoundbarApiError,
    SoundbarClient,
    SoundbarConnectionError,
    SoundbarIgnoredError,
    SoundbarRejectedError,
    SoundbarUnconfirmedError,
    parse_upnp_description,
)

UPNP_XML = """<?xml version="1.0"?>
<root xmlns="urn:samsung.com:device-1-0">
  <device>
    <deviceType>urn:samsung.com:device:IPControlServer:1</deviceType>
    <friendlyName>Q990D</friendlyName>
    <modelName>HW-Q990D</modelName>
    <serialNumber>SERIAL123</serialNumber>
    <UDN>uuid:00000000-aaaa-bbbb-cccc-dddddddddddd</UDN>
  </device>
</root>"""


class FakeSoundbar:
    """Mimics the JSON-RPC API of a HW-Q990D."""

    def __init__(
        self,
        *,
        volume_control=True,
        mute_control=True,
        power=True,
        ignored_sources=(),
        refused_sound_modes=(),
        ignored_sound_modes=(),
        ignore_power_on=0,
    ):
        self.volume = 10
        self.muted = False
        self.power = power
        self.source = "E_ARC"
        self.sound_mode = "ADAPTIVE"
        self.volume_control = volume_control
        self.mute_control = mute_control
        # Like a HW-Q800H: some inputs/modes are accepted but silently ignored, some are refused,
        # and the first powerOn requests after a long standby can be accepted but ignored
        self.ignored_sources = set(ignored_sources)
        self.refused_sound_modes = set(refused_sound_modes)
        self.ignored_sound_modes = set(ignored_sound_modes)
        self.ignore_power_on = ignore_power_on
        self.power_commands: list[str] = []
        self.tokens: set[str] = set()
        self.token_counter = 0
        self.calls: list[str] = []
        self.in_flight = 0
        self.max_in_flight = 0
        self.tizen_info = {"device": {"firmwareVersion": "SAT-MT8532D24WWC-1072.1", "ModelNumber": "HW-Q990D"}}

    def drop_tokens(self):
        self.tokens.clear()

    async def handle(self, raw: str) -> dict:
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            await asyncio.sleep(0.005)
            body = json.loads(raw)
            return self.dispatch(body["method"], body.get("params", {}))
        finally:
            self.in_flight -= 1

    def dispatch(self, method, params):
        self.calls.append(method)
        if method == "createAccessToken":
            self.token_counter += 1
            token = f"tok{self.token_counter}"
            self.tokens.add(token)
            return {"jsonrpc": "2.0", "id": "1", "result": {"AccessToken": token}}
        if params.get("AccessToken") not in self.tokens:
            return {"code": -32700, "message": "Parse error"}
        value = {k: v for k, v in params.items() if k != "AccessToken"}
        ok = {"jsonrpc": "2.0", "id": "1", "result": {"success": True}}

        def result(**r):
            return {"jsonrpc": "2.0", "id": "1", "result": r}

        if method == "powerControl":
            if "power" in value:
                self.power_commands.append(value["power"])
                if value["power"] == "powerOn" and self.ignore_power_on > 0:
                    self.ignore_power_on -= 1
                    return ok
                self.power = value["power"] == "powerOn"
                return ok
            return result(power="powerOn" if self.power else "powerOff")
        if method == "getVolume":
            return result(volume=str(self.volume))
        if method == "getMute":
            return result(mute=self.muted)
        if method == "volumeControl" and self.volume_control:
            if "volume" in value:
                if not 0 <= value["volume"] <= 100:
                    return result(success=False)
                self.volume = value["volume"]
                return ok
            return result(volume=str(self.volume))
        if method == "muteControl" and self.mute_control:
            if "mute" in value:
                self.muted = value["mute"]
                return ok
            return result(mute=self.muted)
        if method == "remoteKeyControl":
            key = value["remoteKey"]
            if key == "VOL_UP":
                self.volume += 1
            elif key == "VOL_DOWN":
                self.volume -= 1
            elif key == "MUTE":
                self.muted = not self.muted
            return ok
        if method == "inputSelectControl":
            if "inputSource" in value:
                if value["inputSource"] not in self.ignored_sources:
                    self.source = value["inputSource"]
                return ok
            return result(inputSource=self.source)
        if method == "soundModeControl":
            if "soundMode" in value:
                if value["soundMode"] in self.refused_sound_modes:
                    return result(success=False)
                if value["soundMode"] not in self.ignored_sound_modes:
                    self.sound_mode = value["soundMode"]
                return ok
            return result(soundMode=self.sound_mode)
        if method == "getCodec":
            return result(codec="MAT_PCM")
        if method == "getIdentifier":
            return result(identifier="22_AV_HW-Q990D")
        return {"jsonrpc": "2.0", "id": "1", "error": {"code": -32601, "message": "Method not found"}}


class FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def raise_for_status(self):
        pass

    async def json(self, content_type=None):
        return self._payload

    async def text(self):
        return self._payload


class FakeSession:
    """Stands in for aiohttp.ClientSession, so the tests open no sockets."""

    def __init__(self, soundbar: FakeSoundbar | None):
        self._soundbar = soundbar

    def post(self, url, *, data, **kwargs):
        if self._soundbar is None:
            raise aiohttp.ClientConnectionError("Connection refused")
        return _Pending(self._soundbar.handle(data))

    def get(self, url, **kwargs):
        if self._soundbar is None:
            raise aiohttp.ClientConnectionError("Connection refused")
        if url.endswith("/api/v2/"):
            if self._soundbar.tizen_info is None:
                raise aiohttp.ClientConnectionError("Connection refused")
            return FakeResponse(self._soundbar.tizen_info)
        return FakeResponse(UPNP_XML)


class _Pending:
    """Async context manager that awaits the fake soundbar's reply on enter."""

    def __init__(self, coro):
        self._coro = coro

    async def __aenter__(self):
        return FakeResponse(await self._coro)

    async def __aexit__(self, *exc):
        return False



class ClientTestCase(unittest.IsolatedAsyncioTestCase):
    fake_kwargs: dict = {}
    # Tiny waits keep the suite fast
    client_kwargs: ClassVar[dict] = {"confirm_interval": 0.001, "power_on_timeout": 0.02, "readback_timeout": 0.02}

    async def asyncSetUp(self):
        self.fake = FakeSoundbar(**self.fake_kwargs)
        self.client = SoundbarClient("192.0.2.1", FakeSession(self.fake), **self.client_kwargs)


class TestTokens(ClientTestCase):
    async def test_token_is_created_once_and_reused(self):
        await self.client.get_volume()
        await self.client.get_volume()
        self.assertEqual(self.fake.calls.count("createAccessToken"), 1)

    async def test_dropped_token_is_renewed_and_call_retried(self):
        self.assertEqual(await self.client.get_volume(), 10)
        self.fake.drop_tokens()
        self.fake.volume = 12
        self.assertEqual(await self.client.get_volume(), 12)
        self.assertEqual(self.fake.calls.count("createAccessToken"), 2)

    async def test_persistent_parse_error_raises_instead_of_looping(self):
        self.fake.dispatch_orig = self.fake.dispatch
        self.fake.dispatch = lambda m, p: (
            self.fake.dispatch_orig(m, p) if m == "createAccessToken" else {"code": -32700, "message": "Parse error"}
        )
        with self.assertRaises(SoundbarApiError) as ctx:
            await self.client.get_volume()
        self.assertEqual(ctx.exception.code, -32700)


class TestState(ClientTestCase):
    async def test_full_state_when_on(self):
        state = await self.client.get_state()
        self.assertTrue(state.power)
        self.assertEqual(state.volume, 10)
        self.assertFalse(state.muted)
        self.assertEqual(state.source, "E_ARC")
        self.assertEqual(state.sound_mode, "ADAPTIVE")
        self.assertEqual(state.codec, "MAT_PCM")

    async def test_only_power_is_read_when_off(self):
        self.fake.power = False
        state = await self.client.get_state()
        self.assertFalse(state.power)
        self.assertIsNone(state.volume)
        self.assertNotIn("getVolume", self.fake.calls)

    async def test_requests_are_serialized(self):
        await asyncio.gather(*(self.client.get_state() for _ in range(5)))
        self.assertEqual(self.fake.max_in_flight, 1)

    async def test_info_combines_upnp_and_identifier(self):
        info = await self.client.get_info()
        self.assertEqual(info.model, "HW-Q990D")
        self.assertEqual(info.name, "Q990D")
        self.assertEqual(info.serial_number, "SERIAL123")
        self.assertEqual(info.udn, "00000000-aaaa-bbbb-cccc-dddddddddddd")
        self.assertEqual(info.identifier, "22_AV_HW-Q990D")
        self.assertEqual(info.firmware, "SAT-MT8532D24WWC-1072.1")

    async def test_info_without_tizen_port(self):
        self.fake.tizen_info = None
        info = await self.client.get_info()
        self.assertIsNone(info.firmware)
        self.assertEqual(info.model, "HW-Q990D")


class TestVolume(ClientTestCase):
    async def test_set_volume_is_one_request(self):
        await self.client.set_volume(85)
        self.assertEqual(self.fake.volume, 85)
        self.assertNotIn("remoteKeyControl", self.fake.calls)

    async def test_rejected_value_raises(self):
        with self.assertRaises(ValueError):
            await self.client.set_volume(101)
        self.fake.volume_control = True
        self.fake.volume = 10
        with self.assertRaises(SoundbarRejectedError):
            await self.client._set("volumeControl", volume=150)


class TestVolumeFallback(ClientTestCase):
    fake_kwargs = {"volume_control": False}

    async def test_steps_when_volume_control_is_missing_and_remembers(self):
        await self.client.set_volume(13)
        self.assertEqual(self.fake.volume, 13)
        self.assertEqual(self.fake.calls.count("remoteKeyControl"), 3)
        await self.client.set_volume(11)
        self.assertEqual(self.fake.volume, 11)
        self.assertEqual(self.fake.calls.count("volumeControl"), 1)


class TestMute(ClientTestCase):
    async def test_set_mute_directly(self):
        await self.client.set_muted(True)
        self.assertTrue(self.fake.muted)
        await self.client.set_muted(True)
        self.assertTrue(self.fake.muted)
        self.assertNotIn("remoteKeyControl", self.fake.calls)


class TestMuteFallback(ClientTestCase):
    fake_kwargs = {"mute_control": False}

    async def test_toggle_only_when_state_differs(self):
        await self.client.set_muted(False)
        self.assertFalse(self.fake.muted)
        self.assertNotIn("remoteKeyControl", self.fake.calls)
        await self.client.set_muted(True)
        self.assertTrue(self.fake.muted)
        await self.client.set_muted(True)
        self.assertTrue(self.fake.muted)


class TestPowerOn(ClientTestCase):
    fake_kwargs: ClassVar[dict] = {"power": False}

    async def test_power_on_is_sent_once_when_it_works(self):
        await self.client.set_power(True)
        self.assertTrue(self.fake.power)
        self.assertEqual(self.fake.power_commands, ["powerOn"])

    async def test_ignored_power_on_is_retried_once(self):
        self.fake.ignore_power_on = 1
        await self.client.set_power(True)
        self.assertTrue(self.fake.power)
        self.assertEqual(self.fake.power_commands, ["powerOn", "powerOn"])

    async def test_power_on_that_stays_ignored_raises(self):
        self.fake.ignore_power_on = 2
        with self.assertRaises(SoundbarApiError) as ctx:
            await self.client.set_power(True)
        self.assertEqual(str(ctx.exception), "192.0.2.1 did not turn on")
        self.assertFalse(self.fake.power)
        self.assertEqual(self.fake.power_commands, ["powerOn", "powerOn"])

    async def test_power_on_that_works_at_once_is_confirmed_by_one_read(self):
        # Confirmed by reading back, so a bar that is on after the first request isn't asked again
        await self.client.set_power(True)
        self.assertEqual(self.fake.calls.count("powerControl"), 2)  # one set, one read

    async def test_power_on_that_is_confirmed_at_once_does_not_wait(self):
        client = SoundbarClient("192.0.2.1", FakeSession(self.fake), confirm_interval=60, power_on_timeout=120)
        await asyncio.wait_for(client.set_power(True), timeout=2)
        self.assertTrue(self.fake.power)

    async def test_read_errors_while_confirming_keep_polling(self):
        failures = [aiohttp.ClientConnectionError("blip")] * 2
        dispatch = self.fake.dispatch

        def flaky(method, params):
            if method == "powerControl" and "power" not in params and failures:
                raise failures.pop()
            return dispatch(method, params)

        self.fake.dispatch = flaky
        client = SoundbarClient("192.0.2.1", FakeSession(self.fake), confirm_interval=0.001, power_on_timeout=0.5)
        await client.set_power(True)
        self.assertTrue(self.fake.power)
        self.assertEqual(self.fake.power_commands, ["powerOn"])

    async def test_power_on_with_no_readable_state_is_resent_once_then_raises(self):
        dispatch = self.fake.dispatch

        def unreadable(method, params):
            if method == "powerControl" and "power" not in params:
                raise aiohttp.ClientConnectionError("blip")
            return dispatch(method, params)

        self.fake.dispatch = unreadable
        with self.assertRaises(SoundbarApiError) as ctx:
            await self.client.set_power(True)
        self.assertEqual(str(ctx.exception), "192.0.2.1 did not turn on")
        self.assertEqual(self.fake.power_commands, ["powerOn", "powerOn"])

    async def test_power_off_during_a_pending_power_on_wins(self):
        self.fake.ignore_power_on = 1  # the confirm sees the soundbar still off
        read_back = asyncio.Event()
        dispatch = self.fake.dispatch

        def note_read(method, params):
            if method == "powerControl" and "power" not in params:
                read_back.set()
            return dispatch(method, params)

        self.fake.dispatch = note_read
        client = SoundbarClient("192.0.2.1", FakeSession(self.fake), confirm_interval=0.05, power_on_timeout=0.3)
        power_on = asyncio.create_task(client.set_power(True))
        await read_back.wait()
        await client.set_power(False)
        await power_on
        self.assertFalse(self.fake.power)
        self.assertEqual(self.fake.power_commands, ["powerOn", "powerOff"])

    async def test_power_off_is_unchanged(self):
        self.fake.power = True
        await self.client.set_power(False)
        self.assertFalse(self.fake.power)
        self.assertEqual(self.fake.power_commands, ["powerOff"])
        self.assertEqual(self.fake.calls.count("powerControl"), 1)  # no read back

    async def test_lock_is_not_held_while_waiting_for_power_on(self):
        self.fake.ignore_power_on = 1
        client = SoundbarClient(
            "192.0.2.1",
            FakeSession(self.fake),
            confirm_interval=0.1,
            power_on_timeout=0.3,
        )
        finished = []

        async def power_on():
            await client.set_power(True)
            finished.append("power")

        async def volume():
            await client.get_volume()
            finished.append("volume")

        await asyncio.gather(power_on(), volume())
        self.assertEqual(finished, ["volume", "power"])
        self.assertEqual(self.fake.max_in_flight, 1)

    async def test_requests_stay_serialized_while_confirming(self):
        self.fake.ignore_power_on = 1
        await asyncio.gather(self.client.set_power(True), *(self.client.get_state() for _ in range(3)))
        self.assertEqual(self.fake.max_in_flight, 1)


class TestSourceAndSoundMode(ClientTestCase):
    fake_kwargs: ClassVar[dict] = {
        "ignored_sources": ["HDMI_IN2"],
        "refused_sound_modes": ["MOVIE"],
        "ignored_sound_modes": ["MUSIC"],
    }

    async def test_set_source_ok_when_readback_matches(self):
        self.assertEqual(await self.client.set_source("D_IN"), "D_IN")
        self.assertEqual(self.fake.source, "D_IN")
        self.assertEqual(self.fake.calls.count("inputSelectControl"), 3)  # one read before, one set, one read back

    async def test_ignored_source_raises(self):
        with self.assertRaises(SoundbarIgnoredError) as ctx:
            await self.client.set_source("HDMI_IN2")
        self.assertEqual(str(ctx.exception), "inputSelectControl accepted HDMI_IN2 but stayed on E_ARC")
        self.assertEqual(self.fake.source, "E_ARC")

    async def test_set_sound_mode_ok_when_readback_matches(self):
        self.assertEqual(await self.client.set_sound_mode("GAME"), "GAME")
        self.assertEqual(self.fake.sound_mode, "GAME")

    async def test_ignored_sound_mode_raises(self):
        with self.assertRaises(SoundbarIgnoredError) as ctx:
            await self.client.set_sound_mode("MUSIC")
        self.assertEqual(str(ctx.exception), "soundModeControl accepted MUSIC but stayed on ADAPTIVE")

    async def test_refused_sound_mode_is_rejected_but_not_ignored(self):
        with self.assertRaises(SoundbarRejectedError) as ctx:
            await self.client.set_sound_mode("MOVIE")
        self.assertNotIsInstance(ctx.exception, SoundbarIgnoredError)
        # A refusal is not read back: one read before, one set
        self.assertEqual(self.fake.calls.count("soundModeControl"), 2)

    async def test_source_that_changed_to_something_else_is_not_ignored(self):
        # E.g. the TV switched input while we waited: return whatever the soundbar reports
        dispatch = self.fake.dispatch

        def tv_switches_input(method, params):
            reply = dispatch(method, params)
            if method == "inputSelectControl" and "inputSource" in params:
                self.fake.source = "BT"
            return reply

        self.fake.dispatch = tv_switches_input
        self.assertEqual(await self.client.set_source("HDMI_IN2"), "BT")

    async def test_sound_mode_that_changed_to_something_else_is_not_ignored(self):
        dispatch = self.fake.dispatch

        def other_change(method, params):
            reply = dispatch(method, params)
            if method == "soundModeControl" and "soundMode" in params:
                self.fake.sound_mode = "GAME"
            return reply

        self.fake.dispatch = other_change
        self.assertEqual(await self.client.set_sound_mode("MUSIC"), "GAME")

    async def test_selecting_the_current_value_is_sent_but_not_polled(self):
        self.assertEqual(await self.client.set_source("E_ARC"), "E_ARC")
        self.assertEqual(await self.client.set_sound_mode("ADAPTIVE"), "ADAPTIVE")
        # One read before and one set each, no read back
        self.assertEqual(self.fake.calls.count("inputSelectControl"), 2)
        self.assertEqual(self.fake.calls.count("soundModeControl"), 2)

    async def test_change_that_is_confirmed_at_once_does_not_wait(self):
        client = SoundbarClient("192.0.2.1", FakeSession(self.fake), confirm_interval=60, readback_timeout=120)
        await asyncio.wait_for(client.set_source("D_IN"), timeout=2)
        await asyncio.wait_for(client.set_sound_mode("GAME"), timeout=2)
        self.assertEqual((self.fake.source, self.fake.sound_mode), ("D_IN", "GAME"))

    async def test_unreadable_source_is_inconclusive_and_is_not_ignored(self):
        dispatch = self.fake.dispatch
        set_sent = []
        failed_reads = []

        def unreadable_after_set(method, params):
            if method == "inputSelectControl" and "inputSource" in params:
                set_sent.append(True)
            elif method == "inputSelectControl" and set_sent:
                failed_reads.append(True)
                raise aiohttp.ClientConnectionError("blip")
            return dispatch(method, params)

        self.fake.dispatch = unreadable_after_set
        with self.assertRaises(SoundbarUnconfirmedError) as ctx:
            await self.client.set_source("D_IN")
        # Nothing here makes the entity hide the input
        self.assertNotIsInstance(ctx.exception, SoundbarRejectedError)
        self.assertIsInstance(ctx.exception.__cause__, SoundbarConnectionError)
        # It kept polling until the deadline
        self.assertGreater(len(failed_reads), 1)

    def _fail_after_first_read_back(self, method):
        """The first read after the set answers, every later one fails."""
        dispatch = self.fake.dispatch
        reads_after_set = None

        def flaky(called, params):
            nonlocal reads_after_set
            if called == method:
                if params.keys() - {"AccessToken"}:
                    reads_after_set = 0
                elif reads_after_set is not None:
                    reads_after_set += 1
                    if reads_after_set > 1:
                        raise aiohttp.ClientConnectionError("blip")
            return dispatch(called, params)

        self.fake.dispatch = flaky

    async def test_old_source_then_failed_reads_is_inconclusive(self):
        self._fail_after_first_read_back("inputSelectControl")
        with self.assertRaises(SoundbarUnconfirmedError) as ctx:
            await self.client.set_source("HDMI_IN2")
        self.assertNotIsInstance(ctx.exception, SoundbarRejectedError)
        self.assertEqual(str(ctx.exception), "could not confirm inputSelectControl HDMI_IN2")
        self.assertIsInstance(ctx.exception.__cause__, SoundbarConnectionError)

    async def test_old_sound_mode_then_failed_reads_is_inconclusive(self):
        self._fail_after_first_read_back("soundModeControl")
        with self.assertRaises(SoundbarUnconfirmedError) as ctx:
            await self.client.set_sound_mode("MUSIC")
        self.assertNotIsInstance(ctx.exception, SoundbarRejectedError)
        self.assertEqual(str(ctx.exception), "could not confirm soundModeControl MUSIC")
        self.assertIsInstance(ctx.exception.__cause__, SoundbarConnectionError)

    async def test_ignored_is_a_kind_of_rejected(self):
        self.assertTrue(issubclass(SoundbarIgnoredError, SoundbarRejectedError))

    async def test_requests_stay_serialized_while_confirming(self):
        await asyncio.gather(
            self.client.set_source("BT"),
            self.client.set_sound_mode("SURROUND"),
            self.client.get_state(),
        )
        self.assertEqual(self.fake.max_in_flight, 1)
        self.assertEqual((self.fake.source, self.fake.sound_mode), ("BT", "SURROUND"))


class TestConnection(unittest.IsolatedAsyncioTestCase):
    async def test_unreachable_soundbar_raises_connection_error(self):
        client = SoundbarClient("192.0.2.1", FakeSession(None))
        with self.assertRaises(SoundbarConnectionError):
            await client.get_volume()


class TestUpnpParsing(unittest.TestCase):
    def test_missing_fields_are_none(self):
        info = parse_upnp_description('<root xmlns="urn:x"><device><modelName>HW-S60D</modelName></device></root>')
        self.assertEqual(info.model, "HW-S60D")
        self.assertIsNone(info.udn)


if __name__ == "__main__":
    unittest.main()
