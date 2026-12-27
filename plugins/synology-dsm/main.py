import logging
from collections.abc import Mapping
from contextlib import AsyncExitStack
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

from certificates import FINGERPRINT, NAMES, Certificate, fields_of, is_older, readable, with_certificate
from connection import (
    PATIENT_SECONDS,
    TIMEOUT_SECONDS,
    CertificateChanged,
    CertificateProblem,
    CodeWanted,
    LoginRefused,
    Nas,
    certificate_of,
    is_pinned,
    opened,
    remembered,
)
from devices import read

NAS, LOGIN, CODE, CONFIRM, READY, CERTIFICATE = "nas", "login", "code", "confirm", "ready", "certificate"
CONFIGURED = "__options_flow_prior__"
SIGN_IN, TRUST = "sign-in", "trust-certificate"
LOGIN_REFUSED, CERTIFICATE_CHANGED = "LOGIN_REFUSED", "CERTIFICATE_CHANGED"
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
    facts: ClassVar[NativePluginFacts] = {"repairFlowIds": [SIGN_IN, TRUST]}
    interval = 15 * 60
    nas: Nas
    refusal: str | None = ""
    """Why the NAS does not accept the login. It is empty at first, so that an issue of an earlier run is taken back."""

    stranger: str | None = ""
    """What is wrong with the certificate, if anything, and empty at first for the same reason."""
    saved_certificate: Certificate | None = None
    """The one that is known to be in the saved configuration."""
    is_open: bool = False
    """Whether the NAS had the certificate of the settings when it was looked at last."""
    is_unsaved: bool = False
    """Whether the certificate could not be saved, which is logged once."""

    async def connect(self) -> None:
        self.settings: Mapping[str, Any] = self.configuration
        self._opened = AsyncExitStack()
        self.resources.push_async_callback(self._close)
        try:
            if is_pinned(self.configuration):
                self.saved_certificate = remembered(self.configuration)
                if self.saved_certificate is None:
                    self.settings = await self._stored()
            await self._use(self.settings)
        except CertificateProblem as problem:
            await self._report_certificate(problem)
            raise

    async def _close(self) -> None:
        await self._opened.aclose()

    async def refresh(self) -> None:
        """A refused login is no failure: Reeve would start the instance again, and DSM blocks who tries too often."""
        refusal = None
        try:
            if self.is_open:
                try:
                    refusal = await self._read()
                except CertificateChanged:
                    self.is_open = False
            if not self.is_open:
                await self._use(await self._stored())
                refusal = await self._read()
            if await self._is_certificate_replaced():
                refusal = await self._read()
        except CertificateProblem as problem:
            await self._report_certificate(problem)
            raise
        except reeve.PluginError as error:
            if self.stranger:
                raise reeve.PluginError(f"{self.stranger} {error.message}") from None
            raise
        await self._report_certificate(None)
        await self._report_login(refusal)

    async def _read(self) -> str | None:
        """Gives the reason when the NAS refuses the login."""
        try:
            self.devices = await read(self.nas, seconds=PATIENT_SECONDS if self.devices else TIMEOUT_SECONDS)
        except LoginRefused as refused:
            self.devices = []
            return refused.message
        return None

    async def _stored(self) -> Mapping[str, Any]:
        """The configuration as it is now, since another replica or a repair can have saved a certificate.

        The certificate that the instance knows is not forgotten when there is none, or when nobody can tell.
        """
        if not is_pinned(self.settings):
            return self.settings
        try:
            stored: Mapping[str, Any] = await _load(self.host, await self._instance_id())
        except reeve.HostError as error:
            _log.debug("The configuration could not be read: %s", error.message)
            if self.known_certificate is None:
                raise reeve.PluginError(
                    "The saved configuration, which tells which certificate the NAS had, cannot be read. So the NAS "
                    "gets no password yet."
                ) from None
            stored = self.settings
        if not stored.get(FINGERPRINT):
            stored = with_certificate(stored, self.known_certificate)
        return {**stored, "verifyCertificate": False}

    async def _instance_id(self) -> str:
        instance_id = (await self.host.host_info()).get("instanceId")
        assert instance_id is not None
        return instance_id

    @property
    def known_certificate(self) -> Certificate | None:
        return self.nas.certificate if hasattr(self, "nas") else self.saved_certificate

    async def _is_certificate_replaced(self) -> bool:
        """Saves the one of an instance which a version made that did not look at it, and the renewal of a saved one.

        Another replica can do the same at that time. So the one that was stored counts, which is read once more after
        it was saved.
        """
        known = self.nas.certificate
        if known is None or known == self.saved_certificate:
            return False
        try:
            instance_id = await self._instance_id()
            saved = await _load(self.host, instance_id)
            stored = remembered(saved)
            if stored is None or is_older(stored, known, remembered(self.settings)):
                await _save(self.host, instance_id, with_certificate(saved, known))
                return False
        except reeve.HostError as error:
            if not self.is_unsaved:
                _log.warning("The certificate of the NAS could not be saved: %s", error.message)
            self.is_unsaved = True
            return False
        self.saved_certificate = stored
        if stored.fingerprint == known.fingerprint:
            self.nas.certificate = stored
            return False
        await self._use({**saved, "verifyCertificate": False})
        return True

    async def _report_certificate(self, problem: CertificateProblem | None) -> None:
        stranger = None if problem is None else problem.message
        if stranger == self.stranger:
            return
        if problem is None:
            await self.host.issue_clear({"code": CERTIFICATE_CHANGED})
        else:
            issue: IssueReport = {
                "code": CERTIFICATE_CHANGED,
                "severity": "Error",
                "message": problem.message,
                "fixHint": problem.hint,
                "repairFlowId": TRUST,
            }
            await self.host.issue_raise(issue)
        self.stranger = stranger

    async def go_on(self, configuration: Mapping[str, Any]) -> None:
        """Goes on with a configuration that was saved."""
        self.settings, self.is_open = configuration, False
        await self.update()

    async def doubt(self, problem: CertificateProblem) -> None:
        """Looks at the NAS again at the next refresh, which it would not do while the login is refused."""
        self.is_open = False
        await self._report_certificate(problem)

    async def _use(self, configuration: Mapping[str, Any]) -> None:
        """Ends the connection that was used before once there is another one."""
        self.settings, self.is_open = configuration, False
        fresh = AsyncExitStack()
        self.nas = await fresh.enter_async_context(opened(configuration))
        before, self._opened, self.is_open = self._opened, fresh, True
        await before.aclose()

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
            description="A NAS mostly makes its certificate itself, which no check accepts. With the check off Reeve "
            "remembers the certificate that the NAS has now and accepts no other one.",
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
            kept = [*SECRETS, FINGERPRINT, NAMES]
            return flows.finish(entered | {name: configured[name] for name in kept if name in configured})
        is_same = entered["host"] == configured.get("host")
        known = {name: configured[name] for name in (FINGERPRINT, NAMES) if is_same and name in configured}
        try:
            login = await _sign_in(entered | known, request["answers"]["code"] if is_code else None)
        except reeve.PluginError as error:
            return _instead(error, allow_back=True)
        return flows.finish(entered | login)

    @classmethod
    async def repair_flow_start(
        cls, instance: Self | None, host: reeve.Host, request: RepairFlowStartRequest, /
    ) -> ConfigFlowStep:
        if request["repairFlowId"] == TRUST:
            text = (
                "Another device can pose as the NAS with a certificate of its own. Go on only when you know why the "
                "NAS has a new one, for example because it renewed the old one or was reset."
            )
            return flows.info(READY, "Confirm the certificate of the NAS", text)
        user = None if instance is None else instance.nas.user
        return flows.form(LOGIN, "Sign in to the NAS", _login_fields(user=user))

    @classmethod
    async def repair_flow_submit(
        cls, instance: Self | None, host: reeve.Host, request: RepairFlowSubmitRequest, /
    ) -> FlowSubmitResponse:
        if request["repairFlowId"] == TRUST:
            return await cls._trust(instance, host, request)
        instance_id, answers = request["pluginInstanceId"], request["answers"]
        is_code = request["stepId"] == CODE
        entered = request["priorStepAnswers"][LOGIN] if is_code else answers
        saved = await _load(host, instance_id)
        if instance is not None and not saved.get(FINGERPRINT):
            saved = with_certificate(saved, instance.known_certificate)
        verify = saved.get("verifyCertificate", "").lower() != "false"
        configuration = {name: value for name, value in saved.items() if name not in SECRETS} | entered
        try:
            login = await _sign_in({**configuration, "verifyCertificate": verify}, answers["code"] if is_code else None)
        except reeve.PluginError as error:
            if instance is not None and isinstance(error, CertificateProblem):
                await instance.doubt(error)
            return _instead(error)
        configuration |= login
        await _save(host, instance_id, configuration)
        if instance is not None:
            await instance.go_on({**configuration, "verifyCertificate": verify})
        return flows.finish()

    @classmethod
    async def _trust(
        cls, instance: Self | None, host: reeve.Host, request: RepairFlowSubmitRequest
    ) -> FlowSubmitResponse:
        instance_id = request["pluginInstanceId"]
        saved = await _load(host, instance_id)
        if request["stepId"] == READY:
            try:
                now = await certificate_of(saved["host"])
            except reeve.PluginError as error:
                return flows.retry(error.message)
            field = flows.field(
                "certificate",
                "Fingerprint",
                default=now.fingerprint,
                description="SHA-256. The browser shows the same one for the certificate when you open DSM.",
            )
            return flows.next_step(flows.form(CERTIFICATE, "Trust this certificate?", [field]))
        certificate = readable(request["answers"][FINGERPRINT])
        if certificate is None:
            return flows.retry("A SHA-256 fingerprint has 64 hexadecimal digits.")
        saved = with_certificate(saved, Certificate(certificate))
        await _save(host, instance_id, saved)
        if instance is not None:
            await instance.go_on({**saved, "verifyCertificate": False})
        return flows.finish()


async def _load(host: reeve.Host, instance_id: str) -> dict[str, str]:
    return (await host.settings_config_get({"instanceId": instance_id}))["config"]


async def _save(host: reeve.Host, instance_id: str, configuration: dict[str, str]) -> None:
    await host.settings_config_save(
        {"instanceId": instance_id, "config": configuration, "sensitiveFieldNames": SECRETS}
    )


async def _sign_in(configuration: Mapping[str, Any], code: str | None) -> dict[str, str]:
    """Reads the NAS once, and gives the login that works from now on without a code."""
    async with opened(configuration) as nas:
        await read(nas, code=code and code.replace(" ", ""))
        login = {"username": configuration["username"], "password": configuration["password"]}
        login |= fields_of(nas.certificate)
        if code is None:
            return login
        if nas.library.device_token is None:
            raise reeve.PluginError("The NAS gave Reeve no token for the code and would ask for one at every login.")
        return login | {"deviceToken": nas.library.device_token}


def _instead(error: reeve.PluginError, *, allow_back: bool = False) -> FlowSubmitResponse:
    """What follows a login that did not work."""
    if isinstance(error, CertificateProblem):
        return flows.retry(f"{error.message} Confirm the certificate with the repair of that problem first.")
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
