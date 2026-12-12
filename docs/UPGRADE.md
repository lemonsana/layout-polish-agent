# 升级路径

基线：Batch E（2026-12-11）。

## 现状（如实）

- 插件以侧载 `.eext` 形式分发。扩展管理器里的“自动更新”勾选对
  侧载包无效——不要依赖它，也不要在文档中宣称支持自动更新。
- 目前没有商店上架与自动更新通道；升级为手动流程。

## 检查新版

```bash
layout-polish check-update
```

只做版本比对（访问 GitHub Releases），离线时如实报告
`offline_or_unreachable`，不下载、不安装。

## 手动升级

1. 从 GitHub Release 下载新版 `.eext`（或从源码
   `python scripts/build_eext.py` 构建）。
2. 嘉立创 EDA → 高级 → 扩展管理器 → 导入 `.eext`；提示已存在时
   确认替换（双击文件不会安装）。
3. 重启 EDA 后用 `layout-polish doctor` 核对 CLI 兼容矩阵与配置
   来源。
4. Studio/CLI：`pip install --upgrade` 新版 wheel，或替换桌面 exe；
   升级后跑 `python scripts/run_demo.py` 做冒烟。

## 待验证

真实插件升级提示、手动重导入全流程、商店发布可行性均待实机与
平台确认，见 `evidence/real-machine-checklist.md`。
