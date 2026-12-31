# 主线对齐与 Windows 回归

日期：2026-12-31。用户授权将开发目录、实际使用目录与 GitHub fork 主线对齐，并清理已完成分支。

## 本次主线增量

- 以 `fork/main@40e416df95e5126c14ed8da40482522ce31d2a0e` 为父提交。
- 保留实际使用目录的 Kaggle H3 限制：只允许文生视频，参考图片、视频、音频在分发前返回 400；补充 3 项 mock 回归测试。
- Windows 无效静态文件名（WinError 123）按不存在处理，返回 404；其他文件系统异常保持原有处理。既有签名媒体路径测试验证授权边界与响应。
- Skill 内容哈希测试改为读取原始字节，避免 Windows 文本模式规范化 CRLF 导致期望错误；产品哈希行为不变。

## 本机验证

- Windows 嵌入式 Python 3.10：313 项，290 通过、23 跳过、0 失败、0 错误。
- Node：87 项全部通过。
- 隔离目录本地启动：首页、两种画布页面及本地画布列表接口 HTTP 200；随后停止本次测试服务。
- Kaggle 回归使用 mock，不涉及服务启动、真实外部 API 或生视频；Kaggle 端到端联调仍未完成。
- 23 项平台/权限相关跳过不能替代 UNC、junction、插件、LAN、真实双标签操作及升级回滚的设备验收。本次不据此宣布稳定发布。

全量 Python 使用显式加入项目根目录的 unittest discovery、UTF-8、Git Bash；便携 Python 的 `_pth` 隔离模式需要显式导入路径。运行产物留在隔离目录 `validation-artifacts/`，不提交。

## 同步与保留策略

- 开发目录 `E:\agent-workspace\Infinite-Canvas` 与实际使用目录 `E:\Infinite-Canvas` 使用 fork 的同一 main 提交；不合并旧 zcode 的整段历史。
- 同步前快照位于开发目录 `.sync-backups/20261231/`：包含原跟踪文件、业务数据、素材、配置、自定义 Skill/工作流、未提交差异及全部 Git refs bundle；复制后逐文件核验 SHA-256。
- 同步后复核原业务文件与配置哈希；本地扩展和用户数据不加入主线。
- 旧 bocaccio worktree 保留为 detached 历史目录，释放 main 名称给正式开发目录；隔离验收目录也保留 detached 提交。
- 清理依据为提交祖先关系、已合并 PR 的精确 head SHA，或与当前实现核对后确认替代；清理前 refs 已存入 bundle。
- 未能确认独有提交是否可丢弃的历史分支暂留，具体清单、最终 SHA 和执行结果记录在 `.sync-backups/20261231/alignment-result.json`。

此前 `DEVELOPMENT_BASELINE_20261231.md` 属于首次只读隔离验收记录，其“两项未通过、尚未同步”的结论已被本次记录更新；保留原始记录便于追溯。
