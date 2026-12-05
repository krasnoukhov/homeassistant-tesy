"""DataUpdateCoordinator for the Tesy integration."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import logging
import time
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    ATTR_API,
    ATTR_POWER,
    DOMAIN,
    UPDATE_INTERVAL,
    USE_OLD_API,
)
from .features import (
    FEATURE_COUNTDOWN,
    FEATURE_READBACK,
    FEATURE_SCHEDULE,
    FEATURE_TIMEZONE,
    device_features,
)
from .helpers import poll_settled, tolerate_failed_poll
from .tesy import Tesy
from .tesy_oldapi import TesyOldApi
from .timezone import TZ_FIELD, posix_tz_for

_LOGGER = logging.getLogger(__name__)

RETRY_AFTER_FAILED_POLL = 5.0


class TesyCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Tesy Coordinator class."""

    def __init__(
        self,
        data: dict[str, Any],
        hass: HomeAssistant,
        scan_interval: int = UPDATE_INTERVAL,
    ) -> None:
        """Initialize."""
        if data.get(USE_OLD_API):
            self._client = TesyOldApi(data)
        else:
            self._client = Tesy(data)
        self._posix_tz_cache: dict[str, str | None] = {}
        self._refresh_unsub = None
        self._commands_in_flight = 0
        self._closed = False
        self._tz_lock = asyncio.Lock()
        # One request to the heater at a time: polls and commands never overlap,
        # so a read started before a write cannot report the pre-write state.
        self._io_lock = asyncio.Lock()
        # When the last _all reply arrived: its date is the heater clock then.
        self.data_received_at: datetime | None = None
        # The heater reports the previous heating flag for about a second after
        # power-on; Heating ignores it until the read-back poll.
        self.power_just_on = False
        self._power_on_at: float | None = None
        self._failed_polls = 0

        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=scan_interval),
        )

    def _validate(self) -> None:
        """Validate using Tesy API."""
        result = self._client.get_data()
        if result.get(ATTR_API) != "OK":
            raise ConnectionError
        return result

    async def async_validate_input(self) -> None:
        """Validate Tesy component."""
        return await self.hass.async_add_executor_job(self._validate)

    # Async update Data
    async def _async_update_data(self) -> dict[str, Any]:
        """Get new sensor data for Tesy component."""
        poll_started = time.monotonic()
        async with self._io_lock:
            if self._closed:  # unloading: no new request to the heater
                return self.data
            try:
                data = await self.hass.async_add_executor_job(self._get_data)
            except UpdateFailed as err:
                self._failed_polls += 1
                if not tolerate_failed_poll(self._failed_polls, self.data is not None):
                    raise
                # A busy heater misses a request now and then; keep the last
                # data instead of making every entity unavailable.
                _LOGGER.debug("Poll failed, keeping the last data: %s", err)
                if not self.is_old_api:  # that module chokes on extra requests
                    self.async_refresh_soon(RETRY_AFTER_FAILED_POLL)
                return self.data
            self._failed_polls = 0
            if self._closed:  # unloaded while waiting for the reply: drop it
                return self.data
            self.data_received_at = dt_util.utcnow()
            if poll_settled(poll_started, self._power_on_at):
                self.power_just_on = False
        return data

    async def _async_command(self, func, *args) -> Any:
        """Send a command to the heater and read its state back soon after.

        The command reply may omit state fields. Models with new-API readback
        enabled get a full poll. The old API reads only /status after control
        commands to limit requests to the Wi-Fi module.

        A pending poll is cancelled before the command is sent and scheduled
        again once no command is in flight, so a batch (a schedule written day
        by day, however slowly) is read back once, after its last write.
        """
        self.async_cancel_refresh()
        self._commands_in_flight += 1
        try:
            async with self._io_lock:
                if self._closed:  # unloading began while this waited its turn
                    raise ConnectionError("The Tesy integration is unloading")
                return await self.hass.async_add_executor_job(func, *args)
        finally:
            self._commands_in_flight -= 1
            status_only = self.is_old_api
            if not self._commands_in_flight and (status_only or self.supports_readback):
                self.async_refresh_soon(status_only=status_only)

    @callback
    def async_close(self) -> None:
        """Entry unloading: no more follow-up polls or time zone writes.

        A command still running when the entry unloads would otherwise schedule
        a poll after the unload, from a coordinator nothing uses any more.
        """
        self._closed = True
        self.async_cancel_refresh()

    async def async_wait_idle(self) -> None:
        """Wait until no request to the heater is in flight.

        A request cannot be cancelled once its thread has started; unloading
        waits for it, so a reloaded entry never talks to the heater at the same
        time. Its result is dropped (see _async_update_data).
        """
        async with self._io_lock:
            pass

    @callback
    def async_cancel_refresh(self) -> None:
        """Cancel a pending follow-up poll (before a command, or on unload)."""
        if self._refresh_unsub:
            self._refresh_unsub()
            self._refresh_unsub = None

    # Set target temperature in manual mode
    async def async_set_target_temperature(self, val: int) -> None:
        """Set target temperature for Tesy component."""
        return await self._async_command(self._client.set_target_temperature, val)

    # Turn power ON/OFF
    async def async_set_power(self, val: str) -> None:
        """Set power for Tesy component."""
        was_off = self.data.get(ATTR_POWER) == "0"
        response = await self._async_command(self._client.set_power, val)
        self.power_just_on = val == "1" and was_off and self.supports_readback
        self._power_on_at = time.monotonic() if self.power_just_on else None
        return response

    # Turn boost ON/OFF
    async def async_set_boost(self, val: str) -> None:
        """Set boost for Tesy component."""
        return await self._async_command(self._client.set_boost, val)

    # Turn operation mode
    async def async_set_operation_mode(self, val: str) -> None:
        """Set mode for Tesy component."""
        return await self._async_command(self._client.set_operation_mode, val)

    # Set child lock
    async def async_set_child_lock(self, val: str) -> None:
        """Set child lock for Tesy component."""
        return await self._async_command(self._client.set_child_lock, val)

    async def async_set_schedule(self, key: str, val: str) -> dict[str, Any]:
        """Write one day of a weekly program."""
        if self.is_old_api:
            raise NotImplementedError("Schedules are not supported by the old API")
        return await self._async_command(self._client.set_schedule, key, val)

    @callback
    def async_refresh_soon(
        self, delay: float = 2.0, *, status_only: bool = False
    ) -> None:
        """Poll the heater shortly after a command (debounced).

        Several commands in a row (e.g. a schedule written day by day) lead to
        one poll after the last of them.
        """
        self.async_cancel_refresh()
        if self._closed:
            return

        @callback
        def _run(_now) -> None:
            self._refresh_unsub = None
            if not self._closed:
                # async_refresh, not async_request_refresh: this timer already
                # batches commands; the coordinator's 10 s request debounce on
                # top would delay a second command's readback.
                if status_only:
                    self.hass.async_create_task(self._async_refresh_legacy_status())
                else:
                    self.hass.async_create_task(self.async_refresh())

        self._refresh_unsub = async_call_later(self.hass, delay, _run)

    async def _async_refresh_legacy_status(self) -> None:
        """Refresh controls without the extra requests of a full old-API poll."""
        client = self._client
        if not isinstance(client, TesyOldApi):
            return
        async with self._io_lock:
            if self._closed or self._commands_in_flight:
                return
            try:
                status = await self.hass.async_add_executor_job(client.get_status_data)
            except (
                ConnectionError,
                ValueError,
                KeyError,
                TypeError,
                AttributeError,
            ) as err:
                _LOGGER.debug("Tesy status readback failed: %s", type(err).__name__)
                return
            if not self._closed and not self._commands_in_flight:
                self._failed_polls = 0
                self.async_set_updated_data({**self.data, **status})

    @property
    def features(self) -> frozenset[str]:
        """Extended features enabled for this heater model (see features.py)."""
        if self.is_old_api:
            return frozenset()
        return device_features(self.data)

    @property
    def supports_schedule(self) -> bool:
        """Return True if weekly programs are enabled for this heater."""
        return FEATURE_SCHEDULE in self.features

    @property
    def supports_readback(self) -> bool:
        """Return whether this model supports full readback on the new API."""
        return FEATURE_READBACK in self.features

    @property
    def supports_timezone(self) -> bool:
        """Return True if time zone sync is enabled for this heater."""
        return FEATURE_TIMEZONE in self.features

    @property
    def supports_countdown(self) -> bool:
        """Return True if the Ready In countdown is enabled for this heater."""
        return FEATURE_COUNTDOWN in self.features

    @property
    def expected_timezone(self) -> str | None:
        """POSIX TZ string for Home Assistant's zone, once resolved."""
        return self._posix_tz_cache.get(self.hass.config.time_zone)

    async def async_expected_timezone(self) -> str | None:
        """Return the POSIX TZ string matching Home Assistant's time zone."""
        name = self.hass.config.time_zone
        if name not in self._posix_tz_cache:
            self._posix_tz_cache[name] = await self.hass.async_add_executor_job(
                posix_tz_for, name
            )
        return self._posix_tz_cache[name]

    async def async_sync_timezone(self, force: bool = False) -> bool:
        """Write Home Assistant's time zone to the device if it differs.

        With force (the Sync time zone button) it is written even if the last
        poll showed the right zone: it may have been changed on the panel or in
        MyTESY since. Returns True if the device was written.
        """
        # One sync at a time: two HA zone changes in a row must not race, the
        # last one wins. The zone is looked up again inside the lock.
        async with self._tz_lock:
            return await self._async_sync_timezone_locked(force)

    async def _async_sync_timezone_locked(self, force: bool) -> bool:
        if self._closed or not self.supports_timezone:
            return False
        expected = await self.async_expected_timezone()
        if self._closed:  # unloaded while the zone was being looked up
            return False
        if expected is None:
            raise ValueError(
                f"{self.hass.config.time_zone} cannot be expressed as a POSIX "
                "time zone for the heater (no rule string, or it does not match "
                "the zone's coming changes); set the clock on the heater panel"
            )
        if not force and self.data.get(TZ_FIELD) == expected:
            return False

        # The follow-up poll also brings the device time (date) in the new zone.
        response = await self._async_command(self._client.set_timezone, expected)
        # Report only the type or api value: a reply may include the MAC address
        if not isinstance(response, dict):
            raise ConnectionError(
                f"Invalid response from heater: {type(response).__name__}"
            )
        if response.get(ATTR_API) != "OK" or response.get(TZ_FIELD) != expected:
            raise ConnectionError(
                f"Heater rejected time zone {expected}: api={response.get(ATTR_API)!r}"
            )

        _LOGGER.info(
            "Tesy time zone changed from %s to %s", self.data.get(TZ_FIELD), expected
        )
        self.data[TZ_FIELD] = expected
        self.async_set_updated_data(self.data)
        return True

    async def async_reset_energy_counter(self) -> dict[str, Any]:
        """Reset the resettable energy counter."""
        return await self._async_command(self._client.reset_energy_counter)

    def _get_data(self) -> dict[str, Any]:
        """Get new sensor data using Tesy API."""
        try:
            result = self._client.get_data()
        except ConnectionError as http_error:
            cause = http_error.__cause__ or http_error
            _LOGGER.debug("Cannot reach heater: %r", cause)
            raise UpdateFailed(
                f"Cannot reach heater: {type(cause).__name__}"
            ) from http_error
        except (ValueError, KeyError, TypeError, AttributeError) as err:
            # Non-JSON or malformed response
            raise UpdateFailed(f"Invalid response from heater: {err!r}") from err
        # Report only the type or api value: the payload includes the MAC address
        if not isinstance(result, dict):
            raise UpdateFailed(f"Invalid response from heater: {type(result).__name__}")
        if result.get(ATTR_API) != "OK":
            raise UpdateFailed(
                f"Invalid response from heater: api={result.get(ATTR_API)!r}"
            )
        return result

    def get_config_power(self) -> int:
        return self._client._heater_power

    @property
    def is_old_api(self) -> bool:
        """Return True if the device is accessed via the old (unofficial) API."""
        return isinstance(self._client, TesyOldApi)
