# 隐私说明

基线：Batch E（2026-12-11）。事实源：`src/layout_polish/egress.py`、
`src/layout_polish/audit_log.py`、`src/layout_polish/agent/llm_client.py`。

## 本地数据

- 工程文件默认只在本机解析；确定性体检（rules 模式）零网络。
- 修改审计日志为本地 JSONL（按工程指纹分文件、哈希链、递归脱敏），
  保留 180 天；未对账记录不自动删除。日志不记录 API Key、工程内容
  或完整路径清单。
- `.env` 为明文存储（保存时权限收紧为 0600，POSIX）；默认只从可信
  配置位置加载，当前目录的 `.env` 需显式
  `LAYOUT_POLISH_ALLOW_CWD_ENV=1` 才加载。切勿把 `.env` 提交到 Git。

## 云端出境

- 默认离线 rules；配置了 API Key 不等于同意出境。
- 首次向非本地 endpoint 发送工程派生数据前，展示出境清单（目的、
  目标 origin、厂商/模型、数据类别与字段、计数、脱敏状态、传输
  方式）并要求确认；同意按 endpoint+模型+工程指纹+类别记忆。
- 永不自动切换到云端；确认失败或审计日志不可写时零请求回退。
- 非本地明文 HTTP 默认拒绝；例外需显式
  `LAYOUT_POLISH_ALLOW_INSECURE_HTTP=1`，且清单会标明明文传输并
  记入审计日志。
- onsite datasheet 外联默认零请求，fetch 需显式授权并展示域名清单。

## 脱敏

- `.epro2` 解包默认脱敏（local / sharing 两档）；sharing 档额外剥离
  自由文本、丝印与器件身份。脱敏清单只报计数，不回显原值。
- 评测日志经 `redact_secrets()` 清洗，不含 Key、Token 或认证头。

## 不收集

无遥测、无账号体系、无云端同步。版本检查仅在用户显式运行
`layout-polish check-update` 时访问 GitHub Releases。
