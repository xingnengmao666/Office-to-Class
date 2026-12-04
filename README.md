<div align="center">

<img src="docs/images/icon.png" width="96" height="96" alt="Office to Class" />

# Office to Class · 办公室通知

**老师在网页发送通知，教室电脑在屏幕上置顶显示。**

<img src="https://img.shields.io/badge/Version-1.0.0-007AFF?style=flat-square" alt="Version 1.0.0" />
<img src="https://img.shields.io/badge/Windows-x64-34C759?style=flat-square" alt="Windows x64" />
<img src="https://img.shields.io/badge/Cloudflare-Workers%20%2B%20D1-F38020?style=flat-square" alt="Cloudflare Workers + D1" />

[下载](#下载与安装) · [部署](docs/DEPLOYMENT.md) · [设备令牌](docs/DEPLOYMENT.md#设备令牌) · [反馈](https://github.com/xingnengmao666/Office-to-Class/issues)

</div>

Cloudflare Worker 托管教师网页和接收 API，D1 保存账号、会话、通知、教室回复及显示回执。Windows 教室端通过 HTTPS 接收消息，适合在教室电脑或复制主屏的投影仪上展示。

## 主要功能

| 功能 | 说明 |
| --- | --- |
| 教师网页 | 独立账号登录，支持自助改密和记住登录。发送最多 500 字的多行通知。 |
| 教师管理 | 超级管理员可以在网页添加教师、修改资料、重置密码和停用账号。 |
| 教室弹窗 | 置顶显示通知，突出老师的显示名。支持长文滚动、Esc 关闭、位置预览和精确坐标。 |
| 通知历史与回复 | 教室端可回看历史通知并回复。老师在网页端查看自己收到的回复和原通知。 |
| 托盘与自启 | 最小化到 Windows 通知区域。可在客户端启用当前账户登录时的计划任务。 |
| 客户端更新 | 单文件版后台下载并校验新版，确认「重启更新」后安装。 |
| 断线恢复 | 恢复连接后按发送顺序补收两小时内未显示的通知，并重试提交显示回执。 |
| 设备认证 | 教室端通过 HTTPS 直连，可配置设备令牌及 Cloudflare Access 服务令牌。 |

## 界面预览

<div align="center">

<img src="docs/images/teacher.png" width="560" alt="教师网页发送通知界面示意" />
<img src="docs/images/classroom.png" width="560" alt="Windows 教室端通知弹窗示意" />

</div>

以上为按当前界面绘制的示意图，使用示例通知。

## 下载与安装

从 [GitHub Releases](https://github.com/xingnengmao666/Office-to-Class/releases/latest) 下载 Windows x64 单文件版，内置 Python 和 Tcl/Tk。

1. 将 `OfficeToClass.exe` 放在教室电脑上可写的目录，双击启动。
2. 打开「连接设置」，填写已部署 Worker 的 HTTPS 根地址和设备令牌。
3. 点击「保存设置」。首次配置界面和主页都可以打开「更新设置」，主页也可随时修改「连接设置」。调整通知位置或启用开机自启时，打开「客户端设置」。

从早期单文件版升级时，退出旧版并在原目录手动替换一次 EXE。支持自动更新的版本会在主页显示「检查更新」。[教室端打包与更新发布](docs/CLIENT_UPDATES.md)

从 Python 源码版升级时，把旧版的 `config.json` 放到 EXE 同目录。换到 EXE 后，可以在客户端重新启用开机自启，更新计划任务的路径。

[下载 EXE](https://github.com/xingnengmao666/Office-to-Class/releases/latest/download/OfficeToClass.exe) · [SHA-256 校验文件](https://github.com/xingnengmao666/Office-to-Class/releases/latest/download/OfficeToClass.exe.sha256)

## 部署与源码

先部署 Cloudflare Worker 和 D1，再创建超级管理员、配置教室端。部署命令、设备令牌、账号管理和验收步骤见 [部署与运维](docs/DEPLOYMENT.md)。

| 目录 | 内容 |
| --- | --- |
| worker/ | Worker API、教师网页、D1 迁移、Wrangler 配置样例和账号工具。 |
| classroom/ | Python/Tkinter 教室端、配置样例、图标和启动脚本。 |
| docs/ | 部署文档与界面预览。 |

网页界面参考 [Apple Design Skill](https://github.com/tzzs/apple-design-skill/blob/main/SKILL.md)。
