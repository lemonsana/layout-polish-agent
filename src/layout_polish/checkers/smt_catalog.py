"""Static snapshot catalog of JLCPCB Basic Part passives (0402/0603/0805).

Provenance / staleness (honest scope): this is a *bundled static
snapshot* carried over from the ``feat/studio-sync-t7`` branch
(2026-12-07), where it was recorded as checked against in-repo JLCPCB
Basic Part libraries and LCSC/JLCPCB listings at that time.  It is NOT
live data: no network request is ever made, and Basic/Extended library
membership, feeder fees and part availability change over time.  Every
consumer must label savings as an estimate from this snapshot and
require human verification of footprint/pinout/library class before
ordering.  ``CATALOG_SNAPSHOT_DATE`` is surfaced in audit output so the
staleness is visible, never hidden.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

CATALOG_SNAPSHOT_DATE = "2026-12-07"
CATALOG_PROVENANCE = (
    "bundled static snapshot from feat/studio-sync-t7 (2026-12-07); "
    "not live LCSC/JLCPCB data -- verify library class, footprint and "
    "pinout before ordering"
)
# Assumed JLCPCB SMT extended-part feeder fee per unique part group.
# A pricing assumption from the same snapshot, not a quoted price.
SMT_EXTENDED_FEE_CNY = 20


@dataclass(frozen=True)
class BasicPassivePart:
    category: str  # "R" | "C"
    package: str  # "0402" | "0603" | "0805"
    value_num: float  # Ohms for R, pF for C
    value_label: str
    lcsc_part: str
    mpn: str
    spec: str
    tolerance_pct: float = 1.0
    voltage_v: float | None = None
    dielectric: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "category": self.category,
            "package": self.package,
            "value_label": self.value_label,
            "lcsc_part": self.lcsc_part,
            "mpn": self.mpn,
            "spec": self.spec,
            "tolerance_pct": self.tolerance_pct,
            "voltage_v": self.voltage_v,
            "dielectric": self.dielectric,
        }


# Snapshot entries (see module docstring for provenance/staleness).
VERIFIED_BASIC_PARTS: tuple[BasicPassivePart, ...] = (
    # ---- Resistors 0402 (±1%, 1/16W, UNI-ROYAL) ----
    BasicPassivePart("R", "0402", 0.0, "0Ω", "C17168", "0402WGF0000TCE", "0Ω ±1% 62.5mW", 1.0),
    BasicPassivePart("R", "0402", 22.0, "22Ω", "C25092", "0402WGF220JTCE", "22Ω ±1% 62.5mW", 1.0),
    BasicPassivePart("R", "0402", 100.0, "100Ω", "C25076", "0402WGF1000TCE", "100Ω ±1% 62.5mW", 1.0),
    BasicPassivePart("R", "0402", 120.0, "120Ω", "C25079", "0402WGF1200TCE", "120Ω ±1% 62.5mW", 1.0),
    BasicPassivePart("R", "0402", 200.0, "200Ω", "C25087", "0402WGF2000TCE", "200Ω ±1% 62.5mW", 1.0),
    BasicPassivePart("R", "0402", 330.0, "330Ω", "C25104", "0402WGF3300TCE", "330Ω ±1% 62.5mW", 1.0),
    BasicPassivePart("R", "0402", 470.0, "470Ω", "C25117", "0402WGF4700TCE", "470Ω ±1% 62.5mW", 1.0),
    BasicPassivePart("R", "0402", 510.0, "510Ω", "C25122", "0402WGF5100TCE", "510Ω ±1% 62.5mW", 1.0),
    BasicPassivePart("R", "0402", 1_000.0, "1kΩ", "C11702", "0402WGF1001TCE", "1kΩ ±1% 62.5mW", 1.0),
    BasicPassivePart("R", "0402", 2_200.0, "2.2kΩ", "C25879", "0402WGF2201TCE", "2.2kΩ ±1% 62.5mW", 1.0),
    BasicPassivePart("R", "0402", 4_700.0, "4.7kΩ", "C25900", "0402WGF4701TCE", "4.7kΩ ±1% 62.5mW", 1.0),
    BasicPassivePart("R", "0402", 5_100.0, "5.1kΩ", "C25905", "0402WGF5101TCE", "5.1kΩ ±1% 62.5mW", 1.0),
    BasicPassivePart("R", "0402", 6_800.0, "6.8kΩ", "C25917", "0402WGF6801TCE", "6.8kΩ ±1% 62.5mW", 1.0),
    BasicPassivePart("R", "0402", 10_000.0, "10kΩ", "C25744", "0402WGF1002TCE", "10kΩ ±1% 62.5mW", 1.0),
    BasicPassivePart("R", "0402", 22_000.0, "22kΩ", "C25768", "0402WGF2202TCE", "22kΩ ±1% 62.5mW", 1.0),
    BasicPassivePart("R", "0402", 33_000.0, "33kΩ", "C25790", "0402WGF3302TCE", "33kΩ ±1% 62.5mW", 1.0),
    BasicPassivePart("R", "0402", 47_000.0, "47kΩ", "C25792", "0402WGF4702TCE", "47kΩ ±1% 62.5mW", 1.0),
    BasicPassivePart("R", "0402", 51_000.0, "51kΩ", "C25794", "0402WGF5102TCE", "51kΩ ±1% 62.5mW", 1.0),
    BasicPassivePart("R", "0402", 100_000.0, "100kΩ", "C25741", "0402WGF1003TCE", "100kΩ ±1% 62.5mW", 1.0),
    # ---- Resistors 0603 (±1%, 1/10W, UNI-ROYAL) ----
    BasicPassivePart("R", "0603", 0.0, "0Ω", "C21189", "0603WAF0000T5E", "0Ω ±1% 100mW", 1.0),
    BasicPassivePart("R", "0603", 47.0, "47Ω", "C23182", "0603WAF470JT5E", "47Ω ±1% 100mW", 1.0),
    BasicPassivePart("R", "0603", 100.0, "100Ω", "C22775", "0603WAF1000T5E", "100Ω ±1% 100mW", 1.0),
    BasicPassivePart("R", "0603", 150.0, "150Ω", "C22808", "0603WAF1500T5E", "150Ω ±1% 100mW", 1.0),
    BasicPassivePart("R", "0603", 220.0, "220Ω", "C22962", "0603WAF2200T5E", "220Ω ±1% 100mW", 1.0),
    BasicPassivePart("R", "0603", 330.0, "330Ω", "C23138", "0603WAF3300T5E", "330Ω ±1% 100mW", 1.0),
    BasicPassivePart("R", "0603", 1_000.0, "1kΩ", "C21190", "0603WAF1001T5E", "1kΩ ±1% 100mW", 1.0),
    BasicPassivePart("R", "0603", 2_000.0, "2kΩ", "C22975", "0603WAF2001T5E", "2kΩ ±1% 100mW", 1.0),
    BasicPassivePart("R", "0603", 2_700.0, "2.7kΩ", "C13167", "0603WAF2701T5E", "2.7kΩ ±1% 100mW", 1.0),
    BasicPassivePart("R", "0603", 4_700.0, "4.7kΩ", "C23162", "0603WAF4701T5E", "4.7kΩ ±1% 100mW", 1.0),
    BasicPassivePart("R", "0603", 5_100.0, "5.1kΩ", "C23186", "0603WAF5101T5E", "5.1kΩ ±1% 100mW", 1.0),
    BasicPassivePart("R", "0603", 10_000.0, "10kΩ", "C25804", "0603WAF1002T5E", "10kΩ ±1% 100mW", 1.0),
    BasicPassivePart("R", "0603", 20_000.0, "20kΩ", "C4184", "0603WAF2002T5E", "20kΩ ±1% 100mW", 1.0),
    BasicPassivePart("R", "0603", 22_000.0, "22kΩ", "C31850", "0603WAF2202T5E", "22kΩ ±1% 100mW", 1.0),
    BasicPassivePart("R", "0603", 51_000.0, "51kΩ", "C23196", "0603WAF5102T5E", "51kΩ ±1% 100mW", 1.0),
    BasicPassivePart("R", "0603", 56_000.0, "56kΩ", "C23206", "0603WAF5602T5E", "56kΩ ±1% 100mW", 1.0),
    BasicPassivePart("R", "0603", 100_000.0, "100kΩ", "C25803", "0603WAF1003T5E", "100kΩ ±1% 100mW", 1.0),
    BasicPassivePart("R", "0603", 1_000_000.0, "1MΩ", "C22935", "0603WAF1004T5E", "1MΩ ±1% 100mW", 1.0),
    # ---- Resistors 0805 (±1%, 1/8W, UNI-ROYAL) ----
    BasicPassivePart("R", "0805", 0.0, "0Ω", "C17477", "0805W8F0000T5E", "0Ω ±1% 125mW", 1.0),
    BasicPassivePart("R", "0805", 10.0, "10Ω", "C17415", "0805W8F100JT5E", "10Ω ±1% 125mW", 1.0),
    BasicPassivePart("R", "0805", 100.0, "100Ω", "C17408", "0805W8F1000T5E", "100Ω ±1% 125mW", 1.0),
    BasicPassivePart("R", "0805", 1_000.0, "1kΩ", "C17513", "0805W8F1001T5E", "1kΩ ±1% 125mW", 1.0),
    BasicPassivePart("R", "0805", 4_700.0, "4.7kΩ", "C17673", "0805W8F4701T5E", "4.7kΩ ±1% 125mW", 1.0),
    BasicPassivePart("R", "0805", 10_000.0, "10kΩ", "C17414", "0805W8F1002T5E", "10kΩ ±1% 125mW", 1.0),
    BasicPassivePart("R", "0805", 100_000.0, "100kΩ", "C17407", "0805W8F1003T5E", "100kΩ ±1% 125mW", 1.0),
    BasicPassivePart("R", "0805", 330_000.0, "330kΩ", "C17629", "0805W8F3303T5E", "330kΩ ±1% 125mW", 1.0),
    BasicPassivePart("R", "0805", 1_000_000.0, "1MΩ", "C17514", "0805W8F1004T5E", "1MΩ ±1% 125mW", 1.0),
    # ---- Capacitors 0402 (MLCC) ----
    BasicPassivePart("C", "0402", 22.0, "22pF", "C1555", "CL05C220JB5NNNC", "22pF ±5% 50V C0G", 5.0, 50.0, "C0G"),
    BasicPassivePart("C", "0402", 100.0, "100pF", "C1546", "0402CG101J500NT", "100pF ±5% 50V C0G", 5.0, 50.0, "C0G"),
    BasicPassivePart("C", "0402", 1_000.0, "1nF", "C1523", "0402B102K500NT", "1nF ±10% 50V X7R", 10.0, 50.0, "X7R"),
    BasicPassivePart("C", "0402", 4_700.0, "4.7nF", "C1538", "0402B472K500NT", "4.7nF ±10% 50V X7R", 10.0, 50.0, "X7R"),
    BasicPassivePart("C", "0402", 10_000.0, "10nF", "C15195", "CL05B103KB5NNNC", "10nF ±10% 50V X7R", 10.0, 50.0, "X7R"),
    BasicPassivePart("C", "0402", 22_000.0, "22nF", "C1532", "0402B223K500NT", "22nF ±10% 50V X7R", 10.0, 50.0, "X7R"),
    BasicPassivePart("C", "0402", 100_000.0, "100nF", "C1525", "CL05B104KO5NNNC", "100nF ±10% 16V X7R", 10.0, 16.0, "X7R"),
    BasicPassivePart("C", "0402", 1_000_000.0, "1uF", "C52923", "CL05A105KA5NQNC", "1uF ±10% 25V X5R", 10.0, 25.0, "X5R"),
    BasicPassivePart("C", "0402", 4_700_000.0, "4.7uF", "C23733", "CL05A475MP5NRNC", "4.7uF ±20% 10V X5R", 20.0, 10.0, "X5R"),
    BasicPassivePart("C", "0402", 10_000_000.0, "10uF", "C15525", "CL05A106MQ5NUNC", "10uF ±20% 6.3V X5R", 20.0, 6.3, "X5R"),
    # ---- Capacitors 0603 (MLCC) ----
    BasicPassivePart("C", "0603", 18.0, "18pF", "C1647", "CL10C180JB8NNNC", "18pF ±5% 50V C0G", 5.0, 50.0, "C0G"),
    BasicPassivePart("C", "0603", 22.0, "22pF", "C1653", "CL10C220JB8NNNC", "22pF ±5% 50V C0G", 5.0, 50.0, "C0G"),
    BasicPassivePart("C", "0603", 33.0, "33pF", "C1663", "CL10C330JB8NNNC", "33pF ±5% 50V C0G", 5.0, 50.0, "C0G"),
    BasicPassivePart("C", "0603", 1_000.0, "1nF", "C1588", "CL10B102KB8NNNC", "1nF ±10% 50V X7R", 10.0, 50.0, "X7R"),
    BasicPassivePart("C", "0603", 10_000.0, "10nF", "C1589", "CL10B103KB8NNNC", "10nF ±10% 50V X7R", 10.0, 50.0, "X7R"),
    BasicPassivePart("C", "0603", 22_000.0, "22nF", "C21122", "CL10B223KB8NNNC", "22nF ±10% 50V X7R", 10.0, 50.0, "X7R"),
    BasicPassivePart("C", "0603", 100_000.0, "100nF", "C14663", "CC0603KRX7R9BB104", "100nF ±10% 50V X7R", 10.0, 50.0, "X7R"),
    BasicPassivePart("C", "0603", 1_000_000.0, "1uF", "C15849", "CL10A105KB8NNNC", "1uF ±10% 50V X5R", 10.0, 50.0, "X5R"),
    BasicPassivePart("C", "0603", 2_200_000.0, "2.2uF", "C23630", "CL10A225KO8NNNC", "2.2uF ±10% 16V X5R", 10.0, 16.0, "X5R"),
    BasicPassivePart("C", "0603", 4_700_000.0, "4.7uF", "C19666", "CL10A475KO8NNNC", "4.7uF ±10% 16V X5R", 10.0, 16.0, "X5R"),
    BasicPassivePart("C", "0603", 10_000_000.0, "10uF", "C19702", "CL10A106KP8NNNC", "10uF ±10% 10V X5R", 10.0, 10.0, "X5R"),
    # ---- Capacitors 0805 (MLCC) ----
    BasicPassivePart("C", "0805", 100.0, "100pF", "C1790", "CL21C101JBANNNC", "100pF ±5% 50V C0G", 5.0, 50.0, "C0G"),
    BasicPassivePart("C", "0805", 10_000.0, "10nF", "C1710", "CL21B103KBANNNC", "10nF ±10% 50V X7R", 10.0, 50.0, "X7R"),
    BasicPassivePart("C", "0805", 100_000.0, "100nF", "C49678", "CC0805KRX7R9BB104", "100nF ±10% 50V X7R", 10.0, 50.0, "X7R"),
    BasicPassivePart("C", "0805", 1_000_000.0, "1uF", "C28323", "CL21B105KBFNNNE", "1uF ±10% 50V X7R", 10.0, 50.0, "X7R"),
    BasicPassivePart("C", "0805", 4_700_000.0, "4.7uF", "C1779", "CL21A475KAQNNNE", "4.7uF ±10% 25V X5R", 10.0, 25.0, "X5R"),
    BasicPassivePart("C", "0805", 10_000_000.0, "10uF", "C15850", "CL21A106KAYNNNE", "10uF ±10% 25V X5R", 10.0, 25.0, "X5R"),
    BasicPassivePart("C", "0805", 22_000_000.0, "22uF", "C45783", "CL21A226MAQNNNE", "22uF ±20% 25V X5R", 20.0, 25.0, "X5R"),
)
BASIC_PART_BY_CODE: dict[str, BasicPassivePart] = {p.lcsc_part: p for p in VERIFIED_BASIC_PARTS}
