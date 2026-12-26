from typing import ClassVar, Self

import aiohttp
import reeve
from homewizard_energy import has_v2_api
from reeve import flows
from reeve.polling import PollingPlugin
from reeve.records import (
    ConfigFlowStep,
    ConfigFlowSubmitRequest,
    Empty,
    FlowSubmitResponse,
    IssueReport,
    NativePluginFacts,
    RepairFlowStartRequest,
    RepairFlowSubmitRequest,
)

from connection import PRESS_THE_BUTTON, TokenRefused, asking, check, client, pair
from devices import Meter

DEVICE, BUTTON = "device", "button"
CONFIGURED = "__options_flow_prior__"
PAIR_AGAIN = "pair-again"
TOKEN_REFUSED = "TOKEN_REFUSED"
BUTTON_SECONDS = 2


class HomeWizard(PollingPlugin):
    facts: ClassVar[NativePluginFacts] = {"repairFlowIds": [PAIR_AGAIN]}
    interval = 5
    session: aiohttp.ClientSession
    meter: Meter
    is_token_refused: bool | None = None

    async def connect(self) -> None:
        self.session = await self.resources.enter_async_context(aiohttp.ClientSession())
        self.use(self.configuration["token"])

    def use(self, token: str | None) -> None:
        self.meter = Meter(client(self.configuration["host"], token, self.session))

    async def refresh(self) -> None:
        meter = self.meter
        try:
            async with asking(self.configuration["host"]):
                await meter.refresh()
        except TokenRefused as refused:
            await self._report_token(refused)
            raise
        await self._report_token(None)
        self.devices = list(meter.devices.values())

    async def _report_token(self, refused: TokenRefused | None) -> None:
        if self.is_token_refused is (refused is not None):
            return
        if refused is None:
            await self.host.issue_clear({"code": TOKEN_REFUSED})
        else:
            issue: IssueReport = {
                "code": TOKEN_REFUSED,
                "severity": "Error",
                "message": refused.message,
                "fixHint": "Pair the device again. You need to press its button.",
                "repairFlowId": PAIR_AGAIN,
            }
            await self.host.issue_raise(issue)
        self.is_token_refused = refused is not None

    @classmethod
    async def config_flow_start(cls, host: reeve.Host, request: Empty) -> ConfigFlowStep:
        address = flows.field(
            "host", "Address", description="The IP address or name of the device. Example: 192.0.2.20"
        )
        return flows.form(DEVICE, "HomeWizard device", [address])

    @classmethod
    async def config_flow_submit(cls, host: reeve.Host, request: ConfigFlowSubmitRequest) -> FlowSubmitResponse:
        before = request["priorStepAnswers"]
        if request["stepId"] == BUTTON:
            address = before[DEVICE]["host"]
            try:
                token = await pair(address, _user(request["flowId"]))
            except reeve.PluginError as error:
                return flows.next_step(_button(error.message, allow_back=True))
            return flows.finish({"host": address, "token": token})
        address, configured = request["answers"]["host"], before.get(CONFIGURED, {})
        if await has_v2_api(address):
            if "token" in configured:
                return flows.finish({"host": address, "token": configured["token"]})
            return flows.next_step(_button(allow_back=True))
        try:
            await check(address)
        except reeve.PluginError as error:
            return flows.retry(error.message)
        return flows.finish({"host": address})

    @classmethod
    async def repair_flow_start(
        cls, instance: Self | None, host: reeve.Host, request: RepairFlowStartRequest, /
    ) -> ConfigFlowStep:
        return _button()

    @classmethod
    async def repair_flow_submit(
        cls, instance: Self | None, host: reeve.Host, request: RepairFlowSubmitRequest, /
    ) -> FlowSubmitResponse:
        instance_id = request["pluginInstanceId"]
        configuration = (await host.settings_config_get({"instanceId": instance_id}))["config"]
        try:
            token = await pair(configuration["host"], _user(request["flowId"]))
        except reeve.PluginError as error:
            return flows.next_step(_button(error.message))
        await host.settings_config_save(
            {
                "instanceId": instance_id,
                "config": configuration | {"token": token},
                "sensitiveFieldNames": ["token"],
            }
        )
        if instance is not None:
            instance.use(token)
            await instance.update()
        return flows.finish()


def _button(text: str = PRESS_THE_BUTTON, *, allow_back: bool = False) -> ConfigFlowStep:
    return flows.polling(BUTTON, "Pair the device", BUTTON_SECONDS, description=text, allow_back=allow_back)


def _user(flow_id: str) -> str:
    """The device keeps a token for each name, so a flow has its own and gets the same when it asks twice."""
    return f"reeve#{flow_id[:6]}"


if __name__ == "__main__":
    reeve.run(HomeWizard)
