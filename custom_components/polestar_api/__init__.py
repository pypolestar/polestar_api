"""Polestar EV integration."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import httpx
from gql.transport.exceptions import (
    TransportError as GqlTransportError,
    TransportServerError,
)
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, Platform
from homeassistant.exceptions import ConfigEntryError, ConfigEntryNotReady
from homeassistant.helpers.device_registry import DeviceEntry
from homeassistant.helpers.httpx_client import create_async_httpx_client
from homeassistant.loader import async_get_loaded_integration
from pypolestar import PolestarApi
from pypolestar.exceptions import PolestarApiException, PolestarAuthException

from .const import CONF_VIN, DOMAIN
from .coordinator import PolestarCoordinator
from .data import PolestarData

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .data import PolestarConfigEntry

PLATFORMS = [Platform.IMAGE, Platform.SENSOR, Platform.BINARY_SENSOR]

_LOGGER = logging.getLogger(__name__)


def _is_transient(exc: BaseException | None) -> bool:
    """Return True if setup may succeed later without user action."""
    # pypolestar wraps OIDC and login errors; the cause tells what went wrong
    if isinstance(exc, PolestarAuthException):
        exc = exc.__cause__

    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
    elif isinstance(exc, TransportServerError):
        status = exc.code
    else:
        status = getattr(exc, "error_code", None)

    if status is not None:
        return status >= 500 or status in (408, 429)
    return isinstance(exc, (httpx.TransportError, GqlTransportError))


async def async_setup_entry(hass: HomeAssistant, entry: PolestarConfigEntry) -> bool:
    """Set up Polestar from a config entry."""

    _LOGGER.debug("async_setup_entry: %s", entry)

    vin = entry.data.get(CONF_VIN)

    # Home Assistant does not let integrations close its httpx clients, so a failed
    # setup leaves its client here for the next attempt instead of leaking it
    idle_clients = hass.data.setdefault(DOMAIN, {})
    client_session = idle_clients.pop(
        entry.entry_id, None
    ) or create_async_httpx_client(hass)

    api_client = PolestarApi(
        username=entry.data[CONF_USERNAME],
        password=entry.data[CONF_PASSWORD],
        client_session=client_session,
        vins=[vin] if vin else None,
        unique_id=entry.entry_id,
        enable_grpc=True,
    )

    try:
        coordinators = await _async_setup_coordinators(hass, entry, api_client)
        entry.runtime_data = PolestarData(
            api_client=api_client,
            coordinators=coordinators,
            integration=async_get_loaded_integration(hass, entry.domain),
        )
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    except BaseException:  # also clean up when setup is cancelled
        idle_clients[entry.entry_id] = client_session
        await api_client.async_logout()
        # async_logout does not stop the reconnect tasks of the GraphQL sessions
        for session in (api_client.gql_session_private, api_client.gql_session_public):
            if session:
                await session.close()
        raise

    entry.async_on_unload(entry.add_update_listener(async_reload_entry))

    return True


async def _async_setup_coordinators(
    hass: HomeAssistant, entry: PolestarConfigEntry, api_client: PolestarApi
) -> list[PolestarCoordinator]:
    """Connect to Polestar and create a coordinator for each car."""

    try:
        await api_client.async_init()
    except (httpx.TransportError, GqlTransportError, PolestarApiException) as exc:
        if _is_transient(exc):
            raise ConfigEntryNotReady(str(exc)) from exc
        raise ConfigEntryError(str(exc)) from exc

    available_vins = api_client.get_available_vins()

    if not available_vins:
        raise ConfigEntryError("No cars found for the provided credentials")

    coordinators = []

    for coordinator in [
        PolestarCoordinator(
            hass=hass,
            api=api_client,
            config_entry=entry,
            vin=vin,
        )
        for vin in available_vins
    ]:
        await coordinator.async_config_entry_first_refresh()
        coordinators.append(coordinator)
        _LOGGER.debug(
            "Added car with VIN %s for %s",
            coordinator.vin,
            entry.entry_id,
        )

    return coordinators


async def async_reload_entry(hass: HomeAssistant, entry: PolestarConfigEntry) -> None:
    """Reload config entry."""
    await async_unload_entry(hass, entry)
    await async_setup_entry(hass, entry)


async def async_unload_entry(hass: HomeAssistant, entry: PolestarConfigEntry) -> bool:
    """Handle removal of an entry."""

    _LOGGER.debug("async_unload_entry: %s", entry)
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_config_entry_device(
    hass: HomeAssistant, config_entry: PolestarConfigEntry, device_entry: DeviceEntry
) -> bool:
    """Remove a config entry from a device."""
    return True
