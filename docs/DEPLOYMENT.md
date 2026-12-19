# 部署与运维

[返回项目主页](../README.md)

老师在浏览器登录并提交文字通知或文件。Windows 教室端通过 HTTPS 接收，通知默认从主屏右上角弹出并置顶显示。关闭当前通知后，接收端会继续显示下一条。

## 项目文件

| 路径 | 用途 |
| --- | --- |
| worker | 教师网页、Cloudflare Worker、D1 迁移和账号管理工具 |
| classroom | Windows Python 接收端、双击启动脚本和配置样例 |
| GitHub Releases | Windows x64 单文件教室端 |

## 部署到 Cloudflare

以下命令使用 PowerShell。部署电脑需要 Node.js 22.12 或更新版本、npm、Python 3.11 或更新版本，以及有权管理 Workers 和 D1 的 Cloudflare 账号。

在项目的 worker 目录运行下列命令。

```powershell
npm ci
npx wrangler login
npx wrangler d1 create office-to-class
npx wrangler kv namespace create OFFICE_TO_CLASS_DATA
```

首次部署时，把 wrangler.example.jsonc 复制为 wrangler.jsonc，再将创建命令返回的数据库 ID 和 KV 命名空间 ID 分别填入对应配置。若使用不同的数据库名称，也更新配置中的 database_name 和以下命令中的数据库名称。

```powershell
npx wrangler d1 migrations apply office-to-class --remote
```

为设备生成令牌和独立的密码保护密钥。以下命令通过临时文件把两项密钥交给 Wrangler，部署结束后删除临时文件。

```powershell
$receiverToken = python .\tools\manage_teacher.py receiver-token
if ($LASTEXITCODE -ne 0) { throw "Unable to generate the receiver token." }
$passwordPepper = python -c "import secrets; print(secrets.token_hex(32))"
if ($LASTEXITCODE -ne 0) { throw "Unable to generate the password secret." }
$secrets = New-TemporaryFile
try {
    $values = @("RECEIVER_TOKEN=$receiverToken", "PASSWORD_PEPPER=$passwordPepper")
    [System.IO.File]::WriteAllLines($secrets.FullName, $values)
    npx wrangler deploy --secrets-file $secrets.FullName
    if ($LASTEXITCODE -ne 0) { throw "Cloudflare deployment failed." }
} finally {
    Remove-Item -LiteralPath $secrets.FullName
}
```

Wrangler 输出的 HTTPS 地址就是教师入口，也是教室端的 Worker URL。升级现有部署时，先应用远程 D1 迁移，再运行 npm run deploy。升级到支持自设密码的版本时，首次添加 PASSWORD_PEPPER，后续部署沿用这个密钥。

## 创建和管理教师账号

用超级管理员账号登录网页，打开「教师管理」。点击「添加教师」创建独立账号，或点击教师旁边的「编辑」修改登录账号、显示姓名、启用状态或密码。显示姓名会出现在以后发送的教室通知中。

登录账号支持 3 至 32 个字符。首字符为字母或数字，其余还可以使用点、下划线或短横线。新密码支持 8 至 128 个字符。管理员可直接设置密码，也可生成随机密码。系统生成的密码只在操作成功后显示一次。

老师登录后，点击右上角「修改密码」，输入当前密码和新密码。改密码、改登录账号或停用账号都会使旧会话失效，包括启用了记住登录的会话。

教师登录时可以勾选「记住教师登录 30 天」。同一浏览器会自动恢复有效会话。其他登录的服务端有效期为 8 小时。点击「退出」可注销当前浏览器的会话。

首次自行部署时，在应用远程 D1 迁移后用下列命令建立独立的超级管理员账号。

```powershell
python .\tools\manage_teacher.py admin-create superadmin "超级管理员" --out teacher-admin.sql
npx wrangler d1 execute office-to-class --remote --file .\teacher-admin.sql
```

脚本将初始密码输出到当前终端。D1 执行成功后，将密码存入仅管理员可访问的位置。需要恢复管理员密码时，生成并应用新的 SQL。

```powershell
python .\tools\manage_teacher.py admin-reset superadmin --out teacher-admin-reset.sql
npx wrangler d1 execute office-to-class --remote --file .\teacher-admin-reset.sql
```

## 启动 Windows 教室端

1. 将 `OfficeToClass.exe` 复制到 Windows x64 教室电脑上可写的目录，再双击启动。EXE 自带 Python 和 Tcl/Tk。使用源码版时，安装 Python 3.11 或更新版本并保留 Tcl/Tk，然后在 `classroom` 目录双击 `start.cmd`。[GitHub Releases](https://github.com/xingnengmao666/Office-to-Class/releases/latest)
2. 客户端会读取启动文件同目录的 `config.json`。从源码版换到 EXE 时，可以把已有的 `config.json` 复制到 EXE 同目录。首次配置或切换服务时，在「连接设置」填写通知服务 URL 和设备令牌，然后点击「保存设置」。更新清单 URL 可在「更新设置」独立修改。 [更新设置](CLIENT_UPDATES.md#修改服务地址)
3. 最小化状态窗口后，程序在 Windows 通知区域继续收件。点击托盘图标可恢复窗口，右键菜单可打开窗口或退出。图标进入溢出区时，点击任务栏的「显示隐藏的图标」即可找到。
4. 通知会在主屏工作区滑入并放大，置顶显示。点击「关闭」或按 Esc 后继续显示下一条。复制主屏的投影仪也会同步显示。

教室端按填写的 HTTP(S) 地址直连通知服务，取件和回执都绕过系统与环境变量配置的代理。HTTP 连接会明文传输设备令牌。

### 发送文件和学生姓名

- 教师网页的「发送文件」支持选择文件或拖动单个不超过 20 MB 的文件到发送区域。选取后点击发送，拖放后会立即开始发送。内网或云端接收时，教室端弹窗显示发送人、文件名和进度。收到后会校验 SHA-256，并保存到客户端同目录的 `received_files` 文件夹。主页的「收到的文件」按钮可直接打开文件夹。云端中转数据在 24 小时后自动过期，待接收队列最多保留 10 个文件。
- 教师登录时，教室端会通过设备认证检查文件通道。网页登录后，教室端会临时打开一个随机端口的内网接口，并通过 D1 同步地址。网页先验证内网连通性再直传，无法连接时自动改为 Cloudflare KV 分块中转。浏览器若提示允许网页访问本地网络，请允许此网页连接同一网络中的教室电脑。通道在 10 分钟后过期，网页登录期间定时续期，退出登录后停止续期。
- 通知中可输入 `-zs-` 这类短码。网页显示短码对应的学生姓名并要求老师核对；同一短码对应多人时，老师需先选择正确姓名。当前 KV 名单包含附件中的 44 名高一 7 班学生，短码按姓名拼音首字母生成。

### 通知历史与回复

- 在教室端主页打开「通知历史」查看当前 Worker 留存的通知。选中通知后可以查看正文、老师的显示名、发送时间和教室回复。也可以从弹窗点「回复老师」，直接打开这条通知。
- 回复最多 500 字。老师登录网页后，在「教室回复」中查看自己发出的通知所收到的回复，并可展开对应的原通知。网页在前台时每 10 秒检查新回复，有未查看的回复时，选项卡右上角会显示闪动红点；回到网页时立即检查。打开「教室回复」或点击「刷新」成功加载最新回复后，红点消失。查看进度按教师账号保存在当前浏览器，首次使用时已有回复也会提示；系统启用减少动态效果时，红点保持常亮。
- 服务端持续保留通知和回复。两小时补收时限只影响弹窗，超过时限的通知仍可在历史里查看。升级前已被 24 小时清理任务删除的通知无法通过历史找回。部署时应用 D1 迁移并更新 Worker 和教室端。

### 弹窗位置、红框闪动和开机自启

- 打开「客户端设置」。X、Y 是弹窗左上角相对主屏工作区左上角的像素坐标。可以直接填写，也可以点「预览」，拖动预览窗的标题栏后点「使用此位置」。点「保存设置」后，下一条通知使用新坐标。点「恢复右上角」再保存即可恢复默认。分辨率变化时，弹窗会贴合工作区边缘以保持可见。
- 同一页可调整「闪动次数」和「红框宽度」。默认闪动 10 次，宽度为 16 像素。宽度以 100% 显示缩放为基准。红框从外侧向内侧渐淡，每次闪动都渐入渐出。点「预览」查看当前输入的效果，点「保存设置」后应用到后续通知。Windows 关闭动画效果时，显示静态红框。
- 在同一页点击开机自启旁的「启用」，为当前 Windows 账户注册计划任务。该账户登录桌面后，已配置连接的教室端会自动启动并进入托盘。点击「关闭」会删除该任务。移动目录或换到 EXE 版后，在原账户打开客户端并点击「启用」，即可更新任务的启动路径。

### 设备令牌

已配置的教室端会把令牌存放在启动文件旁的 `config.json`，字段为 `device_token`。这里的值应和已部署 Worker 的 `RECEIVER_TOKEN` 一致。

Cloudflare 控制台和 Wrangler 可以列出已配置的密钥名称。若原令牌遗失，可在 `worker` 目录生成新值并覆盖 Worker 密钥。

```powershell
python .\tools\manage_teacher.py receiver-token
npx wrangler secret put RECEIVER_TOKEN
```

把第一条命令生成的 43 字符令牌粘贴到 Wrangler 提示处，再把同一个值填到各教室端的「连接设置」。

### Cloudflare Access 设备接入

如果接收 API 启用了 Cloudflare Access，在管理台给接收路径（例如 notify.example.com/api/receiver/*）配置 Service Auth 策略，授权专用的服务令牌。在教室端打开「连接设置 → Access 服务认证」，填写令牌的 Client ID 和 Client Secret，再保存。Worker 的设备令牌仍用于应用内鉴权。[Cloudflare 服务令牌](https://developers.cloudflare.com/cloudflare-one/access-controls/service-credentials/service-tokens/)

未使用 Access 的部署可留空这两项。接收端将服务令牌发给配置中的 HTTPS 地址。收到 Cloudflare 挑战、403 或限流响应时，终端会记录返回的 Ray ID 和重试等待时间，可用该 ID 在 Cloudflare 安全事件中查看命中的规则。Service Auth 处理 Access 鉴权，浏览器挑战仍由域名的安全规则控制。[Cloudflare 安全事件](https://developers.cloudflare.com/waf/analytics/security-events/)

设备令牌只交给教室电脑。同一 Worker 的设备令牌允许读取该教室队列的通知和回复，也可发送教室回复。待同步的显示回执存放在当前 Windows 用户的本地应用数据目录。

接收端在创建窗口前开启 Windows DPI 感知，按显示器缩放比例绘制字体和通知窗口。网页与客户端的弹簧过渡遵循系统的减少动态效果或动画开关。

### 在终端联调

在教室端目录打开 PowerShell，运行 `python .\receiver.py`。同目录的 `config.json` 提供服务地址和设备令牌。终端会显示轮询、错误、弹窗和回执状态，正文显示在教室弹窗中。联调端和正式端共用同一教室队列，联调前先退出正式端。

## 部署后验收

| 场景 | 预期结果 |
| --- | --- |
| 账号权限与密码 | 超级管理员可为教师自设或重置密码。教师可验证当前密码后自行修改。 |
| 记住登录 | 教师勾选后，同一浏览器在 30 天内可恢复有效会话。退出、停用或改密后需重新登录。 |
| 多行中文通知 | 教师网页写入成功后显示「已提交」。教室端下一次轮询时在设定位置弹出正文、发送人和时间。 |
| 连接设置与托盘 | 保存新地址和令牌后重新直连。最小化后可从托盘恢复并继续接收通知。右击图标可选择「退出」。 |
| 弹窗位置 | 拖动预览并保存坐标，下一条通知在该位置显示。恢复右上角并保存后，通知回到默认位置。 |
| 开机自启 | 启用后注销并登录原 Windows 账户，教室端出现在托盘。关闭自启并退出客户端后，再次登录桌面时客户端保持关闭。 |
| 不同屏幕缩放比例 | 在 100%、150% 或 200% 缩放下，查看状态窗口、连接设置和右上角弹窗。 |
| 连续通知与长文本 | 教室端依次显示通知，上一条关闭后显示下一条。长正文可以滚动。 |
| 文件内网与云端传输 | 同网时直接上传到教室端内网接口；不能直连时进入 KV 中转队列。教室端校验文件后保存至 `received_files`。 |
| 学生姓名短码 | 输入 `-zs-`，核对弹窗显示的学生姓名后再发送通知；同码多人时可选择。 |
| 教室端离线与恢复 | 重新连接后补收最近 2 小时内未显示的通知。较早的通知仍可在「通知历史」查看。 |
| 通知历史与回复 | 从历史或弹窗打开通知并发送回复。发件教师可在网页查看回复和原通知，其他教师的回复列表不显示该条记录。 |
| 请求与回执重试 | 同一草稿在提交响应丢失后重试，只生成一条通知。待确认回执写入本地后，接收端重启会先补交回执。 |

网页设计参考 [Apple Design Skill](https://github.com/tzzs/apple-design-skill/blob/main/SKILL.md)。
