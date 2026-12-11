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

六块宽松许可的 KiCad 板，4/6/8 层各两块。仓库**不**再分发这些设计
文件；清单 `src/layout_polish/examples_manifest.json` 只记录来源、
固定上游提交、归档 SHA-256/体积、许可、署名与解压子树。下载是用户
显式动作：先展示许可/署名/体积并确认，下载后校验 SHA-256，
不匹配或网络失败则删除下载内容、不安装任何文件；解压只取清单
`include` 子树（带 zip-slip 防护），下载内容永不执行。
**第三方板保留各自许可，不受本仓库 MIT 许可覆盖。**

| 层 | 板 | 许可 | 署名 | 下载体积 | 制造状态 | 引擎实测（固定提交） |
| :--- | :--- | :--- | :--- | ---: | :--- | :--- |
| 4 | MiniF405-HD | MIT | Copyright (c) 2026 Yaswanth | 16.0 MB | AI 辅助，未打板 | multilayer；105 器件；184 换层事件；缝合 A120/B64/C0 |
| 4 | Glasgow Interface Explorer revC3 | Apache-2.0 OR 0BSD | GlasgowEmbedded contributors | 51.2 MB | 量产在售 | multilayer；272 器件；287 换层事件；缝合 A0/B257/C30 |
| 6 | Antmicro STM32H7 HDMI SODIMM | Apache-2.0 | Antmicro | 2.5 MB | 开源硬件模块 | multilayer；90 器件；309 换层事件；缝合 A85/B224/C0 |
| 6 | SS Handheld Console（仅 `hardware/`） | CERN-OHL-P-2.0 | badaboombox 等贡献者 | 4.9 MB | 审计时未打板/未验证 | multilayer；248 器件；221 换层事件；缝合 A0/B125/C96 |
| 8 | zynqPCB | MIT | Copyright (c) 2021 Julian Loiacono | 51.1 MB | 已打板，多数接口未测 | **当前无法解析**：KiCad 5 时代文件 + 自定义层名，`KicadPcbError: no copper layers found`（解析器缺口，如实标注） |
| 8 | Antmicro Jetson Nano Baseboard | Apache-2.0 | Antmicro | 9.0 MB | 已制造、验证、在售 | multilayer；391 器件；433 换层事件；缝合 A0/B315/C118 |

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
