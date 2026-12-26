# 生活三康 · 本地一天回放

摘要：用独立目录验证吃、睡、练的记录、修订、取消和次日复查。仅限合成数据，不发送通知，不写入健康库。Ubuntu 安装与真机另验。

## 复验

运行入口是 [daily.py](../../agent/daily.py)，同目录需要 [evidence.py](../../agent/evidence.py)、[contract.py](../../agent/contract.py) 和 [history_store.py](../../agent/history_store.py)。使用 Python 3.9 或更高版本的标准库和系统时区数据。以下命令从仓库根执行。安装件验收时把入口替换为安装件提供的文件路径。使用本人所有、权限 0700 的空目录。不要传入正式服务的数据目录。

```sh
demo="$(mktemp -d)"
python3 -I -B PBHealth/agent/daily.py replay --home "$demo"
python3 -I -B PBHealth/agent/daily.py query --home "$demo" --day 2026-01-03
python3 -B -m unittest discover -s PBHealth/Tests -p test_daily.py -v
```

第一条回放命令创建合成标志和权限 0600 的 `daily.sqlite3`。再次对同一目录回放应拒绝。回放基准日为 2026-01-03，使用协调世界时（UTC）。期望 `synthetic=true`、`passed=true`、八项检查均为真、`sent=0`。本机查询不会发起联系。输出的 `evidence` 是保留来源与版本的输入，`timeline` 是判断变化，`current` 给出最近一次结果。按 `basis` 中的编号和版本回查证据。查询可能包含完整私人内容，勿接入监控或公开日志。

| 查看位置 | 通过条件 |
| --- | --- |
| sleep、walk | 先有醒来一次的自述，实际睡眠未知。稍后原晚两个可见时段共 150 分钟，中间空白保留。散步从早晨改至 18 时，原目标不变 |
| meal.meals.lunch | 照片只证明看见。半碗饭按平常 180 克暂估 90 克。半杯茶按通常盛量 200 毫升暂估 100 毫升，换杯后毫升数回到未知。保留原量词和两次版本 |
| activity、walk、contacts | 32 分钟加上已包含的徒步不能算达标。进度达到当日目标 40 分钟后取消。发送前再核，零预留、零发送 |
| review | 第二天仍可查原餐、睡眠和圆环。是否照计划散步保持未知。撤回最后一项依据后，复查同步重算 |

## 只读中文日报

沿用前一步的合成目录。以下命令把 [day_report.py](../../agent/day_report.py) 的标准输出保存为仅供本机查看的 HTML 文件。它只读每日判断库，不启动服务、不访问网络、不调用模型。使用新的输出目录，避免覆盖先前的报告。

```sh
report_dir="$(mktemp -d)"
(umask 077 && python3 -I -B PBHealth/agent/day_report.py --home "$demo" --day 2026-01-03 > "$report_dir/day.html")
python3 -B -m unittest discover -s PBHealth/Tests -p test_day_report.py -v
```

页面应显示「合成回放」，并列出原晚分期的缺口、改排时间、午餐换杯后撤回的估量、圆环达标时取消的提醒和次日复查。页面只列主要变化，完整输入和版本可用上面的查询命令核对。回放标志或记录中的合成标记任一存在时，均提示合成。未标记时只称「本机记录」，不能证明实际测量。单一时区按原时区显示，多时区统一换算成 UTC。

## 私网一日回看

`day_report.web_report(home, day)` 返回只读中文 HTML。服务获得本人身份验证后才可使用 `GET /day?date=YYYY-MM-DD`。默认日期、认证、缓存禁用和 HTTPS 由发行服务负责。网页内只有同一路由的日期导航，无脚本和外部资源。离线命令仍使用 `report`，没有网页导航。

- 在空实例核对未知提示。回放后切到 2026-01-03，核对合成标志、睡眠图空白、锻炼进度、提醒取消、午餐换杯和复查。再用含饮水的独立片段核对总量和手工录入标记。汇总与明细冲突时保持待核。
- 今天和昨天按北京时间定位。快照和历史日汇总按原日期、原时区展示。部分日单列，小时分钟四舍五入。分期来自有依据的手表片段，缺口和相互冲突的区间留空。没有分期时不以总时长补画。
- 单日期先按 `days(day)` 主键查历史日汇总。接收服务在部署或升级时为 `samples` 建立 `samples_kind_finish(kind,finish)` 和 `samples_kind_removed_begin(kind,removed,begin)` 两个索引。网页本身不建索引。库超过 2048 页且缺少指定的起点索引，或一天任一类明细超过 2048 条时，不继续直接展开历史明细，保留已有判断与可见汇总。
- 运行 `python3 -B -m unittest discover -s PBHealth/Tests -p test_web_report.py -v` 检查[网页与查询计划](../test_web_report.py)。合成测试只验证读取和渲染。安装服务的非本人拒绝、手机访问、无线补传与实际大库延迟均需单独验收。

## 独立输入与查询

另建一个空目录，把同一条口述提交两次。首次返回 `accepted`，再次返回 `duplicate`。把版本改为 2 并修正数据，才会生成一条新的有效修订。并发提交不同内容但相同版本时，只有一份生效，另一份返回 `conflict`。撤回用下一版、`void=true` 和空的 `data`。撤回保留历史，原编号不能复活。它不承担彻底删除。

```sh
trial="$(mktemp -d)"
for attempt in 1 2; do
  python3 -I -B PBHealth/agent/daily.py apply --home "$trial" --now 2026-01-03T14:00:00Z <<'JSON'
{"person":"owner","day":"2026-01-03","zone":"UTC","recorded":"2026-01-03T14:00:00Z","kind":"statement","source":"owner","id":"voice-1","version":1,"data":{"meal":"lunch","tea":0.5,"cup":"other","scene":"office"}}
JSON
done
python3 -I -B PBHealth/agent/daily.py tick --home "$trial" --now 2026-01-04T08:00:00Z
python3 -I -B PBHealth/agent/daily.py query --home "$trial" --day 2026-01-03
```

`day` 表示原属日期，睡眠按醒来日，`zone` 为当地时区标识。`recorded` 为记录时间，主机另存 `received`。事后口述无需虚构发生分钟。一个编号表示同一份来源证据。多个来源用相同日期和 `meal` 关联同一餐。每次修订提交完整内容。测试中可传入 `--now`，常规运行使用主机 UTC。更多输入见[合成用例](../test_daily.py)。

| 输入 | 合成范围 |
| --- | --- |
| observation、statement、reference、measurement | 分开照片或模型观察、本人说明、器具和场景参照、独立实测。以本人实际陈述为准，计划、否定和模糊归属不产生估量。仅处理结构化字段 |
| sleep_note、stage | 自述和分期分列，午睡单列，重叠只计一次，冲突区间留空。遵循当地 18 时至次日 12 时的夜窗，以片段起点分窗 |
| plan、limits、ring | 按本人允许的时段处理候选动作。圆环未满时，查询及已核实关联手表的样本均须不超过 30 分钟，且覆盖充分。暂停、拒绝、不适、冲突、已回答或安静时段阻止联系 |
| proposal、confirmation | 目标提案与安排分开。直接确认要求匹配提案版本、当前目标版本和有效期，只能从未来日期生效。错过、重复或跳过不改目标 |

## 饮水核对

用 `python3 -B -m unittest discover -s PBHealth/Tests -p test_day_water.py -v` 复验[独立合成片段](../test_day_water.py)。原一天回放仍保留八项检查，无饮水依据时显示未知。

- `current.water` 单列快照日累计 `summary_ml`、可见明细小计 `history_ml` 和核对结果 `comparison`。旧安排若已占用编号 `water`，改从 `current["@water"]` 查询。仅比较同一天、同一时区、可分辨的记录。无明细、跨日不明或重复时段无法区分时，小计未知。明细与汇总相符只说明数值相符，不能推断已完整采集或本人已核量。
- 读取快照日期范围内的 `dietary_water` 记录。只有历史库时，使用最近 72 小时有时区的记录。保留来源、保存设备、手工标志、原时间和版本。删除标志使对应明细退出小计。日汇总按快照版本单独显示。更新与删除不写回健康库。
- 可信本机可独立输入 `kind=water`，不填餐次。`data` 包含正数 `value`、`unit=ml` 和 `evidence`。本人来源 `owner` 可填 `confirmed_by_owner`、`self_report` 或 `estimated`，实测来源 `measured` 填 `measured`，已核标签来源 `label` 填 `verified_label`。核量、普通口述、估量分列，均不与健康库或茶杯记录相加。录入者负责确认依据。未接入饮水写入队列。
- 存储沿用 `daily.sqlite3` 的版本 1。新增独立饮水编号，升级后再次读取相同时间的原快照可以补入饮水，不重写原有圆环结论。原晚跨午夜仍按醒来日，跨中午的分期只计至当地 12 时，午后部分单列。

### 升级和回退复验

在独立测试目录用旧版建立一条未结日的散步安排。保持同一判断时刻，按旧版、新版、旧版、新版依次执行 `tick`。每次从 `query` 读取当日 `timeline` 条数、待办和联系状态。无新证据时均应不变。另用有睡眠分期、已有饮水核量的目录重试。最后更正或撤回一笔记录，检查只有受影响的判断发生有效改变。没有饮水依据时允许省略 `current.water`。旧库里已存在的显示范围和历史空记录不清理。

## 服务边界与恢复

- `tick(home, now)` 只处理已有证据和到期复查，空库可正常空闲。返回的 `pending` 统计待处理安排，`ingested` 统计新接纳的非空记录，不能当作新手表样本数。首次实际运行会建库。旧库版本未知、时间无时区或数据目录权限不安全时停止。
- `snapshot.json` 使用现有 0.1 格式。空读保留未知。内容未变的包不推进有效证据的时间，较旧包不回滚判断。只读查询 `history.sqlite3` 中最近 72 小时的手表睡眠和活动明细。使用样本时区，缺失时使用可用快照的时区。两者都缺少时跳过该样本。超过窗口的补传、历史删除同步和精确旅行分窗待扩展。日汇总不等同于睡眠分期。旧格式可据达标记录取消安排，不能独自证明关联手表和完整覆盖。
- `reserve --day YYYY-MM-DD --action ID --channel CHANNEL` 先复核资料，再在同一事务预留当日机会。`delivered --day YYYY-MM-DD --action ID` 只登记有依据的送达回执。未知回执仍占用机会。重启时先查询历史，禁止人为补发。当前没有网络投递器、身份验证、自动目标提案或健康库写回。只供可信本机调用，不能把自报身份当作认证。
- 停用时停止调用任务，保留目录和数据库。复验使用新目录。服务升级或回退前先停写并按整包方案备份。未通过安装、监控、实机或授权核验时保持待验。勿把回放目录接入常规实例。
