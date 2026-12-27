---
name: nere-conventions
description: 在本仓库（Nere，NoneBot2 + OneBot v11 群管理机器人）开发、改功能或提交代码时使用：主人检测豁免、Git 身份、目录、入口、数据/配置、依赖，以及注释与代码精简要求。
---

# Nere 全局约定

只记全项目通用规则；功能细节看实现，不另写文档。

## 豁免

- 主人（`MASTERS`）免除任何检测，且必须先于检测逻辑返回；检测入口先判主人，新增检测入口同样先判主人。

## Git

- 提交用仓库本地身份 `Bailensn <bailensnn@gmail.com>`，不用全局身份。
- 功能实现完自行 commit，不要 push。

## 目录

- `data/`：运行期数据，不进 git。
- `log/`：运行日志，按类型分文件，不进 git。
- `__pycache__/`、`*.py[oc]`、build/dist、`.venv` 已在 `.gitignore` 忽略。

## 环境

- 运行环境：LuckyLillia（LLBot）作 OneBot v11 协议端，NoneBot2 作框架。
- 不要下载文件（依赖、安装包、源码包等）；只用仓库现有代码和本机已有环境排查。

## 入口与加载

- `bot.py`：`nonebot.init()`、注册 OneBot v11 适配器、加载 `plugin.main`、`nonebot.run()`。
- `plugin/main.py`：加载各功能模块。
- `plugin/src/`：各功能实现；通用模块按用途分 `Common/`、`Log/`、`Manage/`、`Records/`、`Tools/`。

## 数据与配置

- 跨重启状态用 SQLite，库文件放 `data/`。
- 规则 / 配置用 JSON；解析优先 `simdjson`，未安装退回 `json`。
- 依赖写在 `pyproject.toml`，uv 管理，PyPI 用 USTC 镜像。

## 代码

- 注释 / 文档随代码同步，不留过时内容。
- 必要时用 `"""docstring"""`，必须精简。
- 代码保持简短。
- 没提的不写：不加功能、不加文档、不加注释。
