# 示例板（Examples）

LayoutPolish 的示例板分两类，**第三方板全部可选下载、默认不下载**；
只有作者自绘的三块随软件打包。

## 随软件打包（作者自绘）

| 板 | 路径 | 来源 |
| :--- | :--- | :--- |
| STM32F405 主控开发板 | `samples/stm32f405_board` | 作者自绘（2026-12-11 作者确认） |
| 0-20mA 模拟/数字混合板 | `samples/current_0_20ma_board` | 作者自绘（2026-12-11 作者确认） |
| 多口 USB 集线器检测板 | `samples/usb_hub_board` | 作者自绘（2026-12-11 作者确认） |

另有基于 `samples/stm32f405_board` 派生的对照板 `examples/faulty-vs-fixed/`。

## 可选下载（第三方，默认不下载）

29 块宽松许可的 KiCad 板：4 层 ×10、6 层 ×10、8 层 ×9（2026-12-13 扩展；每块归档均已下载校验 SHA-256、层数直读 `.kicad_pcb` 叠层/layers 段、许可文件逐块核对；引擎实测为解析+层角色+跨层拓扑+缝合，固定提交）。仓库**不**再分发这些设计
文件；清单 `src/layout_polish/examples_manifest.json` 只记录来源、
固定上游提交、归档 SHA-256/体积、许可、署名与解压子树。下载是用户
显式动作：先展示许可/署名/体积并确认，下载后校验 SHA-256，
不匹配或网络失败则删除下载内容、不安装任何文件；解压只取清单
`include` 子树（带 zip-slip 防护），下载内容永不执行。
**第三方板保留各自许可，不受本仓库 MIT 许可覆盖。**

| 层 | 板 | 许可 | 署名 | 下载体积 | 制造状态 | 引擎实测（固定提交） |
| :--- | :--- | :--- | :--- | ---: | :--- | :--- |
| 4 | MiniF405-HD | MIT | Copyright (c) 2026 Yaswanth (yaswanth-yashu) | 16.0 MB | AI 辅助设计，未打板/未飞行验证 | multilayer 路由；105 器件；184 换层事件；缝合 A120/B64/C0；层角色 MSP/GND/GND/SIG |
| 4 | Glasgow Interface Explorer revC3 | Apache-2.0 OR 0BSD | GlasgowEmbedded contributors | 51.2 MB | 量产在售产品（Crowd Supply / 1BitSquared） | multilayer 路由；272 器件；287 换层事件；缝合 A30/B257/C0；层角色 SIG/GND/MIXED_SIGNAL_POUR/MIXED_SIGNAL_POUR |
| 4 | Koppar LTE Modem | CERN-OHL-P-2.0 | Koppar-AI (no copyright line in LICENSE; attribution inferred from repo owner) | 8.0 MB | AI 设计；已打板测试（首批一处模块 USB 引脚返工） | multilayer 路由；123 器件；118 换层事件；缝合 A0/B118/C0；层角色 MIXED_SIGNAL_POUR/MIXED_GND_ROUTING/PWR/MIXED_SIGNAL_POUR；解析+拓扑 1.42s |
| 4 | Matt Venn basic-ecp5-pcb | CERN-OHL-P-2.0 | Matt Venn (attribution inferred; license text file present but not fetched verbatim) | 2.8 MB | 已打板测试，OSHWA ES000012 | unknown 路由；旧 KiCad 格式 module 未转换（器件 0，segments 1148/vias 130）；53 换层事件；缝合 A0/B53/C0；层角色 SIG/GND/UNKNOWN/SIG；解析+拓扑 0.37s |
| 4 | Antmicro Scalenode CM4 Baseboard | Apache-2.0 | Copyright (c) 2020-2023 Antmicro (README via BoardRepo) | 43.0 MB | Antmicro 开源硬件载板（PoE/NVMe） | multilayer 路由；146 器件；213 换层事件；缝合 A0/B213/C0；层角色 MIXED_SIGNAL_POUR/GND/MIXED_POWER_GND/MIXED_SIGNAL_POUR；解析+拓扑 3.2s |
| 4 | Watchy (SQFMI) | MIT | Copyright (c) 2026 SQFMI | 1.4 MB | 量产在售产品（ESP32-S3 电子墨水智能手表） | multilayer 路由；86 器件；55 换层事件；缝合 A0/B9/C46；层角色 SIG/UNUSED_DECLARED/SIG/SIG；解析+拓扑 0.14s |
| 4 | GreatFET One (Azalea) | BSD-3-Clause | Copyright (c) 2017, Great Scott Gadgets | 0.9 MB | 已制造在售（仓库已标记 deprecated） | unknown 路由；旧 KiCad 格式 module 未转换（器件 0，segments 1412/vias 176）；95 换层事件；缝合 A0/B95/C0；层角色 SIG/GND/PWR/MIXED_SIGNAL_POUR；解析+拓扑 0.41s |
| 4 | ULX3S | MIT (modified, logo-preservation condition) | Copyright (c) 2016-2018 EMARD | 39.2 MB | 已制造在售的 ECP5 开发板 | multilayer 路由；235 器件；410 换层事件；缝合 A0/B410/C0；层角色 MIXED_SIGNAL_POUR/MIXED_SIGNAL_POUR/MIXED_GND_ROUTING/MIXED_SIGNAL_POUR；解析+拓扑 3.32s |
| 4 | HSLink Pro v1.2.1 | Apache-2.0 | Cherry Embedded Solutions / cherry-embedded (attribution inferred; Apache text has no holder line) | 8.0 MB | USB 调试探针（v1.2.1） | multilayer 路由；131 器件；142 换层事件；缝合 A0/B38/C104；层角色 SIG/SIG/SIG/SIG；解析+拓扑 0.37s |
| 4 | Tokay Lite ai-camera-rev3.2 | CERN-OHL-P-2.0 | Maxlab / maxlab-io (attribution inferred; no holder line in license text) | 7.6 MB | Crowd Supply/Mouser 在售（ESP32-S3 AI 相机） | multilayer 路由；178 器件；79 换层事件；缝合 A0/B14/C65；层角色 MIXED_SIGNAL_POUR/UNUSED_DECLARED/UNUSED_DECLARED/SIG；解析+拓扑 0.6s |
| 6 | Antmicro STM32H7 HDMI Board SODIMM | Apache-2.0 | Antmicro | 2.5 MB | Antmicro 开源硬件模块（制造/在售状态未在许可审计中确认） | multilayer 路由；90 器件；309 换层事件；缝合 A85/B224/C0 |
| 6 | SS Handheld Console (hardware) | CERN-OHL-P-2.0 | badaboombox / SS Handheld Console contributors | 4.9 MB | 审计时未打板/未验证（v0.1，等待实物板） | multilayer 路由；248 器件；221 换层事件；缝合 A0/B125/C96；层角色 SIG/UNUSED_DECLARED/SIG/UNUSED_DECLARED/UNKNOWN/SIG |
| 6 | ThunderScope Rev5.3 | CERN-OHL-P-2.0 | Copyright (c) 2021 EEVengers (root MIT); hardware CERN-OHL-P-2.0 | 105.6 MB | 4 通道示波器，OSHWA CA000017 | multilayer 路由；1022 器件；270 换层事件；缝合 A0/B270/C0；层角色 MIXED_SIGNAL_POUR/SIG/MIXED_POWER_GND/MIXED_SIGNAL_POUR/SIG/MIXED_SIGNAL_POUR；解析+拓扑 26.02s |
| 6 | Open Vision Computer OVC1 | CERN-OHL-P-2.0 | Open Source Robotics Foundation / OSRF | 35.3 MB | OSRF 嵌入式视觉计算机（Jetson TX2 + Cyclone V） | unknown 路由；旧 KiCad 格式 module 未转换（器件 0，segments 6661/vias 835）；396 换层事件；缝合 A45/B351/C0；层角色 SIG/GND/MIXED_SIGNAL_POUR/PWR/PWR/SIG；解析+拓扑 4.63s |
| 6 | Antmicro CM4 Baseboard LVDS Adapter | Apache-2.0 | Copyright (c) 2024-2025 Antmicro | 4.4 MB | Antmicro CM4 载板 LVDS 适配板 | multilayer 路由；155 器件；87 换层事件；缝合 A81/B6/C0；层角色 SIG/GND/MIXED_SIGNAL_POUR/SIG/GND/MIXED_SIGNAL_POUR；解析+拓扑 2.57s |
| 6 | OSUSat EPS v1 | MIT | Copyright (c) 2025 OSUSat | 101.7 MB | 大学 CubeSat 电源系统（v1） | multilayer 路由；413 器件；252 换层事件；缝合 A3/B91/C158；层角色 MIXED_SIGNAL_POUR/GND/MIXED_SIGNAL_POUR/MIXED_SIGNAL_POUR/UNKNOWN/MIXED_SIGNAL_POUR；解析+拓扑 8.65s |
| 6 | DEV-G2-NANO (Theta Machines) | CERN-OHL-P-2.0 | Theta Machines LLC (trademark notice in README; no holder line in license text) | 0.9 MB | i.MX RT1170 开发板（Theta Machines） | multilayer 路由；141 器件；23 换层事件；缝合 A8/B15/C0；层角色 SIG/GND/SIG/GND/PWR/SIG；解析+拓扑 1.99s |
| 6 | PicoROM-28 | MIT | Copyright (c) 2023 Martin Donlon | 8.3 MB | RP2040 ROM 仿真器，Tindie 在售 | multilayer 路由；65 器件；68 换层事件；缝合 A0/B17/C51；层角色 SIG/UNUSED_DECLARED/PWR/SIG/UNUSED_DECLARED/SIG；解析+拓扑 0.48s |
| 6 | upico | Apache-2.0 OR MIT | dotcypress | 2.3 MB | 已制造的 uConsole 扩展卡 | multilayer 路由；72 器件；63 换层事件；缝合 A0/B34/C29；层角色 SIG/UNUSED_DECLARED/MIXED_SIGNAL_POUR/SIG/UNUSED_DECLARED/MIXED_SIGNAL_POUR；解析+拓扑 0.95s |
| 6 | Antmicro Snapdragon 845 (SA800U) Baseboard | Apache-2.0 | Copyright (c) 2022-2023 Antmicro | 136.9 MB | Antmicro 实验性开发载板（SA800U SoM） | multilayer 路由；616 器件；558 换层事件；缝合 A33/B525/C0；层角色 MIXED_SIGNAL_POUR/PWR/SIG/MIXED_SIGNAL_POUR/GND/MIXED_SIGNAL_POUR；解析+拓扑 21.32s |
| 8 | zynqPCB | MIT | Copyright (c) 2021 Julian Loiacono | 51.1 MB | 已打板（有实物照片）；多数接口未测试 | 引擎当前无法解析：KiCad 5 时代文件 + 自定义层名（无 .Cu 命名），KicadPcbError: no copper layers found（解析器缺口，如实标注） |
| 8 | Antmicro Jetson Nano Baseboard | Apache-2.0 | Antmicro | 9.0 MB | 已制造、硬件验证、在售 | multilayer 路由；391 器件；433 换层事件；缝合 A63/B370/C0；层角色 MIXED_SIGNAL_POUR/PWR/SIG/MIXED_SIGNAL_POUR/GND/MIXED_SIGNAL_POUR/GND/MIXED_SIGNAL_POUR |
| 8 | Antmicro Jetson Orin Baseboard | Apache-2.0 | Copyright (c) 2022-2026 Antmicro | 28.0 MB | Antmicro Jetson Orin NX/Nano 载板 | multilayer 路由；681 器件；751 换层事件；缝合 A0/B591/C160；层角色 MIXED_SIGNAL_POUR/MIXED_GND_ROUTING/MIXED_SIGNAL_POUR/SIG/UNKNOWN/SIG/UNUSED_DECLARED/MIXED_SIGNAL_POUR；解析+拓扑 13.14s |
| 8 | Antmicro Kria K26 Devboard | Apache-2.0 | Copyright (c) 2022-2023 Antmicro (README.md); LICENSE is unmodified Apache License Version 2.0 text | 90.7 MB | Antmicro Kria K26 载板（非 HDI 8L，产品级） | multilayer 路由；660 器件；694 换层事件；缝合 A259/B435/C0；层角色 MIXED_SIGNAL_POUR/GND/MIXED_SIGNAL_POUR/GND/MIXED_SIGNAL_POUR/GND/MIXED_SIGNAL_POUR/MIXED_SIGNAL_POUR；解析+拓扑 35.57s |
| 8 | Antmicro COM Express 7 Baseboard | Apache-2.0 | Copyright (c) 2024-2025 Antmicro (README.md); LICENSE is unmodified Apache License Version 2.0 text | 205.3 MB | Antmicro COM Express Type 7 载板（rev 1.1.2，门户在列） | multilayer 路由；815 器件；612 换层事件；缝合 A0/B581/C31；层角色 MIXED_SIGNAL_POUR/SIG/MIXED_SIGNAL_POUR/MIXED_SIGNAL_POUR/UNUSED_DECLARED/MIXED_SIGNAL_POUR/UNKNOWN/MIXED_SIGNAL_POUR；解析+拓扑 32.14s |
| 8 | Antmicro ECP5 DC-SCM | Apache-2.0 | Copyright (c) 2020-2024 Antmicro (README.rst); LICENSE is unmodified Apache License Version 2.0 text | 47.6 MB | 实验性/WIP（README 自述），制造未验证 | multilayer 路由；506 器件；854 换层事件；缝合 A271/B583/C0；层角色 SIG/GND/SIG/PWR/GND/SIG/SPLIT_POWER/SIG；解析+拓扑 24.96s |
| 8 | Kintex-7 PCIe Board (XC7K160T) | Apache-2.0 | piotr-binkowski (repo owner; no copyright line in README or LICENSE appendix - LICENSE is unmodified Apache License Version 2.0 text with template appendix) | 5.3 MB | 已打板（照片 + DC-DC 上电说明） | multilayer 路由；166 器件；63 换层事件；缝合 A0/B23/C40；层角色 SIG/UNUSED_DECLARED/MIXED_POWER_GND/SIG/SIG/MIXED_SIGNAL_POUR/UNUSED_DECLARED/SIG；解析+拓扑 2.12s |
| 8 | CopperPilot Jetson Stereo AI Camera Carrier | CERN-OHL-P-2.0 | Copyright (c) 2026 CopperPilot Contributors (LICENSE header) | 62.9 MB | 未打板/未组装/未上电；AI 辅助设计；HDI 微孔 | multilayer 路由；305 器件；390 换层事件；缝合 A56/B334/C0；层角色 SIG/MIXED_SIGNAL_POUR/SIG/SIG/GND/MIXED_SIGNAL_POUR/GND/SIG；解析+拓扑 8.03s |
| 8 | BMS Cell Monitoring Unit (TI BQ79616-Q1) | CERN-OHL-P-2.0 | Copyright (C) 2021-2026 Gerhard Malberg (NOTICE.md and README Licensing section) | 19.9 MB | 未打板 rev 0.1 原型；高压设计，无热/SI/安全认证 | multilayer 路由；198 器件；129 换层事件；缝合 A0/B18/C111；层角色 SIG/UNUSED_DECLARED/SIG/UNUSED_DECLARED/SIG/SIG/SIG/SIG；解析+拓扑 0.92s |

解压子树要点（详见清单 `include`/`exclude`/`notes`）：

- Glasgow 仅取 revC3 板 + `hardware/symbols` + `hardware/footprints`，
  不取 software/firmware/docs 与渲染/Gerber 输出。商标：保留署名、
  不暗示官方背书，改版不得称 “Glasgow”。
- SS Handheld 仅取 `hardware/`（CERN-OHL-P-2.0）；`rtl/`、`sim/` 为
  GPL-3.0-or-later，绝不解压。
- zynqPCB 仅取 MIT 覆盖的根目录设计文件；无许可的 `lib/`、
  `footprints/` 混合库不解压。
- Jetson Nano Baseboard 不取 `linux-patches/` 与 `img/`；当前 KiCad
  版叠层已实测为 8 铜层（F.Cu + In1..In6.Cu + B.Cu）。

- 2026-12-13 扩展要点：Jetson Orin Baseboard 上游索引称 6L，直读叠层
  实为 8L，按 8L 收录；CM5 Carrier Rev2（最弱）已换出，upico 与
  Antmicro Snapdragon 845 备选晋升补 6L。ULX3S 的
  `footprints/esp8266/`（CC-BY-SA-4.0）绝不解压，且其 MIT 带丝印标志
  保留条件；basic-ecp5 的 `test/`（LGPL）不解压；BMS 的
  `LICENSES/`（含 KiCad 库例外文本）随下载保留。basic-ecp5 /
  GreatFET Azalea / OVC1 为旧 KiCad 格式，引擎解析走线/过孔但
  module 器件未转换（器件 0，如实标注）。大归档注意：
  COM Express 7 约 205MB、Snapdragon 845 约 137MB、ThunderScope 与
  OSUSat EPS 约 102–106MB——下载前弹窗会展示体积。

## 如何下载

CLI（默认不下载；非交互环境必须显式 `--yes`）：

```bash
layout-polish examples list
layout-polish examples status
layout-polish examples fetch glasgow-revc3          # 交互确认后下载
layout-polish examples fetch glasgow-revc3 --yes    # 非交互显式确认
```

Studio：设置面板「示例板」区，逐块点「下载」，弹窗展示许可/署名/
体积，确认后才下载。插件（.eext）本轮未接线。

下载缓存默认 `~/.layout_polish/examples/<slug>/`（可用
`--cache-dir` 或 `LAYOUT_POLISH_CONFIG_DIR` 改位置），内含
`.layoutpolish-example.json` 记录固定提交与归档哈希。已下载且与
清单一致时重复 fetch 不联网；`--force` 强制重下校验。

注意：归档哈希钉的是当前 GitHub codeload 归档字节。若上游将来
改变归档生成方式导致哈希不匹配，fetch 会如实拒绝——届时更新清单
哈希即可，不要绕过校验。
