# LayoutPolish Agent —— 嘉立创 EDA PCB 中后期智能体检与丝印美化助手

> **参赛话题**：`#嘉立创EDA AI生态热身赛`  
> **参赛赛道**：AI Agent 赛道  
> **技术底座**：原生解析/写回嘉立创 `.eprj3` 工程文件（`.esch2` / `.epcb2`）+ 嘉立创 EDA 专业版内置 CLI（`lceda-pro` v4.1.70+）

---

## 一、项目简介与解决的核心痛点

面向高校电子类学生与初中级硬件工程师在 **PCB 布局布线完成 → 打板前** 的中后期收尾痛点，**LayoutPolish Agent** 提供「**1 大自动美化 + 4 大隐性布局布线体检**」的确定性工程引擎 + AI Agent 闭环：

1. **M1 · PCB 丝印全局无碰撞智能排版 + AI 语义标脚（美化主菜）**：
   - 解决原生「属性位置」大面积压焊盘/压过孔/互叠、「自动裁剪丝印」切残文字的痛点；
   - 自动消除压焊盘、压过孔、丝印互叠与不规范倒字（统一 0°/90°），结合原理图 `.esch2` 与 AI 自动为排针/电源/通信接口生成功能丝印（如 `5V/GND/TX/RX`）并写回 `.epcb2`。
2. **M2 · 直角/锐角走线检测 + 安全 45° 自动倒角修复**：
   - 精准定位 $\le 90^\circ$ 走线拐点（酸蚀陷阱与高频反射风险），在碰撞预检安全区域自动倒 45° 斜角并写回工程。
3. **M3 · 芯片去耦电容布局与“防串接”拓扑体检**：
   - 检出普通 DRC 无法发现的新手误区：去耦电容距 IC 电源脚过远、走线顺序反了（先过芯片再接电容）及多电容错误串联。
4. **M4 · AI 隐藏差分引脚识别 + 差分线等长/并行体检**：
   - 规则 + 大模型双引擎识别 USB / CAN / RS485 / 以太网等差分对（即使网络名随意命名，也能结合芯片引脚定义识别），精确计算物理线长差（Skew）。
5. **M5 · 多地系统（AGND/DGND/PGND）识别 + DCDC 地回流平面体检**：
   - 识别模拟地/数字地/功率地与模拟/数字/功率器件分区，检查多地漏接 0Ω/磁珠单点汇接、信号跨分割沟槽及 DCDC 功率区参考地平面割裂。

此外，工具内置 **`.epro2 → .eprj3` 规范解包器**（严格遵循嘉立创官方 `TYAxisDirection` Y 轴翻转规范），支持在线模式云端导出的 `.epro2` 一键转为标准本地 `.eprj3` 工程目录并自动脱敏。

---

## 二、环境要求与快速安装

- **Python**：3.10+（核心解析、体检引擎与 CLI 桥接**零第三方强制依赖**，仅依赖 Python 标准库即可运行）
- **嘉立创 EDA 专业版桌面客户端**：V4.1.70 及以上（本地实测版本：`V4.1.123`）

```bash
# 1. 克隆仓库
git clone https://github.com/lemonsana/layout-polish-agent.git
cd layout-polish-agent

# 2. （可选）以可编辑模式安装 CLI 命令
pip install -e .

# 或者无需安装，直接通过 PYTHONPATH 运行（Windows PowerShell）
$env:PYTHONPATH = "src"
python -m layout_polish.cli --help
```

---

## 三、快速上手与命令说明

```powershell
# 1. 检测本机嘉立创 EDA 专业版 CLI 连接状态（需先打开客户端）
python -m layout_polish.cli doctor

# 2. 将嘉立创导出的 .epro2 工程解包为标准 .eprj3 目录（默认自动脱敏）
python -m layout_polish.cli unpack path/to/board.epro2 -o samples/my_board --name my_board

# 3. 调用嘉立创官方 lceda-pro format validate 校验 .eprj3 工程完整性
python -m layout_polish.cli validate samples/stm32f405_board

# 4. 对 .eprj3 工程运行 4+1 中后期体检与丝印冲突扫描
python -m layout_polish.cli audit samples/stm32f405_board

# 5. 对 .eprj3 工程执行 M1 丝印重排 / M2 安全 45° 倒角（支持 --dry-run 预演）
python -m layout_polish.cli silkscreen samples/stm32f405_board --dry-run
python -m layout_polish.cli chamfer samples/usb_hub_board --dry-run

# 6. 启动侧边栏本地桥接服务（支持浏览器预览 & 嘉立创 EDA 扩展侧边栏联动）
python -m layout_polish.cli serve --open

# 7. 一次配置开机后台静默自启（免每次手敲终端，以后打开 EDA 即连）
python -m layout_polish.cli install-autostart
# （如需查询状态或移除自启）
python -m layout_polish.cli autostart-status
python -m layout_polish.cli uninstall-autostart

# 8. Windows 桌面无缝并排分栏模式（左：嘉立创 EDA，右：LayoutPolish 侧边栏，100% 不遮挡画布）
python -m layout_polish.cli dock
# （可选：在桌面生成双击无黑框启动脚本，以后双击即可一键并排）
python -m layout_polish.cli install-dock-shortcut

# 9. 一键静默拉起后台服务并打开/激活嘉立创 EDA（加 --dock 可同时并排打开侧边栏）
python -m layout_polish.cli launch samples/stm32f405_board --dock

# 10. 打包嘉立创 EDA 专业版侧边栏扩展（输出 dist/layout-polish-sidebar_v0.1.0.eext）
python -m layout_polish.cli build-extension -o dist
```

### 两种侧边栏形态（按需任选）

- **形态 A · Windows 桌面无缝并排分栏（推荐，类似 Obsidian / IDE 右侧分栏，完全不遮挡画布与图层条）**：
  - 运行 `python -m layout_polish.cli dock`（或运行一次 `python -m layout_polish.cli install-dock-shortcut` 在桌面生成双击无黑框脚本）；
  - 自动利用 Windows 自带的 Edge 无边框应用窗口并补偿 DWM 阴影边，将嘉立创 EDA 排在左侧、LayoutPolish 侧边栏像素级紧贴右侧；最小化或关闭侧边栏时，嘉立创 EDA 自动恢复全屏宽度，恢复侧边栏时自动重新并排。
- **形态 B · 嘉立创 EDA 内置扩展侧边栏（`.eext`）**：

1. 运行 `python -m layout_polish.cli build-extension -o dist` 生成 `.eext` 扩展包；
2. 打开嘉立创 EDA 专业版 → **顶部菜单 → 高级 → 扩展管理器 → 导入扩展**，选择 `dist/layout-polish-sidebar_v0.1.0.eext`；
3. 在扩展管理器 → **已安装 → LayoutPolish Agent 侧边栏 → 配置** 中同时勾选 **「允许外部交互」** 和 **「显示在顶部菜单」**（若需配置 DeepSeek / 通义千问等大模型 API Key，打开侧边栏后点击右上角 `⚙` 齿轮图标直接填写，仅保存在本机 `.env` 不上传 Git）；
4. **免手动敲终端配置（任选其一，只需配置一次）**：
   - **方式 A（推荐 · 一次配置永久静默常驻）**：运行一次 `python -m layout_polish.cli install-autostart`。它会在当前用户的 Windows「启动」目录写入无黑框 `pythonw.exe` 启动项（支持中文路径、无需管理员权限）并立即在后台启动服务。之后每次开机打开嘉立创 EDA 和任意 PCB/原理图工程时，插件会自动检测到后台服务并在右侧展开贴边侧边栏，**无需再手动打开终端输入命令**（如需卸载，运行 `python -m layout_polish.cli uninstall-autostart`）。
   - **方式 B（按需一键联动）**：直接运行 `python -m layout_polish.cli launch [可选工程路径]`，自动静默拉起本地桥接服务并激活嘉立创 EDA。
   > **为什么需要上述本机配置？** 嘉立创 EDA 专业版扩展运行在安全前端沙箱中，官方 API 不提供直接启动本地终端或系统子进程的权限，因此通过一次性的本机无黑框自启来免去每次手动敲命令的步骤。
5. **右侧停靠与快捷操作**：
   - **快捷键**：按 **`Alt + Shift + L`** 随时展开/收起右侧边栏，或从顶部菜单 **「LayoutPolish」** 打开/切换「打开工程时自动唤出」；
   - **右侧无缝贴边**：展开时会自动收起系统右侧面板并紧贴最右竖条（图层/过滤/显示/属性）满高停靠；点击标题栏最小化按钮可折叠停靠在右上角，点击即可原地向下展开；
   - **全中文交互**：内置一键体检、丝印重排、45° 倒角、格式校验与连接诊断，支持中文 `/` 命令（如 `/一键体检`、`/丝印重排`、`/45°倒角`）、自然语言描述、多标签对话、写回前预览确认与「直接写回」开关。
   > **关于停靠形态的平台说明**：嘉立创 EDA 专业版当前公开扩展 API 尚未开放「向顶部工具栏注入自定义图标」「向右侧原生竖条新增自定义标签页」或「原生画布分栏」接口，扩展自定义界面统一承载于 `eda.sys_IFrame`，本扩展已在官方 API 范围内实现贴右满高对齐、自动让位原生右侧面板与右上角折叠交互。

---

## 四、可运行的标准测试案例与预期结果（≥ 3 个真实工程）

仓库 `samples/` 目录内置 **3 个真实脱敏的嘉立创 `.eprj3` 硬件工程**，可一键运行验证：

```powershell
# 一键运行全部自动化测试案例（含正常工程与异常路径边界）
$env:PYTHONPATH = "src"
python -m unittest discover -s tests -v
```

| 测试案例 | 工程目录 | 工程特点 | v0.1 实测输出摘要（可直接复现） |
| :--- | :--- | :--- | :--- |
| **案例 1** | `samples/stm32f405_board` | STM32F405 主控开发板（62 器件 / 979 导线 / 139 过孔） | `format validate` 0 错误；检出丝印压焊盘 8 处、压过孔 22 处、丝印互叠 2 对；直角/锐角 44 处；去耦过远 5 处；`USB_D+/D-` 线长差 `0.01mm`（OK） |
| **案例 2** | `samples/current_0_20ma_board` | 0-20mA 模拟/数字混合板（78 器件 / 710 导线 / 162 过孔） | 检出丝印压焊盘 13 处、压过孔 17 处、互叠 4 对、非标准朝向 11 处；直角/锐角 47 处；完整识别双面 GND 铺铜 |
| **案例 3** | `samples/usb_hub_board` | 多口 USB 集线器检测板（66 器件 / 1014 导线 / 150 过孔） | `format validate` 0 错误；自动识别 **5 组 USB 差分对**，精准检出 `DP1/DM1` 超差 `4.54mm`（WARN）、`DP2/DM2` 超差 `8.76mm`（WARN），其余 3 组 OK；去耦告警 14 处 |
| **案例 4（异常边界）** | 不存在的工程路径 | 异常路径 / 缺失 `.eprj3` 索引校验 | 明确抛出 `FileNotFoundError` 友好提示，不产生脏文件或破坏现有工程 |

---

## 五、目标验收表

完整量化目标验收表见 [ACCEPTANCE.md](./ACCEPTANCE.md)。

---

## 六、项目知识库与工程文档

- 架构设计与技术决策（ADR）：[docs/architecture.md](./docs/architecture.md)
- 当前开发进度与交接追踪：[docs/PROGRESS.md](./docs/PROGRESS.md)
- AI 协作规则与按需工作流技能：[AGENTS.md](./AGENTS.md) 与 `.agents/`

---

## 七、开源协议

本项目基于 [MIT License](./LICENSE) 开源。
