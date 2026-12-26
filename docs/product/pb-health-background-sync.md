# 三康 Agent · 锁屏后台采集与同步规格

摘要：Mac 在已登录且唤醒时独立接收。iPhone 在系统允许时分批同步，数据受保护时保留进度，等待补读。双锁屏真机验收待做。

## 目标与授权

一次完成健康读取授权、私人配对和归档授权后，日常同步不依赖 iPhone 镜像、打开界面或人工补录。只处理已有授权的数据。历史开关、摄入写入授权和暂停控制各自独立。设备不可见的值保留未知，不据此催练。依据为[开发哲学](development-philosophy.md)和[现有配对流程](../../PBHealth/README.md)。

## 两端如何协作

- Mac 由登录用户的 launchd 管理接收服务和只读核验任务。手机验证配对证书，接收端在原私网地址验证独立写令牌，提交文件或数据库事务后才回执。核验任务以独立读令牌读回。锁屏保持用户会话。注销、整机睡眠、私网地址改变或证书过期时不保证可达。
- iPhone 在启动时注册 HealthKit Observer Query（健康数据变化观察查询）。睡眠申请 [immediate（尽快通知）](https://developer.apple.com/documentation/healthkit/hkupdatefrequency/immediate)，其余类型申请每小时通知，实际唤醒由系统安排。每次先记下待补读状态，合并同时到达的通知，最多追加一轮。20 秒收尾计时器和系统到期回调共用一次性完成处理。完成通知只表示这次处理结束。
- 系统报告保护数据不可读时不发起新查询。查询中途出现 `errorDatabaseInaccessible`、其他指标查询失败或整份无可见样本时，保留上次有效快照与待办。单类无数据保留 `noData`。存在已授权、待发送、生成时间匹配的本地快照时，仅可向原配对 Mac 重发，保留原触发和时间。采用最新一份快照，恢复可读时可用更新的完整快照代替旧待发版本。
- 已运行的应用收到保护数据恢复通知后尝试补传。若不在前台，只为本次处理[申请短时执行](https://developer.apple.com/documentation/uikit/uiapplication/beginbackgroundtask%28withname%3Aexpirationhandler%3A%29)。到期、停用或正常完成时只结束一次。取消时解除本地等待，一次性查询的迟到回调不再生效。仅对符合条件的[长时查询](https://developer.apple.com/documentation/healthkit/hkhealthstore/stop%28_%3A%29)请求停止。启用采集期间，Background App Refresh（系统后台刷新）保留下一次刷新机会。启动、切换前后台和处理结束时核对系统队列，保留已排在更早时间的请求。系统唤醒时先续约，再尝试采集，即使没有待补工作也执行。新请求指定最早 15 分钟后执行。系统不保证解锁时拉起应用，也不保证重试时间。调度不可用时，待办留给下一次观察通知或正常前台使用。强制退出、重启后首次解锁前、后台刷新关闭及签名失效均需单独核查。
- 后台只在已配对、事件通道本轮确认 `archive=true` 且没有暂停时，轮换读取获准类型的增量明细。每轮最多 3 页，每页请求最多 256 条，包含删除事件。发生真正后台观察、后台补读或调度时，在应用仍在后台且保护数据可读的条件下，先等前台导入停止，优先处理一页睡眠明细，再处理近 30 天快照和至多两页其他增量。优先页失败保留待办，不能据此标记本轮完成。沿用前台 HealthKit Query Anchor（查询游标）。收到私网 `stored=true` 后再推进，空末页才结束本轮该类型。失败时保留未完成队列。重复投递按类型及记录标识去重，保留删除标记。前台负责大批量回溯及旧日汇总，退至后台会取消前台导入并安排补读。
- 配对快照要求 HTTP 200 和 `{"status":"stored"}`。保持原有文件保护、设备钥匙串、证书验证和禁止重定向的约束。停用主机同步清除快照重传标记。停止采集清除待办并取消调度，不改健康原件或主机历史。未新增定位、外部主机或签名权限。

## 手机本机诊断

构建 10 在应用容器 `Library/Application Support/PBHealth/background-status.json` 保留最近 64 条 `events`，仅供本机只读核对。沿用首次解锁后的文件保护，排除备份，不随同步上传。停止采集并清除时一并删除。只读取这份状态文件即可核对，不必打开健康原件。写入失败或文件缺失时记未知。

| 字段 | 可以核对的事实 |
| --- | --- |
| `registration`、`priorityDelivery` | 系统任务注册是否成功，睡眠通知申请是否被接受 |
| `scheduling` | 提交成功、保留原请求或提交失败。可选 `earliest` 是最早执行时间 |
| `lastWake`、`lastBlocked` | 最近观察、调度或保护恢复事件，以及受保护、查询不可访问或过期等状态。结合事件当时的应用状态判断 |
| `lastPriority` | `priorityStored` 仅表示优先页收到存储回执，可能是空页。`priorityDeferred` 表示暂未确认 |
| `events` | 每条记录含时间 `at`、事件 `event`、应用状态 `app`、后台刷新可用性 `refresh` 和保护数据是否可用 `protectedDataAvailable` |

核对顺序为手机唤醒、读取或阻塞、网络回执、主机入库、独立样本查证。观察通知失败或后台刷新申请被拒时显示提示。系统注册成功、申请到短时执行和优先页回执各有独立含义，都不能证明双锁屏时采到了新记录。

## 验收顺序

测试前记录部署版本、时间基线与设备状态，保留原回执。每项独立判定，缺独立证据就记待核。测试过程无需镜像或人工健康录入。

| 场景 | 必须看到的证据 | 不能据此认定 |
| --- | --- | --- |
| Mac 已登录、锁屏、整机唤醒 | 独立锁屏及唤醒时间段内有新的主机入库回执，之后只读核验一致 | 睡眠期间可接收 |
| 手机后台且健康数据可读 | 新的 `observerBackground` 快照、基线后结束的手表样本及只读核验通过 | 两台设备均已锁屏 |
| 两端同时锁屏 | 双方独立锁屏区间重叠，Mac 唤醒，区间内有对应的真实主机回执 | 旧快照重传能证明锁屏期间新读健康数据 |
| 手机受保护或网络中断 | 原有效快照未被失败数据覆盖，恢复后无需点开应用，待补记录有新回执和读回 | 仅有观察通知即已送达 |
| 暂停、撤销、重启 | 暂停后不再启动明细页，撤销同步后无新发送，重启并首次解锁后复查恢复 | 测试环境结果能替代真机 |

新版接收端在私人目录保留 `sync-retry-latest.json` 和 `sync-delta-latest.json`。前者记录客户端报告受保护时的重传时间和原生成时间，后者记录后台页提交时间及是否含变更。空页或重放不能证明新增样本。两者都不含测量值。补读快照用 `recoveryTrigger` 区分 `protectedDataAvailable` 与 `scheduledRefresh`，不能通过后台观察验收。旧服务可接收，但不生成专用回执。

### Mac 入站证据

只有已配置事件凭据的私网接收服务在成功提交快照或后台增量页后记录入站。普通历史回溯、本机只读核验、被拒绝的请求不触发。兼容手机构建 9 与 10，无需镜像或新增轮询。服务先发回执再尝试取证，失败不改变入库结果。

每类在私人目录保留 `inbound-<delivery>-latest.json` 和首个明确锁屏且未检测到镜像进程的 `inbound-<delivery>-first-locked.json`，跨重启保留，权限为 0600。类别分为来源不明快照 `snapshot`、前台 `foreground`、前台观察 `observerForeground`、后台观察 `observerBackground`、后台页 `backgroundDelta`、受保护重传 `protectedDataUnavailableRetry`、恢复补读 `protectedDataAvailable` 和调度补读 `scheduledRefresh`。重传保留原触发，前台来源不能算后台观察。

记录提交后的接收时刻、采样时刻、类别、原触发及快照生成时刻。后台页的 `hasChanges` 只说明携带样本或删除项，不能证明新增。系统通过 `ioreg` 明确返回的会话锁屏标记和 `pgrep` 检查的镜像进程各自独立，字段为 `macLocked` 和 `mirroringRunning`。不可读、存在冲突或未采样记为空。密集后台页每两秒至多采样一次，不沿用旧状态。没有检测到进程不能证明历史上从未镜像。手机报告保护状态不能单独证明手机锁屏。复查须比对时间基线和两端各自的锁屏证据，不把此前留下的首条记录计入新测试。

## 昨晚手表睡眠的独立核验

每次 HTTPS 读回有效快照后，单独核对北京时间今天这一行的 `sleep_night_window`。快照生成日期和末行日期都须为今天，生成时间不得晚于核验时间。该项须为 `observed`、来源包含 `AppleWatch`，且 `latestWatchSampleEnd` 晚于昨晚 18 时、不晚于今天 12 时和快照生成时间。恰在 18 时结束的记录与窗口没有重叠。心率、午睡、历史日、增量页回执和通用后台验收通过均不能替代此项。

私人目录下的 `sleep-latest.json` 只保留最近一轮，权限为 0600。核对 `day`、`checkedAt` 和 `generatedAt` 后读 `watchSleep`。证据不足为 `unknown`，午前快照有证据为 `partial`，午后或正午快照有证据为 `received`。这只能证明已收到窗口内的手表睡眠记录，不能证明整晚完整或本轮新增。`window` 区分仍在窗口内、午后仍是午前快照、窗口已结束。文件不含睡眠时长、样本时刻或设备标识。诊断失败不影响原验收，请检查最近核验时间。

`trigger` 是原采集方式，`delivery` 是入站方式。仅匹配同一生成时刻、同一触发且接收时刻介于生成和核验之间的入站证据，取最新一条。`inboundMatched` 无证据为 null。只见同一生成时刻的受保护重传回执时标记重传，匹配与主机状态待核。重传不沿用原入站的锁屏状态。即使 `macLocked` 为真、`mirroringRunning` 为假也不能据此推断手机锁屏。

## 历史库与本地看板

仅在本机私人目录使用 SQLite Write-Ahead Logging（WAL，预写日志）。写连接保持 `synchronous=FULL`。在具备 [SQLite 官方 WAL-reset 修复](https://www.sqlite.org/wal.html#walreset)的运行时尝试切换。旧运行时不主动切换，旧库被其他读者占用时保留原日志方式，下次写连接再试。目录仅限本人，主库、日志和共享内存文件均不得对其他用户开放。看板使用独立只读事务，长读期间新写入可提交，读者在下次事务看见变更。长读仍可能推迟日志回写。

每轮先用只读凭据通过 HTTPS 核对快照和验收回执。随后检查快照内容、历史库和时间轴主文件及非空 WAL、事件、自述、地点配置、运行包与看板文件。北京时间跨日、睡眠窗口状态和入站类别变化也会更新看板。跨日后仅展示带日期的历史记录，今日圆环待核。单纯更新核验时刻不触发重扫，依赖未变时跳过渲染。`today.cache` 只存摘要，权限为 0600。看板缺失时重建，生成期间输入变化或读取出错时保留上一份有效页面，下轮重试。页首触发类型和北京时间取自通过格式校验的快照，不能证明手机或 Mac 当时锁屏。

1. 在线备份使用 [SQLite Online Backup API](https://www.sqlite.org/backup.html) 或 Python 的 `Connection.backup`。源库只读打开，目标用私人目录内全新、权限为 0600 的文件。关闭备份连接后重新打开目标，核对 `PRAGMA quick_check` 返回 `ok`，并复查已提交进度。禁止直接复制活动库或手动清理附属文件。
2. 需要回退时，先核验备份并暂停接收和看板任务，等其他连接退出。用支持当前 WAL 的 SQLite 独占维护窗口，运行 `PRAGMA wal_checkpoint(TRUNCATE)`，确认没有繁忙和剩余页，再执行 `PRAGMA journal_mode=DELETE` 并核对返回 `delete`。失败就保留原文件和 WAL，查清占用后再试。
3. 恢复旧运行包和原任务后核验 HTTPS 读回、库完整性与看板。仅回退 Mac 服务时无需改手机、重新配对或清空进度。

## 上线与回退

1. 按[部署说明](../../PBHealth/README.md)先保留原签名应用、服务运行包和任务配置。更新现有接收与核验运行包，再更新手机。复核构建号、原有 HealthKit 权限、私网读回及历史暂停开关。
2. 新版若持续失败，先保留手机本地待办、历史库及回执。暂停明细或关闭同步，核查网络、证书和签名。不要重建配对或清空游标来掩盖故障。
3. 必须回退时恢复原服务运行包及任务配置，使用仍有效的上一版签名应用原位更新。复核原快照可读、写令牌不能读及前台历史可续传。保留新版待办供后续恢复。

Apple 说明涵盖[锁屏时的 HealthKit 保护](https://developer.apple.com/documentation/healthkit/hkerror/errordatabaseinaccessible)、[后台交付完成处理](https://developer.apple.com/documentation/healthkit/hkobserverquerycompletionhandler)、[保护数据恢复通知](https://developer.apple.com/documentation/uikit/uiapplicationdelegate/applicationprotecteddatadidbecomeavailable(_:))和[后台任务配置](https://developer.apple.com/documentation/uikit/using-background-tasks-to-update-your-app)。
