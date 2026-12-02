#!/usr/bin/env python3
"""Patch the private rainbond-multica-skills checkout without replacing its rules."""
import argparse
import difflib
from pathlib import Path

SECTION = '''### 构建依赖准备（必须在第 2 步 E2E 之前完成）

正常发布的构建依赖由 `prepare-cnb-release.yml` 自动准备，不由助理手动改代码、推镜像或处理 AK/SK。

1. 检查目标仓库 main 的 `hack/cnb-release/cnb-release.json`：必须对应 `$TAG`，包含 amd64/arm64
   smoke 通过记录、固定镜像摘要、语言版本目录和三个离线包。不存在或版本不同，执行：

   ```sh
   gh workflow run prepare-cnb-release.yml -R "$REPO" --ref main -f version="$TAG" -f refresh=false
   ```

   找到本次运行并按已有规则持续跟踪，不重复触发已有运行。工作流会检查稳定上游版本，固定源码和依赖，
   重打 pnpm/Node.js/Builder，上传校验后的不可变 TOS 资源与离线包，生成平台语言目录和 Console 默认镜像的 PR。
2. 把平台、Console 两个 PR 链接和工作流版本变化表带回当前任务，明确新增/移除的语言版本、默认值变化、
   安全扫描或不兼容项。等待维护者审阅合并；助理不代为批准或合并，不绕过正常代码审查。
3. 两个 PR 都合并后才进入第 2 步，重新核对 E2E 覆盖的 main 提交。不得使用准备前的 E2E 结果。
   本段不改变“只有人明确回复跑 E2E才允许触发”的既有规则，也不改变两道发布审批。
4. 重试复用已经固定的 lock。只有人明确要求重新检查依赖时才传 `refresh=true`。
   工作流失败、当前默认语言被上游移除、需要改变主版本或写操作失败时按已有规则汇报，不自动换主版本。
5. 完成报告核对平台 release 有 `cnb-release.json` 和 `.sha256` 附件，离线分发使用相同清单里的不可变 URL。
   平台升级只影响后续构建；现有应用须重新构建并部署才会收到运行时漏洞修复。
   npm/Maven/pip/Go/NuGet 业务依赖仍需相应内网源，不能宣称任意业务完全离线可构建。

'''


LEGACY_OFFLINE_SENTENCE = '离线包由打包机自动处理，最多 30 分钟后开始，打完会发群通知，不用等它，也不要把它列为人工事项。'
OFFLINE_SENTENCE = '离线包由 ROI 仓库的 `release-from-rainbond.yml` 在 GitHub Actions 中自动编排，分别调用 `roi-package.yaml` 构建 amd64、arm64 离线包。持续跟踪该 ROI 工作流和两个架构的打包、上传及回读校验，全部完成后再报告离线交付成功，并附工作流运行链接、各架构下载地址和校验结果；任一架构失败或尚未完成时如实汇报，不将离线包标记为已完成，也不重复触发已有运行。'


def updated(source):
    # Apply this exact legacy correction even when preparation was installed.
    # Other release rules and unrelated wording are preserved.
    source = source.replace(LEGACY_OFFLINE_SENTENCE, OFFLINE_SENTENCE)
    if SECTION in source:
        return source
    lines = source.splitlines(keepends=True)
    allow = [i for i, line in enumerate(lines) if '只用这些工作流' in line and 'release.yml' in line]
    if len(allow) != 1:
        raise ValueError('release workflow allow-list changed; review the current Skill before patching')
    lines[allow[0]] = lines[allow[0]].rstrip('\n') + ' 新增允许 `prepare-cnb-release.yml`，仅用于下述 E2E 前的依赖准备。\n'
    starts = [i for i, line in enumerate(lines) if line.startswith('### 第 2 步')]
    if len(starts) != 1:
        raise ValueError('E2E stage heading changed; review the current Skill before patching')
    lines.insert(starts[0], SECTION)
    return ''.join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', required=True, type=Path, help='private rainbond-multica-skills checkout')
    parser.add_argument('--write', action='store_true', help='apply locally; default prints a reviewable diff')
    args = parser.parse_args()
    path = args.root / 'skills/rainbond-release/SKILL.md'
    before = path.read_text()
    after = updated(before)
    if args.write:
        path.write_text(after)
    else:
        print(''.join(difflib.unified_diff(before.splitlines(True), after.splitlines(True),
            fromfile='a/skills/rainbond-release/SKILL.md', tofile='b/skills/rainbond-release/SKILL.md')), end='')


if __name__ == '__main__':
    main()
