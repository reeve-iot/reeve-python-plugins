from datetime import UTC, datetime
from typing import ClassVar, Self

import aiohttp
import reeve
from aiohue.errors import AiohueException
from aiohue.v2.controllers.events import EventType
from aiohue.v2.models.bell_button import BellButton
from aiohue.v2.models.button import Button
from aiohue.v2.models.relative_rotary import RelativeRotary
from reeve import flows
from reeve.polling import PollingPlugin
from reeve.records import (
    ConfigFlowStep,
    ConfigFlowSubmitRequest,
    DeviceEventRequest,
    Empty,
    FlowSubmitResponse,
    IssueReport,
    NativePluginFacts,
    RepairFlowStartRequest,
    RepairFlowSubmitRequest,
)

import devices
from connection import PRESS_THE_BUTTON, Access, HueBridge, PairingLost, certificate_of, find, new_session, pair

DEVICE, BUTTON = "device", "button"
CONFIGURED = "__options_flow_prior__"
PAIR_AGAIN = "pair-again"
PAIRING_LOST = "PAIRING_LOST"
BUTTON_SECONDS = 2


class Hue(PollingPlugin):
    """One bridge. It reports each change itself, and a refresh does something only when the connection was lost."""

    facts: ClassVar[NativePluginFacts] = {"repairFlowIds": [PAIR_AGAIN]}
    interval = 5
    command_errors = AiohueException
    access: Access
    session: aiohttp.ClientSession
    bridge: HueBridge | None = None
    is_pairing_lost: bool | None = None
    is_report_due = False

    async def connect(self) -> None:
        self.access = Access.of(self.configuration)
        self.held: set[str] = set()
        self.session = await self.resources.enter_async_context(new_session())
        self.resources.push_async_callback(self._disconnect)

    async def refresh(self) -> None:
        if self.bridge is None or not self.bridge.is_open:
            await self._disconnect()
            bridge = HueBridge(self.access, self.session)
            try:
                await bridge.open()
            except PairingLost as lost:
                await self._report_pairing(lost)
                raise
            bridge.subscribe(self._changed)
            self.bridge = bridge
            await self._report_pairing(None)
        self.devices = devices.of(self.bridge)

    async def _disconnect(self) -> None:
        if self.bridge is not None:
            await self.bridge.close()
            self.bridge = None

    def _changed(self, event: EventType, item: object) -> None:
        if event is EventType.RESOURCE_UPDATED and isinstance(item, Button | BellButton | RelativeRotary):
            if (request := self._event(item)) is not None:
                self.run_in_background(self.host.device_event(request))
        elif not self.is_report_due:
            self.is_report_due = True
            self.run_in_background(self._report_changes())

    async def _report_changes(self) -> None:
        """Reports at once what the bridge sent at once, such as the lights of a room."""
        self.is_report_due = False
        if self.bridge is not None:
            self.devices = devices.of(self.bridge)
            await self.report()

    def _event(self, control: Button | BellButton | RelativeRotary) -> DeviceEventRequest | None:
        """What a press or a turn is in Reeve, or `None` for a step of a press that means nothing by itself."""
        remotes = [device for device in self.devices if isinstance(device, devices.Buttons)]
        remote = next((device for device in remotes if control.id in device.indexes), None)
        gesture = devices.gesture(control, self.held)
        if remote is None or gesture is None:
            return None
        event_type, raw, details = gesture
        return {
            "sourceId": remote.source_id,
            "event": {
                "eventType": event_type,
                "payload": {"buttonIndex": remote.indexes[control.id], "raw": raw},
                "occurredAtUtc": datetime.now(UTC).isoformat(),
            },
            "rawPayload": details,
        }

    async def _report_pairing(self, lost: PairingLost | None) -> None:
        if self.is_pairing_lost is (lost is not None):
            return
        if lost is None:
            await self.host.issue_clear({"code": PAIRING_LOST})
        else:
            issue: IssueReport = {
                "code": PAIRING_LOST,
                "severity": "Error",
                "message": lost.message,
                "fixHint": "Pair the Hue Bridge again. You need to press its button.",
                "repairFlowId": PAIR_AGAIN,
            }
            await self.host.issue_raise(issue)
        self.is_pairing_lost = lost is not None

    async def use(self, access: Access) -> None:
        """Goes on with a pairing that was saved."""
        self.access = access
        if self.bridge is not None:
            self.bridge.is_open = False
        await self.update()

    @classmethod
    async def config_flow_start(cls, host: reeve.Host, request: Empty) -> ConfigFlowStep:
        address = flows.field(
            "host", "Address", description="The IP address or name of the Hue Bridge. Example: 192.0.2.20"
        )
        return flows.form(DEVICE, "Hue Bridge", [address])

    @classmethod
    async def config_flow_submit(cls, host: reeve.Host, request: ConfigFlowSubmitRequest) -> FlowSubmitResponse:
        before = request["priorStepAnswers"]
        if request["stepId"] == BUTTON:
            try:
                return flows.finish(await pair(before[DEVICE]["host"].strip(), request["flowId"][:6]))
            except reeve.PluginError as error:
                return flows.next_step(_button(error.message, allow_back=True))
        address, configured = request["answers"]["host"].strip(), before.get(CONFIGURED)
        try:
            await find(address)
            if configured and configured["certificate"] == await certificate_of(address):
                return flows.finish(configured | {"host": address})
        except reeve.PluginError as error:
            return flows.retry(error.message)
        return flows.next_step(_button(allow_back=True))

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
            paired = await pair(configuration["host"], request["flowId"][:6], configuration["bridgeId"])
        except reeve.PluginError as error:
            return flows.next_step(_button(error.message))
        await host.settings_config_save(
            {
                "instanceId": instance_id,
                "config": configuration | paired,
                "sensitiveFieldNames": ["applicationKey"],
            }
        )
        if instance is not None:
            await instance.use(Access.of(paired))
        return flows.finish()


def _button(text: str = PRESS_THE_BUTTON, *, allow_back: bool = False) -> ConfigFlowStep:
    return flows.polling(BUTTON, "Pair the Hue Bridge", BUTTON_SECONDS, description=text, allow_back=allow_back)


if __name__ == "__main__":
    reeve.run(Hue)
