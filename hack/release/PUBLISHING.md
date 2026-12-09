# 远端版本发布交接

本手册供持有现有发布权限的 RAIN-147 发版助理执行。开发、测试入口与回执格式通过 PR 审查后合入；远端只对最终组合的精确 SHA 调度 CI、E2E、验收和发布。凭据保留在现有 GitHub/远端受控环境，不复制到本地，不在工单或日志中粘贴。

## 兼容变化

- `release.yml` 现在生成候选。旧助理不能在它结束后声称已发布，也不能只打 Core tag。
- `version`、`continuation_id` 是候选必需输入；保留 `mode=production` 与 `notes` 兼容原 continuation dispatcher。笔记来自原始已审 intent，`notes` 不覆盖已锁笔记。
- 两次审批仍保留：`release-publish.yml / release-after-acceptance` 使用 `release-go`，该运行后续 `publish` 使用 `release-publish`。
- 正式 `release-v6` 不接受空 producer context；正式 eStargz 转换只能由同一候选父运行调用。
- `RELEASE_STANDALONE=false` 不能跳过单机双架构。API/Console 实际 Ready、Pod UID、imageID 和原始转换 digest 必须匹配。
- `release-publish` 不能只传裸 tag，也不接受手工创建 Release 的无证据事件。它需要原始 producer 与真实验收引用；已有版本重发也须带原引用。

## 1. 固定组合来源和正式 CNB

先合入离线升级/BuildKit 活动环境与冻结请求、在线升级语义、迁移/兼容及本门禁等修复。固定 Core、Console、UI、Operator、Chart 的完整 SHA。任何相关源码或 preparer 改变后，重建受影响的锁、证明与产物；不能手改 preparer hash 或复用修改前的绿色运行。

在受信默认分支的 CNB 准备流程中，用目标版本与已审 ROI/E2E SHA 建立同一 `release_entry start` intent。prepare 必须启用 `release_intent`，按既有 `restore-lock → pin-lock → 原生构建/扫描 → prepared` 保存原始 lock/manifest 和准备 PR。普通不启用 intent 的手动 prepare 不能提供正式 gate 所需 journal；若入口尚未接回，停止并等待该准备 PR 合入，不在远端修改代码。

人工合并 Core/Console 准备 PR 后，运行 `cnb-release-continuation.yml`。第一次 scan 校验已审来源并派发关联私有全量 E2E；E2E 完成且恢复成功后，再次 scan 保存原始 e2e/binding，并派发 `release.yml` 候选。gate 不从任意旧绿灯补写 journal。

验证目标应为 `v6.13.0-release`，不是裸 `6.13.0`。以下为复查命令，仅消费已准备的真实候选：

```sh
python3 hack/cnb-release/release.py verify --release v6.13.0-release --delivery online --repo . --console ../rainbond-console
```

## 2. 构建并检验候选

由 scan 派发候选，或在 journal 已保存成功 E2E 后显式调用：

```sh
gh workflow run release.yml --repo goodrain/rainbond --ref main \
  -f version=v6.13.0-release -f continuation_id="$INTENT_ID" -f mode=production
```

跟踪实际返回运行，固定 `run_id`、`run_attempt`、`head_sha`。不得只查“最近成功”。运行必须完成且成功；有失败则保存所有原始 artifact 与日志，修复后重跑需要的完整 producer attempt。

下载 `release-candidate-<run_id>.<attempt>/candidate.json`，取得 `producer_ref_ap`。它指向 `release-producer-receipt-<attempt>/release-provenance.json`，覆盖全部 native16 job、四仓源码和嵌套 Chart/SDK 来源、15 个公开镜像引用、CNB manifest/lock 与安全证明。原始 provenance 位于引用的 `offline_inputs.platform.provenance`，不能自造顶层 `file_ref`。

同时保留：`platform-runtime-security-<run>.<attempt>`、`release-upgrade-gate-<run>.<attempt>`、`esgz-<role>-<attempt>`、`standalone-index-<attempt>`、两架构 `standalone-digest-<arch>` 和 `install-smoke-<arch>-<attempt>`。升级必须同一 dispatch 的 AMD64/ARM64；ARM64 PHP 仅允许明确的不支持边界。

此时没有公开 Release 或升级 feed 变化。

## 3. 完整离线资产与真实组合验收

使用候选 producer 执行既有离线生产/continuation 流程，取得原始 `continuation-result.json` 的 原始 immutable typed ref（官方 GitHub artifact，或固定 `buildpack.rainbond.com` HTTPS 引用，均验证 SHA256/size）。`offline_set_ref_ap` 传的是这个原始结果引用，内含固定 `offline_descriptor`；不能只传孤立 set 文档。复用 production ROI folder/test-bundle/SHA256SUMS，不新建另一种外层包。

资产配置必须预先由管理员固定 `OFFLINE_ACCEPTANCE_PUBLIC_TRUST_SHA256`，并在 `OFFLINE_ACCEPTANCE_SIGNING_WORKFLOWS` 中批准实际 top-level signing caller；不从传入资产或当前运行自动自授权。缺配置时阻断，格式与来源证明按资产 PR #2810 的校验入口执行。

准备验收输入的原始 typed ref `acceptance_inputs_ref_ap`：关联当前完整包、官方 6.12 冷基线、已签名 A/B 构建环境及内网语言依赖源。缺少这些完整输入时，实际 runtime 验收必须失败，不得将消耗工具帮助、Helm render 或数据库检查改标为业务通过。

```sh
gh workflow run release-613-acceptance.yml --repo goodrain/rainbond --ref main \
  -f version=v6.13.0-release -f producer_ref_ap="$PRODUCER_REF_AP" \
  -f offline_set_ref_ap="$OFFLINE_RESULT_REF_AP" \
  -f acceptance_inputs_ref_ap="$ACCEPTANCE_INPUTS_REF_AP"
```

该 workflow 必须执行候选 Core SHA 上已审脚本；实际 jobs 名称为 `acceptance (amd64)`、`acceptance (arm64)`、`release-acceptance`。验收包括断网/冷缓存真实安装、6.12 升级、构建→推送→新 Pod 拉取→HTTP、拒绝分支/恢复，以及活动环境持久化、冻结请求跨切换与重启、自升级后业务一致。数据库专项 `database_only=true/platform_deployed=false` 只作为下级物证。

不可变上传顺序为：run 生成 draft/package/evidence → 上传 evidence → seal 为引用原始证据的 child → 上传 child → bind typed ref → assemble 双架构 aggregate → 上传 aggregate → bind 为 `acceptance_ref_ap`。禁止一个 artifact 自引用尚未取得的 artifact_id。

typed ref 固定 `kind=github_artifact`、`repository`、`run_id`、`attempt`、`artifact_id`、`name`、`file`、`sha256`、`size`，用现有 `offline_wire.encode_ref` 编码。聚合回执 `kind=rainbond-release-acceptance/schema_version=1` 必须绑定候选 producer/file SHA256、五仓来源、CNB manifest/lock、完整 registry_refs 和两架构原始回执。验收 producer、child 与 package sidecar 固定同一 run/attempt。聚合、child 和原始 `evidence/runtime-result.json` 还须带 `entrypoints_sha256`，等于实际消费的候选 `entrypoints.json` 原始字节 hash；只有诊断 JSON 或手填的汇总 true 不能放行。正式门禁重读 API、原始 ZIP 与文件字节，并等待整个验收父运行真实成功。

## 4. 预览和两次审批

```sh
gh workflow run release-publish.yml --repo goodrain/rainbond --ref main \
  -f tag=v6.13.0-release -f producer_ref_ap="$PRODUCER_REF_AP" \
  -f acceptance_ref_ap="$ACCEPTANCE_REF_AP" -f dry_run=true
```

核对预览与来源附件。正式调用使用相同三项身份，将 `dry_run=false`；由审批人批准 `release-go`。审批后重新读取所有真实回执、镜像 digest，并检查新 Release 的来源 main 未移动；证据先在草稿附齐、字节校验后才公开。下游按已审 Console/UI/Operator SHA 打 tag。

随后核对该运行 `prepare` 展示的固定 Chart/脚本/feed 差异，批准 `release-publish`。写入公开入口前再次检验同一候选与真实验收。Chart 来源必须仍与批准源一致，不接受审批间 main 漂移。`verify` 重新下载公开脚本/feed，并验证 chart 索引。

最终交付记录须含五仓 SHA、producer/验收/发布 run URL、原始 artifact/file hash、镜像 digest，以及公网入口回读结果。只在上述实际执行完成后宣称“已安装/升级/断网交付通过”。

## 失败与恢复

- 缺产物、错误架构、坏 hash、镜像/SDK 缺失、磁盘不足或无效 mirror 标记应在换平台前阻断。
- `test_only`、fixture、缺失/旧 attempt、平台未部署或旧候选绿灯不能放行。
- 构建完成但验收失败时保留候选；不要创建正式 Release、移动 feed 或覆盖旧证明。
- 公开附件已经存在且字节不同则拒绝覆盖；需要修复时生成新候选/版本并重新验收。
- 撤回 feed/脚本只影响后续入口；现有集群/数据库恢复按真实演练的备份恢复或前滚方案执行，单独记录。

升级 feed 只更新 API、Console、Chaos、Worker 四角色；每个区域保留原 MQ。完整新装、原生构建和安全清单仍含新 MQ。升级回执必须记录原 MQ 的 CR/spec、Deployment/template、Pod 和容器进程身份前后完全不变，同镜像重启不能算保留。

首次从旧 6.12 控制台发起时，旧回调语义不会被新代码自动改成 Accepted/pending；旧页面显示完成不作为放行物证。应等待实际目标 Pod/镜像完成 rollout，然后重新加载新控制台核对；新页面再按 pending/status/持久 targets 协议跟踪。该限制不引入两阶段升级架构，也不宣称旧队列获得新冻结语义或 MQ 已升级到候选。
