import maps  # noqa: F401  # isort: skip  # pyright: ignore[reportUnusedImport]
import asyncio
import json
import logging
from collections.abc import Mapping
from contextlib import suppress
from typing import Any, ClassVar, Self

import reeve
from reeve import flows
from reeve.polling import PollingPlugin
from reeve.records import (
    ConfigFlowStep,
    ConfigFlowSubmitRequest,
    ConnectionResourceRequest,
    Empty,
    FlowSubmitResponse,
    HealthReport,
    InputCommandRawRequest,
    IssueReport,
    NativePluginFacts,
    RepairFlowStartRequest,
    RepairFlowSubmitRequest,
)

from connection import (
    ASKED_ALL_DAY,
    GOES_ON,
    REQUEST_SECONDS,
    SERVERS,
    Account,
    SignIn,
    Store,
    ask_for_code,
    sign_in,
)
from devices import Unit, Vacuum, unit_of
from egress import cloud_session
from household import Appliance

ACCOUNT, CODE, SEND = "account", "code", "send"
SIGN_IN = "sign-in"
SIGN_IN_REFUSED = "SIGN_IN_REFUSED"
CONNECTION = "account"
"""The name under which an instance holds the account. Reeve tells the instance when it has lost it."""
START_SECONDS = 25
"""How long a start takes at most. Reeve gives it up after 30 seconds."""
AUTOMATIC = "auto"
REGIONS = {
    AUTOMATIC: "Find it",
    "eu": "Europe",
    "us": "United States and others",
    "cn": "China",
    "ru": "Russia",
}

_log = logging.getLogger(__name__)


class Roborock(PollingPlugin):
    facts: ClassVar[NativePluginFacts] = {"repairFlowIds": [SIGN_IN]}
    interval = 30
    absence: str | None = None
    """Why the devices of the account are not known."""
    behind = ""
    """Why new devices or names of rooms can be missing."""
    refusal: str | None = ""
    """What is wrong with the sign-in. It is empty at first, so that an issue of an earlier run is taken back."""

    def __init__(self, host: reeve.Host, configuration: Mapping[str, Any]) -> None:
        super().__init__(host, configuration)
        self.units: list[Unit[Any]] = []
        self.signed_in = SignIn.of(configuration)
        self.store = Store(host, self.signed_in.data.rruid)
        self.account = self._account(self.signed_in)
        self._joins = asyncio.Lock()
        self._is_owner = self._is_loaded = False
        self._starts_until: float | None = None

    async def connect(self) -> None:
        self._starts_until = asyncio.get_running_loop().time() + START_SECONDS
        self.resources.push_async_callback(self._disown)
        await self._own()
        self.session = await self.resources.enter_async_context(cloud_session(self.host, REQUEST_SECONDS))
        await self._load()
        self.resources.push_async_callback(self._leave)
        await self._join()

    async def _own(self) -> None:
        """Fails when another copy of this instance has the account, so that it is not asked for twice."""
        if not (await self.host.connection_acquire({"resourceId": CONNECTION}))["held"]:
            raise reeve.PluginError("Another copy of this instance is connected to the account.")
        self._is_owner = True

    async def _load(self) -> None:
        """Reads what is stored, also after another copy had the account, which counted its requests there."""
        await self.store.load()
        self._is_loaded = True

    async def _disown(self) -> None:
        """Reeve would do it at a stop, but not after a start that failed."""
        if self._is_owner:
            with suppress(reeve.HostError):
                await self.host.connection_release({"resourceId": CONNECTION})

    async def connection_lost(self, host: reeve.Host, request: ConnectionResourceRequest, /) -> None:
        self._is_owner = self._is_loaded = False
        async with self._joins:
            await self._drop()

    async def _drop(self) -> None:
        await self.account.close()
        self.units, self.devices = [], []
        self.account = self._account(self.signed_in)

    def _account(self, signed_in: SignIn) -> Account:
        return Account(self.host, signed_in, self.store, self._ready, self._refused)

    async def _leave(self) -> None:
        await self.account.close()

    async def _join(self) -> None:
        """A failure does not fail the start: Reeve would repeat it, and Roborock blocks who asks too often."""
        try:
            await self.account.join(self.session)
        except reeve.PluginError as error:
            self.absence = error.message
            return
        self.absence = None
        if not self.refusal:
            self.refusal = None
            await self.host.issue_clear({"code": SIGN_IN_REFUSED})
        await self._tell_new()

    async def _catch_up(self) -> None:
        """Asks for what had to wait because of the limit of a day, while the devices work on."""
        places = set(self.store.unnamed)
        self.store.unnamed.clear()
        for unit in self.units:
            if isinstance(unit, Vacuum):
                unit.name_rooms(places)
        if self.store.is_list_old:
            await self.account.catch_up(self.session)
            await self._tell_new()

    async def _tell_new(self) -> None:
        for name, model in self.account.unsupported:
            _log.warning("%s is a %s, which the plugin does not support.", name, model)
        for device in self._waiting:
            await self.host.device_availability({"sourceId": device.duid, "online": False})

    def _ready(self, device: Appliance) -> None:
        unit = unit_of(device)
        unit.follow(self._report_soon)
        self.units.append(unit)
        if self.account.devices is not None:
            self.run_in_background(self.update())

    def _report_soon(self) -> None:
        self.run_in_background(self.report())

    def _refused(self) -> None:
        if not self.refusal:
            self.refusal = (
                "Roborock does not accept the sign-in any more. It also does that for a while after too many requests."
            )
            self.run_in_background(self._raise_refusal(self.refusal))

    async def _raise_refusal(self, refusal: str) -> None:
        issue: IssueReport = {
            "code": SIGN_IN_REFUSED,
            "severity": "Error",
            "message": refusal,
            "fixHint": "Sign in again with a new code. Vacuums in the home network may go on working until then.",
            "repairFlowId": SIGN_IN,
        }
        await self.host.issue_raise(issue)

    @property
    def _waiting(self) -> list[Appliance]:
        """The devices that have not answered since the start. What they can do is not known yet."""
        known = {unit.source_id for unit in self.units}
        devices = self.account.devices or []
        return [device for device in devices if device.duid not in known]

    async def refresh(self) -> None:
        async with self._joins:
            if not self._is_owner:
                await self._own()
            if not self._is_loaded:
                await self._load()
            if self.account.devices is None:
                await self._join()
            elif self.store.is_behind and self.store.is_open:
                await self._catch_up()
        try:
            async with asyncio.timeout_at(self._starts_until):
                await asyncio.gather(*(unit.refresh() for unit in self.units))
        except TimeoutError:
            _log.warning("Not all devices answered during the start.")
        self._starts_until = None
        behind = ""
        if self.store.is_behind:
            behind = f"{self.store.trouble if self.store.has_requests_left else ASKED_ALL_DAY} {GOES_ON}"
        if behind and behind != self.behind:
            _log.warning("%s", behind)
        self.behind = behind
        self.devices = [unit for unit in self.units if not unit.is_odd]
        if self.account.is_accepted_again() and self.refusal:
            self.refusal = None
            await self.host.issue_clear({"code": SIGN_IN_REFUSED})
        if self._is_loaded:
            await self.store.save()

    async def use(self, signed_in: SignIn) -> None:
        """Goes on with another sign-in for the same account."""
        async with self._joins:
            self.signed_in = signed_in
            await self._drop()
            self.refusal = ""
            self.store.allow_asking()
            await self._join()
        await self.update()

    async def health_get(self, host: reeve.Host, request: Empty, /) -> HealthReport:
        message = self.refusal or self.absence
        if not message:
            waiting = [f"{device.name} did not answer yet." for device in self._waiting]
            missed = [f"{unit.name} {unit.trouble}." for unit in self.units if unit.is_missed]
            message = " ".join([*waiting, *missed, self.behind or self.account.trouble]).strip()
        if message:
            return {"status": "Degraded", "message": message}
        return await super().health_get(host, request)

    async def input_command_raw(self, host: reeve.Host, request: InputCommandRawRequest, /) -> None:
        """Reeve sends the properties without a member like this, all of them in the payload."""
        unit = next((unit for unit in self.units if unit.source_id == request["sourceId"]), None)
        if unit is None:
            raise reeve.PluginError(f"There is no device '{request['sourceId']}'.", "INVALID_OPERATION")
        await unit.write(json.loads(request["payloadJson"]))
        await self.update()

    @classmethod
    async def config_flow_start(cls, host: reeve.Host, request: Empty) -> ConfigFlowStep:
        fields = [
            flows.field("username", "E-mail address", description="The address of your Roborock account."),
            flows.field("region", "Region", "Select", default=AUTOMATIC, options=REGIONS),
        ]
        return flows.form(
            ACCOUNT,
            "Roborock account",
            fields,
            description="Roborock sends a code to this address. Reeve needs no password.",
        )

    @classmethod
    async def config_flow_submit(cls, host: reeve.Host, request: ConfigFlowSubmitRequest) -> FlowSubmitResponse:
        answers = request["answers"]
        try:
            if request["stepId"] == ACCOUNT:
                server = await ask_for_code(host, answers["username"].strip(), SERVERS.get(answers["region"]))
                return flows.next_step(_code_form(server))
            username = request["priorStepAnswers"][ACCOUNT]["username"].strip()
            signed_in = await sign_in(host, username, answers["server"], answers["code"].strip())
        except reeve.PluginError as error:
            return flows.retry(error.message)
        return flows.finish(signed_in.configuration)

    @classmethod
    async def repair_flow_start(
        cls, instance: Self | None, host: reeve.Host, request: RepairFlowStartRequest, /
    ) -> ConfigFlowStep:
        return flows.info(SEND, "Sign in again", "Roborock sends a code to the e-mail address of the account.")

    @classmethod
    async def repair_flow_submit(
        cls, instance: Self | None, host: reeve.Host, request: RepairFlowSubmitRequest, /
    ) -> FlowSubmitResponse:
        instance_id = request["pluginInstanceId"]
        saved = (await host.settings_config_get({"instanceId": instance_id}))["config"]
        try:
            if request["stepId"] == SEND:
                return flows.next_step(_code_form(await ask_for_code(host, saved["username"], saved["baseUrl"])))
            signed_in = await sign_in(host, saved["username"], saved["baseUrl"], request["answers"]["code"].strip())
        except reeve.PluginError as error:
            return flows.retry(error.message)
        await host.settings_config_save(
            {
                "instanceId": instance_id,
                "config": {**saved, **signed_in.configuration},
                "sensitiveFieldNames": ["userData"],
            }
        )
        if instance is not None:
            await asyncio.shield(instance.run_in_background(instance.use(signed_in)))
        return flows.finish()


def _code_form(server: str) -> ConfigFlowStep:
    fields = [
        flows.field("code", "Code", sensitive=True, description="The code from the e-mail."),
        flows.field(
            "server",
            "Server",
            "Select",
            default=server,
            options={server: server},
            description="The server that has the account.",
        ),
    ]
    return flows.form(CODE, "Enter the code", fields, allow_back=True)


if __name__ == "__main__":
    reeve.run(Roborock)
