# AGENTS.md

> 本文件由 AI 整理维护，不是 GROUND TRUTH；用户需求与设计边界以用户原话为准。

## 仓库分层边界

`learning-workbench` 是与 [agile-learning-example](https://github.com/Fun10165/agile-learning-example) 配套的个人学习自动化工作台（`AGPL-3.0-or-later`）：

- `core/`：**跨平台层（Python）**——双线暂存与索引、后台一手资料预搜集（`dossier.md`，不自动生成低质量 `v0-draft.md`）、Anki Outbox 自动入卡与模板同步插件、卡片字数 lint。禁止在此目录引入 macOS 专用绝对路径或密钥。
- `os/macos/`：**强 macOS 绑定层（Go + zsh + plist/Karabiner 模板）**——`learn-ctx` 按需学习租约、Screenpipe 音频/无障碍上下文采集、窗口监听、DeepSeek ASR 本地代理、全局划词与浮窗入口。所有本机路径通过模板占位符（`{{HOME}}` / `{{USER}}`）由 `scripts/install.py` 渲染。
- `scripts/`：确定性验收门禁（`check_all.py`）与本机一键安装器（`install.py`）。

## 唯一验收门禁

所有代码或配置改动后必须通过同一条确定性门禁（CI 同步运行）：

```bash
python3 scripts/check_all.py
```

该命令自动检查：无 `/Users/` 或 `/home/` 个人路径泄露、无密钥泄露、`AGPL-3.0` 协议完整、`core/` 全部 Python pytest 测试、`os/macos/learn-ctx` 全部 `go vet` 与 `go test -race`。
