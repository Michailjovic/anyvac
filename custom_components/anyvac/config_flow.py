"""Config flow for AnyVac.

AnyVac needs no credentials of its own — it reads data from the already
configured Roborock integration. The setup flow is therefore a single
confirmation step and only one instance is allowed.

The options flow carries the opt-ins (legacy mm attributes, live position from
the local diff and, docs/54, from the cloud while the card is open, with its
interval), the DEV error recorder (docs/55 §7) and,
since 1.66.0, the role of each vacuum (roles.py). Roles are not config entry
options: they live in the integration's own store (the same one
``anyvac.set_vacuum_role`` writes), so the card and this form never disagree
and changing a role does not reload the integration.
"""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import callback
from homeassistant.data_entry_flow import section
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)

from .const import (
    DEFAULT_ERROR_NOTIFY,
    DEFAULT_ERROR_NOTIFY_TARGET,
    DEFAULT_ERROR_RECORDER,
    DEFAULT_ERROR_SETTLE,
    ERROR_SETTLE_MAX,
    ERROR_SETTLE_MIN,
    DEFAULT_EXPOSE_LEGACY_MM,
    DEFAULT_LIVE_CLOUD,
    DEFAULT_LIVE_CLOUD_INTERVAL,
    DEFAULT_LIVE_DIFF,
    DOMAIN,
    LIVE_CLOUD_INTERVAL_MAX,
    LIVE_CLOUD_INTERVAL_MIN,
    OPT_ERROR_NOTIFY,
    OPT_ERROR_NOTIFY_TARGET,
    OPT_ERROR_RECORDER,
    OPT_ERROR_SETTLE,
    OPT_EXPOSE_LEGACY_MM,
    OPT_LIVE_CLOUD,
    OPT_LIVE_CLOUD_INTERVAL,
    OPT_LIVE_DIFF,
)
from .planner import vacuum_entity_for_duid
from .roles import ROLES

ROLES_SECTION = "vacuum_roles"


class AnyVacConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for AnyVac."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the initial step."""
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()
        if user_input is not None:
            return self.async_create_entry(title="AnyVac", data={})
        return self.async_show_form(step_id="user")

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Return the options flow handler."""
        return AnyVacOptionsFlow()


class AnyVacOptionsFlow(OptionsFlow):
    """Options for AnyVac."""

    def _vacuums(self) -> dict[str, str]:
        """{vacuum entity_id: duid} of the vacuums AnyVac knows right now."""
        coord = getattr(self.config_entry, "runtime_data", None)
        out: dict[str, str] = {}
        # 1.79.0: a vacuum "not managed by AnyVac" has no data, but must stay
        # in the list so it can be brought back.
        ignored = getattr(coord, "ignored_duids", frozenset()) if coord is not None else frozenset()
        for duid in [*(getattr(coord, "data", None) or {}), *sorted(ignored)]:
            ent = vacuum_entity_for_duid(self.hass, duid)
            if ent:
                out[ent] = duid
        return dict(sorted(out.items()))

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage the options."""
        coord = getattr(self.config_entry, "runtime_data", None)
        vacuums = self._vacuums()
        if user_input is not None:
            roles = user_input.pop(ROLES_SECTION, None) or {}
            reload = False
            for ent, role in roles.items():
                duid = vacuums.get(ent)
                if duid and role in ROLES and coord is not None:
                    reload |= coord.set_vacuum_role(duid, role, reload=False)
            if reload and coord is not None:
                # 1.79.0: a vacuum went in or out of AnyVac. Changed options
                # reload the entry anyway (update listener); otherwise do it here.
                await coord.async_save_roles()
                if user_input == dict(self.config_entry.options):
                    self.hass.async_create_task(
                        self.hass.config_entries.async_reload(self.config_entry.entry_id)
                    )
            return self.async_create_entry(title="", data=user_input)
        fields: dict[Any, Any] = {}
        if vacuums and coord is not None:
            selector = SelectSelector(
                SelectSelectorConfig(
                    options=list(ROLES),
                    mode=SelectSelectorMode.DROPDOWN,
                    translation_key="vacuum_role",
                )
            )
            fields[vol.Required(ROLES_SECTION)] = section(
                vol.Schema(
                    {
                        vol.Required(ent, default=coord.vacuum_role(duid)): selector
                        for ent, duid in vacuums.items()
                    }
                ),
                {"collapsed": False},
            )
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    **fields,
                    vol.Optional(
                        OPT_EXPOSE_LEGACY_MM,
                        default=self.config_entry.options.get(
                            OPT_EXPOSE_LEGACY_MM, DEFAULT_EXPOSE_LEGACY_MM
                        ),
                    ): bool,
                    vol.Optional(
                        OPT_LIVE_DIFF,
                        default=self.config_entry.options.get(OPT_LIVE_DIFF, DEFAULT_LIVE_DIFF),
                    ): bool,
                    vol.Optional(
                        OPT_LIVE_CLOUD,
                        default=self.config_entry.options.get(OPT_LIVE_CLOUD, DEFAULT_LIVE_CLOUD),
                    ): bool,
                    vol.Optional(
                        OPT_LIVE_CLOUD_INTERVAL,
                        default=self.config_entry.options.get(
                            OPT_LIVE_CLOUD_INTERVAL, DEFAULT_LIVE_CLOUD_INTERVAL
                        ),
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=LIVE_CLOUD_INTERVAL_MIN,
                            max=LIVE_CLOUD_INTERVAL_MAX,
                            step=1,
                            unit_of_measurement="s",
                            mode=NumberSelectorMode.SLIDER,
                        )
                    ),
                    vol.Optional(
                        OPT_ERROR_NOTIFY,
                        default=self.config_entry.options.get(OPT_ERROR_NOTIFY, DEFAULT_ERROR_NOTIFY),
                    ): bool,
                    vol.Optional(
                        OPT_ERROR_NOTIFY_TARGET,
                        default=self.config_entry.options.get(
                            OPT_ERROR_NOTIFY_TARGET, DEFAULT_ERROR_NOTIFY_TARGET
                        ),
                    ): str,
                    vol.Optional(
                        OPT_ERROR_SETTLE,
                        default=self.config_entry.options.get(OPT_ERROR_SETTLE, DEFAULT_ERROR_SETTLE),
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=ERROR_SETTLE_MIN,
                            max=ERROR_SETTLE_MAX,
                            step=5,
                            unit_of_measurement="s",
                            mode=NumberSelectorMode.BOX,
                        )
                    ),
                    vol.Optional(
                        OPT_ERROR_RECORDER,
                        default=self.config_entry.options.get(
                            OPT_ERROR_RECORDER, DEFAULT_ERROR_RECORDER
                        ),
                    ): bool,
                }
            ),
        )
