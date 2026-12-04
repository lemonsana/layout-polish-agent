---
name: lceda-cli-verify
description: >-
  Use this skill when interacting with the JLCEDA Pro desktop CLI (`lceda-pro`),
  verifying `.eprj3` format validity, opening/closing headless editor sessions,
  or discovering `eda.*` API / design-format documentation at runtime.
---

# JLCEDA Pro CLI 联调与校验流程

本技能封装了在 Windows 环境下安全调用嘉立创 EDA 专业版（V4.1.70+）内置 CLI 的标准步骤与避坑经验。

## 关键避坑规则

1. **PowerShell 输出捕获**：`lceda-pro.exe` 为 GUI 子系统程序，直接 `$x = & lceda-pro ...` 在 PowerShell 5.1 中会拿到空值；必须使用管道 `| Out-String`，或在 Python 中使用 `subprocess.run(..., capture_output=True)`（或直接调用 `layout_polish.bridge.lceda_cli.LcedaCli`）。
2. **JSON 参数传参**：PowerShell 5.1 会吞掉传给原生 EXE 的双引号，涉及 `--args` JSON 对象时一律通过 Python `subprocess.run` 列表传参，不要用 PowerShell 字符串拼接。
3. **路径统一用正斜杠**：传给 `--path` / `--file` 的 Windows 路径转换为 `C:/...` 避免转义问题。
4. **先查文档再调用**：不要凭记忆猜 API 签名，先执行：
   - `lceda-pro doc api --search <keyword> | Out-String`
   - `lceda-pro doc api --class-name <Class> --method-name <Method> | Out-String`
   - `lceda-pro doc format --search <keyword> | Out-String`

## 标准校验步骤

1. **检查客户端连接**：
   ```powershell
   $env:PYTHONPATH = "src"
   python -m layout_polish.cli doctor
   ```
   确认返回 `"connected": true` 与 `"versionMatch": true`。

2. **校验 `.eprj3` 源文件格式（写回后必做）**：
   ```powershell
   $env:PYTHONPATH = "src"
   python -m layout_polish.cli validate samples/<board_name>
   ```
   确认 `format_ok: true` 且无新增 `ERROR`。

3. **无头打开与会话回收（端到端复验）**：
   使用 `LcedaCli.open_project(manifest_path, headless=True)` 打开工程，验证 `ok == True` 后，**务必**调用 `LcedaCli.close_session(session_id, destroy=True)` 关闭临时会话，切勿关闭 `origin == "user"` 的用户图形窗口。
