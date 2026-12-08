# Learning Workbench

[![CI](https://github.com/Fun10165/learning-workbench/actions/workflows/ci.yml/badge.svg)](https://github.com/Fun10165/learning-workbench/actions/workflows/ci.yml)

一套把日常「查资料、记上下文、导入 Anki、同步模板」等机械负担交给程序处理的个人学习工作台，配套跨平台方法论与 Skill 仓库 [agile-learning-example](https://github.com/Fun10165/agile-learning-example) 和卡片模板 [anki-open-template](https://github.com/Fun10165/anki-open-template) 使用。

## 设计原则与目录分层

为了把「跨平台核心逻辑」和「强操作系统绑定的桌面胶水」隔离开，仓库按两层组织：

```text
learning-workbench/
├── core/                         # 跨平台层（Python）
│   ├── dual_track.py             # 轻线速答（真流式 + 多轮长连接）+ 重线一手资料预搜集 CLI
│   ├── agy_warm.py               # 预热 `agy --input-format stream-json` 常驻池（消除 6 秒冷启动）
│   ├── staging.py                # SQLite 暂存池、steering 纠偏总线、晋升 git 笔记仓
│   ├── heavy_worker.py           # 后台只搜集高质量一手资料档案（dossier.md），不瞎写低质量草稿
│   ├── mn_bridge.py              # MarginNote Agent Bridge 只读桥接（拉取学习集/颜色/手写笔迹/留白图进暂存池）
│   ├── anki_bridge.py            # 痛点制卡桥接、65 字最小信息 lint、AnkiConnect/Outbox
│   ├── anki_addon/               # Anki Desktop 极薄插件（启动自动导卡、同步模板、dtp:* 传送门）
│   └── tests/                    # pytest 回归测试
├── os/
│   └── macos/                    # 强 macOS 绑定层（换平台只需替换这一层）
│       ├── learn-ctx/            # Go：按需学习租约、Screenpipe 上下文采集、窗口监听、本地 ASR 代理
│       ├── bin/                  # learn-capture / learn-handoff / learn-screenpipe 启动脚本
│       ├── karabiner-rule.template.json   # 全局划词与提问快捷键模板
│       ├── kitty-popup.conf / ghostty-popup.conf
│       └── launchagents/         # macOS 后台服务 plist 模板（零硬编码路径与密钥）
├── scripts/
│   ├── install.py                # 本机一键安装与软链迁移（默认 dry-run）
│   └── check_all.py              # 统一门禁：隐私/密钥检查 + pytest + go vet / go test -race
└── docs/
    └── ideas.md                  # 暂存的后续构想（未实现）
```

## 默认快捷键（macOS / Karabiner）

| 快捷键 | 动作 |
| :--- | :--- |
| **`右 Command + J`** | 唤起 macOS 交互框选截图（`screencapture -i`），松手直接进入轻重双线看图解惑（`Esc` 取消） |
| **`右 Command + K`** | 直接弹窗手输概念或问题（不碰剪贴板） |
| **`右 Command + L`** | 划词自动复制并弹出轻重双线学习卡片 |
| **`右 Command + Shift + L`** | 划词自动复制并静默加入后台重线备料池 |

## 快速开始（macOS）

```bash
# 1. 准备 Python 环境（使用 uv）
cd core && uv sync --frozen && cd ..

# 2. 预览本机安装动作（dry-run，不改任何文件）
python3 scripts/install.py

# 3. 执行安装：编译 learn-ctx、建立 ~/.local/bin 与 Anki 插件软链、更新 Karabiner 路径
#    已存在的配置文件会自动备份为 .bak.<时间戳>
python3 scripts/install.py --apply

# 可选：同时渲染 LaunchAgents plist 到 ~/Library/LaunchAgents/
python3 scripts/install.py --apply --with-launchagents
```

## 验证与门禁

```bash
python3 scripts/check_all.py
```

自动运行：
1. 个人绝对路径（`/Users/...`、`/home/...`）与 API 密钥防泄露检查；
2. `LICENSE`（GNU AGPLv3）完整性校验；
3. `core/` 全部 Python pytest 回归测试；
4. `os/macos/learn-ctx/` 全部 `go vet` 与 `go test -race ./...`。

## 开源协议

本仓库采用 [AGPL-3.0-or-later](./LICENSE) 开源协议。
