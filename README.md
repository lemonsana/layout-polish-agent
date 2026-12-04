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
```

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

## 五、目标验收表与开发路线

完整量化目标验收表见 [ACCEPTANCE.md](./ACCEPTANCE.md)。

- [x] **v0.1（2026-12-04）**：打通嘉立创 EDA V4.1.123 `lceda-pro` CLI 桥接、`.epro2 → .eprj3` 规范解包器、原生 `.eprj3` 解析器、4+1 基础扫描引擎与 3 块真实板子自动化测试。
- [ ] **v0.2（期末阶段）**：完善 M2 安全 45° 自动倒角写回 + `lceda-pro format validate` 闭环；完善 M3 基于图论 BFS 的去耦“防串接/顺序反”拓扑检测。
- [ ] **v0.3（寒假阶段）**：完成 M1 丝印全局无碰撞求解器（模拟退火/局部搜索写回 `.epcb2`）+ AI 原理图语义接口标脚；完成 M5 多地跨分割与 DCDC 功率区 2D 几何检测及 SVG/HTML 对比报告。
- [ ] **v1.0（终评提交）**：完成 8~12 家大模型厂商同一测试集横向兼容评测报告与完整功能演示视频。

---

## 六、开源协议

本项目基于 [MIT License](./LICENSE) 开源。
