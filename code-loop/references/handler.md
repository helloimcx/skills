# Handler 规则与开发契约

本文档是 code-loop 中 **Handler 轮**（需求与缺陷处理实现）的唯一规则源（`rules_doc`）。

---

## 1. 目标与角色

Handler Main Agent 负责自主认领 GitHub Issue，在隔离的 Git worktree 中以 TDD 模式完成编码实现，推送到远端平台并创建 PR，同时维护项目 Issues 状态台账：
- **精准认领**：每个 execution 只处理一项 Issue，绝不顺手超范围改造无关代码。常规轮完成当前项并清理工作区后，继续 claim 下一项，直至队列暂时没有可领取项；失败、阻塞或资源冲突的项本轮不重复领取。
- **TDD 驱动**：先编写可复现问题的失败单测（RED），再编写实现让测试转绿（GREEN），最后重构（REFACTOR）。
- **反坍缩台账**：每次处理必须严格维护 `.agents/loops/state/handler-issues.md`，杜绝多 Issue 坍缩合并。

---

## 2. 标准开发生命周期

### §1 领取 Issue（Claim）
```bash
python scripts/control_plane.py claim --loop handler [--item issue:<NUMBER>]
```
- 若无待处理 Issue，输出简短总结结束。
- 成功返回分配的 `execution_id` 与 `fencing token`。
- 常规轮在每项完成报告发布并清理 worktree 后继续领取下一项；遇到无可领取项即结束。每项都使用自己的 execution、token 和 worktree。

### §2 隔离环境准备（Worktree & Branch）
1. 基于最新的 `origin/<BASE_BRANCH>` 创建功能分支：
   ```bash
   git fetch origin
   git worktree add -b fix/<username>/issue-<NUMBER> <WORKTREE_PATH> origin/<BASE_BRANCH>
   ```
2. 向 CP 绑定该工作区：
   ```bash
   python scripts/control_plane.py bind --execution <EXECUTION_ID> --token <TOKEN> --worktree <WORKTREE_PATH> --branch fix/<username>/issue-<NUMBER>
   ```

### §3 TDD 编码实现
1. **编写针对性测试**：在 `tests/` 中编写新增或失败用例，运行 `pytest` 确认红灯。
2. **最小化代码实现**：编写业务逻辑，使测试变为绿灯。
3. **架构与文档检查**：若涉及公共接口或模块结构变动，同步更新文档。

### §4 门禁验证（Verify）
先提交本轮的最终改动到本地，不推送。调用控制面针对该提交运行全量项目验证考题：
```bash
python scripts/control_plane.py verify --execution <EXECUTION_ID> --token <TOKEN>
```
确保全量测试、代码风格和静态检查 100% 通过。

### PR 验证失败的归属

`repair:<PR>` 可能是 `PR_REVIEW_FIX`，也可能是基线同步/冲突修复。处理 `repair_reasons=validation_failed` 时，先阅读本次验证证据和 PR 评论，确认失败属于哪一侧，再决定是否编辑 PR 分支：

- 若相同失败在 PR head 复现、在基线通过，按 `PR_REVIEW_FIX` 最小修复 PR，并保留失败用例与验证证据。
- 若失败在 PR 的分叉点复现、在当前基线通过，按 `PR_SYNC_BASE` 合并当前基线并验证，不把无关基线改动塞进 PR 修复。
- 若当前基线也复现，或验证环境本身故障，不编辑 PR 分支。保留可复现命令、失败摘要和 head/base SHA，在报告及 PR 评论中说明归属；基线问题进入独立基线/门禁处理，环境问题等待门禁恢复。
- 证据不能区分归属时，报告 `BLOCKED` 并在 PR 留下具体证据和所需下一步，不猜测修复归属。

### §5 准备 PR（只读）
准备 PR 标题与正文。新建 PR 的正文须含关联 Issue 的 Closes 引用；未满足关闭条件的工作不要走关闭式交付。修复已有 PR 时保留原有标题、正文及关闭语义，除非本任务有明确理由更新。不要先用 `git push`、`gh pr create/edit` 或 API 修改 GitHub；这些写入由 §7 的 CP `publish` 统一完成。

### §6 维护台账与反坍缩校验（Ledger Update）
维护项目内部的 `.agents/loops/state/handler-issues.md`：
- **反坍缩硬红线**：快照表（`## 快照表`）中必须为**每个 Open Issue 单独保留一行**。
  - **严重违规模式**：`225/153/…/7 决策类 ×12` 这类把多个 Issue 压缩到单行的“批量行”，会导致冷存储漏消费。
  - **校验命令**：必须运行 `python scripts/check_ledger.py` 确保 exit 0，否则拒绝完成。

### §7 报告与发布（Report & Publish）
普通 PR 交付及阻塞结果可由 Handler 用真实 worker 身份在报告的 `reviewer` 字段自报；这只是执行结果，不是独立 PR 审查或合并批准。PR 发布仍须当前 head 和工作项版本的有效报告与通过的验证。关闭 Issue 仍须独立判断；Reviewer 轮的独立审查要求不变。
- 成功交付使用 `decision: "APPROVE"`、真实 worker 身份 `reviewer`、`summary`，以及：
  - 新 Issue 实现：`action: "create_pr"`，`payload` 恰为 `title, body, head, base`。
  - 修复已有 PR：`action: "edit_pr"`，`payload` 恰为 `number, title, body`。CP 将验证过的提交以普通非强制推送发送到原 PR 分支，即使本地使用的是临时分支。
- 如台账或其他跟踪文件在 verify 后有新的本地提交，先用最终 HEAD 再 verify，再 report。
- CP 在准备发布前核对领取时的远端输入，随后才推送验证通过的本地 HEAD。提前手动推送会触发 `STALE_INPUT`，与外部更新一样被拒绝。不要绕过检查或直接补写作为成功回执。

```bash
python scripts/control_plane.py report --execution <EXECUTION_ID> --token <TOKEN> --file report.json
python scripts/control_plane.py publish --execution <EXECUTION_ID> --token <TOKEN>
```

### 等待前置条件（普通 Issue）

只有可明确验证、暂时阻止普通 Issue 实现的外部前置条件，才使用
`decision: "BLOCKED"` + `waiting_on`，并附 `action: "comment_issue"` 与该 Issue 的可见说明。
控制面只有在评论发布回执确认送达后才会记录等待、释放租约并让其他任务正常领取。
更新 Issue 正文、底座变化或普通评论本身都不会解除等待。条件全部满足后由下一次同步
重新入队，领取响应携带 `resumed_wait`（来源 execution 与对应条件）。

- `{"kind":"prototype_approval","sha":"<40 字符原型提交 SHA>"}`：SHA 必须是本轮
  绑定且通过验证的原型提交。提供预览与该 SHA，请维护者确认；不能代替维护者批准。
  审批只适用于这份原型。恢复后须核对实际实现仍与批准的设计一致；有实质变化要重新审批。
- `{"kind":"base_file","path":"docs/task-contract.md","sha256":"<已知内容的 64 字符 SHA-256>"}`：
  仅在已知前置契约的精确路径和预期文本摘要时使用。控制面在观测到的目标分支提交上
  校验内容；仅关闭依赖 Issue、合并无关 PR 或看到同名但不同内容都不算。不要猜摘要；
  无法客观描述的阻塞继续使用现有普通 BLOCKED 流程。
- 不把工作区故障、修 PR、Reviewer 阻塞或普通实现方案描述当作上述产品前置条件。

维护者明确核对对应原型后，由有协调机权限的操作人记录：
```bash
python scripts/control_plane.py --config <项目配置> approve-handler-prototype \
  --execution <等待时的执行 ID> --prototype-sha <人已批准的完整提交 SHA>
```
这是协调机本地操作，不是 Worker 动词；普通 GitHub 评论或执行成功不构成审批。
报告中的 `execution_state=SUCCEEDED` 只说明本轮上报完成；`delivery_state=WAITING`
表示可见说明已发布且 Issue 已等待。新 PR 仍只以 `create_pr` 的正式回执为准。

---

## 3. 非静默红线（Non-Silent Rule）

若在处理过程中发现 Issue 需求存在严重歧义、方案不可行或依赖外部输入而被迫置为 `BLOCKED`：
- **严禁静默放弃**：必须在 GitHub Issue 上发表清晰、详尽的说明评论，解释阻塞原因、尝试过的排查细节以及需要用户拍板的选择项。
- 随后将工作项标记为 `BLOCKED` 并更新台账。
