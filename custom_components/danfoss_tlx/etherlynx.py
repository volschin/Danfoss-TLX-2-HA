"""
Danfoss EtherLynx Protocol - Python Implementation

Kommuniziert mit Danfoss TLX Pro Wechselrichtern über das
EtherLynx-Protokoll (UDP Port 48004).

Basiert auf dem offiziellen "ComLynx and EtherLynx User Guide"
von Danfoss Solar Inverters A/S (Revision 20, 2013-04-22).

Autor: Generiert für Home Assistant Integration
Lizenz: MIT
"""

from __future__ import annotations

import asyncio
import errno
import functools
import json
import logging
import struct
import sys
from collections.abc import Callable
from dataclasses import dataclass
from enum import IntEnum
from typing import Any, Self

logger = logging.getLogger(__name__)


class EtherLynxError(Exception):
    """Fehler bei der EtherLynx-Kommunikation (z.B. ausbleibende Antwort)."""

# ============================================================================
# Protokoll-Konstanten (aus Danfoss EtherLynx User Guide, Kapitel 5)
# ============================================================================

ETHERLYNX_PORT = 48004
ETHERLYNX_HEADER_SIZE = 52  # 13 Doppelwörter × 4 Bytes
ETHERLYNX_DATA_OFFSET = 0x0D  # Minimum = 13 (32-bit Wörter)

# Timeout für UDP-Antworten (Sekunden)
DEFAULT_TIMEOUT = 3.0
DISCOVERY_TIMEOUT = 5.0

# Dummy-Seriennummer für den "Master" (PC/HA)
# Laut Doku: "In case the source is some other device other than an inverter,
# e.g. PC, then this field must contain a dummy serial number not present
# in the inverter network."
MASTER_SERIAL = "HA_MASTER"


class MessageID(IntEnum):
    """EtherLynx Message IDs (Kapitel 5.4)"""
    PING = 0x01
    GET_SET_PARAMETER = 0x02
    GET_SET_TEXT = 0x03


class Flag:
    """EtherLynx Flags (Kapitel 5.1, Byte 37)"""
    RESPONSE    = 0x40  # Bit 14: R - 0=Request, 1=Response
    RES_NEEDED  = 0x20  # Bit 13: RES - Response erwartet
    SYN         = 0x10  # Bit 12: SYN - Synchronisierung (reserviert)
    FB          = 0x08  # Bit 11: FB - Full Broadcast
    GB          = 0x04  # Bit 10: GB - Group Broadcast
    SB          = 0x02  # Bit 9:  SB - Single Broadcast
    ERROR       = 0x01  # Bit 8:  E - Error


class DataType(IntEnum):
    """Parameter-Datentypen (Kapitel 5.4.2 / Appendix C)"""
    RESERVED     = 0x0
    BOOLEAN      = 0x1
    SIGNED8      = 0x2
    SIGNED16     = 0x3
    SIGNED32     = 0x4
    UNSIGNED8    = 0x5
    UNSIGNED16   = 0x6
    UNSIGNED32   = 0x7
    FLOAT        = 0x8
    VISIBLE_STR  = 0x9
    PACKED_BYTES = 0xA
    PACKED_WORDS = 0xB
    FIX_POINT    = 0xC


# Module ID für TLX Pro (Kapitel 3.6)
MODULE_COMM_BOARD = 8

# ============================================================================
# Parameter-Definitionen für TLX Pro (Appendix C, Kapitel 6.3)
# ============================================================================


@dataclass
class ParameterDef:
    """Definition eines Wechselrichter-Parameters"""
    name: str              # Anzeigename
    index: int             # Parameter Index
    subindex: int          # Parameter Subindex
    data_type: int         # Erwarteter Datentyp
    module_id: int         # Modul-ID (8 = Communication Board)
    unit: str = ""         # Einheit
    scale: float = 1.0     # Skalierungsfaktor (Wert × scale = Realwert)
    description: str = ""  # Beschreibung
    device_class: str = "" # HA device_class
    state_class: str = ""  # HA state_class


# Vollständige Parameter-Tabelle für Danfoss TLX Pro
# Quelle: Appendix C - Inverter Parameters (Kapitel 6.3)
TLX_PARAMETERS: dict[str, ParameterDef] = {
    # ── Rohwerte (Index 0x01) ──────────────────────────────────────────
    "total_energy": ParameterDef(
        name="Gesamtproduktion",
        index=0x01, subindex=0x02, data_type=DataType.UNSIGNED32,
        module_id=MODULE_COMM_BOARD, unit="kWh", scale=0.001,
        description="Total Energy Production über Lebensdauer [Rohwert Wh]",
        device_class="energy", state_class="total_increasing",
    ),
    "energy_today": ParameterDef(
        name="Produktion heute",
        index=0x01, subindex=0x04, data_type=DataType.UNSIGNED32,
        module_id=MODULE_COMM_BOARD, unit="Wh", scale=1.0,
        description="Energieproduktion seit letztem Einschalten",
        device_class="energy", state_class="total_increasing",
    ),

    # ── Geglättete Messwerte (Index 0x02) ──────────────────────────────
    # PV-Strings (DC-Seite)
    "pv_voltage_1": ParameterDef(
        name="PV Spannung String 1",
        index=0x02, subindex=0x28, data_type=DataType.UNSIGNED16,
        module_id=MODULE_COMM_BOARD, unit="V", scale=0.1,
        description="PV Voltage, input 1 [V/10]",
        device_class="voltage", state_class="measurement",
    ),
    "pv_voltage_2": ParameterDef(
        name="PV Spannung String 2",
        index=0x02, subindex=0x29, data_type=DataType.UNSIGNED16,
        module_id=MODULE_COMM_BOARD, unit="V", scale=0.1,
        description="PV Voltage, input 2 [V/10]",
        device_class="voltage", state_class="measurement",
    ),
    "pv_voltage_3": ParameterDef(
        name="PV Spannung String 3",
        index=0x02, subindex=0x2A, data_type=DataType.UNSIGNED16,
        module_id=MODULE_COMM_BOARD, unit="V", scale=0.1,
        description="PV Voltage, input 3 [V/10] (nur TLX 10k/12.5k/15k)",
        device_class="voltage", state_class="measurement",
    ),
    "pv_current_1": ParameterDef(
        name="PV Strom String 1",
        index=0x02, subindex=0x2D, data_type=DataType.UNSIGNED16,
        module_id=MODULE_COMM_BOARD, unit="A", scale=0.001,
        description="PV Current, input 1 [mA]",
        device_class="current", state_class="measurement",
    ),
    "pv_current_2": ParameterDef(
        name="PV Strom String 2",
        index=0x02, subindex=0x2E, data_type=DataType.UNSIGNED16,
        module_id=MODULE_COMM_BOARD, unit="A", scale=0.001,
        description="PV Current, input 2 [mA]",
        device_class="current", state_class="measurement",
    ),
    "pv_current_3": ParameterDef(
        name="PV Strom String 3",
        index=0x02, subindex=0x2F, data_type=DataType.UNSIGNED16,
        module_id=MODULE_COMM_BOARD, unit="A", scale=0.001,
        description="PV Current, input 3 [mA] (nur TLX 10k/12.5k/15k)",
        device_class="current", state_class="measurement",
    ),
    "pv_power_1": ParameterDef(
        name="PV Leistung String 1",
        index=0x02, subindex=0x32, data_type=DataType.UNSIGNED16,
        module_id=MODULE_COMM_BOARD, unit="W", scale=1.0,
        description="PV Power, input 1 [W]",
        device_class="power", state_class="measurement",
    ),
    "pv_power_2": ParameterDef(
        name="PV Leistung String 2",
        index=0x02, subindex=0x33, data_type=DataType.UNSIGNED16,
        module_id=MODULE_COMM_BOARD, unit="W", scale=1.0,
        description="PV Power, input 2 [W]",
        device_class="power", state_class="measurement",
    ),
    "pv_power_3": ParameterDef(
        name="PV Leistung String 3",
        index=0x02, subindex=0x34, data_type=DataType.UNSIGNED16,
        module_id=MODULE_COMM_BOARD, unit="W", scale=1.0,
        description="PV Power, input 3 [W] (nur TLX 10k/12.5k/15k)",
        device_class="power", state_class="measurement",
    ),
    "pv_energy_1": ParameterDef(
        name="PV Energie String 1",
        index=0x02, subindex=0x37, data_type=DataType.UNSIGNED32,
        module_id=MODULE_COMM_BOARD, unit="Wh", scale=1.0,
        description="PV Energy, input 1 [Wh]",
        device_class="energy", state_class="total_increasing",
    ),
    "pv_energy_2": ParameterDef(
        name="PV Energie String 2",
        index=0x02, subindex=0x38, data_type=DataType.UNSIGNED32,
        module_id=MODULE_COMM_BOARD, unit="Wh", scale=1.0,
        description="PV Energy, input 2 [Wh]",
        device_class="energy", state_class="total_increasing",
    ),
    "pv_energy_3": ParameterDef(
        name="PV Energie String 3",
        index=0x02, subindex=0x39, data_type=DataType.UNSIGNED32,
        module_id=MODULE_COMM_BOARD, unit="Wh", scale=1.0,
        description="PV Energy, input 3 [Wh] (nur TLX 10k/12.5k/15k)",
        device_class="energy", state_class="total_increasing",
    ),

    # Netz (AC-Seite) - Spannungen
    "grid_voltage_l1": ParameterDef(
        name="Netzspannung L1",
        index=0x02, subindex=0x3C, data_type=DataType.UNSIGNED16,
        module_id=MODULE_COMM_BOARD, unit="V", scale=0.1,
        description="Grid voltage, phase L1 [V/10]",
        device_class="voltage", state_class="measurement",
    ),
    "grid_voltage_l2": ParameterDef(
        name="Netzspannung L2",
        index=0x02, subindex=0x3D, data_type=DataType.UNSIGNED16,
        module_id=MODULE_COMM_BOARD, unit="V", scale=0.1,
        description="Grid voltage, phase L2 [V/10]",
        device_class="voltage", state_class="measurement",
    ),
    "grid_voltage_l3": ParameterDef(
        name="Netzspannung L3",
        index=0x02, subindex=0x3E, data_type=DataType.UNSIGNED16,
        module_id=MODULE_COMM_BOARD, unit="V", scale=0.1,
        description="Grid voltage, phase L3 [V/10]",
        device_class="voltage", state_class="measurement",
    ),

    # Netz - 10-min Mittelwerte
    "grid_voltage_l1_avg": ParameterDef(
        name="Netzspannung L1 (10min Ø)",
        index=0x02, subindex=0x5B, data_type=DataType.UNSIGNED16,
        module_id=MODULE_COMM_BOARD, unit="V", scale=0.1,
        description="Grid voltage, 10-min mean, phase L1 [V/10]",
        device_class="voltage", state_class="measurement",
    ),
    "grid_voltage_l2_avg": ParameterDef(
        name="Netzspannung L2 (10min Ø)",
        index=0x02, subindex=0x5C, data_type=DataType.UNSIGNED16,
        module_id=MODULE_COMM_BOARD, unit="V", scale=0.1,
        description="Grid voltage, 10-min mean, phase L2 [V/10]",
        device_class="voltage", state_class="measurement",
    ),
    "grid_voltage_l3_avg": ParameterDef(
        name="Netzspannung L3 (10min Ø)",
        index=0x02, subindex=0x5D, data_type=DataType.UNSIGNED16,
        module_id=MODULE_COMM_BOARD, unit="V", scale=0.1,
        description="Grid voltage, 10-min mean, phase L3 [V/10]",
        device_class="voltage", state_class="measurement",
    ),

    # Netz - Ströme
    "grid_current_l1": ParameterDef(
        name="Netzstrom L1",
        index=0x02, subindex=0x3F, data_type=DataType.UNSIGNED32,
        module_id=MODULE_COMM_BOARD, unit="A", scale=0.001,
        description="Grid current, phase L1 [mA]",
        device_class="current", state_class="measurement",
    ),
    "grid_current_l2": ParameterDef(
        name="Netzstrom L2",
        index=0x02, subindex=0x40, data_type=DataType.UNSIGNED32,
        module_id=MODULE_COMM_BOARD, unit="A", scale=0.001,
        description="Grid current, phase L2 [mA]",
        device_class="current", state_class="measurement",
    ),
    "grid_current_l3": ParameterDef(
        name="Netzstrom L3",
        index=0x02, subindex=0x41, data_type=DataType.UNSIGNED32,
        module_id=MODULE_COMM_BOARD, unit="A", scale=0.001,
        description="Grid current, phase L3 [mA]",
        device_class="current", state_class="measurement",
    ),

    # Netz - Leistung
    "grid_power_l1": ParameterDef(
        name="Netzleistung L1",
        index=0x02, subindex=0x42, data_type=DataType.UNSIGNED32,
        module_id=MODULE_COMM_BOARD, unit="W", scale=1.0,
        description="Grid power, phase L1 [W]",
        device_class="power", state_class="measurement",
    ),
    "grid_power_l2": ParameterDef(
        name="Netzleistung L2",
        index=0x02, subindex=0x43, data_type=DataType.UNSIGNED32,
        module_id=MODULE_COMM_BOARD, unit="W", scale=1.0,
        description="Grid power, phase L2 [W]",
        device_class="power", state_class="measurement",
    ),
    "grid_power_l3": ParameterDef(
        name="Netzleistung L3",
        index=0x02, subindex=0x44, data_type=DataType.UNSIGNED32,
        module_id=MODULE_COMM_BOARD, unit="W", scale=1.0,
        description="Grid power, phase L3 [W]",
        device_class="power", state_class="measurement",
    ),
    "grid_power_total": ParameterDef(
        name="Netzleistung Gesamt",
        index=0x02, subindex=0x46, data_type=DataType.UNSIGNED32,
        module_id=MODULE_COMM_BOARD, unit="W", scale=1.0,
        description="Grid power, sum of L1+L2+L3 [W] = Instant Energy Production",
        device_class="power", state_class="measurement",
    ),

    # Netz - Energie heute
    "grid_energy_today_l1": ParameterDef(
        name="Netzenergie heute L1",
        index=0x02, subindex=0x47, data_type=DataType.UNSIGNED32,
        module_id=MODULE_COMM_BOARD, unit="kWh", scale=0.001,
        description="Grid Energy Today, phase L1 [Rohwert Wh]",
        device_class="energy", state_class="total_increasing",
    ),
    "grid_energy_today_l2": ParameterDef(
        name="Netzenergie heute L2",
        index=0x02, subindex=0x48, data_type=DataType.UNSIGNED32,
        module_id=MODULE_COMM_BOARD, unit="kWh", scale=0.001,
        description="Grid Energy Today, phase L2 [Rohwert Wh]",
        device_class="energy", state_class="total_increasing",
    ),
    "grid_energy_today_l3": ParameterDef(
        name="Netzenergie heute L3",
        index=0x02, subindex=0x49, data_type=DataType.UNSIGNED32,
        module_id=MODULE_COMM_BOARD, unit="kWh", scale=0.001,
        description="Grid Energy Today, phase L3 [Rohwert Wh]",
        device_class="energy", state_class="total_increasing",
    ),
    "grid_energy_today_total": ParameterDef(
        name="Netzenergie heute Gesamt",
        index=0x02, subindex=0x4A, data_type=DataType.UNSIGNED32,
        module_id=MODULE_COMM_BOARD, unit="kWh", scale=0.001,
        description="Grid Energy Today, sum of L1+L2+L3 [Rohwert Wh]",
        device_class="energy", state_class="total_increasing",
    ),

    # Netz - DC-Anteil im AC-Strom
    "grid_dc_l1": ParameterDef(
        name="DC-Anteil Strom L1",
        index=0x02, subindex=0x4C, data_type=DataType.SIGNED32,
        module_id=MODULE_COMM_BOARD, unit="mA", scale=1.0,
        description="Grid current, DC content, phase L1 [mA]",
        device_class="current", state_class="measurement",
    ),
    "grid_dc_l2": ParameterDef(
        name="DC-Anteil Strom L2",
        index=0x02, subindex=0x4D, data_type=DataType.SIGNED32,
        module_id=MODULE_COMM_BOARD, unit="mA", scale=1.0,
        description="Grid current, DC content, phase L2 [mA]",
        device_class="current", state_class="measurement",
    ),
    "grid_dc_l3": ParameterDef(
        name="DC-Anteil Strom L3",
        index=0x02, subindex=0x4E, data_type=DataType.SIGNED32,
        module_id=MODULE_COMM_BOARD, unit="mA", scale=1.0,
        description="Grid current, DC content, phase L3 [mA]",
        device_class="current", state_class="measurement",
    ),

    # Netz - Frequenz
    "grid_frequency_l1": ParameterDef(
        name="Netzfrequenz L1",
        index=0x02, subindex=0x61, data_type=DataType.UNSIGNED32,
        module_id=MODULE_COMM_BOARD, unit="Hz", scale=0.001,
        description="Grid frequency, phase L1 [mHz]",
        device_class="frequency", state_class="measurement",
    ),
    "grid_frequency_l2": ParameterDef(
        name="Netzfrequenz L2",
        index=0x02, subindex=0x62, data_type=DataType.UNSIGNED32,
        module_id=MODULE_COMM_BOARD, unit="Hz", scale=0.001,
        description="Grid frequency, phase L2 [mHz]",
        device_class="frequency", state_class="measurement",
    ),
    "grid_frequency_l3": ParameterDef(
        name="Netzfrequenz L3",
        index=0x02, subindex=0x63, data_type=DataType.UNSIGNED32,
        module_id=MODULE_COMM_BOARD, unit="Hz", scale=0.001,
        description="Grid frequency, phase L3 [mHz]",
        device_class="frequency", state_class="measurement",
    ),
    "grid_frequency_avg": ParameterDef(
        name="Netzfrequenz Ø",
        index=0x02, subindex=0x50, data_type=DataType.UNSIGNED32,
        module_id=MODULE_COMM_BOARD, unit="Hz", scale=0.001,
        description="Grid frequency, mean L1+L2+L3 [mHz]",
        device_class="frequency", state_class="measurement",
    ),

    # Sensoren (nur wenn physisch angeschlossen)
    "irradiance": ParameterDef(
        name="Einstrahlung",
        index=0x02, subindex=0x02, data_type=DataType.UNSIGNED32,
        module_id=MODULE_COMM_BOARD, unit="W/m²", scale=1.0,
        description="Global irradiance [W/m²] (nur mit Sensor)",
        device_class="irradiance", state_class="measurement",
    ),
    "ambient_temp": ParameterDef(
        name="Umgebungstemperatur",
        index=0x02, subindex=0x03, data_type=DataType.SIGNED16,
        module_id=MODULE_COMM_BOARD, unit="°C", scale=1.0,
        description="Ambient temperature [°C] (nur mit Sensor)",
        device_class="temperature", state_class="measurement",
    ),
    "pv_array_temp": ParameterDef(
        name="Modultemperatur",
        index=0x02, subindex=0x04, data_type=DataType.SIGNED16,
        module_id=MODULE_COMM_BOARD, unit="°C", scale=1.0,
        description="PV array temperature [°C] (nur mit Sensor)",
        device_class="temperature", state_class="measurement",
    ),

    # ── Status (Index 0x0A) ────────────────────────────────────────────
    "operation_mode": ParameterDef(
        name="Betriebsmodus",
        index=0x0A, subindex=0x02, data_type=DataType.UNSIGNED16,
        module_id=MODULE_COMM_BOARD, unit="", scale=1.0,
        description="Operation Mode ID",
        device_class="", state_class="",
    ),
    "latest_event": ParameterDef(
        name="Letztes Ereignis",
        index=0x0A, subindex=0x28, data_type=DataType.UNSIGNED16,
        module_id=MODULE_COMM_BOARD, unit="", scale=1.0,
        description="Latest Event Code",
        device_class="", state_class="",
    ),

    # ── Systeminfo (Index 0x1E, 0x32, 0x3C, 0x46, 0x47) ──────────────
    "hardware_type": ParameterDef(
        name="Hardware-Typ",
        index=0x1E, subindex=0x14, data_type=DataType.UNSIGNED32,
        module_id=MODULE_COMM_BOARD, unit="", scale=1.0,
        description="Hardware Type ID (6=10kW, 7=12.5kW, 8=15kW)",
    ),
    "nominal_power": ParameterDef(
        name="Nennleistung",
        index=0x47, subindex=0x01, data_type=DataType.UNSIGNED32,
        module_id=MODULE_COMM_BOARD, unit="W", scale=1.0,
        description="Nominal AC power [W]",
        device_class="power", state_class="",
    ),
    "sw_version": ParameterDef(
        name="Software-Version",
        index=0x32, subindex=0x28, data_type=DataType.UNSIGNED32,
        module_id=MODULE_COMM_BOARD, unit="", scale=0.01,
        description="Software package version [/100]",
    ),

    # ── Energielog (Index 120) ─────────────────────────────────────────
    "production_today_log": ParameterDef(
        name="Produktion heute (Log)",
        index=120, subindex=10, data_type=DataType.UNSIGNED32,
        module_id=MODULE_COMM_BOARD, unit="kWh", scale=0.001,
        description="Inverter production today [Rohwert Wh]",
        device_class="energy", state_class="total_increasing",
    ),
    "production_this_week": ParameterDef(
        name="Produktion diese Woche",
        index=120, subindex=20, data_type=DataType.UNSIGNED32,
        module_id=MODULE_COMM_BOARD, unit="kWh", scale=0.001,
        description="Inverter production this week [Rohwert Wh]",
        device_class="energy", state_class="total_increasing",
    ),
    "production_this_month": ParameterDef(
        name="Produktion diesen Monat",
        index=120, subindex=30, data_type=DataType.UNSIGNED32,
        module_id=MODULE_COMM_BOARD, unit="kWh", scale=0.001,
        description="Inverter production this month [Rohwert Wh]",
        device_class="energy", state_class="total_increasing",
    ),
    "production_this_year": ParameterDef(
        name="Produktion dieses Jahr",
        index=120, subindex=50, data_type=DataType.UNSIGNED32,
        module_id=MODULE_COMM_BOARD, unit="kWh", scale=0.001,
        description="Inverter production this year [Rohwert Wh]",
        device_class="energy", state_class="total_increasing",
    ),
}

# Betriebsmodus-Bereiche basierend auf dem Danfoss TLX Rohwert.
# Quelle: AMajland/Danfoss-TLX RS485-Implementierung + Appendix C
OPERATION_MODE_RANGES = [
    (0, 9, "Aus (Off Grid)"),
    (10, 49, "Startet (Boot)"),
    (50, 59, "Verbindet (Connecting)"),
    (60, 69, "Produziert (On Grid)"),
    (70, 79, "Störung (Fail Safe)"),
    (80, 89, "Aus, Kommunikation aktiv (Off Grid, Comm)"),
]


def get_operation_mode_text(mode_id: int) -> str:
    """Gibt den Betriebsmodus-Text für den Rohwert zurück."""
    mode_id = int(mode_id)
    for low, high, text in OPERATION_MODE_RANGES:
        if low <= mode_id <= high:
            return text
    return f"Unbekannt ({mode_id})"


# Ereignis-/Fehlercodes basierend auf der Danfoss Dokumentation
# Quelle: greenenergy-repair.com/blogs/errors/danfoss + Danfoss TLX User Guide
EVENT_CODES: dict[int, str] = {
    0: "Kein Ereignis",
    1: "Netzspannung L1 zu niedrig",
    2: "Netzspannung L2 zu niedrig",
    3: "Netzspannung L3 zu niedrig",
    4: "Netzspannung L1 zu niedrig",
    5: "Netzspannung L2 zu niedrig",
    6: "Netzspannung L3 zu niedrig",
    7: "Netzspannung L1 Mittelwert zu hoch",
    8: "Netzspannung L2 Mittelwert zu hoch",
    9: "Netzspannung L3 Mittelwert zu hoch",
    10: "Netzspannung L1 zu hoch",
    11: "Netzspannung L2 zu hoch",
    12: "Netzspannung L3 zu hoch",
    13: "Netzspannung L1 zu hoch",
    14: "Netzspannung L2 zu hoch",
    15: "Netzspannung L3 zu hoch",
    19: "Netzfrequenz L1 außerhalb Bereich",
    20: "Netzfrequenz L2 außerhalb Bereich",
    21: "Netzfrequenz L3 außerhalb Bereich",
    22: "Netzfrequenz L1 außerhalb Bereich",
    23: "Netzfrequenz L2 außerhalb Bereich",
    24: "Netzfrequenz L3 außerhalb Bereich",
    40: "Netz nicht verfügbar (>10 Min.)",
    115: "Isolationswiderstand PV-Erde zu niedrig",
    201: "Interne Temperaturwarnung",
    202: "Interne Temperaturwarnung",
    203: "Interne Temperaturwarnung",
    204: "Interne Temperaturwarnung",
    205: "Interne Temperaturwarnung",
    206: "Interne Temperaturwarnung",
    207: "Interne Temperaturwarnung",
    208: "Interne Temperaturwarnung",
    223: "Anti-Islanding-Schutz ausgelöst",
    225: "Interner Speicherfehler",
    350: "RCMU-Selbsttest fehlgeschlagen",
    351: "RCMU-Selbsttest fehlgeschlagen",
    352: "RCMU-Selbsttest fehlgeschlagen",
    356: "Transistor-/Relaistest fehlgeschlagen",
    357: "Transistor-/Relaistest fehlgeschlagen",
    358: "Transistor-/Relaistest fehlgeschlagen",
    359: "Transistor-/Relaistest fehlgeschlagen",
    360: "Transistor-/Relaistest fehlgeschlagen",
    361: "Transistor-/Relaistest fehlgeschlagen",
    362: "Transistor-/Relaistest fehlgeschlagen",
    363: "Transistor-/Relaistest fehlgeschlagen",
    364: "AC-Installationsfehler",
}


def get_event_text(event_id: int) -> str:
    """Gibt den Ereignis-Text für den Rohwert zurück."""
    event_id = int(event_id)
    return EVENT_CODES.get(event_id, f"Ereignis {event_id}")


# ============================================================================
# EtherLynx Paket-Builder und -Parser
# ============================================================================


def _pad_serial(serial: str, length: int = 12) -> bytes:
    """Seriennummer als nullterminierter String mit Zero-Padding.

    Laut Doku: "Zero terminated string. Not used bytes after
    terminating zero must have zero value."
    """
    encoded = serial.encode('ascii') + b'\x00'
    return encoded.ljust(length, b'\x00')


def _build_header(
    source_serial: str,
    dest_serial: str,
    flags: int,
    transaction_no: int,
    message_id: int,
    data_length: int,
) -> bytes:
    """Baut den 52-Byte EtherLynx-Header.

    EtherLynx Packet Structure (Kapitel 5.1):
    Total: 52 bytes
    """
    header = bytearray()

    # Source serial (12 bytes, nullterminiert + zero-padded)
    header.extend(_pad_serial(source_serial, 12))

    # Destination (24 bytes, nullterminiert + zero-padded)
    header.extend(_pad_serial(dest_serial, 24))

    # Byte 36-39: Data offset | flags | transaction no | message ID
    # Data offset ist in 32-bit Wörtern, Minimum = 13 (0x0D)
    byte36 = ETHERLYNX_DATA_OFFSET & 0xFF
    byte37 = flags & 0xFF
    byte38 = transaction_no & 0xFF
    byte39 = message_id & 0xFF
    header.extend(struct.pack('BBBB', byte36, byte37, byte38, byte39))

    # Total data length (4 bytes, big-endian)
    header.extend(struct.pack('>I', data_length))

    # Sequence number (4 bytes, = 0 für non-file-transfer)
    header.extend(struct.pack('>I', 0))

    # Acknowledge number (4 bytes, = 0 für Requests)
    header.extend(struct.pack('>I', 0))

    return bytes(header)


def build_ping_packet(source_serial: str = MASTER_SERIAL) -> bytes:
    """Baut ein EtherLynx Broadcast-Ping-Paket (Kapitel 5.4.1).

    Flags: FB=1 (Full Broadcast), RES=1 (Response erwartet), R=0 (Request)
    Message ID: 0x01 (Ping)
    """
    flags = Flag.FB | Flag.RES_NEEDED  # 0x28
    return _build_header(
        source_serial=source_serial,
        dest_serial="",
        flags=flags,
        transaction_no=0,
        message_id=MessageID.PING,
        data_length=0,
    )


def build_get_parameters_packet(
    source_serial: str,
    dest_serial: str,
    parameters: list[ParameterDef],
    transaction_no: int = 0,
) -> bytes:
    """Baut ein Get Parameter Values Paket (Kapitel 5.4.2).

    Flags: SB=1 (Single Broadcast an spezifischen Inverter),
           RES=1 (Response erwartet), R=0 (Request)
    Message ID: 0x02
    """
    flags = Flag.SB | Flag.RES_NEEDED  # 0x22

    # Data payload aufbauen
    data = bytearray()

    # Byte 0-3: Anzahl der Parameter-Requests (32-bit, Little-Endian)
    num_params = len(parameters)
    data.extend(struct.pack('<I', num_params))

    # Pro Parameter: 8 Bytes
    for param in parameters:
        # Attributes Byte: E(0)|Type(0000)|SG(0=Get)|unused(00) = 0x00
        attr_byte = 0x00

        # Module IDs: Source (obere 4 bits) = Comm Board, Dest (untere 4 bits) = Comm Board
        # Laut Doku-Beispiel: Source=8, Dest=8 → 0x88
        module_byte = ((param.module_id & 0x0F) << 4) | (param.module_id & 0x0F)

        # Parameter index und subindex
        data.extend(struct.pack('BBBB',
            attr_byte,
            module_byte,
            param.index & 0xFF,
            param.subindex & 0xFF,
        ))

        # Parameter value = 0 bei Get-Request
        data.extend(struct.pack('>I', 0))

    # Header bauen
    header = _build_header(
        source_serial=source_serial,
        dest_serial=dest_serial,
        flags=flags,
        transaction_no=transaction_no,
        message_id=MessageID.GET_SET_PARAMETER,
        data_length=len(data),
    )

    return header + bytes(data)


def _response_matches(
    data: bytes,
    expected_message_id: int,
    expected_transaction: int,
) -> bool:
    """Prüft, ob ein empfangenes Datagramm zur gesendeten Anfrage gehört.

    Korreliert anhand der Header-Felder (Kapitel 5.1): Das Response-Bit muss
    gesetzt sein, Message ID (Byte 39) und Transaktionsnummer (Byte 38) müssen
    mit der Anfrage übereinstimmen. Laut Spezifikation spiegelt der Inverter die
    Transaktionsnummer in der Antwort (Beispiel Kapitel 6.4.2: Request 0x4A →
    Response 0x4A). Dadurch werden verspätete, doppelte oder fremde Pakete
    verworfen, statt sie der falschen Anfrage zuzuordnen.
    """
    if len(data) < ETHERLYNX_HEADER_SIZE:
        return False
    if not (data[37] & Flag.RESPONSE):
        return False
    if data[39] != (expected_message_id & 0xFF):
        return False
    return data[38] == (expected_transaction & 0xFF)


def parse_ping_response(data: bytes) -> str | None:
    """Parst eine Ping-Response und extrahiert die Inverter-Seriennummer.

    Laut Doku (Kapitel 5.4.1 / 6.4.2):
    Die Response enthält im Source-Feld die Seriennummer des antwortenden Inverters.
    """
    if len(data) < ETHERLYNX_HEADER_SIZE:
        logger.warning(f"Ping-Response zu kurz: {len(data)} Bytes")
        return None

    # Prüfe ob es eine Response ist (R-Bit gesetzt)
    flags = data[37]
    if not (flags & Flag.RESPONSE):
        logger.debug("Kein Response-Paket (R-Bit nicht gesetzt)")
        return None

    # Source serial number: Bytes 0-11, nullterminierter ASCII-String
    serial_bytes = data[0:12]
    serial = serial_bytes.split(b'\x00')[0].decode('ascii', errors='replace')

    return serial if serial else None


def parse_parameter_response(
    data: bytes,
    requested_params: list[tuple[str, ParameterDef]],
) -> dict[str, Any]:
    """Parst eine Get Parameter Values Response (Kapitel 5.4.2.2).

    Response hat gleiche Struktur wie Request, aber mit gefüllten Werten.
    """
    results = {}

    if len(data) < ETHERLYNX_HEADER_SIZE:
        logger.error(f"Response zu kurz: {len(data)} Bytes")
        return results

    # Prüfe Flags
    flags = data[37]
    if not (flags & Flag.RESPONSE):
        logger.warning("Kein Response-Paket")
        return results

    # Prüfe auf Fehler
    if flags & Flag.ERROR:
        logger.error("Inverter meldet Fehler in Response")
        return results

    # Data beginnt nach dem Header (52 Bytes)
    payload = data[ETHERLYNX_HEADER_SIZE:]

    if len(payload) < 4:
        logger.error("Payload zu kurz für Parameteranzahl")
        return results

    # Anzahl Parameter (erstes Byte des 4-Byte-Headers)
    num_params = payload[0]

    if num_params != len(requested_params):
        logger.warning(
            f"Erwartete {len(requested_params)} Parameter, "
            f"erhielt {num_params}"
        )

    # Parse jedes Parameter-Ergebnis (je 8 Bytes, ab Offset 4)
    offset = 4
    for i, (key, param_def) in enumerate(requested_params):
        if offset + 8 > len(payload):
            logger.warning(f"Payload endet vor Parameter {i+1}")
            break

        attr_byte = payload[offset]
        _ = payload[offset + 1]  # module_byte (nicht ausgewertet)
        param_index = payload[offset + 2]
        param_subindex = payload[offset + 3]
        raw_value = payload[offset + 4: offset + 8]

        # Parameter-Identität gegen die Anfrage prüfen. Die Response hat laut
        # Kapitel 5.4.2.2 dieselbe Struktur inkl. Index/Subindex wie der Request.
        # Stimmt sie nicht überein, ist die positionsbasierte Zuordnung nicht
        # vertrauenswürdig → Wert verwerfen statt einen falschen Wert zu melden.
        if (
            param_index != (param_def.index & 0xFF)
            or param_subindex != (param_def.subindex & 0xFF)
        ):
            logger.warning(
                "Parameter-Identität weicht ab für %s: erwartet "
                "Index=%#x/Sub=%#x, erhielt Index=%#x/Sub=%#x",
                param_def.name,
                param_def.index & 0xFF,
                param_def.subindex & 0xFF,
                param_index,
                param_subindex,
            )
            results[key] = None
            offset += 8
            continue

        # Prüfe Error-Bit im Attributes-Byte
        error_bit = attr_byte & 0x01
        if error_bit:
            logger.warning(
                f"Fehler bei Parameter {param_def.name} "
                f"(Index={param_index:#x}, Sub={param_subindex:#x})"
            )
            offset += 8
            continue

        # Datentyp aus Attributes extrahieren (Bits 1-4)
        data_type = (attr_byte >> 1) & 0x0F

        # Wert parsen abhängig vom Datentyp
        # Byte order: LSB first (Intel format) laut Doku
        value = _parse_value(raw_value, data_type, param_def.data_type)

        # Skalierung anwenden
        if value is not None and param_def.scale != 1.0:
            value = round(value * param_def.scale, 3)

        results[key] = value

        offset += 8

    return results


def _parse_value(
    raw: bytes,
    response_type: int,
    expected_type: int,
) -> float | None:
    """Parst einen 4-Byte Parameterwert basierend auf dem Datentyp.

    Werte sind im 4-Byte-Feld rechts-aligniert (Big-Endian / Network Byte Order).
    Kleinere Typen (8/16 Bit) stehen in den hinteren Bytes des Feldes.
    """
    if len(raw) != 4:
        return None

    # Verwende den Response-Datentyp wenn verfügbar, sonst den erwarteten
    dtype = response_type if response_type != 0 else expected_type

    try:
        if dtype == DataType.BOOLEAN:
            return float(struct.unpack('>I', raw)[0] != 0)
        elif dtype == DataType.SIGNED8:
            return float(struct.unpack('>b', raw[3:4])[0])
        elif dtype == DataType.SIGNED16:
            return float(struct.unpack('>h', raw[2:4])[0])
        elif dtype == DataType.SIGNED32:
            return float(struct.unpack('>i', raw)[0])
        elif dtype == DataType.UNSIGNED8:
            return float(raw[3])
        elif dtype == DataType.UNSIGNED16:
            return float(struct.unpack('>H', raw[2:4])[0])
        elif dtype == DataType.UNSIGNED32:
            return float(struct.unpack('>I', raw)[0])
        elif dtype == DataType.FLOAT:
            return float(struct.unpack('>f', raw)[0])
        elif dtype in (DataType.PACKED_BYTES, DataType.PACKED_WORDS):
            return float(struct.unpack('>I', raw)[0])
        else:
            # Fallback: unsigned 32
            return float(struct.unpack('>I', raw)[0])
    except struct.error as e:  # pragma: no cover
        logger.error(f"Struct-Fehler beim Parsen: {e}")
        return None


# ============================================================================
# Asyncio DatagramProtocol
# ============================================================================


class _EtherLynxProtocol(asyncio.DatagramProtocol):
    """Asyncio DatagramProtocol für EtherLynx-UDP-Kommunikation."""

    def __init__(self) -> None:
        self.transport: asyncio.DatagramTransport | None = None
        # Empfangene Datagramme (oder Transportfehler) werden gepuffert, damit
        # send_receive nicht passende Pakete verwerfen und weiter warten kann.
        self._queue: asyncio.Queue[bytes | Exception] = asyncio.Queue()

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        """Transport-Verbindung hergestellt."""
        self.transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        """Empfangenes UDP-Datagramm puffern."""
        self._queue.put_nowait(data)

    def error_received(self, exc: Exception) -> None:
        """Transport-Fehler puffern."""
        self._queue.put_nowait(exc)

    def connection_lost(self, exc: Exception | None) -> None:
        """Verbindung geschlossen."""

    async def send_receive(
        self,
        data: bytes,
        timeout: float,
        validate: Callable[[bytes], bool] | None = None,
    ) -> bytes | None:
        """Sendet ein Datagramm und wartet auf die passende Antwort.

        Verwirft Datagramme, die ``validate`` nicht akzeptiert (verspätete,
        doppelte oder fremde Pakete), und wartet innerhalb von ``timeout``
        weiter. Gibt None zurück bei Timeout oder Transportfehler.
        """
        if self.transport is None:
            raise RuntimeError("send_receive aufgerufen ohne aktive Verbindung")

        # Veraltete Datagramme aus einem früheren Aufruf verwerfen.
        while not self._queue.empty():
            self._queue.get_nowait()

        self.transport.sendto(data)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                logger.warning("Timeout beim Warten auf Antwort (%.1f s)", timeout)
                return None
            try:
                item = await asyncio.wait_for(self._queue.get(), timeout=remaining)
            except asyncio.TimeoutError:
                logger.warning("Timeout beim Warten auf Antwort (%.1f s)", timeout)
                return None
            if isinstance(item, Exception):
                if isinstance(item, OSError) and item.errno == errno.ECONNREFUSED:
                    logger.error(
                        "UDP-Anfrage abgelehnt: %s. Prüfe, ob der Inverter "
                        "EtherLynx unterstützt (TLX Pro/Pro+) oder eine Firewall "
                        "UDP aktiv ablehnt. Ein erreichbarer Webserver allein "
                        "bestätigt keine EtherLynx-Unterstützung.",
                        item,
                    )
                else:
                    logger.error("Socket-Fehler: %s", item)
                return None
            if validate is not None and not validate(item):
                logger.debug(
                    "Verwerfe nicht zugeordnetes Datagramm (%d Bytes)", len(item)
                )
                continue
            return item


# ============================================================================
# EtherLynx Client-Klasse
# ============================================================================


class DanfossEtherLynx:
    """Async-Client für die Kommunikation mit Danfoss TLX Pro über EtherLynx/UDP.

    Verwendung:
        async with DanfossEtherLynx("192.168.1.100") as client:
            serial = await client.discover()
            data = await client.read_all()
    """

    def __init__(
        self,
        inverter_ip: str,
        port: int = ETHERLYNX_PORT,
        timeout: float = DEFAULT_TIMEOUT,
        master_serial: str = MASTER_SERIAL,
    ) -> None:
        self.inverter_ip = inverter_ip
        self.port = port
        self.timeout = timeout
        self.master_serial = master_serial
        self._inverter_serial: str | None = None
        self._transaction_counter = 0
        self._transport: asyncio.DatagramTransport | None = None
        self._protocol: _EtherLynxProtocol | None = None

    async def _get_connection(self) -> _EtherLynxProtocol:
        """Öffnet oder gibt bestehenden Datagram-Endpoint zurück."""
        if self._transport is None or self._transport.is_closing():
            loop = asyncio.get_running_loop()
            self._transport, self._protocol = await loop.create_datagram_endpoint(
                _EtherLynxProtocol,
                remote_addr=(self.inverter_ip, self.port),
            )
        if self._protocol is None:
            raise RuntimeError("_protocol ist None nach create_datagram_endpoint")
        return self._protocol

    async def _send_receive_async(
        self,
        packet: bytes,
        timeout: float | None = None,
    ) -> bytes | None:
        """Sendet UDP-Paket und wartet auf die zugehörige Antwort.

        Der Validator wird aus dem gesendeten Paket abgeleitet (Message ID in
        Byte 39, Transaktionsnummer in Byte 38), sodass nur die korrelierte
        Antwort akzeptiert wird.
        """
        protocol = await self._get_connection()
        validate: Callable[[bytes], bool] | None = None
        if len(packet) >= ETHERLYNX_HEADER_SIZE:
            validate = functools.partial(
                _response_matches,
                expected_message_id=packet[39],
                expected_transaction=packet[38],
            )
        return await protocol.send_receive(
            packet,
            timeout=self.timeout if timeout is None else timeout,
            validate=validate,
        )

    def _next_transaction(self) -> int:
        """Inkrementiert und gibt die nächste Transaktionsnummer zurück."""
        self._transaction_counter = (self._transaction_counter + 1) & 0xFF
        return self._transaction_counter

    async def close(self) -> None:
        """Schließt den UDP-Datagram-Endpoint."""
        if self._transport is not None:
            self._transport.close()
            self._transport = None
            self._protocol = None

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: object) -> None:
        await self.close()

    @property
    def inverter_serial(self) -> str | None:
        """Die Seriennummer des entdeckten Inverters."""
        return self._inverter_serial

    @inverter_serial.setter
    def inverter_serial(self, serial: str) -> None:
        """Setzt die Seriennummer manuell (falls Discovery übersprungen wird)."""
        self._inverter_serial = serial

    async def discover(self) -> str | None:
        """Entdeckt den Inverter per Ping und gibt die Seriennummer zurück.

        Sendet ein Full Broadcast Ping (Kapitel 5.4.1).
        Der Inverter antwortet mit seiner Seriennummer.
        """
        logger.info("Sende Ping an %s:%s...", self.inverter_ip, self.port)
        packet = build_ping_packet(self.master_serial)
        response = await self._send_receive_async(packet, timeout=DISCOVERY_TIMEOUT)

        if response is None:
            logger.error(
                "Kein Inverter antwortet - ist er eingeschaltet und erreichbar?"
            )
            return None

        serial = parse_ping_response(response)
        if serial:
            self._inverter_serial = serial
            logger.info("Inverter gefunden! Seriennummer: %s", serial)

        return serial

    async def read_parameters(
        self,
        param_keys: list[str],
        max_per_request: int = 10,
    ) -> dict[str, Any]:
        """Liest die angegebenen Parameter vom Inverter.

        Args:
            param_keys: Liste von Schlüsseln aus TLX_PARAMETERS
            max_per_request: Max. Parameter pro UDP-Request

        Returns:
            Dict mit param_key → skalierter Wert
        """
        if not self._inverter_serial:
            logger.info("Keine Seriennummer bekannt, starte Discovery...")
            if not await self.discover():
                return {}

        params: list[tuple[str, ParameterDef]] = []
        for key in param_keys:
            if key in TLX_PARAMETERS:
                params.append((key, TLX_PARAMETERS[key]))
            else:
                logger.warning("Unbekannter Parameter: %s", key)

        all_results: dict[str, Any] = {}

        for batch_start in range(0, len(params), max_per_request):
            batch = params[batch_start : batch_start + max_per_request]

            # Ein erneuter Versuch, bevor der Batch als endgültig fehlgeschlagen
            # gilt (deckt vereinzelten UDP-Paketverlust ab). Die Transaktions-
            # nummer bleibt beim Retry gleich (Spec §5.1: wird bei erneutem
            # Senden NICHT inkrementiert) — so kann auch eine nur verspätete
            # erste Antwort dem zweiten Versuch zugeordnet werden.
            transaction_no = self._next_transaction()
            response = await self._read_batch(batch, transaction_no)
            if response is None:
                response = await self._read_batch(batch, transaction_no)

            if response is None:
                # Lautes Scheitern: eine unvollständige Antwort darf nicht als
                # erfolgreiche Aktualisierung mit fehlenden Werten durchgehen.
                raise EtherLynxError(
                    f"Keine Antwort für Parameter-Batch "
                    f"{batch_start}-{batch_start + len(batch)} "
                    f"von {self.inverter_ip}"
                )

            results = parse_parameter_response(response, batch)
            all_results.update(results)

            if batch_start + max_per_request < len(params):
                await asyncio.sleep(0.1)

        return all_results

    async def _read_batch(
        self,
        batch: list[tuple[str, ParameterDef]],
        transaction_no: int,
    ) -> bytes | None:
        """Sendet einen Parameter-Batch und gibt die rohe Antwort zurück."""
        packet = build_get_parameters_packet(
            source_serial=self.master_serial,
            dest_serial=self._inverter_serial,  # type: ignore[arg-type]
            parameters=[pdef for _, pdef in batch],
            transaction_no=transaction_no,
        )
        return await self._send_receive_async(packet)

    async def read_all(self) -> dict[str, Any]:
        """Liest alle definierten Parameter vom Inverter."""
        return await self.read_parameters(list(TLX_PARAMETERS.keys()))

    async def read_realtime(self) -> dict[str, Any]:
        """Liest nur die häufig benötigten Echtzeit-Parameter.

        Optimiert für schnelle, häufige Abfragen (z.B. alle 10 Sekunden).
        Enthält: Leistung, Spannung, Strom, Frequenz, Status.
        """
        realtime_keys = [
            # Aktuelle Leistung
            "grid_power_total",
            "grid_power_l1", "grid_power_l2", "grid_power_l3",
            # PV-Strings
            "pv_voltage_1", "pv_voltage_2",
            "pv_current_1", "pv_current_2",
            "pv_power_1", "pv_power_2",
            # Netz
            "grid_voltage_l1", "grid_voltage_l2", "grid_voltage_l3",
            "grid_current_l1", "grid_current_l2", "grid_current_l3",
            "grid_frequency_avg",
            # Status
            "operation_mode",
            # Energie heute
            "grid_energy_today_total",
        ]
        return await self.read_parameters(realtime_keys)

    async def read_energy(self) -> dict[str, Any]:
        """Liest Energie-/Produktionswerte (seltener abgefragt)."""
        energy_keys = [
            "total_energy", "energy_today",
            "grid_energy_today_total",
            "grid_energy_today_l1", "grid_energy_today_l2", "grid_energy_today_l3",
            "pv_energy_1", "pv_energy_2",
            "production_today_log", "production_this_week",
            "production_this_month", "production_this_year",
        ]
        return await self.read_parameters(energy_keys)

    def get_status_text(self, mode_id: int) -> str:
        """Gibt den Betriebsmodus als Text zurück."""
        return get_operation_mode_text(mode_id)


# ============================================================================
# Standalone-Ausführung
# ============================================================================


async def _async_main(args: Any) -> int:  # pragma: no cover
    """Async-Hauptfunktion für das Kommandozeilen-Tool."""
    async with DanfossEtherLynx(args.ip, timeout=args.timeout) as client:
        # Seriennummer setzen oder Discovery
        if args.serial:
            client.inverter_serial = args.serial
        else:
            serial = await client.discover()
            if not serial:
                logger.error("Inverter nicht erreichbar. Beende.")
                return 1

        if args.mode == "discover":
            # Nur Discovery
            print(json.dumps({
                "inverter_ip": args.ip,
                "inverter_serial": client.inverter_serial,
                "status": "online",
            }, indent=2))
            return 0

        # Parameter lesen
        if args.mode == "realtime":
            data = await client.read_realtime()
        elif args.mode == "energy":
            data = await client.read_energy()
        else:  # all / json
            data = await client.read_all()

        # Betriebsmodus-Text hinzufügen
        if "operation_mode" in data:
            data["operation_mode_text"] = client.get_status_text(
                data["operation_mode"]
            )

        # JSON-Ausgabe
        print(json.dumps(data, indent=2, ensure_ascii=False))
        return 0


def main() -> int:
    """Kommandozeilen-Tool für schnelle Tests."""
    import argparse

    parser = argparse.ArgumentParser(
        description="Danfoss TLX Pro EtherLynx Abfrage-Tool"
    )
    parser.add_argument(
        "ip",
        help="IP-Adresse des Danfoss TLX Pro Wechselrichters"
    )
    parser.add_argument(
        "--mode", "-m",
        choices=["all", "realtime", "energy", "discover", "json"],
        default="json",
        help="Abfragemodus (default: json)"
    )
    parser.add_argument(
        "--timeout", "-t",
        type=float, default=DEFAULT_TIMEOUT,
        help="Timeout in Sekunden (default: %(default)s)"
    )
    parser.add_argument(
        "--serial", "-s",
        help="Inverter-Seriennummer (überspringt Discovery)"
    )
    parser.add_argument(
        "--verbose", "-v",
        action="store_true",
        help="Verbose/Debug-Ausgabe"
    )

    args = parser.parse_args()

    # Logging
    log_level = logging.DEBUG if args.verbose else logging.INFO
    logging.basicConfig(
        level=log_level,
        format="%(asctime)s [%(levelname)s] %(message)s"
    )

    return asyncio.run(_async_main(args))


if __name__ == "__main__":
    sys.exit(main())
