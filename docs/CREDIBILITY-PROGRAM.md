# 可信度计划索引（Credibility Program）

2026-12-13 夜完成的一轮工程可信度工作：先审计、再扩语料实测、再按证据修缺陷，
最后把「能声称什么」制度化。本页是索引；逐条声称见 [CLAIMS.md](./CLAIMS.md)，
模块验证等级见 [VERIFICATION-LEVELS.md](./VERIFICATION-LEVELS.md)，
Finding 数据协议见 [FINDING-COHERENCE.md](./FINDING-COHERENCE.md)。

## 做了什么

1. **工程审计**：M1–M5、多层、原理图、BOM 门禁、约束单、ECO Diff、Studio↔插件逐项定级
   （verified-real / offline-only / insufficient-coverage / interface-only / defective-risk），
   产出 L0–L4 注册表（35 行，每行写明升一级需要什么证据），`scripts/check_docs.py` 守卫边界措辞。
2. **29 板 opt-in 语料**：4L×10 / 6L×10 / 8L×9，全部 permissive 许可、显式下载、
   SHA-256 校验、默认不下载（29/29 `default_download=false`），零第三方设计文件入仓。
   每板 pinned commit、层数由 `.kicad_pcb` 直读、许可文件在归档内核查。
   逐板全管线实测 28/29 成功（zynqpcb 旧格式解析失败已标注），确定性复跑一致；
   headline 钉在 `tests/corpus_pins_v2.json`（opt-in 复跑比对，缺缓存诚实 skip）。
3. **numeric-net 静默降级修复**：KiCad ≤7 `(net <id>)` 编号此前被当网名，
   19/28 板语义检查全盲且无提示。修复后（19 块 numeric 板）M3 0→102、M4 0→152、
   层角色 UNKNOWN 28/110→3/110、NO_GROUND_POUR 误报 19/19→2/19。
   无声明/冲突 id 不猜名，报 PARSER D 类；KiCad 丝印未转换，M1 不适用并报 D 类明示。
4. **UNKNOWN 纪律与闭环缺陷修复**：空板/无可见丝印/无板框从静默零 findings 改为 D 类覆盖提示；
   DNP token 识别对齐；ECO Diff 磁盘路径零条目修复（渲染 applied_actions + provenance 链接）；
   BOM 空文件 vacuous PASS 改 UNMEASURED；M5 域混排 rule 注册（此前落 D/unknown）。
5. **合成证据层**：FP/FN taxonomy 43 例（M1–M5 × 正常/确定错误/边界/合法特殊意图/缺数据/不可判定，
   5 个缺陷以 expectedFailure 钉住）、多层不变量 11 例、ECO/BOM/一致性闭环测试。
   套件 856→951 tests（skipped=19，expected failures=5）。

## 诚实边界（不因本轮工作改变）

- **没有逐 finding 人工标注集，Precision/Recall 不可测**；语料计数是引擎输出，不是准确率。
- 6/8 层无人工角色真值、无 JLCEDA 6/8L 真板；层角色阈值为单一样本族校准。
- BOM 门禁无真实工厂 BOM/CPL 样本（证据为样本派生/合成）；ECO Diff 未真机；
  跨版本语义 diff 为 L0 明确不做；叠层模板自动比对未实现。
- GUI/实机 11 项 pending-live + DRC gate + 插件 D 类可见性未清账前，GUI 链不声称 L4。
- 所有几何/拓扑结论为 2D 代理量，不作电磁兼容、电气安全或信号完整性结论。

下一阶段排序（实机清账 → 真值集 v1 → 缺陷清零与信噪比聚合 → 覆盖扩张 → 推送/CI/演示）
与逐项理由见项目工作记录；注册表每行「升到下一级需要」即验收标准。
