import asyncio
from collections.abc import Mapping
from contextlib import ExitStack
from typing import Any, ClassVar, Self

import reeve
from androidtvremote2 import AndroidTVRemote, CannotConnect, ConnectionClosed, InvalidAuth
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

from connection import CLIENT_NAME, CodeGone, CodeWrong, Paired, Pairing, absence, in_memory, is_refusal
from devices import Tv, apps_of

DEVICE, CODE, SETTINGS, READY = "device", "code", "settings", "ready"
CONFIGURED = "__options_flow_prior__"
PAIR_AGAIN = "pair-again"
NOT_PAIRED = "NOT_PAIRED"
CONNECT_SECONDS = 5


class AndroidTvRemote(PollingPlugin):
    """One TV. It reports each change itself, and while it is away the plugin tries to connect again and again."""

    facts: ClassVar[NativePluginFacts] = {"repairFlowIds": [PAIR_AGAIN]}
    interval = 10
    remote: AndroidTVRemote
    tv: Tv
    is_refused: bool | None = None
    """Whether the TV has forgotten Reeve. It is unknown at first, so that the issue of an earlier run is taken back."""
    away: str | None = None
    """Why there is no connection. That is normal for a TV that leaves the network when it is off, and no trouble."""

    async def connect(self) -> None:
        configuration = self.configuration
        self.host_address: str = configuration["host"]
        self.tv = Tv(configuration["deviceId"], configuration["name"] or "Android TV", apps_of(configuration["apps"]))
        self.devices = [self.tv]
        self.connection = self.resources.enter_context(ExitStack[bool | None]())
        self._use(configuration["credentials"])

    def _use(self, credentials: str) -> None:
        """Goes on with this certificate and key."""
        self.connection.close()
        path = self.connection.enter_context(in_memory(credentials))
        shows_app = self.configuration["showApp"] is not False
        self.remote = AndroidTVRemote(CLIENT_NAME, path, path, self.host_address, enable_ime=shows_app)
        self.connection.callback(self.tv.disconnected)
        self.connection.callback(self.remote.disconnect)
        self.tv.use(self.remote)
        self.remote.add_is_on_updated_callback(self._pushed)
        self.remote.add_current_app_updated_callback(self._pushed)
        self.remote.add_volume_info_updated_callback(self._pushed)
        self.remote.add_is_available_updated_callback(self._lost)

    async def refresh(self) -> None:
        if self.tv.is_connected:
            return
        try:
            async with asyncio.timeout(CONNECT_SECONDS):
                await self.remote.async_connect()
        except (CannotConnect, ConnectionClosed, InvalidAuth, TimeoutError) as error:
            if is_refusal(error):
                self.away = None
                await self._refused(True)
            else:
                self.away = absence(self.host_address, error)
        else:
            self.away = None
            self.tv.is_connected = True
            self.remote.keep_reconnecting()
            await self._refused(False)

    def _pushed(self, _: object) -> None:
        if self.tv.is_connected:
            self.run_in_background(self.report())

    def _lost(self, _: bool) -> None:
        """Ends what the library does to connect again, which has no time limit. The next refresh does it."""
        self.remote.disconnect()
        self.tv.disconnected()
        self.away = f"The TV at {self.host_address} ended the connection."
        self.run_in_background(self.report())

    async def _refused(self, is_refused: bool) -> None:
        if is_refused == self.is_refused:
            return
        self.is_refused = is_refused
        if not is_refused:
            await self.host.issue_clear({"code": NOT_PAIRED})
            return
        issue: IssueReport = {
            "code": NOT_PAIRED,
            "severity": "Error",
            "message": self._refusal,
            "fixHint": "Pair the TV again. It shows a code for that.",
            "repairFlowId": PAIR_AGAIN,
        }
        await self.host.issue_raise(issue)

    @property
    def _refusal(self) -> str:
        return f"The TV at {self.host_address} does not know Reeve any more."

    async def use(self, credentials: str) -> None:
        """Goes on with a certificate and a key that were saved."""
        self._use(credentials)
        await self.update()

    async def health_get(self, host: reeve.Host, request: Empty, /) -> HealthReport:
        if self.is_refused:
            return {"status": "Degraded", "message": self._refusal}
        health = await super().health_get(host, request)
        if self.away is not None:
            health["message"] = f"{self.away} That is normal for a TV that leaves the network when it is off."
        return health

    @classmethod
    async def config_flow_start(cls, host: reeve.Host, request: Empty) -> ConfigFlowStep:
        return _device("Turn the TV on. It will show a code on its screen.")

    @classmethod
    async def config_flow_submit(cls, host: reeve.Host, request: ConfigFlowSubmitRequest) -> FlowSubmitResponse:
        before, answers, step = request["priorStepAnswers"], request["answers"], request["stepId"]
        address = (answers if step == DEVICE else before[DEVICE])["host"].strip()
        configured = before.get(CONFIGURED)
        if step == SETTINGS and configured is not None:
            try:
                apps_of(answers["apps"])
            except reeve.PluginError as error:
                return flows.retry(error.message)
            return flows.finish(configured | {"host": address} | answers)
        if configured is not None:
            return flows.next_step(_settings(configured))
        try:
            if step == DEVICE:
                return await _show_code(request["flowId"], address)
            paired = await _enter_code(request, address)
        except reeve.PluginError as error:
            return flows.next_step(_device(error.message, address))
        if not isinstance(paired, Paired):
            return paired
        return flows.finish(
            {
                "host": address,
                "credentials": paired.credentials,
                "deviceId": paired.device_id,
                "name": paired.name,
            }
        )

    @classmethod
    async def config_flow_ended(cls, host: reeve.Host, request: ConfigFlowEndedRequest) -> None:
        Pairing.end(request["flowId"])

    @classmethod
    async def repair_flow_start(
        cls, instance: Self | None, host: reeve.Host, request: RepairFlowStartRequest, /
    ) -> ConfigFlowStep:
        return _ready("Turn the TV on. It will show a code on its screen.")

    @classmethod
    async def repair_flow_submit(
        cls, instance: Self | None, host: reeve.Host, request: RepairFlowSubmitRequest, /
    ) -> FlowSubmitResponse:
        instance_id = request["pluginInstanceId"]
        configuration = (await host.settings_config_get({"instanceId": instance_id}))["config"]
        address, device_id = configuration["host"], configuration["deviceId"]
        try:
            if request["stepId"] == READY:
                return await _show_code(request["flowId"], address, device_id=device_id)
            paired = await _enter_code(request, address, device_id)
        except reeve.PluginError as error:
            return flows.next_step(_ready(error.message))
        if not isinstance(paired, Paired):
            return paired
        await host.settings_config_save(
            {
                "instanceId": instance_id,
                "config": configuration | {"credentials": paired.credentials},
                "sensitiveFieldNames": ["credentials"],
            }
        )
        if instance is not None:
            await instance.use(paired.credentials)
        return flows.finish()


async def _show_code(
    flow_id: str, address: str, text: str = "The TV shows a code.", device_id: str | None = None
) -> FlowSubmitResponse:
    await Pairing.begin(flow_id, address, device_id)
    code = flows.field("code", "Code", description="Six characters, 0 to 9 and A to F")
    return flows.next_step(flows.form(CODE, "Enter the code", [code], description=f"{text} Enter it right away."))


async def _enter_code(
    request: ConfigFlowSubmitRequest | RepairFlowSubmitRequest, address: str, device_id: str | None = None
) -> Paired | FlowSubmitResponse:
    """What the TV gave for the code, or the step that comes before that."""
    try:
        return await Pairing.finish(request["flowId"], request["answers"]["code"].strip())
    except CodeWrong as error:
        return flows.retry(error.message)
    except CodeGone as error:
        return await _show_code(request["flowId"], address, f"{error.message} Now it shows a new one.", device_id)


def _device(text: str, address: str | None = None) -> ConfigFlowStep:
    host = flows.field(
        "host", "Address", default=address, description="The IP address or name of the TV. Example: 192.0.2.20"
    )
    return flows.form(DEVICE, "Android TV", [host], description=text)


def _settings(configured: Mapping[str, Any]) -> ConfigFlowStep:
    fields = [
        flows.field(
            "apps",
            "Apps",
            "LargeText",
            required=False,
            default=configured.get("apps"),
            description="A name and the id of an app or a link in each line. Example: Netflix = com.netflix.ninja",
        ),
        flows.field(
            "showApp",
            "Show the current app",
            "Boolean",
            required=False,
            default="false" if str(configured.get("showApp")).lower() == "false" else "true",
            description="Turn it off when the TV tells you to use the keyboard on your phone.",
        ),
    ]
    return flows.form(SETTINGS, "Settings", fields)


def _ready(text: str) -> ConfigFlowStep:
    return flows.info(READY, "Pair the TV again", text)


if __name__ == "__main__":
    reeve.run(AndroidTvRemote)
