import asyncio
import logging
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, ClassVar, Self

import reeve
from reeve import flows
from reeve.polling import PollingPlugin
from reeve.records import (
    ConfigFlowStep,
    ConfigFlowSubmitRequest,
    Empty,
    FlowSubmitResponse,
    IssueReport,
    NativePluginFacts,
    PluginConfigField,
    RepairFlowStartRequest,
    RepairFlowSubmitRequest,
)

from connection import Box, CertificateChanged, LoginRefused, certificate_at, check
from devices import SINGLE_CLICK, Buttons, Home

BOX, LOGIN, READY, CERTIFICATE = "box", "login", "ready", "certificate"
CONFIGURED = "__options_flow_prior__"
SIGN_IN, TRUST = "sign-in", "trust-certificate"
LOGIN_REFUSED, CERTIFICATE_CHANGED = "LOGIN_REFUSED", "CERTIFICATE_CHANGED"
KEEP_PASSWORD = "When you change a FRITZ!Box that is set up already, leave this empty to keep its password."

_log = logging.getLogger(__name__)


class FritzBox(PollingPlugin):
    facts: ClassVar[NativePluginFacts] = {"repairFlowIds": [SIGN_IN, TRUST]}
    interval = 30
    box: Box
    home: Home
    is_login_refused: bool | None = None
    is_stranger: bool | None = None
    """Whether the device at the address has another certificate than the box."""
    saved_certificate: str | None = None
    is_unsaved: bool = False
    """Whether the certificate could not be saved, which is logged once."""

    async def connect(self) -> None:
        self._presses: dict[str | None, int | None] = {}
        self.use(self.configuration)
        self.resources.push_async_callback(self._close)

    def use(self, configuration: Mapping[str, Any]) -> None:
        self.box = Box(configuration)
        self.home = Home(self.box)
        self.saved_certificate = self.box.certificate

    async def refresh(self) -> None:
        try:
            self.devices = await self.home.read()
            if await self._is_certificate_replaced():
                self.devices = await self.home.read()
        except LoginRefused as refused:
            await self._report_certificate(None)
            await self._report_login(refused)
            raise
        except CertificateChanged as changed:
            await self._report_certificate(changed)
            raise
        await self._report_certificate(None)
        await self._report_login(None)
        await self._report_presses()

    async def _close(self) -> None:
        await self.box.close()

    async def _is_certificate_replaced(self) -> bool:
        """Saves the one of an instance which a version made that did not look at it.

        Another replica can do the same at that time. So the one that was stored counts, which is read once more after
        it was saved.
        """
        if self.box.certificate is None or self.box.certificate == self.saved_certificate:
            return False
        try:
            instance_id = (await self.host.host_info()).get("instanceId")
            assert instance_id is not None
            saved = (await self.host.settings_config_get({"instanceId": instance_id}))["config"]
            if not (stored := saved.get("certificate")):
                await _save(self.host, instance_id, saved | {"certificate": self.box.certificate})
                return False
        except reeve.HostError as error:
            if not self.is_unsaved:
                _log.warning("The certificate of the FRITZ!Box could not be saved: %s", error.message)
            self.is_unsaved = True
            return False
        self.saved_certificate = stored
        if stored == self.box.certificate:
            return False
        await self.box.close()
        self.use({**saved, "verifyCertificate": False})
        return True

    async def _report_certificate(self, changed: CertificateChanged | None) -> None:
        if self.is_stranger is (changed is not None):
            return
        if changed is None:
            await self.host.issue_clear({"code": CERTIFICATE_CHANGED})
        else:
            issue: IssueReport = {
                "code": CERTIFICATE_CHANGED,
                "severity": "Error",
                "message": changed.message,
                "fixHint": "A FRITZ!Box that made a new certificate, for example after a reset, has another one. Then "
                "confirm it. Otherwise look which device has the address.",
                "repairFlowId": TRUST,
            }
            await self.host.issue_raise(issue)
        self.is_stranger = changed is not None

    async def go_on(self, configuration: Mapping[str, Any]) -> None:
        """Uses a configuration that was saved."""
        await self.box.close()
        self.use(configuration)
        await self.update()

    async def _report_login(self, refused: LoginRefused | None) -> None:
        if self.is_login_refused is (refused is not None):
            return
        if refused is None:
            await self.host.issue_clear({"code": LOGIN_REFUSED})
        else:
            issue: IssueReport = {
                "code": LOGIN_REFUSED,
                "severity": "Error",
                "message": refused.message,
                "fixHint": "Sign in again. The plugin stops trying until then, as wrong logins make the box block all.",
                "repairFlowId": SIGN_IN,
            }
            await self.host.issue_raise(issue)
        self.is_login_refused = refused is not None

    async def _report_presses(self) -> None:
        """The box knows only when a button was pressed last. A press while the box was away is too old to act on."""
        for device in self.devices:
            if not isinstance(device, Buttons):
                continue
            for index, button in enumerate(device.buttons):
                pressed = button.last_pressed
                is_new = button.ain in self._presses and self._presses[button.ain] != pressed
                self._presses[button.ain] = pressed
                if is_new and pressed and self.trouble is None:
                    await self.host.device_event(
                        {
                            "sourceId": device.source_id,
                            "event": {
                                "eventType": SINGLE_CLICK,
                                "payload": {"buttonIndex": index},
                                "occurredAtUtc": datetime.fromtimestamp(pressed, UTC).isoformat(),
                            },
                        }
                    )

    @classmethod
    async def config_flow_start(cls, host: reeve.Host, request: Empty) -> ConfigFlowStep:
        address = flows.field(
            "host",
            "Address",
            description="The name or IP address of the FRITZ!Box, usually fritz.box. Put https:// before it for an "
            "encrypted connection.",
        )
        verify = flows.field(
            "verifyCertificate",
            "Check the certificate",
            "Boolean",
            required=False,
            default="true",
            description="Only for an address with https://. A FRITZ!Box makes its certificate itself, which no check "
            "accepts. With the check off Reeve remembers the one that the box has now and accepts no other.",
        )
        return flows.form(BOX, "FRITZ!Box", [address, *_login_fields(KEEP_PASSWORD), verify])

    @classmethod
    async def config_flow_submit(cls, host: reeve.Host, request: ConfigFlowSubmitRequest) -> FlowSubmitResponse:
        answers, configured = request["answers"], request["priorStepAnswers"].get(CONFIGURED, {})
        if not answers.get("password"):
            if "password" not in configured:
                return flows.retry("Enter the password of the user.")
            kept = ("password", "certificate")
            return flows.finish(answers | {name: configured[name] for name in kept if name in configured})
        known = configured.get("certificate", "") if answers["host"] == configured.get("host") else ""
        try:
            remembered = await check(answers | {"certificate": known})
        except reeve.PluginError as error:
            return _retry(error)
        return flows.finish(answers | remembered)

    @classmethod
    async def repair_flow_start(
        cls, instance: Self | None, host: reeve.Host, request: RepairFlowStartRequest, /
    ) -> ConfigFlowStep:
        if request["repairFlowId"] == TRUST:
            text = (
                "Another device can pose as the FRITZ!Box with a certificate of its own. Go on only when you know why "
                "the box has a new one, for example because it was reset."
            )
            return flows.info(READY, "The certificate of the FRITZ!Box has changed", text)
        user = None if instance is None else instance.box.user
        return flows.form(LOGIN, "Sign in to the FRITZ!Box", _login_fields(user=user))

    @classmethod
    async def repair_flow_submit(
        cls, instance: Self | None, host: reeve.Host, request: RepairFlowSubmitRequest, /
    ) -> FlowSubmitResponse:
        if request["repairFlowId"] == TRUST:
            return await cls._trust(instance, host, request)
        instance_id, answers = request["pluginInstanceId"], request["answers"]
        saved = (await host.settings_config_get({"instanceId": instance_id}))["config"]
        login = {"username": answers["username"], "password": answers["password"]}
        verify = saved.get("verifyCertificate", "").lower() != "false"
        known = saved.get("certificate", "")
        configuration = {"host": saved["host"], "verifyCertificate": verify, "certificate": known, **login}
        try:
            remembered = await check(configuration)
        except reeve.PluginError as error:
            return _retry(error)
        await _save(host, instance_id, saved | login | remembered)
        if instance is not None:
            await instance.go_on(configuration | remembered)
        return flows.finish()

    @classmethod
    async def _trust(
        cls, instance: Self | None, host: reeve.Host, request: RepairFlowSubmitRequest
    ) -> FlowSubmitResponse:
        instance_id = request["pluginInstanceId"]
        saved = (await host.settings_config_get({"instanceId": instance_id}))["config"]
        if request["stepId"] == READY:
            try:
                now = await asyncio.to_thread(certificate_at, saved["host"].strip())
            except reeve.PluginError as error:
                return flows.retry(error.message)
            field = flows.field(
                "certificate",
                "Fingerprint",
                default=now,
                description="SHA-256. The browser shows the same one for the certificate when you open the page of the "
                "FRITZ!Box.",
            )
            return flows.next_step(flows.form(CERTIFICATE, "Trust this certificate?", [field]))
        certificate = request["answers"]["certificate"].replace(":", "").strip().lower()
        if not re.fullmatch("[0-9a-f]{64}", certificate):
            return flows.retry("A SHA-256 fingerprint has 64 hexadecimal digits.")
        saved = saved | {"certificate": certificate}
        await _save(host, instance_id, saved)
        if instance is not None:
            await instance.go_on({**saved, "verifyCertificate": False})
        return flows.finish()


async def _save(host: reeve.Host, instance_id: str, configuration: dict[str, str]) -> None:
    await host.settings_config_save(
        {"instanceId": instance_id, "config": configuration, "sensitiveFieldNames": ["password"]}
    )


def _retry(error: reeve.PluginError) -> FlowSubmitResponse:
    if isinstance(error, CertificateChanged):
        return flows.retry(f"{error.message} Confirm a new certificate with the repair of that problem first.")
    return flows.retry(error.message)


def _login_fields(may_be_empty: str | None = None, *, user: str | None = None) -> list[PluginConfigField]:
    """The fields of a login. `may_be_empty` says when the password is not needed."""
    return [
        flows.field(
            "username", "User name", default=user, description="A user of the FRITZ!Box who has the right Smart Home."
        ),
        flows.field(
            "password",
            "Password",
            "Password",
            required=may_be_empty is None,
            description=may_be_empty,
        ),
    ]


if __name__ == "__main__":
    reeve.run(FritzBox)
