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

先合入离线升级/BuildKit 活动环境与冻结请求、在线升级语义、迁移/兼容及本门禁等修复。固定 Core、Console、UI、Operator、Chart 的完整 SHA。静态 bootstrap policy 与可选旧 6.12 sourcebuild policy 必须先通过配置 PR 成为同一 Core commit 中的非敏感 JSON，并记录原始 SHA256；不能在候选完成后追加策略却继续复用旧 Core 候选。任何相关源码或 preparer 改变后，重建受影响的锁、证明与产物；不能手改 preparer hash 或复用修改前的绿色运行。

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

原始完整平台 OCI 归档可用于签名升级包，但 CNB build-environment publisher 不能充当 platform producer。受控入口为 `offline-platform-package.yml`，使用现有 `cmd/offline-package` 及独立公钥 `Inspect` 校验，不生成或登记密钥。先在现有 `cnb-release` environment 配置已有 `offline_signing_key_base64`，并由管理员将 `.github/workflows/offline-platform-package.yml` 加入 `OFFLINE_ACCEPTANCE_SIGNING_WORKFLOWS`。`public_trust_ref_ap` 必须指向独立配置的公钥 JSON 原始字节，SHA256 与管理员配置 `OFFLINE_ACCEPTANCE_PUBLIC_TRUST_SHA256` 相同；`key_id` 必须预先存在于该信任文件。配置缺失、签名失败或外置信任不符均阻断。

```sh
gh workflow run offline-platform-package.yml --repo goodrain/rainbond --ref main \
  -f producer_ref_ap="$PRODUCER_REF_AP" -f offline_set_ref_ap="$OFFLINE_RESULT_REF_AP" \
  -f public_trust_ref_ap="$PUBLIC_TRUST_REF_AP" -f key_id="$EXISTING_KEY_ID" \
  -f platform_range="$REVIEWED_PLATFORM_RANGE" -f architectures=both \
  -f bootstrap_policy_path="$BOOTSTRAP_POLICY_PATH" \
  -f bootstrap_policy_sha256="$BOOTSTRAP_POLICY_SHA256" \
  -f baseline_policy_path="$BASELINE_POLICY_PATH" \
  -f baseline_policy_sha256="$BASELINE_POLICY_SHA256"
```

`bootstrap_policy_path` / `bootstrap_policy_sha256` 是必需输入，路径相对候选 Core 根目录，内容必须与该 commit 的 tracked Git blob 逐字节相同。policy 仅包含 `namespace/release/pvc/image_selection/trust`：明确 `rbd-system/rainbond`、受审 PVC 名称/容量/访问模式及现有存储类策略，显式选择 candidate primary operator/API runner 和原 upgrade-feed 四角色；trust 只指定既有 `rbd-offline-trust` ConfigMap 名。公钥 SHA 从独立管理员变量派生，policy 不能添加信任、未来 UID、原 spec 或进程观测。生成的 `bootstrap-blueprint.json` 同时绑定原 producer、五仓 SHA、CNB/lock、原 Chart 包及 entrypoints typed refs；上传独立 `offline-bootstrap-blueprint-<run>.<attempt>` 小 artifact 后，才输出 `bootstrap_blueprint_ref` 和含实际 producer/job 的 `bootstrap_input_ap`，供验收输入关联使用。

`baseline_policy_path` / `baseline_policy_sha256` 可同时省略；省略时不生成旧版材料，后续旧 6.12 必需验收仍被阻断。提供时必须成对，管理员还须在 `OFFLINE_ACCEPTANCE_BASELINE_SOURCE_WORKFLOWS` 显式批准实际 `.github/workflows/offline-platform-package.yml`。该 tracked policy 锁定官方 Core `b75eabebf676b0a7bd5ed3956ba122e199ea2f3c` 的 BuildKit `v0.12.0` 配置及独立 app-base 的原 immutable/native/config；实际 Dockerfile 来自受审 `fixtures/controlled-612.Dockerfile.in`，按原 app-base 引用替换唯一 FROM token并保留原字节 hash。该 capture 证明本次受控 main job 读取的原 OCI 图，不声称 mutable 旧 tag 的历史 digest 或 SDK 来源；Dockerfile 策略的 SDK 字段明确为 null。

每架构先上传 `official612-sourcebuild-<arch>.tar` 原 OCI 字节到 `official612-sourcebuild-oci-<arch>-<run>.<attempt>`，再用实际 upload ID 生成 `profile.json`，上传到独立 `official612-sourcebuild-profile-<arch>-<run>.<attempt>` 小 artifact，最后 bind 得到 job outputs `baseline_sourcebuild_amd64_ref_ap` / `baseline_sourcebuild_arm64_ref_ap`。profile 内档案引用保持同 artifact，profile 自身与档案严格同 producer/run/attempt/source/job且 artifact ID 不同。消费者必须等该父运行和 job 最终成功；不能用当前 acceptance prep job 自等待或把捕获 complete 当部署成功。将两项原输出分别传给验收 workflow 的 `baseline_sourcebuild_amd64_ref_ap` / `baseline_sourcebuild_arm64_ref_ap`；每个 native job 用显式架构 case 仅选自身 ref，传入固定 runtime 的单值 `--baseline-sourcebuild-ref-ap`。部分提供或无效 wire ref 在工具/base 准备前拒绝；两项都空不产生通过物证，完整 runtime 仍在实际部署前拒绝必需材料缺失。

该入口的 `signed-offline-bundle` job 从原 producer 的 primary digest 选取 API、Console、Chaos、Worker 四角色，保留其原始 OCI 图，不采用 mirror 引用或新标签解析。源码必须与候选 Core SHA 相同；源码变化则重建候选。`architectures=both` 用于普通双架构包；受控错误架构反例可以选择 `amd64` 或 `arm64`，声明范围在签名前固定，禁止修改已签字节。

完成后保留同一 `offline-platform-package-<run>.<attempt>` artifact 中的 `archive.tar`、`source-receipt.json`、`archive-receipt.json`。独立 `offline-platform-input-<run>.<attempt>/platform-input.json` 提供真实上传后取得的 `archive_ref/producer/job_id/source_receipt_ref/archive_receipt_ref`，供资产关联输入消费。receipt 记录当前实际 job，`producer_final_success_verified=false` 表示不能在上传中的 job 自等待；下游必须核对整个父运行和该 job 最终成功。不能把打包/验签通过记成平台部署通过；`platform_deployed` 始终为 false。大归档的小 receipt 以及最外层 trust/result/descriptor 都使用已审的 `artifact_metadata.read`；传入离线 continuation 校验的 reader 使用同一适配，不能在第一跳回到旧 ZIP 内存限制。完整归档仍核原 ZIP 与文件 SHA，不能绕过同 artifact 绑定或提高内存上限。

准备验收输入的原始 typed ref `acceptance_inputs_ref_ap`：关联当前完整包、官方 6.12 冷基线、已签名 A/B 构建环境及内网语言依赖源。缺少这些完整输入时，实际 runtime 验收必须失败，不得将消耗工具帮助、Helm render 或数据库检查改标为业务通过。

```sh
gh workflow run release-613-acceptance.yml --repo goodrain/rainbond --ref main \
  -f version=v6.13.0-release -f producer_ref_ap="$PRODUCER_REF_AP" \
  -f offline_set_ref_ap="$OFFLINE_RESULT_REF_AP" \
  -f acceptance_inputs_ref_ap="$ACCEPTANCE_INPUTS_REF_AP" \
  -f baseline_sourcebuild_amd64_ref_ap="$BASELINE_SOURCEBUILD_AMD64_REF_AP" \
  -f baseline_sourcebuild_arm64_ref_ap="$BASELINE_SOURCEBUILD_ARM64_REF_AP"
```

验收使用原生 hosted AMD64/ARM64 外层控制面与专属内层 systemd 容器。管理员必须配置 `ACCEPTANCE_CONTAINER_BASE_IMAGE` 为已审锁中的完整官方 Ubuntu digest 引用，以及 `ACCEPTANCE_CONTAINER_TOOL_LOCK_SHA256` 为锁原始字节 hash。workflow 将 `ACCEPTANCE_CONTAINER_TOOL_LOCK` 固定到已提交的 `hack/upgrade-validation/fixtures/native-tools-lock.json`；先核对完整 Git 源码与锁的 hash/base/architecture，再用独立匿名 Docker 配置显式缓存该 native base，driver 不会隐式拉取或选默认版本。当前已审锁 SHA 为 `9bdc95abeff1be4ddb6012ce85c11f80a74987225292aa6d03aaecf6212576a3`，base 为 `docker.io/library/ubuntu:24.04@sha256:168a88cc61bdd95c8f871e3903d4e0a525e340c2b28a70dadd6d1503ecc7c391`；更新工具锁必须重新审查配置并重建相关证明。

Node/pnpm 依赖在围栏前按锁安装，忽略 lifecycle scripts 并剥离外层认证。`E2E_READ_TOKEN` 仅供外层准备已锁私有 helper；inner 不接收 GitHub/E2E 凭据。driver 校验完整执行源码字节、Node 和 helper 来源，只将专属 inner 目录读写挂入，其余允许输入只读；不挂整个外层 `RUNNER_TEMP`、认证文件或工具构建区。可选 `negative_inputs_ref_ap` 使用原始已签反例关联引用；省略它不能把缺失反例记为通过。失败仅上传允许的公开 JSON 诊断，不上传材料目录、会话文件或原始日志。

该 workflow 必须执行候选 Core SHA 上已审脚本；实际 jobs 名称为 `acceptance (amd64)`、`acceptance (arm64)`、`release-acceptance`。验收包括断网/冷缓存真实安装、6.12 升级、构建→推送→新 Pod 拉取→HTTP、拒绝分支/恢复，以及活动环境持久化、冻结请求跨切换与重启、自升级后业务一致。数据库专项 `database_only=true/platform_deployed=false` 只作为下级物证。

不可变上传顺序为：run 生成 draft/package/evidence → 上传 evidence → seal 为引用原始证据的 child → 上传 child → bind typed ref → assemble 双架构 aggregate → 上传 aggregate → bind 为 `acceptance_ref_ap`。禁止一个 artifact 自引用尚未取得的 artifact_id。

typed ref 固定 `kind=github_artifact`、`repository`、`run_id`、`attempt`、`artifact_id`、`name`、`file`、`sha256`、`size`，用现有 `offline_wire.encode_ref` 编码。聚合回执 `kind=rainbond-release-acceptance/schema_version=1` 必须绑定候选 producer/file SHA256、五仓来源、CNB manifest/lock、完整 registry_refs 和两架构原始回执。验收 producer、child 与 package sidecar 固定同一 run/attempt。聚合、child 和原始 `evidence/runtime-result.json` 还须带 `entrypoints_sha256`，等于实际消费的候选 `entrypoints.json` 原始字节 hash；唯一原 runtime 还必须包含 `online_negative_cases_passed=true`，以及 `online_negative_required_cases` 精确两项 `counterfactual_target_not_completed`、`rejected_upgrade_preserves_state` 且均为 literal true。child/aggregate 保留原 CHECKS/typed refs 协议，汇总层或其他诊断添 true 不替代原测量；强 PATCHForbidden unit 和 UI502 browser 仍明确非 native。只有诊断 JSON 或手填的汇总 true 不能放行。正式门禁重读 API、原始 ZIP 与文件字节，并等待整个验收父运行真实成功。

## Builder/Run 的日常入口与平台版本固化

日常 CI 负责把已通过原生/扫描/依赖验证的 Builder 和原样配套 Run 发布到 `registry.cn-hangzhou.aliyuncs.com/goodrain/` 对应仓库的 `latest`。平台发布阶段从阿里云读取 `ubuntu-noble-builder:latest` 和 `builder-jammy-full:latest`，每个 Builder 只读取一次 mutable root，随后固定 root/child/config digest。Run 来自该 Builder 的 `io.rainbond.cnb.capabilities` schema 2 `paired_run`，在读取前与原 accepted CNB 对应角色的来源/digest核对，再从阿里云相应 Run 仓库按不可变 digest读取；不会重新选择一个独立变化的 Run latest。

只有新配对清单完整、每架构配置真实、Run 覆盖 Builder 支持架构且全部内容与已验收 CNB 四角色一致时，才保存独立 `cnb-image-selection.json`。PHP Builder 的实际支持范围不能从 Run 的额外架构推断。日常 producer 的 `release/snapshot/build_id`、上游原引用和原 tag 保留在 Labels 中，平台 tag 单独沿用本流程唯一 `TAG` 输入的完整值，如 `v6.13.0-release`。当前旧 schema 1 没有 Run 配套信息，会被新入口拒绝；fixture、旧 v0 或未验证的 latest不能当本次交付。

原 CNB manifest/lock、SDK、native/security/真实验收证据仍保持原字节。选择的 digest 与 accepted manifest 不一致时，必须重新 prepare、扫描和原生验证；平台别名 receipt不能把旧证据改成新候选。既有正式 gate仍要求原 manifest/lock 的平台版本与正式输入相符，本接线不绕过该条件，也不把日常 Labels 改写成平台版本。

首次无写凭据验证把 selection 随 `release-acceptance-<run>.<attempt>` 保存。`release-go` 审批后下载同一次 artifact，仅恢复该 selection，再按其中固定digest重验；此阶段不会重读 Builder latest重新拼对。任何 Git tag/Release冲突、来源main移动或已有平台镜像tag内容不同，均在认证或复制前阻断。四个阿里云目标为 `ubuntu-noble-builder:$TAG`、`ubuntu-noble-run:$TAG`、`builder-jammy-full:$TAG`、`run-jammy-full:$TAG`；同digest可幂等重入，异digest不得覆盖。 镜像仓库没有跨 tag 原子事务：复制失败可能留下本次已写的部分别名，但不会生成成功 receipt、公开 Release 或切换 feed；应保留原 selection 幂等重入，不删除或覆盖未知内容。

镜像写入只使用已有 `DOMESTIC_DOCKER_USERNAME` / `DOMESTIC_DOCKER_PASSWORD`，管理员须使完整凭据对在受保护 `release-go` 环境可用；其它 environment 的私有secret不会自动继承。本修改不创建、读取本地生产凭据或配置任何secret。缺配置继续failclosed，dry run和首次验证不获得registry写凭据。Run先于Builder复制，完整index、child、config、层和Labels身份必须保持；不会为平台tag重建或重标镜像config。完成后 `cnb-image-publication.json` 和原 selection在草稿Release中作为新附件核验，原CNB证据不被覆盖，然后才公开Release；第二次 `release-publish` 审批前后的入口重验仍下载同一 selection，并只读确认全部已发布平台 tag仍与原镜像一致，不重选latest、不重新复制；然后才切换feed。第二次 `release-publish` 审批和feed切换顺序保持。

本次只完成发布端固化。运行时按约定镜像名与平台版本tag消费，API/chaos、CM和ROI/页面的消费逻辑由各自任务处理；本接线不增加运行时Run resolver。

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
