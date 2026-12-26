# 三康 Hub · Ubuntu 主机

摘要：本包供 Ubuntu 24.04 amd64 隔离验收，默认仅本机可见。sample 版只验安装和监控，daily 版另含日常处理。

## 安装及检查

先在独立可信渠道比对本版 SHA-256。把包与同名 .sha256 放在同一目录。以下命令中的 deb 指向本次交付的本地文件。首次安装需要 Ubuntu 软件源或已缓存的依赖。只使用合成资料。

```sh
sha256sum -c "${deb%.deb}.sha256"
sudo apt install "./$deb"
systemctl is-enabled hygionto.service
systemctl is-active hygionto.service
dpkg-query -W hygionto
```

使用本机浏览器访问 http://127.0.0.1:8765/ 核对版本。只读检查见 [探测与演练](https://github.com/SuperHanZi/HygiOnto/blob/main/PBHealth/packaging/monitoring/probes.md)。首次调度完成前 /workerz 可能短暂返回 503。服务账户 hygionto 无交互登录，数据在 /var/lib/hygionto，目录权限 0700。运行包不附带个人配置、证书或手机安装件。私网手机配对与实机验收另行执行。

## 运维与合成回放

普通用户只能看到版本和粗略状态。授权管理者通过操作系统按固定命令分别授权，避免开放任意解释器、服务账户会话或私有目录。下面命令使用服务账户读取状态。最后一个参数改为 `pause` 或 `resume` 可请求暂停或恢复。HTTP 不提供管理操作。

```sh
sudo -u hygionto /usr/bin/python3 -I -B /usr/lib/hygionto/runtime.py --action status
```

`requested` 表示请求，`mode` 表示最近一次循环的确认。暂停在当前任务结束后的下一轮生效，重启仍保留。恢复按当前时间重新评估。当前版本没有对外消息投递。以 `checkedAt` 核对状态文件是否过期，实时工作状态以 /workerz 为准。`lastReceived` 表示快照或历史页成功接收，`lastWatchSample` 仅指最新快照内可核的手表样本时间。重传不会把旧样本改成当前时间。没有时间证据时保留空值，不推断手机状态。

daily 版可以用普通用户执行下列独立回放。只在新建空目录运行，禁止指定正式数据目录。预期为 `synthetic=true`、`passed=true`、`sent=0`。模型模块打包时，最后一行应返回 `local_rules`，无需联网。模型配置独立保存在所属实例，日常规则不依赖模型。

```sh
work=$(mktemp -d)
python3 -I -B /usr/lib/hygionto/daily.py replay --home "$work"
python3 -I -B /usr/lib/hygionto/daily.py query --home "$work" --day 2026-01-03
python3 -I -B /usr/lib/hygionto/day_report.py --home "$work" --day 2026-01-03 > "$work/day.html"
python3 -I -B /usr/lib/hygionto/model_provider.py --home "$work" status
```

合成回放后可在本地打开 `$work/day.html`，核对吃、睡、练和次日复查。报告只在该目录，探测页没有读取报告的路由。

## 可选的私网接收

本试验默认禁用手机接收。仅在本人另行授权并完成可信配对后，管理员才能为系统服务指定 `--receiver`。还须预先核验服务器证书有效期、私网地址、手机信任与防火墙。不得使用公开监听地址，不得关闭证书验证。演练模式拒绝启用该选项。

在服务数据目录配置仅属该账户、权限 0600 的 `receiver.json`、`server.pem`、`server.key`、`write.token`、`read.token` 和 `events.token`。配置示例 `{"bind":"127.0.0.1","port":8443,"network":"127.0.0.0/8"}` 只用于说明字段。三个凭据须不同，均为至少 32 个可打印非空白 ASCII 字符，事件凭据固定 64 个字符。配置错误时停止该次启动。撤销选项并重启可恢复本机服务。

沿用 HTTPS 的 `/v1/snapshot`、`/v1/history`、`/v1/events`。快照读取还限制来源地址为本机绑定地址。历史同步继续要求独立的归档授权。握手、配对、权限及新样本均须另验。

手机主动提交的文字和口述转写使用同一私网写入凭据，路径为 `POST /v1/checkins`。此接口只收 UTF-8 JSON，最多 32768 字节、2000 个字符。编号与修订号相同的重试只确认一次。更正沿用原记录的时刻、时区和编号，修订号依次递增。冲突返回 409，手机保留待核记录。原文和修订历史只存于私有资料库 `checkins.sqlite3`，没有原文读取接口，也不写回健康库。撤销写入凭据会阻止新的自述，其他配对接口的凭据变更仍需重启服务。

新版手机把已提交的口述原声单独上传到三康 Hub。原声接口 `POST /v1/checkins/audio` 使用写入凭据，接收单个 AAC 编码的 M4A 文件，最多 24 MiB。每份原声只对应已收口述的编号和修订号，后补旧版也归到原版本。原声保存在本实例私有目录 `checkin-audio`。本人页只显示各版本是否已收，不提供播放或下载，也不会把原声交给模型。文字已收不能证明原声已收。旧版手机没有原声时仍可记录。

手机选择「只记录」时，主机只确认收件，旧记录不会自动进入对话。选择「发送并提问」时，手机在收件成功后，使用独立事件凭据向 `POST /v1/dialogue` 提交记录编号和修订号。已授权的模型服务会收到本次文字、近期获准的对话和必要趋势摘要，调用可能计费。手机使用相同编号轮询答复。已收件和已回答分别确认。更正记录或撤销事件凭据后，不再返回旧答复。模型回答不会自动改变健康记录或目标。

已配对的手机可通过 `GET /v1/insights` 查看「个人趋势与解读」。默认显示三康 Hub 当日，也可指定 `?date=YYYY-MM-DD`。事件凭据和写入凭据须同时有效。此接口只读本地日报结果，不请求模型。统计窗口为所选日期之前的 7 天、30 天、90 天和长期同口径完整日，有效天数少于 7 天时中位数显示未知。接口不返回原文、录音、会话答复或当日单项读数。

## 本人网页与回执

需要本人网页时，另外配置只属于本实例的 `web.token`。该文件为服务账户所有，权限 0600，内容为 32 至 256 个可打印非空白 ASCII 字符，须与前三种令牌完全不同。未配置时没有网页。配置变更后重启服务。原回环监控页不接受该密码，也不显示任何日报。

管理者可用 `sudo systemctl edit hygionto.service` 加入以下独立配置。先核对接收地址、凭据、手机配对范围与历史归档许可。不要把旧主机中待写回的任务直接转至新手机。

```ini
[Unit]
Wants=network-online.target
After=network-online.target

[Service]
ExecStart=
ExecStart=/usr/bin/python3 -I -B /usr/lib/hygionto/runtime.py --receiver --zone Asia/Shanghai
```

执行 `sudo systemctl restart hygionto.service`。首次启动会给历史库建立两项查询索引，预留空间并等待启动完成。失败先查配置和文件权限。只撤回上述新增的覆盖项并重启，可恢复本机模式。不要删除已有配置或个人资料。

私网浏览器使用证书匹配的 HTTPS 地址和端口，用户名为 `owner`，密码为独立网页令牌。默认显示北京时间当日。指定日期的路径为 `/day?date=2026-01-03`。日报只读，浏览器可能记住登录信息，限本人私有设备使用。遇到证书警告应停止连接。勿把用户名和密码放到链接中。

日报的自述区按原记录地时间显示条数、录入方式和提取的要点。自述、设备实测与解读分列。分析模块启用后，后台启动时和每轮结束两分钟后检查变更。管理者暂停任务后，下轮起也会暂停分析。网页只读本地结果，最近分析时间用北京时间。修订后等待重算期间不沿用旧版解读。

含分析模块的完整包在本人网页提供「模型设置」入口 `/settings/model`。管理员先在本机设定服务地址。本人可更换模型和密钥，留空保留已有密钥。保存会暂停自动解读，合成试连和启用须分别操作。试连和自动解读可能产生费用，启用前核对页面说明和目标服务。暂停解读后本地统计继续运行。轮换或撤销网页凭据后旧凭据立即失效，启用新凭据须重启。回环监控页不提供配置入口。

要查最近已提交的快照和历史页回执，可运行下列只读命令。默认最近 20 条，最多一次读取 500 条。私有日志 `receipts.sqlite3` 仅保留最近 4096 条，不存原文、数据值、令牌或请求头。

```sh
sudo -u hygionto /usr/bin/python3 -I -B /usr/lib/hygionto/runtime.py --action receipts --limit 20
```

| 字段 | 可以确认什么 |
| --- | --- |
| receivedAt、generatedAt | 主机确认提交时间、客户端声明的生成时间，均用 UTC。历史页没有快照生成时间 |
| trigger、delivery | 系统调度补读、受保护资料恢复、前后台查询和缓存重传分列。重试仍保留原始触发 |
| state、isDelta、hasChanges | 快照首次、更新、同生成时刻内容变化或重传。历史页区分变动、空页和无新增的重复内容。仅客户端标记的后台增量记为 isDelta |
| watchAdvanced | 当前快照的最新手表样本时间是否比上一份前进。缺参考时为未知，不能据此判定手机锁屏 |
| deviceLocked | 保留未知，锁屏或解锁需在手机端另证 |
| readbackAt | 后台任务完成后，重新打开本地文件比对当前生成时间或历史进度时间。先后包过快、被覆盖或未复核时保留空值。客户端通过 HTTPS 读回需另验 |

## 升级、回退和保留

限定同一数据格式的版本。先核对新旧两包摘要和可用磁盘空间。停止服务后将业务记录备份至仅管理员可访问的加密文件系统。示例把备份放在受保护的 /root，执行前核对该卷。保持目录、时间和所有权，包含数据库附属文件。

```sh
sudo systemctl stop hygionto
sudo sh -ec 'umask 077; out=$(mktemp /root/hygionto.XXXXXXXX.tar); tar -C /var/lib --exclude=model-private.json --exclude="*.token" --exclude="*.pem" --exclude="*.key" --exclude=receiver.json -cf "$out" hygionto; tar -tf "$out" >/dev/null; echo "$out"'
sudo apt install "./$new_deb"
sudo systemctl start hygionto
```

此备份排除模型配置、令牌、证书、密钥和接收配置。保留原机配置，跨机恢复需要重新配对。升级失败先停服务，核对旧包后执行 `sudo apt install --allow-downgrades "./$old_deb"` 和 `sudo systemctl start hygionto`。避免恢复旧授权、丢失后续记录或重复动作，默认沿用当前数据。若数据受损，保持停机，将备份解到隔离目录，与最新变更、授权、撤销和动作回执逐项比对，再决定恢复。无法确认兼容性时保持停机。

每次核对启动、版本、三项探测、合成历史行数、目标、待办和已执行动作。还要在实际重新启动系统后复核自动启动。使用 `sudo systemctl disable --now hygionto` 停用，使用 `sudo systemctl enable --now hygionto` 恢复。使用 `sudo apt remove hygionto` 卸载程序。卸载及清除软件包均保留数据目录和服务账户。
