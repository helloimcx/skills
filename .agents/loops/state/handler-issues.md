# handler 处置台账

## 快照表（2026-12-19，全量 Open Issues）

| # | 标题 | 状态 | 理由 |
|---|------|------|------|
| 79 | [code-loop][P2] 将验证门禁迁移到仓库基准固定配置 | OPEN | 等待后续 Handler 轮 |
| 76 | [❓needs-human] outbox d2acaaeb SENDING 未决：PR #73 的 review 评论（Changes requested）未发布，execution bd8aa937 卡 RUNNING，需人工 reconcile | OPEN | 等待后续 Handler 轮 |
| 75 | [❓needs-human] outbox b865d5ae UNKNOWN 未决：PR #54 的 edit_pr（分支推送+正文更新）未发布，execution 07e89248 卡 RUNNING，需人工 reconcile | OPEN | 等待后续 Handler 轮 |
| 70 | [❓needs-human] [code-loop][Reviewer] review:285 连续两日报告被 INDEPENDENT_REVIEW_REQUIRED 拒发 — 真实 worker 身份与独立审查门禁死锁 | OPEN | 等待后续 Handler 轮 |
| 63 | [❓needs-human] agentdock PR #306 被基线沙箱 public-egress 卡死 — 本机 HTTPS 到 1.1.1.1 超时（非 PR 缺陷） | OPEN | 等待后续 Handler 轮 |
| 62 | [❓needs-human] outbox 3cb00a SENDING 未决：review:32 的 Changes requested 评论未发布，需人工 reconcile | OPEN | 等待后续 Handler 轮 |
| 61 | [❓needs-human] agentdock 采集快照 6.4 天无法完成 → CP sync_error 常驻使 claim 全量 500，项目 loop 零执行 | OPEN | 等待后续 Handler 轮 |
| 60 | [❓needs-human] [code-loop][P2] dashboard 判词解析把 READY_FOR_MERGE 评论误判为 Blocked（子串命中标识符 ButlerBlockedReason）— 假 pr_blocked 告警空耗 Operator 轮次 | OPEN | 等待后续 Handler 轮 |
| 59 | [❓needs-human] [code-loop][Handler] 分片 PR 的 repair 轮同因 BLOCKED 空转 — handler.md §5 强制 Fixes #N 与部分交付用 Refs 冲突（PR #285 停滞 7 天） | OPEN | 等待后续 Handler 轮 |
| 55 | [❓needs-human] Operator 并发槽 limit=3 静默丢弃超额告警（TypeError → item CANCELLED），已丢过 120.4h 的 collect 告警 | OPEN | 等待后续 Handler 轮 |
| 52 | [code-loop][P1] 设计 PR repair 运行进程的生命周期与安全恢复 | OPEN | 等待后续 Handler 轮 |
| 51 | [code-loop] 提升交付效率与成效可观测性：工作总览 | OPEN | 等待后续 Handler 轮 |
| 50 | [code-loop][P2] 区分可执行开发队列与候选想法并展示积压口径 | OPEN | 等待后续 Handler 轮 |
| 49 | [code-loop][P1] 增加任务依赖预检与阻塞条件恢复后的有界重试 | OPEN | 等待后续 Handler 轮 |
| 48 | [code-loop][P1] 修复 PR repair worktree 占用后的安全恢复与重复派发 | OPEN | 等待后续 Handler 轮 |
| 46 | [code-loop][P1] 避免冲突资源任务同时派发并区分领取竞争与失败 | OPEN | 等待后续 Handler 轮 |
| 45 | [code-loop][P1] 增加可影子验证的事件驱动任务调度与有界重试 | OPEN | 等待后续 Handler 轮 |
| 44 | [code-loop][P1] 实现可追溯的成效 Dashboard 和任务链路 | OPEN | 等待后续 Handler 轮 |
| 43 | [code-loop][P1] 建立按项目可追溯的成效统计与产出归因数据接口 | OPEN | 等待后续 Handler 轮 |
| 42 | [code-loop][P1] 为执行与调度建立可追溯的生命周期和结果事件 | OPEN | 等待后续 Handler 轮 |
| 41 | [❓needs-human] loop_stall 默认阈值 7.5h 与每日自动化节奏不匹配 — handler/discover 每日误报并空耗 Operator 轮次 | OPEN | 等待后续 Handler 轮 |
| 39 | [❓needs-human] collect_stale 每 75 分钟周期性复现 — 缺少周期采集调度，Operator 只能反复 collect_refresh | OPEN | 等待后续 Handler 轮 |
| 30 | [❓needs-human] [code-loop][Operator] 报告无法终态化，actions 校验回归导致 Operator 轮永久 RUNNING | OPEN | 等待后续 Handler 轮 |
| 29 | [❓needs-human] [code-loop][Operator] discover 定时循环因 Codex 用量额度超限失败，两个项目 discover 已停滞约 42 小时 | OPEN | 等待后续 Handler 轮 |
| 27 | [vibe-coding][P2] 按项目实际能力约束架构文档同步与 lint:arch 门禁 | OPEN | 等待后续 Handler 轮 |
| 21 | [code-loop][Operator] 增加模型可用性、调用预算与显式备选模型策略 | OPEN | 等待后续 Handler 轮 |
| 20 | [code-loop][Operator] 增加隔离演练模式，验证异常发现、诊断与拟执行动作 | OPEN | 等待后续 Handler 轮 |
| 19 | [code-loop][Operator] 增加同类故障聚合、Issue 复用与历史处置经验查询 | OPEN | 等待后续 Handler 轮 |
| 18 | [code-loop][Operator] 增加事故时间线与回放视图，串联信号、诊断、动作和恢复 | OPEN | 等待后续 Handler 轮 |
| 17 | [code-loop][Operator] 增加“为什么没动”解释器，定位 Issue、PR 与 Worker 阻塞原因 | OPEN | 等待后续 Handler 轮 |
| 16 | [code-loop][Operator] 在 Dashboard 展示启用状态、运行健康和信号跳过原因 | OPEN | 等待后续 Handler 轮 |
| 15 | [code-loop][Operator] 强化报告证据校验，区分确认正常、已修复和证据不足 | OPEN | 等待后续 Handler 轮 |
| 14 | [code-loop][Operator] 为自愈动作增加恢复验证与“观察中”后续复查 | OPEN | 等待后续 Handler 轮 |
| 13 | [code-loop][Operator] 增加统一信号诊断接口，提供新鲜度明确的结构化现场 | OPEN | 等待后续 Handler 轮 |
| 12 | [code-loop][Operator] 修复等待队列事件被取走后未处理，导致自动巡检信号丢失 | OPEN | 等待后续 Handler 轮 |

## 轮次日志

- 2026-10-26 / 处理 Issue #26：更新 Reviewer 与运行时契约并增加回归测试；PR 发布后刷新台账状态。
- 2026-10-28 / 处理 repair:34（PR #34，关联 Issue #26）：补充批准与验证失败报告示例的 CP schema/action 回归覆盖；等待 Handler 修复发布。
- 2026-10-31 / 处理 repair:37（PR #37，关联 Issue #25）：合并最新 main 并解决台账 add/add 冲突，保留每个 Open Issue 的独立行。
- 2026-11-01 / 处理 repair:38（PR #38）：响应 reviewer 对 Clash / Tailscale 文档与修复脚本的变更请求；PR #38 等待发布结果。
- 2026-11-02 / 处理 repair:38（PR #38）：保留 TLS 校验并将固定站点探测改为非判定性示例，显示 HTTP 状态和传输错误。
- 2026-11-04 / 处理 repair:22（PR #22，关联 Issue #12）：合并最新 main 并解决台账 add/add 冲突，按 GitHub Open Issues 刷新快照。
- 2026-12-06 / 处理 repair:22（PR #22，关联 Issue #12）：合并 CP 基线 21498fc，解决 test_cp_merged_ui.py 与台账冲突；按 GitHub 刷新 32 条 Open Issue 快照。
- 2026-12-06 / 处理 repair:53（PR #53，关联 Issue #47）：修正 OpenCode 按调用 ID 保留失败终态，并将 child session ID 限定为 output/metadata 字段；补充回归测试。
- 2026-12-07 / 处理 repair:22（PR #22，关联 Issue #12）：合并 CP 基线 97d9b98，刷新 GitHub 当前 31 条 Open Issue 快照；修复本地/远端台账冲突。
- 2026-12-08 / 处理 repair:69（PR #69）：结构化等待必须先发布关联 Issue 评论，收到发布回执后才挂起任务并释放租约；补充目标与交付顺序回归测试。
- 2026-12-09 / 处理 repair:22（PR #22，关联 Issue #12）：按最新 GitHub Open Issues 评审意见补入 Issue #70 并刷新快照，保留每个 Open Issue 的独立行。
- 2026-12-14 / 处理 repair:22（PR #22，关联 Issue #12）：合并 main 538dffd 并解决 handler 台账冲突；按 GitHub 当前 32 条 Open Issue 刷新快照。
- 2026-12-19 / 处理 repair:22（PR #22，关联 Issue #12）：隔离合并 UI 测试的两处 operator store 并清理连接；按 GitHub 当前 35 条 Open Issue 刷新快照。
