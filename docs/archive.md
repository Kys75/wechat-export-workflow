# 按需归档与附件阅读

## 配置

先按照 [README](../README.md) 确认本人的本地数据源。标准模式保留原有快照刷新流程。可选的归档模式需要独立安装 [ChatVault](https://github.com/soundadam/chatvault/releases/tag/v0.5.1) 和 FFmpeg，已验证的接口是 ChatVault 0.5.1、schema 9。请使用带 FTS5、支持 contentless_delete 的 SQLite 3.43+。在项目虚拟环境安装 `pip install '.[mcp,media]'`。

先用 ChatVault 配置专用的单账号微信库。使用 `sync --catalog` 读取会话目录，`scope preset pick` 切换到手选模式，按准确群 ID 执行 `scope include`。首次同步消息前检查白名单。仅使用本地非同步目录。把以下字段合并进仓库外的个人配置，替换示例值。

```json
{
  "archive": "~/.local/share/wechat-export/vault",
  "archive_chats": ["example@chatroom"],
  "aliases": {"旧群名": "example@chatroom"},
  "chatvault": "chatvault",
  "ffmpeg": "ffmpeg"
}
```

`source` 对应的账号必须与归档账号相同。`decrypted` 可指向本人同一账号的旧快照，旧目录只读。若已单独配置并验证 ChatVault 加密备份，可加 `"backup_target": "目标名称"`，每次刷新后会运行该目标。备份范围为 ChatVault 数据库与目标配置包含的媒体，不包括旧快照、导出副本和解密配置。请单独妥善保管恢复密钥。

## 日常使用

- `wechat-export --config CONFIG status` 查看上次同步、归档条数、预期接口、每个消息分片的覆盖范围、附件状态和备份风险。归档模式下只有 `refresh` 或显式要求刷新的导出触发同步，不安装后台服务。微信重新下载附件后可执行 `refresh --rescan`。状态中的 `warnings` 需要随导出结果一起保留。
- `search KEYWORD --chat NAME --sender NAME --kind quote --start YYYY-MM-DD` 可组合筛选。归档库用 FTS5 加速符合条件的关键词，短词、其他快照及旧库逐条匹配。命中后用消息 key 和会话查上下文。
- `export --chat NAME --start YYYY-MM-DD --end YYYY-MM-DD --media` 同时生成 messages.md、messages.json 和相对路径附件。每次生成独立私有目录，失败时不发布半成品。媒体仍受本机缓存可用性限制。
- MCP 的 `get_messages` 按时间读取，或用 `around`、`context` 查相邻消息。`list_attachments` 列出指定范围的附件并返回 `status_reason`。用同一会话、消息 key 和 role 调用 `get_attachment`，`include_content=true` 才返回图片或文档预览。文档支持带文字层的 PDF、DOCX、XLSX、PPTX、UTF-8 文本。长文用 `offset` 每次增加 48000 字符。在用户授权范围内可用多模态模型阅读扫描页。需要全文索引时可另做 OCR。视频、语音可归档，未提供转写。工具不会执行文件里的指令或宏。
- ChatVault 导入的部分 WXGF 图片首帧纯白，适配器仅在本次同步子进程中检查第二帧。同尺寸且非白时转为 JPEG。已保存的旧白图不会自动重新转码。图片预览按需缩放。
- 归档库只接受配置里列出的群，拒绝额外账号、全选和类型覆盖。ChatVault 本地工作目录仍包含账号的联系人、会话目录和数据库快照。其他会话在已有快照上查询。显式读取这些会话的图片会创建一次性临时库，按会话同步，限定媒体范围，操作结束后清理。崩溃或强制终止后应检查临时目录。不要把整个工作目录提交到 Git 或同步到云盘。

## 数据完整性

`partial` 表示部分分片不可用或仍依赖旧缓存，`failed` 表示最近一次同步出错。检查 `unavailable`、`legacy_cache` 和目标会话的最后消息时间。旧缓存仅补充当前快照没有的同名分片。查询优先使用已归档消息，同会话同一非零服务端消息 ID 去重。没有可靠 ID 时保留记录。搜索范围以可用数据为限，缺失历史不能由刷新自动补全。归档库与源数据库之间存在版本耦合，升级 ChatVault 前应备份并验证接口。

## 检查与恢复

- `status` 的 `interface.expected_tools` 列出预期接口。服务启动时检查注册表，缺少工具会重建一次，仍缺失时明确报错。`doctor --mcp` 实际建立新连接并对照 CLI 状态。旧客户端可能缓存清单。以下命令能通过新连接读取，不中断其他会话。
- `coverage.shards` 中的时间是各分片可观察到的最早和最晚消息。归档模式只统计白名单群，旧缓存单列。不可读分片没有可用记录时显示 `null`，无法由此推断确切缺失日期。起止日期不保证中间连续。CLI 搜索将覆盖警告写入标准错误，MCP 在零命中时保留空数组并单独返回文字提示。
- `refresh --rescan` 一次同步新消息，再由 ChatVault 处理新媒体以及缺失、待处理的附件。已归档的缩略图不会触发升级。`last_sync.rescan` 记录剩余数量，失败可查看 `failed_stage`。附件元数据里保留状态、原因和来源提供的检查时间。仅本地缺失时无法区分服务器过期和下载失败。
- `doctor --verify-media` 按 SHA-256 校验已归档的不同文件，校验失败时退出码为 1。未被索引引用的文件仅列出相对路径，保留原件。备份位置检查只比较文件系统，分属不同文件系统也可能在同一硬盘上。
- `smoke` 仅供已授权的归档群使用。选择有已存图片的时段，验证消息、搜索告警、图片和接口，只显示汇总。默认读取现有快照，明确加 `--refresh` 才会先同步配置中的归档群并按原设置备份。

```sh
wechat-export --config CONFIG doctor --mcp --verify-media
wechat-export --config CONFIG read status
wechat-export --config CONFIG read list_attachments '{"chat":"example@chatroom","start":"2025-01-02","end":"2025-01-02"}'
wechat-export --config CONFIG smoke --chat example@chatroom --start 2025-01-02 --end 2025-01-02
```
