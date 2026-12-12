---
name: nere-conventions
description: 在本仓库（Nere，NoneBot2 + OneBot v11 群管理机器人）里开发、改功能或提交代码时使用：记录 Git 身份、目录布局、入口与加载、数据/配置、依赖等全项目通用约定；只记通用规则，功能细节看对应实现。
---

# Nere 全局约定

只记全项目通用的规则；某个功能的细节不在这里写，直接看对应实现。项目约定只维护在本 SKILL，不再写 `docs/` 下的说明文档。

## Git

- 所有提交使用仓库本地身份 `Bailensn <bailensnn@gmail.com>`，不用全局身份：
  `git config --local user.name "Bailensn"`、`git config --local user.email "bailensnn@gmail.com"`。
- 提交信息用中文，沿用仓库风格（`feat:` / `fix:` / `refactor:` 等）。

## 目录

- `data/`：运行期数据，不进 git。
- `log/`：运行日志，按类型分文件（如 `recall.log`、`mute.log`、`kick.log`、`ban.log`），不进 git。
- `plugin/src/`：各功能实现；通用工具放这一层，供各功能复用。
- `__pycache__/`、`*.py[oc]`、build/dist、`.venv` 等已在 `.gitignore` 忽略。

## 入口与加载

- `bot.py`：`nonebot.init()`、注册 OneBot v11 适配器、加载 `plugin.main`、`nonebot.run()`。
- `plugin/main.py`：主文件，负责加载各功能模块，并实现全局错误上报。
- 功能模块被导入即注册 matcher；新增功能在 `plugin/main.py` 里加一行导入。

## 数据与配置

- 需要跨重启保留的状态用 SQLite，数据库文件放 `data/`。
- 规则 / 配置用 JSON；解析优先 `simdjson`，未安装时退回标准库 `json`。
- 依赖写在 `pyproject.toml`，由 uv 管理，PyPI 源用 USTC 镜像。

## 行为约定

- 管理动作统一走 `plugin/src/ops.py` 的 `ops` 单例：撤回 / 删文件不限流，禁言 / 踢出 / 踢黑按（群, QQ）15 秒冷却；接口失败返回 `False`，不抛异常。
- 群主 / 管理员在所有功能中免检（`plugin/src/guard.py`）。
- 功能默认不发消息，只撤回并写 `log/` 日志。
