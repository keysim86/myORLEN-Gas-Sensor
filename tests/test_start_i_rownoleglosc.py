"""Szesc sensorow naraz to jedno logowanie, a nieudany start jest ponawiany.

Obie usterki wyszly 2026-12-24, gdy ORLEN zmienil adresy logowania: o 3:48
polecialo szesc logowan w tej samej chwili, a po restarcie HA integracja
stanela i sama juz nie probowala.
"""

import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.myorlen_gas_sensor.myorlen_api import (
    LoginCooldown,
    SmsCodeRequired,
    myORLENApi,
)

MODUL = "custom_components.myorlen_gas_sensor.myorlen_api"
DOMENA = "myorlen_gas_sensor"


def _naraz(funkcja, ile=6):
    """Uruchamia funkcje w `ile` watkach startujacych razem; zwraca wyniki lub wyjatki."""
    start = Barrier(ile)

    def watek():
        start.wait()
        try:
            return funkcja()
        except Exception as e:
            return e

    with ThreadPoolExecutor(ile) as pula:
        return [f.result() for f in [pula.submit(watek) for _ in range(ile)]]


def _api_z_logowaniem(logowanie):
    """API, w ktorym logowanie trwa chwile -- tyle, zeby reszta zdazyla ruszyc."""
    api = myORLENApi("kto", "tajne", "login_ebok")
    proby = []

    def login():
        proby.append(1)
        time.sleep(0.1)
        return logowanie(api)

    api.login = login
    return api, proby


def test_szesc_sensorow_naraz_to_jedno_logowanie():
    api, proby = _api_z_logowaniem(lambda _: "token")
    assert _naraz(api._get_token) == ["token"] * 6
    assert len(proby) == 1


def test_szesc_sensorow_naraz_przy_awarii_to_jedna_proba():
    def padnij(_):
        raise ValueError("ORLEN lezy")

    api, proby = _api_z_logowaniem(padnij)
    wyniki = _naraz(api._get_token)
    assert len(proby) == 1
    assert sorted(type(w).__name__ for w in wyniki) == ["LoginCooldown"] * 5 + ["ValueError"]
    # Powod awarii nie ginie za komunikatem o przerwie.
    assert all("ORLEN lezy" in str(w) for w in wyniki if isinstance(w, LoginCooldown))


def test_szesc_sensorow_naraz_zamawia_jeden_sms():
    def popros_o_kod(api):
        api._pending_2fa = {"session": None, "url": "u", "field": "kod"}
        raise SmsCodeRequired("kod")

    api, proby = _api_z_logowaniem(popros_o_kod)
    assert all(isinstance(w, SmsCodeRequired) for w in _naraz(api._get_token))
    assert len(proby) == 1


def test_wygasly_token_odswieza_sie_raz():
    api, proby = _api_z_logowaniem(lambda _: "nowy")
    api._cached_token = "stary"
    assert _naraz(lambda: api._get_token_fresh("stary")) == ["nowy"] * 6
    assert len(proby) == 1


# ---- start integracji ----

class _Odpowiedz:
    status_code, url = 200, "https://ebok.myorlen.pl/"

    def __init__(self, dane):
        self._dane, self.text = dane, "x"

    def json(self):
        return self._dane


@pytest.fixture
def orlen(monkeypatch):
    """Udawany eBOK. `token` = None oznacza, ze logowanie nie dziala."""
    stan = {"token": None, "logowania": 0}

    def post(url, **_):
        stan["logowania"] += 1
        return _Odpowiedz({"Token": stan["token"]})

    def get(url, **_):
        return _Odpowiedz({
            "PpgList": [], "Code": 0, "Message": None, "DisplayToEndUser": False, "EndUserMessage": None,
            "TokenExpireDate": "2026-12-24T14:00:00", "TokenExpireDateUtc": "2026-12-24T13:00:00Z"})

    monkeypatch.setattr(f"{MODUL}.requests.post", post)
    monkeypatch.setattr(f"{MODUL}.requests.get", get)
    return stan


async def _uruchom(hass):
    wpis = MockConfigEntry(domain=DOMENA, data={
        "username": "kto", "password": "tajne", "auth_method": "login_ebok"})
    wpis.add_to_hass(hass)
    await hass.config_entries.async_setup(wpis.entry_id)
    await hass.async_block_till_done()
    return wpis


async def _minelo(hass, minuty):
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=minuty))
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_nieudany_start_jest_ponawiany(hass, enable_custom_integrations, orlen):
    wpis = await _uruchom(hass)
    assert wpis.state is ConfigEntryState.SETUP_RETRY
    assert orlen["logowania"] == 1

    # HA probuje dalej, ale w przerwie zadna proba nie dochodzi do ORLEN-u.
    for minuty in (5, 10, 15):
        await _minelo(hass, minuty)
        assert wpis.state is ConfigEntryState.SETUP_RETRY
    assert "Przerwa po nieudanym logowaniu" in wpis.reason
    assert orlen["logowania"] == 1

    # Przerwa minela, ORLEN dziala: integracja wstaje bez udzialu czlowieka.
    orlen["token"] = "token"
    with patch(f"{MODUL}.time.monotonic", return_value=time.monotonic() + 1000):
        await _minelo(hass, 20)
    assert wpis.state is ConfigEntryState.LOADED
    assert orlen["logowania"] == 2


async def test_udany_start_loguje_sie_raz(hass, enable_custom_integrations, orlen):
    orlen["token"] = "token"
    wpis = await _uruchom(hass)
    assert wpis.state is ConfigEntryState.LOADED
    assert orlen["logowania"] == 1
