import asyncio
from ipaddress import AddressValueError, IPv4Address
from typing import ClassVar, Self

import reeve
from aiowebostv import WebOsClient, WebOsTvConnectionError, WebOsTvError, WebOsTvPairError, WebOsTvState
from reeve import flows
from reeve.polling import PollingPlugin
from reeve.records import (
    ConfigFlowEndedRequest,
    ConfigFlowStep,
    ConfigFlowSubmitRequest,
    Empty,
    FlowSubmitResponse,
    HealthReport,
    IssueReport,
    NativePluginFacts,
    RepairFlowStartRequest,
    RepairFlowSubmitRequest,
)

from connection import Pairings, absence
from devices import Tv

DEVICE, SCREEN, READY = "device", "screen", "ready"
CONFIGURED = "__options_flow_prior__"
PAIR_AGAIN = "pair-again"
KEY_REFUSED = "KEY_REFUSED"
SCREEN_SECONDS = 1
WHOLE_NETWORK = "255.255.255.255"
LET_IN_SECONDS = 20
"""How long a refresh waits for a TV that answers. The connection goes on without it when somebody has to accept."""


class WebOsTv(PollingPlugin):
    """One TV. It reports each change itself, and while it is off the plugin tries to connect again and again."""

    facts: ClassVar[NativePluginFacts] = {"repairFlowIds": [PAIR_AGAIN]}
    pairings: ClassVar[Pairings] = Pairings()
    interval = 10
    command_errors = WebOsTvError
    client: WebOsClient
    tv: Tv
    key: str | None
    is_refused = False
    obstacle: str | None = None
    """Why the TV does not let the plugin in, although it is on."""
    away: str | None = None
    """Why there is no connection. That is the normal state of a TV most of the day and no trouble."""
    issue: str | None = ""
    """The problem that was reported last. It is empty at first, so that one of an earlier run is taken back."""

    async def connect(self) -> None:
        configuration = self.configuration
        self.host_address: str = configuration["host"]
        self.key = configuration["clientKey"]
        self.client = WebOsClient(self.host_address, self.key)
        self.resources.push_async_callback(self.client.disconnect)
        self.tv = Tv(
            configuration["deviceId"],
            configuration["name"] or "LG webOS TV",
            self.client,
            [mac for mac in (configuration["mac"] or "").split(",") if mac],
            configuration["wakeAddress"] or WHOLE_NETWORK,
        )
        self.devices = [self.tv]
        await self.client.register_state_update_callback(self._pushed)

    async def refresh(self) -> None:
        if self.is_refused:
            return
        obstacle = away = None
        try:
            async with asyncio.timeout(LET_IN_SECONDS):
                await self.client.connect()
        except WebOsTvConnectionError as error:
            away = absence(self.host_address, error)
        except TimeoutError:
            obstacle = (
                f"The TV at {self.host_address} does not let Reeve in yet. Accept it when the TV asks on its screen."
            )
        except WebOsTvPairError:
            self.is_refused = True
            obstacle = f"The TV at {self.host_address} does not accept the key of Reeve any more."
            await self._report_issue(obstacle)
        else:
            is_new = self.unsaved_key is not None
            await self._report_issue(f"The TV at {self.host_address} gave Reeve a new key." if is_new else None)
        self.obstacle, self.away = obstacle, away
        self.tv.is_let_in = obstacle is None

    async def _pushed(self, state: WebOsTvState) -> None:
        self.tv.seen(state)
        self.run_in_background(self.report())

    @property
    def unsaved_key(self) -> str | None:
        """The key of a TV that had forgotten the old one and was told on its screen to accept Reeve again."""
        return self.client.client_key if self.client.client_key != self.key else None

    async def _report_issue(self, text: str | None) -> None:
        if text == self.issue:
            return
        if text is None:
            await self.host.issue_clear({"code": KEY_REFUSED})
        else:
            issue: IssueReport = {
                "code": KEY_REFUSED,
                "severity": "Error" if self.is_refused else "Warning",
                "message": text,
                "fixHint": "Pair the TV again. You need its remote control."
                if self.is_refused
                else "Start the repair to save it. Otherwise the TV asks again after the next start.",
                "repairFlowId": PAIR_AGAIN,
            }
            await self.host.issue_raise(issue)
        self.issue = text

    async def use(self, key: str) -> None:
        """Goes on with a key that was saved."""
        if key != self.client.client_key:
            await self.client.disconnect()
            self.client.client_key = key
        self.key = key
        self.is_refused = False
        await self.update()

    async def health_get(self, host: reeve.Host, request: Empty, /) -> HealthReport:
        if self.obstacle is not None:
            return {"status": "Degraded", "message": self.obstacle}
        health = await super().health_get(host, request)
        if self.away is not None:
            health["message"] = f"{self.away} That is normal while the TV is off."
        return health

    @classmethod
    async def config_flow_start(cls, host: reeve.Host, request: Empty) -> ConfigFlowStep:
        return _device("Turn the TV on. It will ask on its screen whether it may be controlled.")

    @classmethod
    async def config_flow_submit(cls, host: reeve.Host, request: ConfigFlowSubmitRequest) -> FlowSubmitResponse:
        before = request["priorStepAnswers"]
        answers = before[DEVICE] if request["stepId"] == SCREEN else request["answers"]
        entered = {name: text for name in ("host", "wakeAddress") if (text := (answers.get(name) or "").strip())}
        if request["stepId"] == SCREEN:
            try:
                paired = cls.pairings.result(request["flowId"], entered["host"])
            except reeve.PluginError as error:
                return flows.next_step(_device(error.message, **entered))
            return flows.poll(SCREEN, SCREEN_SECONDS) if paired is None else flows.finish(entered | paired)
        await cls.pairings.stop(request["flowId"])
        try:
            IPv4Address(entered.get("wakeAddress", WHOLE_NETWORK))
        except AddressValueError:
            return flows.retry("The address for switching on has to be an IPv4 address.")
        if CONFIGURED in before:
            return flows.finish(before[CONFIGURED] | entered)
        return flows.next_step(_screen(allow_back=True))

    @classmethod
    async def config_flow_ended(cls, host: reeve.Host, request: ConfigFlowEndedRequest, /) -> None:
        await cls.pairings.stop(request["flowId"])

    @classmethod
    async def repair_flow_start(
        cls, instance: Self | None, host: reeve.Host, request: RepairFlowStartRequest, /
    ) -> ConfigFlowStep:
        return _ready("Turn the TV on and take its remote control. When it asks on its screen, accept.")

    @classmethod
    async def repair_flow_submit(
        cls, instance: Self | None, host: reeve.Host, request: RepairFlowSubmitRequest, /
    ) -> FlowSubmitResponse:
        instance_id = request["pluginInstanceId"]
        configuration = (await host.settings_config_get({"instanceId": instance_id}))["config"]
        key = None if instance is None else instance.unsaved_key
        if key is None:
            if request["stepId"] == READY:
                return flows.next_step(_screen())
            try:
                paired = cls.pairings.result(request["flowId"], configuration["host"])
            except reeve.PluginError as error:
                return flows.next_step(_ready(error.message))
            if paired is None:
                return flows.poll(SCREEN, SCREEN_SECONDS)
            key = paired["clientKey"]
        await host.settings_config_save(
            {
                "instanceId": instance_id,
                "config": configuration | {"clientKey": key},
                "sensitiveFieldNames": ["clientKey"],
            }
        )
        if instance is not None:
            await instance.use(key)
        return flows.finish()


def _device(text: str, *, host: str | None = None, wakeAddress: str | None = None) -> ConfigFlowStep:
    address = flows.field(
        "host", "Address", default=host, description="The IP address or name of the TV. Example: 192.0.2.20"
    )
    wake_address = flows.field(
        "wakeAddress",
        "Address for switching on",
        required=False,
        default=wakeAddress,
        description="Where the Wake-on-LAN packet goes. Leave it empty unless the TV is in another network.",
    )
    return flows.form(DEVICE, "LG webOS TV", [address, wake_address], description=text)


def _screen(*, allow_back: bool = False) -> ConfigFlowStep:
    text = "The TV asks on its screen whether it may be controlled. Accept with its remote control."
    return flows.polling(SCREEN, "Accept on the TV", SCREEN_SECONDS, description=text, allow_back=allow_back)


def _ready(text: str) -> ConfigFlowStep:
    return flows.info(READY, "Pair the TV again", text)


if __name__ == "__main__":
    reeve.run(WebOsTv)
