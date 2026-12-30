"""Media player entity for the soundbar."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from functools import wraps
from typing import Any, Concatenate

from homeassistant.components.media_player import (
    MediaPlayerDeviceClass,
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import SoundbarConfigEntry
from .api import SoundbarError, SoundbarRejectedError, SoundbarUnconfirmedError
from .const import DOMAIN, SOUND_MODES, SOURCES
from .coordinator import SoundbarCoordinator
from .entity import SoundbarEntity, soundbar_command

# Commands are queued per entity (the client still sends one request at a time);
# turn_off skips the queue so it can cancel a pending turn_on
PARALLEL_UPDATES = 0

_SOURCE_CODES = {name: code for code, name in SOURCES.items()}
_SOUND_MODE_CODES = {name: code for code, name in SOUND_MODES.items()}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SoundbarConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    async_add_entities([SoundbarMediaPlayer(entry.runtime_data)])


def _queued[E: "SoundbarMediaPlayer", **P](
    func: Callable[Concatenate[E, P], Awaitable[None]],
) -> Callable[Concatenate[E, P], Coroutine[Any, Any, None]]:
    """Run a command after the ones before it, unless a turn_off came in while it waited."""

    @wraps(func)
    async def wrapper(self: E, *args: P.args, **kwargs: P.kwargs) -> None:
        turn_offs = self._turn_offs
        async with self._queue:
            if turn_offs == self._turn_offs:
                await func(self, *args, **kwargs)

    return wrapper


class SoundbarMediaPlayer(SoundbarEntity, MediaPlayerEntity):
    """The soundbar: power, volume, mute, input and sound mode."""

    _attr_name = None
    _attr_device_class = MediaPlayerDeviceClass.SPEAKER
    _attr_supported_features = (
        MediaPlayerEntityFeature.TURN_ON
        | MediaPlayerEntityFeature.TURN_OFF
        | MediaPlayerEntityFeature.VOLUME_SET
        | MediaPlayerEntityFeature.VOLUME_STEP
        | MediaPlayerEntityFeature.VOLUME_MUTE
        | MediaPlayerEntityFeature.SELECT_SOURCE
        | MediaPlayerEntityFeature.SELECT_SOUND_MODE
    )
    _attr_volume_step = 0.01

    def __init__(self, coordinator: SoundbarCoordinator) -> None:
        super().__init__(coordinator, None)
        self._queue = asyncio.Lock()
        # Counts turn_off calls (and removal), so commands queued before one can tell they were cancelled
        self._turn_offs = 0

    async def async_will_remove_from_hass(self) -> None:
        # A reload builds a new client: stop the old one from sending powerOn again
        self._turn_offs += 1
        self.coordinator.client.cancel_power_on()
        await super().async_will_remove_from_hass()

    @property
    def source_list(self) -> list[str]:
        # Inputs vary by model; ones this soundbar refused or ignored are hidden
        unsupported = self.coordinator.unsupported_sources
        return [name for code, name in SOURCES.items() if code not in unsupported]

    @property
    def sound_mode_list(self) -> list[str]:
        # Modes vary by model; ones this soundbar refused are hidden
        unsupported = self.coordinator.unsupported_sound_modes
        return [name for code, name in SOUND_MODES.items() if code not in unsupported]

    @property
    def state(self) -> MediaPlayerState:
        return MediaPlayerState.ON if self.coordinator.data.power else MediaPlayerState.OFF

    @property
    def volume_level(self) -> float | None:
        volume = self.coordinator.data.volume
        return None if volume is None else volume / 100

    @property
    def is_volume_muted(self) -> bool | None:
        return self.coordinator.data.muted

    @property
    def source(self) -> str | None:
        code = self.coordinator.data.source
        # Unknown inputs are shown as the raw code rather than hidden
        return SOURCES.get(code, code) if code else None

    @property
    def sound_mode(self) -> str | None:
        code = self.coordinator.data.sound_mode
        return SOUND_MODES.get(code, code) if code else None

    @soundbar_command
    @_queued
    async def async_turn_on(self) -> None:
        turn_offs = self._turn_offs
        await self.coordinator.client.set_power(True)
        # Volume, input etc. are only read while the soundbar is on. Refresh now, not debounced:
        # a delayed one would leave a quick off and on again showing off
        if turn_offs == self._turn_offs:
            await self.coordinator.async_refresh()

    @soundbar_command
    async def async_turn_off(self) -> None:
        self._turn_offs += 1
        await self.coordinator.client.set_power(False)
        self.coordinator.apply(power=False)

    @soundbar_command
    @_queued
    async def async_set_volume_level(self, volume: float) -> None:
        level = round(volume * 100)
        await self.coordinator.client.set_volume(level)
        self.coordinator.apply(volume=level)

    @soundbar_command
    @_queued
    async def async_volume_up(self) -> None:
        await self.coordinator.client.volume_up()
        self._apply_volume_step(+1)

    @soundbar_command
    @_queued
    async def async_volume_down(self) -> None:
        await self.coordinator.client.volume_down()
        self._apply_volume_step(-1)

    def _apply_volume_step(self, delta: int) -> None:
        if self.coordinator.data.volume is not None:
            self.coordinator.apply(volume=max(0, min(100, self.coordinator.data.volume + delta)))

    @soundbar_command
    @_queued
    async def async_mute_volume(self, mute: bool) -> None:
        await self.coordinator.client.set_muted(mute)
        self.coordinator.apply(muted=mute)

    async def _is_on_now(self) -> bool:
        # Read it fresh: the last poll may predate a turn-off. If it can't be read, hide nothing
        try:
            return await self.coordinator.client.get_power()
        except SoundbarError:
            return False

    @staticmethod
    def _not_while_off(setting: str) -> HomeAssistantError:
        # An off soundbar may ignore everything, so nothing is hidden or remembered
        return HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="not_while_off",
            translation_placeholders={"setting": setting},
        )

    @staticmethod
    def _not_confirmed(setting: str) -> HomeAssistantError:
        # The command was sent, so don't claim it failed, and don't hide anything
        return HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="not_confirmed",
            translation_placeholders={"setting": setting},
        )

    @soundbar_command
    @_queued
    async def async_select_source(self, source: str) -> None:
        code = _SOURCE_CODES.get(source, source)
        try:
            current = await self.coordinator.client.set_source(code)
        except SoundbarUnconfirmedError as err:
            raise self._not_confirmed(source) from err
        except SoundbarRejectedError as err:
            # Includes SoundbarIgnoredError: accepted but the input didn't change
            if not await self._is_on_now():
                raise self._not_while_off(source) from err
            self.coordinator.mark_source_unsupported(code)
            self.async_write_ha_state()
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="source_not_supported",
                translation_placeholders={"source": source},
            ) from err
        self.coordinator.apply(source=current)

    @soundbar_command
    @_queued
    async def async_select_sound_mode(self, sound_mode: str) -> None:
        code = _SOUND_MODE_CODES.get(sound_mode, sound_mode)
        try:
            current = await self.coordinator.client.set_sound_mode(code)
        except SoundbarUnconfirmedError as err:
            raise self._not_confirmed(sound_mode) from err
        except SoundbarRejectedError as err:
            if not await self._is_on_now():
                raise self._not_while_off(sound_mode) from err
            self.coordinator.mark_sound_mode_unsupported(code)
            self.async_write_ha_state()
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="sound_mode_not_supported",
                translation_placeholders={"sound_mode": sound_mode},
            ) from err
        self.coordinator.apply(sound_mode=current)
