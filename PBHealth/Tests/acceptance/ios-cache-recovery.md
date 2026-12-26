# 三康 iPhone 构建 13 缓存恢复验收

摘要：仅为当前配对的未送达汇总申请联网处理机会。锁屏过渡立即尝试，解锁后补读。系统何时调度、断网恢复及锁屏期间实际入库仍须实测。

## 试验边界

授权范围沿用构建 12。仅在原配对可同步历史且未暂停主机通信时重试快照。原有仅汇总文件配对不增加重放权限。历史明细仍按独立授权和游标同步。旧缓存重传不能证明新增手表样本。所有回执只在获准的私有环境核对。

保留正常证书链、主机名、叶证书指纹及拒绝重定向的校验。使用系统联网处理任务 `org.pbhealth.personal.cache-upload`，沿用现有 HTTPS 通道。系统只决定何时给应用执行机会，不保证网络一恢复就唤醒。原有 `org.pbhealth.personal.retry` 仍负责健康数据补读。

## 交付证据

设备私有文件为 `Library/Application Support/PBHealth/background-status.json`。按 `events` 顺序检查 `at`、`generatedAt`、`app`、`protectedDataAvailable`。下表中的“送达”仅表示应用收到匹配的存入响应。独立验收还需主机接收时间及只读回查。

| 记录 | 判断 |
| --- | --- |
| `lastPrepared` 及 `lastDelivery` | `prepared` 后查 `uploadPending`、`uploaded` 或 `replayed`。须按同一生成时间核对 |
| `lastProtectionChange` | `protectionClosing` 只表示系统通知即将进入保护状态。恢复通知为 `protectedDataAvailable` |
| `lastCacheCheck` | `noPendingCache` 无待发，`cacheDeferred` 当前不可投递，`cacheAttempt` 记录一次尝试 |
| `cacheScheduling` | 注册、排队、失败和撤销。排队成功不能证明已执行 |
| `cacheWake` | `cacheProcessing` 表示系统实际给出处理机会，`cacheExpired` 表示到期 |
| `events` | `cacheBackoff` 表示短暂退避。证书、权限或永久错误禁止继续重试该缓存 |

## 独立复验

1. 在线送达一笔正常汇总后锁屏。没有新待发项应见 `noPendingCache`，主机不应重复收到旧快照。
2. 在独立受控环境暂时中断接收端可达性，保留手机和应用的真实状态。以正常读取生成一笔有效汇总，确认 `prepared` 和 `uploadPending`，主机未见该生成时间。无有效待发项则待验，不改时间、不改令牌、不注入样本。
3. 锁屏后短时间内恢复接收端。检查同一未完成项立即尝试，只有临时网络故障才依次等待 1、3、6 秒。系统可提前结束。收到确认后不得再提交该缓存。
4. 独立再测长时间离线。等短任务结束才恢复网络，不解锁或打开应用。检查 `cacheScheduled` 和实际发生的 `cacheProcessing`，再核对重传和主机入库。若由其他系统通知先完成，应记实际来源，不能归功于联网调度。
5. 对照独立锁屏区间。只有请求构造时保护已生效才发送 `protectedDataUnavailableRetry`。主机另查接收时间和原生成时间。解锁后核对真实恢复通知或下一次后台/前台机会，以及更新后的汇总。新样本、历史明细和旧快照重传分开验收。
6. 仅在合成配对中演练重试期间取消同步、过期、错误证书、错误权限或换主机。预期旧任务不在新主机运行，过期不取消其他来源的读取。若发现重复投递或跨主机传输，立即关闭同步、保留诊断，核对主机撤权。恢复时用已验证源码签发更高构建号原位升级，保留现有授权和历史。
