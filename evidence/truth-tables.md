# Sanitized truth tables

Numbers below are measured results recorded during development. They are
truth tables, not marketing percentages: each row names its sample and
what was compared. External board files are identified by SHA-256 in
`manifest.json` and are not vendored here.

## In-repo sanitized samples (offline reproducible)

| Board | Reproduction | Expected |
|---|---|---|
| `stm32f405_board` | `python scripts/run_demo.py` | demo verdict ok |
| `current_0_20ma_board` | `python scripts/run_demo.py` | demo verdict ok; 1 documented pre-existing `REF_DANGLING` format error in the source sample |
| `usb_hub_board` | `python scripts/run_demo.py` | demo verdict ok |

## Lin Hai flight controller (external `.epro2`, hash in manifest)

| Check | Measured result | Basis |
|---|---|---|
| Main board size | 4 layers, 84 components, 1145 tracks, 55.0×32.0 mm | parsed board model |
| Layer roles | L2/L3 GND pours carry signal segments; no dedicated power plane | role identification vs board structure |
| Schematic S4 named-net comparison | 482 comparisons, 0 mismatches | schematic pin nets vs PCB pad nets, alias-aware |
| Schematic findings, 5 boards | 0 | S1/S2/S3/S4/S5/S7 |

## BSD blind-spot monitor (external `.epro2`, hash in manifest)

| Check | Measured result | Basis |
|---|---|---|
| PCB1_1 size | 59 components, 785 tracks, paired schematic | parsed board model |
| U4 classification | BUCK, `vout_net=+5V`, `output_caps=[C11]` | schematic pin→net truth |
| Return risk | U3 LDO overall A (broken), U4 buck overall B | M5 structured half attribution |
| Schematic S1 | U7 radar 5 pins unconnected in schematic; R7/R8 one floating pin each | schematic vs PCB designator/pin sets |
| Datasheet findings with sheets | 0 on PCB1_1 | constraint-sheet checks actually executed |

## KiCad boards (external files, hashes in manifest)

| Board | Evidence level | Measured result |
|---|---|---|
| ErdemA33 4-layer | offline, hand-filled role expectation | roles SIGNAL/GROUND_PLANE/SPLIT_POWER/SIGNAL; 933 segments, 204 vias, 7 zones |
| antmicro 6-layer | offline first run, **no human layer-role truth** | roles SIG/GND/SIG/SIG/PWR/SIG; 309 topology events; stitching A85/B224/C0 |
| pinguz97 8-layer | offline first run, **no human layer-role truth** | 1 UNKNOWN + 3 UNUSED_DECLARED layers; 471 topology events; stitching A0/B405/C66 |

6/8-layer results prove the parser/engine path runs and pin exact
numbers; they do not prove role correctness against human truth, and
there is no JLCEDA 6/8-layer real board or live-EDA record yet.

## Multi-model evaluation (historical log in repo)

| Vendor | Result | Basis |
|---|---|---|
| Google-Gemini | 8/8 PASS | fixed 8-task suite, deterministic validators, sanitized log |
| DeepSeek | 7/8 PARTIAL | same suite and validators |

No other preset has a measured result. Preset presence in code is a
configuration template, not a compatibility result.
