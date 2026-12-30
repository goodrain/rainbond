# 发版与正式放行

正式发布分为候选构建、真实验收、公开 Release 和入口切换。准确调用顺序、输入与远端发布交接见 [PUBLISHING.md](PUBLISHING.md)。

1. 在受信任默认分支准备同一个目标版本的 CNB intent，固定已审 ROI/E2E 源码；生成锁、清单及 Core/Console 准备 PR。人工合并后，用现有 continuation scan 派发关联全量 E2E；成功且恢复完成后再次 scan，保存原始 E2E 绑定。
2. `release.yml` 消费该 `continuation_id`。它重新验证 CNB 版本、锁、清单、生成目录与 E2E，按固定来源构建 native16 producer，验证平台安全来源、双架构升级，转换 eStargz，构建并真实安装双架构 `${tag}-k3s`。它只产出候选，不公开 Release 或切换 feed。
3. 用同一 producer 通过既有离线生产入口生成完整包，使用 `offline-platform-package.yml` 产出经独立公钥验签的四角色升级包、tracked policy 派生的静态 blueprint 及可选旧 6.12 Dockerfile OCI profile，再关联实际验收输入。用同一 producer 和原始离线 continuation-result 执行 `release-613-acceptance.yml` 的断网安装、升级、业务构建及环境冻结/切换验收。缺候选、完整资产或执行环境时失败；工具帮助、数据库专项测试及 `platform_deployed=false` 只属于辅助物证。
4. `release-publish.yml` 接受 `tag`、`producer_ref_ap`、`acceptance_ref_ap`。先 `dry_run=true` 检查精确产物并预览；正式调用设 `dry_run=false`，经 **release-go** 审批后重新校验，在草稿中附齐清单、锁与原始回执，再公开 Release 并通知下游固定 SHA 打 tag。
5. 同一发布运行在 **release-publish** 环境等待第二次审批，随后发布固定 Chart、安装脚本和 upgrade feed；`verify` 从公网回读。文档 PR 和可选 ROI 二进制发布保留现有收尾流程。

`RELEASE_STANDALONE` 不再决定正式发布是否构建/安装单机版。两架构安装或升级失败、跳过、缺失回执均不能放行。eStargz 转换仅接受当前候选的原始 producer，单独旧分支或旧运行无法替代。

`release-v6` 可手动构建开发镜像；正式 tag 必须携带经过 CNB/source/security 门禁的 producer context。正式 Release 事件若没有原始 producer 与验收引用，入口切换会拒绝执行。重新发布既有版本也必须使用其原始回执，不接受裸 tag。

## 它替代了哪些手工步骤

| 原清单项 | 现在 |
|---|---|
| x86、arm64 所有镜像打包完成 | prepare 匿名检查 Docker Hub 与阿里云共 15 个镜像的 manifest |
| rainbond-chart 改版本号 | prepare 改 `Chart.yaml` / `values.yaml`，publish 提交后再触发 chart 打 tag |
| 更新 helm 仓库包 | publish 上传到 chart.rainbond.com；已存在的版本跳过，从不覆盖、不删除 |
| 快速安装脚本的版本 | 取 producer 固定 Console SHA 的 `script/install-rainbond.sh`，只替换 `RAINBOND_VERSION` 默认值 |
| versions.json | 即 `upgrade-versions.json`，控制台「版本升级」读取。由本目录的同名文件加上新版本生成 |
| 文档版本号 | 中版本号变化（如 6.9→6.10）时给 rainbond-docs 提 draft PR；补丁版本不改 |

正式放行前必须取得当前 producer 的完整离线包及真实断网验收回执。打包机定时检查公开 Release 的历史机制不能替代发布前验收；候选包必须先通过既有离线生产流程生成。

## 文件

| 文件 | 说明 |
|---|---|
| `upgrade-versions.json` | 线上 upgrade feed 的唯一来源。每次发布后由工作流回写，**不要手工改线上文件** |
| `release.py` | 各步骤的实现，只依赖 Python 标准库，`python3 release.py -h` 查看子命令 |
| `release_test.py` | 单元测试：`python3 -m unittest discover -s hack/release -p '*_test.py'` |

`release.py` 会拒绝不在 `registry.cn-hangzhou.aliyuncs.com/goodrain/` 下的镜像地址，
这是对 upgrade feed 的供应链保护。

### 控制台更新说明

发布时请填写面向用户的更新说明，列出实际变更和必要的升级注意事项。
`release-publish` 将对应正式版本的 Markdown 正文写入 `detail.body`。
GitHub 的发布页地址保留在 `detail.html_url`，控制台读取正文时无需访问 GitHub。
重发已有版本会保留已审核的说明，只有缺失或仅有链接的说明可以补齐。镜像或发布时间不一致时仍会拒绝重发。

生成清单前，正式仓库的 `release-publish` 工作流会翻译已发布说明中的英文条目。中文条目、代码块、版本号和链接保留原样，GitHub Release 原文不变。控制台和内网用户无需访问翻译服务。

- 默认复用 `codex.yml` 的 `CODEX_BASE_URL`、`CODEX_API_KEY` 和 `CODEX_MODEL`，只调用文本生成接口，不启用工具。
- 若配置专用 Actions Secret `RELEASE_MULTICA_TOKEN`，则改用 `https://agent.agent-app.ai` 的智能体。建议使用只允许访问目标工作区的专用账号。只有一个工作区时直接使用，有多个时匹配 Rainbond 工作区。优先选择在线且空闲的翻译智能体。可用仓库变量 `RELEASE_MULTICA_WORKSPACE_ID`、`RELEASE_MULTICA_AGENT_ID` 指定工作区或智能体。
- 发布预览中的 `upgrade-versions.json` 差异展示最终说明。审批前请核对技术名称、变更范围和升级注意事项。未配置、超时、翻译条数或占位符不匹配时发出警告，保留原文，继续原有审批流程。已有说明的版本重发时不再请求翻译。

内网环境可将同一份清单同步到内网，将控制台的 `VERSION_INFO_URL` 指向该清单。
读取更新说明只需要清单，实际升级还需要环境能获取对应镜像。

## 一次性配置

在 goodrain/rainbond 的 **Settings → Environments** 新建 `release-publish`：

- **Required reviewers**：发布审批人。
- **Deployment branches**：只允许 `main`。

Secrets（只放在这个 environment 里）：

| 名称 | 用途 |
|---|---|
| `CHART_REPO_USERNAME` / `CHART_REPO_PASSWORD` | chart.rainbond.com 上传账号 |
| `TOS_ACCESS_KEY` / `TOS_SECRET_KEY` | 只授权写下面两个对象的 TOS 子账号 |
| `RAINBOND_DEPLOY_KEY` / `CHART_DEPLOY_KEY` | 推送 feed 记录和 chart 版本号用的部署密钥，由 `setup-deploy-keys.sh` 生成并写入 |

Variables（非机密，但不写进仓库）：

| 名称 | 说明 |
|---|---|
| `TOS_ENDPOINT` / `TOS_REGION` / `TOS_BUCKET` | get.rainbond.com 所在的桶 |
| `TOS_KEY_INSTALL_SCRIPT` | `https://get.rainbond.com` 对应的对象 key |
| `TOS_KEY_UPGRADE_VERSIONS` | `upgrade-versions.json` 的对象 key（也用于拼线上校验地址） |
| `TOSUTIL_URL` / `TOSUTIL_SHA256` | tosutil 下载地址与校验值，下载后先校验再执行 |

**部署密钥**：rainbond 和 rainbond-chart 的 main 受规则集保护（必须走 PR，chart 还要求签名），
publish 需要往这两个 main 各推一个提交。用仓库管理员身份运行一次：

```bash
bash hack/release/setup-deploy-keys.sh goodrain/rainbond goodrain/rainbond-chart
```

它为两个仓库各生成一个有写权限的部署密钥，私钥直接写入上面的 environment secret，不落盘、不打印。
然后在两个仓库保护 main 的规则集里，把 **Deploy keys** 加入 Bypass list（Always allow）。
两个仓库原本都没有部署密钥，所以只有这两把能绕过。轮换时加 `--replace` 再运行一次。

仓库已有的 `CROSS_REPO_RELEASE_TOKEN`（**仓库级** secret，docs / roi 两个 job 不进 environment，
不会再要求审批）还需要：rainbond-chart（contents、actions 写）、rainbond-docs（contents、pull requests 写）、
roi（actions 写）。它是 fine-grained 令牌时，这几个仓库都要在令牌的 Repository access 里勾上。

publish 开始时会先检查上面这些配置是否齐全（只列名称，不打印值），并在任何写操作之前
确认 `tos://$TOS_BUCKET/$TOS_KEY_*` 的现有内容与对应公开地址返回的内容一致，
不一致就失败，防止 key 配错时覆盖别的文件。

另外新建 **`release-go`** environment（审批 1），同样设置 Required reviewers、只允许 `main`。
仓库级 secret **`E2E_READ_TOKEN`**：能读取 rainbond-e2e-tests Actions 运行结果和 artifact 的只读令牌。

飞书通知（可选，仓库级 secret）：`FEISHU_WEBHOOK` 为飞书群自定义机器人的 webhook，机器人开启了签名校验时再配置
`FEISHU_SECRET`。配置后会在等待审批 1、等待审批 2、发布完成和任何一步失败时发消息；未配置则跳过，
发送失败只会记为警告，不影响发版。

下游仓库（rainbond-console / ui / operator / chart）的 `auto-release-from-rainbond.yml` 需要支持可选输入 `target`，
release 流程会把 gate 固定的 commit 传过去，tag 精确打在测过的 commit 上。**这些下游改动必须先于本仓库合并**，
否则带 `target` 的触发会被下游拒绝。

## 发布目标

以下是历史兼容的仓库级变量。正式发布固定使用 goodrain Core/Console/Chart 来源，要求 Chart 上传开启；fork 演练只适用于独立开发构建，不能进入正式 promotion：

| 名称 | 默认值 |
|---|---|
| `RELEASE_RAINBOND_REPO` | `goodrain/rainbond` |
| `RELEASE_CONSOLE_REPO` | `goodrain/rainbond-console` |
| `RELEASE_CHART_REPO` | `goodrain/rainbond-chart` |
| `RELEASE_DOCS_REPO` | `goodrain/rainbond-docs` |
| `RELEASE_ROI` | 不设即关闭；roi 仓库的发版工作流配置好后设为 `true` |
| `RELEASE_STANDALONE` | 兼容遗留配置；正式候选始终构建并验收单机双架构 |
| `RELEASE_ROI_REPO` | `goodrain/roi` |
| `RELEASE_ROI_PUBLIC_URL` | `https://get.rainbond.com/roi/roi-amd64`（用来判断线上 roi 是否已是本版本） |
| `RELEASE_CHART_REPO_URL` | `https://chart.rainbond.com` |
| `RELEASE_CHART_UPLOAD` | `true`；设为 `false` 时跳过 chart 上传和校验 |
| `RELEASE_INSTALL_SCRIPT_URL` | `https://get.rainbond.com` |
| `RELEASE_UPGRADE_VERSIONS_URL` | `https://get.rainbond.com/upgrade-versions.json` |
| `RELEASE_DOWNSTREAM_REPOS` | console / ui / operator 三个 goodrain 仓库；设为 `[]` 不触发下游 |
| `RELEASE_E2E_REPO` / `RELEASE_E2E_WORKFLOW` | `goodrain/rainbond-e2e-tests` / `prerelease.yml` |
| `RELEASE_E2E_GATE` | `required`；`skip` 只允许在 fork 上使用 |
| `RELEASE_REUSE_IMAGES` | `false`；`true` 时不构建、只校验已发布镜像，只允许在 fork 上使用 |

正式门禁拒绝替换 Core/Console/Chart 发布仓库及关闭 Chart 上传。开发镜像演练使用独立 dev 工作流，不复用正式 promotion。

## 回退与恢复

撤回 feed 或安装脚本只改变后续用户入口，不恢复已经升级的集群、数据库和应用数据。使用已验收旧版本的原始 producer/acceptance 引用重新预览入口变更，执行既有仓库回退及人工审批；固定 Chart 已有版本不覆盖。集群恢复必须按同候选验收物证中的备份/恢复或前滚步骤执行，不能声称仅切回镜像即可降级 schema。

## 紧急发布

正式门禁不提供跳过选项。E2E、签名来源、实际安装/升级或断网验收未完成时保留候选和失败物证，修复后对受影响项重跑；不能用历史绿色或测试回执替代。

升级 feed 只更新 API、Console、Chaos、Worker 四角色；每个区域保留原 MQ。完整新装、原生构建和安全清单仍含新 MQ。升级回执必须记录原 MQ 的 CR/spec、Deployment/template、Pod 和容器进程身份前后完全不变，同镜像重启不能算保留。

首次从旧 6.12 控制台发起时，旧回调语义不会被新代码自动改成 Accepted/pending；旧页面显示完成不作为放行物证。应等待实际目标 Pod/镜像完成 rollout，然后重新加载新控制台核对；新页面再按 pending/status/持久 targets 协议跟踪。该限制不引入两阶段升级架构，也不宣称旧队列获得新冻结语义或 MQ 已升级到候选。
