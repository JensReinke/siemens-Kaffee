"""Tests für installieren.py.

Die Tests starten ein echtes Home Assistant samt HTTP-Server, bilden eine
Kaffeemaschine aus der Home-Connect-Integration nach und lassen das Skript
dagegen laufen – mit Token und mit Benutzername/Passwort.
"""

import argparse
import asyncio
import base64
import copy
import json
import os
import re
import sys
import xml.etree.ElementTree as ET
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
import yaml
from aiohttp.test_utils import TestClient
from freezegun.api import FrozenDateTimeFactory
from homeassistant.auth import auth_provider_from_config
from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.components.button import ButtonEntity
from homeassistant.components import notify, persistent_notification
from homeassistant.components.number import NumberEntity
from homeassistant.components.recorder import Recorder
from homeassistant.components.select import SelectEntity
from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry, ConfigFlow
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers import template
from homeassistant.setup import async_setup_component
from homeassistant.util import slugify
from homeassistant.util.async_ import get_scheduled_timer_handles
from pytest_homeassistant_custom_component.components.recorder.common import async_wait_recording_done
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    MockModule,
    MockPlatform,
    MockUser,
    async_fire_time_changed,
    mock_config_flow,
    mock_integration,
    mock_platform,
)
from pytest_homeassistant_custom_component.typing import ClientSessionGenerator, WebSocketGenerator

import installieren

REPO = Path(__file__).resolve().parents[1]
AUTOMATION_OHNE_BLUEPRINT = REPO / "beispiele" / "automation_ohne_blueprint.yaml"
LICHT_FOLGT_KAFFEEMASCHINE = REPO / "beispiele" / "licht_folgt_kaffeemaschine.yaml"
LICHT_WENN_DUNKEL = REPO / "beispiele" / "licht_folgt_kaffeemaschine_wenn_dunkel.yaml"

HOME_CONNECT = "home_connect"
ALARMANLAGE = "alarm_control_panel.alarmanlage"
KAFFEEMASCHINE = "switch.kaffeevollautomat_einschalter"
GESCHIRRSPUELER = "switch.geschirrspuler_einschalter"
HELLIGKEIT = "sensor.kueche_helligkeit"  # der Lux-Wert des Bewegungsmelders in der Küche
KUECHE_SENSOR = "sensor.bewegungsmelder_kuche_beleuchtungsstarke"  # wie Homematic(IP) Local ihn anlegt
BERLIN = ZoneInfo("Europe/Berlin")


def um(uhrzeit: str, tag: str = "2026-10-05") -> datetime:
    """Gibt eine Uhrzeit in deutscher Ortszeit zurück (Standard: ein Montag)."""
    return datetime.fromisoformat(f"{tag} {uhrzeit}").replace(tzinfo=BERLIN)


class Systemvariable(BinarySensorEntity):
    """Stellvertretend für eine Systemvariable der CCU, wie Homematic(IP) Local sie anlegt."""

    _attr_should_poll = False

    def __init__(self, name: str, an: bool) -> None:
        self._attr_name = f"RaspberryMatic {name}"
        self._attr_unique_id = f"sysvar-{name}"
        self._attr_is_on = an


class HomeConnectSchalter(SwitchEntity):
    """Ein Schalter, wie ihn die Home-Connect-Integration anlegt."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, geraet: str, modell: str, name: str) -> None:
        self._attr_name = name
        self._attr_unique_id = f"{geraet}-{name}"
        self._attr_is_on = False
        self._attr_device_info = DeviceInfo(
            identifiers={(HOME_CONNECT, geraet)},
            name=geraet,
            manufacturer="SIEMENS",
            model=modell,
        )

    async def async_turn_on(self, **kwargs: Any) -> None:
        self._attr_is_on = True
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        self._attr_is_on = False
        self.async_write_ha_state()


Geraete = dict[str, tuple[str, list[str]]]
HomeConnectEinrichten = Callable[..., Awaitable[MockConfigEntry]]


@pytest.fixture
def home_connect(hass: HomeAssistant) -> Iterator[HomeConnectEinrichten]:
    """Eine Funktion, die Home Connect mit Geräten nachspielt (siehe home_connect_einrichten)."""

    class HomeConnectFlow(ConfigFlow):
        """Nur damit Home Assistant den Konfigurationseintrag lädt – und eine erneute Anmeldung verlangen kann."""

        async def async_step_reauth(self, entry_data: Any) -> Any:
            return await self.async_step_reauth_confirm()

        async def async_step_reauth_confirm(self, user_input: Any = None) -> Any:
            return self.async_show_form(step_id="reauth_confirm")

    with mock_config_flow(HOME_CONNECT, HomeConnectFlow):
        yield partial(home_connect_einrichten, hass)


async def home_connect_einrichten(
    hass: HomeAssistant,
    geraete: Geraete,
    variablen: dict[str, bool] | None = None,
    deaktiviert: set[str] = frozenset(),
    deaktivierte_schalter: set[tuple[str, str]] = frozenset(),
    konrad: "Konrad | None" = None,
    stoerung: dict[str, Any] | None = None,
) -> MockConfigEntry:
    """Spielt Home Connect nach: Gerätename → (Modell, weitere Entitäten des Geräts).

    Jedes Gerät bekommt wie in echt die Schalter „Einschalter“ und
    „Kindersicherung“; die weiteren Entitäten (z. B. ein Kaffeezähler) stehen
    nur im Entitätsregister. ``variablen`` (Name → an?) legt stellvertretend für
    CCU-Systemvariablen Binärsensoren an, die in ``deaktiviert`` von Anfang an
    deaktiviert sind; ``deaktivierte_schalter`` (Gerät, Schaltername) sind
    Schalter, die von Anfang an deaktiviert sind. ``konrad`` ersetzt die Schalter des
    Kaffeevollautomaten durch die vollständige Nachbildung der Kaffeemaschine (siehe
    ``Konrad``) samt der Dienste home_connect.*. Steht in ``stoerung`` ein „fehler“, scheitert das (Neu-)Laden
    der Integration daran – wie bei Jens am 2.12. („Fehler beim Einrichten“); in „versuche“ zählt es die Ladeversuche
    mit. Gibt den Konfigurationseintrag zurück.
    """
    plattformen = ["switch", "binary_sensor"] + (["select", "number", "sensor", "button"] if konrad else [])

    def konrad_plattform(name: str) -> list[Entity]:
        # Bei jedem (Neu-)Laden frische Entitäten – Home Assistant lässt kein zweites Hinzufügen zu.
        return konrad_entitaeten(konrad)[name] if konrad else []

    async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
        if stoerung is not None:
            stoerung["versuche"] = stoerung.get("versuche", 0) + 1
            if stoerung.get("fehler"):
                raise stoerung["fehler"]
        if konrad:
            konrad_dienste(hass, konrad)
        await hass.config_entries.async_forward_entry_setups(entry, plattformen)
        return True

    async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
        return await hass.config_entries.async_unload_platforms(entry, plattformen)

    async def async_setup_switch(
        hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
    ) -> None:
        async_add_entities(
            [
                HomeConnectSchalter(geraet, modell, name)
                for geraet, (modell, _) in geraete.items()
                if not (konrad and geraet == "Kaffeevollautomat")
                for name in ("Einschalter", "Kindersicherung")
            ]
            + konrad_plattform("switch")
        )

    async def async_setup_binary_sensor(
        hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
    ) -> None:
        async_add_entities(
            [Systemvariable(name, an) for name, an in (variablen or {}).items()] + konrad_plattform("binary_sensor")
        )

    def weitere_plattform(name: str) -> Callable[..., Awaitable[None]]:
        async def async_setup(
            hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
        ) -> None:
            async_add_entities(konrad_plattform(name))

        return async_setup

    mock_integration(
        hass,
        MockModule(
            HOME_CONNECT,
            async_setup_entry=async_setup_entry,
            async_unload_entry=async_unload_entry,
        ),
    )
    mock_platform(hass, f"{HOME_CONNECT}.config_flow", None)
    mock_platform(hass, f"{HOME_CONNECT}.switch", MockPlatform(async_setup_entry=async_setup_switch))
    mock_platform(
        hass,
        f"{HOME_CONNECT}.binary_sensor",
        MockPlatform(async_setup_entry=async_setup_binary_sensor),
    )
    for name in ("select", "number", "sensor", "button"):
        mock_platform(hass, f"{HOME_CONNECT}.{name}", MockPlatform(async_setup_entry=weitere_plattform(name)))
    eintrag = MockConfigEntry(domain=HOME_CONNECT, title="Home Connect")
    eintrag.add_to_hass(hass)
    # Schon vor dem Laden im Register als deaktiviert eingetragen – so bekommt
    # die Entität keinen Zustand, genau wie eine frisch importierte Systemvariable.
    for name in deaktiviert:
        er.async_get(hass).async_get_or_create(
            "binary_sensor",
            HOME_CONNECT,
            f"sysvar-{name}",
            config_entry=eintrag,
            suggested_object_id=slugify(f"raspberrymatic {name}"),
            disabled_by=er.RegistryEntryDisabler.INTEGRATION,
        )
    for geraet, name in deaktivierte_schalter:
        # Wie in echt hängt der (vom Benutzer deaktivierte) Schalter schon am Gerät.
        geraete_eintrag = dr.async_get(hass).async_get_or_create(
            config_entry_id=eintrag.entry_id,
            identifiers={(HOME_CONNECT, geraet)},
            name=geraet,
            manufacturer="SIEMENS",
            model=geraete[geraet][0],
        )
        er.async_get(hass).async_get_or_create(
            "switch",
            HOME_CONNECT,
            f"{geraet}-{name}",
            config_entry=eintrag,
            device_id=geraete_eintrag.id,
            suggested_object_id=slugify(f"{geraet} {name}"),
            disabled_by=er.RegistryEntryDisabler.USER,
        )
    assert await hass.config_entries.async_setup(eintrag.entry_id)
    await hass.async_block_till_done()

    for geraet, (_, entitaeten) in geraete.items():
        geraete_eintrag = dr.async_get(hass).async_get_device_by_identifier(
            (HOME_CONNECT, geraet), eintrag.entry_id
        )
        assert geraete_eintrag is not None
        for entity_id in entitaeten:
            domain, objekt_id = entity_id.split(".")
            er.async_get(hass).async_get_or_create(
                domain,
                HOME_CONNECT,
                f"{geraet}-{objekt_id}",
                config_entry=eintrag,
                device_id=geraete_eintrag.id,
                suggested_object_id=objekt_id,
            )
    return eintrag


KAFFEEVOLLAUTOMAT = {"Kaffeevollautomat": ("TQ903D03", ["sensor.kaffeevollautomat_coffee_counter"])}
GESCHIRRSPUELER_GERAET = {"Geschirrspüler": ("SN65ZX49CE", ["sensor.geschirrspuler_remaining_program_time"])}


@pytest.fixture(autouse=True)
async def deutsche_zeitzone(hass: HomeAssistant) -> None:
    """Lässt Home Assistant in deutscher Zeit laufen."""
    await hass.config.async_set_time_zone("Europe/Berlin")


@pytest.fixture
def mock_recorder_before_hass(async_test_recorder: Any) -> None:
    """Bereitet den Recorder vor, bevor Home Assistant startet – so verlangt es pytest-homeassistant-custom-component.
    Eingeschaltet wird er nur in den Tests, die „verlauf“ (recorder_mock) anfordern."""


@pytest.fixture
async def home_assistant(hass: HomeAssistant, tmp_path: Path, hass_storage: dict[str, Any]) -> HomeAssistant:
    """Ein fertig eingerichtetes Home Assistant mit REST-API, Automations- und Skript-Editor, Helfern und Dashboards."""
    hass.config.config_dir = str(tmp_path)
    # Die Ersteinrichtung ist abgeschlossen – sonst lehnt die Anmeldung mit Passwort ab, sobald Dashboards geladen sind.
    hass_storage["onboarding"] = {
        "version": 4,
        "minor_version": 1,
        "key": "onboarding",
        "data": {"done": ["user", "core_config", "analytics", "integration"]},
    }
    (tmp_path / "configuration.yaml").write_text("automation: !include automations.yaml\nscript: !include scripts.yaml\n")
    (tmp_path / "automations.yaml").write_text("[]\n")
    (tmp_path / "scripts.yaml").write_text("{}\n")
    for komponente, config in (
        ("homeassistant", {}),  # u. a. die Dienste homeassistant.turn_on/turn_off
        ("auth", {}),
        ("api", {}),
        ("websocket_api", {}),
        ("config", {}),
        ("automation", {"automation": []}),
        ("script", {"script": {}}),
        ("input_select", {}),
        ("input_number", {}),
        ("input_boolean", {}),
        ("input_text", {}),
        ("lovelace", {}),
        ("persistent_notification", {}),
    ):
        assert await async_setup_component(hass, komponente, config)
    await hass.async_block_till_done()
    hass.states.async_set(ALARMANLAGE, "armed_night", {"friendly_name": "Alarmanlage"})
    return hass


@pytest.fixture
async def kaffeemaschine(home_assistant: HomeAssistant, home_connect: HomeConnectEinrichten) -> None:
    """Eine Kaffeemaschine und ein Geschirrspüler aus Home Connect."""
    await home_connect({**KAFFEEVOLLAUTOMAT, **GESCHIRRSPUELER_GERAET})
    assert home_assistant.states.get(KAFFEEMASCHINE).state == "off"
    assert home_assistant.states.get(GESCHIRRSPUELER).state == "off"


@pytest.fixture
async def client(home_assistant: HomeAssistant, hass_client: ClientSessionGenerator) -> TestClient:
    """Ein HTTP-Server für dieses Home Assistant (die Anfragen tragen einen Token)."""
    return await hass_client()


@pytest.fixture
async def benutzerkonto(home_assistant: HomeAssistant, hass_admin_user: MockUser) -> MockUser:
    """Anmeldung mit Benutzername und Passwort („jens“ / „kaffee-123“) für einen Administrator."""
    anbieter = await auth_provider_from_config(
        home_assistant, home_assistant.auth._store, {"type": "homeassistant"}
    )
    assert anbieter is not None
    await anbieter.async_initialize()
    anbieter.data.add_auth("jens", "kaffee-123")
    await anbieter.data.async_save()
    home_assistant.auth._providers[(anbieter.type, anbieter.id)] = anbieter
    zugangsdaten = await anbieter.async_get_or_create_credentials({"username": "jens"})
    await home_assistant.auth.async_link_user(hass_admin_user, zugangsdaten)
    return hass_admin_user


async def skript(
    hass: HomeAssistant,
    client: TestClient,
    capsys: pytest.CaptureFixture[str],
    *argv: str,
    umgebung: dict[str, str] | None = None,
) -> tuple[int, str, str]:
    """Führt installieren.py gegen den Testserver aus: (Rückgabewert, Ausgabe, Fehlerausgabe)."""
    url = str(client.make_url("")).rstrip("/")
    env = {name: wert for name, wert in os.environ.items() if not name.startswith("HA_")}
    env.update(umgebung or {})
    with patch.dict(os.environ, env, clear=True):
        code = await hass.async_add_executor_job(installieren.main, ["--url", url, *argv])
    await hass.async_block_till_done()
    ausgabe = capsys.readouterr()
    return code, ausgabe.out, ausgabe.err


def gespeicherte_automationen(hass: HomeAssistant) -> list[dict[str, Any]]:
    return yaml.safe_load(Path(hass.config.path("automations.yaml")).read_text())


# --- Automation anlegen ------------------------------------------------------


@pytest.mark.usefixtures("kaffeemaschine")
async def test_legt_automation_an_und_sie_funktioniert(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    freezer: FrozenDateTimeFactory,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Findet Alarmanlage und Kaffeemaschine, legt die Automation an – und sie schaltet morgens ein."""
    code, ausgabe, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token)
    assert code == 0, fehler
    assert f"✓ Alarmanlage: {ALARMANLAGE}" in ausgabe
    assert f"✓ Kaffeemaschine: {KAFFEEMASCHINE}" in ausgabe
    assert "✓ Automation angelegt" in ausgabe
    assert "aktiv, Zeitfenster 05:00–09:00 Uhr" in ausgabe

    [automation] = gespeicherte_automationen(home_assistant)
    assert automation == {
        "id": installieren.AUTOMATION_ID,
        **installieren.automation_config(ALARMANLAGE, KAFFEEMASCHINE, "05:00:00", "09:00:00"),
    }
    [zustand] = home_assistant.states.async_all("automation")
    assert zustand.state == "on"

    # Die Automation ist in Home Assistant geladen: Unscharfschalten um 06:30
    # schaltet die (echte) Schalter-Entität ein.
    freezer.move_to(um("23:00:00", "2026-10-04"))
    home_assistant.states.async_set(ALARMANLAGE, "armed_night")
    freezer.move_to(um("06:30:00"))
    home_assistant.states.async_set(ALARMANLAGE, "disarmed")
    await home_assistant.async_block_till_done()
    assert home_assistant.states.get(KAFFEEMASCHINE).state == "on"
    assert home_assistant.states.get(GESCHIRRSPUELER).state == "off"


@pytest.mark.usefixtures("kaffeemaschine")
async def test_zweiter_aufruf_aktualisiert_statt_zu_verdoppeln(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, ausgabe, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token)
    assert code == 0, fehler
    code, ausgabe, fehler = await skript(
        home_assistant, client, capsys, "--token", hass_access_token, "--von", "6:00", "--bis", "10:30"
    )
    assert code == 0, fehler
    assert "✓ Automation aktualisiert" in ausgabe
    assert "Zeitfenster 06:00–10:30 Uhr" in ausgabe

    [automation] = gespeicherte_automationen(home_assistant)
    assert automation["conditions"][0] == {"condition": "time", "after": "06:00:00", "before": "10:30:00"}
    assert "zwischen 06:00 und 10:30 Uhr" in automation["description"]
    assert len(home_assistant.states.async_all("automation")) == 1


@pytest.mark.usefixtures("kaffeemaschine")
async def test_zweiter_aufruf_uebernimmt_die_einstellungen(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Gibt es die Automation schon, fragt das Skript nichts erneut, sondern übernimmt ihre Einstellungen."""
    home_assistant.states.async_remove(ALARMANLAGE)
    home_assistant.states.async_set(
        SYSTEMVARIABLE, "Scharf", {"friendly_name": "OpenCCU Alarmanlage", "options": ["Scharf", "Unscharf"]}
    )
    home_assistant.states.async_set(LICHT, "off", {"friendly_name": "LED Kaffee"})
    code, _, fehler = await skript(
        home_assistant, client, capsys, "--token", hass_access_token,
        "--alarmanlage", SYSTEMVARIABLE, "--unscharf", "Unscharf", "--von", "6:00", "--bis", "10:00",
    )
    assert code == 0, fehler
    [vorher] = gespeicherte_automationen(home_assistant)

    # Zweiter Aufruf nur mit --licht: keine einzige Rückfrage, nichts an der Kaffee-Automation geändert.
    with (
        patch.object(sys.stdin, "isatty", return_value=True),
        patch("builtins.input", side_effect=AssertionError("Es darf keine Rückfrage geben")),
    ):
        code, ausgabe, fehler = await skript(
            home_assistant, client, capsys, "--token", hass_access_token, "--licht", LICHT
        )
    assert code == 0, fehler
    assert f"✓ Die Automation „{installieren.ALIAS}“ gibt es schon" in ausgabe
    assert f"✓ Alarmanlage: {SYSTEMVARIABLE} („OpenCCU Alarmanlage“), unscharf = „Unscharf“" in ausgabe
    assert f"✓ Kaffeemaschine: {KAFFEEMASCHINE}" in ausgabe
    assert "✓ Automation aktualisiert" in ausgabe
    assert "Zeitfenster 06:00–10:00 Uhr" in ausgabe
    automationen = {automation["id"]: automation for automation in gespeicherte_automationen(home_assistant)}
    assert automationen[installieren.AUTOMATION_ID] == vorher
    assert installieren.LICHT_AUTOMATION_ID in automationen

    # Einzelne Angaben überschreiben nur den jeweiligen Wert.
    code, ausgabe, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token, "--von", "5:00")
    assert code == 0, fehler
    assert "Zeitfenster 05:00–10:00 Uhr" in ausgabe


@pytest.mark.usefixtures("kaffeemaschine")
async def test_uebernahme_nur_solange_es_die_entitaet_gibt(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Ist die gespeicherte Alarmanlage verschwunden, sucht das Skript wieder selbst."""
    code, _, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token)
    assert code == 0, fehler

    home_assistant.states.async_remove(ALARMANLAGE)
    home_assistant.states.async_set("alarm_control_panel.neu", "armed_away", {"friendly_name": "Neue Zentrale"})
    code, ausgabe, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token)
    assert code == 0, fehler
    assert "✓ Alarmanlage: alarm_control_panel.neu („Neue Zentrale“)" in ausgabe
    [automation] = gespeicherte_automationen(home_assistant)
    assert automation["triggers"][0]["entity_id"] == "alarm_control_panel.neu"


def test_uebernehmen_ist_nachsichtig() -> None:
    """Auch eine in Home Assistant bearbeitete Automation liefert, was noch lesbar ist."""
    config = installieren.automation_config([ALARMANLAGE, "sensor.zweite"], KAFFEEMASCHINE, "06:00:00", "10:00:00", "Unscharf")
    assert installieren.uebernehmen(config) == {
        "alarmanlagen": [ALARMANLAGE, "sensor.zweite"],
        "unscharf": "Unscharf",
        "kaffeemaschine": KAFFEEMASCHINE,
        "von": "06:00:00",
        "bis": "10:00:00",
    }
    config["conditions"][0]["after"] = "{{ states('input_datetime.aufstehen') }}"
    config["actions"] = [{"action": "light.turn_on", "target": {"entity_id": "light.kuche"}}]
    assert installieren.uebernehmen(config) == {"alarmanlagen": [ALARMANLAGE, "sensor.zweite"], "unscharf": "Unscharf"}
    assert installieren.uebernehmen({"triggers": "kaputt", "actions": None}) == {}


@pytest.mark.usefixtures("kaffeemaschine")
async def test_nur_anzeigen_aendert_nichts(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, ausgabe, fehler = await skript(
        home_assistant, client, capsys, "--token", hass_access_token, "--nur-anzeigen"
    )
    assert code == 0, fehler
    assert "nichts geändert" in ausgabe
    assert '"action": "switch.turn_on"' in ausgabe
    assert gespeicherte_automationen(home_assistant) == []
    assert home_assistant.states.async_all("automation") == []


@pytest.mark.usefixtures("kaffeemaschine")
async def test_probelauf_schaltet_die_kaffeemaschine_ein(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, ausgabe, fehler = await skript(
        home_assistant, client, capsys, "--token", hass_access_token, "--probelauf"
    )
    assert code == 0, fehler
    assert "✓ Die Kaffeemaschine ist angegangen." in ausgabe
    # … und danach wieder aus, denn vor dem Probelauf war sie aus.
    assert "✓ Die Kaffeemaschine ist wieder aus – sie war vor dem Probelauf aus." in ausgabe
    assert home_assistant.states.get(KAFFEEMASCHINE).state == "off"

    # Mit --anlassen bleibt sie an.
    code, ausgabe, fehler = await skript(
        home_assistant, client, capsys, "--token", hass_access_token, "--probelauf", "--anlassen"
    )
    assert code == 0, fehler
    assert "✓ Die Kaffeemaschine ist angegangen." in ausgabe
    assert "wieder aus" not in ausgabe
    assert home_assistant.states.get(KAFFEEMASCHINE).state == "on"

    # Läuft sie schon, gibt es nichts auszuprobieren – und nichts auszuschalten.
    code, ausgabe, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token, "--probelauf")
    assert code == 0, fehler
    assert "schon an – zum Ausprobieren bitte erst ausschalten" in ausgabe
    assert "wieder aus" not in ausgabe
    assert home_assistant.states.get(KAFFEEMASCHINE).state == "on"


@pytest.mark.usefixtures("kaffeemaschine")
async def test_probelauf_wenn_sich_die_maschine_nicht_ausschalten_laesst(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Nimmt die Maschine das Ausschalten nicht an, sagt das Skript Bescheid, statt abzubrechen."""

    async def ignorieren(self: HomeConnectSchalter, **kwargs: Any) -> None:
        pass

    with patch.object(HomeConnectSchalter, "async_turn_off", ignorieren), patch("installieren.AUSSCHALT_SEKUNDEN", 1):
        code, ausgabe, fehler = await skript(
            home_assistant, client, capsys, "--token", hass_access_token, "--probelauf"
        )
    assert code == 0, fehler
    assert "✓ Die Kaffeemaschine ist angegangen." in ausgabe
    assert f"⚠ {KAFFEEMASCHINE} ließ sich nicht wieder ausschalten – bitte von Hand ausschalten." in ausgabe
    assert home_assistant.states.get(KAFFEEMASCHINE).state == "on"


async def test_anmeldung_mit_benutzername_und_passwort(
    home_assistant: HomeAssistant,
    hass_client_no_auth: ClientSessionGenerator,
    home_connect: HomeConnectEinrichten,
    benutzerkonto: MockUser,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Ohne Token meldet sich das Skript wie die Oberfläche an und räumt danach auf."""
    await home_connect(KAFFEEVOLLAUTOMAT)
    client = await hass_client_no_auth()
    code, ausgabe, fehler = await skript(
        home_assistant,
        client,
        capsys,
        umgebung={"HA_BENUTZER": "jens", "HA_PASSWORT": "kaffee-123"},
    )
    assert code == 0, fehler
    assert "✓ Automation angelegt" in ausgabe
    assert len(gespeicherte_automationen(home_assistant)) == 1
    # Der bei der Anmeldung erhaltene Refresh-Token wurde wieder widerrufen.
    assert benutzerkonto.refresh_tokens == {}


@pytest.mark.usefixtures("benutzerkonto")
async def test_falsches_passwort(
    home_assistant: HomeAssistant,
    hass_client_no_auth: ClientSessionGenerator,
    capsys: pytest.CaptureFixture[str],
) -> None:
    client = await hass_client_no_auth()
    code, _, fehler = await skript(
        home_assistant,
        client,
        capsys,
        umgebung={"HA_BENUTZER": "jens", "HA_PASSWORT": "falsch"},
    )
    assert code == 1
    assert "Benutzername oder Passwort ist falsch" in fehler
    assert gespeicherte_automationen(home_assistant) == []


async def test_ohne_zugangsdaten_klare_meldung(
    home_assistant: HomeAssistant,
    hass_client_no_auth: ClientSessionGenerator,
    capsys: pytest.CaptureFixture[str],
) -> None:
    client = await hass_client_no_auth()
    code, _, fehler = await skript(home_assistant, client, capsys)
    assert code == 1
    assert "HA_TOKEN" in fehler and "HA_BENUTZER" in fehler


async def test_ungueltiger_token(
    home_assistant: HomeAssistant,
    client: TestClient,
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, _, fehler = await skript(home_assistant, client, capsys, "--token", "falsch")
    assert code == 1
    assert "lehnt die Anmeldung ab (401)" in fehler


async def test_home_assistant_nicht_erreichbar(
    home_assistant: HomeAssistant,
    client: TestClient,
    capsys: pytest.CaptureFixture[str],
) -> None:
    code = await home_assistant.async_add_executor_job(
        installieren.main, ["--url", "127.0.0.1:9", "--token", "egal"]
    )
    assert code == 1
    assert "unter http://127.0.0.1:9 nicht erreichbar" in capsys.readouterr().err


# --- Alarmanlage und Kaffeemaschine finden -----------------------------------


@pytest.mark.usefixtures("kaffeemaschine")
async def test_mehrere_alarmanlagen_brauchen_eine_angabe(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home_assistant.states.async_set("alarm_control_panel.garage", "disarmed", {"friendly_name": "Garage"})
    code, _, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token)
    assert code == 1
    assert "Mehrere Möglichkeiten für die Alarmanlage" in fehler
    assert "alarm_control_panel.garage" in fehler and ALARMANLAGE in fehler
    assert "--alarmanlage <entity_id>" in fehler

    code, ausgabe, fehler = await skript(
        home_assistant, client, capsys, "--token", hass_access_token, "--alarmanlage", "alarm_control_panel.garage"
    )
    assert code == 0, fehler
    [automation] = gespeicherte_automationen(home_assistant)
    assert automation["triggers"][0]["entity_id"] == "alarm_control_panel.garage"


async def test_keine_alarmanlage(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home_assistant.states.async_remove(ALARMANLAGE)
    code, _, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token)
    assert code == 1
    assert "Keine die Alarmanlage" not in fehler  # Grammatik stimmt
    assert "Keine Alarmanlage in Home Assistant gefunden" in fehler
    assert "alarm_control_panel" in fehler


async def test_zwei_kaffeemaschinen_brauchen_eine_angabe(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    home_connect: HomeConnectEinrichten,
    capsys: pytest.CaptureFixture[str],
) -> None:
    await home_connect(
        {**KAFFEEVOLLAUTOMAT, "Büro": ("TI9573X1DE", ["binary_sensor.buro_bean_container_empty"])},
    )
    code, _, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token)
    assert code == 1
    assert "Mehrere Möglichkeiten für den Einschalter der Kaffeemaschine" in fehler
    assert KAFFEEMASCHINE in fehler and "switch.buro_einschalter" in fehler
    assert "SIEMENS TI9573X1DE" in fehler

    code, ausgabe, fehler = await skript(
        home_assistant, client, capsys, "--token", hass_access_token, "--kaffeemaschine", "switch.buro_einschalter"
    )
    assert code == 0, fehler
    [automation] = gespeicherte_automationen(home_assistant)
    assert automation["actions"][0]["target"]["entity_id"] == "switch.buro_einschalter"


async def test_nur_geschirrspueler_wird_trotzdem_angeboten(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    home_connect: HomeConnectEinrichten,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Ist kein Gerät als Kaffeemaschine erkennbar, kommen alle Home-Connect-Einschalter infrage."""
    await home_connect(GESCHIRRSPUELER_GERAET)
    code, ausgabe, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token)
    assert code == 0, fehler
    assert f"✓ Kaffeemaschine: {GESCHIRRSPUELER}" in ausgabe


async def test_ohne_home_connect_nach_namen_suchen(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home_assistant.states.async_set("switch.steckdose_flur", "off", {"friendly_name": "Steckdose Flur"})
    home_assistant.states.async_set("switch.kaffeemaschine_power", "off", {"friendly_name": "Kaffeemaschine Power"})
    code, ausgabe, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token)
    assert code == 0, fehler
    assert "✓ Kaffeemaschine: switch.kaffeemaschine_power" in ausgabe


async def test_keine_kaffeemaschine(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home_assistant.states.async_set("switch.steckdose_flur", "off", {"friendly_name": "Steckdose Flur"})
    code, _, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token)
    assert code == 1
    assert "Keine den Einschalter" not in fehler  # Grammatik stimmt
    assert "Kein Einschalter der Kaffeemaschine in Home Assistant gefunden" in fehler
    assert "Die Integration „Home Connect“ ist in Home Assistant nicht eingerichtet" in fehler
    assert "normalerweise" in fehler and installieren.HOME_CONNECT_ANLEITUNG in fehler
    assert "--kaffeemaschine <entity_id>" in fehler


async def test_home_connect_nicht_geladen(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    home_connect: HomeConnectEinrichten,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Ist Home Connect eingerichtet, aber nicht geladen, sagt das Skript genau das."""
    eintrag = await home_connect(KAFFEEVOLLAUTOMAT)
    assert await home_assistant.config_entries.async_unload(eintrag.entry_id)
    await home_assistant.async_block_till_done()
    # Home Assistant behält für die Entitäten einen Zustand „unavailable“.
    assert home_assistant.states.get(KAFFEEMASCHINE).state == "unavailable"

    code, _, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token)
    assert code == 1
    assert "Integration „Home Connect“ (home_connect): nicht geladen" in fehler
    assert "neu laden" in fehler
    assert "Gerät „Kaffeevollautomat“ (SIEMENS TQ903D03, Integration: home_connect)" in fehler
    assert "3 nicht verfügbar" in fehler and f"Schalter: {KAFFEEMASCHINE} (nicht verfügbar)" in fehler

    # Ausdrücklich angegeben wird der Schalter genommen – mit Warnung.
    code, ausgabe, fehler = await skript(
        home_assistant, client, capsys, "--token", hass_access_token, "--kaffeemaschine", KAFFEEMASCHINE
    )
    assert code == 0, fehler
    assert f"⚠ {KAFFEEMASCHINE} ist zurzeit nicht verfügbar" in ausgabe
    assert len(gespeicherte_automationen(home_assistant)) == 1


async def ccu_einrichten(hass: HomeAssistant, programme: int = 60) -> None:
    """Eine Zentrale wie die CCU: viele deaktivierte Programm-Schalter, eines heißt „Kaffee“."""
    eintrag = MockConfigEntry(domain="homematicip_local", title="RaspberryMatic")
    eintrag.add_to_hass(hass)
    zentrale = dr.async_get(hass).async_get_or_create(
        config_entry_id=eintrag.entry_id,
        identifiers={("homematicip_local", "ccu")},
        name="RaspberryMatic",
        manufacturer="eQ-3",
        model="CCU",
    )
    namen = [f"p_programm_{nr}" for nr in range(programme)] + ["p_kaffee_am_morgen"]
    for name in namen:
        er.async_get(hass).async_get_or_create(
            "switch",
            "homematicip_local",
            name,
            config_entry=eintrag,
            device_id=zentrale.id,
            suggested_object_id=f"raspberrymatic_{name}",
            disabled_by=er.RegistryEntryDisabler.INTEGRATION,
        )


@pytest.mark.usefixtures("kaffeemaschine")
async def test_zentrale_ist_keine_kaffeemaschine(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Ein Programm namens „Kaffee“ macht die CCU nicht zur Kaffeemaschine – kein Riesenmenü."""
    await ccu_einrichten(home_assistant)
    with (
        patch.object(sys.stdin, "isatty", return_value=True),
        patch("builtins.input", side_effect=AssertionError("Es darf keine Rückfrage geben")),
    ):
        code, ausgabe, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token)
    assert code == 0, fehler
    assert f"✓ Kaffeemaschine: {KAFFEEMASCHINE}" in ausgabe
    assert "raspberrymatic" not in ausgabe


async def test_nur_zentrale_ohne_kaffeemaschine(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Ohne Kaffeemaschine bleibt die Meldung kurz und nennt nur Passendes aus der CCU."""
    await ccu_einrichten(home_assistant)
    code, _, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token)
    assert code == 1
    assert "Kein Einschalter der Kaffeemaschine in Home Assistant gefunden" in fehler
    assert "Die Integration „Home Connect“ ist in Home Assistant nicht eingerichtet" in fehler
    assert "Aktive Schalter mit Kaffee-Bezug: keine" in fehler
    assert "switch.raspberrymatic_p_programm_" not in fehler
    assert fehler.count("\n") < 15

    code, ausgabe, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token, "--diagnose")
    assert code == 0, fehler
    assert "switch.raspberrymatic_p_kaffee_am_morgen" not in ausgabe  # kein Kaffee-Gerät, keine Zentrale gelistet
    assert ausgabe.count("\n") < 15


@pytest.mark.usefixtures("kaffeemaschine")
async def test_diagnose(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, ausgabe, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token, "--diagnose")
    assert code == 0, fehler
    assert "Integration „Home Connect“ (home_connect): geladen" in ausgabe
    assert "Entitäten von „Kaffeevollautomat“:" in ausgabe
    assert f"  {KAFFEEMASCHINE}  „Einschalter“  [home_connect]  Zustand: off" in ausgabe
    assert "sensor.kaffeevollautomat_coffee_counter" in ausgabe and "nicht verfügbar (kein Zustand)" in ausgabe
    assert "Entitäten von „Geschirrspüler“:" in ausgabe
    assert gespeicherte_automationen(home_assistant) == []


async def test_deaktivierter_einschalter_wird_aktiviert(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    home_connect: HomeConnectEinrichten,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Ist der Einschalter der Kaffeemaschine deaktiviert, nennt das Skript ihn bzw. aktiviert ihn."""
    await home_connect(
        {**KAFFEEVOLLAUTOMAT, **GESCHIRRSPUELER_GERAET},
        deaktivierte_schalter={("Kaffeevollautomat", "Einschalter")},
    )
    assert home_assistant.states.get(KAFFEEMASCHINE) is None
    assert home_assistant.states.get("switch.kaffeevollautomat_kindersicherung").state == "off"

    # Ohne Terminal: Hinweis statt Rückfrage – die Kindersicherung wird nicht angeboten.
    code, ausgabe, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token)
    assert code == 1, ausgabe + fehler
    assert "Kein Einschalter der Kaffeemaschine in Home Assistant gefunden" in fehler
    assert f"    {KAFFEEMASCHINE}\n" in fehler
    assert "--kaffeemaschine <entity_id> angegeben, aktiviert dieses Skript sie selbst" in fehler
    assert "1) switch.kaffeevollautomat_kindersicherung" not in fehler  # nicht als Kandidat angeboten

    # Im Terminal: Angebot, den Schalter zu aktivieren.
    with (
        sofort_neuladen(),
        patch.object(sys.stdin, "isatty", return_value=True),
        patch("builtins.input", side_effect=["1"]),
    ):
        code, ausgabe, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token)
    assert code == 0, fehler
    assert "aktivieren und als Einschalter der Kaffeemaschine verwenden?" in ausgabe
    assert f"✓ {KAFFEEMASCHINE} aktiviert" in ausgabe
    assert f"✓ Kaffeemaschine: {KAFFEEMASCHINE}" in ausgabe
    assert home_assistant.states.get(KAFFEEMASCHINE).state == "off"
    [automation] = gespeicherte_automationen(home_assistant)
    assert automation["actions"][0]["target"]["entity_id"] == KAFFEEMASCHINE


async def test_alte_steckdose_wird_nicht_angeboten_wenn_kaffeemaschine_da_ist(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    home_connect: HomeConnectEinrichten,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Gibt es einen aktiven Einschalter, werden deaktivierte Schalter anderer „Kaffee“-Geräte nicht angeboten."""
    await home_connect(KAFFEEVOLLAUTOMAT)
    # Eine alte Homematic-Steckdose „LED Kaffee“: Hauptschalter nicht verfügbar, Rest deaktiviert.
    eintrag = MockConfigEntry(domain="homematicip_local", title="RaspberryMatic")
    eintrag.add_to_hass(home_assistant)
    steckdose = dr.async_get(home_assistant).async_get_or_create(
        config_entry_id=eintrag.entry_id,
        identifiers={("homematicip_local", "psm")},
        name="LED Kaffee",
        manufacturer="eQ-3",
        model="HMIP-PSM",
    )
    for name, deaktiviert in (("", False), ("vch4", True), ("vch5", True)):
        er.async_get(home_assistant).async_get_or_create(
            "switch",
            "homematicip_local",
            f"psm-{name or 'main'}",
            config_entry=eintrag,
            device_id=steckdose.id,
            suggested_object_id=f"led_kaffee_{name}".rstrip("_"),
            disabled_by=er.RegistryEntryDisabler.INTEGRATION if deaktiviert else None,
        )
    home_assistant.states.async_set("switch.led_kaffee", "unavailable", {"friendly_name": "LED Kaffee"})

    with (
        patch.object(sys.stdin, "isatty", return_value=True),
        patch("builtins.input", side_effect=AssertionError("Es darf keine Rückfrage geben")),
    ):
        code, ausgabe, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token)
    assert code == 0, fehler
    assert f"✓ Kaffeemaschine: {KAFFEEMASCHINE}" in ausgabe
    assert "led_kaffee" not in ausgabe


async def test_grosse_home_connect_geraete_bleiben_kaffeemaschinen(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    home_connect: HomeConnectEinrichten,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Ein Kaffeevollautomat mit sehr vielen Entitäten gilt nicht als Zentrale."""
    viele = [f"sensor.konrad_zaehler_{nr}" for nr in range(45)] + ["sensor.konrad_coffee_counter"]
    await home_connect({"Konrad": ("TQ903DZ3", viele)})
    code, ausgabe, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token)
    assert code == 0, fehler
    assert "✓ Kaffeemaschine: switch.konrad_einschalter („Konrad Einschalter“)" in ausgabe


async def test_angegebener_deaktivierter_einschalter_wird_aktiviert(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    home_connect: HomeConnectEinrichten,
    capsys: pytest.CaptureFixture[str],
) -> None:
    await home_connect(KAFFEEVOLLAUTOMAT, deaktivierte_schalter={("Kaffeevollautomat", "Einschalter")})
    with sofort_neuladen():
        code, ausgabe, fehler = await skript(
            home_assistant, client, capsys, "--token", hass_access_token,
            "--kaffeemaschine", KAFFEEMASCHINE, "--probelauf",
        )
    assert code == 0, fehler
    assert f"{KAFFEEMASCHINE} ist deaktiviert – wird aktiviert." in ausgabe
    assert "✓ Die Kaffeemaschine ist angegangen." in ausgabe
    assert home_assistant.states.get(KAFFEEMASCHINE).state == "off"  # nach dem Probelauf wieder aus


@pytest.mark.usefixtures("kaffeemaschine")
@pytest.mark.parametrize(
    ("option", "wert", "meldung"),
    [
        ("--kaffeemaschine", "switch.gibt_es_nicht", "gibt es in Home Assistant nicht"),
        ("--kaffeemaschine", "light.kuche", "aus dem Bereich „switch“"),
        ("--alarmanlage", "light.kuche", "aus dem Bereich „alarm_control_panel“, „sensor“"),
        ("--licht", "light.gibt_es_nicht", "gibt es in Home Assistant nicht"),
        ("--licht", "sensor.kuche", "aus dem Bereich „light“, „switch“"),
        ("--licht", KAFFEEMASCHINE, "ist der Einschalter der Kaffeemaschine selbst"),
        ("--dunkel", HELLIGKEIT, "--dunkel braucht ein Licht an der Maschine: bitte --licht"),
    ],
)
async def test_angegebene_entitaet_wird_geprueft(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    capsys: pytest.CaptureFixture[str],
    option: str,
    wert: str,
    meldung: str,
) -> None:
    code, _, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token, option, wert)
    assert code == 1
    assert meldung in fehler
    assert gespeicherte_automationen(home_assistant) == []


# --- Alarmanlage ohne Alarmzentrale, z. B. Systemvariable der Homematic-CCU ---

SYSTEMVARIABLE = "sensor.openccu_alarmanlage"


@pytest.fixture
async def openccu(home_assistant: HomeAssistant) -> None:
    """Keine Alarmzentrale – eine CCU-Systemvariable meldet den Zustand der Anlage."""
    home_assistant.states.async_remove(ALARMANLAGE)
    home_assistant.states.async_set(SYSTEMVARIABLE, "Vollschutz", {"friendly_name": "OpenCCU Alarmanlage"})
    home_assistant.states.async_set("sensor.openccu_temperatur", "21.5", {"friendly_name": "OpenCCU Temperatur"})


@pytest.mark.usefixtures("kaffeemaschine", "openccu")
async def test_systemvariable_als_alarmanlage(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    freezer: FrozenDateTimeFactory,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Das Skript findet die Systemvariable, braucht aber den Zustand „unscharf“ – dann klappt alles."""
    code, _, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token)
    assert code == 1
    assert "„OpenCCU Alarmanlage“ ist keine Alarmzentrale" in fehler
    assert "Aktuell: „Vollschutz“" in fehler and "--unscharf <Zustand>" in fehler
    assert gespeicherte_automationen(home_assistant) == []

    code, ausgabe, fehler = await skript(
        home_assistant, client, capsys, "--token", hass_access_token, "--unscharf", "Unscharf"
    )
    assert code == 0, fehler
    assert f"✓ Alarmanlage: {SYSTEMVARIABLE} („OpenCCU Alarmanlage“), unscharf = „Unscharf“" in ausgabe
    [automation] = gespeicherte_automationen(home_assistant)
    assert automation["triggers"] == [
        {
            "trigger": "state",
            "entity_id": SYSTEMVARIABLE,
            "to": "Unscharf",
            "not_from": ["unavailable", "unknown"],
        }
    ]

    # Vollschutz → Unscharf um 06:30 schaltet die Kaffeemaschine ein …
    freezer.move_to(um("23:00:00", "2026-10-04"))
    home_assistant.states.async_set(SYSTEMVARIABLE, "Vollschutz")
    freezer.move_to(um("06:30:00"))
    home_assistant.states.async_set(SYSTEMVARIABLE, "Unscharf")
    await home_assistant.async_block_till_done()
    assert home_assistant.states.get(KAFFEEMASCHINE).state == "on"

    # … ein Neustart der CCU-Anbindung (nicht erreichbar → Unscharf) aber nicht.
    await home_assistant.services.async_call(
        "switch", "turn_off", {"entity_id": KAFFEEMASCHINE}, blocking=True
    )
    home_assistant.states.async_set(SYSTEMVARIABLE, "unavailable")
    await home_assistant.async_block_till_done()
    freezer.move_to(um("06:40:00"))
    home_assistant.states.async_set(SYSTEMVARIABLE, "Unscharf")
    await home_assistant.async_block_till_done()
    assert home_assistant.states.get(KAFFEEMASCHINE).state == "off"


@pytest.mark.usefixtures("kaffeemaschine", "openccu")
async def test_rueckfragen_im_terminal(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Im Terminal fragt das Skript, welche Entität die Alarmanlage ist und welcher Zustand „unscharf“."""
    home_assistant.states.async_set(
        "binary_sensor.openccu_alarmzone_1", "off", {"friendly_name": "OpenCCU Alarmzone 1"}
    )
    home_assistant.states.async_set(SYSTEMVARIABLE, "Unscharf", {"friendly_name": "OpenCCU Alarmanlage"})
    # Antworten: Nr. 1 aus der Liste, dann Enter für den vorgeschlagenen aktuellen Zustand.
    with (
        patch.object(sys.stdin, "isatty", return_value=True),
        patch("builtins.input", side_effect=["1", ""]),
    ):
        code, ausgabe, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token)
    assert code == 0, fehler
    # „Alarmanlage“ klingt eher nach dem Scharf-Zustand als „Alarmzone“ und steht oben.
    assert f"1) {SYSTEMVARIABLE}" in ausgabe
    assert "2) binary_sensor.openccu_alarmzone_1" in ausgabe
    assert "Welcher Zustand bedeutet „unscharf“? Aktuell: „Unscharf“" in ausgabe
    assert f"✓ Alarmanlage: {SYSTEMVARIABLE} („OpenCCU Alarmanlage“), unscharf = „Unscharf“" in ausgabe
    [automation] = gespeicherte_automationen(home_assistant)
    assert automation["triggers"][0]["to"] == "Unscharf"


@pytest.mark.usefixtures("kaffeemaschine")
@pytest.mark.parametrize(
    ("entity_id", "zustand", "attribute", "moeglich"),
    [
        (
            "select.openccu_alarmmodus",
            "Vollschutz",
            {"options": ["Unscharf", "Hüllschutz", "Vollschutz"]},
            "Unscharf, Hüllschutz, Vollschutz",
        ),
        ("binary_sensor.openccu_alarm_scharf", "on", {}, "off, on"),
        ("switch.openccu_alarm_scharf", "on", {}, "off, on"),
    ],
)
async def test_moegliche_zustaende_werden_genannt(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    capsys: pytest.CaptureFixture[str],
    entity_id: str,
    zustand: str,
    attribute: dict[str, Any],
    moeglich: str,
) -> None:
    home_assistant.states.async_remove(ALARMANLAGE)
    home_assistant.states.async_set(entity_id, zustand, {"friendly_name": "Alarm", **attribute})
    code, _, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token)
    assert code == 1
    assert f"Aktuell: „{zustand}“, möglich: {moeglich}." in fehler
    assert "--unscharf" in fehler


# --- Homematic-CCU: Hüllschutz und Vollschutz als zwei Systemvariablen ----------

INTERN = "binary_sensor.raspberrymatic_alarm_intern_scharf"
EXTERN = "binary_sensor.raspberrymatic_alarm_extern_scharf"


@pytest.fixture
async def raspberrymatic(home_assistant: HomeAssistant) -> None:
    """Eine CCU mit zwei Scharf-Variablen und viel Beiwerk, das nach „Alarm“ klingt."""
    home_assistant.states.async_remove(ALARMANLAGE)
    for entity_id, zustand, name in (
        (INTERN, "off", "RaspberryMatic Alarm Intern scharf"),
        (EXTERN, "off", "RaspberryMatic Alarm Extern scharf"),
        ("binary_sensor.openccu_alarmzone_1", "off", "OpenCCU Alarmzone 1"),
        ("binary_sensor.wz_rauchmelder_einbruchalarm", "off", "WZ Rauchmelder Einbruchalarm"),
        ("binary_sensor.handsender_1_alarm_batterie", "off", "Handsender 1 Alarm Batterie"),
        ("binary_sensor.wassersensor_wm_alarmzustand", "off", "Wassersensor WM Alarmzustand"),
        ("sensor.raspberrymatic_alarmmeldungen", "0", "RaspberryMatic Alarmmeldungen"),
    ):
        home_assistant.states.async_set(entity_id, zustand, {"friendly_name": name})


@pytest.mark.usefixtures("kaffeemaschine", "raspberrymatic")
async def test_beiwerk_wird_ausgeblendet_und_treffer_sortiert(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Rauchmelder, Batterie, Wasser und Meldungszähler fliegen raus; „scharf“ steht oben."""
    code, _, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token)
    assert code == 1
    zeilen = [zeile.strip() for zeile in fehler.splitlines() if re.match(r"\s*\d+\) ", zeile)]
    assert zeilen[0].startswith(f"1) {EXTERN}")
    assert zeilen[1].startswith(f"2) {INTERN}")
    assert zeilen[2].startswith("3) binary_sensor.openccu_alarmzone_1")
    assert len(zeilen) == 3
    assert "rauchmelder" not in fehler and "batterie" not in fehler
    assert "wassersensor" not in fehler and "alarmmeldungen" not in fehler
    assert "--alarmanlage <entity_id> angeben, welche gemeint ist (mehrfach möglich)" in fehler


@pytest.mark.usefixtures("kaffeemaschine", "raspberrymatic")
async def test_zwei_systemvariablen_fuer_huell_und_vollschutz(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    freezer: FrozenDateTimeFactory,
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, ausgabe, fehler = await skript(
        home_assistant, client, capsys, "--token", hass_access_token,
        "--alarmanlage", INTERN, "--alarmanlage", EXTERN, "--unscharf", "off",
    )
    assert code == 0, fehler
    assert (
        f"✓ Alarmanlage: {INTERN} („RaspberryMatic Alarm Intern scharf“), "
        f"{EXTERN} („RaspberryMatic Alarm Extern scharf“), unscharf = „off“"
    ) in ausgabe
    [automation] = gespeicherte_automationen(home_assistant)
    assert automation["triggers"][0]["entity_id"] == [INTERN, EXTERN]
    assert automation["triggers"][0]["to"] == "off"

    # Nachts Hüllschutz (intern) scharf, morgens unscharf → Kaffee.
    freezer.move_to(um("23:00:00", "2026-10-04"))
    home_assistant.states.async_set(INTERN, "on")
    freezer.move_to(um("06:30:00"))
    home_assistant.states.async_set(INTERN, "off")
    await home_assistant.async_block_till_done()
    assert home_assistant.states.get(KAFFEEMASCHINE).state == "on"


@pytest.mark.usefixtures("kaffeemaschine", "raspberrymatic")
async def test_mehrere_im_terminal_waehlen(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Im Terminal lassen sich mehrere Entitäten wählen („1,2“) und der Zustand per Nummer."""
    with (
        patch.object(sys.stdin, "isatty", return_value=True),
        patch("builtins.input", side_effect=["1, 2", "1"]),
    ):
        code, ausgabe, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token)
    assert code == 0, fehler
    assert "welche sind gemeint? (mehrere möglich)" in ausgabe
    assert "1) off" in ausgabe and "2) on" in ausgabe
    [automation] = gespeicherte_automationen(home_assistant)
    assert automation["triggers"][0]["entity_id"] == [EXTERN, INTERN]
    assert automation["triggers"][0]["to"] == "off"


async def test_deaktivierte_entitaeten_werden_genannt(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    home_connect: HomeConnectEinrichten,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Deaktivierte Entitäten (so legt Homematic(IP) Local Systemvariablen an) werden genannt."""
    home_assistant.states.async_remove(ALARMANLAGE)
    eintrag = await home_connect(KAFFEEVOLLAUTOMAT)
    # Stellvertretend für die CCU hängt die deaktivierte Variable am Home-Connect-Gerät.
    geraet = dr.async_get(home_assistant).async_get_device_by_identifier(
        (HOME_CONNECT, "Kaffeevollautomat"), eintrag.entry_id
    )
    er.async_get(home_assistant).async_get_or_create(
        "binary_sensor",
        HOME_CONNECT,
        "sysvar-alarm-intern",
        config_entry=eintrag,
        device_id=geraet.id,
        suggested_object_id="raspberrymatic_alarm_intern_scharf",
        disabled_by=er.RegistryEntryDisabler.INTEGRATION,
    )
    code, _, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token)
    assert code == 1
    assert "Keine Alarmanlage in Home Assistant gefunden" in fehler
    assert "sie sind aber deaktiviert" in fehler
    assert f"    {INTERN}\n" in fehler
    assert "--alarmanlage <entity_id> angegeben, aktiviert dieses Skript sie selbst" in fehler
    assert "„Deaktivierte Entitäten anzeigen“" in fehler and "„hahm“" in fehler
    assert "switch.kaffeevollautomat" not in fehler


# --- Deaktivierte Systemvariable selbst aktivieren -------------------------------

VARIABLE_NAME = "Sv Alarm Intern scharf"
VARIABLE = "binary_sensor.raspberrymatic_sv_alarm_intern_scharf"


def sofort_neuladen() -> Any:
    """Lässt Home Assistant die Integration nach dem Aktivieren sofort statt nach 30 s neu laden."""
    return patch("homeassistant.config_entries.RELOAD_AFTER_UPDATE_DELAY", 0)


async def test_aktiviert_angegebene_variable_selbst(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    home_connect: HomeConnectEinrichten,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Eine mit --alarmanlage angegebene, deaktivierte Entität aktiviert das Skript und wartet auf sie."""
    home_assistant.states.async_remove(ALARMANLAGE)
    await home_connect(KAFFEEVOLLAUTOMAT, variablen={VARIABLE_NAME: False}, deaktiviert={VARIABLE_NAME})
    assert home_assistant.states.get(VARIABLE) is None

    with sofort_neuladen():
        code, ausgabe, fehler = await skript(
            home_assistant, client, capsys, "--token", hass_access_token,
            "--alarmanlage", VARIABLE, "--unscharf", "off",
        )
    assert code == 0, fehler
    assert er.async_get(home_assistant).async_get(VARIABLE).disabled_by is None
    assert f"{VARIABLE} ist deaktiviert – wird aktiviert." in ausgabe
    assert f"✓ {VARIABLE} aktiviert" in ausgabe
    assert "lädt die Integration nach etwa 30 Sekunden neu … da." in ausgabe
    assert home_assistant.states.get(VARIABLE).state == "off"
    [automation] = gespeicherte_automationen(home_assistant)
    assert automation["triggers"][0] == {
        "trigger": "state",
        "entity_id": VARIABLE,
        "to": "off",
        "not_from": ["unavailable", "unknown"],
    }


async def test_bietet_aktivierung_im_terminal_an(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    home_connect: HomeConnectEinrichten,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Ohne Angabe fragt das Skript, ob es die deaktivierte Variable aktivieren soll."""
    home_assistant.states.async_remove(ALARMANLAGE)
    await home_connect(KAFFEEVOLLAUTOMAT, variablen={VARIABLE_NAME: False}, deaktiviert={VARIABLE_NAME})

    # Antworten: Nr. 1 der deaktivierten Entitäten, dann „off“ (Nr. 1) als „unscharf“.
    with (
        sofort_neuladen(),
        patch.object(sys.stdin, "isatty", return_value=True),
        patch("builtins.input", side_effect=["1", "1"]),
    ):
        code, ausgabe, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token)
    assert code == 0, fehler
    assert "Soll ich eine davon aktivieren und als Alarmanlage verwenden?" in ausgabe
    assert f"1) {VARIABLE}" in ausgabe
    assert f"✓ {VARIABLE} aktiviert" in ausgabe
    assert f"✓ Alarmanlage: {VARIABLE} („RaspberryMatic {VARIABLE_NAME}“), unscharf = „off“" in ausgabe
    assert len(gespeicherte_automationen(home_assistant)) == 1


async def test_ueberspringen_der_aktivierung(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    home_connect: HomeConnectEinrichten,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Mit Enter wird nichts aktiviert; dann läuft die normale Auswahl weiter."""
    home_assistant.states.async_remove(ALARMANLAGE)
    await home_connect(KAFFEEVOLLAUTOMAT, variablen={VARIABLE_NAME: False}, deaktiviert={VARIABLE_NAME})
    home_assistant.states.async_set(SYSTEMVARIABLE, "Unscharf", {"friendly_name": "OpenCCU Alarmanlage"})

    with (
        patch.object(sys.stdin, "isatty", return_value=True),
        patch("builtins.input", side_effect=["", ""]),
    ):
        code, ausgabe, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token)
    assert code == 0, fehler
    assert "Soll ich eine davon aktivieren und als Alarmanlage verwenden?" in ausgabe
    assert er.async_get(home_assistant).async_get(VARIABLE).disabled_by is not None
    assert f"✓ Alarmanlage: {SYSTEMVARIABLE} („OpenCCU Alarmanlage“), unscharf = „Unscharf“" in ausgabe


def test_menue_hilft_bei_unverstandener_eingabe(capsys: pytest.CaptureFixture[str]) -> None:
    """Versteht das Menü eine Antwort nicht (leer, Text, zu groß), sagt es, was es erwartet."""
    with patch("builtins.input", side_effect=["", "iPhone", "7", "5 6"]):
        assert installieren.menue("Welche?", [f"Gerät {n}" for n in range(1, 7)], mehrere=True) == [4, 5]
    ausgabe = capsys.readouterr().out
    assert ausgabe.count("Bitte eine oder mehrere Nummern von 1 bis 6 eingeben, z. B. 1 oder 1,2.") == 3
    with patch("builtins.input", side_effect=["1, 2", "x", "2"]):
        assert installieren.menue("Welche?", ["a", "b", "c"]) == [1]
    ausgabe = capsys.readouterr().out
    assert "Bitte nur eine Nummer von 1 bis 3 eingeben." in ausgabe
    assert "Bitte eine Nummer von 1 bis 3 eingeben." in ausgabe
    with patch("builtins.input", side_effect=[""]):
        assert installieren.menue("Welche?", ["a", "b"], optional=True) == []
    assert "Bitte" not in capsys.readouterr().out


# --- Licht an der Maschine (--licht) -----------------------------------------

HOMEMATIC = "homematicip_local"
LICHT = "switch.led_kaffee"
ZWISCHENSCHALTER = "switch.zwischenschalter_kaffee"  # der neue Zwischenschalter am LED Kaffee


class Steckdose(SwitchEntity):
    """Die Homematic-IP-Schaltsteckdose „LED Kaffee“ mit der LED-Leiste an der Maschine."""

    _attr_should_poll = False

    def __init__(self) -> None:
        self._attr_name = "LED Kaffee"
        self._attr_unique_id = "psm-main"
        self._attr_is_on = False
        self._attr_device_info = DeviceInfo(
            identifiers={(HOMEMATIC, "psm")}, name="LED Kaffee", manufacturer="eQ-3", model="HMIP-PSM"
        )

    async def async_turn_on(self, **kwargs: Any) -> None:
        self._attr_is_on = True
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        self._attr_is_on = False
        self.async_write_ha_state()


@pytest.fixture
def steckdose(hass: HomeAssistant) -> Iterator[Callable[..., Awaitable[None]]]:
    """Eine Funktion, die Homematic(IP) Local mit der Steckdose „LED Kaffee“ nachspielt."""

    class HomematicFlow(ConfigFlow):
        """Nur damit Home Assistant den Konfigurationseintrag lädt."""

    with mock_config_flow(HOMEMATIC, HomematicFlow):
        yield partial(steckdose_einrichten, hass)


class Zwischenschalter(SwitchEntity):
    """Der neue Homematic-IP-Zwischenschalter, der die Steckdose „LED Kaffee“ ersetzt."""

    _attr_should_poll = False

    def __init__(self) -> None:
        self._attr_name = "Zwischenschalter Kaffee"
        self._attr_unique_id = "fsm-main"
        self._attr_is_on = False
        self._attr_device_info = DeviceInfo(
            identifiers={(HOMEMATIC, "fsm")}, name="Zwischenschalter Kaffee", manufacturer="eQ-3", model="HmIP-FSM"
        )

    async def async_turn_on(self, **kwargs: Any) -> None:
        self._attr_is_on = True
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        self._attr_is_on = False
        self.async_write_ha_state()


class Helligkeitssensor(SensorEntity):
    """Die Beleuchtungsstärke eines Homematic-IP-Bewegungsmelders in der Küche."""

    _attr_should_poll = False
    _attr_device_class = SensorDeviceClass.ILLUMINANCE
    _attr_native_unit_of_measurement = "lx"

    def __init__(self, wert: float) -> None:
        self._attr_name = "Bewegungsmelder Küche Beleuchtungsstärke"
        self._attr_unique_id = "smi-kueche-illumination"
        self._attr_native_value = wert


async def steckdose_einrichten(
    hass: HomeAssistant,
    deaktiviert: bool = False,
    helligkeit: float | None = None,
    sensor_deaktiviert: bool = False,
    zwischenschalter: bool = False,
    ohne_alte: bool = False,
    freezer: FrozenDateTimeFactory | None = None,
) -> None:
    """Legt die Steckdose „LED Kaffee“ (switch.led_kaffee) an – auf Wunsch deaktiviert –
    und mit ``helligkeit`` den Helligkeitssensor des Küchen-Bewegungsmelders (KUECHE_SENSOR),
    der mit ``sensor_deaktiviert`` von Anfang an deaktiviert ist, wie Homematic(IP) Local es macht.
    Mit ``zwischenschalter`` kommt der neue Zwischenschalter (ZWISCHENSCHALTER) dazu, mit ``freezer``
    später angelegt als die Steckdose; ``ohne_alte`` lässt die Steckdose weg."""
    plattformen = ["switch"] + (["sensor"] if helligkeit is not None else [])

    async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
        await hass.config_entries.async_forward_entry_setups(entry, plattformen)
        return True

    async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
        return await hass.config_entries.async_unload_platforms(entry, plattformen)

    async def async_setup_switch(
        hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
    ) -> None:
        async_add_entities(([] if ohne_alte else [Steckdose()]) + ([Zwischenschalter()] if zwischenschalter else []))

    async def async_setup_sensor(
        hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
    ) -> None:
        assert helligkeit is not None
        async_add_entities([Helligkeitssensor(helligkeit)])

    mock_integration(
        hass,
        MockModule(HOMEMATIC, async_setup_entry=async_setup_entry, async_unload_entry=async_unload_entry),
    )
    mock_platform(hass, f"{HOMEMATIC}.config_flow", None)
    mock_platform(hass, f"{HOMEMATIC}.switch", MockPlatform(async_setup_entry=async_setup_switch))
    mock_platform(hass, f"{HOMEMATIC}.sensor", MockPlatform(async_setup_entry=async_setup_sensor))
    eintrag = MockConfigEntry(domain=HOMEMATIC, title="RaspberryMatic")
    eintrag.add_to_hass(hass)
    if deaktiviert:
        er.async_get(hass).async_get_or_create(
            "switch",
            HOMEMATIC,
            "psm-main",
            config_entry=eintrag,
            suggested_object_id="led_kaffee",
            disabled_by=er.RegistryEntryDisabler.USER,
        )
    if sensor_deaktiviert:
        er.async_get(hass).async_get_or_create(
            "sensor",
            HOMEMATIC,
            "smi-kueche-illumination",
            config_entry=eintrag,
            suggested_object_id="bewegungsmelder_kuche_beleuchtungsstarke",
            original_name="Bewegungsmelder Küche Beleuchtungsstärke",
            disabled_by=er.RegistryEntryDisabler.INTEGRATION,
        )
    if freezer is not None and zwischenschalter and not ohne_alte and not deaktiviert:
        # Die Steckdose gibt es schon etwas länger als den Zwischenschalter (kurz genug, dass der Token gilt).
        er.async_get(hass).async_get_or_create(
            "switch", HOMEMATIC, "psm-main", config_entry=eintrag, suggested_object_id="led_kaffee"
        )
        freezer.tick(timedelta(minutes=5))
    assert await hass.config_entries.async_setup(eintrag.entry_id)
    await hass.async_block_till_done()


@pytest.mark.usefixtures("kaffeemaschine")
async def test_licht_folgt_der_kaffeemaschine(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    steckdose: Callable[..., Awaitable[None]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Mit --licht geht die LED-Steckdose an der Maschine mit der Kaffeemaschine an und aus."""
    await steckdose()
    assert home_assistant.states.get(LICHT).state == "off"

    code, ausgabe, fehler = await skript(
        home_assistant, client, capsys, "--token", hass_access_token, "--licht", LICHT, "--probelauf"
    )
    assert code == 0, fehler
    # Die Steckdose heißt zwar „Kaffee“, ist aber keine zweite Kaffeemaschine – keine Rückfrage.
    assert f"✓ Kaffeemaschine: {KAFFEEMASCHINE}" in ausgabe
    assert f"✓ Licht an der Maschine: {LICHT} („LED Kaffee“)" in ausgabe
    assert f"✓ Automation angelegt: „{installieren.LICHT_ALIAS}“" in ausgabe
    assert "✓ Die Kaffeemaschine ist angegangen." in ausgabe
    assert "✓ Das Licht an der Maschine ist angegangen." in ausgabe
    assert "✓ Die Kaffeemaschine ist wieder aus – sie war vor dem Probelauf aus." in ausgabe
    assert "✓ Das Licht an der Maschine ist wieder aus." in ausgabe
    assert "Das Licht an der Maschine geht mit ihr an und aus." in ausgabe
    assert home_assistant.states.get(KAFFEEMASCHINE).state == "off"
    assert home_assistant.states.get(LICHT).state == "off"

    automationen = {automation["id"]: automation for automation in gespeicherte_automationen(home_assistant)}
    assert set(automationen) == {installieren.AUTOMATION_ID, installieren.LICHT_AUTOMATION_ID}
    assert automationen[installieren.LICHT_AUTOMATION_ID] == {
        "id": installieren.LICHT_AUTOMATION_ID,
        **installieren.licht_config(KAFFEEMASCHINE, LICHT),
    }

    # Maschine aus → Licht aus; Maschine an, egal wodurch → Licht an.
    await home_assistant.services.async_call("switch", "turn_off", {"entity_id": KAFFEEMASCHINE}, blocking=True)
    await home_assistant.async_block_till_done()
    assert home_assistant.states.get(LICHT).state == "off"
    await home_assistant.services.async_call("switch", "turn_on", {"entity_id": KAFFEEMASCHINE}, blocking=True)
    await home_assistant.async_block_till_done()
    assert home_assistant.states.get(LICHT).state == "on"

    # Ein weiterer Aufruf ohne --licht lässt die Licht-Automation stehen.
    code, ausgabe, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token)
    assert code == 0, fehler
    assert len(gespeicherte_automationen(home_assistant)) == 2


@pytest.mark.usefixtures("kaffeemaschine")
async def test_licht_wird_gesucht(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    steckdose: Callable[..., Awaitable[None]],
    freezer: FrozenDateTimeFactory,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """--licht ohne Wert zeigt die Lichter mit Kaffee-Bezug, neu angelegte zuerst – Konrads Schalter nicht."""
    await steckdose(zwischenschalter=True, freezer=freezer)
    code, _, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token, "--licht", LICHT)
    assert code == 0, fehler

    # Ohne Terminal: klare Meldung mit beiden Kandidaten, der neue zuerst.
    code, _, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token, "--licht")
    assert code == 1
    assert "Mehrere Möglichkeiten für das Licht an der Maschine gefunden" in fehler
    assert f"1) {ZWISCHENSCHALTER}  „Zwischenschalter Kaffee“, eQ-3 HmIP-FSM, aus, neu angelegt am " in fehler
    assert f"2) {LICHT}  „LED Kaffee“, eQ-3 HMIP-PSM, aus, neu angelegt am " in fehler
    assert "kaffeevollautomat" not in fehler  # Konrads eigene Schalter sind kein Licht
    assert "--licht <entity_id>" in fehler

    # Im Terminal: Nummer 1 – die Automation zeigt danach auf den Zwischenschalter.
    with (
        patch.object(sys.stdin, "isatty", return_value=True),
        patch("builtins.input", side_effect=["1"]),
    ):
        code, ausgabe, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token, "--licht")
    assert code == 0, fehler
    assert "neu angelegte Geräte stehen oben" in ausgabe
    assert f"✓ Licht gesucht: {ZWISCHENSCHALTER} („Zwischenschalter Kaffee“, eQ-3 HmIP-FSM, aus, neu angelegt am " in ausgabe
    assert f"✓ Das Licht an der Maschine ist jetzt {ZWISCHENSCHALTER} (vorher {LICHT})." in ausgabe
    assert f"✓ Licht an der Maschine: {ZWISCHENSCHALTER} („Zwischenschalter Kaffee“)" in ausgabe
    automationen = {automation["id"]: automation for automation in gespeicherte_automationen(home_assistant)}
    assert automationen[installieren.LICHT_AUTOMATION_ID] == {
        "id": installieren.LICHT_AUTOMATION_ID,
        **installieren.licht_config(KAFFEEMASCHINE, ZWISCHENSCHALTER),
    }

    # Und die neue Automation schaltet wirklich den Zwischenschalter.
    await maschine(home_assistant, True)
    assert home_assistant.states.get(ZWISCHENSCHALTER).state == "on"
    assert home_assistant.states.get(LICHT).state == "off"


@pytest.mark.usefixtures("kaffeemaschine")
async def test_verschwundenes_licht_wird_ersetzt(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    steckdose: Callable[..., Awaitable[None]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Ist das gespeicherte Licht weg und gibt es genau einen Kandidaten, übernimmt das Skript ihn."""
    await steckdose(zwischenschalter=True)
    helligkeit(home_assistant, "4")
    code, _, fehler = await skript(
        home_assistant, client, capsys, "--token", hass_access_token, "--licht", LICHT, "--dunkel", HELLIGKEIT
    )
    assert code == 0, fehler

    # Die alte Steckdose verschwindet aus Home Assistant.
    er.async_get(home_assistant).async_remove(LICHT)
    await home_assistant.async_block_till_done()
    home_assistant.states.async_remove(LICHT)
    assert home_assistant.states.get(LICHT) is None

    with patch.object(sys.stdin, "isatty", return_value=True), keine_rueckfrage():
        code, ausgabe, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token)
    assert code == 0, fehler
    assert (
        f"✓ Das gespeicherte Licht {LICHT} gibt es nicht mehr – ersetzt durch {ZWISCHENSCHALTER} "
        "(„Zwischenschalter Kaffee“, eQ-3 HmIP-FSM, aus, neu angelegt am " in ausgabe
    )
    assert f"✓ Dunkel-Sensor: {HELLIGKEIT}" in ausgabe  # die Dunkel-Einstellungen bleiben
    automationen = {automation["id"]: automation for automation in gespeicherte_automationen(home_assistant)}
    assert automationen[installieren.LICHT_AUTOMATION_ID] == {
        "id": installieren.LICHT_AUTOMATION_ID,
        **installieren.licht_config(KAFFEEMASCHINE, ZWISCHENSCHALTER, HELLIGKEIT, 20),
    }


@pytest.mark.usefixtures("kaffeemaschine")
async def test_licht_suche_bestaetigt_das_bisherige(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    steckdose: Callable[..., Awaitable[None]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Findet die Suche nur das gespeicherte Licht, sagt sie das – samt Modell und Anlegedatum."""
    await steckdose()
    code, _, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token, "--licht", LICHT)
    assert code == 0, fehler
    [vorher] = [a for a in gespeicherte_automationen(home_assistant) if a["id"] == installieren.LICHT_AUTOMATION_ID]

    code, ausgabe, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token, "--licht")
    assert code == 0, fehler
    assert f"✓ Licht gesucht: {LICHT} („LED Kaffee“, eQ-3 HMIP-PSM, aus, neu angelegt am " in ausgabe
    assert "– wie bisher." in ausgabe
    assert "ist jetzt" not in ausgabe
    assert [a for a in gespeicherte_automationen(home_assistant) if a["id"] == installieren.LICHT_AUTOMATION_ID] == [vorher]


@pytest.mark.usefixtures("kaffeemaschine")
async def test_verschwundenes_licht_ohne_ersatz(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Ohne Kandidaten bleibt die Licht-Automation stehen, mit Hinweis auf die Suche."""
    home_assistant.states.async_set(LICHT, "off", {"friendly_name": "LED Kaffee"})
    code, _, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token, "--licht", LICHT)
    assert code == 0, fehler
    home_assistant.states.async_remove(LICHT)
    code, ausgabe, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token)
    assert code == 0, fehler
    assert f"⚠ Das gespeicherte Licht {LICHT} gibt es nicht mehr – die Licht-Automation bleibt unverändert." in ausgabe
    assert "--licht ohne Wert" in ausgabe
    assert "Infrage kommen" not in ausgabe
    assert len(gespeicherte_automationen(home_assistant)) == 2


@pytest.mark.usefixtures("kaffeemaschine")
async def test_altes_licht_nicht_verfuegbar_nennt_die_suche(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home_assistant.states.async_set(LICHT, "unavailable", {"friendly_name": "LED Kaffee"})
    code, ausgabe, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token, "--licht", LICHT)
    assert code == 0, fehler
    assert f"⚠ {LICHT} ist zurzeit nicht verfügbar" in ausgabe
    assert "Ein neues Licht sucht --licht ohne Wert." in ausgabe


@pytest.mark.usefixtures("kaffeemaschine")
async def test_kein_licht_gefunden(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Konrads eigene Schalter zählen nicht als Licht – ohne weitere Geräte gibt es eine klare Meldung."""
    code, _, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token, "--licht")
    assert code == 1
    assert "Kein Licht an der Maschine in Home Assistant gefunden" in fehler
    assert "--licht <entity_id>" in fehler
    assert gespeicherte_automationen(home_assistant) == []


@pytest.mark.usefixtures("kaffeemaschine")
async def test_licht_suche_ohne_kaffee_im_namen(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Gibt es nichts mit „Kaffee“, zählt, was nach Licht oder Zwischenschalter klingt."""
    home_assistant.states.async_set("switch.zwischenschalter_theke", "off", {"friendly_name": "Zwischenschalter Theke"})
    home_assistant.states.async_set("switch.pumpe_garten", "off", {"friendly_name": "Pumpe Garten"})
    code, ausgabe, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token, "--licht")
    assert code == 0, fehler
    assert "✓ Licht an der Maschine: switch.zwischenschalter_theke („Zwischenschalter Theke“)" in ausgabe


@pytest.mark.usefixtures("kaffeemaschine")
async def test_deaktivierte_steckdose_wird_fuer_das_licht_aktiviert(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    steckdose: Callable[..., Awaitable[None]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    await steckdose(deaktiviert=True)
    assert home_assistant.states.get(LICHT) is None

    with sofort_neuladen():
        code, ausgabe, fehler = await skript(
            home_assistant, client, capsys, "--token", hass_access_token, "--licht", LICHT
        )
    assert code == 0, fehler
    assert f"{LICHT} ist deaktiviert – wird aktiviert." in ausgabe
    assert f"✓ {LICHT} aktiviert" in ausgabe
    assert er.async_get(home_assistant).async_get(LICHT).disabled_by is None
    assert home_assistant.states.get(LICHT).state == "off"
    assert len(gespeicherte_automationen(home_assistant)) == 2


@pytest.mark.usefixtures("kaffeemaschine")
async def test_nicht_erreichbare_steckdose_wird_trotzdem_eingetragen(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Ist die Steckdose gerade ausgesteckt, warnt das Skript, legt die Automation aber an."""
    home_assistant.states.async_set(LICHT, "unavailable", {"friendly_name": "LED Kaffee"})
    code, ausgabe, fehler = await skript(
        home_assistant, client, capsys, "--token", hass_access_token, "--licht", LICHT, "--probelauf"
    )
    assert code == 0, fehler
    assert f"⚠ {LICHT} ist zurzeit nicht verfügbar" in ausgabe
    assert "✓ Die Kaffeemaschine ist angegangen." in ausgabe
    assert f"⚠ {LICHT} ist nicht mit angegangen" in ausgabe
    assert "✓ Die Kaffeemaschine ist wieder aus" in ausgabe
    assert "wieder ausgegangen" not in ausgabe  # das Licht war nie an, also gibt es da nichts zu prüfen
    assert len(gespeicherte_automationen(home_assistant)) == 2


@pytest.mark.usefixtures("kaffeemaschine")
async def test_nur_anzeigen_mit_licht(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home_assistant.states.async_set(LICHT, "off", {"friendly_name": "LED Kaffee"})
    code, ausgabe, fehler = await skript(
        home_assistant, client, capsys, "--token", hass_access_token, "--licht", LICHT, "--nur-anzeigen"
    )
    assert code == 0, fehler
    assert "zweite Automation für das Licht" in ausgabe
    assert '"action": "homeassistant.turn_on"' in ausgabe
    assert gespeicherte_automationen(home_assistant) == []


def test_licht_automation_wie_die_yaml_variante() -> None:
    """Das Skript richtet exakt die Automation aus beispiele/licht_folgt_kaffeemaschine.yaml ein."""
    erwartet = yaml.safe_load(LICHT_FOLGT_KAFFEEMASCHINE.read_text(encoding="utf-8"))
    assert installieren.licht_config(KAFFEEMASCHINE, LICHT) == erwartet


# --- Licht nur bei Dunkelheit (--dunkel) -------------------------------------


def helligkeit(
    hass: HomeAssistant, wert: str, entity_id: str = HELLIGKEIT, name: str = "Helligkeit Küche"
) -> None:
    """Ein Helligkeitssensor wie der des Bewegungsmelders – der Zustand ist in Home Assistant Text."""
    hass.states.async_set(
        entity_id, wert, {"device_class": "illuminance", "unit_of_measurement": "lx", "friendly_name": name}
    )


async def maschine(hass: HomeAssistant, an: bool) -> None:
    """Schaltet die Kaffeemaschine wie von Hand und wartet, bis die Automationen durch sind."""
    await hass.services.async_call(
        "switch", "turn_on" if an else "turn_off", {"entity_id": KAFFEEMASCHINE}, blocking=True
    )
    await hass.async_block_till_done()


def keine_rueckfrage() -> Any:
    return patch("builtins.input", side_effect=AssertionError("Es darf keine Rückfrage geben"))


def test_licht_automation_bei_dunkelheit_wie_die_yaml_variante() -> None:
    """Mit --dunkel richtet das Skript exakt beispiele/licht_folgt_kaffeemaschine_wenn_dunkel.yaml ein."""
    erwartet = yaml.safe_load(LICHT_WENN_DUNKEL.read_text(encoding="utf-8"))
    assert installieren.licht_config(KAFFEEMASCHINE, LICHT, HELLIGKEIT, 20) == erwartet


@pytest.mark.usefixtures("kaffeemaschine")
async def test_licht_nur_bei_dunkelheit(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    steckdose: Callable[..., Awaitable[None]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Das Licht geht nur an, wenn der Sensor höchstens 20 lx meldet, und aus, wenn es hell wird."""
    await steckdose()
    helligkeit(home_assistant, "250")
    code, ausgabe, fehler = await skript(
        home_assistant, client, capsys, "--token", hass_access_token, "--licht", LICHT, "--dunkel", HELLIGKEIT
    )
    assert code == 0, fehler
    assert (
        f"✓ Dunkel-Sensor: {HELLIGKEIT} („Helligkeit Küche“), aktuell 250 lx – heller als 20 lx bleibt das Licht aus"
        in ausgabe
    )
    assert "Das Licht an der Maschine geht mit ihr aus – und an, wenn es dunkel ist." in ausgabe
    automationen = {automation["id"]: automation for automation in gespeicherte_automationen(home_assistant)}
    assert automationen[installieren.LICHT_AUTOMATION_ID] == {
        "id": installieren.LICHT_AUTOMATION_ID,
        **installieren.licht_config(KAFFEEMASCHINE, LICHT, HELLIGKEIT, 20),
    }

    # Hell: Die Maschine geht an, das Licht bleibt aus.
    await maschine(home_assistant, True)
    assert home_assistant.states.get(LICHT).state == "off"
    # Es wird dunkel: Licht an. Es wird hell: Licht aus. Wieder dunkel: wieder an.
    helligkeit(home_assistant, "5")
    await home_assistant.async_block_till_done()
    assert home_assistant.states.get(LICHT).state == "on"
    helligkeit(home_assistant, "300")
    await home_assistant.async_block_till_done()
    assert home_assistant.states.get(LICHT).state == "off"
    helligkeit(home_assistant, "3")
    await home_assistant.async_block_till_done()
    assert home_assistant.states.get(LICHT).state == "on"
    # Maschine aus: Licht aus, egal wie dunkel.
    await maschine(home_assistant, False)
    assert home_assistant.states.get(LICHT).state == "off"
    # Ohne brauchbaren Messwert gilt dunkel – das Licht geht wie bisher mit an.
    for wert in ("unknown", "unavailable", "N/A"):
        helligkeit(home_assistant, wert)
        await maschine(home_assistant, True)
        assert home_assistant.states.get(LICHT).state == "on", wert
        await maschine(home_assistant, False)
        assert home_assistant.states.get(LICHT).state == "off", wert
    home_assistant.states.async_remove(HELLIGKEIT)
    await maschine(home_assistant, True)
    assert home_assistant.states.get(LICHT).state == "on"


@pytest.mark.usefixtures("kaffeemaschine")
async def test_dunkel_sensor_wird_gefunden(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """--dunkel ohne Wert nimmt den einzigen Helligkeitssensor von selbst, ohne Rückfrage."""
    home_assistant.states.async_set(LICHT, "off", {"friendly_name": "LED Kaffee"})
    helligkeit(home_assistant, "12", "sensor.flur_illumination", "Flur Illumination")
    with patch.object(sys.stdin, "isatty", return_value=True), keine_rueckfrage():
        code, ausgabe, fehler = await skript(
            home_assistant, client, capsys, "--token", hass_access_token, "--licht", LICHT, "--dunkel"
        )
    assert code == 0, fehler
    assert "✓ Dunkel-Sensor: sensor.flur_illumination („Flur Illumination“), aktuell 12 lx" in ausgabe


@pytest.mark.usefixtures("kaffeemaschine")
async def test_dunkel_sensor_kueche_wird_bevorzugt(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Gibt es genau einen Helligkeitssensor aus der Küche, wird er ohne Rückfrage genommen."""
    home_assistant.states.async_set(LICHT, "off", {"friendly_name": "LED Kaffee"})
    helligkeit(home_assistant, "40", "sensor.flur_illumination", "Flur Illumination")
    helligkeit(home_assistant, "8", "sensor.bewegungsmelder_kuche_illumination", "Bewegungsmelder Küche Illumination")
    home_assistant.states.async_set(
        "sensor.garten_helligkeit", "900", {"unit_of_measurement": "lux", "friendly_name": "Garten Helligkeit"}
    )
    with patch.object(sys.stdin, "isatty", return_value=True), keine_rueckfrage():
        code, ausgabe, fehler = await skript(
            home_assistant, client, capsys, "--token", hass_access_token, "--licht", LICHT, "--dunkel"
        )
    assert code == 0, fehler
    assert (
        "✓ Dunkel-Sensor: sensor.bewegungsmelder_kuche_illumination („Bewegungsmelder Küche Illumination“), "
        "aktuell 8 lx" in ausgabe
    )


@pytest.mark.usefixtures("kaffeemaschine")
async def test_mehrere_dunkel_sensoren_im_terminal_waehlen(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Zwei Küchen-Sensoren: ohne Terminal eine klare Meldung, im Terminal ein Menü."""
    home_assistant.states.async_set(LICHT, "off", {"friendly_name": "LED Kaffee"})
    helligkeit(home_assistant, "9", "sensor.kueche_average_illumination", "Küche Average Illumination")
    helligkeit(home_assistant, "8", "sensor.kueche_illumination", "Küche Illumination")

    code, _, fehler = await skript(
        home_assistant, client, capsys, "--token", hass_access_token, "--licht", LICHT, "--dunkel"
    )
    assert code == 1
    assert "Mehrere Möglichkeiten für den Helligkeitssensor gefunden" in fehler
    assert "1) sensor.kueche_illumination" in fehler  # der Hauptwert vor dem Mittelwert
    assert "2) sensor.kueche_average_illumination" in fehler
    assert "--dunkel <entity_id>" in fehler
    assert gespeicherte_automationen(home_assistant) == []

    with (
        patch.object(sys.stdin, "isatty", return_value=True),
        patch("builtins.input", side_effect=["2"]),
    ):
        code, ausgabe, fehler = await skript(
            home_assistant, client, capsys, "--token", hass_access_token, "--licht", LICHT, "--dunkel"
        )
    assert code == 0, fehler
    assert "✓ Dunkel-Sensor: sensor.kueche_average_illumination" in ausgabe


@pytest.mark.usefixtures("kaffeemaschine")
async def test_deaktivierter_kuechen_sensor_wird_angeboten(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    steckdose: Callable[..., Awaitable[None]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Ist die Helligkeit des Küchen-Melders deaktiviert, bietet das Skript sie zum Aktivieren an."""
    await steckdose(helligkeit=7, sensor_deaktiviert=True)
    assert home_assistant.states.get(KUECHE_SENSOR) is None
    helligkeit(home_assistant, "0.71", "sensor.flur_og_bwm_beleuchtungsstarke", "Flur OG BWM Beleuchtungsstärke")

    # Ohne Terminal greift das Skript nicht blind zum Flur-Sensor, sondern nennt den deaktivierten.
    code, _, fehler = await skript(
        home_assistant, client, capsys, "--token", hass_access_token, "--licht", LICHT, "--dunkel"
    )
    assert code == 1
    assert f"    {KUECHE_SENSOR}\n" in fehler
    assert "--dunkel <entity_id> angegeben, aktiviert dieses Skript sie selbst" in fehler
    assert "Aktive Helligkeitssensoren: sensor.flur_og_bwm_beleuchtungsstarke." in fehler
    assert gespeicherte_automationen(home_assistant) == []

    # Im Terminal, Enter: nichts aktivieren, dann bleibt der Flur-Sensor als einziger aktiver.
    with (
        patch.object(sys.stdin, "isatty", return_value=True),
        patch("builtins.input", side_effect=[""]),
    ):
        code, ausgabe, fehler = await skript(
            home_assistant, client, capsys, "--token", hass_access_token, "--licht", LICHT, "--dunkel"
        )
    assert code == 0, fehler
    assert "aktivieren und als Dunkel-Sensor verwenden?" in ausgabe
    assert f"1) {KUECHE_SENSOR}" in ausgabe
    assert "✓ Dunkel-Sensor: sensor.flur_og_bwm_beleuchtungsstarke" in ausgabe

    # Im Terminal, Nummer 1: Der Küchen-Sensor wird aktiviert und verwendet.
    with (
        sofort_neuladen(),
        patch.object(sys.stdin, "isatty", return_value=True),
        patch("builtins.input", side_effect=["1"]),
    ):
        code, ausgabe, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token, "--dunkel")
    assert code == 0, fehler
    assert f"✓ {KUECHE_SENSOR} aktiviert" in ausgabe
    assert (
        f"✓ Dunkel-Sensor: {KUECHE_SENSOR} („Bewegungsmelder Küche Beleuchtungsstärke“), aktuell 7 lx – "
        "heller als 20 lx bleibt das Licht aus" in ausgabe
    )
    assert home_assistant.states.get(KUECHE_SENSOR).state == "7"
    automationen = {automation["id"]: automation for automation in gespeicherte_automationen(home_assistant)}
    assert automationen[installieren.LICHT_AUTOMATION_ID]["triggers"][2]["entity_id"] == KUECHE_SENSOR


@pytest.mark.usefixtures("kaffeemaschine")
async def test_angegebener_deaktivierter_dunkel_sensor_wird_aktiviert(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    steckdose: Callable[..., Awaitable[None]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    await steckdose(helligkeit=3, sensor_deaktiviert=True)
    with sofort_neuladen():
        code, ausgabe, fehler = await skript(
            home_assistant, client, capsys, "--token", hass_access_token,
            "--licht", LICHT, "--dunkel", KUECHE_SENSOR,
        )
    assert code == 0, fehler
    assert f"{KUECHE_SENSOR} ist deaktiviert – wird aktiviert." in ausgabe
    assert f"✓ Dunkel-Sensor: {KUECHE_SENSOR} („Bewegungsmelder Küche Beleuchtungsstärke“), aktuell 3 lx" in ausgabe
    assert er.async_get(home_assistant).async_get(KUECHE_SENSOR).disabled_by is None


@pytest.mark.usefixtures("kaffeemaschine")
async def test_helligkeit_ohne_einheit_wird_nach_namen_gefunden(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Ein älterer Homematic-Melder meldet seine Helligkeit (0–255) ohne Einheit – der Name zählt."""
    home_assistant.states.async_set(LICHT, "off", {"friendly_name": "LED Kaffee"})
    home_assistant.states.async_set(
        "sensor.bewegungsmelder_kuche_helligkeit", "120", {"friendly_name": "Bewegungsmelder Küche Helligkeit"}
    )
    home_assistant.states.async_set("sensor.kuche_temperatur", "21.5", {"friendly_name": "Küche Temperatur"})
    with patch.object(sys.stdin, "isatty", return_value=True), keine_rueckfrage():
        code, ausgabe, fehler = await skript(
            home_assistant, client, capsys, "--token", hass_access_token,
            "--licht", LICHT, "--dunkel", "--dunkel-unter", "30",
        )
    assert code == 0, fehler
    assert "⚠ sensor.bewegungsmelder_kuche_helligkeit meldet keine Lux, sondern eine eigene Skala" in ausgabe
    assert (
        "✓ Dunkel-Sensor: sensor.bewegungsmelder_kuche_helligkeit („Bewegungsmelder Küche Helligkeit“), "
        "aktuell 120 – heller als 30 bleibt das Licht aus" in ausgabe
    )
    automationen = {automation["id"]: automation for automation in gespeicherte_automationen(home_assistant)}
    assert automationen[installieren.LICHT_AUTOMATION_ID]["triggers"][2] == {
        "trigger": "numeric_state", "entity_id": "sensor.bewegungsmelder_kuche_helligkeit", "above": 30, "id": "hell",
    }


@pytest.mark.usefixtures("kaffeemaschine")
async def test_kein_dunkel_sensor(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home_assistant.states.async_set(LICHT, "off", {"friendly_name": "LED Kaffee"})
    code, _, fehler = await skript(
        home_assistant, client, capsys, "--token", hass_access_token, "--licht", LICHT, "--dunkel"
    )
    assert code == 1
    assert "Kein Helligkeitssensor in Home Assistant gefunden" in fehler
    assert "Geräteklasse „illuminance“ oder Einheit lx" in fehler
    assert "--dunkel <entity_id>" in fehler
    assert gespeicherte_automationen(home_assistant) == []


@pytest.mark.usefixtures("kaffeemaschine")
@pytest.mark.parametrize(
    ("wert", "meldung"),
    [
        ("sensor.gibt_es_nicht", "gibt es in Home Assistant nicht"),
        (LICHT, "aus dem Bereich „sensor“"),
        ("20", "--dunkel-unter 20"),
    ],
)
async def test_angegebener_dunkel_sensor_wird_geprueft(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    capsys: pytest.CaptureFixture[str],
    wert: str,
    meldung: str,
) -> None:
    home_assistant.states.async_set(LICHT, "off", {"friendly_name": "LED Kaffee"})
    code, _, fehler = await skript(
        home_assistant, client, capsys, "--token", hass_access_token, "--licht", LICHT, "--dunkel", wert
    )
    assert code == 1
    assert meldung in fehler
    assert gespeicherte_automationen(home_assistant) == []


@pytest.mark.usefixtures("kaffeemaschine")
async def test_dunkel_schwelle(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """--dunkel-unter setzt die Schwelle, auch mit Komma; sie landet als Zahl in der Automation."""
    home_assistant.states.async_set(LICHT, "off", {"friendly_name": "LED Kaffee"})
    helligkeit(home_assistant, "6")
    code, ausgabe, fehler = await skript(
        home_assistant, client, capsys, "--token", hass_access_token,
        "--licht", LICHT, "--dunkel", HELLIGKEIT, "--dunkel-unter", "5",
    )
    assert code == 0, fehler
    assert "aktuell 6 lx – heller als 5 lx bleibt das Licht aus" in ausgabe
    automationen = {automation["id"]: automation for automation in gespeicherte_automationen(home_assistant)}
    assert automationen[installieren.LICHT_AUTOMATION_ID] == {
        "id": installieren.LICHT_AUTOMATION_ID,
        **installieren.licht_config(KAFFEEMASCHINE, LICHT, HELLIGKEIT, 5),
    }
    assert automationen[installieren.LICHT_AUTOMATION_ID]["triggers"][2]["above"] == 5

    # Zweiter Aufruf nur mit neuer Schwelle: Licht und Sensor werden übernommen.
    code, ausgabe, fehler = await skript(
        home_assistant, client, capsys, "--token", hass_access_token, "--dunkel-unter", "7,5"
    )
    assert code == 0, fehler
    assert "heller als 7.5 lx bleibt das Licht aus" in ausgabe
    automationen = {automation["id"]: automation for automation in gespeicherte_automationen(home_assistant)}
    assert automationen[installieren.LICHT_AUTOMATION_ID]["triggers"][2]["above"] == 7.5


@pytest.mark.usefixtures("kaffeemaschine")
async def test_zweiter_aufruf_uebernimmt_licht_und_dunkel(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Licht, Dunkel-Sensor und Schwelle kommen beim nächsten Aufruf aus der Licht-Automation."""
    home_assistant.states.async_set(LICHT, "off", {"friendly_name": "LED Kaffee"})
    helligkeit(home_assistant, "4")

    def licht_automation() -> dict[str, Any]:
        [automation] = [
            a for a in gespeicherte_automationen(home_assistant) if a["id"] == installieren.LICHT_AUTOMATION_ID
        ]
        return automation

    code, _, fehler = await skript(
        home_assistant, client, capsys, "--token", hass_access_token,
        "--licht", LICHT, "--dunkel", "--dunkel-unter", "10",
    )
    assert code == 0, fehler
    vorher = licht_automation()
    assert vorher["triggers"][2] == {"trigger": "numeric_state", "entity_id": HELLIGKEIT, "above": 10, "id": "hell"}

    # Ohne Optionen: keine Rückfrage, nichts geändert.
    with patch.object(sys.stdin, "isatty", return_value=True), keine_rueckfrage():
        code, ausgabe, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token)
    assert code == 0, fehler
    assert "✓ Die Licht-Automation gibt es schon – Licht, Dunkel-Sensor und Schwelle werden übernommen" in ausgabe
    assert f"✓ Licht an der Maschine: {LICHT}" in ausgabe
    assert f"✓ Dunkel-Sensor: {HELLIGKEIT}" in ausgabe
    assert "heller als 10 lx" in ausgabe
    assert licht_automation() == vorher

    # Nur die Schwelle ändern.
    code, _, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token, "--dunkel-unter", "30")
    assert code == 0, fehler
    assert licht_automation() == {
        "id": installieren.LICHT_AUTOMATION_ID,
        **installieren.licht_config(KAFFEEMASCHINE, LICHT, HELLIGKEIT, 30),
    }

    # Dunkel-Bedingung wieder entfernen.
    code, ausgabe, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token, "--dunkel", "aus")
    assert code == 0, fehler
    assert "Das Licht an der Maschine geht mit ihr an und aus." in ausgabe
    assert licht_automation() == {"id": installieren.LICHT_AUTOMATION_ID, **installieren.licht_config(KAFFEEMASCHINE, LICHT)}

    # Und wieder dazu, mit Standardschwelle.
    with patch.object(sys.stdin, "isatty", return_value=True), keine_rueckfrage():
        code, ausgabe, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token, "--dunkel")
    assert code == 0, fehler
    assert f"✓ Dunkel-Sensor: {HELLIGKEIT}" in ausgabe
    assert "heller als 20 lx" in ausgabe

    code, _, fehler = await skript(
        home_assistant, client, capsys, "--token", hass_access_token, "--dunkel", "aus", "--dunkel-unter", "5"
    )
    assert code == 1
    assert "--dunkel aus und --dunkel-unter passen nicht zusammen" in fehler


@pytest.mark.usefixtures("kaffeemaschine")
async def test_probelauf_bei_helligkeit(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    steckdose: Callable[..., Awaitable[None]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Ist es beim Probelauf hell, bleibt das Licht aus – und das Skript sagt, dass das so gehört."""
    await steckdose()
    helligkeit(home_assistant, "250")
    code, ausgabe, fehler = await skript(
        home_assistant, client, capsys, "--token", hass_access_token,
        "--licht", LICHT, "--dunkel", HELLIGKEIT, "--probelauf",
    )
    assert code == 0, fehler
    assert "✓ Die Kaffeemaschine ist angegangen." in ausgabe
    assert (
        f"ℹ Es ist hell ({HELLIGKEIT}: 250 lx, Licht nur bis 20 lx) – das Licht bleibt aus, so soll es sein."
        in ausgabe
    )
    assert "⚠" not in ausgabe
    assert "✓ Die Kaffeemaschine ist wieder aus" in ausgabe
    assert home_assistant.states.get(KAFFEEMASCHINE).state == "off"
    assert home_assistant.states.get(LICHT).state == "off"


@pytest.mark.usefixtures("kaffeemaschine")
async def test_nur_anzeigen_mit_dunkel(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home_assistant.states.async_set(LICHT, "off", {"friendly_name": "LED Kaffee"})
    helligkeit(home_assistant, "1")
    code, ausgabe, fehler = await skript(
        home_assistant, client, capsys, "--token", hass_access_token, "--licht", LICHT, "--dunkel", "--nur-anzeigen"
    )
    assert code == 0, fehler
    assert '"above": 20' in ausgabe
    assert '"stop": "Es ist hell – das Licht bleibt aus."' in ausgabe
    assert gespeicherte_automationen(home_assistant) == []


# --- Prüfung (--pruefen): warum ist das Licht an oder aus? -------------------


def fenster(stunden_von: int, stunden_bis: int) -> list[str]:
    """Ein Zeitfenster relativ zu jetzt, als Optionen für das Skript."""
    jetzt = datetime.now(BERLIN)  # Home Assistant rechnet in seiner Zeitzone
    von = (jetzt + timedelta(hours=stunden_von)).strftime("%H:%M")
    bis = (jetzt + timedelta(hours=stunden_bis)).strftime("%H:%M")
    return ["--von", von, "--bis", bis]


@pytest.mark.usefixtures("kaffeemaschine")
async def test_pruefen_erklaert_zu_hell(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    steckdose: Callable[..., Awaitable[None]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Bleibt das Licht aus, weil es hell ist, sagt --pruefen das – samt Messwert und letztem Lauf."""
    await steckdose()
    helligkeit(home_assistant, "250")
    code, _, fehler = await skript(
        home_assistant, client, capsys, "--token", hass_access_token, "--licht", LICHT, "--dunkel", HELLIGKEIT
    )
    assert code == 0, fehler
    await maschine(home_assistant, True)
    assert home_assistant.states.get(LICHT).state == "off"

    code, ausgabe, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token, "--pruefen")
    assert code == 0, fehler
    assert "Prüfung – Stand jetzt:" in ausgabe
    assert f"  Kaffeemaschine {KAFFEEMASCHINE}: an (seit " in ausgabe
    assert f"  Licht {LICHT} („LED Kaffee“): aus" in ausgabe
    assert f"  Dunkel-Sensor {HELLIGKEIT}: 250 lx, Grenze 20 lx – zuletzt gemeldet " in ausgabe
    assert "Urteil: Zu hell für das Licht (250 > 20)." in ausgabe
    assert "nur bei Bewegung" not in ausgabe  # der Wert ist frisch
    assert f"Letzte Läufe „{installieren.LICHT_ALIAS}“:" in ausgabe
    assert "  Maschine an → Es ist hell – das Licht bleibt aus (Helligkeit 250 > 20)." in ausgabe
    assert f"Letzte Läufe „{installieren.ALIAS}“:" in ausgabe
    assert len(gespeicherte_automationen(home_assistant)) == 2  # nichts geändert


@pytest.mark.usefixtures("kaffeemaschine")
async def test_pruefen_alter_sensorwert(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    steckdose: Callable[..., Awaitable[None]],
    freezer: FrozenDateTimeFactory,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Ein alter Helligkeitswert bekommt den Hinweis, dass der Melder nur bei Bewegung meldet."""
    await steckdose()
    helligkeit(home_assistant, "53")
    code, _, fehler = await skript(
        home_assistant, client, capsys, "--token", hass_access_token, "--licht", LICHT, "--dunkel", HELLIGKEIT
    )
    assert code == 0, fehler
    freezer.tick(timedelta(minutes=5))
    await maschine(home_assistant, True)
    with patch("installieren.VERALTET_MINUTEN", 1):
        code, ausgabe, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token, "--pruefen")
    assert code == 0, fehler
    assert "(vor 5 Min.)" in ausgabe
    assert "Urteil: Zu hell für das Licht (53 > 20). Der Wert ist 5 Min. alt – der Melder meldet die Helligkeit nur bei Bewegung." in ausgabe


@pytest.mark.usefixtures("kaffeemaschine")
async def test_pruefen_licht_muesste_an_sein(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    steckdose: Callable[..., Awaitable[None]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Ist es dunkel und das Licht trotzdem aus, zeigt --pruefen auf das Gerät."""
    await steckdose()
    helligkeit(home_assistant, "3")
    code, _, fehler = await skript(
        home_assistant, client, capsys, "--token", hass_access_token, "--licht", LICHT, "--dunkel", HELLIGKEIT
    )
    assert code == 0, fehler

    async def ignorieren(self: Steckdose, **kwargs: Any) -> None:
        pass

    with patch.object(Steckdose, "async_turn_on", ignorieren):
        await maschine(home_assistant, True)
    assert home_assistant.states.get(LICHT).state == "off"

    code, ausgabe, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token, "--pruefen")
    assert code == 0, fehler
    assert f"Urteil: Das Licht müsste an sein, ist aber aus. Prüfe in Home Assistant, ob sich {LICHT} von Hand" in ausgabe
    assert "  Maschine an → Licht eingeschaltet." in ausgabe  # die Automation hat es versucht


@pytest.mark.usefixtures("kaffeemaschine")
async def test_pruefen_ohne_automation(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, ausgabe, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token, "--pruefen")
    assert code == 0, fehler
    assert "ist noch nicht eingerichtet" in ausgabe
    assert gespeicherte_automationen(home_assistant) == []


@pytest.mark.usefixtures("kaffeemaschine")
async def test_pruefen_hauptautomation(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Auch die Kaffee-Automation wird erklärt: außerhalb des Zeitfensters, eingeschaltet, schon an."""
    code, _, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token, *fenster(2, 3))
    assert code == 0, fehler
    home_assistant.states.async_set(ALARMANLAGE, "disarmed")
    await home_assistant.async_block_till_done()
    assert home_assistant.states.get(KAFFEEMASCHINE).state == "off"

    code, _, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token, *fenster(-1, 1))
    assert code == 0, fehler
    home_assistant.states.async_set(ALARMANLAGE, "armed_night")
    home_assistant.states.async_set(ALARMANLAGE, "disarmed")
    await home_assistant.async_block_till_done()
    assert home_assistant.states.get(KAFFEEMASCHINE).state == "on"
    home_assistant.states.async_set(ALARMANLAGE, "armed_night")
    home_assistant.states.async_set(ALARMANLAGE, "disarmed")
    await home_assistant.async_block_till_done()

    code, ausgabe, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token, "--pruefen")
    assert code == 0, fehler
    assert "Urteil: Es ist kein Licht an der Maschine eingerichtet (--licht)." in ausgabe
    laeufe = [zeile for zeile in ausgabe.splitlines() if zeile.startswith("  ") and "Alarmanlage → disarmed" in zeile]
    assert [zeile.split(" → ", 1)[1] for zeile in laeufe] == [
        "disarmed → Kaffeemaschine war schon an.",
        "disarmed → Kaffeemaschine eingeschaltet.",
        "disarmed → außerhalb des Zeitfensters.",
    ]


def test_lauf_erklaeren() -> None:
    """Die Läufe aus der Ablaufverfolgung werden zu einem Satz – auch bei Fehlern und lückenhaften Daten."""
    def lauf(trace: dict[str, Any], **extra: Any) -> dict[str, Any]:
        return {"timestamp": {"start": "2026-11-14T16:02:11.123456+00:00"}, "trace": trace, **extra}

    def ausloeser(kennung: str, zustand: str) -> dict[str, Any]:
        return {"trigger/0": [{"changed_variables": {"trigger": {"id": kennung, "to_state": {"state": zustand}}}}]}

    hell = lauf({
        **ausloeser("an", "on"),
        "action/0": [{"result": {"choice": 1}}],
        "action/0/choose/1/conditions/1/entity_id/0": [{"result": {"result": True, "state": 250.0, "wanted_state_above": 20.0}}],
    })
    assert installieren.lauf_erklaeren(hell, "licht").endswith("  Maschine an → Es ist hell – das Licht bleibt aus (Helligkeit 250 > 20).")
    assert installieren.lauf_erklaeren(hell, "licht").startswith("  14.11. ")
    # Traf die Bedingung zu, nennt Home Assistant nur den Messwert – die Schwelle kommt dann von uns.
    hell_ohne_schwelle = lauf({
        **ausloeser("an", "on"),
        "action/0": [{"result": {"choice": 1}}],
        "action/0/choose/1/conditions/1/entity_id/0": [{"result": {"result": True, "state": 250.0}}],
    })
    assert installieren.lauf_erklaeren(hell_ohne_schwelle, "licht", 20).endswith("(Helligkeit 250 > 20).")
    assert installieren.lauf_erklaeren(hell_ohne_schwelle, "licht").endswith("das Licht bleibt aus.")
    dunkel = lauf({**ausloeser("dunkel", "3.0"), "action/0": [{"result": {"choice": 2}}]})
    assert installieren.lauf_erklaeren(dunkel, "licht").endswith("  Helligkeit 3.0 (dunkel) → Licht eingeschaltet.")
    aus = lauf({**ausloeser("aus", "off"), "action/0": [{"result": {"choice": 0}}]})
    assert installieren.lauf_erklaeren(aus, "licht").endswith("  Maschine aus → Licht ausgeschaltet.")
    einfach = lauf({**ausloeser("an", "on"), "action/0": [{"result": {"choice": "then"}}]})
    assert installieren.lauf_erklaeren(einfach, "licht").endswith("  Maschine an → Licht eingeschaltet.")
    nichts = lauf({**ausloeser("hell", "80")}, trigger="numeric state of sensor.x")
    assert installieren.lauf_erklaeren(nichts, "licht").endswith("  Helligkeit 80 (hell) → nichts zu tun (Maschine aus).")
    kaputt = lauf({**ausloeser("an", "on"), "action/0": [{"result": {"choice": 2}}]}, error="Dienst nicht gefunden", script_execution="error")
    assert installieren.lauf_erklaeren(kaputt, "licht").endswith("Licht eingeschaltet – Fehler: Dienst nicht gefunden.")
    leer = {"timestamp": {}, "trace": {}, "trigger": "state of sensor.alarm"}
    assert installieren.lauf_erklaeren(leer, "kaffee") == "  unbekannte Zeit  state of sensor.alarm → Bedingung nicht erfüllt."
    zeitfenster = lauf({**ausloeser(None, "disarmed"), "condition/0": [{"result": {"result": False}}]})
    assert installieren.lauf_erklaeren(zeitfenster, "kaffee").endswith("  Alarmanlage → disarmed → außerhalb des Zeitfensters.")
    schief = lauf({**ausloeser(None, "disarmed"), "action/0": [{"error": "x"}]}, error="Home Connect: 401", script_execution="error")
    assert installieren.lauf_erklaeren(schief, "kaffee").endswith("  Alarmanlage → disarmed → Einschalten fehlgeschlagen: Home Connect: 401.")


@pytest.mark.parametrize(
    ("minuten", "erwartet"),
    [(0, "vor 0 Min."), (5, "vor 5 Min."), (90, "vor 1 Std. 30 Min."), (120, "vor 2 Std."), (1440, "vor 1 Tag"), (3000, "vor 2 Tagen")],
)
def test_alter_text(minuten: int, erwartet: str) -> None:
    assert installieren.alter_text(minuten) == erwartet


def test_zeit_lesen() -> None:
    zeit = installieren.zeit_lesen("2026-11-14T16:02:11.1234567+00:00")  # 7 Nachkommastellen, wie sie vorkommen können
    assert zeit is not None and zeit.utcoffset() is not None
    assert installieren.zeit_lesen("2026-11-14T16:02:11Z").hour == installieren.zeit_lesen("2026-11-14T16:02:11+00:00").hour
    assert installieren.zeit_lesen("gestern") is None and installieren.zeit_lesen(None) is None


# --- Kleinkram ---------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "sensor.projekt_nas_volume_1_durchschnittliche_festplattentemperatur",  # „latte“
        "sensor.hm_wds30_ot2_sm_2_ueq1925063_temperatur_ch1",  # „eq19…“
        "HM-WDS100-C6-O_MEQ0655167",
        "switch.steckdose_flur",
        "sensor.milkyway_helligkeit",
    ],
)
def test_keine_kaffeemaschine_erkannt(text: str) -> None:
    """Zufällige Buchstabenfolgen wie „Festplatte“ oder Seriennummern sind keine Kaffeemaschine."""
    assert not installieren.KAFFEEMASCHINE.search(text)


@pytest.mark.parametrize(
    "text",
    [
        "Kaffeevollautomat",
        "switch.kaffeemaschine_power",
        "sensor.kueche_coffee_counter",
        "binary_sensor.buro_bean_container_empty",
        "Bohnenbehälter leer",
        "EQ.9 plus",
        "switch.eq9_power",
        "sensor.latte_macchiato_counter",
        "Milchbehälter",
    ],
)
def test_kaffeemaschine_erkannt(text: str) -> None:
    assert installieren.KAFFEEMASCHINE.search(text)


def test_gleiche_automation_wie_die_yaml_variante() -> None:
    """Das Skript richtet exakt die Automation aus beispiele/automation_ohne_blueprint.yaml ein."""
    erwartet = yaml.safe_load(AUTOMATION_OHNE_BLUEPRINT.read_text(encoding="utf-8"))
    assert installieren.automation_config(ALARMANLAGE, KAFFEEMASCHINE, "05:00:00", "09:00:00") == erwartet


@pytest.mark.parametrize(
    ("eingabe", "erwartet"),
    [("5:00", "05:00:00"), ("05:00", "05:00:00"), ("09:00:00", "09:00:00"), (" 23:59 ", "23:59:00")],
)
def test_uhrzeit(eingabe: str, erwartet: str) -> None:
    assert installieren.uhrzeit(eingabe) == erwartet


@pytest.mark.parametrize("eingabe", ["24:00", "5", "5:60", "morgens"])
def test_ungueltige_uhrzeit(eingabe: str) -> None:
    with pytest.raises(Exception, match="Uhrzeit"):
        installieren.uhrzeit(eingabe)


@pytest.mark.parametrize(
    ("eingabe", "erwartet"),
    [
        ("homeassistant.local:8123", "http://homeassistant.local:8123"),
        ("https://xyz.ui.nabu.casa/", "https://xyz.ui.nabu.casa"),
        (" http://192.168.178.20:8123 ", "http://192.168.178.20:8123"),
    ],
)
def test_url_bereinigen(eingabe: str, erwartet: str) -> None:
    assert installieren.url_bereinigen(eingabe) == erwartet


def test_licht_uebernehmen_ist_nachsichtig() -> None:
    """Auch eine bearbeitete Licht-Automation liefert, was noch lesbar ist."""
    mit = installieren.licht_config(KAFFEEMASCHINE, LICHT, HELLIGKEIT, 12.5)
    assert installieren.licht_uebernehmen(mit) == {"licht": LICHT, "dunkel": HELLIGKEIT, "dunkel_unter": 12.5}
    assert installieren.licht_uebernehmen(installieren.licht_config(KAFFEEMASCHINE, LICHT)) == {"licht": LICHT}
    mit["actions"][0]["choose"][1]["conditions"][1]["above"] = "20"  # von Hand: Text statt Zahl
    assert installieren.licht_uebernehmen(mit) == {"licht": LICHT}
    assert installieren.licht_uebernehmen({"actions": "kaputt"}) == {}
    assert installieren.licht_uebernehmen({}) == {}


@pytest.mark.parametrize(
    "text",
    [
        "sensor.bewegungsmelder_kuche_beleuchtungsstarke",
        "Beleuchtungsstärke",
        "sensor.hmip_smo_illumination",
        "sensor.hue_motion_light_level",
        "sensor.flur_brightness",
        "Helligkeit Küche",
        "sensor.garten_lux",
    ],
)
def test_helligkeitswoerter(text: str) -> None:
    assert installieren.HELLIGKEIT_WOERTER.search(text)


@pytest.mark.parametrize("text", ["sensor.kuche_temperatur", "sensor.luxemburg_wetter", "switch.led_kaffee"])
def test_keine_helligkeitswoerter(text: str) -> None:
    assert not installieren.HELLIGKEIT_WOERTER.search(text)


def test_kandidaten_licht_sortierung() -> None:
    """Kaffee-Bezug zuerst, verfügbare vor nicht verfügbaren, neu vor alt – Konrad und die CCU nie."""
    from types import SimpleNamespace

    geraete = {"hc": {"id": "hc"}, "ccu": {"id": "ccu"}, "psm": {"id": "psm", "manufacturer": "eQ-3", "model": "HMIP-PSM"}}
    entitaeten = {
        "switch.konrad_einschalter": {"entity_id": "switch.konrad_einschalter", "device_id": "hc", "created_at": 900},
        "switch.raspberrymatic_p_kaffee": {"entity_id": "switch.raspberrymatic_p_kaffee", "device_id": "ccu", "created_at": 900},
        "switch.led_kaffee": {"entity_id": "switch.led_kaffee", "device_id": "psm", "created_at": 100},
        "switch.zwischenschalter_kaffee": {"entity_id": "switch.zwischenschalter_kaffee", "created_at": 200},
        "switch.kaffee_alt": {"entity_id": "switch.kaffee_alt", "created_at": 300},
    }
    register = SimpleNamespace(
        entitaeten=entitaeten,
        geraete=geraete,
        ist_home_connect=lambda geraet: geraet["id"] == "hc",
        ist_gross=lambda geraet: geraet["id"] == "ccu",
    )

    def zustand(entity_id: str, state: str, name: str) -> dict[str, Any]:
        return {"entity_id": entity_id, "state": state, "attributes": {"friendly_name": name}}

    zustaende = {
        "switch.konrad_einschalter": zustand("switch.konrad_einschalter", "off", "Konrad Einschalter"),
        "switch.raspberrymatic_p_kaffee": zustand("switch.raspberrymatic_p_kaffee", "off", "Kaffee am Morgen"),
        "switch.led_kaffee": zustand("switch.led_kaffee", "off", "LED Kaffee"),
        "switch.zwischenschalter_kaffee": zustand("switch.zwischenschalter_kaffee", "off", "Zwischenschalter Kaffee"),
        "switch.kaffee_alt": zustand("switch.kaffee_alt", "unavailable", "Kaffee alt"),
        "light.flur": zustand("light.flur", "on", "Flur"),
        "sensor.kaffee_zaehler": zustand("sensor.kaffee_zaehler", "5", "Kaffee Zähler"),
    }
    assert installieren.kandidaten_licht(register, zustaende, "switch.konrad_einschalter") == [
        ("switch.zwischenschalter_kaffee", "„Zwischenschalter Kaffee“, aus, angelegt 01.01.1970"),
        ("switch.led_kaffee", "„LED Kaffee“, eQ-3 HMIP-PSM, aus, angelegt 01.01.1970"),
        ("switch.kaffee_alt", "„Kaffee alt“, nicht verfügbar, angelegt 01.01.1970"),
    ]
    # Ohne Kaffee-Bezug: erst, was nach Licht klingt; sonst alle.
    for entity_id in ("switch.led_kaffee", "switch.zwischenschalter_kaffee", "switch.kaffee_alt"):
        del zustaende[entity_id]
    assert installieren.kandidaten_licht(register, zustaende, "switch.konrad_einschalter") == [
        ("light.flur", "„Flur“, an")
    ]
    zustaende["light.flur"]["attributes"]["friendly_name"] = "Flur"
    zustaende["switch.pumpe"] = zustand("switch.pumpe", "off", "Pumpe")
    assert [e for e, _ in installieren.kandidaten_licht(register, zustaende)] == ["light.flur"]
    del zustaende["light.flur"]
    assert [e for e, _ in installieren.kandidaten_licht(register, zustaende)] == ["switch.pumpe"]
    # Ein frisch angelegtes Gerät wird als „neu angelegt“ beschrieben.
    import time

    entitaeten["switch.pumpe"] = {"entity_id": "switch.pumpe", "created_at": time.time() - 3600}
    [(_, beschreibung)] = installieren.kandidaten_licht(register, zustaende)
    assert beschreibung.startswith("„Pumpe“, aus, neu angelegt am ")


def test_deaktivierte_helligkeitssensoren_kueche_zuerst() -> None:
    """Aus dem Register: nur deaktivierte Sensoren mit Helligkeits-Namen, Küche vor Flur, Nebenwerte zuletzt."""
    from types import SimpleNamespace

    def eintrag(entity_id: str, name: str = "", deaktiviert: bool = True) -> dict[str, Any]:
        return {"entity_id": entity_id, "original_name": name, "disabled_by": "integration" if deaktiviert else None}

    register = SimpleNamespace(
        entitaeten={
            e["entity_id"]: e
            for e in (
                eintrag("sensor.flur_og_bwm_beleuchtungsstarke", "Beleuchtungsstärke"),
                eintrag("sensor.bewegungsmelder_kuche_average_illumination", "Average Illumination"),
                eintrag("sensor.bewegungsmelder_kuche_beleuchtungsstarke", "Beleuchtungsstärke"),
                eintrag("sensor.kuche_temperatur", "Temperatur"),
                eintrag("switch.kuche_beleuchtung", "Beleuchtung"),
                eintrag("sensor.terrasse_beleuchtungsstarke", "Beleuchtungsstärke", deaktiviert=False),
            )
        },
        entitaetsname=installieren.Register.entitaetsname,
    )
    assert installieren.deaktivierte_helligkeitssensoren(register) == [
        "sensor.bewegungsmelder_kuche_beleuchtungsstarke",
        "sensor.bewegungsmelder_kuche_average_illumination",
        "sensor.flur_og_bwm_beleuchtungsstarke",
    ]


@pytest.mark.parametrize(
    ("eingabe", "erwartet"),
    [("20", 20), ("20.5", 20.5), ("7,5", 7.5), ("20 lx", 20), ("0", 0), (" 15 Lux ", 15)],
)
def test_lux(eingabe: str, erwartet: "int | float") -> None:
    assert installieren.lux(eingabe) == erwartet
    assert type(installieren.lux(eingabe)) is type(erwartet)  # 20, nicht 20.0 – sonst stünde 20.0 in der Automation


@pytest.mark.parametrize("eingabe", ["dunkel", "-5", "", "nan", "inf", "sensor.x"])
def test_ungueltiger_lux(eingabe: str) -> None:
    with pytest.raises(Exception, match="Lux"):
        installieren.lux(eingabe)


# --- Dashboard für die Kaffeemaschine (--getraenke) --------------------------

KAFFEE_DASHBOARD = REPO / "beispiele" / "kaffee_dashboard.yaml"
KAFFEE_SKRIPTE = REPO / "beispiele" / "kaffee_skripte.yaml"
AKTIV = "select.kaffeevollautomat_aktives_programm"
GEWAEHLT = "select.kaffeevollautomat_ausgewahltes_programm"
BOHNENMENGE = "select.kaffeevollautomat_bohnenmenge"
FUELLMENGE = "number.kaffeevollautomat_fullmenge"
MEHRERE_GETRAENKE = "switch.kaffeevollautomat_mehrere_getranke"
WASSERTANK = "sensor.kaffeevollautomat_wassertank_leer"
GETRAENK = "input_select.kaffee_getrank"
STAERKE = "input_select.kaffee_starke"
MENGE = "input_number.kaffee_menge"
DOPPELT = "input_boolean.kaffee_doppelt"
JENS_1 = "input_text.lieblingsgetrank_jens_1"
JENS_1_DATEN = "input_text.lieblingsgetrank_jens_1_daten"
CAPPUCCINO = installieren.PROGRAMM_PRAEFIX + "beverage_cappuccino"
ESPRESSO = installieren.PROGRAMM_PRAEFIX + "beverage_espresso"
STARK = installieren.ENUM_PRAEFIX + "bean_amount_strong"
# Konrad meldet 33 Getränke – ohne die beiden Cold-Brew-Programme neuerer Modelle.
KONRAD_PROGRAMME = [installieren.PROGRAMM_PRAEFIX + k for k in list(installieren.GETRAENKE_NAMEN)[:33]]
BOHNENMENGEN = [f"{installieren.ENUM_PRAEFIX}bean_amount_{endung}" for _, endung in installieren.STAERKEN]


class Konrad:
    """Der Zustand der Kaffeemaschine hinter ihren Home-Connect-Entitäten.

    ``fernstart``: ob die Maschine Fernstart erlaubt. ``programme_erst_wenn_an``:
    die Getränkeliste ist erst bekannt, wenn die Maschine an ist (so, als wäre sie
    mit Home Assistant noch nie an gewesen).
    """

    def __init__(self, fernstart: bool = True, programme_erst_wenn_an: bool = False) -> None:
        self.an = False
        self.laeuft = False
        self.gewaehlt: str | None = None
        self.aktiv: str | None = None
        self.fernstart = fernstart
        self.programme_erst_wenn_an = programme_erst_wenn_an
        self.aufrufe: list[tuple[str, dict[str, Any]]] = []  # Aufrufe der Dienste home_connect.*
        self.entitaeten: list[Entity] = []  # die gerade in Home Assistant geladenen

    @property
    def programme(self) -> list[str]:
        return [] if self.programme_erst_wenn_an and not self.an else KONRAD_PROGRAMME

    def aktualisieren(self) -> None:
        for entitaet in list(self.entitaeten):
            entitaet.async_write_ha_state()


class KonradEntitaet(Entity):
    """Gemeinsames aller Entitäten der nachgebildeten Kaffeemaschine: Gerät, Name, translation_key."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, konrad: Konrad, name: str, schluessel: str) -> None:
        self.konrad = konrad
        self.schluessel = schluessel
        self._attr_name = name
        self._attr_translation_key = schluessel
        self._attr_unique_id = f"Kaffeevollautomat-{schluessel}"
        self._attr_device_info = DeviceInfo(
            identifiers={(HOME_CONNECT, "Kaffeevollautomat")},
            name="Kaffeevollautomat",
            manufacturer="SIEMENS",
            model="TQ903D03",
        )

    async def async_added_to_hass(self) -> None:
        self.konrad.entitaeten.append(self)

    async def async_will_remove_from_hass(self) -> None:
        self.konrad.entitaeten.remove(self)


class KonradSchalter(KonradEntitaet, SwitchEntity):
    """Einschalter, Kindersicherung, Tassenwärmer und die Option „Mehrere Getränke“."""

    def __init__(self, konrad: Konrad, name: str, schluessel: str) -> None:
        super().__init__(konrad, name, schluessel)
        self._an = False

    @property
    def is_on(self) -> bool:
        return self.konrad.an if self.schluessel == "power" else self._an

    @property
    def available(self) -> bool:
        return self.konrad.an if self.schluessel == "multiple_beverages" else True

    async def async_turn_on(self, **kwargs: Any) -> None:
        if self.schluessel == "power":
            self.konrad.an = True
        else:
            self._an = True
        self.konrad.aktualisieren()

    async def async_turn_off(self, **kwargs: Any) -> None:
        if self.schluessel == "power":
            self.konrad.an = False
            self.konrad.laeuft = False
        else:
            self._an = False
        self.konrad.aktualisieren()


class KonradAuswahl(KonradEntitaet, SelectEntity):
    """Aktives/ausgewähltes Programm und die Optionen mit Auswahlwerten (Bohnenmenge …)."""

    def __init__(self, konrad: Konrad, name: str, schluessel: str, optionen: list[str] | None = None) -> None:
        super().__init__(konrad, name, schluessel)
        self._optionen = optionen
        self._gewaehlt: str | None = None

    @property
    def options(self) -> list[str]:
        return list(self._optionen) if self._optionen is not None else self.konrad.programme

    @property
    def available(self) -> bool:
        return True if self._optionen is None else self.konrad.an  # Optionen gibt es nur bei laufender Maschine

    @property
    def current_option(self) -> str | None:
        if self.schluessel == "active_program":
            return self.konrad.aktiv if self.konrad.laeuft else None
        if self.schluessel == "selected_program":
            return self.konrad.gewaehlt
        return self._gewaehlt

    async def async_select_option(self, option: str) -> None:
        if self.schluessel == "active_program":
            self.konrad.aktiv, self.konrad.laeuft = option, True
        elif self.schluessel == "selected_program":
            self.konrad.gewaehlt = option
        else:
            self._gewaehlt = option
        self.konrad.aktualisieren()


class KonradZahl(KonradEntitaet, NumberEntity):
    """Die Füllmenge – mit dem Bereich des ausgewählten Getränks (hier 35–300 ml)."""

    _attr_native_min_value = 35
    _attr_native_max_value = 300
    _attr_native_step = 5
    _attr_native_unit_of_measurement = "ml"
    _attr_native_value = 120

    @property
    def available(self) -> bool:
        return self.konrad.an

    async def async_set_native_value(self, value: float) -> None:
        self._attr_native_value = value
        self.konrad.aktualisieren()


class KonradSensor(KonradEntitaet, SensorEntity):
    """Betriebszustand, Fortschritt, Zähler und Wartungshinweise (letztere ab Werk deaktiviert)."""

    def __init__(
        self, konrad: Konrad, name: str, schluessel: str, wert: Any = None, deaktiviert: bool = False
    ) -> None:
        super().__init__(konrad, name, schluessel)
        self._wert = wert
        self._attr_entity_registry_enabled_default = not deaktiviert

    @property
    def native_value(self) -> Any:
        if self.schluessel == "operation_state":
            return "inactive" if not self.konrad.an else ("run" if self.konrad.laeuft else "ready")
        return self._wert


class KonradFernstart(KonradEntitaet, BinarySensorEntity):
    @property
    def is_on(self) -> bool:
        return self.konrad.fernstart


class KonradTaste(KonradEntitaet, ButtonEntity):
    async def async_press(self) -> None:
        self.konrad.laeuft = False
        self.konrad.aktualisieren()


def konrad_entitaeten(konrad: Konrad) -> dict[str, list[Entity]]:
    """Alle Entitäten der nachgebildeten Kaffeemaschine je Plattform – mit deutschen Namen wie in Home Assistant."""
    return {
        "switch": [
            KonradSchalter(konrad, "Einschalter", "power"),
            KonradSchalter(konrad, "Kindersicherung", "child_lock"),
            KonradSchalter(konrad, "Tassenwärmer", "cup_warmer"),
            KonradSchalter(konrad, "Mehrere Getränke", "multiple_beverages"),
        ],
        "select": [
            KonradAuswahl(konrad, "Aktives Programm", "active_program"),
            KonradAuswahl(konrad, "Ausgewähltes Programm", "selected_program"),
            KonradAuswahl(konrad, "Bohnenmenge", "bean_amount", BOHNENMENGEN),
            KonradAuswahl(
                konrad,
                "Kaffee-Temperatur",
                "coffee_temperature",
                [f"{installieren.ENUM_PRAEFIX}coffee_temperature_{e}" for _, e in installieren.TEMPERATUREN],
            ),
            KonradAuswahl(
                konrad,
                "Kaffee-Milch-Verhältnis",
                "coffee_milk_ratio",
                [f"{installieren.ENUM_PRAEFIX}coffee_milk_ratio_{e}" for _, e in installieren.MILCHANTEILE],
            ),
            KonradAuswahl(
                konrad,
                "Durchflussrate",
                "flow_rate",
                [f"{installieren.ENUM_PRAEFIX}flow_rate_{e}" for _, e in installieren.INTENSITAETEN],
            ),
        ],
        "number": [KonradZahl(konrad, "Füllmenge", "fill_quantity")],
        "sensor": [
            KonradSensor(konrad, "Betriebszustand", "operation_state"),
            KonradSensor(konrad, "Programm-Fortschritt", "program_progress", 0),
            KonradSensor(konrad, "Programm-Endzeit", "program_finish_time"),
            KonradSensor(konrad, "Kaffees", "coffee_counter", 1234),
            KonradSensor(konrad, "Wassertank leer", "water_tank_empty", "off", deaktiviert=True),
            KonradSensor(konrad, "Tropfschale voll", "drip_tray_full", "off", deaktiviert=True),
        ],
        "binary_sensor": [KonradFernstart(konrad, "Fernstart", "remote_start")],
        "button": [KonradTaste(konrad, "Programm stoppen", "stop_program")],
    }


def konrad_dienste(hass: HomeAssistant, konrad: Konrad) -> None:
    """Die Dienste home_connect.set_program_and_options und start_selected_program – sie merken sich ihre Aufrufe."""

    async def programm_setzen(call: ServiceCall) -> None:
        konrad.aufrufe.append(("set_program_and_options", dict(call.data)))
        if call.data.get("affects_to") == "selected_program":
            konrad.gewaehlt = call.data["program"]
        else:
            konrad.aktiv, konrad.laeuft = call.data["program"], True
        konrad.aktualisieren()

    async def starten(call: ServiceCall) -> None:
        konrad.aufrufe.append(("start_selected_program", dict(call.data)))
        konrad.aktiv, konrad.laeuft = konrad.gewaehlt, True
        konrad.aktualisieren()

    hass.services.async_register(HOME_CONNECT, "set_program_and_options", programm_setzen)
    hass.services.async_register(HOME_CONNECT, "start_selected_program", starten)


@pytest.fixture
async def konrad(home_assistant: HomeAssistant, home_connect: HomeConnectEinrichten) -> Konrad:
    """Die Kaffeemaschine mit allen Entitäten der Home-Connect-Integration, ausgeschaltet."""
    maschine = Konrad()
    await home_connect({**KAFFEEVOLLAUTOMAT, **GESCHIRRSPUELER_GERAET}, konrad=maschine)
    assert home_assistant.states.get(KAFFEEMASCHINE).state == "off"
    assert home_assistant.states.get(AKTIV).attributes["options"] == KONRAD_PROGRAMME
    assert home_assistant.states.get(WASSERTANK) is None  # ab Werk deaktiviert
    return maschine


@contextmanager
def schnell() -> Iterator[None]:
    """Keine Wartepausen im Skript und im Ablauf – die Nachbildung antwortet sofort."""
    with (
        patch.object(installieren, "OPTIONEN_PAUSE", 0),
        patch.object(installieren, "VORBEREITUNG_PAUSE", 0),
        sofort_neuladen(),
    ):
        yield


async def dashboard_einrichten(
    hass: HomeAssistant, client: TestClient, capsys: pytest.CaptureFixture[str], token: str, *argv: str
) -> tuple[int, str, str]:
    """Führt installieren.py --getraenke aus."""
    with schnell():
        return await skript(hass, client, capsys, "--token", token, "--getraenke", *argv)


async def ws_befehl(hass_ws_client: WebSocketGenerator, hass: HomeAssistant, **nachricht: Any) -> Any:
    ws = await hass_ws_client(hass)
    await ws.send_json({"id": 1, **nachricht})
    antwort = await ws.receive_json()
    assert antwort["success"], antwort
    return antwort["result"]


def geraete_id(hass: HomeAssistant) -> str:
    """Die Geräte-ID der Kaffeemaschine, wie home_connect.set_program_and_options sie braucht."""
    eintrag = er.async_get(hass).async_get(KAFFEEMASCHINE)
    assert eintrag is not None and eintrag.device_id
    return eintrag.device_id


async def dienst(hass: HomeAssistant, domain: str, name: str, **daten: Any) -> None:
    await hass.services.async_call(domain, name, daten, blocking=True)
    await hass.async_block_till_done()


async def zusammenstellen(hass: HomeAssistant, getraenk: str, staerke: str, menge: float, doppelt: bool) -> None:
    """Wie auf dem Dashboard: Getränk, Stärke, Menge und Doppelt einstellen."""
    await dienst(hass, "input_select", "select_option", entity_id=GETRAENK, option=getraenk)
    await dienst(hass, "input_select", "select_option", entity_id=STAERKE, option=staerke)
    await dienst(hass, "input_number", "set_value", entity_id=MENGE, value=menge)
    await dienst(hass, "input_boolean", "turn_on" if doppelt else "turn_off", entity_id=DOPPELT)


async def test_dashboard_wird_angelegt_und_bereitet_zu(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    hass_ws_client: WebSocketGenerator,
    konrad: Konrad,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """--getraenke legt Helfer, Skripte und das Dashboard an; „Jetzt zubereiten“ schaltet ein, wählt, stellt ein, startet."""
    code, ausgabe, fehler = await dashboard_einrichten(
        home_assistant, client, capsys, hass_access_token, "--personen", "Jens,Nicole"
    )
    assert code == 0, fehler
    assert f"✓ Kaffeemaschine: {KAFFEEMASCHINE}" in ausgabe
    assert "✓ Kaffeemaschine „Kaffeevollautomat“: 19 Entitäten, davon 16 fürs Dashboard" in ausgabe
    assert f"✓ 2 Wartungshinweise/Zähler aktiviert: {WASSERTANK.replace('wassertank_leer', 'tropfschale_voll')}, {WASSERTANK}" in ausgabe
    assert "✓ 33 Getränke, 3 Wartungshinweise und Zähler" in ausgabe
    assert "✓ 19 Helfer angelegt bzw. aktualisiert" in ausgabe
    assert "✓ 3 Skripte angelegt bzw. aktualisiert: script.kaffee_zubereiten, script.lieblingsgetraenk_speichern, script.lieblingsgetraenk_zubereiten" in ausgabe
    assert "✓ Dashboard „Kaffeevollautomat“ angelegt: http://" in ausgabe
    assert "/kaffee-konrad" in ausgabe
    assert "3 Plätzen für Jens, 3 Plätzen für Nicole" in ausgabe
    assert "ist wieder ausgeschaltet" not in ausgabe  # die Maschine war aus und blieb aus

    # Helfer
    getraenk = home_assistant.states.get(GETRAENK)
    assert getraenk.attributes["options"][:3] == ["Espresso", "Espresso Doppio", "Caffè Crema"]  # wie am Display
    assert len(getraenk.attributes["options"]) == 33
    assert home_assistant.states.get(STAERKE).attributes["options"][:2] == [installieren.WIE_MASCHINE, "sehr mild"]
    assert home_assistant.states.get("input_select.kaffee_temperatur").attributes["options"][1] == "88 °C"
    assert home_assistant.states.get("input_select.kaffee_milchanteil").attributes["options"][-1] == "90 %"
    assert home_assistant.states.get("input_select.kaffee_intensitat").attributes["options"] == [
        installieren.WIE_MASCHINE, "Normal", "Intensiv", "Intensiv+"
    ]
    assert home_assistant.states.get("input_select.kaffee_bohnenbehalter") is None  # hat Konrad nicht
    assert home_assistant.states.get(MENGE).attributes["max"] == 500
    assert home_assistant.states.get(DOPPELT).state == "off"
    assert home_assistant.states.get(JENS_1).state == installieren.PLATZ_FREI
    assert home_assistant.states.get(JENS_1_DATEN).state == "unknown"  # noch nichts gespeichert
    assert home_assistant.states.get("input_text.lieblingsgetrank_nicole_3").state == installieren.PLATZ_FREI
    assert home_assistant.states.get("input_text.lieblingsgetrank_nicole_4") is None
    # Wartungshinweise sind jetzt aktiv
    assert er.async_get(home_assistant).async_get(WASSERTANK).disabled_by is None
    assert home_assistant.states.get(WASSERTANK).state == "off"

    # Skripte
    for kennung in (installieren.SKRIPT_ZUBEREITEN, installieren.SKRIPT_SPEICHERN, installieren.SKRIPT_LIEBLING):
        assert home_assistant.states.get(f"script.{kennung}").state == "off", kennung
    gespeichert = yaml.safe_load(Path(home_assistant.config.path("scripts.yaml")).read_text(encoding="utf-8"))
    assert set(gespeichert) == {installieren.SKRIPT_ZUBEREITEN, installieren.SKRIPT_SPEICHERN, installieren.SKRIPT_LIEBLING}
    zubereiten = gespeichert[installieren.SKRIPT_ZUBEREITEN]
    assert zubereiten["fields"]["getraenk"]["selector"]["select"]["options"][5] == "Cappuccino"
    assert "platz" not in zubereiten["fields"]
    assert zubereiten["sequence"][-1] == {
        "action": "home_connect.start_selected_program",
        "data": {"device_id": geraete_id(home_assistant)},
    }

    # Dashboard
    [dashboard] = await ws_befehl(hass_ws_client, home_assistant, type="lovelace/dashboards/list")
    assert dashboard["url_path"] == installieren.DASHBOARD_URL
    assert dashboard["title"] == "Kaffeevollautomat"
    assert dashboard["icon"] == "mdi:coffee"
    assert dashboard["show_in_sidebar"] is True
    config = await ws_befehl(hass_ws_client, home_assistant, type="lovelace/config", url_path=installieren.DASHBOARD_URL)
    [ansicht] = config["views"]
    assert ansicht["type"] == "sections"
    # Ganz oben die Zeichnung der Maschine je Betriebszustand, mit dem Gerätenamen darin.
    assert ansicht["sections"][0]["column_span"] == 3
    [kopf] = ansicht["sections"][0]["cards"]
    assert kopf["type"] == "picture-elements"
    zeichnung = kopf["elements"][0]
    assert zeichnung["entity"] == "sensor.kaffeevollautomat_betriebszustand"
    svg = base64.b64decode(zeichnung["state_image"]["run"].split(",", 1)[1]).decode("utf-8")
    assert ">Kaffeevollautomat<" in svg and ">Brüht …<" in svg
    assert kopf["elements"][1]["entity"] == KAFFEEMASCHINE  # die Ein/Aus-Taste der Zeichnung schaltet
    assert {e["elements"][0].get("icon") for e in kopf["elements"] if e["type"] == "conditional"} == {
        None, "mdi:water-alert", "mdi:tray-alert"
    }
    # Drei etwa gleich hohe Abschnitte unter dem Bild – keine Leerflächen in der Spaltenansicht.
    assert len(ansicht["sections"]) == 4
    ueberschriften = [[k["heading"] for k in a["cards"] if k["type"] == "heading"] for a in ansicht["sections"][1:]]
    assert ueberschriften == [
        ["Lieblingsgetränke", "Jens", "Nicole", "Getränk zusammenstellen"], ["Kaffeevollautomat"], ["Wartung", "Zähler"]
    ]
    links = ansicht["sections"][1]["cards"]
    assert links[1]["heading_style"] == "subtitle"
    assert [karte["entity"] for karte in links[2:5]] == [JENS_1, "input_text.lieblingsgetrank_jens_2", "input_text.lieblingsgetrank_jens_3"]
    assert links[2]["tap_action"]["perform_action"] == "script.lieblingsgetraenk_zubereiten"
    assert links[2]["tap_action"]["data"] == {"platz": "jens_1"}
    assert links[2]["hold_action"]["perform_action"] == "script.lieblingsgetraenk_speichern"
    assert links[6]["entity"] == "input_text.lieblingsgetrank_nicole_1"
    assert [karte["type"] for karte in links[9:12]] == ["markdown", "heading", "tile"]  # Hinweis, dann Zusammenstellen
    assert links[11]["entity"] == GETRAENK
    direkt = ansicht["sections"][2]["cards"]
    assert direkt[1]["entity"] == KAFFEEMASCHINE
    assert {karte.get("entity") for karte in direkt} >= {AKTIV, GEWAEHLT, BOHNENMENGE, FUELLMENGE, MEHRERE_GETRAENKE,
                                                          "switch.kaffeevollautomat_kindersicherung",
                                                          "switch.kaffeevollautomat_tassenwarmer",
                                                          "sensor.kaffeevollautomat_betriebszustand",
                                                          "sensor.kaffeevollautomat_programm_fortschritt"}
    pflege = ansicht["sections"][3]["cards"]
    assert [(karte["entity"], karte["name"]) for karte in pflege[1:3]] == [
        (WASSERTANK.replace("wassertank_leer", "tropfschale_voll"), "Tropfschale voll"),
        (WASSERTANK, "Wassertank leer"),
    ]
    assert "visibility" not in pflege[1] and "visibility" not in pflege[2]  # die drei Alltagshinweise immer
    assert pflege[3]["heading"] == "Zähler"
    assert pflege[4] == {
        "type": "tile", "entity": "sensor.kaffeevollautomat_kaffees", "name": "Kaffees", "icon": "mdi:counter", "color": "brown",
    }
    assert [badge["entity"] for badge in ansicht["badges"]] == [
        "sensor.kaffeevollautomat_betriebszustand", KAFFEEMASCHINE,
        WASSERTANK.replace("wassertank_leer", "tropfschale_voll"), WASSERTANK,
    ]

    # „Jetzt zubereiten“: Cappuccino, stark, 500 ml (mehr als die Maschine zulässt), doppelt – Maschine ist aus.
    await zusammenstellen(home_assistant, "Cappuccino", "stark", 500, True)
    await dienst(home_assistant, "script", installieren.SKRIPT_ZUBEREITEN)
    assert home_assistant.states.get(KAFFEEMASCHINE).state == "on"
    assert konrad.aufrufe[0][0] == "set_program_and_options"
    assert konrad.aufrufe[0][1]["affects_to"] == "selected_program"
    assert konrad.aufrufe[0][1]["program"] == CAPPUCCINO
    assert konrad.aufrufe[-1][0] == "start_selected_program"
    assert len(konrad.aufrufe) == 2
    assert home_assistant.states.get(GEWAEHLT).state == CAPPUCCINO
    assert home_assistant.states.get(BOHNENMENGE).state == STARK
    assert float(home_assistant.states.get(FUELLMENGE).state) == 300  # auf das Maximum des Getränks begrenzt
    assert home_assistant.states.get(MEHRERE_GETRAENKE).state == "on"
    assert home_assistant.states.get("select.kaffeevollautomat_kaffee_temperatur").state == "unknown"  # „wie an der Maschine“
    assert konrad.laeuft and konrad.aktiv == CAPPUCCINO
    assert home_assistant.states.get("sensor.kaffeevollautomat_betriebszustand").state == "run"


async def test_lieblingsgetraenk_speichern_und_zubereiten(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    hass_ws_client: WebSocketGenerator,
    konrad: Konrad,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Gedrückt halten speichert die Zusammenstellung auf einem Platz, Tippen bereitet genau sie zu."""
    code, _, fehler = await dashboard_einrichten(home_assistant, client, capsys, hass_access_token, "--personen", "Jens,Nicole")
    assert code == 0, fehler
    await zusammenstellen(home_assistant, "Cappuccino", "stark", 180, True)
    await dienst(home_assistant, "script", installieren.SKRIPT_SPEICHERN, platz="jens_1")
    assert home_assistant.states.get(JENS_1).state == "Cappuccino · stark · 180 ml · doppelt"
    daten = json.loads(home_assistant.states.get(JENS_1_DATEN).state)
    assert daten == {
        "g": "Cappuccino", "m": 180, "d": True, "s": "stark",
        "t": installieren.WIE_MASCHINE, "mi": installieren.WIE_MASCHINE, "i": installieren.WIE_MASCHINE,
        "b": installieren.WIE_MASCHINE, "h": installieren.WIE_MASCHINE,
    }
    assert len(home_assistant.states.get(JENS_1_DATEN).state) < 255

    # Das Dashboard steht inzwischen auf etwas anderem – der Platz gewinnt.
    await zusammenstellen(home_assistant, "Espresso", "mild", 0, False)
    await dienst(home_assistant, "script", installieren.SKRIPT_LIEBLING, platz="jens_1")
    assert [name for name, _ in konrad.aufrufe] == ["set_program_and_options", "start_selected_program"]
    assert konrad.aufrufe[0][1]["program"] == CAPPUCCINO
    assert home_assistant.states.get(BOHNENMENGE).state == STARK
    assert float(home_assistant.states.get(FUELLMENGE).state) == 180
    assert home_assistant.states.get(MEHRERE_GETRAENKE).state == "on"

    # Ein leerer Platz brüht nichts, sondern erklärt sich.
    konrad.aufrufe.clear()
    await dienst(home_assistant, "script", installieren.SKRIPT_LIEBLING, platz="nicole_2")
    assert konrad.aufrufe == []
    [hinweis] = await ws_befehl(hass_ws_client, home_assistant, type="persistent_notification/get")
    assert hinweis["title"] == "Kaffeemaschine"
    assert "noch kein Getränk gespeichert" in hinweis["message"]

    # Ohne Doppelt wird „Mehrere Getränke“ wieder ausgeschaltet, 0 ml lässt die Füllmenge in Ruhe.
    await zusammenstellen(home_assistant, "Espresso", "mild", 0, False)
    await dienst(home_assistant, "script", installieren.SKRIPT_ZUBEREITEN)
    assert konrad.aufrufe[0][1]["program"] == ESPRESSO
    assert home_assistant.states.get(MEHRERE_GETRAENKE).state == "off"
    assert float(home_assistant.states.get(FUELLMENGE).state) == 180
    assert home_assistant.states.get(BOHNENMENGE).state == installieren.ENUM_PRAEFIX + "bean_amount_mild"


async def test_zweiter_aufruf_laesst_lieblingsgetraenke_stehen(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    hass_ws_client: WebSocketGenerator,
    konrad: Konrad,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Ein zweiter Lauf aktualisiert Helfer, Skripte und Dashboard, ohne gespeicherte Plätze oder Doppeltes anzulegen."""
    code, _, fehler = await dashboard_einrichten(home_assistant, client, capsys, hass_access_token, "--personen", "Jens,Nicole")
    assert code == 0, fehler
    await dienst(home_assistant, "input_text", "set_value", entity_id=JENS_1, value="Mein Kaffee")
    await dienst(home_assistant, "input_text", "set_value", entity_id=JENS_1_DATEN, value='{"g": "Kaffee"}')

    code, ausgabe, fehler = await dashboard_einrichten(home_assistant, client, capsys, hass_access_token, "--personen", "Jens,Nicole")
    assert code == 0, fehler
    assert "✓ Dashboard „Kaffeevollautomat“ aktualisiert" in ausgabe
    assert "Wartungshinweise/Zähler aktiviert" not in ausgabe  # die sind es schon
    assert home_assistant.states.get(JENS_1).state == "Mein Kaffee"
    assert home_assistant.states.get(JENS_1_DATEN).state == '{"g": "Kaffee"}'
    assert len(await ws_befehl(hass_ws_client, home_assistant, type="input_select/list")) == 5
    assert len(await ws_befehl(hass_ws_client, home_assistant, type="input_text/list")) == 12
    assert len(await ws_befehl(hass_ws_client, home_assistant, type="lovelace/dashboards/list")) == 1


async def test_fernstart_nicht_erlaubt(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    hass_ws_client: WebSocketGenerator,
    home_connect: HomeConnectEinrichten,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verbietet die Maschine den Fernstart, erklärt das Skript das, statt ins Leere zu laufen."""
    konrad = Konrad(fernstart=False)
    await home_connect({**KAFFEEVOLLAUTOMAT, **GESCHIRRSPUELER_GERAET}, konrad=konrad)
    code, _, fehler = await dashboard_einrichten(home_assistant, client, capsys, hass_access_token, "--personen", "Jens")
    assert code == 0, fehler
    await dienst(home_assistant, "script", installieren.SKRIPT_ZUBEREITEN)
    assert konrad.aufrufe == []
    assert home_assistant.states.get(KAFFEEMASCHINE).state == "off"
    [hinweis] = await ws_befehl(hass_ws_client, home_assistant, type="persistent_notification/get")
    assert "Fernstart ist an der Maschine nicht erlaubt" in hinweis["message"]


async def test_maschine_aus_wird_vorbereitet(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    home_connect: HomeConnectEinrichten,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Kennt Home Assistant die Getränke noch nicht, schaltet das Skript die Maschine kurz ein und wählt Cappuccino."""
    konrad = Konrad(programme_erst_wenn_an=True)
    await home_connect({**KAFFEEVOLLAUTOMAT, **GESCHIRRSPUELER_GERAET}, konrad=konrad)
    assert home_assistant.states.get(AKTIV).attributes["options"] == []
    with patch.object(sys.stdin, "isatty", return_value=True), patch("builtins.input", side_effect=[""]):
        code, ausgabe, fehler = await dashboard_einrichten(
            home_assistant, client, capsys, hass_access_token, "--personen", "Jens,Nicole"
        )
    assert code == 0, fehler
    assert "Home Assistant kennt noch nicht alle Getränke und Optionen der Maschine." in ausgabe
    assert "Die Kaffeemaschine wird eingeschaltet …" in ausgabe
    assert "„Cappuccino“ wird ausgewählt (nicht gestartet)" in ausgabe
    assert "✓ 33 Getränke" in ausgabe
    assert "✓ Die Kaffeemaschine ist wieder ausgeschaltet." in ausgabe
    assert konrad.aufrufe == [
        ("set_program_and_options", {"device_id": geraete_id(home_assistant), "affects_to": "selected_program", "program": CAPPUCCINO})
    ]
    assert home_assistant.states.get(KAFFEEMASCHINE).state == "off"
    assert len(home_assistant.states.get(GETRAENK).attributes["options"]) == 33


async def test_getraenke_ohne_terminal_und_ohne_getraenkeliste(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    home_connect: HomeConnectEinrichten,
    capsys: pytest.CaptureFixture[str],
) -> None:
    konrad = Konrad(programme_erst_wenn_an=True)
    await home_connect({**KAFFEEVOLLAUTOMAT, **GESCHIRRSPUELER_GERAET}, konrad=konrad)
    code, _, fehler = await dashboard_einrichten(home_assistant, client, capsys, hass_access_token, "--personen", "Jens")
    assert code == 1
    assert "Bitte die Maschine einschalten und das Skript im Terminal erneut ausführen." in fehler
    assert home_assistant.states.get(GETRAENK) is None


@pytest.mark.usefixtures("konrad")
@pytest.mark.parametrize(
    ("personen", "meldung"),
    [
        ([], "Für wen sollen Lieblingsgetränke angelegt werden? Zum Beispiel: --personen Jens,Nicole"),
        (["--personen", "Jens,Nicole,Anna,Ben,Carla"], "Höchstens 4 Personen"),
        (["--personen", "Jens,jens"], "müssen aus Buchstaben bestehen und sich unterscheiden"),
        (["--personen", "???"], "müssen aus Buchstaben bestehen und sich unterscheiden"),
    ],
)
async def test_personen_werden_geprueft(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    capsys: pytest.CaptureFixture[str],
    personen: list[str],
    meldung: str,
) -> None:
    code, _, fehler = await dashboard_einrichten(home_assistant, client, capsys, hass_access_token, *personen)
    assert code == 1
    assert meldung in fehler
    assert home_assistant.states.get(GETRAENK) is None


@pytest.mark.usefixtures("konrad")
async def test_personen_werden_im_terminal_erfragt(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with patch.object(sys.stdin, "isatty", return_value=True), patch("builtins.input", side_effect=["Jens, Nicole"]):
        code, ausgabe, fehler = await dashboard_einrichten(home_assistant, client, capsys, hass_access_token, "--plaetze", "1")
    assert code == 0, fehler
    assert "1 Plätzen für Jens, 1 Plätzen für Nicole" in ausgabe
    assert home_assistant.states.get("input_text.lieblingsgetrank_nicole_1") is not None
    assert home_assistant.states.get("input_text.lieblingsgetrank_nicole_2") is None


@pytest.mark.parametrize("eingabe", ["0", "6", "drei"])
def test_ungueltige_plaetze(eingabe: str) -> None:
    with pytest.raises(argparse.ArgumentTypeError):
        installieren.anzahl_plaetze(eingabe)


@pytest.mark.usefixtures("konrad")
async def test_nur_anzeigen_mit_getraenke(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    hass_ws_client: WebSocketGenerator,
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, ausgabe, fehler = await dashboard_einrichten(
        home_assistant, client, capsys, hass_access_token, "--personen", "Jens,Nicole", "--nur-anzeigen"
    )
    assert code == 0, fehler
    assert "Diese Skripte würden angelegt (nichts geändert):" in ausgabe
    assert '"alias": "Kaffee zubereiten"' in ausgabe
    assert "Und dieses Dashboard (eingebettete Bilder gekürzt):" in ausgabe
    assert '"image": "data:image/svg+xml;base64,… (' in ausgabe
    assert not re.search(r"[A-Za-z0-9+/]{120}", ausgabe)  # keine Base64-Blöcke in der Ausgabe
    assert f'"entity": "{JENS_1}"' in ausgabe
    assert home_assistant.states.get(GETRAENK) is None
    assert home_assistant.states.get(WASSERTANK) is None
    assert home_assistant.states.get(f"script.{installieren.SKRIPT_ZUBEREITEN}") is None
    assert await ws_befehl(hass_ws_client, home_assistant, type="lovelace/dashboards/list") == []


def test_dashboard_und_skripte_wie_die_yaml_varianten() -> None:
    """beispiele/kaffee_dashboard.yaml und kaffee_skripte.yaml sind genau das, was das Skript anlegt."""
    beispiel = installieren.beispiel_konfigurationen()
    assert yaml.safe_load(KAFFEE_DASHBOARD.read_text(encoding="utf-8")) == beispiel["dashboard"]
    assert yaml.safe_load(KAFFEE_SKRIPTE.read_text(encoding="utf-8")) == beispiel["skripte"]


@pytest.mark.parametrize(
    "name",
    [
        "Kaffee: Getränk", "Kaffee: Stärke", "Kaffee: Heißwasser-Temperatur", "Kaffee: Intensität",
        "Lieblingsgetränk Jens 1 Daten", "Lieblingsgetränk Nicole 3", "Café au Lait", "Galão", "  Jens  ",
    ],
)
def test_slug_wie_home_assistant(name: str) -> None:
    assert installieren.slug(name) == slugify(name)


def test_alte_getraenkenamen_gelten_weiter() -> None:
    """„Kaffee“ heißt jetzt wie am Display „Caffè Crema“ – ein damit gespeichertes Lieblingsgetränk läuft weiter."""
    getraenke = installieren.beispiel_konfigurationen()["skripte"][installieren.SKRIPT_ZUBEREITEN]["variables"]["getraenke"]
    kaffee = installieren.PROGRAMM_PRAEFIX + "beverage_coffee"
    assert getraenke["Caffè Crema"] == getraenke["Kaffee"] == kaffee
    assert getraenke["Milchkaffee"] == getraenke["Caffè Latte"] == installieren.PROGRAMM_PRAEFIX + "beverage_caffe_latte"
    assert getraenke["Caffè XL"] == getraenke["XL-Kaffee"] == installieren.PROGRAMM_PRAEFIX + "beverage_x_l_coffee"
    assert "Kaffee" not in [n for n, _ in installieren.getraenke_liste({}, None)]  # nur im Skript, nicht in der Auswahl


def test_getraenke_liste() -> None:
    zustaende = {
        AKTIV: {"attributes": {"options": [CAPPUCCINO, ESPRESSO, installieren.PROGRAMM_PRAEFIX + "cleaning_modes_rinse",
                                           installieren.PROGRAMM_PRAEFIX + "beverage_new_fancy_drink"]}}
    }
    assert installieren.getraenke_liste(zustaende, AKTIV) == [
        ("Cappuccino", CAPPUCCINO), ("Espresso", ESPRESSO),
        ("New Fancy Drink", installieren.PROGRAMM_PRAEFIX + "beverage_new_fancy_drink"),
    ]
    # Ohne Getränkeliste gilt die bekannte Liste.
    assert len(installieren.getraenke_liste({}, AKTIV)) == len(installieren.GETRAENKE_NAMEN)
    assert installieren.getraenke_liste({}, None)[0] == ("Espresso", ESPRESSO)


# --- Die Zeichnung der Kaffeemaschine im Kopf des Dashboards -----------------

BILDER = REPO / "beispiele" / "bilder"


@pytest.mark.parametrize("variante", list(installieren.BILD_VARIANTEN))
def test_zeichnung_ist_gueltiges_svg(variante: str) -> None:
    """Jede Zustandsvariante ist wohlgeformtes SVG, trägt Namen und Status und ist als Data-URI eingebettet."""
    svg = installieren.konrad_svg(variante, "Konrad")
    wurzel = ET.fromstring(svg)
    assert wurzel.tag == "{http://www.w3.org/2000/svg}svg"
    assert wurzel.get("viewBox") == "0 0 1200 500"
    status = installieren.BILD_VARIANTEN[variante][0]
    assert ">Konrad<" in svg and f">{status}<" in svg
    uri = installieren.bild_uri(svg)
    assert uri.startswith("data:image/svg+xml;base64,")
    assert base64.b64decode(uri.split(",", 1)[1]).decode("utf-8") == svg
    assert (BILDER / f"konrad_{variante}.svg").read_text(encoding="utf-8") == svg


def test_zeichnung_animiert_je_zustand() -> None:
    """Brühen zeigt Strahl, Dampf und laufenden Fortschritt; fertig die volle Tasse mit Dampf; aus bleibt still."""
    brueht = installieren.konrad_svg("brueht")
    assert brueht.count("stroke-dashoffset") == 2  # zwei Kaffeestrahlen
    assert brueht.count("animateTransform") == 3  # drei Dampfschwaden
    assert 'attributeName="height" values="0;54"' in brueht  # das Glas füllt sich
    assert 'attributeName="width" values="0;288"' in brueht  # der Fortschrittsbalken auf dem Bildschirm läuft
    fertig = installieren.konrad_svg("fertig")
    assert "stroke-dashoffset" not in fertig and "animateTransform" in fertig
    assert 'height="54" fill="#5d3a1a"' in fertig
    aus = installieren.konrad_svg("aus")
    assert "<animate" not in aus and "animateTransform" not in aus
    assert 'attributeName="opacity" values="1;.25;1"' in installieren.konrad_svg("achtung")  # Warndreieck blinkt
    assert 'values="1;.3;1"' in installieren.konrad_svg("bereit")  # die Start-Taste auf dem Bildschirm atmet
    assert ">KONRAD<" in installieren.konrad_svg("bereit")  # der Schriftzug trägt den Namen der Maschine
    assert ">Barista<" in installieren.konrad_svg("bereit") and ">Comfort<" in installieren.konrad_svg("aus")


def test_kopfkarte_deckt_alle_betriebszustaende_ab() -> None:
    beispiel = installieren.beispiel_konfigurationen()
    ansicht = beispiel["dashboard"]["views"][0]
    assert "header" not in ansicht
    kopf = ansicht["sections"][0]
    assert kopf["column_span"] == 3
    [karte] = kopf["cards"]
    assert karte["type"] == "picture-elements"
    assert karte["image"] == installieren.LEERES_BILD  # nur das Seitenverhältnis, sonst leer
    assert karte["grid_options"] == {"columns": "full", "rows": "auto"}
    bild, einschalter, tasse, *weitere = karte["elements"]
    assert bild["entity"] == "sensor.konrad_betriebszustand"
    assert set(bild["state_image"]) == {
        "inactive", "ready", "delayedstart", "aborting", "run", "pause", "finished", "actionrequired", "error"
    }
    for zustand, variante in installieren.ZUSTAND_BILDER.items():
        assert bild["state_image"][zustand] == installieren.bild_uri(installieren.konrad_svg(variante, "Konrad"))
    assert bild["image"] == bild["state_image"]["inactive"]
    assert bild["filter"] == "none" and bild["aspect_ratio"] == "12x5"
    assert bild["style"] == {"left": "50%", "top": "50%", "width": "100%"}
    assert einschalter["entity"] == "switch.konrad_einschalter" and einschalter["tap_action"] == {"action": "toggle"}
    assert einschalter["style"]["left"] == "12.5%" and einschalter["style"]["top"] == "44.0%"
    assert tasse["tap_action"]["perform_action"] == "script.kaffee_zubereiten"
    assert tasse["tap_action"]["confirmation"] == installieren.TASSE
    # Im Bildschirmkopf das laufende, sonst das ausgewählte Programm; Fortschritt nur, während ein
    # Getränk läuft; Hinweise nur, wenn sie anliegen.
    bedingte = [e for e in weitere if e["type"] == "conditional"]
    assert len(bedingte) == len(weitere) == 3 + 4  # 2× Programm, Fortschritt, 4 Wartungshinweise im Beispiel
    assert bedingte[0]["conditions"] == [{"entity": "sensor.konrad_betriebszustand", "state": "run"}]
    assert bedingte[0]["elements"][0]["entity"] == "select.konrad_aktives_programm"
    assert bedingte[0]["elements"][0]["style"]["left"] == "27.5%"  # Kopfzeile des Bildschirms
    assert bedingte[1]["conditions"] == [
        {"entity": "sensor.konrad_betriebszustand", "state_not": "run"},
        {"entity": "sensor.konrad_betriebszustand", "state_not": "inactive"},
        {"entity": "sensor.konrad_betriebszustand", "state_not": "unknown"},
        {"entity": "sensor.konrad_betriebszustand", "state_not": "unavailable"},
        {"entity": "select.konrad_ausgewahltes_programm", "state_not": "unknown"},
        {"entity": "select.konrad_ausgewahltes_programm", "state_not": "unavailable"},
    ]
    assert bedingte[1]["elements"][0]["entity"] == "select.konrad_ausgewahltes_programm"
    assert bedingte[2]["elements"][0]["prefix"] == "Fortschritt "
    wassertank = next(e for e in bedingte if e["elements"][0].get("icon") == "mdi:water-alert")
    assert wassertank["conditions"] == [
        {"entity": "sensor.konrad_wassertank_leer", "state_not": "off"},
        {"entity": "sensor.konrad_wassertank_leer", "state_not": "unknown"},
        {"entity": "sensor.konrad_wassertank_leer", "state_not": "unavailable"},
    ]
    assert wassertank["elements"][0]["tap_action"] == {"action": "more-info"}
    assert {e["elements"][0]["icon"] for e in bedingte[3:]} == {
        "mdi:water-alert", "mdi:seed-off", "mdi:tray-alert", "mdi:water-off"
    }


def test_kacheln_nur_wenn_verfuegbar_oder_anliegend() -> None:
    """Optionen, die das Getränk nicht hat, und Hinweise, die nicht anliegen, bleiben unsichtbar."""
    ansicht = installieren.beispiel_konfigurationen()["dashboard"]["views"][0]
    direkt = {k["name"]: k for k in ansicht["sections"][2]["cards"] if k["type"] == "tile"}
    for name in ("Stärke", "Temperatur", "Milchanteil", "Intensität", "Füllmenge", "Mehrere Getränke"):
        assert direkt[name]["visibility"] == [
            {"condition": "state", "entity": direkt[name]["entity"], "state_not": "unavailable"}
        ], name
    for name in ("Ein / Aus", "Kindersicherung", "Zustand", "Fernstart erlaubt", "Sofort starten", "Ausgewähltes Programm"):
        assert "visibility" not in direkt[name], name
    pflege = {k["name"]: k for k in ansicht["sections"][3]["cards"] if k["type"] == "tile"}
    for name in ("Wassertank leer", "Bohnenbehälter leer", "Tropfschale voll", "Kaffees", "Kaffee- und Milchtassen"):
        assert "visibility" not in pflege[name], name
    assert pflege["Entkalken des Geräts empfohlen"]["visibility"] == [
        {
            "condition": "state",
            "entity": "sensor.konrad_entkalken_des_gerats_empfohlen",
            "state_not": ["off", "unknown", "unavailable"],
        }
    ]


def test_ohne_betriebszustand_keine_zeichnung() -> None:
    maschine = {"einschalter": "switch.konrad_einschalter", "aktiv": "select.konrad_aktives_programm"}
    assert installieren.kopfkarte("Konrad", maschine, {}) is None
    dashboard = installieren.dashboard_konfiguration("Konrad", maschine, {}, {}, {})
    assert dashboard["views"][0]["sections"][0]["cards"][0] == {
        "type": "heading", "heading": "Getränk zusammenstellen", "heading_style": "title", "icon": "mdi:coffee-maker"
    }


def test_ohne_bilder_kuerzt_nur_eingebettete_bilder() -> None:
    uri = installieren.bild_uri("<svg/>")
    assert installieren.ohne_bilder({"a": [uri, "data:text/plain,x", 3], "b": {"c": uri}}) == {
        "a": [f"data:image/svg+xml;base64,… ({len(uri)} Zeichen)", "data:text/plain,x", 3],
        "b": {"c": f"data:image/svg+xml;base64,… ({len(uri)} Zeichen)"},
    }



# --- Konrad als Reiter in weiteren Dashboards (--auch-in) ---------------------

WANDTABLET = "wand-wohnzimmer"
ALLE_GERAETE = {"title": "Alle Geräte", "path": "alle-geraete", "cards": [{"type": "markdown", "content": "Alles"}]}


async def wandtablet_anlegen(hass_ws_client: WebSocketGenerator, hass: HomeAssistant) -> None:
    """Ein zweites, von Hand gestaltetes Dashboard mit dem Reiter „Alle Geräte“ – wie für ein Wandtablet."""
    await ws_befehl(
        hass_ws_client, hass, type="lovelace/dashboards/create", url_path=WANDTABLET, title="Wand Wohnzimmer",
        icon="mdi:tablet", show_in_sidebar=True, require_admin=False,
    )
    await ws_befehl(hass_ws_client, hass, type="lovelace/config/save", url_path=WANDTABLET, config={"views": [ALLE_GERAETE]})


async def test_konrad_als_reiter_in_anderen_dashboards(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    hass_ws_client: WebSocketGenerator,
    konrad: Konrad,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """--auch-in legt die Konrad-Ansicht als Reiter in ein anderes Dashboard, merkt sich das und räumt wieder auf."""
    await wandtablet_anlegen(hass_ws_client, home_assistant)
    code, ausgabe, fehler = await dashboard_einrichten(
        home_assistant, client, capsys, hass_access_token, "--personen", "Jens,Nicole", "--auch-in", WANDTABLET
    )
    assert code == 0, fehler
    assert f"✓ Reiter „Kaffeevollautomat“ im Dashboard „{WANDTABLET}“ angelegt" in ausgabe
    config = await ws_befehl(hass_ws_client, home_assistant, type="lovelace/config", url_path=WANDTABLET)
    assert [v["title"] for v in config["views"]] == ["Alle Geräte", "Kaffeevollautomat"]
    assert config["views"][0] == ALLE_GERAETE  # der vorhandene Reiter bleibt unangetastet
    reiter = config["views"][1]
    assert reiter["path"] == "kaffee-konrad" and reiter["kaffee_dashboard"] is True and reiter["icon"] == "mdi:coffee"
    konrad_config = await ws_befehl(hass_ws_client, home_assistant, type="lovelace/config", url_path=installieren.DASHBOARD_URL)
    assert konrad_config["weitere_dashboards"] == [WANDTABLET]
    assert reiter["sections"] == konrad_config["views"][0]["sections"]
    assert reiter["badges"] == konrad_config["views"][0]["badges"]

    # Zweiter Lauf ohne --auch-in: der Reiter wird mit erneuert, nicht verdoppelt.
    code, ausgabe, fehler = await dashboard_einrichten(home_assistant, client, capsys, hass_access_token, "--personen", "Jens,Nicole")
    assert code == 0, fehler
    assert f"✓ Reiter „Kaffeevollautomat“ im Dashboard „{WANDTABLET}“ aktualisiert" in ausgabe
    config = await ws_befehl(hass_ws_client, home_assistant, type="lovelace/config", url_path=WANDTABLET)
    assert [v["title"] for v in config["views"]] == ["Alle Geräte", "Kaffeevollautomat"]

    # --auch-in aus nimmt den Reiter wieder heraus und vergisst das Dashboard.
    code, ausgabe, fehler = await dashboard_einrichten(
        home_assistant, client, capsys, hass_access_token, "--personen", "Jens,Nicole", "--auch-in", "aus"
    )
    assert code == 0, fehler
    assert f"✓ Reiter „Kaffeevollautomat“ aus dem Dashboard „{WANDTABLET}“ entfernt" in ausgabe
    config = await ws_befehl(hass_ws_client, home_assistant, type="lovelace/config", url_path=WANDTABLET)
    assert config["views"] == [ALLE_GERAETE]
    konrad_config = await ws_befehl(hass_ws_client, home_assistant, type="lovelace/config", url_path=installieren.DASHBOARD_URL)
    assert konrad_config["weitere_dashboards"] == []


async def test_auch_in_im_terminal_waehlen(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    hass_ws_client: WebSocketGenerator,
    konrad: Konrad,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """--auch-in ohne Wert zeigt die Dashboards zur Auswahl – ohne das Konrad-Dashboard selbst."""
    await wandtablet_anlegen(hass_ws_client, home_assistant)
    with patch.object(sys.stdin, "isatty", return_value=True), patch("builtins.input", side_effect=["2"]):
        code, ausgabe, fehler = await dashboard_einrichten(
            home_assistant, client, capsys, hass_access_token, "--personen", "Jens", "--auch-in"
        )
    assert code == 0, fehler
    assert "In welche weiteren Dashboards soll die Kaffeemaschine als Reiter? (mehrere möglich)" in ausgabe
    assert "1) „Übersicht“ (Standard-Dashboard)  –  lovelace" in ausgabe
    assert f"2) „Wand Wohnzimmer“  –  {WANDTABLET}" in ausgabe
    assert "3)" not in ausgabe  # das Konrad-Dashboard steht nicht zur Wahl
    assert f"✓ Reiter „Kaffeevollautomat“ im Dashboard „{WANDTABLET}“ angelegt" in ausgabe
    config = await ws_befehl(hass_ws_client, home_assistant, type="lovelace/config", url_path=WANDTABLET)
    assert [v["title"] for v in config["views"]] == ["Alle Geräte", "Kaffeevollautomat"]


@pytest.mark.usefixtures("konrad")
async def test_auch_in_unbekanntes_oder_automatisches_dashboard(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    hass_ws_client: WebSocketGenerator,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Ein unbekanntes Dashboard bricht ab und nennt die möglichen; die automatische Übersicht wird erklärt."""
    code, _, fehler = await dashboard_einrichten(
        home_assistant, client, capsys, hass_access_token, "--personen", "Jens", "--auch-in", "garten"
    )
    assert code == 1
    assert "Dashboard nicht gefunden: garten. Möglich sind (Pfad aus der Adresszeile): lovelace („Übersicht“ (Standard-Dashboard))" in fehler
    assert await ws_befehl(hass_ws_client, home_assistant, type="lovelace/dashboards/list") == []  # nichts angelegt

    # Die Übersicht wird im Test-HA automatisch erzeugt – das Skript erklärt, was zu tun ist, und macht weiter.
    code, ausgabe, fehler = await dashboard_einrichten(
        home_assistant, client, capsys, hass_access_token, "--personen", "Jens", "--auch-in", "lovelace"
    )
    assert code == 0, fehler
    assert "⚠ Kein Reiter im Dashboard „lovelace“: Das Dashboard „lovelace“ wird von Home Assistant automatisch erzeugt" in ausgabe
    assert "„Steuerung übernehmen“" in ausgabe
    konrad_config = await ws_befehl(hass_ws_client, home_assistant, type="lovelace/config", url_path=installieren.DASHBOARD_URL)
    assert konrad_config["weitere_dashboards"] == []

    # Ohne Terminal braucht --auch-in die Pfade.
    code, _, fehler = await dashboard_einrichten(
        home_assistant, client, capsys, hass_access_token, "--personen", "Jens", "--auch-in"
    )
    assert code == 1
    assert "--auch-in braucht ohne Terminal die Dashboards als Pfade" in fehler


@pytest.mark.usefixtures("konrad")
async def test_nur_anzeigen_mit_auch_in(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    hass_ws_client: WebSocketGenerator,
    capsys: pytest.CaptureFixture[str],
) -> None:
    await wandtablet_anlegen(hass_ws_client, home_assistant)
    code, ausgabe, fehler = await dashboard_einrichten(
        home_assistant, client, capsys, hass_access_token, "--personen", "Jens", "--auch-in", WANDTABLET, "--nur-anzeigen"
    )
    assert code == 0, fehler
    assert f"Die Ansicht käme außerdem als Reiter in: {WANDTABLET}" in ausgabe
    config = await ws_befehl(hass_ws_client, home_assistant, type="lovelace/config", url_path=WANDTABLET)
    assert config["views"] == [ALLE_GERAETE]



# --- Konrad in der Navbar Card (Leiste unten) ---------------------------------

HAUS = "haus-uebersicht"
ZURUECK = {"icon": "mdi:arrow-left", "tap_action": {"action": "navigate-back"}}
KONRAD_ROUTE = {"url": f"/{HAUS}/kaffee-konrad", "icon": "mdi:coffee", "label": "Kaffeevollautomat"}


def navbar(**mehr: Any) -> dict[str, Any]:
    return {"type": "custom:navbar-card", "desktop": {"position": "bottom", "show_labels": True}, **mehr}


def routen(*ziele: str) -> list[dict[str, Any]]:
    return [ZURUECK] + [{"url": f"/{HAUS}/{z}", "icon": "mdi:home", "label": z.capitalize()} for z in ziele]


async def haus_anlegen(hass_ws_client: WebSocketGenerator, hass: HomeAssistant, config: dict[str, Any]) -> None:
    await ws_befehl(
        hass_ws_client, hass, type="lovelace/dashboards/create", url_path=HAUS, title="Haus", icon="mdi:home",
        show_in_sidebar=True, require_admin=False,
    )
    await ws_befehl(hass_ws_client, hass, type="lovelace/config/save", url_path=HAUS, config=config)


async def haus_config(hass_ws_client: WebSocketGenerator, hass: HomeAssistant) -> dict[str, Any]:
    return await ws_befehl(hass_ws_client, hass, type="lovelace/config", url_path=HAUS)


async def test_konrad_in_der_navbar_card(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    hass_ws_client: WebSocketGenerator,
    konrad: Konrad,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Jede Navbar-Karte mit eigenen Routen bekommt Konrad als Punkt, der Konrad-Reiter eine Kopie der Leiste."""
    uebersicht = {
        "title": "Übersicht", "path": "uebersicht",
        "cards": [{"type": "vertical-stack", "cards": [{"type": "markdown", "content": "Haus"}, navbar(routes=routen("uebersicht", "licht"))]}],
    }
    licht = {"title": "Licht", "path": "licht", "type": "sections", "sections": [{"type": "grid", "cards": [navbar(routes=routen("uebersicht", "licht"))]}]}
    await haus_anlegen(hass_ws_client, home_assistant, {"views": [uebersicht, licht]})

    code, ausgabe, fehler = await dashboard_einrichten(
        home_assistant, client, capsys, hass_access_token, "--personen", "Jens", "--auch-in", HAUS
    )
    assert code == 0, fehler
    assert f"✓ Reiter „Kaffeevollautomat“ im Dashboard „{HAUS}“ angelegt, auch in der Navigationsleiste" in ausgabe
    config = await haus_config(hass_ws_client, home_assistant)
    assert [v["title"] for v in config["views"]] == ["Übersicht", "Licht", "Kaffeevollautomat"]
    assert config["views"][0]["cards"][0]["cards"][1]["routes"] == routen("uebersicht", "licht") + [KONRAD_ROUTE]
    assert config["views"][1]["sections"][0]["cards"][0]["routes"] == routen("uebersicht", "licht") + [KONRAD_ROUTE]
    reiter = config["views"][2]
    leiste = reiter["sections"][-1]["cards"][0]
    assert leiste["type"] == "custom:navbar-card" and leiste["routes"][-1] == KONRAD_ROUTE
    assert reiter["sections"][:-1] == (await ws_befehl(hass_ws_client, home_assistant, type="lovelace/config", url_path=installieren.DASHBOARD_URL))["views"][0]["sections"]

    # Zweiter Lauf: nichts verdoppelt sich.
    code, ausgabe, fehler = await dashboard_einrichten(home_assistant, client, capsys, hass_access_token, "--personen", "Jens")
    assert code == 0, fehler
    assert f"im Dashboard „{HAUS}“ aktualisiert, auch in der Navigationsleiste" in ausgabe
    config = await haus_config(hass_ws_client, home_assistant)
    assert [v["title"] for v in config["views"]] == ["Übersicht", "Licht", "Kaffeevollautomat"]
    assert config["views"][0]["cards"][0]["cards"][1]["routes"] == routen("uebersicht", "licht") + [KONRAD_ROUTE]
    assert len(config["views"][2]["sections"][-1]["cards"]) == 1

    # Aus: Punkt und Reiter verschwinden, der Rest bleibt, wie er war.
    code, ausgabe, fehler = await dashboard_einrichten(
        home_assistant, client, capsys, hass_access_token, "--personen", "Jens", "--auch-in", "aus"
    )
    assert code == 0, fehler
    assert f"✓ Reiter „Kaffeevollautomat“ aus dem Dashboard „{HAUS}“ entfernt" in ausgabe
    assert (await haus_config(hass_ws_client, home_assistant))["views"] == [uebersicht, licht]


async def test_konrad_in_der_navbar_vorlage(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    hass_ws_client: WebSocketGenerator,
    konrad: Konrad,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Bei einer Vorlage im Dashboard-Stamm wird nur sie ergänzt – die Karten selbst bleiben unverändert."""
    ansichten = [
        {"title": "Übersicht", "path": "uebersicht", "cards": [navbar(template="haupt")]},
        {"title": "Licht", "path": "licht", "cards": [navbar(template="haupt")]},
    ]
    vorlage = {"navbar-card": {"templates": {"haupt": {"routes": routen("uebersicht", "licht"), "desktop": {"position": "bottom"}}}}}
    await haus_anlegen(hass_ws_client, home_assistant, {**vorlage, "views": ansichten})

    code, ausgabe, fehler = await dashboard_einrichten(
        home_assistant, client, capsys, hass_access_token, "--personen", "Jens", "--auch-in", HAUS
    )
    assert code == 0, fehler
    assert "auch in der Navigationsleiste" in ausgabe
    config = await haus_config(hass_ws_client, home_assistant)
    assert config["navbar-card"]["templates"]["haupt"]["routes"] == routen("uebersicht", "licht") + [KONRAD_ROUTE]
    assert config["navbar-card"]["templates"]["haupt"]["desktop"] == {"position": "bottom"}
    assert config["views"][0]["cards"] == [navbar(template="haupt")] and "routes" not in config["views"][0]["cards"][0]
    assert config["views"][2]["sections"][-1]["cards"] == [navbar(template="haupt")]

    code, _, fehler = await dashboard_einrichten(
        home_assistant, client, capsys, hass_access_token, "--personen", "Jens", "--auch-in", "aus"
    )
    assert code == 0, fehler
    config = await haus_config(hass_ws_client, home_assistant)
    assert config["navbar-card"]["templates"]["haupt"]["routes"] == routen("uebersicht", "licht")
    assert config["views"] == ansichten


def test_navbar_route_einfuegen_und_entfernen() -> None:
    """Ohne Navbar passiert nichts; ein Untermenü mit der URL zählt; die Übersicht heißt in der URL „lovelace“."""
    url = "/lovelace/kaffee-konrad"
    ohne = [{"title": "A", "cards": [{"type": "markdown", "content": "x"}]}]
    assert installieren.navbar_route_einfuegen({}, ohne, url, "Konrad") is False
    assert ohne == [{"title": "A", "cards": [{"type": "markdown", "content": "x"}]}]
    karte = {"type": "custom:navbar-card", "routes": [{"icon": "mdi:menu", "popup": [{"url": url, "icon": "mdi:coffee"}]}]}
    mit = [{"title": "A", "cards": [{"type": "conditional", "conditions": [], "card": karte}]}]
    assert installieren.navbar_route_einfuegen({}, mit, url, "Konrad") is True
    assert karte["routes"] == [{"icon": "mdi:menu", "popup": [{"url": url, "icon": "mdi:coffee"}]}]  # schon drin
    karte["routes"] = []
    assert installieren.navbar_route_einfuegen({}, mit, url, "Konrad") is True
    assert karte["routes"] == [{"url": url, "icon": "mdi:coffee", "label": "Konrad"}]
    assert installieren.navbar_route_entfernen({}, mit, url) is True and karte["routes"] == []
    assert installieren.navbar_route_entfernen({}, mit, url) is False
    # Eine Vorlage, die es nicht gibt, bleibt unangetastet.
    fremd = [{"title": "A", "cards": [{"type": "custom:navbar-card", "template": "fehlt"}]}]
    assert installieren.navbar_route_einfuegen({}, fremd, url, "Konrad") is True
    assert fremd[0]["cards"][0] == {"type": "custom:navbar-card", "template": "fehlt"}



async def test_navbar_in_huellkarten_und_vorlagen(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    hass_ws_client: WebSocketGenerator,
    konrad: Konrad,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Die Leiste wird auch in Reiterkarten, in decluttering_templates und unter anderem Namen gefunden."""
    im_reiter = {"type": "custom:tabbed-card", "tabs": [{"attributes": {"label": "A"}, "card": navbar(routes=routen("uebersicht"))}]}
    uebersicht = {"title": "Übersicht", "path": "uebersicht", "cards": [im_reiter]}
    licht = {"title": "Licht", "path": "licht", "cards": [{"type": "custom:decluttering-card", "template": "leiste"}]}
    vorlagen = {"decluttering_templates": {"leiste": {"card": {"type": "custom:navbar", "routes": routen("licht")}}}}
    await haus_anlegen(hass_ws_client, home_assistant, {**vorlagen, "views": [uebersicht, licht]})

    code, ausgabe, fehler = await dashboard_einrichten(
        home_assistant, client, capsys, hass_access_token, "--personen", "Jens", "--auch-in", HAUS
    )
    assert code == 0, fehler
    assert "angelegt, auch in der Navigationsleiste" in ausgabe
    config = await haus_config(hass_ws_client, home_assistant)
    assert config["views"][0]["cards"][0]["tabs"][0]["card"]["routes"] == routen("uebersicht") + [KONRAD_ROUTE]
    assert config["decluttering_templates"]["leiste"]["card"]["routes"] == routen("licht") + [KONRAD_ROUTE]
    assert config["views"][1] == licht  # die Decluttering-Karte selbst bleibt, wie sie ist
    leiste = config["views"][2]["sections"][-1]["cards"][0]
    assert leiste["type"] == "custom:navbar-card" and leiste["routes"][-1] == KONRAD_ROUTE  # Kopie der ersten Karte

    code, _, fehler = await dashboard_einrichten(
        home_assistant, client, capsys, hass_access_token, "--personen", "Jens", "--auch-in", "aus"
    )
    assert code == 0, fehler
    config = await haus_config(hass_ws_client, home_assistant)
    assert config["views"] == [uebersicht, licht]
    assert config["decluttering_templates"] == vorlagen["decluttering_templates"]


async def test_navbar_nur_in_decluttering_vorlage(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    hass_ws_client: WebSocketGenerator,
    konrad: Konrad,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Steckt die Leiste nur in einer Decluttering-Vorlage, bekommt der Konrad-Reiter die Karte, die sie einsetzt."""
    nutzer = {"type": "custom:decluttering-card", "template": "leiste", "variables": [{"farbe": "blau"}]}
    ansichten = [{"title": "Übersicht", "path": "uebersicht", "cards": [{"type": "markdown", "content": "Haus"}, nutzer]}]
    vorlagen = {"decluttering_templates": {"leiste": {"card": navbar(routes=routen("uebersicht"))}}}
    await haus_anlegen(hass_ws_client, home_assistant, {**vorlagen, "views": ansichten})
    code, ausgabe, fehler = await dashboard_einrichten(
        home_assistant, client, capsys, hass_access_token, "--personen", "Jens", "--auch-in", HAUS
    )
    assert code == 0, fehler
    assert "auch in der Navigationsleiste" in ausgabe
    config = await haus_config(hass_ws_client, home_assistant)
    assert config["decluttering_templates"]["leiste"]["card"]["routes"] == routen("uebersicht") + [KONRAD_ROUTE]
    assert config["views"][1]["sections"][-1]["cards"] == [nutzer]


async def test_navbar_vorlage_ohne_karte(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    hass_ws_client: WebSocketGenerator,
    konrad: Konrad,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Vorlagen unter navbar-card.templates bekommen Konrad auch dann, wenn keine Ansicht eine Karte zeigt."""
    ansichten = [{"title": "Übersicht", "path": "uebersicht", "cards": [{"type": "markdown", "content": "Haus"}]}]
    vorlage = {"navbar-card": {"templates": {"haupt": {"routes": routen("uebersicht")}}}}
    await haus_anlegen(hass_ws_client, home_assistant, {**vorlage, "views": ansichten})
    code, ausgabe, fehler = await dashboard_einrichten(
        home_assistant, client, capsys, hass_access_token, "--personen", "Jens", "--auch-in", HAUS
    )
    assert code == 0, fehler
    assert "auch in der Navigationsleiste" in ausgabe
    config = await haus_config(hass_ws_client, home_assistant)
    assert config["navbar-card"]["templates"]["haupt"]["routes"] == routen("uebersicht") + [KONRAD_ROUTE]
    assert "sections" in config["views"][1] and config["views"][1]["sections"][-1]["cards"][0]["type"] != "custom:navbar-card"


async def test_ohne_navbar_nennt_das_skript_die_karten(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    hass_ws_client: WebSocketGenerator,
    konrad: Konrad,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ansichten = [
        {"title": "Übersicht", "path": "uebersicht", "cards": [
            {"type": "markdown", "content": "Haus"},
            {"type": "vertical-stack", "cards": [{"type": "custom:button-card", "name": "Licht"}, {"type": "tile", "entity": KAFFEEMASCHINE}]},
        ]}
    ]
    await haus_anlegen(hass_ws_client, home_assistant, {"button_card_templates": {"x": {}}, "views": ansichten})
    code, ausgabe, fehler = await dashboard_einrichten(
        home_assistant, client, capsys, hass_access_token, "--personen", "Jens", "--auch-in", HAUS
    )
    assert code == 0, fehler
    assert f"✓ Reiter „Kaffeevollautomat“ im Dashboard „{HAUS}“ angelegt\n" in ausgabe
    assert (
        f"  ⚠ Keine Navigationsleiste in „{HAUS}“ gefunden – Karten: custom:button-card, markdown, tile, "
        "vertical-stack; im Stamm: button_card_templates" in ausgabe
    )


async def test_dashboard_zeigen(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    hass_ws_client: WebSocketGenerator,
    konrad: Konrad,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """--dashboard-zeigen druckt den Aufbau eines Dashboards mit allen Karten, ohne etwas zu ändern."""
    ansichten = [
        {"title": "Übersicht", "path": "uebersicht", "cards": [
            {"type": "vertical-stack", "cards": [{"type": "markdown", "content": "Haus"}, navbar(routes=routen("uebersicht", "licht"))]},
        ]},
        {"title": "Licht", "path": "licht", "type": "sections", "sections": [{"type": "grid", "cards": [{"type": "tile", "entity": KAFFEEMASCHINE}]}]},
    ]
    await haus_anlegen(hass_ws_client, home_assistant, {"navbar-card": {"templates": {"haupt": {"routes": routen("licht")}}}, "views": ansichten})
    code, ausgabe, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token, "--dashboard-zeigen", HAUS)
    assert code == 0, fehler
    zeilen = ausgabe.splitlines()
    assert f"Dashboard „{HAUS}“" in zeilen
    assert any(z.startswith("Stamm: navbar-card=") for z in zeilen)
    assert "Ansicht 1: „Übersicht“ (Pfad uebersicht, Typ masonry)" in zeilen
    assert "  - vertical-stack" in zeilen
    assert "    - markdown" in zeilen
    assert "    - custom:navbar-card  ← Navigationsleiste  3 Routen: mdi:arrow-left, Uebersicht, Licht" in zeilen
    assert "Ansicht 2: „Licht“ (Pfad licht, Typ sections)" in zeilen
    assert "  - grid" in zeilen and f"    - tile  entity={KAFFEEMASCHINE}" in zeilen
    assert home_assistant.states.get(GETRAENK) is None  # nichts eingerichtet

    code, _, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token, "--dashboard-zeigen", "garten")
    assert code == 1 and "automatisch erzeugt" in fehler



# --- Selbstgebaute Leiste aus Button-Cards --------------------------------------


def knopf(name: str, ziel: str, icon: str = "mdi:home") -> dict[str, Any]:
    return {
        "card": {
            "type": "custom:button-card",
            "name": name,
            "icon": icon,
            "tap_action": {"action": "navigate", "navigation_path": ziel},
            "styles": {"card": [{"background": "none"}]},
        }
    }


def leiste_aus_buttons() -> dict[str, Any]:
    """Wie bei Jens: eine Button-Card mit Pfeilen und Knöpfen, fest am unteren Rand, in den Badges jeder Ansicht."""
    return {
        "type": "custom:button-card",
        "custom_fields": {
            "zurueck": {"card": {"type": "custom:button-card", "icon": "mdi:arrow-left", "tap_action": {"action": "navigate", "navigation_path": "back"}}},
            "haus": knopf("Haus", f"/{HAUS}/uebersicht"),
            "licht": knopf("Licht", f"/{HAUS}/licht", "mdi:lightbulb"),
            "system": knopf("System", f"/{HAUS}/system", "mdi:server"),
        },
        "styles": {
            "card": [{"position": "fixed"}, {"bottom": "0"}],
            "grid": [{"grid-template-areas": '"zurueck haus licht system"'}, {"grid-template-columns": "repeat(4, 1fr)"}],
            "custom_fields": {"haus": [{"justify-self": "center"}], "system": [{"justify-self": "center"}]},
        },
    }


KONRAD_KNOPF = knopf("Kaffeevollautomat", f"/{HAUS}/kaffee-konrad", "mdi:coffee")


async def test_konrad_in_der_button_card_leiste(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    hass_ws_client: WebSocketGenerator,
    konrad: Konrad,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Konrad wird als Knopf hinter „System“ eingefügt, das Raster wächst, der Konrad-Reiter bekommt die Leiste als Badge."""
    uebersicht = {
        "title": "Übersicht", "path": "uebersicht", "type": "sections",
        "badges": [{"type": "entity", "entity": KAFFEEMASCHINE}, leiste_aus_buttons()],
        "sections": [{"type": "grid", "cards": [{"type": "markdown", "content": "Haus"}]}],
    }
    licht = {"title": "Licht", "path": "licht", "type": "sections", "sections": [], "badges": [leiste_aus_buttons()]}
    await haus_anlegen(hass_ws_client, home_assistant, {"views": [uebersicht, licht]})

    code, ausgabe, fehler = await dashboard_einrichten(
        home_assistant, client, capsys, hass_access_token, "--personen", "Jens", "--auch-in", HAUS
    )
    assert code == 0, fehler
    assert f"✓ Reiter „Kaffeevollautomat“ im Dashboard „{HAUS}“ angelegt, auch in der Navigationsleiste" in ausgabe
    config = await haus_config(hass_ws_client, home_assistant)
    for ansicht in config["views"][:2]:
        leiste = ansicht["badges"][-1]
        assert list(leiste["custom_fields"]) == ["zurueck", "haus", "licht", "system", "kaffeevollautomat"]
        assert leiste["custom_fields"]["kaffeevollautomat"] == KONRAD_KNOPF
        assert leiste["custom_fields"]["system"] == knopf("System", f"/{HAUS}/system", "mdi:server")  # Vorlage unverändert
        assert leiste["styles"]["grid"] == [
            {"grid-template-areas": '"zurueck haus licht system kaffeevollautomat"'},
            {"grid-template-columns": "repeat(5, 1fr)"},
        ]
        assert leiste["styles"]["custom_fields"]["kaffeevollautomat"] == [{"justify-self": "center"}]
    assert config["views"][0]["badges"][0] == {"type": "entity", "entity": KAFFEEMASCHINE}
    reiter = config["views"][2]
    assert reiter["badges"][-1] == config["views"][0]["badges"][-1]  # die Leiste liegt beim Reiter auch in den Badges
    assert reiter["badges"][:-1] == (await ws_befehl(hass_ws_client, home_assistant, type="lovelace/config", url_path=installieren.DASHBOARD_URL))["views"][0]["badges"]
    assert all(k["type"] != "custom:button-card" for s in reiter["sections"] for k in s["cards"])

    # Zweiter Lauf: nichts verdoppelt sich.
    code, ausgabe, fehler = await dashboard_einrichten(home_assistant, client, capsys, hass_access_token, "--personen", "Jens")
    assert code == 0, fehler
    config = await haus_config(hass_ws_client, home_assistant)
    assert list(config["views"][0]["badges"][-1]["custom_fields"]) == ["zurueck", "haus", "licht", "system", "kaffeevollautomat"]
    assert config["views"][0]["badges"][-1]["styles"]["grid"][1] == {"grid-template-columns": "repeat(5, 1fr)"}
    assert len(config["views"][2]["badges"]) == len(reiter["badges"])

    # Aus: Knopf, Raster und Reiter wie vorher.
    code, _, fehler = await dashboard_einrichten(
        home_assistant, client, capsys, hass_access_token, "--personen", "Jens", "--auch-in", "aus"
    )
    assert code == 0, fehler
    assert (await haus_config(hass_ws_client, home_assistant))["views"] == [uebersicht, licht]


def test_raster_der_leiste_erweitern_und_verkleinern() -> None:
    """Spalten als Liste statt repeat, Bereiche über zwei Zeilen, Raster als Wörterbuch."""
    karte = {
        "type": "custom:button-card",
        "custom_fields": {"a": knopf("A", "/x/a"), "b": knopf("B", "/x/b"), "c": knopf("C", "/x/c")},
        "styles": {"grid": {"grid-template-areas": '"a b c" "a b c"', "grid-template-columns": "1fr 2fr 1fr"}},
    }
    assert installieren.ist_leiste(karte)
    assert installieren.leiste_feld_einfuegen(karte, "/x/kaffee-konrad", "Konrad") is True
    assert karte["custom_fields"]["konrad"]["card"]["tap_action"] == {"action": "navigate", "navigation_path": "/x/kaffee-konrad"}
    assert karte["styles"]["grid"] == {"grid-template-areas": '"a b c konrad" "a b c konrad"', "grid-template-columns": "1fr 2fr 1fr 1fr"}
    assert installieren.leiste_feld_einfuegen(karte, "/x/kaffee-konrad", "Konrad") is True  # schon drin, nichts doppelt
    assert list(karte["custom_fields"]) == ["a", "b", "c", "konrad"]
    assert installieren.leiste_feld_entfernen(karte, "/x/kaffee-konrad") is True
    assert list(karte["custom_fields"]) == ["a", "b", "c"]
    assert karte["styles"]["grid"] == {"grid-template-areas": '"a b c" "a b c"', "grid-template-columns": "1fr 2fr 1fr"}
    assert installieren.leiste_feld_entfernen(karte, "/x/kaffee-konrad") is False
    # Zwei Knöpfe sind keine Leiste; ohne navigierenden Knopf gibt es keine Vorlage.
    assert not installieren.ist_leiste({"type": "custom:button-card", "custom_fields": {"a": knopf("A", "/x/a"), "b": knopf("B", "/x/b")}})
    assert installieren.leiste_feld_einfuegen({"type": "custom:button-card", "custom_fields": {"a": {"card": {"type": "markdown"}}}}, "/x/k", "K") is False


async def test_dashboard_zeigen_nennt_die_leiste(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    hass_ws_client: WebSocketGenerator,
    konrad: Konrad,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ansicht = {"title": "Übersicht", "path": "uebersicht", "type": "sections", "sections": [], "badges": [leiste_aus_buttons()]}
    await haus_anlegen(hass_ws_client, home_assistant, {"views": [ansicht]})
    code, ausgabe, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token, "--dashboard-zeigen", HAUS)
    assert code == 0, fehler
    assert "  - custom:button-card  ← Navigationsleiste" in ausgabe.splitlines()
    assert "    - custom:button-card  name=System" in ausgabe.splitlines()
    assert "Navigationsleiste im Wortlaut (erste gefundene):" in ausgabe
    assert json.loads(ausgabe.split("Navigationsleiste im Wortlaut (erste gefundene):\n", 1)[1]) == leiste_aus_buttons()



def jens_leiste() -> dict[str, Any]:
    """Nachbau der Leiste aus Jens’ Haus-Dashboard: Pfeile mit JavaScript, neun Knöpfe, repeat(9, …) mit Handy-Variante."""
    ziele = {
        "haus": "/haus-uebersicht/uebersicht", "licht": "/haus-uebersicht/licht", "lueftung": "/haus-lueftung/vent",
        "heizung": "/haus-heizung/raeume", "strom": "/solar-pv/pv", "garten": "/haus-garten/garten",
        "steuern": "/haus-uebersicht/steuern", "medien": "/haus-uebersicht/medien", "system": "/haus-uebersicht/system",
    }
    aktiv = {"card": [{"background": "rgba(138, 180, 248, 0.16)"}], "icon": [{"color": "#8ab4f8"}]}
    normal = {"card": [{"background": "transparent"}], "icon": [{"color": "rgba(255, 255, 255, 0.64)"}]}
    felder: dict[str, Any] = {
        "zurueck": {"card": {"type": "custom:button-card", "icon": "mdi:arrow-left", "name": "",
                             "tap_action": {"action": "javascript", "javascript": "[[[ window.history.back(); ]]]"}}, "do_not_eval": True},
        "vor": {"card": {"type": "custom:button-card", "icon": "mdi:arrow-right", "name": "",
                         "tap_action": {"action": "javascript", "javascript": "[[[ window.history.forward(); ]]]"}}, "do_not_eval": True},
    }
    for name, ziel in ziele.items():
        felder[name] = {
            "card": {
                "type": "custom:button-card", "name": name.capitalize(), "icon": "mdi:home", "show_name": True,
                "tap_action": {"action": "navigate", "navigation_path": ziel},
                "styles": copy.deepcopy(aktiv if name == "haus" else normal),
                "extra_styles": "ha-card:active { transform: scale(0.94); }",
            },
            "do_not_eval": True,
        }
    return {
        "type": "custom:button-card",
        "variables": {"nav_marker": "navigationsleiste"},
        "styles": {
            "card": [{"padding": "6px"}],
            "grid": [
                {"grid-template-areas": '"zurueck vor haus licht lueftung heizung strom garten steuern medien system"'},
                {"grid-template-columns": "52px 52px repeat(9, minmax(0, 1fr))"},
                {"grid-template-rows": "auto"},
                {"column-gap": "4px"},
            ],
            "custom_fields": {name: [{"min-width": "0"}] for name in felder},
        },
        "custom_fields": felder,
        "extra_styles": "@media (max-width: 720px) { #container { grid-template-columns: 38px 38px repeat(9, minmax(0, 1fr)) !important; } }",
        "grid_options": {"columns": "full", "rows": "auto"},
    }


def test_leiste_wie_bei_jens_spalten_mit_repeat_und_handy_variante() -> None:
    """repeat(9, …) wird zu repeat(10, …), auch in der Handy-Variante; ein Schaden der früheren Fassung wird repariert."""
    url = "/haus-uebersicht/kaffee-konrad"
    leiste = jens_leiste()
    vorher = copy.deepcopy(leiste)
    assert installieren.ist_leiste(leiste)
    assert installieren.leiste_feld_einfuegen(leiste, url, "Konrad") is True
    assert list(leiste["custom_fields"]) == ["zurueck", "vor", "haus", "licht", "lueftung", "heizung", "strom", "garten", "steuern", "medien", "system", "konrad"]
    konrad = leiste["custom_fields"]["konrad"]["card"]
    assert konrad["name"] == "Konrad" and konrad["icon"] == "mdi:coffee" and konrad["tap_action"]["navigation_path"] == url
    assert konrad["styles"] == leiste["custom_fields"]["system"]["card"]["styles"]  # wie System: nicht hervorgehoben
    assert leiste["styles"]["grid"][0] == {"grid-template-areas": '"zurueck vor haus licht lueftung heizung strom garten steuern medien system konrad"'}
    assert leiste["styles"]["grid"][1] == {"grid-template-columns": "52px 52px repeat(10, minmax(0, 1fr))"}
    assert leiste["styles"]["grid"][2:] == [{"grid-template-rows": "auto"}, {"column-gap": "4px"}]
    assert leiste["extra_styles"] == "@media (max-width: 720px) { #container { grid-template-columns: 38px 38px repeat(10, minmax(0, 1fr)) !important; } }"
    assert leiste["styles"]["custom_fields"]["konrad"] == [{"min-width": "0"}]

    # Der Schaden der früheren Fassung („… 1fr))“ angehängt) wird beim nächsten Lauf repariert.
    leiste["styles"]["grid"][1]["grid-template-columns"] = "52px 52px repeat(9, minmax(0, 1fr)) 1fr))"
    assert installieren.leiste_feld_einfuegen(leiste, url, "Konrad") is True
    assert leiste["styles"]["grid"][1] == {"grid-template-columns": "52px 52px repeat(10, minmax(0, 1fr))"}
    assert list(leiste["custom_fields"])[-1] == "konrad" and list(leiste["custom_fields"]).count("konrad") == 1

    assert installieren.leiste_feld_entfernen(leiste, url) is True
    assert leiste == vorher


def test_hervorhebung_auf_dem_konrad_reiter() -> None:
    """Auf dem Konrad-Reiter ist der Konrad-Knopf hervorgehoben, „Haus“ nicht mehr."""
    url = "/haus-uebersicht/kaffee-konrad"
    leiste = jens_leiste()
    installieren.leiste_feld_einfuegen(leiste, url, "Konrad")
    aktiv = copy.deepcopy(leiste["custom_fields"]["haus"]["card"]["styles"])
    normal = copy.deepcopy(leiste["custom_fields"]["konrad"]["card"]["styles"])
    installieren._hervorhebung_tauschen(leiste, "uebersicht", url)
    assert leiste["custom_fields"]["konrad"]["card"]["styles"] == aktiv
    assert leiste["custom_fields"]["haus"]["card"]["styles"] == normal
    assert leiste["custom_fields"]["system"]["card"]["styles"] == normal
    # Ohne passenden Knopf zur Ansicht ändert sich nichts.
    vorher = copy.deepcopy(leiste)
    installieren._hervorhebung_tauschen(leiste, "gibt-es-nicht", url)
    assert leiste == vorher


@pytest.mark.parametrize(
    ("spalten", "mehr", "weniger"),
    [
        ("52px 52px repeat(9, minmax(0, 1fr))", "52px 52px repeat(10, minmax(0, 1fr))", "52px 52px repeat(8, minmax(0, 1fr))"),
        ("repeat(4, 1fr)", "repeat(5, 1fr)", "repeat(3, 1fr)"),
        ("1fr 2fr minmax(0, 1fr)", "1fr 2fr minmax(0, 1fr) minmax(0, 1fr)", "1fr 2fr"),
        ("38px 38px repeat(9, minmax(0, 1fr)) !important", "38px 38px repeat(10, minmax(0, 1fr)) !important", "38px 38px repeat(8, minmax(0, 1fr)) !important"),
        ("auto", "auto auto", "auto"),
    ],
)
def test_spalten_erweitern_und_verkleinern(spalten: str, mehr: str, weniger: str) -> None:
    assert installieren._spalten_erweitern(spalten) == mehr
    assert installieren._spalten_verkleinern(spalten) == weniger


def test_spalten_zaehlen_und_reparieren() -> None:
    assert installieren._spalten_zaehlen("52px 52px repeat(9, minmax(0, 1fr))") == 11
    assert installieren._spalten_zaehlen("1fr") == 1
    assert installieren._css_teile("a  minmax(0, 1fr)   b") == ["a", "minmax(0, 1fr)", "b"]
    # Spalten, die sich von selbst anpassen oder nie zu den Bereichen passten, bleiben wie sie sind.
    for spalten in ("repeat(auto-fill, minmax(60px, 1fr))", "1fr 1fr 1fr 1fr 1fr 1fr 1fr 1fr 1fr 1fr 1fr 1fr 1fr 1fr 1fr"):
        karte = {"styles": {"grid": [{"grid-template-areas": '"a b c"'}, {"grid-template-columns": spalten}]}}
        installieren._raster_angleichen(karte)
        assert karte["styles"]["grid"][1]["grid-template-columns"] == spalten
    assert installieren._spalten_zaehlen("repeat(3, 1fr 2fr) auto !important") == 7
    assert installieren._spalten_reparieren("52px 52px repeat(9, minmax(0, 1fr)) 1fr))") == "52px 52px repeat(9, minmax(0, 1fr))"
    assert installieren._spalten_reparieren("1fr 1fr") == "1fr 1fr"


# --- Prüfung (--pruefen): die letzten Morgen -----------------------------------


@pytest.fixture
def startzeit(freezer: FrozenDateTimeFactory) -> FrozenDateTimeFactory:
    """Die Uhr steht schon vor dem Start von Home Assistant – so landet alles zur passenden Zeit im Verlauf."""
    freezer.move_to(um("12:00:00", "2026-11-28"))
    return freezer


@pytest.fixture
async def verlauf(
    startzeit: FrozenDateTimeFactory, recorder_mock: Recorder, home_assistant: HomeAssistant, kaffeemaschine: None
) -> FrozenDateTimeFactory:
    """Home Assistant mit Recorder und Verlaufs-API – wie bei Jens (default_config). Die Reihenfolge zählt:
    erst die Uhr, dann der Recorder, dann alles andere – sonst fehlt der Anfang im Verlauf."""
    assert await async_setup_component(home_assistant, "history", {})
    await home_assistant.async_block_till_done()
    return startzeit


def maschine_verfuegbar(hass: HomeAssistant, verfuegbar: bool) -> None:
    """Home Connect verliert die Verbindung zur Maschine – oder hat sie wieder."""
    schalter = hass.data["entity_components"]["switch"].get_entity(KAFFEEMASCHINE)
    assert schalter is not None
    schalter._attr_available = verfuegbar
    schalter.async_write_ha_state()


async def alarm(hass: HomeAssistant, freezer: FrozenDateTimeFactory, uhrzeit: str, tag: str, zustand: str) -> None:
    freezer.move_to(um(uhrzeit, tag))
    hass.states.async_set(ALARMANLAGE, zustand, {"friendly_name": "Alarmanlage"})
    await hass.async_block_till_done()


def frischer_token(hass: HomeAssistant, benutzer: MockUser) -> str:
    """Ein neuer Zugangstoken – der aus der Fixture gilt nur 30 Minuten, und hier springt die Uhr um Tage."""
    refresh_token = next(iter(benutzer.refresh_tokens.values()))
    return hass.auth.async_create_access_token(refresh_token)


async def test_pruefen_erklaert_die_letzten_morgen(
    verlauf: FrozenDateTimeFactory,
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    hass_admin_user: MockUser,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fünf Morgen, fünf Geschichten: alles gut, Maschine ohne Verbindung, Unscharf aus „nicht verfügbar“,
    vor dem Zeitfenster unscharf, den ganzen Morgen scharf – --pruefen erklärt jeden einzeln."""
    freezer = verlauf
    code, _, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token)
    assert code == 0, fehler

    # So 29.11.: alles gut
    await alarm(home_assistant, freezer, "06:30:00", "2026-11-29", "disarmed")
    assert home_assistant.states.get(KAFFEEMASCHINE).state == "on"
    freezer.move_to(um("08:00:00", "2026-11-29"))
    await maschine(home_assistant, False)
    await alarm(home_assistant, freezer, "22:30:00", "2026-11-29", "armed_night")

    # Mo 30.11.: Home Connect hat keine Verbindung – Home Assistant verwirft den Einschaltbefehl ohne Fehler
    freezer.move_to(um("05:30:00", "2026-11-30"))
    maschine_verfuegbar(home_assistant, False)
    await alarm(home_assistant, freezer, "06:35:00", "2026-11-30", "disarmed")
    assert home_assistant.states.get(KAFFEEMASCHINE).state == "unavailable"
    freezer.move_to(um("07:10:00", "2026-11-30"))
    maschine_verfuegbar(home_assistant, True)
    assert home_assistant.states.get(KAFFEEMASCHINE).state == "off"
    await alarm(home_assistant, freezer, "22:30:00", "2026-11-30", "armed_night")

    # Di 01.12.: die Alarmanlage kommt aus „nicht verfügbar“ – zählt nicht
    await alarm(home_assistant, freezer, "06:00:00", "2026-12-01", "unavailable")
    await alarm(home_assistant, freezer, "06:40:00", "2026-12-01", "disarmed")
    assert home_assistant.states.get(KAFFEEMASCHINE).state == "off"
    await alarm(home_assistant, freezer, "22:30:00", "2026-12-01", "armed_night")

    # Mi 02.12.: vor dem Zeitfenster unscharf geschaltet
    await alarm(home_assistant, freezer, "04:40:00", "2026-12-02", "disarmed")
    assert home_assistant.states.get(KAFFEEMASCHINE).state == "off"
    await alarm(home_assistant, freezer, "22:30:00", "2026-12-02", "armed_night")

    # Do 03.12.: bleibt scharf – jetzt ist es 10:00 Uhr
    freezer.move_to(um("10:00:00", "2026-12-03"))
    await async_wait_recording_done(home_assistant)

    code, ausgabe, fehler = await skript(
        home_assistant, client, capsys, "--token", frischer_token(home_assistant, hass_admin_user), "--pruefen", "--tage", "5"
    )
    assert code == 0, fehler
    zeilen = ausgabe.splitlines()
    assert "Prüfung – Stand jetzt:" in zeilen
    # „zuletzt ausgelöst“ zählt nur Läufe, deren Bedingungen passten – der um 04:40 am 02.12. zählt nicht.
    assert f"  Automation „{installieren.ALIAS}“: eingeschaltet, zuletzt ausgelöst Mo 30.11. 06:35" in zeilen
    assert f"  Alarmanlage {ALARMANLAGE} („Alarmanlage“): „armed_night“ (seit Mi 02.12. 22:30)" in zeilen
    assert f"  Kaffeemaschine {KAFFEEMASCHINE}: aus (seit Mo 30.11. 07:10)" in zeilen
    assert "  Home Connect: „Home Connect“ geladen" in zeilen
    assert "Die letzten 5 Morgen (Zeitfenster 05:00–09:00 Uhr):" in zeilen
    anfang = zeilen.index("Die letzten 5 Morgen (Zeitfenster 05:00–09:00 Uhr):")
    morgen = zeilen[anfang + 1 : anfang + 26]
    kopf = f"  Alarmanlage {ALARMANLAGE} („Alarmanlage“): "
    assert morgen == [
        "Do 03.12.:",
        kopf + "„armed_night“ seit Mi 02.12. 22:30, kein Wechsel im Zeitfenster",
        "  Automation: nicht gelaufen",
        "  Kaffeemaschine: blieb aus",
        "  ⚠ Laut Home Assistant blieb die Alarmanlage den ganzen Morgen „armed_night“ – das Unscharfschalten kam "
        "dort nicht an. Wird inzwischen über eine andere Entität unscharf geschaltet? (Keine andere Alarm-Entität "
        "hat sich in der Zeit geändert.)",
        "Mi 02.12.:",
        kopf + "„disarmed“ seit 04:40, kein Wechsel im Zeitfenster",
        "  Automation: nicht gelaufen",
        "  Kaffeemaschine: blieb aus",
        "  ⚠ Die Alarmanlage wurde schon um 04:40 unscharf geschaltet – vor dem Zeitfenster (05:00–09:00 Uhr), "
        "deshalb blieb die Maschine aus. Die Automation hat das gesehen und wegen der Uhrzeit nichts getan. "
        "Soll die Maschine auch so früh angehen: python3 installieren.py --von 04:30",
        "Di 01.12.:",
        kopf + "„armed_night“ seit Mo 30.11. 22:30, 06:00 → „nicht verfügbar“, 06:40 → „disarmed“ "
        "(aus „nicht verfügbar“ – zählt nicht)",
        "  Automation: nicht gelaufen",
        "  Kaffeemaschine: blieb aus",
        "  ⚠ Das Unscharfschalten um 06:40 kam aus „nicht verfügbar“ – so meldet sich die Alarmanlage nach einem "
        "Neustart der Zentrale, ihrer Integration oder von Home Assistant. Solche Wechsel übergeht die Automation "
        "absichtlich, damit die Maschine nicht bei jedem Neustart angeht. Passiert das öfter, verliert Home "
        "Assistant morgens die Verbindung zur Alarmanlage – dann dort nachsehen.",
        "Mo 30.11.:",
        kopf + "„armed_night“ seit So 29.11. 22:30, 06:35 → „disarmed“",
        "  Automation: lief um 06:35 → Kaffeemaschine eingeschaltet",
        "  Kaffeemaschine: blieb aus, nicht verfügbar 05:30–07:10 (keine Verbindung zu Home Connect)",
        "  ⚠ Die Automation lief um 06:35, aber die Kaffeemaschine war in Home Assistant gerade „nicht verfügbar“ "
        "(keine Verbindung zu Home Connect) – Home Assistant hat den Einschaltbefehl deshalb verworfen, ohne einen "
        "Fehler zu melden. Hilft: Home Connect neu laden (python3 installieren.py --home-connect-neu-laden – oder in "
        "Home Assistant unter Einstellungen → Geräte & Dienste → Home Connect; steht dort eine Meldung zur Anmeldung?) "
        "und die Maschine im WLAN lassen (Standby, nicht am Netzschalter aus).",
        "So 29.11.:",
        kopf + "„armed_night“ seit Sa 28.11. 12:00, 06:30 → „disarmed“",
        "  Automation: lief um 06:30 → Kaffeemaschine eingeschaltet",
        "  Kaffeemaschine: an um 06:30 (durch die Automation), aus um 08:00",
        "  ✓ Alles gut: Die Kaffeemaschine ging um 06:30 durch die Automation an.",
    ]
    assert "Urteil: Es ist kein Licht an der Maschine eingerichtet (--licht)." in zeilen
    # Die Läufe in der Zeit von Home Assistant (nicht der des Rechners, auf dem das Skript läuft)
    laeufe = zeilen.index(f"Letzte Läufe „{installieren.ALIAS}“:")
    assert zeilen[laeufe + 1 : laeufe + 4] == [
        "  02.12. 04:40:00  Alarmanlage → disarmed → außerhalb des Zeitfensters.",
        "  30.11. 06:35:00  Alarmanlage → disarmed → Kaffeemaschine eingeschaltet.",
        "  29.11. 06:30:00  Alarmanlage → disarmed → Kaffeemaschine eingeschaltet.",
    ]
    assert len(gespeicherte_automationen(home_assistant)) == 1  # nichts geändert

    # Nur ein Morgen, mitten im Zeitfenster: läuft noch, noch nichts passiert.
    freezer.move_to(um("06:10:00", "2026-12-04"))
    await async_wait_recording_done(home_assistant)
    code, ausgabe, fehler = await skript(
        home_assistant, client, capsys, "--token", frischer_token(home_assistant, hass_admin_user), "--pruefen", "--tage", "1"
    )
    assert code == 0, fehler
    zeilen = ausgabe.splitlines()
    anfang = zeilen.index("Der letzte Morgen (Zeitfenster 05:00–09:00 Uhr):")
    # Scharf seit mehr als einem Tag vor dem Morgen: der Verlauf kennt nur noch den Beginn der Abfrage.
    assert zeilen[anfang + 1 : anfang + 6] == [
        "Fr 04.12. (Zeitfenster läuft noch):",
        kopf + "„armed_night“ spätestens seit Do 03.12. 05:00, kein Wechsel im Zeitfenster",
        "  Automation: nicht gelaufen",
        "  Kaffeemaschine: blieb aus",
        "  → Noch kein Unscharfschalten – das Zeitfenster läuft noch.",
    ]


async def test_pruefen_automation_ausgeschaltet_und_home_connect_anmeldung(
    verlauf: FrozenDateTimeFactory,
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    hass_admin_user: MockUser,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Ist die Automation aus, sagt --pruefen das am Morgen und oben – und eine fällige Home-Connect-Anmeldung auch."""
    freezer = verlauf
    code, _, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token)
    assert code == 0, fehler
    [automation] = home_assistant.states.async_all("automation")
    freezer.move_to(um("20:00:00", "2026-11-28"))
    await home_assistant.services.async_call("automation", "turn_off", {"entity_id": automation.entity_id}, blocking=True)
    await alarm(home_assistant, freezer, "06:30:00", "2026-11-29", "disarmed")
    assert home_assistant.states.get(KAFFEEMASCHINE).state == "off"

    [eintrag] = home_assistant.config_entries.async_entries(HOME_CONNECT)
    eintrag.async_start_reauth(home_assistant)
    await home_assistant.async_block_till_done()

    freezer.move_to(um("10:00:00", "2026-11-29"))
    await async_wait_recording_done(home_assistant)
    code, ausgabe, fehler = await skript(
        home_assistant, client, capsys, "--token", frischer_token(home_assistant, hass_admin_user), "--pruefen", "--tage", "1"
    )
    assert code == 0, fehler
    zeilen = ausgabe.splitlines()
    assert f"  Automation „{installieren.ALIAS}“: ⚠ AUSGESCHALTET – so läuft sie nicht, noch nie ausgelöst" in zeilen
    assert (
        "  ⚠ Home Connect: „Home Connect“ geladen; verlangt eine neue Anmeldung → In Home Assistant unter "
        "Einstellungen → Geräte & Dienste → Home Connect neu anmelden." in zeilen
    )
    assert "    Im Protokoll von Home Assistant steht nichts zu Home Connect (seit dem letzten Neustart)." in zeilen
    anfang = zeilen.index("Der letzte Morgen (Zeitfenster 05:00–09:00 Uhr):")
    assert zeilen[anfang + 1 : anfang + 6] == [
        "So 29.11.:",
        f"  Alarmanlage {ALARMANLAGE} („Alarmanlage“): „armed_night“ seit Sa 28.11. 12:00, 06:30 → „disarmed“",
        "  Automation: ausgeschaltet seit Sa 28.11. 20:00",
        "  Kaffeemaschine: blieb aus",
        "  ⚠ Die Automation war ausgeschaltet – deshalb blieb die Maschine aus. Einschalten: in Home Assistant unter "
        f"Einstellungen → Automationen & Szenen den Schalter bei „{installieren.ALIAS}“ umlegen.",
    ]


def test_morgen_erklaeren_sonderfaelle() -> None:
    """Die Urteile, die sich im echten Home Assistant schlecht nachspielen lassen: Neustart, Fehler beim
    Einschalten, Maschine galt als an, Befehl ohne Wirkung, von Hand eingeschaltet, nach dem Zeitfenster,
    andere Entität, keine Daten."""
    zone = BERLIN
    tag = "2026-12-02"

    def z(uhrzeit: str, datum: str = tag) -> datetime:
        return um(uhrzeit, datum)

    def reihe(zeit: datetime, zustand: str, aktualisiert: datetime | None = None) -> dict[str, Any]:
        return {"zeit": zeit, "zustand": zustand, "aktualisiert": aktualisiert or zeit, "attribute": {}}

    fenster = (z("05:00:00"), z("09:00:00"), z("09:00:00"))
    anlage = "sensor.vollschutz"
    scharf_dann_unscharf = [reihe(z("22:00:00", "2026-12-01"), "Scharf"), reihe(z("06:41:00"), "Unscharf")]
    automation_an = [reihe(z("12:00:00", "2026-11-20"), "on")]

    def lauf(zeit: str, trace: dict[str, Any], **extra: Any) -> dict[str, Any]:
        return {"timestamp": {"start": z(zeit).isoformat()}, "trace": trace, **extra}

    def erklaeren(**teile: Any) -> list[str]:
        daten = {
            "anlagen": {anlage: scharf_dann_unscharf},
            "unscharf": "Unscharf",
            "maschine": [reihe(z("20:00:00", "2026-12-01"), "off")],
            "automation": automation_an,
            "laeufe": [],
            "namen": {anlage: "Vollschutz"},
            "von": "05:00",
            "bis": "09:00",
            "kandidaten": {},
        }
        daten.update(teile)
        return installieren.morgen_erklaeren(fenster, daten, zone)

    # Home Assistant startete kurz vor dem Unscharfschalten neu: der Zustand der Automation wird neu gesetzt.
    zeilen = erklaeren(automation=automation_an + [reihe(z("06:39:00"), "on")])
    assert zeilen[:3] == [
        "Mi 02.12.:",
        "  Alarmanlage sensor.vollschutz („Vollschutz“): „Scharf“ seit Di 01.12. 22:00, 06:41 → „Unscharf“",
        "  Automation: nicht gelaufen",
    ]
    assert zeilen[4] == (
        "  ⚠ Die Alarmanlage wurde um 06:41 unscharf, aber Home Assistant startete um 06:39 gerade neu "
        "(Update oder Neustart?) – in dem Moment lief keine Automation."
    )
    # Unscharf, aber kein Lauf und kein Neustart: Auslöser prüfen.
    zeilen = erklaeren()
    assert zeilen[4].startswith("  ⚠ Die Alarmanlage wurde um 06:41 unscharf, die Automation lief aber nicht. Prüfe in Home Assistant")
    assert "sensor.vollschutz → „Unscharf“" in zeilen[4]

    # Ein Lauf erkennt man an Einträgen, bei denen sich nur Attribute geändert haben.
    gelaufen = automation_an + [reihe(z("12:00:00", "2026-11-20"), "on", z("06:41:01")), reihe(z("12:00:00", "2026-11-20"), "on", z("06:41:03"))]
    # Fehler beim Einschalten (aus der Ablaufverfolgung).
    schief = lauf("06:41:01", {"action/0": [{"error": "x"}]}, error="Home Connect antwortet nicht", script_execution="error")
    zeilen = erklaeren(automation=gelaufen, laeufe=[schief])
    assert zeilen[2] == "  Automation: lief um 06:41 → Einschalten fehlgeschlagen: Home Connect antwortet nicht"
    assert zeilen[4].startswith("  ⚠ Die Automation lief um 06:41, das Einschalten schlug fehl: Home Connect antwortet nicht. Hilft:")
    # Die Maschine galt schon als an.
    schon_an = lauf("06:41:01", {"condition/1": [{"result": {"result": False}}]}, script_execution="failed_conditions")
    zeilen = erklaeren(automation=gelaufen, laeufe=[schon_an], maschine=[reihe(z("23:00:00", "2026-12-01"), "on")])
    assert zeilen[2] == "  Automation: lief um 06:41 → Kaffeemaschine war schon an"
    assert zeilen[3] == "  Kaffeemaschine: war schon an seit Di 01.12. 23:00"
    assert zeilen[4].startswith("  ⚠ Die Automation lief um 06:41, hielt die Maschine aber für eingeschaltet (Home Connect meldete „an“ seit Di 01.12. 23:00)")
    # Befehl gegeben, Maschine meldet sich nicht – ohne Einzelheiten in der Ablaufverfolgung.
    zeilen = erklaeren(automation=gelaufen)
    assert zeilen[2] == "  Automation: lief um 06:41 (Einzelheiten nicht mehr in der Ablaufverfolgung)"
    assert zeilen[4].startswith("  ⚠ Die Automation lief um 06:41 und Home Assistant hat den Einschaltbefehl an Home Connect gegeben, die Maschine meldete sich aber nicht als an.")
    assert zeilen[4].endswith("(Einzelheiten dieses Laufs stehen nicht mehr in der Ablaufverfolgung.)")
    # Von Hand eingeschaltet, lange nach dem Lauf.
    gut = lauf("06:41:01", {"action/0": [{"result": {}}]})
    zeilen = erklaeren(automation=gelaufen, laeufe=[gut], maschine=[reihe(z("20:00:00", "2026-12-01"), "off"), reihe(z("07:30:00"), "on")])
    assert zeilen[3] == "  Kaffeemaschine: an um 07:30 (von Hand oder per App)"
    assert zeilen[4].startswith("  ⚠ Die Automation lief um 06:41, die Maschine ging aber erst um 07:30 an – von Hand oder per App.")
    # Direkt nach dem Lauf an: alles gut – auch wenn die Ablaufverfolgung nichts mehr weiß.
    zeilen = erklaeren(automation=gelaufen, maschine=[reihe(z("20:00:00", "2026-12-01"), "off"), reihe(z("06:41:20"), "on"), reihe(z("08:30:00"), "off")])
    assert zeilen[3:] == [
        "  Kaffeemaschine: an um 06:41 (durch die Automation), aus um 08:30",
        "  ✓ Alles gut: Die Kaffeemaschine ging um 06:41 durch die Automation an.",
    ]
    # Zeitzone verstellt: die Automation hielt 06:41 für außerhalb des Zeitfensters.
    daneben = lauf("06:41:01", {"condition/0": [{"result": {"result": False}}]}, script_execution="failed_conditions")
    zeilen = erklaeren(automation=gelaufen, laeufe=[daneben])
    assert zeilen[4].startswith("  ⚠ Die Automation hielt 06:41 für außerhalb des Zeitfensters 05:00–09:00 Uhr – stimmt die Zeitzone")

    # Den ganzen Morgen scharf, unscharf erst um 09:20 – und eine andere Entität, die sich geändert hat.
    spaet = [reihe(z("22:00:00", "2026-12-01"), "Scharf"), reihe(z("09:20:00"), "Unscharf")]
    zeilen = erklaeren(anlagen={anlage: spaet})
    assert zeilen[1] == "  Alarmanlage sensor.vollschutz („Vollschutz“): „Scharf“ seit Di 01.12. 22:00, kein Wechsel im Zeitfenster"
    assert zeilen[4] == (
        "  ⚠ Laut Home Assistant blieb die Alarmanlage den ganzen Morgen „Scharf“ – unscharf wurde sie erst um 09:20, "
        "nach dem Zeitfenster (bis 09:00 Uhr). Soll die Maschine dann noch angehen: python3 installieren.py --bis 09:30"
    )
    stumm = [reihe(z("22:00:00", "2026-12-01"), "Scharf")]
    anderer = {"sensor.huellschutz": [reihe(z("22:00:00", "2026-12-01"), "Scharf"), reihe(z("06:41:00"), "Unscharf")]}
    zeilen = erklaeren(anlagen={anlage: stumm}, kandidaten=anderer)
    assert zeilen[4].endswith(
        "Wird inzwischen über eine andere Entität unscharf geschaltet? In der Zeit haben sich geändert: "
        "sensor.huellschutz 06:41 → „Unscharf“. Passt eine davon: python3 installieren.py --alarmanlage <entity_id>"
    )
    # Die ganze Nacht unscharf.
    zeilen = erklaeren(anlagen={anlage: [reihe(z("23:10:00", "2026-12-01"), "Unscharf")]})
    assert zeilen[4] == (
        "  ⚠ Die Alarmanlage war die ganze Nacht unscharf (seit Di 01.12. 23:10) – morgens gab es kein "
        "Unscharfschalten, also nichts, worauf die Automation reagieren konnte."
    )
    # Keine Verbindung zur Alarmanlage.
    zeilen = erklaeren(anlagen={anlage: [reihe(z("03:00:00"), "unavailable")]})
    assert zeilen[1] == "  Alarmanlage sensor.vollschutz („Vollschutz“): „nicht verfügbar“ seit 03:00, kein Wechsel im Zeitfenster"
    assert zeilen[4].startswith("  ⚠ Home Assistant hatte keine Verbindung zur Alarmanlage (sensor.vollschutz „nicht verfügbar“ seit 03:00)")
    # Gar keine Daten.
    zeilen = erklaeren(anlagen={anlage: []}, maschine=[], automation=[], automation_da=False)
    assert zeilen[1:] == [
        "  Alarmanlage sensor.vollschutz („Vollschutz“): keine Daten im Verlauf (Recorder)",
        "  Automation: nicht geladen",
        "  Kaffeemaschine: keine Daten im Verlauf (Recorder)",
        "  ? Ohne Verlauf der Alarmanlage lässt sich dieser Morgen nicht beurteilen – ist die Entität vom Recorder "
        "ausgeschlossen oder erst seit Kurzem in Home Assistant?",
    ]
    # Zwei Anlagen (Hüllschutz und Vollschutz): ein echtes Unscharfschalten reicht, die Maschine ging an.
    zwei = {anlage: scharf_dann_unscharf, "sensor.huellschutz": [reihe(z("22:00:00", "2026-12-01"), "Scharf")]}
    zeilen = erklaeren(anlagen=zwei, automation=gelaufen, maschine=[reihe(z("20:00:00", "2026-12-01"), "off"), reihe(z("06:41:30"), "on")])
    assert zeilen[2] == "  Alarmanlage sensor.huellschutz: „Scharf“ seit Di 01.12. 22:00, kein Wechsel im Zeitfenster"
    assert zeilen[-1] == "  ✓ Alles gut: Die Kaffeemaschine ging um 06:41 durch die Automation an."


def test_morgen_fenster_und_helfer() -> None:
    jetzt = um("10:00:00", "2026-12-03")
    fenster = installieren.morgen_fenster("05:00:00", "09:00:00", BERLIN, 3, jetzt)
    assert [(a.isoformat(), e.isoformat(), g.isoformat()) for a, e, g in fenster] == [
        ("2026-12-03T05:00:00+01:00", "2026-12-03T09:00:00+01:00", "2026-12-03T09:00:00+01:00"),
        ("2026-12-02T05:00:00+01:00", "2026-12-02T09:00:00+01:00", "2026-12-02T09:00:00+01:00"),
        ("2026-12-01T05:00:00+01:00", "2026-12-01T09:00:00+01:00", "2026-12-01T09:00:00+01:00"),
    ]
    # Vor dem heutigen Fenster zählt gestern als letzter Morgen; mitten im Fenster endet es „jetzt“.
    frueh = installieren.morgen_fenster("05:00:00", "09:00:00", BERLIN, 1, um("04:00:00", "2026-12-03"))
    assert [a.isoformat() for a, _, _ in frueh] == ["2026-12-02T05:00:00+01:00"]
    mitten = installieren.morgen_fenster("05:00:00", "09:00:00", BERLIN, 1, um("06:10:00", "2026-12-03"))
    assert [(a.isoformat(), e.isoformat(), g.isoformat()) for a, e, g in mitten] == [
        ("2026-12-03T05:00:00+01:00", "2026-12-03T06:10:00+01:00", "2026-12-03T09:00:00+01:00")
    ]
    # Ein Fenster über Mitternacht endet am nächsten Tag.
    nacht = installieren.morgen_fenster("22:00:00", "02:00:00", BERLIN, 1, um("23:00:00", "2026-12-03"))
    assert [(a.isoformat(), g.isoformat()) for a, _, g in nacht] == [("2026-12-03T22:00:00+01:00", "2026-12-04T02:00:00+01:00")]

    assert installieren._halbe_stunde(um("04:40:00"), BERLIN, vorher=True) == "04:30"
    assert installieren._halbe_stunde(um("04:10:00"), BERLIN, vorher=True) == "04:00"
    assert installieren._halbe_stunde(um("09:20:00"), BERLIN, vorher=False) == "09:30"
    assert installieren._halbe_stunde(um("09:30:00"), BERLIN, vorher=False) == "10:00"
    assert installieren._halbe_stunde(um("23:50:00"), BERLIN, vorher=False) == "23:30"
    assert installieren._uhr(um("06:41:00", "2026-12-02"), BERLIN, um("06:41:00", "2026-12-02").date()) == "06:41"
    assert installieren._uhr(um("06:41:00", "2026-12-02"), BERLIN, um("06:41:00", "2026-12-03").date()) == "Mi 02.12. 06:41"
    assert installieren._uhr(um("06:41:00", "2026-12-02"), BERLIN) == "Mi 02.12. 06:41"

    assert installieren.zeitzone("Europe/Berlin").key == "Europe/Berlin"
    assert installieren.zeitzone("Nirgendwo/Hier") is not None
    assert installieren.zeitzone(None) is not None
    assert installieren.anzahl_tage(" 7 ") == 7
    for falsch in ("0", "11", "drei"):
        with pytest.raises(argparse.ArgumentTypeError):
            installieren.anzahl_tage(falsch)
    assert installieren.zustandsname("unavailable") == "„nicht verfügbar“"
    assert installieren.zustandsname("Unscharf") == "„Unscharf“"


# --- Home Connect: Fehler beim Einrichten, Protokoll, neu laden -----------------------


PROTOKOLLDATEI = """\
2026-12-02 10:19:30.001 WARNING (MainThread) [homeassistant.components.sensor] Entity sensor.x is taking over 10 seconds
2026-12-02 10:19:33.123 ERROR (MainThread) [homeassistant.config_entries] Error setting up entry Home Connect for home_connect
Traceback (most recent call last):
  File "/usr/src/homeassistant/homeassistant/config_entries.py", line 777, in async_setup
    result = await component.async_setup_entry(hass, self)
  File "/usr/src/homeassistant/homeassistant/components/home_connect/__init__.py", line 88, in async_setup_entry
    await coordinator.async_setup()
  File "/usr/src/homeassistant/homeassistant/components/home_connect/coordinator.py", line 300, in async_setup
    appliances = await self.client.get_home_appliances()
aiohomeconnect.model.error.HomeConnectRequestError: Unable to reach Home Connect servers
2026-12-02 10:20:00.000 INFO (MainThread) [homeassistant.setup] Setup of domain api took 0.01 seconds
2026-12-02 12:00:00.000 ERROR (MainThread) [homeassistant.components.recorder] Something unrelated
"""


def test_protokolldatei_eintraege_und_zeilen() -> None:
    """Die Protokolldatei: Meldungen mit Zeit, Stufe, Quelle, Text – der Traceback hängt an der Meldung davor;
    gezeigt werden nur die Meldungen zu Home Connect, mit dem Ende des Tracebacks."""
    eintraege = installieren.protokolldatei_eintraege(PROTOKOLLDATEI, BERLIN)
    assert [(e["level"], e["name"]) for e in eintraege] == [
        ("WARNING", "homeassistant.components.sensor"),
        ("ERROR", "homeassistant.config_entries"),
        ("ERROR", "homeassistant.components.recorder"),
    ]
    fehler = eintraege[1]
    assert fehler["zeit"] == um("10:19:33", "2026-12-02")
    assert fehler["message"] == "Error setting up entry Home Connect for home_connect"
    assert fehler["exception"].startswith("Traceback (most recent call last):")
    assert fehler["exception"].endswith("HomeConnectRequestError: Unable to reach Home Connect servers")

    zeilen = installieren.protokoll_zeilen(eintraege, BERLIN, um("17:40:00", "2026-12-03"))
    assert zeilen == [
        "Mi 02.12. 10:19 ERROR [homeassistant.config_entries] Error setting up entry Home Connect for home_connect",
        '    File "/usr/src/homeassistant/homeassistant/components/home_connect/__init__.py", line 88, in async_setup_entry',
        "    await coordinator.async_setup()",
        '    File "/usr/src/homeassistant/homeassistant/components/home_connect/coordinator.py", line 300, in async_setup',
        "    appliances = await self.client.get_home_appliances()",
        "    aiohomeconnect.model.error.HomeConnectRequestError: Unable to reach Home Connect servers",
    ]
    # Aus dem Systemprotokoll: Zeit als Zeitstempel, Text als Liste, mehrfach aufgetreten – am selben Tag nur die Uhrzeit.
    system = [
        {
            "zeit": um("06:31:00", "2026-12-03"),
            "level": "WARNING",
            "name": "homeassistant.components.home_connect",
            "message": "Verbindung verloren | wird neu aufgebaut",
            "exception": "",
            "anzahl": 3,
        },
        {"zeit": None, "level": "ERROR", "name": "homeassistant.components.zha", "message": "egal", "exception": "", "anzahl": 1},
    ]
    assert installieren.protokoll_zeilen(system, BERLIN, um("17:40:00", "2026-12-03")) == [
        "06:31 WARNING [homeassistant.components.home_connect] Verbindung verloren | wird neu aufgebaut (3×)"
    ]
    assert installieren.protokoll_zeilen([], BERLIN) == []


async def test_pruefen_zeigt_home_connect_fehler_und_laedt_neu(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    home_connect: HomeConnectEinrichten,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Scheitert Home Connect beim Einrichten (wie bei Jens am 2.12.), ist die Maschine „nicht verfügbar“ und
    --pruefen zeigt den Fehler samt der Meldung aus dem Systemprotokoll; --home-connect-neu-laden lädt die
    Integration neu und prüft danach."""
    stoerung: dict[str, Any] = {}
    eintrag = await home_connect({**KAFFEEVOLLAUTOMAT, **GESCHIRRSPUELER_GERAET}, stoerung=stoerung)
    assert await async_setup_component(home_assistant, "system_log", {})
    code, _, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token)
    assert code == 0, fehler

    stoerung["fehler"] = ValueError("Kaputt: die Home-Connect-Server antworten nicht")
    await home_assistant.config_entries.async_reload(eintrag.entry_id)
    await home_assistant.async_block_till_done()
    assert home_assistant.states.get(KAFFEEMASCHINE).state == "unavailable"

    code, ausgabe, fehler = await skript(
        home_assistant, client, capsys, "--token", hass_access_token, "--pruefen", "--tage", "1"
    )
    assert code == 0, fehler
    zeilen = ausgabe.splitlines()
    assert any(z.startswith(f"  Kaffeemaschine {KAFFEEMASCHINE}: nicht verfügbar (seit ") for z in zeilen)
    assert (
        "  ⚠ Home Connect: „Home Connect“ Fehler beim Einrichten → Neu laden: python3 installieren.py "
        "--home-connect-neu-laden (oder in Home Assistant unter Einstellungen → Geräte & Dienste → Home Connect "
        "nachsehen)." in zeilen
    )
    anfang = zeilen.index("    Aus dem Protokoll von Home Assistant:")
    assert " ERROR [" in zeilen[anfang + 1]
    assert zeilen[anfang + 1].endswith("] Error setting up entry Home Connect for home_connect")
    assert "          ValueError: Kaputt: die Home-Connect-Server antworten nicht" in zeilen[anfang + 2 : anfang + 8]

    # Neu laden – erst vergeblich, dann klappt es.
    code, ausgabe, fehler = await skript(
        home_assistant, client, capsys, "--token", hass_access_token, "--home-connect-neu-laden", "--tage", "1"
    )
    assert code == 0, fehler
    assert "✓ Home Connect „Home Connect“ neu geladen." in ausgabe.splitlines()
    assert "  ⚠ Home Connect: „Home Connect“ Fehler beim Einrichten → Neu laden:" in ausgabe

    stoerung["fehler"] = None
    code, ausgabe, fehler = await skript(
        home_assistant, client, capsys, "--token", hass_access_token, "--home-connect-neu-laden", "--tage", "1"
    )
    assert code == 0, fehler
    zeilen = ausgabe.splitlines()
    assert "✓ Home Connect „Home Connect“ neu geladen." in zeilen
    assert "  Home Connect: „Home Connect“ geladen" in zeilen
    assert any(z.startswith(f"  Kaffeemaschine {KAFFEEMASCHINE}: aus (seit ") for z in zeilen)
    assert installieren.MASCHINE_OFFLINE not in ausgabe
    assert "Aus dem Protokoll von Home Assistant:" not in ausgabe
    assert len(gespeicherte_automationen(home_assistant)) == 1  # nichts an der Automation geändert

    # Integration geladen, aber die Maschine selbst ohne Verbindung (wie bei Jens nach dem Neuladen): dann liegt es
    # an der Maschine – das sagt --pruefen, und zeigt trotzdem das Protokoll (darin steht noch der alte Fehler).
    maschine_verfuegbar(home_assistant, False)
    code, ausgabe, fehler = await skript(
        home_assistant, client, capsys, "--token", hass_access_token, "--pruefen", "--tage", "1"
    )
    assert code == 0, fehler
    zeilen = ausgabe.splitlines()
    assert any(z.startswith(f"  Kaffeemaschine {KAFFEEMASCHINE}: nicht verfügbar (seit ") for z in zeilen)
    kaffee = next(i for i, z in enumerate(zeilen) if z.startswith(f"  Kaffeemaschine {KAFFEEMASCHINE}:"))
    assert zeilen[kaffee + 1 : kaffee + 4] == [
        "  Home Connect: „Home Connect“ geladen",
        "  " + installieren.MASCHINE_OFFLINE,
        "    Aus dem Protokoll von Home Assistant:",
    ]
    # Zweimal passiert (erstes Neuladen und der vergebliche Versuch) – das Systemprotokoll zählt mit.
    assert zeilen[kaffee + 4].endswith("] Error setting up entry Home Connect for home_connect (2×)")

    # --protokoll: ohne Protokolldatei aus dem Systemprotokoll, mit mehr Fehlertext
    code, ausgabe, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token, "--protokoll")
    assert code == 0, fehler
    zeilen = ausgabe.splitlines()
    assert "Meldungen zu Home Connect im Protokoll von Home Assistant (Systemprotokoll, seit dem letzten Neustart):" in zeilen
    assert any(z.endswith("] Error setting up entry Home Connect for home_connect (2×)") for z in zeilen)
    assert "      ValueError: Kaputt: die Home-Connect-Server antworten nicht" in zeilen
    assert len(gespeicherte_automationen(home_assistant)) == 1


@pytest.fixture
def protokolldatei(hass: HomeAssistant, tmp_path: Path) -> Path:
    """Home Assistant kennt seine Protokolldatei (in echt home-assistant.log) und bietet sie unter /api/error_log
    an – das richtet die API beim Start ein, deshalb muss die Datei vor „home_assistant“ bekannt sein."""
    datei = tmp_path / "home-assistant.log"
    datei.write_text("")
    hass.data["logging"] = str(datei)
    return datei


async def test_pruefen_liest_die_protokolldatei(
    protokolldatei: Path,
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    home_connect: HomeConnectEinrichten,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Ohne Systemprotokoll (oder wenn die Meldung dort schon verdrängt ist) liest --pruefen die Protokolldatei."""
    stoerung: dict[str, Any] = {}
    eintrag = await home_connect({**KAFFEEVOLLAUTOMAT, **GESCHIRRSPUELER_GERAET}, stoerung=stoerung)
    code, _, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token)
    assert code == 0, fehler
    protokolldatei.write_text(PROTOKOLLDATEI)
    stoerung["fehler"] = ValueError("Kaputt")
    await home_assistant.config_entries.async_reload(eintrag.entry_id)
    await home_assistant.async_block_till_done()

    code, ausgabe, fehler = await skript(
        home_assistant, client, capsys, "--token", hass_access_token, "--pruefen", "--tage", "1"
    )
    assert code == 0, fehler
    zeilen = ausgabe.splitlines()
    anfang = zeilen.index("    Aus dem Protokoll von Home Assistant:")
    assert zeilen[anfang + 1 : anfang + 3] == [
        "      Mi 02.12. 10:19 ERROR [homeassistant.config_entries] Error setting up entry Home Connect for home_connect",
        '          File "/usr/src/homeassistant/homeassistant/components/home_connect/__init__.py", line 88, in async_setup_entry',
    ]
    assert "          aiohomeconnect.model.error.HomeConnectRequestError: Unable to reach Home Connect servers" in zeilen

    # --protokoll zeigt dieselbe Meldung mit dem ganzen Traceback – auch wenn Home Connect wieder läuft.
    stoerung["fehler"] = None
    await home_assistant.config_entries.async_reload(eintrag.entry_id)
    await home_assistant.async_block_till_done()
    code, ausgabe, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token, "--protokoll")
    assert code == 0, fehler
    assert ausgabe.splitlines()[-10:] == [
        "Meldungen zu Home Connect im Protokoll von Home Assistant (Protokolldatei, seit dem letzten Neustart):",
        "  Mi 02.12. 10:19 ERROR [homeassistant.config_entries] Error setting up entry Home Connect for home_connect",
        "      Traceback (most recent call last):",
        '      File "/usr/src/homeassistant/homeassistant/config_entries.py", line 777, in async_setup',
        "      result = await component.async_setup_entry(hass, self)",
        '      File "/usr/src/homeassistant/homeassistant/components/home_connect/__init__.py", line 88, in async_setup_entry',
        "      await coordinator.async_setup()",
        '      File "/usr/src/homeassistant/homeassistant/components/home_connect/coordinator.py", line 300, in async_setup',
        "      appliances = await self.client.get_home_appliances()",
        "      aiohomeconnect.model.error.HomeConnectRequestError: Unable to reach Home Connect servers",
    ]


# --- Der Wächter (--waechter): Home Connect neu laden, wenn die Maschine länger weg ist ------------------

WAECHTER_HOME_CONNECT = REPO / "beispiele" / "waechter_home_connect.yaml"
HANDY = "mobile_app_iphone_jens"
IPAD = "mobile_app_ipad"
NICHT_VERBUNDEN = (
    "Die Kaffeemaschine ist seit {seit} Uhr nicht mit Home Connect verbunden – auch nach dem Neuladen von Home "
    "Connect nicht. Hilft meist: die Maschine 30 Sekunden vom Strom trennen und im Standby im WLAN lassen. Sonst in "
    "Home Assistant unter Einstellungen → Geräte & Dienste → Home Connect nachsehen (steht dort eine Meldung zur "
    "Anmeldung?)."
)
NEU_GELADEN = (
    "Die Kaffeemaschine war seit {seit} Uhr nicht mit Home Connect verbunden. Der Wächter hat Home Connect neu "
    "geladen – jetzt ist sie wieder da."
)
WIEDER_DA = "Die Kaffeemaschine ist wieder mit Home Connect verbunden."


def test_waechter_automation_wie_die_yaml_variante() -> None:
    """Das Skript richtet exakt die Automation aus beispiele/waechter_home_connect.yaml ein."""
    erwartet = yaml.safe_load(WAECHTER_HOME_CONNECT.read_text(encoding="utf-8"))
    assert installieren.waechter_config(KAFFEEMASCHINE, ["mobile_app_iphone"]) == erwartet


@pytest.mark.parametrize(
    ("von", "erwartet"), [("05:00:00", "04:30:00"), ("06:00:00", "05:30:00"), ("00:10:00", "23:40:00")]
)
def test_kontrollzeit(von: str, erwartet: str) -> None:
    """Die Morgenkontrolle liegt eine halbe Stunde vor dem Zeitfenster der Kaffee-Automation."""
    assert installieren.kontrollzeit(von) == erwartet


def test_waechter_uebernehmen_ist_nachsichtig() -> None:
    """Auch eine bearbeitete Wächter-Automation liefert, was noch lesbar ist."""
    config = installieren.waechter_config(KAFFEEMASCHINE, [HANDY, IPAD])
    assert installieren.waechter_uebernehmen(config) == {"kaffeemaschine": KAFFEEMASCHINE, "handys": [HANDY, IPAD]}
    ohne = installieren.waechter_config(KAFFEEMASCHINE, [])
    assert installieren.waechter_uebernehmen(ohne) == {"kaffeemaschine": KAFFEEMASCHINE, "handys": []}
    assert installieren.waechter_uebernehmen({"triggers": "kaputt", "actions": config["actions"]}) == {}
    assert installieren.waechter_uebernehmen({}) == {}


def test_lauf_erklaeren_waechter() -> None:
    """Die Läufe des Wächters werden zu einem Satz – je nach Auslöser und Ergebnis."""

    def lauf(trace: dict[str, Any], **extra: Any) -> dict[str, Any]:
        return {"timestamp": {"start": "2026-12-02T09:50:00+00:00"}, "trace": trace, **extra}

    def ausloeser(kennung: str) -> dict[str, Any]:
        return {"trigger/0": [{"changed_variables": {"trigger": {"id": kennung, "platform": "state"}}}]}

    neu_geladen = {"action/1": [{"result": {"choice": 0}}]}
    weiter_weg = lauf({**ausloeser("weg"), **neu_geladen, "action/1/choose/0/sequence/2": [{"result": {"choice": "then"}}]})
    assert installieren.lauf_erklaeren(weiter_weg, "waechter", zone=BERLIN) == (
        "  02.12. 10:50:00  Maschine 30 Min. nicht verbunden → Home Connect neu geladen, Maschine weiter nicht "
        "verbunden – gemeldet."
    )
    wieder = lauf({**ausloeser("morgens"), **neu_geladen, "action/1/choose/0/sequence/2": [{"result": {"choice": "else"}}]})
    assert installieren.lauf_erklaeren(wieder, "waechter").endswith(
        "  Morgenkontrolle → Home Connect neu geladen, Maschine wieder verbunden – gemeldet."
    )
    schief = lauf({**ausloeser("abends"), **neu_geladen}, error="Dienst nicht gefunden", script_execution="error")
    assert installieren.lauf_erklaeren(schief, "waechter").endswith(
        "  Abendkontrolle → Home Connect neu geladen – Fehler: Dienst nicht gefunden."
    )
    von_selbst = lauf({**ausloeser("wieder_da"), "action/1": [{"result": {"choice": 1}}]})
    assert installieren.lauf_erklaeren(von_selbst, "waechter").endswith("  Maschine wieder verbunden → wieder verbunden – gemeldet.")
    kurz = lauf(ausloeser("wieder_da"))
    assert installieren.lauf_erklaeren(kurz, "waechter").endswith("  Maschine wieder verbunden → nichts zu tun (war nur kurz weg).")
    beschaeftigt = lauf(ausloeser("wieder_da"), script_execution="failed_single")
    assert installieren.lauf_erklaeren(beschaeftigt, "waechter").endswith(
        "  Maschine wieder verbunden → übersprungen, der Wächter war gerade mit dem Neuladen beschäftigt."
    )
    nichts = lauf(ausloeser("abends"))
    assert installieren.lauf_erklaeren(nichts, "waechter").endswith("  Abendkontrolle → nichts zu tun (Maschine verbunden).")


@pytest.fixture
def dienste_beschreibbar(monkeypatch: pytest.MonkeyPatch) -> None:
    """/api/services beschreibt alle Dienste – dafür lädt Home Assistant sämtliche Basis-Komponenten, von denen in
    der Testumgebung Abhängigkeiten fehlen (Kamera, Sprachassistent …). Für die Beschreibung von notify reicht notify."""
    monkeypatch.setattr("homeassistant.helpers.service._base_components", lambda: {"notify": notify})


def handy(hass: HomeAssistant, name: str = HANDY) -> list[ServiceCall]:
    """Ein Gerät mit der Home-Assistant-App: der Dienst notify.mobile_app_… – sammelt, was er bekommt."""
    anrufe: list[ServiceCall] = []

    @callback
    def merken(anruf: ServiceCall) -> None:
        anrufe.append(anruf)

    hass.services.async_register("notify", name, merken)
    return anrufe


def meldungen(hass: HomeAssistant) -> list[tuple[str, str]]:
    """Die Meldungen in Home Assistant (Benachrichtigungen): (Titel, Text)."""
    return [
        (str(meldung["title"]), str(meldung["message"]))
        for meldung in persistent_notification._async_get_or_create_notifications(hass).values()
    ]


async def bis_zur_ruhe(hass: HomeAssistant) -> bool:
    """Lässt Home Assistant arbeiten, bis der Wächter fertig ist – oder nach dem Neuladen auf die Maschine wartet
    (True). Dann steht sein Zeitlimit als Timer, den die eingefrorene Uhr nicht ablaufen lässt; darauf zu warten
    (async_block_till_done) würde nie enden."""
    automation = f"automation.{installieren.WAECHTER_AUTOMATION_ID}"
    ruhig = 0
    for _ in range(20000):
        await asyncio.sleep(0)
        if any(
            isinstance(timer, asyncio.TimerHandle)
            and not timer.cancelled()
            and abs(timer.when() - hass.loop.time() - installieren.WAECHTER_WARTEN * 60) < 1
            for timer in get_scheduled_timer_handles(hass.loop)
        ):
            return True
        zustand = hass.states.get(automation)
        # Ein Lauf meldet sich erst nach ein paar Runden als „current“ – deshalb eine Weile lang nichts heißt fertig.
        ruhig = ruhig + 1 if zustand is None or not zustand.attributes.get("current") else 0
        if ruhig >= 200:
            return False
    raise AssertionError("Der Wächter kommt nicht zur Ruhe")


async def uhr_vor(hass: HomeAssistant, freezer: FrozenDateTimeFactory, **dauer: int) -> bool:
    """Lässt die Uhr vorrücken und feuert alles, was bis dahin fällig ist – wie die Zeit in echt. True, wenn der
    Wächter danach auf die Maschine wartet."""
    freezer.tick(timedelta(**dauer))
    return await ausgeloest(hass)


async def uhr_auf(hass: HomeAssistant, freezer: FrozenDateTimeFactory, uhrzeit: str, tag: str) -> bool:
    """Stellt die Uhr auf diese Zeit und feuert alles, was bis dahin fällig ist."""
    freezer.move_to(um(uhrzeit, tag))
    return await ausgeloest(hass)


async def ausgeloest(hass: HomeAssistant) -> bool:
    async_fire_time_changed(hass)
    wartet = await bis_zur_ruhe(hass)
    if not wartet:
        await hass.async_block_till_done()
    return wartet


@pytest.mark.usefixtures("dienste_beschreibbar")
async def test_waechter_laedt_home_connect_neu(
    freezer: FrozenDateTimeFactory,
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_admin_user: MockUser,
    home_connect: HomeConnectEinrichten,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Der Wächter: 30 Minuten „nicht verfügbar“ → Home Connect neu laden → Meldung in Home Assistant und tagsüber
    aufs Handy; kommt die Maschine von selbst wieder, meldet er das; morgens um 4:30 und abends um 20:00 prüft er –
    und --pruefen erklärt seine Läufe."""
    freezer.move_to(um("10:00:00", "2026-12-02"))
    stoerung: dict[str, Any] = {}
    eintrag = await home_connect({**KAFFEEVOLLAUTOMAT, **GESCHIRRSPUELER_GERAET}, stoerung=stoerung)
    anrufe = handy(home_assistant)
    token = frischer_token(home_assistant, hass_admin_user)

    code, ausgabe, fehler = await skript(home_assistant, client, capsys, "--token", token, "--waechter")
    assert code == 0, fehler
    assert (
        f"✓ Meldung aufs Handy: notify.{HANDY} (zwischen 07:00 und 22:00 Uhr – nachts nur in Home Assistant)" in ausgabe
    )
    assert f"✓ Automation angelegt: „{installieren.WAECHTER_ALIAS}“" in ausgabe
    assert (
        f"  Ist {KAFFEEMASCHINE} 30 Minuten „nicht verfügbar“, lädt der Wächter Home Connect neu und meldet, ob die "
        "Maschine wieder da ist. Kontrolle außerdem um 04:30 und 20:00 Uhr." in ausgabe
    )
    assert "Der Wächter lädt Home Connect neu, wenn die Maschine länger nicht verfügbar ist, und meldet sich dann." in ausgabe
    assert f"bzw. „{installieren.WAECHTER_ALIAS}“." in ausgabe
    automationen = {automation["id"]: automation for automation in gespeicherte_automationen(home_assistant)}
    assert set(automationen) == {installieren.AUTOMATION_ID, installieren.WAECHTER_AUTOMATION_ID}
    assert automationen[installieren.WAECHTER_AUTOMATION_ID] == {
        "id": installieren.WAECHTER_AUTOMATION_ID,
        **installieren.waechter_config(KAFFEEMASCHINE, [HANDY]),
    }
    # Die Vorlage für „seit“ verträgt auch eine Entität, die es (noch) nicht gibt.
    vorlage = installieren.waechter_config("switch.gibt_es_nicht", [])["actions"][0]["variables"]["seit"]
    assert template.Template(vorlage, home_assistant).async_render({"trigger": {"id": "weg"}}) == "einiger Zeit"

    # 10:19: Home Connect bleibt mit „Fehler beim Einrichten“ stehen (wie bei Jens am 2.12.) – die Maschine ist weg.
    freezer.move_to(um("10:19:00", "2026-12-02"))
    stoerung["fehler"] = ValueError("Kaputt: die Home-Connect-Server antworten nicht")
    await home_assistant.config_entries.async_reload(eintrag.entry_id)
    await home_assistant.async_block_till_done()
    assert home_assistant.states.get(KAFFEEMASCHINE).state == "unavailable"
    versuche = stoerung["versuche"]

    # Nach 30 Minuten greift der Wächter ein: Neuladen – vergeblich –, bis zu drei Minuten warten, dann melden.
    assert await uhr_vor(home_assistant, freezer, minutes=31)  # er wartet auf die Maschine
    assert stoerung["versuche"] == versuche + 1
    assert meldungen(home_assistant) == []
    assert not await uhr_vor(home_assistant, freezer, minutes=3)
    erwartet = ("Kaffeemaschine nicht verbunden", NICHT_VERBUNDEN.format(seit="02.12. 10:19"))
    assert meldungen(home_assistant) == [erwartet]
    assert [(anruf.data["title"], anruf.data["message"]) for anruf in anrufe] == [erwartet]

    # 12:00: Die Maschine kommt von selbst wieder – der Wächter meldet auch das (die alte Meldung ersetzt er).
    freezer.move_to(um("12:00:00", "2026-12-02"))
    stoerung["fehler"] = None
    await home_assistant.config_entries.async_reload(eintrag.entry_id)
    await home_assistant.async_block_till_done()
    assert home_assistant.states.get(KAFFEEMASCHINE).state == "off"
    assert meldungen(home_assistant) == [("Kaffeemaschine wieder verbunden", WIEDER_DA)]
    assert len(anrufe) == 2 and anrufe[-1].data["message"] == WIEDER_DA

    # 12:10: Ein kurzer Wackler ist keine Meldung wert.
    freezer.move_to(um("12:10:00", "2026-12-02"))
    maschine_verfuegbar(home_assistant, False)
    assert not await uhr_vor(home_assistant, freezer, minutes=2)
    maschine_verfuegbar(home_assistant, True)
    await home_assistant.async_block_till_done()
    assert len(anrufe) == 2 and len(meldungen(home_assistant)) == 1

    # 20:00: Die Abendkontrolle findet alles in Ordnung.
    assert not await uhr_auf(home_assistant, freezer, "20:01:00", "2026-12-02")
    assert stoerung["versuche"] == versuche + 2  # das Neuladen um 12:00 – sonst keins

    # 23:00: wieder weg. Um 23:31 lädt der Wächter vergeblich neu – nachts bleibt die Meldung in Home Assistant.
    freezer.move_to(um("23:00:00", "2026-12-02"))
    stoerung["fehler"] = ValueError("Kaputt")
    await home_assistant.config_entries.async_reload(eintrag.entry_id)
    await home_assistant.async_block_till_done()
    assert home_assistant.states.get(KAFFEEMASCHINE).state == "unavailable"
    assert await uhr_vor(home_assistant, freezer, minutes=31)
    assert not await uhr_vor(home_assistant, freezer, minutes=3)
    assert meldungen(home_assistant) == [("Kaffeemaschine nicht verbunden", NICHT_VERBUNDEN.format(seit="02.12. 23:00"))]
    assert len(anrufe) == 2

    # Die Morgenkontrolle um 04:30 lädt noch einmal neu – diesmal klappt es. Aufs Handy kommt nachts nichts.
    stoerung["fehler"] = None
    versuche = stoerung["versuche"]
    assert not await uhr_auf(home_assistant, freezer, "04:31:00", "2026-12-03")
    assert stoerung["versuche"] == versuche + 1
    assert home_assistant.states.get(KAFFEEMASCHINE).state == "off"
    assert meldungen(home_assistant) == [("Kaffeemaschine wieder verbunden", NEU_GELADEN.format(seit="02.12. 23:00"))]
    assert len(anrufe) == 2

    # --pruefen erklärt den Wächter: Stand jetzt und seine letzten Läufe (mehr als fünf merkt sich Home Assistant nicht).
    token = frischer_token(home_assistant, hass_admin_user)
    code, ausgabe, fehler = await skript(home_assistant, client, capsys, "--token", token, "--pruefen", "--tage", "1")
    assert code == 0, fehler
    zeilen = ausgabe.splitlines()
    assert (
        f"  Automation „{installieren.WAECHTER_ALIAS}“: eingeschaltet, zuletzt ausgelöst 04:31 – meldet aufs Handy: "
        f"notify.{HANDY}" in zeilen
    )
    anfang = zeilen.index(f"Letzte Läufe „{installieren.WAECHTER_ALIAS}“:")
    # Um 04:31 kam die Maschine wieder, während der Wächter noch neu lud – diesen Auslöser ließ er aus (mode: single).
    assert zeilen[anfang + 1 : anfang + 6] == [
        "  03.12. 04:31:00  Morgenkontrolle → Home Connect neu geladen, Maschine wieder verbunden – gemeldet.",
        "  03.12. 04:31:00  Maschine wieder verbunden → übersprungen, der Wächter war gerade mit dem Neuladen beschäftigt.",
        "  02.12. 23:31:00  Maschine 30 Min. nicht verbunden → Home Connect neu geladen, Maschine weiter nicht verbunden – gemeldet.",
        "  02.12. 20:01:00  Abendkontrolle → nichts zu tun (Maschine verbunden).",
        "  02.12. 12:12:00  Maschine wieder verbunden → nichts zu tun (war nur kurz weg).",
    ]
    assert zeilen[anfang + 6].startswith(f"Letzte Läufe „{installieren.ALIAS}“:")

    # --waechter aus entfernt ihn wieder.
    code, ausgabe, fehler = await skript(home_assistant, client, capsys, "--token", token, "--waechter", "aus")
    assert code == 0, fehler
    assert f"✓ Automation entfernt: „{installieren.WAECHTER_ALIAS}“" in ausgabe
    assert [automation["id"] for automation in gespeicherte_automationen(home_assistant)] == [installieren.AUTOMATION_ID]
    code, ausgabe, fehler = await skript(home_assistant, client, capsys, "--token", token, "--pruefen", "--tage", "1")
    assert code == 0, fehler
    assert (
        "  Kein Wächter eingerichtet – python3 installieren.py --waechter lädt Home Connect von selbst neu, wenn die "
        "Maschine 30 Minuten „nicht verfügbar“ ist, und meldet sich dann." in ausgabe.splitlines()
    )
    assert "Letzte Läufe „Wächter" not in ausgabe
    code, ausgabe, fehler = await skript(home_assistant, client, capsys, "--token", token, "--waechter", "aus")
    assert code == 0, fehler
    assert "✓ Es gab keine Wächter-Automation – nichts zu entfernen." in ausgabe


@pytest.mark.usefixtures("kaffeemaschine", "dienste_beschreibbar")
async def test_waechter_handys_waehlen(
    home_assistant: HomeAssistant,
    client: TestClient,
    hass_access_token: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Wohin der Wächter meldet: ohne Gerät nur in Home Assistant; mehrere Geräte zur Wahl im Terminal (sonst alle);
    --benachrichtigen gibt sie vor, „keine“ schaltet das Handy ab; die Wahl bleibt beim nächsten Aufruf."""
    # Noch kein Gerät mit der App – und erst mal nur anzeigen.
    code, ausgabe, fehler = await skript(
        home_assistant, client, capsys, "--token", hass_access_token, "--waechter", "--nur-anzeigen"
    )
    assert code == 0, fehler
    assert "⚠ Kein Gerät mit der Home-Assistant-App gefunden (kein Dienst notify.mobile_app_…)" in ausgabe
    assert "Und diese Automation als Wächter über die Verbindung zu Home Connect:" in ausgabe
    assert '"action": "homeassistant.reload_config_entry"' in ausgabe
    assert '"action": "notify.' not in ausgabe
    assert gespeicherte_automationen(home_assistant) == []

    # Zwei Geräte: im Terminal wählen.
    handy(home_assistant, HANDY)
    handy(home_assistant, IPAD)
    with patch.object(sys.stdin, "isatty", return_value=True), patch("builtins.input", side_effect=["2"]):
        code, ausgabe, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token, "--waechter")
    assert code == 0, fehler
    assert (
        "Mehrere Geräte mit der Home-Assistant-App gefunden – auf welche soll der Wächter melden? (mehrere möglich)"
        in ausgabe
    )
    assert f"  1) notify.{IPAD}" in ausgabe and f"  2) notify.{HANDY}" in ausgabe
    assert f"✓ Meldung aufs Handy: notify.{HANDY} (" in ausgabe

    def handys() -> list[str]:
        automationen = {automation["id"]: automation for automation in gespeicherte_automationen(home_assistant)}
        return installieren.waechter_uebernehmen(automationen[installieren.WAECHTER_AUTOMATION_ID])["handys"]

    assert handys() == [HANDY]

    # Ohne Angabe bleibt die Wahl – auch ohne Terminal.
    code, ausgabe, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token)
    assert code == 0, fehler
    assert "✓ Die Wächter-Automation gibt es schon – sie wird übernommen, soweit nichts anderes angegeben ist." in ausgabe
    assert f"✓ Meldung aufs Handy: notify.{HANDY} (" in ausgabe
    assert f"✓ Automation aktualisiert: „{installieren.WAECHTER_ALIAS}“" in ausgabe
    assert handys() == [HANDY]

    # --benachrichtigen gibt die Geräte vor (mit oder ohne „notify.“) – ein unbekannter Dienst wird abgelehnt.
    code, ausgabe, fehler = await skript(
        home_assistant, client, capsys, "--token", hass_access_token,
        "--waechter", "--benachrichtigen", f"notify.{HANDY}", "--benachrichtigen", IPAD,
    )
    assert code == 0, fehler
    assert f"✓ Meldung aufs Handy: notify.{HANDY}, notify.{IPAD} (" in ausgabe
    assert handys() == [HANDY, IPAD]
    code, _, fehler = await skript(
        home_assistant, client, capsys, "--token", hass_access_token, "--waechter", "--benachrichtigen", "notify.telegram"
    )
    assert code == 1
    assert (
        "Den Benachrichtigungsdienst notify.telegram gibt es in Home Assistant nicht. Vorhanden: "
        f"notify.{IPAD}, notify.{HANDY}." in fehler
    )
    # „keine“: nur Home Assistant – das gilt auch beim nächsten Aufruf. Zum vorhandenen Wächter reicht --benachrichtigen.
    code, ausgabe, fehler = await skript(
        home_assistant, client, capsys, "--token", hass_access_token, "--benachrichtigen", "keine"
    )
    assert code == 0, fehler
    assert "✓ Der Wächter meldet nur in Home Assistant, nicht aufs Handy." in ausgabe
    assert handys() == []
    code, ausgabe, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token)
    assert code == 0, fehler
    assert "✓ Der Wächter meldet nur in Home Assistant, nicht aufs Handy." in ausgabe
    code, _, fehler = await skript(
        home_assistant, client, capsys, "--token", hass_access_token, "--benachrichtigen", "keine", "--benachrichtigen", IPAD
    )
    assert code == 1 and "--benachrichtigen keine und ein Dienst passen nicht zusammen." in fehler

    # Ohne Terminal und ohne Vorgabe bekommen alle Geräte die Meldung – mit Hinweis.
    code, ausgabe, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token, "--waechter", "aus")
    assert code == 0, fehler
    code, ausgabe, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token, "--waechter")
    assert code == 0, fehler
    assert "  Alle Geräte mit der Home-Assistant-App bekommen die Meldung – einschränken mit --benachrichtigen notify.…" in ausgabe
    assert f"✓ Meldung aufs Handy: notify.{IPAD}, notify.{HANDY} (" in ausgabe
    assert handys() == [IPAD, HANDY]

    # --benachrichtigen ohne Wächter – oder zusammen mit „aus“ – passt nicht.
    code, ausgabe, fehler = await skript(
        home_assistant, client, capsys, "--token", hass_access_token, "--waechter", "aus", "--nur-anzeigen"
    )
    assert code == 0, fehler
    assert f"Die Automation „{installieren.WAECHTER_ALIAS}“ würde entfernt." in ausgabe
    code, _, fehler = await skript(
        home_assistant, client, capsys, "--token", hass_access_token, "--waechter", "aus", "--benachrichtigen", "keine"
    )
    assert code == 1 and "--waechter aus und --benachrichtigen passen nicht zusammen." in fehler
    code, _, fehler = await skript(home_assistant, client, capsys, "--token", hass_access_token, "--waechter", "aus")
    assert code == 0, fehler
    code, _, fehler = await skript(
        home_assistant, client, capsys, "--token", hass_access_token, "--benachrichtigen", f"notify.{IPAD}"
    )
    assert code == 1 and "--benachrichtigen gehört zum Wächter: bitte --waechter mit angeben." in fehler
    assert [automation["id"] for automation in gespeicherte_automationen(home_assistant)] == [installieren.AUTOMATION_ID]
