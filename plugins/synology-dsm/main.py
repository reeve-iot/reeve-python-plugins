import logging
from collections.abc import Mapping
from typing import Any, ClassVar, Self

import reeve
from reeve import flows
from reeve.polling import PollingPlugin
from reeve.records import (
    ActionFlowStartRequest,
    ActionFlowSubmitRequest,
    ConfigFlowStep,
    ConfigFlowSubmitRequest,
    Empty,
    FlowSubmitResponse,
    HealthReport,
    IssueReport,
    MenuGetResponse,
    NativePluginFacts,
    PluginConfigField,
    RepairFlowStartRequest,
    RepairFlowSubmitRequest,
)

from connection import PATIENT_SECONDS, TIMEOUT_SECONDS, CodeWanted, LoginRefused, Nas, opened
from devices import read

NAS, LOGIN, CODE, CONFIRM = "nas", "login", "code", "confirm"
CONFIGURED = "__options_flow_prior__"
SIGN_IN = "sign-in"
LOGIN_REFUSED = "LOGIN_REFUSED"
SECRETS = ["password", "deviceToken"]
KEEP_PASSWORD = "When you change a NAS that is set up already, leave this empty to keep its password."

RESTART, SHUT_DOWN = "restart", "shut-down"
ACTIONS = {
    RESTART: ("Restart the NAS", "The NAS and everything that runs on it stop for some minutes.", "The NAS restarts."),
    SHUT_DOWN: (
        "Shut down the NAS",
        "The NAS and everything that runs on it stop. Reeve cannot switch it on again.",
        "The NAS shuts down.",
    ),
}
"""For each action its name, what it asks before it is done, and what it says after that."""

_log = logging.getLogger(__name__)


class SynologyDsm(PollingPlugin):
    facts: ClassVar[NativePluginFacts] = {"repairFlowIds": [SIGN_IN]}
    interval = 15 * 60
    nas: Nas
    refusal: str | None = ""
    """Why the NAS does not accept the login. It is empty at first, so that an issue of an earlier run is taken back."""

    async def connect(self) -> None:
        self.nas = await self.resources.enter_async_context(opened(self.configuration))
        if self.nas.scheme == "https" and self.configuration["verifyCertificate"] is False:
            _log.warning("The certificate of the NAS at %s is not checked", self.nas.address)

    async def refresh(self) -> None:
        """A refused login is no failure: Reeve would start the instance again, and DSM blocks who tries too often."""
        try:
            self.devices = await read(self.nas, seconds=PATIENT_SECONDS if self.devices else TIMEOUT_SECONDS)
        except LoginRefused as refused:
            self.devices = []
            await self._report_login(refused.message)
        else:
            await self._report_login(None)

    async def _report_login(self, refusal: str | None) -> None:
        if refusal == self.refusal:
            return
        if refusal is None:
            await self.host.issue_clear({"code": LOGIN_REFUSED})
        else:
            issue: IssueReport = {
                "code": LOGIN_REFUSED,
                "severity": "Error",
                "message": refusal,
                "fixHint": "Sign in again. The plugin stops trying until then, as wrong logins make the NAS block all.",
                "repairFlowId": SIGN_IN,
            }
            await self.host.issue_raise(issue)
        self.refusal = refusal

    async def health_get(self, host: reeve.Host, request: Empty, /) -> HealthReport:
        if self.refusal:
            return {"status": "Degraded", "message": self.refusal}
        return await super().health_get(host, request)

    async def menu_get(self, host: reeve.Host, request: Empty, /) -> MenuGetResponse:
        return {"actions": [{"actionId": action, "label": label} for action, (label, _, _) in ACTIONS.items()]}

    async def action_flow_start(self, host: reeve.Host, request: ActionFlowStartRequest, /) -> ConfigFlowStep:
        label, warning, _ = ACTIONS[request["actionId"]]
        return flows.info(CONFIRM, f"{label}?", warning)

    async def action_flow_submit(self, host: reeve.Host, request: ActionFlowSubmitRequest, /) -> FlowSubmitResponse:
        system = self.nas.library.system
        try:
            await self.nas.ask(system.reboot if request["actionId"] == RESTART else system.shutdown)
        except reeve.PluginError as error:
            return flows.error(error.message)
        return flows.finish({"Description": ACTIONS[request["actionId"]][2]})

    @classmethod
    async def config_flow_start(cls, host: reeve.Host, request: Empty) -> ConfigFlowStep:
        address = flows.field(
            "host",
            "Address",
            description="The name or IP address of the NAS. Reeve uses HTTPS on port 5001. For anything else enter the "
            "whole address, such as http://192.0.2.20:5000.",
        )
        verify = flows.field(
            "verifyCertificate",
            "Check the certificate",
            "Boolean",
            required=False,
            default="true",
            description="A NAS mostly makes its certificate itself, which no check accepts. With the check off the "
            "connection is encrypted, but another device could pose as the NAS.",
        )
        return flows.form(NAS, "Synology NAS", [address, *_login_fields(KEEP_PASSWORD), verify])

    @classmethod
    async def config_flow_submit(cls, host: reeve.Host, request: ConfigFlowSubmitRequest) -> FlowSubmitResponse:
        before = request["priorStepAnswers"]
        is_code = request["stepId"] == CODE
        entered, configured = before[NAS] if is_code else request["answers"], before.get(CONFIGURED, {})
        if not entered.get("password"):
            if "password" not in configured:
                return flows.retry("Enter the password of the user.")
            return flows.finish(entered | {name: configured[name] for name in SECRETS if name in configured})
        try:
            login = await _sign_in(entered, request["answers"]["code"] if is_code else None)
        except reeve.PluginError as error:
            return _instead(error, allow_back=True)
        return flows.finish(entered | login)

    @classmethod
    async def repair_flow_start(
        cls, instance: Self | None, host: reeve.Host, request: RepairFlowStartRequest, /
    ) -> ConfigFlowStep:
        user = None if instance is None else instance.nas.user
        return flows.form(LOGIN, "Sign in to the NAS", _login_fields(user=user))

    @classmethod
    async def repair_flow_submit(
        cls, instance: Self | None, host: reeve.Host, request: RepairFlowSubmitRequest, /
    ) -> FlowSubmitResponse:
        instance_id, answers = request["pluginInstanceId"], request["answers"]
        is_code = request["stepId"] == CODE
        entered = request["priorStepAnswers"][LOGIN] if is_code else answers
        saved = (await host.settings_config_get({"instanceId": instance_id}))["config"]
        verify = saved.get("verifyCertificate", "").lower() != "false"
        try:
            login = await _sign_in(
                {"host": saved["host"], "verifyCertificate": verify, **entered}, answers["code"] if is_code else None
            )
        except reeve.PluginError as error:
            return _instead(error)
        kept = {name: value for name, value in saved.items() if name not in SECRETS}
        await host.settings_config_save(
            {"instanceId": instance_id, "config": kept | login, "sensitiveFieldNames": SECRETS}
        )
        if instance is not None:
            instance.nas.use(login["username"], login["password"], login.get("deviceToken"))
            await instance.update()
        return flows.finish()


async def _sign_in(configuration: Mapping[str, Any], code: str | None) -> dict[str, str]:
    """Reads the NAS once, and gives the login that works from now on without a code."""
    async with opened(configuration) as nas:
        await read(nas, code=code and code.replace(" ", ""))
        login = {"username": configuration["username"], "password": configuration["password"]}
        if code is None:
            return login
        if nas.library.device_token is None:
            raise reeve.PluginError("The NAS gave Reeve no token for the code and would ask for one at every login.")
        return login | {"deviceToken": nas.library.device_token}


def _instead(error: reeve.PluginError, *, allow_back: bool = False) -> FlowSubmitResponse:
    """What follows a login that did not work."""
    if not isinstance(error, CodeWanted):
        return flows.retry(error.message)
    code = flows.field("code", "Code", sensitive=True, description="The six digits that your authenticator app shows.")
    text = "The NAS wants a one-time code. Reeve needs it only now, as the NAS remembers Reeve after that."
    return flows.next_step(flows.form(CODE, "Enter the code", [code], description=text, allow_back=allow_back))


def _login_fields(may_be_empty: str | None = None, *, user: str | None = None) -> list[PluginConfigField]:
    """The fields of a login. `may_be_empty` says when the password is not needed."""
    return [
        flows.field(
            "username", "User name", default=user, description="A user of the NAS in the group administrators."
        ),
        flows.field("password", "Password", "Password", required=may_be_empty is None, description=may_be_empty),
    ]


if __name__ == "__main__":
    reeve.run(SynologyDsm)
