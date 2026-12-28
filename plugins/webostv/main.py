import asyncio
import logging
from ipaddress import AddressValueError, IPv4Address
from typing import Any, ClassVar, Self

import reeve
from aiowebostv import WebOsTvConnectionError, WebOsTvError, WebOsTvPairError, WebOsTvState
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

from connection import CertificateChanged, Client, Pairings, Unencrypted, absence, exposure, is_fingerprint, is_stranger
from devices import Tv

DEVICE, SCREEN, READY, CHOICE = "device", "screen", "ready", "choice"
DOUBT, NEW_SCREEN = "doubt", "new-screen"
"""The steps of a repair that trusts another certificate."""
LATER, ALLOW, REFUSE = "later", "allow", "refuse"
CONFIGURED = "__options_flow_prior__"
PAIR_AGAIN = "pair-again"
KEY_REFUSED = "KEY_REFUSED"
SCREEN_SECONDS = 1
WHOLE_NETWORK = "255.255.255.255"
LET_IN_SECONDS = 20
"""How long a refresh waits for a TV that answers. The connection goes on without it when somebody has to accept."""

INSTRUCTIONS = "Turn the TV on and take its remote control. When it asks on its screen, accept."

_log = logging.getLogger(__name__)


class WebOsTv(PollingPlugin):
    """One TV. It reports each change itself, and while it is off the plugin tries to connect again and again."""

    facts: ClassVar[NativePluginFacts] = {"repairFlowIds": [PAIR_AGAIN]}
    pairings: ClassVar[Pairings] = Pairings()
    interval = 10
    command_errors = WebOsTvError
    client: Client
    tv: Tv
    key: str | None
    is_refused = False
    is_stranger = False
    """Whether the device that answered last has another certificate than the TV."""
    obstacle: str | None = None
    """Why the TV does not let the plugin in, although it is on."""
    away: str | None = None
    """Why there is no connection. That is the normal state of a TV most of the day and no trouble."""
    is_unreadable = False
    """Whether the saved certificate is no fingerprint."""
    is_unsaved: bool = False
    """Whether the certificate could not be saved, which is logged once."""
    issue: str | None = ""
    """The problem that was reported last. It is empty at first, so that one of an earlier run is taken back."""

    async def connect(self) -> None:
        configuration = self.configuration
        self.host_address: str = configuration["host"]
        self.key = configuration["clientKey"]
        self.saved_certificate = configuration.get("certificate") or None
        self.allows_unencrypted: bool | None = configuration.get("allowUnencrypted")
        self.client = Client(
            self.host_address,
            self.key,
            certificate=self.saved_certificate,
            needs_encryption=self.allows_unencrypted is False,
        )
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
        if self.client.certificate is None and not self.client.is_connected():
            await self._read_certificate()
        if self.client.certificate is not None and not is_fingerprint(self.client.certificate):
            self.is_unreadable = True
            self.obstacle = (
                f"The saved fingerprint of the certificate of the TV at {self.host_address} cannot be read, "
                "so the TV gets no key."
            )
            self.tv.is_let_in = False
            await self._report_issue(self.obstacle)
            return
        try:
            async with asyncio.timeout(LET_IN_SECONDS):
                await self.client.connect()
        except WebOsTvConnectionError as error:
            if is_stranger(error):
                self.is_stranger = True
                obstacle = (
                    f"The device at {self.host_address} has another certificate than the TV that was paired, "
                    "so it gets no key."
                )
                await self._report_issue(obstacle)
            else:
                away = absence(self.host_address, error)
        except TimeoutError:
            if self.is_stranger and self.client.seen == self.client.certificate:
                self.is_stranger = False
                await self._report_issue(None)
            obstacle = (
                f"The TV at {self.host_address} does not let Reeve in yet. Accept it when the TV asks on its screen."
            )
        except Unencrypted:
            obstacle = exposure(self.host_address)
        except WebOsTvPairError:
            self.is_refused, self.is_stranger = True, False
            obstacle = f"The TV at {self.host_address} does not accept the key of Reeve any more."
            await self._report_issue(obstacle)
        else:
            self.is_stranger = False
            await self._remember_certificate()
            is_new = self.unsaved_key is not None
            await self._report_issue(f"The TV at {self.host_address} gave Reeve a new key." if is_new else None)
        self.obstacle, self.away = obstacle, away
        self.tv.is_let_in = obstacle is None

    async def _read_certificate(self) -> None:
        """Another replica can have remembered the certificate since this instance got its configuration."""
        try:
            stored = (await self._configuration())[1].get("certificate")
        except reeve.HostError as error:
            _log.debug("The configuration could not be read: %s", error.message)
        else:
            self.client.certificate = self.saved_certificate = stored or None

    async def _configuration(self) -> tuple[str, dict[str, str]]:
        instance_id = (await self.host.host_info()).get("instanceId")
        assert instance_id is not None
        return instance_id, (await self.host.settings_config_get({"instanceId": instance_id}))["config"]

    async def _remember_certificate(self) -> None:
        """Keeps that of a TV which had none before, or which was paired by a version that did not look at it.

        Another replica can do the same at that time. So the one that was stored counts, which is read once more after
        it was saved.
        """
        self.client.certificate = self.client.certificate or self.client.seen
        if self.client.certificate is None or self.client.certificate == self.saved_certificate:
            return
        try:
            instance_id, configuration = await self._configuration()
            if stored := configuration.get("certificate"):
                self.saved_certificate = stored
            else:
                await _save(self.host, instance_id, configuration | {"certificate": self.client.certificate})
        except reeve.HostError as error:
            if not self.is_unsaved:
                _log.warning("The certificate of the TV could not be saved: %s", error.message)
            self.is_unsaved = True
        if self.saved_certificate not in (None, self.client.certificate):
            self.client.certificate = self.saved_certificate
            await self.client.disconnect()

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
            if self.is_stranger:
                hint = (
                    "A reset or an update can give the TV a new certificate. Then pair it again. Otherwise look which "
                    "device has the address."
                )
            elif self.is_refused or self.is_unreadable:
                hint = "Pair the TV again. You need its remote control."
            else:
                hint = "Start the repair to save it. Otherwise the TV asks again after the next start."
            issue: IssueReport = {
                "code": KEY_REFUSED,
                "severity": "Error" if self.is_refused or self.is_stranger or self.is_unreadable else "Warning",
                "message": text,
                "fixHint": hint,
                "repairFlowId": PAIR_AGAIN,
            }
            await self.host.issue_raise(issue)
        self.issue = text

    async def use(self, key: str, certificate: str | None) -> None:
        """Goes on with a key and a certificate that were saved."""
        if (key, certificate) != (self.client.client_key, self.client.certificate):
            await self.client.disconnect()
            self.client.client_key = key
            self.client.certificate = self.saved_certificate = certificate
        self.key = key
        self.is_refused = self.is_stranger = self.is_unreadable = False
        await self.update()

    async def health_get(self, host: reeve.Host, request: Empty, /) -> HealthReport:
        if self.obstacle is not None:
            return {"status": "Degraded", "message": self.obstacle}
        if self.is_stranger and self.issue:
            return {"status": "Degraded", "message": f"{self.issue} {self.away or ''}".strip()}
        if self.allows_unencrypted is None and self.client.is_connected() and self.client.seen is None:
            return {"status": "Degraded", "message": f"{exposure(self.host_address)} It is used without encryption."}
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
        answers = before[DEVICE] if request["stepId"] in (SCREEN, CHOICE) else request["answers"]
        entered = {name: text for name in ("host", "wakeAddress") if (text := (answers.get(name) or "").strip())}
        choice: dict[str, Any] = {"allowUnencrypted": answers.get("allowUnencrypted") is True}
        if request["stepId"] == SCREEN:
            try:
                paired = cls.pairings.result(
                    request["flowId"], entered["host"], needs_encryption=not choice["allowUnencrypted"]
                )
            except reeve.PluginError as error:
                return flows.next_step(_device(error.message, **entered, **choice))
            return flows.poll(SCREEN, SCREEN_SECONDS) if paired is None else flows.finish(entered | choice | paired)
        await cls.pairings.stop(request["flowId"])
        try:
            IPv4Address(entered.get("wakeAddress", WHOLE_NETWORK))
        except AddressValueError:
            return flows.retry("The address for switching on has to be an IPv4 address.")
        if (configured := before.get(CONFIGURED)) is not None:
            if request["stepId"] == CHOICE:
                decided = request["answers"]["choice"]
                choice = {} if decided == LATER else {"allowUnencrypted": decided == ALLOW}
            elif not (choice["allowUnencrypted"] or configured.get("certificate") or _is_refused(configured)):
                return flows.next_step(_choice())
            return flows.finish(configured | entered | choice)
        return flows.next_step(_screen(allow_back=True))

    @classmethod
    async def config_flow_ended(cls, host: reeve.Host, request: ConfigFlowEndedRequest, /) -> None:
        await cls.pairings.stop(request["flowId"])

    @classmethod
    async def repair_flow_start(
        cls, instance: Self | None, host: reeve.Host, request: RepairFlowStartRequest, /
    ) -> ConfigFlowStep:
        if instance is not None and instance.is_stranger:
            return _doubt(instance.host_address)
        return _ready(INSTRUCTIONS)

    @classmethod
    async def repair_flow_submit(
        cls, instance: Self | None, host: reeve.Host, request: RepairFlowSubmitRequest, /
    ) -> FlowSubmitResponse:
        instance_id = request["pluginInstanceId"]
        configuration = (await host.settings_config_get({"instanceId": instance_id}))["config"]
        is_new = request["stepId"] in (DOUBT, NEW_SCREEN)
        key = None if instance is None or instance.is_stranger or is_new else instance.unsaved_key
        known = None if instance is None else instance.client.certificate or instance.client.seen
        known = known or configuration.get("certificate") or ""
        certificate = configuration.get("certificate") or known
        is_allowed = configuration.get("allowUnencrypted", "").lower() == "true"
        if key is None:
            screen = NEW_SCREEN if is_new else SCREEN
            if request["stepId"] in (READY, DOUBT):
                return flows.next_step(_screen(screen))
            try:
                paired = cls.pairings.result(
                    request["flowId"],
                    configuration["host"],
                    needs_encryption=bool(certificate) or not is_allowed,
                    certificate=known if is_fingerprint(known) and not is_new else None,
                )
            except CertificateChanged:
                return flows.next_step(_doubt(configuration["host"]))
            except reeve.PluginError as error:
                return flows.next_step(_ready(error.message))
            if paired is None:
                return flows.poll(screen, SCREEN_SECONDS)
            key, certificate = paired["clientKey"], paired["certificate"]
        await _save(host, instance_id, configuration | {"clientKey": key, "certificate": certificate})
        if instance is not None:
            await instance.use(key, certificate or None)
        return flows.finish()


def _doubt(host: str) -> ConfigFlowStep:
    """What to think of before another certificate is trusted."""
    text = (
        f"The device at {host} has another certificate than the TV had. Go on only when the TV was reset or updated, "
        f"and accept only when this TV itself asks: Reeve trusts the certificate from then on. {INSTRUCTIONS}"
    )
    return flows.info(DOUBT, "Trust another certificate?", text)


async def _save(host: reeve.Host, instance_id: str, configuration: dict[str, str]) -> None:
    await host.settings_config_save(
        {"instanceId": instance_id, "config": configuration, "sensitiveFieldNames": ["clientKey"]}
    )


def _device(
    text: str, *, host: str | None = None, wakeAddress: str | None = None, allowUnencrypted: bool = False
) -> ConfigFlowStep:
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
    unencrypted = flows.field(
        "allowUnencrypted",
        "Allow a TV without encryption",
        "Boolean",
        required=False,
        default="true" if allowUnencrypted else "false",
        description="Only for a TV with an old version of webOS. Others in the network could read the key that "
        "controls it.",
    )
    return flows.form(DEVICE, "LG webOS TV", [address, wake_address, unencrypted], description=text)


def _is_refused(configured: dict[str, Any]) -> bool:
    return str(configured.get("allowUnencrypted")).lower() == "false"


def _choice() -> ConfigFlowStep:
    text = (
        "Reeve does not know yet whether this TV offers encryption. Decide what it does when there is none. A TV with "
        "an old version of webOS has none. The health of the instance says so when the TV is used without encryption."
    )
    options = {
        LATER: "Go on as today and decide later",
        ALLOW: "Use the TV without encryption when it has none",
        REFUSE: "Do not use the TV without encryption",
    }
    field = flows.field("choice", "A TV without encryption", "Select", default=LATER, options=options)
    return flows.form(CHOICE, "A TV without encryption", [field], description=text, allow_back=True)


def _screen(step: str = SCREEN, *, allow_back: bool = False) -> ConfigFlowStep:
    text = "The TV asks on its screen whether it may be controlled. Accept with its remote control."
    return flows.polling(step, "Accept on the TV", SCREEN_SECONDS, description=text, allow_back=allow_back)


def _ready(text: str) -> ConfigFlowStep:
    return flows.info(READY, "Pair the TV again", text)


if __name__ == "__main__":
    reeve.run(WebOsTv)
