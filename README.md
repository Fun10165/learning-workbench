# Learning Workbench

[![CI](https://github.com/Fun10165/learning-workbench/actions/workflows/ci.yml/badge.svg)](https://github.com/Fun10165/learning-workbench/actions/workflows/ci.yml)

一套面向 macOS 的**轻重双线学习工作台**：按一个全局快捷键，立刻弹出浮窗看清概念的本质、动机与设计空间坐标；后台同步拉取一手资料；觉得值得深学时一键切入渐进式对话、跨天热启动，以及按「P0 硬卡点 / P1 半生不熟串联卡」分级同步到 Anki。

> **只要纯 Prompt / Skills，不想装 macOS 快捷键与桌面组件？**  
> 直接前往配套仓库 [Fun10165/agile-learning-example](https://github.com/Fun10165/agile-learning-example) 的「路线 A」，1 分钟软链到 Claude Code / Codex / Antigravity / OMP 即可跨平台使用。

---

## 你会得到什么

1. **零打断轻线速答（`右⌘+L` 划词 / `右⌘+K` 手输 / `右⌘+J` 框选截图）**：秒开 Kitty/Ghostty 浮窗，流式输出约 200 字的「本质 / 动机 / 坐标」与 3 条可一键点选的浅追问；预热池 `agy-warm` 消除约 6 秒 CLI 冷启动，空闲零 token 消耗。
2. **后台并行搜一手资料（H1 本地检索 + H2 后台备料）**：轻线还没关，后台已经把相关论文、文档或本地书库命中整理进 `~/learn/_staging/<slug>/dossier.md`，不写低质量代写草稿。
3. **弹窗内一键切换重线模式（完全遵守 `guided-concept-learning`、`socratic-tutor` 与 `deliberate-practice`）**：
   - `e`：**单次深度讲解**（先摸底前置知识，再按设计空间坐标与单主线例子讲透）
   - `t`：**`v0 → vN` 敏捷迭代**（从零未动机概念的真 `v0` 起步，每版只解一个真矛盾，支持反例共同建构、苏格拉底反谄媚追问与原型期延迟式术语校准，随时 `promote <slug>` 晋升为独立 git 仓库 `~/learn/<slug>-notes`）
   - `x`：**苏格拉底自测**（抽象层锁定 + 遇阻熔断）
   - `d`：**刻意练习**（面向考试、CTF 与前沿决策的双轨禁代工训练，L1/L2/L3 三级最小提示 + `practice-log.md` 复盘回流）
4. **搁置主题跨天热启动**：`dual_track.py resume <主题>` 自动读取 `git log`、`README.md` 热启动骨架与未解缺口清单，几秒接回上次断点。
5. **低负担分级 Anki 制卡**：P0 硬卡点生成原子 `qa` / `fill` 进 `Dual-Track::<主题>`，P1 半生不熟概念打包成 1 张树内挖空 `mindmap` 或因果链 `fill` 进 `Dual-Track::巩固::<主题>`；Anki 打开时经 AnkiConnect 直推，未打开时进本地 outbox，下次启动 Anki 由插件自动秒入库。

---

## macOS 新机 5 分钟上手

### 第 1 步：安装基础依赖

```bash
# 必需：uv（Python 环境）、Kitty 或 Ghostty（浮窗终端）、Karabiner-Elements（全局快捷键）
brew install uv
brew install --cask kitty karabiner-elements
# （可选：如果想用 Ghostty 替代 Kitty，改为 brew install --cask ghostty）
# （可选：仅使用 Screenpipe / 窗口监听工具 learn-ctx 时需要 Go）
# brew install go
```

另外需要安装并登录 **Antigravity CLI（`agy`）**，确保终端里执行 `agy --version` 可正常运行。

### 第 2 步：并排克隆本仓库与 Skills 仓库

建议放在同一父目录下（如 `~/Developer/`），安装脚本会自动发现并软链 Skills：

```bash
mkdir -p ~/Developer && cd ~/Developer
git clone https://github.com/Fun10165/learning-workbench.git

# 只要双线学习（不导 Anki 卡片）：
git clone https://github.com/Fun10165/agile-learning-example.git

# 如果同时要用 Anki 多题型模板（仓库内已附构建好的 front.html/back.html/styles.css，无需 Node.js）：
# git clone --recurse-submodules https://github.com/Fun10165/agile-learning-example.git
```

### 第 3 步：安装 Python 环境并运行一键安装脚本

```bash
cd ~/Developer/learning-workbench

# 1. 安装核心 Python 依赖
(cd core && uv sync --frozen)

# 2. 先 dry-run 预览所有改动（不会修改任何文件）
python3 scripts/install.py

# 3. 正式安装：链接 ~/.local/bin、自动链接 4 个学习 Skill、写入 Karabiner 规则并启动 agy-warm 预热池
#    （所有已有配置文件修改前都会自动生成 .bak.<时间戳> 备份）
python3 scripts/install.py --apply --merge-karabiner --with-launchagents --load
```

> 不想脚本直接改 `karabiner.json` 时，去掉 `--merge-karabiner`：脚本会把规则渲染到 `~/.config/karabiner/assets/complex_modifications/learning-workbench.json`，随后在 **Karabiner-Elements → Complex Modifications → Add your own rule** 里手动勾选 **Learning Workbench Hotkeys** 即可。

### 第 4 步：放行 2 项 macOS 系统权限

1. **Karabiner-Elements**：首次打开时按提示在「系统设置 → 隐私与安全性」授予 **输入监控（Input Monitoring）** 与 **辅助功能（Accessibility）**。
2. **Kitty / Ghostty**：首次按 `右⌘+J` 框选截图时授予 **录屏（Screen Recording）** 权限；如需自动抓取 Chrome / Safari 当前标签页 URL，可一并允许自动化权限。

### 第 5 步：跑 2 秒环境体检

```bash
python3 scripts/doctor.py
```

6 个「核心必需项」全部显示 `[OK]` 后，按 **`右 Command + K`** 弹出输入框即可开始使用。

---

## 自定义模型与个人学习画像

### 切换轻重线模型

默认轻线使用 `gemini-4-hydrogen-low`、重线使用 `gemini-4-neon-high`。如果你使用的账号或配额对应其他模型名，可以通过环境变量或安装参数覆盖：

```bash
# 临时或写入 ~/.zshrc
export DUAL_TRACK_LIGHT_MODEL="你的轻量快速模型"
export DUAL_TRACK_HEAVY_MODEL="你的深度推理模型"

# 同步写进 agy-warm 后台预热池 plist 并重启生效
python3 scripts/install.py --apply --with-launchagents --light-model "$DUAL_TRACK_LIGHT_MODEL" --load
```

### 自定义个人画像（`~/learn/learner-profile.md`）

首次划词或提问时，程序会在 `~/learn/learner-profile.md` 自动生成一份可编辑的个人学习偏好文件（决定讲解语风、记号严密程度与信息密度）。你可以随时按自己的学科背景和习惯改写它，修改后立即生效，不需要改任何代码。

---

## 日常快捷键与常用命令

### 全局快捷键（Karabiner）

| 快捷键 | 动作 |
| :--- | :--- |
| **`右 Command + L`** | 划词自动复制并弹出轻重双线浮窗 |
| **`右 Command + K`** | 直接弹窗手输概念或问题（不碰剪贴板） |
| **`右 Command + J`** | 唤起 macOS 交互框选截图（`screencapture -i`），松手看图解惑（`Esc` 取消） |
| **`右 Command + Shift + L`** | 划词静默加入后台重线备料池（不弹窗打断阅读） |

### 弹窗内交互指令

- `1` / `2` / `3`（或追问后的 `a` / `b`）：继续在轻线沿该方向追问
- `e`：进入重线「单次深度讲解」
- `t`：进入重线「`v0 → vN` 敏捷迭代」
- `x`：进入重线「苏格拉底自测」
- `d`：进入「双轨刻意练习（禁代工）」
- 直接输入任意句子：自由追问并同步记录为重线纠偏提示

### 常用 CLI 命令

```bash
PY=~/Developer/learning-workbench/core/.venv/bin/python
CLI=~/Developer/learning-workbench/core/dual_track.py

$PY $CLI list                          # 查看暂存池与命中频次
$PY $CLI enter <slug> --mode agile     # 从终端直接进某个主题的 v0→vN 敏捷迭代
$PY $CLI practice <主题或目录>         # 进入双轨刻意练习（考试 / CTF 靶题目录 / 前沿决策）
$PY $CLI resume <主题名>               # 跨天热启动已搁置的 ~/learn/<topic>-notes 笔记仓
$PY $CLI promote <slug>                # 将暂存主题晋升为独立 git 仓 ~/learn/<slug>-notes
$PY $CLI cards <slug>                  # 按 P0/P1 分级生成并推送/排队 Anki 复习卡
```

---

## 可选增强集成（按需启用，不装不影响主流程）

1. **Anki Desktop 自动入库与传送门**：
   - 在 Anki 中安装 **AnkiConnect**（插件代码 `2055492159`）；
   - 在 `agile-learning-example` 中执行 `git submodule update --init` 拉取 `anki-open-template`；
   - 运行 `python3 scripts/install.py --apply` 会自动将 `core/anki_addon/` 软链到 `~/Library/Application Support/Anki2/addons21/dual_track_portal`（重启 Anki 后自动生效，支持模板同步、离线 outbox 自动导卡和 `dtp:*` 跳回笔记仓库）。
2. **MarginNote 5 只读桥接**：配好本地 `mn-bridge` 后，可用 `$PY $CLI mn recent` 增量拉取近期高亮卡片与手写页进入学习流水线。
3. **本地书库 / Screenpipe / 窗口监听**：
   - 如使用本地 PDF 检索库，放在 `~/books_md/library.db` 会自动纳入 H1 命中；
   - 如需开启 `learn-watcher`、`deepseek-asr-proxy` 或 `screenpipe` 后台服务，单独加上 `--with-optional-agents`：
     ```bash
     python3 scripts/install.py --apply --with-launchagents --with-optional-agents
     ```

---

## 目录分层

为了把「跨平台核心逻辑」和「强操作系统绑定的桌面胶水」隔离开，仓库按两层组织：

```text
learning-workbench/
├── core/                         # 跨平台层（Python）
│   ├── dual_track.py             # 轻线速答 + 重线入口 + resume 热启动 + P0/P1 制卡 CLI
│   ├── agy_warm.py               # 预热 `agy --input-format stream-json` 常驻池
│   ├── staging.py                # SQLite 暂存池、steering 纠偏总线、晋升 git 仓与热启动快照
│   ├── heavy_worker.py           # 后台 H2 一手资料档案采集（dossier.md）
│   ├── mn_bridge.py              # MarginNote Agent Bridge 只读桥接
│   ├── anki_bridge.py            # P0/P1 分级制卡、最小信息 lint、AnkiConnect/Outbox/.apkg
│   ├── anki_addon/               # Anki Desktop 极薄插件（自动导卡、同步模板、dtp:* 传送门）
│   └── tests/                    # pytest 回归测试
├── os/macos/                     # 强 macOS 绑定层（换平台只需替换这一层）
│   ├── learn-ctx/                # Go：按需学习租约、Screenpipe 上下文、窗口监听、本地 ASR 代理
│   ├── bin/                      # learn-capture / learn-handoff / learn-screenpipe 启动脚本
│   ├── karabiner-rule.template.json
│   ├── kitty-popup.conf / ghostty-popup.conf
│   └── launchagents/             # 后台服务 plist 模板（零硬编码路径与密钥）
└── scripts/
    ├── install.py                # 一键安装、Skills 自动链接、Karabiner 规则与 LaunchAgents
    ├── doctor.py                 # 2 秒新机环境体检（支持 --json）
    └── check_all.py              # 统一门禁：隐私/密钥检查 + LICENSE + pytest + Go vet/race
```

## 验证与门禁

```bash
python3 scripts/check_all.py
```

自动运行：
1. 个人绝对路径与 API 密钥防泄露检查；
2. `LICENSE`（GNU AGPLv3）完整性与脚本可执行位校验；
3. `core/` 全部 Python pytest 回归测试；
4. `os/macos/learn-ctx/` 全部 `go vet` 与 `go test -race ./...`。

## 开源协议

本仓库采用 [AGPL-3.0-or-later](./LICENSE) 开源协议。
