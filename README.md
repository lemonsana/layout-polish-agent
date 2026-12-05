# LayoutPolish Agent —— 嘉立创 EDA PCB 中后期智能体检与丝印美化助手

> **参赛话题**：`#嘉立创EDA AI生态热身赛`  
> **参赛赛道**：AI Agent 赛道（独立 CLI Agent + Agent Skill + 多厂商大模型兼容）  
> **技术底座**：原生解析/写回嘉立创 `.eprj3` 工程文件（`.esch2` / `.epcb2`）+ 嘉立创 EDA 专业版内置 CLI（`lceda-pro` v4.1.70+）

---

## 一、项目简介与解决的核心痛点

面向高校电子类学生与初中级硬件工程师在 **PCB 布局布线完成 → 打板前** 的中后期收尾痛点，**LayoutPolish Agent** 提供「**1 大自动美化 + 4 大隐性布局布线体检**」的确定性工程引擎 + AI Agent 闭环：

1. **M1 · PCB 丝印全局无碰撞智能排版 + AI 语义标脚（美化主菜）**：
   - 解决原生「属性位置」大面积压焊盘/压过孔/互叠、「自动裁剪丝印」切残文字的痛点；
   - 自动消除压焊盘、压过孔、丝印互叠、出板框与不规范倒字（统一 0°/90°），结合原理图 `.esch2` 与 AI 自动为排针/电源/通信接口生成功能丝印（如 `5V/GND/TX/RX`）并安全写回 `.epcb2`。
2. **M2 · 直角/锐角走线检测 + 安全 45° 自动倒角修复**：
   - 精准定位 $\le 90^\circ$ 走线拐点（酸蚀陷阱与高频反射风险），在碰撞预检安全区域自动倒 45° 斜角并安全写回工程。
3. **M3 · 芯片去耦电容布局与“防串接”拓扑体检**：
   - 检出普通 DRC 无法发现的新手误区：去耦电容距 IC 电源脚过远、走线顺序反了（先过芯片再接电容）、多电容错误串联及电容 GND 过孔偏远。
4. **M4 · AI 隐藏差分引脚识别 + 差分线等长/并行体检**：
   - 规则 + 大模型双引擎识别 USB / CAN / RS485 / 以太网等差分对（即使网络名随意命名，也能结合芯片引脚定义识别），精确计算物理线长差（Skew）。
5. **M5 · 多地系统（AGND/DGND/PGND）识别 + 常见电源模块（DCDC/LDO 等）地回流平面体检**：
   - 识别模拟地/数字地/功率地与模拟/数字/功率器件分区，检查多地漏接 0Ω/磁珠单点汇接、信号跨分割沟槽及 DCDC/LDO 等电源模块下方参考地回流平面割裂。

此外，工具内置 **`.epro2 → .eprj3` 规范解包器**（严格遵循嘉立创官方 `TYAxisDirection` Y 轴翻转规范），支持在线模式云端导出的 `.epro2` 一键转为标准本地 `.eprj3` 工程目录并自动脱敏。

---

## 二、环境要求与快速安装

- **Python**：3.10+（核心解析、体检、写回优化与 CLI 桥接**零第三方强制依赖**，仅依赖 Python 标准库即可运行）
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

### 大模型配置（默认案例模型：Google-Gemini）

在仓库根目录创建本地 `.env`（已被 `.gitignore` 忽略，永不上传 Git）或配置对应环境变量即可：

```dotenv
# 案例默认推荐模型（Google AI Studio 免费 Key，默认使用 gemini-3.5-flash-lite）
GEMINI_API_KEY=your_gemini_api_key
# 可选：自定义模型名或国内兼容 OpenAI 的中转 Base URL
# GEMINI_MODEL=gemini-3.5-flash
# GEMINI_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai

# 同样支持 DeepSeek / 通义千问 / 智谱 / Kimi / 豆包 / MiniMax / OpenAI / 本地 Ollama
# DEEPSEEK_API_KEY=your_deepseek_key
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

# 5. 执行 M1 丝印全局无碰撞重排 / M2 安全 45° 自动倒角（加 --dry-run 仅预演不改盘）
python -m layout_polish.cli silkscreen samples/stm32f405_board --dry-run
python -m layout_polish.cli chamfer samples/usb_hub_board --dry-run

# 6. 验证案例大模型（Google-Gemini）API 连通性
python -m layout_polish.cli test-model --vendor Google-Gemini

# 7. 基于真实体检数据调用 Google-Gemini 生成逐脚中文改板方案（传 --vendor rules 走离线规则）
python -m layout_polish.cli advise samples/stm32f405_board --focus M3 --vendor Google-Gemini
```

---

## 四、可运行的标准测试案例与预期结果（≥ 3 个真实工程）

仓库 `samples/` 目录内置 **3 个真实脱敏的嘉立创 `.eprj3` 硬件工程**，可一键运行全部自动化测试：

```powershell
# 一键运行全部自动化测试案例（含真实工程写回与异常边界）
$env:PYTHONPATH = "src"
python -m unittest discover -s tests -v
```

| 测试案例 | 工程目录 | 工程特点 | 实测能力验证（可直接复现） |
| :--- | :--- | :--- | :--- |
| **案例 1** | `samples/stm32f405_board` | STM32F405 主控开发板（62 器件 / 979 导线 / 139 过孔） | `format validate` 0 错误；M1 丝印冲突 `33 → 0`（100% 归零）；M3 检出先芯片后电容/串联/远地过孔并可由 Gemini 生成逐脚整改方案；`USB_D+/D-` 线长差 `0.01mm`（OK） |
| **案例 2** | `samples/current_0_20ma_board` | 0-20mA 模拟/数字混合板（78 器件 / 710 导线 / 162 过孔） | M1 丝印冲突 `34 → 0`、非标准朝向 `11 → 0`（100% 归零，0 新增校验错误）；M3 精准识别 LDO `U2.5` 电源源头与 `VBUS` 4 电容串联链 |
| **案例 3** | `samples/usb_hub_board` | 多口 USB 集线器检测板（66 器件 / 1014 导线 / 150 过孔） | `format validate` 0 错误；M1 丝印冲突 `28 → 0`；M2 安全倒 45° 角写回通过校验；M4 自动识别 **5 组 USB 差分对**并检出 `DP1/DM1`（`4.54mm`）与 `DP2/DM2`（`8.76mm`）超差 |
| **案例 4（异常边界）** | 不存在的工程路径 / 极限小板 / 锁定图元 | 异常路径、无解空间与断网/无 Key 边界 | 明确报错或优雅跳过，绝不造成新短路或破坏原工程；无 API Key 时确定性引擎与规则建议独立可用 |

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
