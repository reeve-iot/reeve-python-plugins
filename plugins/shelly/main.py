import asyncio
import logging
from datetime import UTC, datetime
from typing import Any, ClassVar, Self

import aiohttp
import reeve
from aioshelly.exceptions import ShellyError
from aioshelly.rpc_device import RpcDevice, RpcUpdateType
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

import connection
import devices
from connection import LoginRefused

DEVICE, PASSWORD = "device", "password"
CONFIGURED = "__options_flow_prior__"
SIGN_IN = "sign-in"
LOGIN_REFUSED = "LOGIN_REFUSED"
COVER_SECONDS = 1

_log = logging.getLogger(__name__)


class Shelly(PollingPlugin):
    """One device. It reports each change itself, and a refresh does something only when the connection was lost."""

    facts: ClassVar[NativePluginFacts] = {"repairFlowIds": [SIGN_IN]}
    interval = 15
    session: aiohttp.ClientSession
    device: RpcDevice | None = None
    refused: LoginRefused | None = None
    is_started = False
    is_changed = False

    async def start(self) -> None:
        await super().start()
        self.is_started = True

    async def connect(self) -> None:
        self.address: str = self.configuration["host"].strip()
        self.password: str | None = self.configuration["password"]
        self._held: set[int] = set()
        self._follower: asyncio.Task[None] | None = None
        self.session = await self.resources.enter_async_context(aiohttp.ClientSession())
        self.resources.push_async_callback(self._disconnect)

    async def refresh(self) -> None:
        """A refused password does not fail the start, as Reeve would start again and again and try it each time."""
        if self.refused is None and (self.device is None or not self.device.connected or self.is_changed):
            await self._disconnect()
            self.is_changed = False
            try:
                self.device = await connection.connect(self.session, self.address, self.password, self._heard)
            except LoginRefused as refused:
                self.refused = refused
                await self._report_refusal(refused)
            else:
                await self.host.issue_clear({"code": LOGIN_REFUSED})
        if self.refused is not None:
            if self.is_started:
                raise self.refused
            self.trouble = self.refused.message
        self._read()

    def _read(self) -> None:
        if self.device is None:
            return
        self.devices = devices.of(self.device)
        if self._moving() and (self._follower is None or self._follower.done()):
            self._follower = self.run_in_background(self._follow())

    async def _disconnect(self) -> None:
        if self.device is not None:
            await self.device.shutdown()
            self.device = None

    def _heard(self, device: RpcDevice, update: RpcUpdateType) -> None:
        match update:
            case RpcUpdateType.STATUS:
                self._read()
                self.run_in_background(self.report())
            case RpcUpdateType.EVENT:
                for event in (device.event or {}).get("events", []):
                    self._happened(event)
            case RpcUpdateType.DISCONNECTED:
                self.run_in_background(self.update())
            case _:
                pass

    def _happened(self, event: dict[str, Any]) -> None:
        name, component = event.get("event"), event.get("component") or ""
        if name in ("config_changed", "component_added", "component_removed"):
            self.is_changed = True
            self.run_in_background(self.update())
        elif component.startswith("input:"):
            self._pressed(event["id"], name)

    def _pressed(self, index: int, name: str | None) -> None:
        """An input tells when it goes down and up and what press it was. Up is an event only after a long press."""
        event_type = devices.PRESSES.get(name or "")
        if name == "btn_up" and index in self._held:
            event_type = devices.RELEASE
            self._held.discard(index)
        elif event_type == devices.HOLD:
            self._held.add(index)
        buttons = next((device for device in self.devices if isinstance(device, devices.Buttons)), None)
        if event_type is None or buttons is None or index not in buttons.labels:
            return
        self.run_in_background(
            self.host.device_event(
                {
                    "sourceId": buttons.source_id,
                    "event": {
                        "eventType": event_type,
                        "payload": {"buttonIndex": index},
                        "occurredAtUtc": datetime.now(UTC).isoformat(),
                    },
                }
            )
        )

    def _moving(self) -> list[int]:
        covers = [device for device in self.devices if isinstance(device, devices.Cover)]
        return [cover.id for cover in covers if cover.is_moving and cover.has_position]

    async def _follow(self) -> None:
        """Asks for the position while a cover moves, because the device tells it only at the end."""
        try:
            while (moving := self._moving()) and self.device is not None and self.device.connected:
                await asyncio.sleep(COVER_SECONDS)
                for cover in moving:
                    await self.device.update_cover_status(cover)
                self.devices = devices.of(self.device)
                await self.report()
        except ShellyError as error:
            _log.debug("The position of a cover at %s is not known: %s", self.address, type(error).__name__)

    async def _report_refusal(self, refused: LoginRefused) -> None:
        issue: IssueReport = {
            "code": LOGIN_REFUSED,
            "severity": "Error",
            "message": refused.message,
            "fixHint": "Enter the password of the device. The plugin does not try again until then.",
            "repairFlowId": SIGN_IN,
        }
        await self.host.issue_raise(issue)

    async def use(self, password: str) -> None:
        """Goes on with a password that was saved."""
        self.password, self.refused = password, None
        await self.update()

    @classmethod
    async def config_flow_start(cls, host: reeve.Host, request: Empty) -> ConfigFlowStep:
        address = flows.field(
            "host", "Address", description="The IP address or name of the device. Example: 192.0.2.20"
        )
        return flows.form(DEVICE, "Shelly device", [address])

    @classmethod
    async def config_flow_submit(cls, host: reeve.Host, request: ConfigFlowSubmitRequest) -> FlowSubmitResponse:
        answers, before = request["answers"], request["priorStepAnswers"]
        saved = before.get(CONFIGURED, {}).get("password")
        is_password = request["stepId"] == PASSWORD
        address: str = (before[DEVICE] if is_password else answers)["host"].strip()
        password: str | None = answers["password"] if is_password else None
        if is_password and not password:
            if not saved:
                return flows.retry("Enter the password of the device.")
            return flows.finish({"host": address, "password": saved})
        try:
            async with aiohttp.ClientSession() as session:
                if not is_password and (await connection.find(session, address))["auth_en"]:
                    return flows.next_step(_password_form(may_be_empty=bool(saved), allow_back=True))
                device = await connection.connect(session, address, password)
                await device.shutdown()
        except reeve.PluginError as error:
            return flows.retry(error.message)
        if not devices.of(device):
            return flows.retry(f"{device.name} has nothing that this plugin can control or read.")
        return flows.finish({"host": address} | ({"password": password} if password else {}))

    @classmethod
    async def repair_flow_start(
        cls, instance: Self | None, host: reeve.Host, request: RepairFlowStartRequest, /
    ) -> ConfigFlowStep:
        return _password_form()

    @classmethod
    async def repair_flow_submit(
        cls, instance: Self | None, host: reeve.Host, request: RepairFlowSubmitRequest, /
    ) -> FlowSubmitResponse:
        instance_id, password = request["pluginInstanceId"], request["answers"]["password"]
        saved = (await host.settings_config_get({"instanceId": instance_id}))["config"]
        try:
            async with aiohttp.ClientSession() as session:
                await (await connection.connect(session, saved["host"].strip(), password)).shutdown()
        except reeve.PluginError as error:
            return flows.retry(error.message)
        await host.settings_config_save(
            {
                "instanceId": instance_id,
                "config": saved | {"password": password},
                "sensitiveFieldNames": ["password"],
            }
        )
        if instance is not None:
            await instance.use(password)
        return flows.finish()


def _password_form(*, may_be_empty: bool = False, allow_back: bool = False) -> ConfigFlowStep:
    description = "The one that protects the page of the device in your browser."
    if may_be_empty:
        description += " Leave it empty to keep the saved one."
    field = flows.field("password", "Password", "Password", required=not may_be_empty, description=description)
    return flows.form(PASSWORD, "This device is protected", [field], allow_back=allow_back)


if __name__ == "__main__":
    reeve.run(Shelly)
