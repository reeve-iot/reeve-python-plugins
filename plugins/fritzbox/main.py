import logging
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

from connection import Box, LoginRefused, check
from devices import SINGLE_CLICK, Buttons, Home

BOX, LOGIN = "box", "login"
CONFIGURED = "__options_flow_prior__"
SIGN_IN = "sign-in"
LOGIN_REFUSED = "LOGIN_REFUSED"
KEEP_PASSWORD = "When you change a FRITZ!Box that is set up already, leave this empty to keep its password."

_log = logging.getLogger(__name__)


class FritzBox(PollingPlugin):
    facts: ClassVar[NativePluginFacts] = {"repairFlowIds": [SIGN_IN]}
    interval = 30
    box: Box
    home: Home
    is_login_refused: bool | None = None

    async def connect(self) -> None:
        self._presses: dict[str | None, int | None] = {}
        self.use(self.configuration)
        self.resources.push_async_callback(self._close)

    def use(self, configuration: Any) -> None:
        self.box = Box(configuration)
        self.home = Home(self.box)
        if self.box.address.startswith("https://") and configuration["verifyCertificate"] is False:
            _log.warning("The certificate of the FRITZ!Box at %s is not checked", self.box.address)

    async def refresh(self) -> None:
        try:
            self.devices = await self.home.read()
        except LoginRefused as refused:
            await self._report_login(refused)
            raise
        await self._report_login(None)
        await self._report_presses()

    async def _close(self) -> None:
        await self.box.close()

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
            "accepts. With the check off the connection is encrypted, but another device could pose as the FRITZ!Box.",
        )
        return flows.form(BOX, "FRITZ!Box", [address, *_login_fields(KEEP_PASSWORD), verify])

    @classmethod
    async def config_flow_submit(cls, host: reeve.Host, request: ConfigFlowSubmitRequest) -> FlowSubmitResponse:
        answers, configured = request["answers"], request["priorStepAnswers"].get(CONFIGURED, {})
        if not answers.get("password"):
            if "password" not in configured:
                return flows.retry("Enter the password of the user.")
            return flows.finish(answers | {"password": configured["password"]})
        try:
            await check(answers)
        except reeve.PluginError as error:
            return flows.retry(error.message)
        return flows.finish(answers)

    @classmethod
    async def repair_flow_start(
        cls, instance: Self | None, host: reeve.Host, request: RepairFlowStartRequest, /
    ) -> ConfigFlowStep:
        user = None if instance is None else instance.box.user
        return flows.form(LOGIN, "Sign in to the FRITZ!Box", _login_fields(user=user))

    @classmethod
    async def repair_flow_submit(
        cls, instance: Self | None, host: reeve.Host, request: RepairFlowSubmitRequest, /
    ) -> FlowSubmitResponse:
        instance_id, answers = request["pluginInstanceId"], request["answers"]
        saved = (await host.settings_config_get({"instanceId": instance_id}))["config"]
        login = {"username": answers["username"], "password": answers["password"]}
        verify = saved.get("verifyCertificate", "").lower() != "false"
        configuration = {"host": saved["host"], "verifyCertificate": verify, **login}
        try:
            await check(configuration)
        except reeve.PluginError as error:
            return flows.retry(error.message)
        await host.settings_config_save(
            {"instanceId": instance_id, "config": saved | login, "sensitiveFieldNames": ["password"]}
        )
        if instance is not None:
            await instance.box.close()
            instance.use(configuration)
            await instance.update()
        return flows.finish()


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
