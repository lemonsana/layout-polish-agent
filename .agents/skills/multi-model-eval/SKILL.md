---
name: multi-model-eval
description: >-
  Use this skill when running, extending, or documenting the multi-vendor LLM
  compatibility benchmark across OpenAI-compatible model providers for LayoutPolish Agent.
---

# 多厂商大模型横向兼容评测流程

用于完成 T6（多厂商大模型横向兼容评测矩阵），确保同一作品版本与同一测试集下的评测结果完全可复现、可核验且不泄露密钥。

## 评测原则（对齐赛事规则）

1. **同一版本、同一测试集**：不同厂商模型必须使用相同 Git Commit 版本、相同 Prompt 与相同 `.eprj3` 测试工程集。
2. **按实测通过厂商去重计数**：每家厂商注明准确的模型名称与版本号，记录运行命令、预期结构化输出、实测输出摘要与是否通过。
3. **零密钥入库**：API Key 仅通过环境变量读取（见 `src/layout_polish/agent/llm_client.py` 中的 `DEFAULT_VENDOR_PRESETS`），绝不写入代码、日志或 Markdown 报告。

## 执行步骤

1. 确认待测任务为结构化 JSON 输出任务（例如：隐藏差分对识别、排针/接口功能丝印生成、自然语言排版策略解析、整改建议摘要）。
2. 为每个评测用例定义确定性校验器（Schema 合法性 + 关键字段命中率），避免主观打分。
3. 批量调用已配置环境变量的厂商端点，将脱敏后的原始结果（去除任何 header/key）保存至评测日志目录，并自动汇总生成 Markdown 横评表格。
4. 在 `README.md` 与 `ACCEPTANCE.md` 中更新已实测通过的厂商名单与复现命令。
