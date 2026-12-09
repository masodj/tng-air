"""Config and options flows for TnG-Air (Cloud, Hybrid Proxy, Local Offline)."""

from __future__ import annotations

from collections.abc import Mapping
import ipaddress
import logging
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)

from .api import TngAirAuthError, TngAirClient, TngAirError
from .const import (
    CONF_CLOUD_IP,
    CONF_CONNECTION_MODE,
    CONF_ENABLE_HTTPS_RELAY,
    CONF_LOCAL_HOST,
    CONF_LOCAL_PORT,
    CONF_PASSWORD,
    CONF_SCAN_INTERVAL,
    CONF_USERNAME,
    CONNECTION_MODES,
    DEFAULT_CLOUD_IP,
    DEFAULT_ENABLE_HTTPS_RELAY,
    DEFAULT_LOCAL_HOST,
    DEFAULT_LOCAL_PORT,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    MAX_SCAN_INTERVAL,
    MIN_SCAN_INTERVAL,
    MODE_CLOUD,
    MODE_HYBRID,
    MODE_LOCAL_OFFLINE,
    MODE_LOCAL_READ_CLOUD_WRITE,
)

_LOGGER = logging.getLogger(__name__)


def _mode_selector() -> SelectSelector:
    return SelectSelector(
        SelectSelectorConfig(
            options=list(CONNECTION_MODES),
            mode=SelectSelectorMode.DROPDOWN,
            translation_key=CONF_CONNECTION_MODE,
        )
    )


def _credentials_schema(default_username: str = "") -> vol.Schema:
    """Return a credentials schema with optional pre-filled username."""
    return vol.Schema(
        {
            vol.Required(CONF_USERNAME, default=default_username): str,
            vol.Required(CONF_PASSWORD): str,
        }
    )


def _local_schema(
    mode: str,
    *,
    host: str = DEFAULT_LOCAL_HOST,
    port: int = DEFAULT_LOCAL_PORT,
    cloud_ip: str = DEFAULT_CLOUD_IP,
    https_relay: bool = DEFAULT_ENABLE_HTTPS_RELAY,
) -> vol.Schema:
    """Return configuration schema for local_offline / hybrid modes."""
    fields: dict[Any, Any] = {
        vol.Required(CONF_LOCAL_HOST, default=host): str,
        vol.Required(CONF_LOCAL_PORT, default=port): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=65535)
        ),
    }
    if mode == MODE_HYBRID:
        fields[vol.Required(CONF_CLOUD_IP, default=cloud_ip)] = str
    fields[vol.Required(CONF_ENABLE_HTTPS_RELAY, default=https_relay)] = bool
    return vol.Schema(fields)


def _local_read_cloud_write_schema(
    *,
    include_creds: bool,
    default_username: str = "",
    host: str = DEFAULT_LOCAL_HOST,
    port: int = DEFAULT_LOCAL_PORT,
    cloud_ip: str = DEFAULT_CLOUD_IP,
    https_relay: bool = True,
) -> vol.Schema:
    """Return schema for local_read_cloud_write mode."""
    fields: dict[Any, Any] = {}
    if include_creds:
        fields[vol.Required(CONF_USERNAME, default=default_username)] = str
        fields[vol.Required(CONF_PASSWORD)] = str
    fields[vol.Required(CONF_LOCAL_HOST, default=host)] = str
    fields[vol.Required(CONF_LOCAL_PORT, default=port)] = vol.All(
        vol.Coerce(int), vol.Range(min=1, max=65535)
    )
    fields[vol.Required(CONF_CLOUD_IP, default=cloud_ip)] = str
    fields[vol.Required(CONF_ENABLE_HTTPS_RELAY, default=https_relay)] = bool
    return vol.Schema(fields)


def _is_valid_ip_literal(value: str) -> bool:
    """Return True only for literal IPv4/IPv6 addresses (reject hostnames)."""
    try:
        ipaddress.ip_address(value.strip())
        return True
    except ValueError:
        return False


async def _async_validate_credentials(
    hass: HomeAssistant, username: str, password: str
) -> dict[str, str]:
    """Attempt login + snapshot read against tngsmart.cz and return any form errors."""
    client = TngAirClient(
        async_get_clientsession(hass),
        username,
        password,
    )
    try:
        await client.async_login()
        await client.async_get_snapshots()
    except TngAirAuthError:
        return {"base": "invalid_auth"}
    except TngAirError:
        return {"base": "cannot_connect"}
    return {}


class TngAirConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle the TnG-Air config flow."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialise step state."""
        self._selected_mode: str = MODE_CLOUD

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> "TngAirOptionsFlow":
        """Return the options flow handler."""
        return TngAirOptionsFlow()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Step 1: choose connection mode."""
        if user_input is not None:
            self._selected_mode = str(user_input[CONF_CONNECTION_MODE])
            if self._selected_mode == MODE_CLOUD:
                return await self.async_step_cloud()
            if self._selected_mode == MODE_LOCAL_READ_CLOUD_WRITE:
                return await self.async_step_local_read_cloud_write()
            return await self.async_step_local()

        schema = vol.Schema(
            {
                vol.Required(
                    CONF_CONNECTION_MODE, default=MODE_CLOUD
                ): _mode_selector()
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema)

    async def async_step_local_read_cloud_write(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Setup local_read_cloud_write: cloud credentials + local HTTP server."""
        errors: dict[str, str] = {}
        default_username = ""
        host = DEFAULT_LOCAL_HOST
        port = DEFAULT_LOCAL_PORT
        cloud_ip = DEFAULT_CLOUD_IP
        https_relay = True

        if user_input is not None:
            username = str(user_input[CONF_USERNAME]).strip()
            password = str(user_input[CONF_PASSWORD])
            default_username = username
            host = str(user_input[CONF_LOCAL_HOST]).strip() or DEFAULT_LOCAL_HOST
            port = int(user_input[CONF_LOCAL_PORT])
            cloud_ip = str(user_input[CONF_CLOUD_IP]).strip()
            https_relay = bool(user_input.get(CONF_ENABLE_HTTPS_RELAY, True))

            if not _is_valid_ip_literal(cloud_ip):
                errors[CONF_CLOUD_IP] = "invalid_ip"
            else:
                errors = await _async_validate_credentials(
                    self.hass, username, password
                )
            if not errors:
                await self.async_set_unique_id(username.lower())
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=username,
                    data={
                        CONF_CONNECTION_MODE: MODE_LOCAL_READ_CLOUD_WRITE,
                        CONF_USERNAME: username,
                        CONF_PASSWORD: password,
                        CONF_LOCAL_HOST: host,
                        CONF_LOCAL_PORT: port,
                        CONF_CLOUD_IP: cloud_ip,
                        CONF_ENABLE_HTTPS_RELAY: https_relay,
                    },
                )

        return self.async_show_form(
            step_id="local_read_cloud_write",
            data_schema=_local_read_cloud_write_schema(
                include_creds=True,
                default_username=default_username,
                host=host,
                port=port,
                cloud_ip=cloud_ip,
                https_relay=https_relay,
            ),
            errors=errors,
        )

    async def async_step_cloud(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Cloud mode setup: collect and verify tngsmart.cz credentials."""
        errors: dict[str, str] = {}

        if user_input is not None:
            await self.async_set_unique_id(user_input[CONF_USERNAME].lower())
            self._abort_if_unique_id_configured()

            errors = await _async_validate_credentials(
                self.hass, user_input[CONF_USERNAME], user_input[CONF_PASSWORD]
            )
            if not errors:
                return self.async_create_entry(
                    title=user_input[CONF_USERNAME],
                    data={
                        CONF_CONNECTION_MODE: MODE_CLOUD,
                        CONF_USERNAME: user_input[CONF_USERNAME],
                        CONF_PASSWORD: user_input[CONF_PASSWORD],
                    },
                )

        return self.async_show_form(
            step_id="cloud", data_schema=_credentials_schema(), errors=errors
        )

    async def async_step_local(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Local/Hybrid setup: configure local HTTP listener without cloud credentials."""
        errors: dict[str, str] = {}

        if user_input is not None:
            host = str(user_input[CONF_LOCAL_HOST]).strip() or DEFAULT_LOCAL_HOST
            port = int(user_input[CONF_LOCAL_PORT])
            cloud_ip = str(user_input.get(CONF_CLOUD_IP, DEFAULT_CLOUD_IP)).strip()
            https_relay = bool(user_input.get(CONF_ENABLE_HTTPS_RELAY, False))

            if self._selected_mode == MODE_HYBRID and not _is_valid_ip_literal(
                cloud_ip
            ):
                errors[CONF_CLOUD_IP] = "invalid_ip"
            else:
                await self.async_set_unique_id(f"local_{host}_{port}")
                self._abort_if_unique_id_configured()
                data: dict[str, Any] = {
                    CONF_CONNECTION_MODE: self._selected_mode,
                    CONF_LOCAL_HOST: host,
                    CONF_LOCAL_PORT: port,
                    CONF_ENABLE_HTTPS_RELAY: https_relay,
                }
                if self._selected_mode == MODE_HYBRID:
                    data[CONF_CLOUD_IP] = cloud_ip
                title = f"TnG-Air ({self._selected_mode})"
                return self.async_create_entry(title=title, data=data)

        return self.async_show_form(
            step_id="local",
            data_schema=_local_schema(self._selected_mode),
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Handle re-authentication when credentials are rejected."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask the user for updated credentials and reload the entry."""
        reauth_entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        default_username = str(reauth_entry.data.get(CONF_USERNAME, ""))

        if user_input is not None:
            username = user_input[CONF_USERNAME]
            password = user_input[CONF_PASSWORD]
            errors = await _async_validate_credentials(self.hass, username, password)
            if not errors:
                return self.async_update_reload_and_abort(
                    reauth_entry,
                    data_updates={
                        CONF_USERNAME: username,
                        CONF_PASSWORD: password,
                    },
                )
            default_username = username

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=_credentials_schema(default_username),
            description_placeholders={"username": default_username},
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Allow updating portal credentials from the integration menu."""
        reconfigure_entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        default_username = str(reconfigure_entry.data.get(CONF_USERNAME, ""))

        if user_input is not None:
            username = user_input[CONF_USERNAME]
            password = user_input[CONF_PASSWORD]
            errors = await _async_validate_credentials(self.hass, username, password)
            if not errors:
                return self.async_update_reload_and_abort(
                    reconfigure_entry,
                    title=username,
                    data_updates={
                        CONF_USERNAME: username,
                        CONF_PASSWORD: password,
                    },
                )
            default_username = username

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=_credentials_schema(default_username),
            errors=errors,
        )


class TngAirOptionsFlow(OptionsFlow):
    """Switch connection mode or tune mode-specific options at any time."""

    def __init__(self) -> None:
        """Initialise options flow state."""
        self._selected_mode: str | None = None

    def _cur(self, key: str, default: Any) -> Any:
        if key in self.config_entry.options:
            return self.config_entry.options[key]
        return self.config_entry.data.get(key, default)

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Step 1: pick connection mode."""
        current_mode = str(self._cur(CONF_CONNECTION_MODE, MODE_CLOUD))
        if user_input is not None:
            self._selected_mode = str(user_input[CONF_CONNECTION_MODE])
            if self._selected_mode == MODE_CLOUD:
                return await self.async_step_cloud()
            if self._selected_mode == MODE_LOCAL_READ_CLOUD_WRITE:
                return await self.async_step_local_read_cloud_write()
            return await self.async_step_local()

        schema = vol.Schema(
            {
                vol.Required(
                    CONF_CONNECTION_MODE, default=current_mode
                ): _mode_selector()
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema)

    async def async_step_local_read_cloud_write(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Options for local_read_cloud_write mode."""
        errors: dict[str, str] = {}
        has_creds = bool(
            self.config_entry.data.get(CONF_USERNAME)
            and self.config_entry.data.get(CONF_PASSWORD)
        )
        default_username = str(self.config_entry.data.get(CONF_USERNAME, ""))
        host = str(self._cur(CONF_LOCAL_HOST, DEFAULT_LOCAL_HOST))
        port = int(self._cur(CONF_LOCAL_PORT, DEFAULT_LOCAL_PORT))
        cloud_ip = str(self._cur(CONF_CLOUD_IP, DEFAULT_CLOUD_IP))
        https_relay = bool(self._cur(CONF_ENABLE_HTTPS_RELAY, True))

        if user_input is not None:
            host = str(user_input[CONF_LOCAL_HOST]).strip() or DEFAULT_LOCAL_HOST
            port = int(user_input[CONF_LOCAL_PORT])
            cloud_ip = str(user_input[CONF_CLOUD_IP]).strip()
            https_relay = bool(user_input.get(CONF_ENABLE_HTTPS_RELAY, True))

            if not _is_valid_ip_literal(cloud_ip):
                errors[CONF_CLOUD_IP] = "invalid_ip"
            elif not has_creds:
                username = str(user_input[CONF_USERNAME]).strip()
                password = str(user_input[CONF_PASSWORD])
                default_username = username
                errors = await _async_validate_credentials(
                    self.hass, username, password
                )
                if not errors:
                    self.hass.config_entries.async_update_entry(
                        self.config_entry,
                        data={
                            **self.config_entry.data,
                            CONF_USERNAME: username,
                            CONF_PASSWORD: password,
                        },
                    )
            if not errors:
                return self.async_create_entry(
                    data={
                        **self.config_entry.options,
                        CONF_CONNECTION_MODE: MODE_LOCAL_READ_CLOUD_WRITE,
                        CONF_LOCAL_HOST: host,
                        CONF_LOCAL_PORT: port,
                        CONF_CLOUD_IP: cloud_ip,
                        CONF_ENABLE_HTTPS_RELAY: https_relay,
                    }
                )

        return self.async_show_form(
            step_id="local_read_cloud_write",
            data_schema=_local_read_cloud_write_schema(
                include_creds=not has_creds,
                default_username=default_username,
                host=host,
                port=port,
                cloud_ip=cloud_ip,
                https_relay=https_relay,
            ),
            errors=errors,
        )

    async def async_step_cloud(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Cloud options: polling interval (and credentials if switching from local)."""
        errors: dict[str, str] = {}
        has_creds = bool(
            self.config_entry.data.get(CONF_USERNAME)
            and self.config_entry.data.get(CONF_PASSWORD)
        )
        current_interval = int(
            self._cur(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
        )

        if user_input is not None:
            if not has_creds:
                username = user_input[CONF_USERNAME]
                password = user_input[CONF_PASSWORD]
                errors = await _async_validate_credentials(
                    self.hass, username, password
                )
                if not errors:
                    self.hass.config_entries.async_update_entry(
                        self.config_entry,
                        data={
                            **self.config_entry.data,
                            CONF_USERNAME: username,
                            CONF_PASSWORD: password,
                        },
                    )
            if not errors:
                return self.async_create_entry(
                    data={
                        **self.config_entry.options,
                        CONF_CONNECTION_MODE: MODE_CLOUD,
                        CONF_SCAN_INTERVAL: int(user_input[CONF_SCAN_INTERVAL]),
                    }
                )

        fields: dict[Any, Any] = {
            vol.Required(CONF_SCAN_INTERVAL, default=current_interval): vol.All(
                vol.Coerce(int),
                vol.Range(min=MIN_SCAN_INTERVAL, max=MAX_SCAN_INTERVAL),
            )
        }
        if not has_creds:
            fields[
                vol.Required(
                    CONF_USERNAME,
                    default=str(self.config_entry.data.get(CONF_USERNAME, "")),
                )
            ] = str
            fields[vol.Required(CONF_PASSWORD)] = str

        return self.async_show_form(
            step_id="cloud", data_schema=vol.Schema(fields), errors=errors
        )

    async def async_step_local(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Local/Hybrid options: listener host/port, cloud_ip, and HTTPS relay."""
        mode = self._selected_mode or str(
            self._cur(CONF_CONNECTION_MODE, MODE_LOCAL_OFFLINE)
        )
        errors: dict[str, str] = {}

        if user_input is not None:
            host = str(user_input[CONF_LOCAL_HOST]).strip() or DEFAULT_LOCAL_HOST
            port = int(user_input[CONF_LOCAL_PORT])
            cloud_ip = str(
                user_input.get(CONF_CLOUD_IP, self._cur(CONF_CLOUD_IP, DEFAULT_CLOUD_IP))
            ).strip()
            https_relay = bool(user_input.get(CONF_ENABLE_HTTPS_RELAY, False))

            if mode == MODE_HYBRID and not _is_valid_ip_literal(cloud_ip):
                errors[CONF_CLOUD_IP] = "invalid_ip"
            else:
                new_options = {
                    **self.config_entry.options,
                    CONF_CONNECTION_MODE: mode,
                    CONF_LOCAL_HOST: host,
                    CONF_LOCAL_PORT: port,
                    CONF_ENABLE_HTTPS_RELAY: https_relay,
                }
                if mode == MODE_HYBRID:
                    new_options[CONF_CLOUD_IP] = cloud_ip
                return self.async_create_entry(data=new_options)

        schema = _local_schema(
            mode,
            host=str(self._cur(CONF_LOCAL_HOST, DEFAULT_LOCAL_HOST)),
            port=int(self._cur(CONF_LOCAL_PORT, DEFAULT_LOCAL_PORT)),
            cloud_ip=str(self._cur(CONF_CLOUD_IP, DEFAULT_CLOUD_IP)),
            https_relay=bool(
                self._cur(CONF_ENABLE_HTTPS_RELAY, DEFAULT_ENABLE_HTTPS_RELAY)
            ),
        )
        return self.async_show_form(
            step_id="local", data_schema=schema, errors=errors
        )
