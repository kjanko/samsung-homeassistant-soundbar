"""Tests for setup, entities and commands."""

import asyncio
from datetime import timedelta

import pytest
from homeassistant.components.media_player import (
    ATTR_INPUT_SOURCE,
    ATTR_MEDIA_VOLUME_LEVEL,
    ATTR_MEDIA_VOLUME_MUTED,
    ATTR_SOUND_MODE,
)
from homeassistant.components.media_player import (
    DOMAIN as MP_DOMAIN,
)
from homeassistant.const import CONF_HOST, STATE_OFF, STATE_ON, STATE_UNAVAILABLE
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.samsung_soundbar_ip.api import SoundbarConnectionError, SoundbarState
from custom_components.samsung_soundbar_ip.const import DOMAIN

from .conftest import HOST, UDN

MP = "media_player.q990d"


@pytest.fixture
async def entry(hass, client):
    entry = MockConfigEntry(domain=DOMAIN, unique_id=UDN, data={CONF_HOST: HOST}, title="Q990D")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def _poll(hass):
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=10))
    await hass.async_block_till_done()


async def test_entities_are_created(hass, entry):
    state = hass.states.get(MP)
    assert state.state == STATE_ON
    assert state.attributes[ATTR_MEDIA_VOLUME_LEVEL] == 0.1
    assert state.attributes[ATTR_INPUT_SOURCE] == "eARC"
    assert state.attributes[ATTR_SOUND_MODE] == "Adaptive"
    assert hass.states.get("sensor.q990d_audio_format").state == "MAT_PCM"
    assert hass.states.get("button.q990d_woofer_up") is not None
    assert hass.states.get("button.q990d_woofer_down") is not None


async def test_device_shows_firmware(hass, entry):
    from homeassistant.helpers import device_registry as dr

    (device,) = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert device.sw_version == "SAT-MT8532D24WWC-1072.1"
    assert device.model == "HW-Q990D"


async def test_volume_set_is_exact_and_shows_immediately(hass, entry, client):
    await hass.services.async_call(
        MP_DOMAIN, "volume_set", {"entity_id": MP, ATTR_MEDIA_VOLUME_LEVEL: 0.29}, blocking=True
    )
    client.set_volume.assert_awaited_once_with(29)
    assert hass.states.get(MP).attributes[ATTR_MEDIA_VOLUME_LEVEL] == 0.29


async def test_volume_steps_by_one(hass, entry, client):
    await hass.services.async_call(MP_DOMAIN, "volume_up", {"entity_id": MP}, blocking=True)
    client.volume_up.assert_awaited_once()
    assert hass.states.get(MP).attributes[ATTR_MEDIA_VOLUME_LEVEL] == 0.11


async def test_mute_sets_rather_than_toggles(hass, entry, client):
    await hass.services.async_call(
        MP_DOMAIN, "volume_mute", {"entity_id": MP, ATTR_MEDIA_VOLUME_MUTED: True}, blocking=True
    )
    client.set_muted.assert_awaited_once_with(True)
    assert hass.states.get(MP).attributes[ATTR_MEDIA_VOLUME_MUTED] is True


async def test_source_and_sound_mode_use_api_codes(hass, entry, client):
    await hass.services.async_call(
        MP_DOMAIN, "select_source", {"entity_id": MP, ATTR_INPUT_SOURCE: "Optical"}, blocking=True
    )
    client.set_source.assert_awaited_once_with("D_IN")
    await hass.services.async_call(
        MP_DOMAIN, "select_sound_mode", {"entity_id": MP, ATTR_SOUND_MODE: "Clear voice"}, blocking=True
    )
    client.set_sound_mode.assert_awaited_once_with("CLEARVOICE")
    assert hass.states.get(MP).attributes[ATTR_INPUT_SOURCE] == "Optical"


async def test_woofer_button(hass, entry, client):
    await hass.services.async_call("button", "press", {"entity_id": "button.q990d_woofer_up"}, blocking=True)
    client.woofer_up.assert_awaited_once()


async def test_off_soundbar_is_off_not_unavailable(hass, entry, client):
    client.get_state.return_value = SoundbarState(power=False)
    await _poll(hass)
    state = hass.states.get(MP)
    assert state.state == STATE_OFF
    assert ATTR_MEDIA_VOLUME_LEVEL not in state.attributes


async def test_short_blips_keep_last_state(hass, entry, client):
    client.get_state.side_effect = SoundbarConnectionError("timeout")
    await _poll(hass)
    await _poll(hass)
    assert hass.states.get(MP).state == STATE_ON
    assert hass.states.get(MP).attributes[ATTR_MEDIA_VOLUME_LEVEL] == 0.1
    await _poll(hass)
    assert hass.states.get(MP).state == STATE_UNAVAILABLE
    client.get_state.side_effect = None
    await _poll(hass)
    assert hass.states.get(MP).state == STATE_ON


async def test_diagnostics_redacts_ids(hass, entry):
    from custom_components.samsung_soundbar_ip.diagnostics import async_get_config_entry_diagnostics

    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["device"]["serial_number"] == "**REDACTED**"
    assert diag["state"]["volume"] == 10


async def test_rejected_sound_mode_is_hidden_and_reported(hass, entry, client):
    from homeassistant.components.media_player import ATTR_SOUND_MODE_LIST
    from homeassistant.exceptions import HomeAssistantError

    from custom_components.samsung_soundbar_ip.api import SoundbarRejectedError

    client.set_sound_mode.side_effect = SoundbarRejectedError("soundModeControl rejected")
    with pytest.raises(HomeAssistantError) as exc:
        await hass.services.async_call(
            MP_DOMAIN, "select_sound_mode", {"entity_id": MP, ATTR_SOUND_MODE: "Movie"}, blocking=True
        )
    assert exc.value.translation_key == "sound_mode_not_supported"
    assert "Movie" not in hass.states.get(MP).attributes[ATTR_SOUND_MODE_LIST]
    assert "Surround" in hass.states.get(MP).attributes[ATTR_SOUND_MODE_LIST]
    # Remembered in the entry, without reloading the integration
    assert entry.data["unsupported_sound_modes"] == ["MOVIE"]
    assert entry.state.name == "LOADED"
    assert hass.states.get(MP).state == STATE_ON


async def test_hidden_sound_modes_survive_a_reload(hass, entry):
    from homeassistant.components.media_player import ATTR_SOUND_MODE_LIST

    hass.config_entries.async_update_entry(entry, data={**entry.data, "unsupported_sound_modes": ["CLEARVOICE"]})
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert "Clear voice" not in hass.states.get(MP).attributes[ATTR_SOUND_MODE_LIST]


async def test_failed_command_is_a_readable_error(hass, entry, client):
    from homeassistant.exceptions import HomeAssistantError

    client.set_volume.side_effect = SoundbarConnectionError("timed out")
    with pytest.raises(HomeAssistantError) as exc:
        await hass.services.async_call(
            MP_DOMAIN, "volume_set", {"entity_id": MP, ATTR_MEDIA_VOLUME_LEVEL: 0.5}, blocking=True
        )
    assert exc.value.translation_key == "command_failed"
    assert hass.states.get(MP).attributes[ATTR_MEDIA_VOLUME_LEVEL] == 0.1


async def test_failed_button_press_is_a_readable_error(hass, entry, client):
    from homeassistant.exceptions import HomeAssistantError

    client.woofer_up.side_effect = SoundbarConnectionError("timed out")
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call("button", "press", {"entity_id": "button.q990d_woofer_up"}, blocking=True)


async def test_changing_options_still_reloads(hass, entry, client):
    from custom_components.samsung_soundbar_ip.const import CONF_SCAN_INTERVAL

    calls_before = client.get_info.await_count
    hass.config_entries.async_update_entry(entry, options={CONF_SCAN_INTERVAL: 5})
    await hass.async_block_till_done()
    assert client.get_info.await_count == calls_before + 1


async def _select(hass, **data):
    await hass.services.async_call(MP_DOMAIN, "select_source", {"entity_id": MP, **data}, blocking=True)


async def test_ignored_source_is_hidden_and_reported(hass, entry, client):
    from homeassistant.components.media_player import ATTR_INPUT_SOURCE_LIST
    from homeassistant.exceptions import HomeAssistantError

    from custom_components.samsung_soundbar_ip.api import SoundbarIgnoredError

    assert "HDMI 2" in hass.states.get(MP).attributes[ATTR_INPUT_SOURCE_LIST]
    client.set_source.side_effect = SoundbarIgnoredError("inputSelectControl accepted HDMI_IN2 but stayed on E_ARC")
    with pytest.raises(HomeAssistantError) as exc:
        await _select(hass, **{ATTR_INPUT_SOURCE: "HDMI 2"})
    assert exc.value.translation_key == "source_not_supported"
    assert exc.value.translation_placeholders == {"source": "HDMI 2"}
    sources = hass.states.get(MP).attributes[ATTR_INPUT_SOURCE_LIST]
    assert "HDMI 2" not in sources
    assert "HDMI 1" in sources
    # Remembered in the entry, without reloading the integration
    assert entry.data["unsupported_sources"] == ["HDMI_IN2"]
    assert entry.state.name == "LOADED"
    assert hass.states.get(MP).state == STATE_ON
    assert hass.states.get(MP).attributes[ATTR_INPUT_SOURCE] == "eARC"


async def test_refused_source_is_hidden_too(hass, entry, client):
    from homeassistant.exceptions import HomeAssistantError

    from custom_components.samsung_soundbar_ip.api import SoundbarRejectedError

    client.set_source.side_effect = SoundbarRejectedError("inputSelectControl rejected")
    with pytest.raises(HomeAssistantError):
        await _select(hass, **{ATTR_INPUT_SOURCE: "HDMI 2"})
    assert entry.data["unsupported_sources"] == ["HDMI_IN2"]


async def test_unconfirmed_source_is_reported_but_not_hidden(hass, entry, client):
    import aiohttp
    from homeassistant.components.media_player import ATTR_INPUT_SOURCE_LIST
    from homeassistant.exceptions import HomeAssistantError

    from custom_components.samsung_soundbar_ip.api import SoundbarClient

    from .test_api import FakeSession, FakeSoundbar

    # The real client logic: the first read back shows the old input, every later one fails
    fake = FakeSoundbar(ignored_sources=["HDMI_IN2"])
    dispatch = fake.dispatch
    reads = []

    def flaky(method, params):
        if method == "inputSelectControl" and "inputSource" not in params:
            reads.append(True)
            if len(reads) > 2:  # one read before the set, one read back
                raise aiohttp.ClientConnectionError("blip")
        return dispatch(method, params)

    fake.dispatch = flaky
    real = SoundbarClient("192.0.2.1", FakeSession(fake), confirm_interval=0.001, readback_timeout=0.02)
    client.set_source.side_effect = real.set_source

    with pytest.raises(HomeAssistantError) as exc:
        await _select(hass, **{ATTR_INPUT_SOURCE: "HDMI 2"})
    assert exc.value.translation_key == "not_confirmed"
    assert exc.value.translation_placeholders == {"setting": "HDMI 2"}
    assert "HDMI 2" in hass.states.get(MP).attributes[ATTR_INPUT_SOURCE_LIST]
    assert "unsupported_sources" not in entry.data


async def test_hidden_sources_survive_a_reload(hass, entry):
    from homeassistant.components.media_player import ATTR_INPUT_SOURCE_LIST

    hass.config_entries.async_update_entry(entry, data={**entry.data, "unsupported_sources": ["HDMI_IN2"]})
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert "HDMI 2" not in hass.states.get(MP).attributes[ATTR_INPUT_SOURCE_LIST]


async def test_ignored_source_while_off_is_reported_but_not_remembered(hass, entry, client):
    from homeassistant.components.media_player import ATTR_INPUT_SOURCE_LIST
    from homeassistant.exceptions import HomeAssistantError

    from custom_components.samsung_soundbar_ip.api import SoundbarIgnoredError

    client.get_state.return_value = SoundbarState(power=False)
    client.get_power.return_value = False
    await _poll(hass)
    assert hass.states.get(MP).state == STATE_OFF
    client.set_source.side_effect = SoundbarIgnoredError("inputSelectControl accepted HDMI_IN2 but stayed on E_ARC")
    with pytest.raises(HomeAssistantError) as exc:
        await _select(hass, **{ATTR_INPUT_SOURCE: "HDMI 2"})
    assert exc.value.translation_key == "not_while_off"
    assert exc.value.translation_placeholders == {"setting": "HDMI 2"}
    assert "unsupported_sources" not in entry.data
    assert "HDMI 2" in hass.states.get(MP).attributes[ATTR_INPUT_SOURCE_LIST]


async def test_ignored_sound_mode_while_off_is_reported_but_not_remembered(hass, entry, client):
    from homeassistant.components.media_player import ATTR_SOUND_MODE_LIST
    from homeassistant.exceptions import HomeAssistantError

    from custom_components.samsung_soundbar_ip.api import SoundbarIgnoredError

    client.get_state.return_value = SoundbarState(power=False)
    client.get_power.return_value = False
    await _poll(hass)
    client.set_sound_mode.side_effect = SoundbarIgnoredError("soundModeControl accepted MUSIC but stayed on ADAPTIVE")
    with pytest.raises(HomeAssistantError) as exc:
        await hass.services.async_call(
            MP_DOMAIN, "select_sound_mode", {"entity_id": MP, ATTR_SOUND_MODE: "Music"}, blocking=True
        )
    assert exc.value.translation_key == "not_while_off"
    assert exc.value.translation_placeholders == {"setting": "Music"}
    assert "unsupported_sound_modes" not in entry.data
    assert "Music" in hass.states.get(MP).attributes[ATTR_SOUND_MODE_LIST]


@pytest.mark.parametrize(
    "power_read", [[False, False], SoundbarConnectionError("timeout")], ids=["off", "unreadable"]
)
async def test_ignored_selection_is_not_remembered_unless_the_bar_reports_on(hass, entry, client, power_read):
    from homeassistant.exceptions import HomeAssistantError

    from custom_components.samsung_soundbar_ip.api import SoundbarIgnoredError

    # Turned off with its remote since the last poll: HA still shows on
    client.get_power.side_effect = power_read
    client.set_source.side_effect = SoundbarIgnoredError("inputSelectControl accepted HDMI_IN2 but stayed on E_ARC")
    client.set_sound_mode.side_effect = SoundbarIgnoredError("soundModeControl accepted MUSIC but stayed on ADAPTIVE")
    assert hass.states.get(MP).state == STATE_ON
    for service, data in (
        ("select_source", {ATTR_INPUT_SOURCE: "HDMI 2"}),
        ("select_sound_mode", {ATTR_SOUND_MODE: "Music"}),
    ):
        with pytest.raises(HomeAssistantError) as exc:
            await hass.services.async_call(MP_DOMAIN, service, {"entity_id": MP, **data}, blocking=True)
        assert exc.value.translation_key == "not_while_off"
    assert "unsupported_sources" not in entry.data
    assert "unsupported_sound_modes" not in entry.data


async def test_ignored_sound_mode_is_hidden_after_first_try(hass, entry, client):
    from homeassistant.components.media_player import ATTR_SOUND_MODE_LIST
    from homeassistant.exceptions import HomeAssistantError

    from custom_components.samsung_soundbar_ip.api import SoundbarIgnoredError

    client.set_sound_mode.side_effect = SoundbarIgnoredError("soundModeControl accepted MUSIC but stayed on ADAPTIVE")
    with pytest.raises(HomeAssistantError) as exc:
        await hass.services.async_call(
            MP_DOMAIN, "select_sound_mode", {"entity_id": MP, ATTR_SOUND_MODE: "Music"}, blocking=True
        )
    assert exc.value.translation_key == "sound_mode_not_supported"
    modes = hass.states.get(MP).attributes[ATTR_SOUND_MODE_LIST]
    assert "Music" not in modes
    assert "Game" in modes
    assert entry.data["unsupported_sound_modes"] == ["MUSIC"]
    assert hass.states.get(MP).attributes[ATTR_SOUND_MODE] == "Adaptive"


async def test_unconfirmed_sound_mode_is_reported_but_not_hidden(hass, entry, client):
    from homeassistant.components.media_player import ATTR_SOUND_MODE_LIST
    from homeassistant.exceptions import HomeAssistantError

    from custom_components.samsung_soundbar_ip.api import SoundbarUnconfirmedError

    client.set_sound_mode.side_effect = SoundbarUnconfirmedError("could not confirm soundModeControl MUSIC")
    with pytest.raises(HomeAssistantError) as exc:
        await hass.services.async_call(
            MP_DOMAIN, "select_sound_mode", {"entity_id": MP, ATTR_SOUND_MODE: "Music"}, blocking=True
        )
    assert exc.value.translation_key == "not_confirmed"
    assert exc.value.translation_placeholders == {"setting": "Music"}
    assert "Music" in hass.states.get(MP).attributes[ATTR_SOUND_MODE_LIST]
    assert "unsupported_sound_modes" not in entry.data


async def test_value_read_back_is_shown_when_it_differs_from_the_request(hass, entry, client):
    # E.g. the TV switched input while the change was being confirmed
    client.set_source.side_effect = None
    client.set_source.return_value = "BT"
    client.set_sound_mode.side_effect = None
    client.set_sound_mode.return_value = "GAME"
    await _select(hass, **{ATTR_INPUT_SOURCE: "Optical"})
    await hass.services.async_call(
        MP_DOMAIN, "select_sound_mode", {"entity_id": MP, ATTR_SOUND_MODE: "Surround"}, blocking=True
    )
    assert hass.states.get(MP).attributes[ATTR_INPUT_SOURCE] == "Bluetooth"
    assert hass.states.get(MP).attributes[ATTR_SOUND_MODE] == "Game"


async def _pending_turn_on(hass, entry, client):
    """The real client logic on a soundbar that is off and ignores the first powerOn."""
    from custom_components.samsung_soundbar_ip.api import SoundbarClient

    from .test_api import FakeSession, FakeSoundbar

    fake = FakeSoundbar(power=False, ignore_power_on=1)
    real = SoundbarClient("192.0.2.1", FakeSession(fake), confirm_interval=0.05, power_on_timeout=0.5)
    client.set_power.side_effect = real.set_power
    client.cancel_power_on.side_effect = lambda: real.cancel_power_on()
    client.get_state.side_effect = real.get_state
    await entry.runtime_data.async_refresh()
    assert hass.states.get(MP).state == STATE_OFF
    turn_on = asyncio.create_task(
        hass.services.async_call(MP_DOMAIN, "turn_on", {"entity_id": MP}, blocking=True)
    )
    await asyncio.sleep(0.1)
    assert fake.power_commands == ["powerOn"]
    return fake, turn_on


async def test_turn_off_cancels_a_pending_turn_on(hass, entry, client):
    fake, turn_on = await _pending_turn_on(hass, entry, client)
    await hass.services.async_call(MP_DOMAIN, "turn_off", {"entity_id": MP}, blocking=True)
    await turn_on
    await hass.async_block_till_done()
    assert fake.power_commands == ["powerOn", "powerOff"]
    assert not fake.power
    assert hass.states.get(MP).state == STATE_OFF


async def test_turn_off_cancels_a_queued_turn_on(hass, entry, client):
    fake, first = await _pending_turn_on(hass, entry, client)
    second = asyncio.create_task(
        hass.services.async_call(MP_DOMAIN, "turn_on", {"entity_id": MP}, blocking=True)
    )
    await asyncio.sleep(0.05)
    await hass.services.async_call(MP_DOMAIN, "turn_off", {"entity_id": MP}, blocking=True)
    await asyncio.gather(first, second)
    await hass.async_block_till_done()
    assert fake.power_commands == ["powerOn", "powerOff"]
    assert hass.states.get(MP).state == STATE_OFF


async def test_turn_off_drops_commands_queued_behind_a_turn_on(hass, entry, client):
    fake, turn_on = await _pending_turn_on(hass, entry, client)
    volume = asyncio.create_task(
        hass.services.async_call(
            MP_DOMAIN, "volume_set", {"entity_id": MP, ATTR_MEDIA_VOLUME_LEVEL: 0.5}, blocking=True
        )
    )
    await asyncio.sleep(0.05)
    await hass.services.async_call(MP_DOMAIN, "turn_off", {"entity_id": MP}, blocking=True)
    await asyncio.gather(turn_on, volume)
    client.set_volume.assert_not_awaited()
    assert fake.power_commands == ["powerOn", "powerOff"]


async def test_turn_on_again_after_turn_off_shows_on_without_waiting_for_a_poll(hass, entry, client):
    fake, first = await _pending_turn_on(hass, entry, client)
    await hass.services.async_call(MP_DOMAIN, "turn_off", {"entity_id": MP}, blocking=True)
    await hass.services.async_call(MP_DOMAIN, "turn_on", {"entity_id": MP}, blocking=True)
    await first
    assert fake.power
    assert hass.states.get(MP).state == STATE_ON


async def test_unloading_cancels_a_pending_turn_on(hass, entry, client):
    # A reload builds a new client, so the old one mustn't send powerOn again: it could undo a later turn_off
    fake, turn_on = await _pending_turn_on(hass, entry, client)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await turn_on
    assert fake.power_commands == ["powerOn"]


async def test_other_commands_still_run_one_at_a_time(hass, entry, client):
    release = asyncio.Event()

    async def slow_set_source(code):
        await release.wait()
        return code

    client.set_source.side_effect = slow_set_source
    select = asyncio.create_task(_select(hass, **{ATTR_INPUT_SOURCE: "Optical"}))
    volume = asyncio.create_task(
        hass.services.async_call(
            MP_DOMAIN, "volume_set", {"entity_id": MP, ATTR_MEDIA_VOLUME_LEVEL: 0.5}, blocking=True
        )
    )
    await asyncio.sleep(0.05)
    client.set_volume.assert_not_awaited()
    release.set()
    await asyncio.gather(select, volume)
    client.set_volume.assert_awaited_once_with(50)
