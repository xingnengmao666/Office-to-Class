# Windows 教室端自动更新

教室端启动后 5 秒检查更新，之后每 6 小时检查一次。主页也可以手动「检查更新」。新版校验并下载后显示「重启更新」，最小化时通过 Windows 托盘提示。用户确认后，客户端等当前通知、回复草稿和回复请求处理完毕再退出。替换发生在原 EXE 路径，旁边的 `config.json`、本地状态和原计划任务继续使用。新版完成窗口初始化并进入事件循环后确认启动，启动失败时尝试恢复并启动旧版。

已分发的旧版需要手动替换一次。第一份支持自动更新的安装包是 `1.1.0 (build 1)`。把程序放在当前账户可写的目录，并沿用原有的文件名和路径。

## 修改服务地址

- 「连接设置」中的「通知服务 URL」支持 HTTP(S)、自定义端口和部署路径。可填服务根地址或完整的标准取件地址，例如 `https://example.com/class/api/receiver/next`。可先保存地址，填写设备令牌后才会连接。已配置后可从主页重新进入修改。
- 「更新设置」可从首次配置界面和主页直接进入。填入返回签名清单的完整 HTTP(S) URL，点击「保存更新源」立即检查。更新源单独保存在 EXE 旁的 `update-source.json`，与通知服务的 `config.json` 独立。点击「填入默认地址」后保存即可恢复 `qlzx.lol`。
- Windows 单文件版自带 aria2。文件服务支持 Range 时最多使用 8 路连接，否则使用单连接。两种方式都校验签名清单中的字节数和 SHA-256。

## 打包教室端

在项目根目录用 PowerShell 执行。打包机使用 Windows x64 Python。

```powershell
$buildDir = Join-Path $env:TEMP 'office-to-class-package'
python -m venv $buildDir
$buildPython = Join-Path $buildDir 'Scripts/python.exe'
& $buildPython -m pip install -r classroom/requirements-build.txt
if ($LASTEXITCODE -ne 0) { throw 'Unable to install build dependencies.' }
$ariaDir = Join-Path $buildDir 'aria2'
& $buildPython tools/prepare_aria2.py $ariaDir
if ($LASTEXITCODE -ne 0) { throw 'Unable to prepare aria2.' }
$ariaExe = Join-Path $ariaDir 'aria2c.exe'
$ariaLicenses = Join-Path $ariaDir 'licenses'
$icon = (Resolve-Path classroom/receiver.ico).Path
& $buildPython -m PyInstaller --noconfirm --clean --onefile --windowed --name OfficeToClass `
    --icon $icon --add-data "${icon}:." --add-binary "${ariaExe}:aria2" `
    --add-data "${ariaLicenses}:aria2/licenses" --specpath $buildDir `
    --workpath (Join-Path $buildDir 'work') --distpath dist/auto-update classroom/receiver.pyw
if ($LASTEXITCODE -ne 0) { throw 'Unable to package the client.' }
```

打包使用 aria2 `1.37.0` 的 Windows x64 官方构建，脚本会核验归档的 SHA-256。许可和对应源码地址随 EXE 打包。 [aria2 发布和源码](https://github.com/aria2/aria2/releases/tag/release-1.37.0)

## 给 normal-welcomed-page 的交接

在 `normal-pages` 的 `old-news-api.js` 增加公开的 `GET /updates/office-to-class/windows-x64/latest.json`。Worker 通过现有 `FILES_KV` 读取 `updates:office-to-class:windows-x64:latest` 的原始文本。有值时以 `200` 返回，响应头为 `Content-Type: application/json; charset=utf-8` 和 `Cache-Control: no-store`。缺值时返回 `404` 并设置 `Cache-Control: no-store`。安装包继续通过现有 `/api/drive/file/<uuid>` 公开下载。

清单外层是 `{"payload":"…","signature":"…"}`。`payload` 是 UTF-8 JSON 的 Base64，字段为 `version`、`build`、`fileId`、`size`、`sha256` 和 `notes`。`signature` 是 Ed25519 签名的 Base64。签名覆盖固定字节前缀 `OfficeToClass/windows-x64/manifest/v1`、一个 `NUL` 字节和原始 payload。Worker 直接返回 `latest.json` 原文。教室端只接受比自身 `BUILD` 大的签名清单。默认从清单同源的 `/api/drive/file/<uuid>` 下载。自建源也可在签名清单中用 `downloadUrl` 指定包地址，通过 `tools/sign_update.py --download-url <地址>` 生成。更新请求使用独立的请求头。

## 发布新版

1. 更新 `classroom/updater.py` 中的 `VERSION` 和 `BUILD`，每次发布递增 `BUILD`。从该源码打包并核对 EXE，发版过程中使用同一份产物。
2. 登录 `qlzx.lol/drive`，以管理员身份上传 EXE 为永久文件。记录下载地址中的新 UUID。
3. 生成 `latest.json`。脚本会从公开下载地址读取 EXE 并比对本地文件的大小和 SHA-256，再写出已签名的清单。

   ```powershell
   & $buildPython tools/sign_update.py dist/auto-update/OfficeToClass.exe '<网盘 UUID>' `
       dist/auto-update/latest.json --notes-file '<UTF-8 更新说明文件>'
   ```

4. 在 `normal-pages` 目录写入线上 KV。替换 `--path` 的值为上一步生成的文件路径。

   ```powershell
   npx wrangler kv key put 'updates:office-to-class:windows-x64:latest' `
       --binding FILES_KV --remote --config wrangler.old-news.toml `
       --path 'D:/PythonProject/Office_to_class/dist/auto-update/latest.json'
   ```

首次发布可用一台教室电脑安装 `build 1` 验证。上线 `build 2` 或更高版本后，确认弹窗关闭、回复处理完毕才会重启，重启后继续收通知和回复。确认正式域名能返回清单及完整 EXE，再分发给其他教室。

发版私钥默认位于 `%LOCALAPPDATA%\OfficeToClassPublisher\office-to-class-ed25519.key`。迁移到发版机时，安全复制并备份该文件；脚本也接受 `--key` 指定位置。仓库、网盘与 Worker KV 只存公开材料。
