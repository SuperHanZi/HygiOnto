# 三康 · 产品任务清单

摘要：按产品专题跟踪实时语音、健康本体、旧医疗资料和摄像头观察。源码、合成验证与真人验收分别记录。

## 当前优先级

1. 实时语音与健康记忆。先验证一次开启后的多轮对话、真实停顿、播报、插话和有依据的追问。见 [对话说明](../docs/product/live-conversation.md)。
2. [旧医疗资料](../docs/product/personal-health-records.md)长期按来源、时间和个人需要分批归档。优先保留原件和版本，再提取可核实字段。
3. [摄像头观察](../docs/product/observation-epic.md)独立验收。先对齐视频、日志与时间，再分别核实翻身、进食、饮茶、工作、运动。
4. 以[健康本体](../docs/product/health-ontology.md)连接资料、个人目标和后续效果。检查源数据修订、撤权和重复记录。

## 已交付与后续验证

- [实时语音 #58](https://github.com/SuperHanZi/HygiOnto/issues/58) 已有手机和 Hub 实现。试用设备完成多轮播报与插话，用户确认收到追问。保留跨设备、长停顿、环境回声和等待时间复验。
- [长期记忆 #59](https://github.com/SuperHanZi/HygiOnto/issues/59) 首步按来源和版本关联明确陈述、环境、计划与反馈。先说计划再提问时应记住计划，保留是否执行未知。使用合成数据验证跨日与纠正；不重放旧对话。
- [模型与设置 #26](https://github.com/SuperHanZi/HygiOnto/issues/26) 已支持配置、合成试连和有限自动解读。若某次日报请求不可用，人工重试相同摘要的入口仍待实现。此限制与即时对话分别跟踪。
- 病历、疫苗、用药和摄像头属于持续管理的需求。以上条目保留独立状态，合并代码不代表全部需求完成。

## 议题索引

以 GitHub 上每项的当前状态与验收清单为准。每轮同步先核对已登记的长期需求和未纳入当前里程碑的 Epic，再选择交付批次。旧编号继续复用。

### 实时对话与长期记忆

- [#58 · 实时语音对话 · 自然停顿、打断和主动追问](https://github.com/SuperHanZi/HygiOnto/issues/58)
- [#59 · 健康本体与长期记忆 · 跨日事实、约定和随访](https://github.com/SuperHanZi/HygiOnto/issues/59)

### 个人健康档案

- [#5 · 个人健康档案 · 病历、疫苗与用药](https://github.com/SuperHanZi/HygiOnto/issues/5)
- [#60 · 旧病历与体检报告 · 纸质扫描、跨系统电子导入](https://github.com/SuperHanZi/HygiOnto/issues/60)
- [#61 · 疫苗接种史 · 历史凭证逐剂归档](https://github.com/SuperHanZi/HygiOnto/issues/61)
- [#62 · 历史用药 · 处方、取药与实际服用分开](https://github.com/SuperHanZi/HygiOnto/issues/62)

### 增强观察能力

- [#6 · 增强观察能力 · 从观察到行动复盘](https://github.com/SuperHanZi/HygiOnto/issues/6)
- [#57 · 摄像头接入、事件日志对时与历史回放](https://github.com/SuperHanZi/HygiOnto/issues/57)
- [#54 · 夜间翻身观察与 Apple Watch 睡眠分期对照](https://github.com/SuperHanZi/HygiOnto/issues/54)
- [#55 · 白天观察吃饭与喝茶，区分看见和实际摄入](https://github.com/SuperHanZi/HygiOnto/issues/55)
- [#56 · 白天观察工作、久坐与锻炼，联合设备记录复盘](https://github.com/SuperHanZi/HygiOnto/issues/56)

### 首版专题

- [#7 · L4 E1 · 主机服务与平台适配](https://github.com/SuperHanZi/HygiOnto/issues/7)
- [#8 · L4 E2 · 健康本体与授权](https://github.com/SuperHanZi/HygiOnto/issues/8)
- [#9 · L4 E3 · iPhone 与 Apple Watch](https://github.com/SuperHanZi/HygiOnto/issues/9)
- [#10 · L4 E5 · 日常自主决策与复盘](https://github.com/SuperHanZi/HygiOnto/issues/10)
- [#11 · L4 E6 · 模型与对话入口](https://github.com/SuperHanZi/HygiOnto/issues/11)
- [#12 · L4 E7 · 吃到位与健康写回](https://github.com/SuperHanZi/HygiOnto/issues/12)
- [#13 · L4 E8 · 正式打包与 Beszel 监控](https://github.com/SuperHanZi/HygiOnto/issues/13)
- [#14 · L4 E9 · 首版交付与独立验收](https://github.com/SuperHanZi/HygiOnto/issues/14)

### 首版交付项

- [#2 · 接入 Apple Watch、健康与健身，验证三康数据的只读获取与复查](https://github.com/SuperHanZi/HygiOnto/issues/2)
- [#15 · L4-01 · 让服务和数据库脱离开发机](https://github.com/SuperHanZi/HygiOnto/issues/15)
- [#16 · L4-05 · 定下同一事件、不同证据和有效版本](https://github.com/SuperHanZi/HygiOnto/issues/16)
- [#17 · L4-06 · 本人账号与各入口分项授权](https://github.com/SuperHanZi/HygiOnto/issues/17)
- [#18 · L4-04 · 私网网页看板和暂停恢复](https://github.com/SuperHanZi/HygiOnto/issues/18)
- [#19 · L4-09 · iPhone 安装、升级与三康首页](https://github.com/SuperHanZi/HygiOnto/issues/19)
- [#20 · L4-10 · 让 iPhone 安全配对自己的主机](https://github.com/SuperHanZi/HygiOnto/issues/20)
- [#21 · L4-13 · 核对当天的锻炼圆环](https://github.com/SuperHanZi/HygiOnto/issues/21)
- [#22 · L4-14 · 把迟到的睡眠分期归回原晚](https://github.com/SuperHanZi/HygiOnto/issues/22)
- [#23 · L4-17 · 本人定目标，三康只调整安排](https://github.com/SuperHanZi/HygiOnto/issues/23)
- [#24 · L4-18 · 行动前重查，够了就撤销](https://github.com/SuperHanZi/HygiOnto/issues/24)
- [#25 · L4-19 · 所有入口共用每天一次主动联系](https://github.com/SuperHanZi/HygiOnto/issues/25)
- [#26 · L4-21 · 首次配置自己的模型和密钥](https://github.com/SuperHanZi/HygiOnto/issues/26)
- [#27 · L4-22 · 把一句话拆成可核实的事实](https://github.com/SuperHanZi/HygiOnto/issues/27)
- [#28 · L4-23 · 只用手机说、听、看、改](https://github.com/SuperHanZi/HygiOnto/issues/28)
- [#29 · L4-26 · 后摄随拍，自动截取并识别](https://github.com/SuperHanZi/HygiOnto/issues/29)
- [#30 · L4-27 · 按餐归并，随证据修订估量](https://github.com/SuperHanZi/HygiOnto/issues/30)
- [#31 · L4-30 · 建立可重复执行的打包流程](https://github.com/SuperHanZi/HygiOnto/issues/31)
- [#32 · L4-02 · Ubuntu 独立安装与恢复](https://github.com/SuperHanZi/HygiOnto/issues/32)
- [#33 · L4-12 · 锁屏、离线、重启后的自动补传](https://github.com/SuperHanZi/HygiOnto/issues/33)
- [#34 · L4-31 · 给三康增加可独立探测的运行状态](https://github.com/SuperHanZi/HygiOnto/issues/34)
- [#35 · L4-32 · 产出完整 Ubuntu 部署包并空机安装](https://github.com/SuperHanZi/HygiOnto/issues/35)
- [#36 · L4-33 · 在 Ubuntu 本机用 Beszel 实测故障和恢复](https://github.com/SuperHanZi/HygiOnto/issues/36)
- [#37 · L4-34 · 首场演示 · Ubuntu 从早到晚办完三件事](https://github.com/SuperHanZi/HygiOnto/issues/37)
- [#38 · L4-03 · Windows 独立安装与恢复](https://github.com/SuperHanZi/HygiOnto/issues/38)
- [#39 · L4-35 · 第二场演示 · Windows 独立打包安装并复演](https://github.com/SuperHanZi/HygiOnto/issues/39)
- [#40 · L4-07 · 本人导出、删除与离线副本清除](https://github.com/SuperHanZi/HygiOnto/issues/40)
- [#41 · L4-08 · 验证家用与医院来源能逐项扩展](https://github.com/SuperHanZi/HygiOnto/issues/41)
- [#42 · L4-15 · 分清运动量、参与次数和场景](https://github.com/SuperHanZi/HygiOnto/issues/42)
- [#43 · L4-16 · 力量表现只作同条件比较，不适即停](https://github.com/SuperHanZi/HygiOnto/issues/43)
- [#44 · L4-20 · 复查承诺，周或双周一起调整](https://github.com/SuperHanZi/HygiOnto/issues/44)
- [#45 · L4-24 · 网页独立完成文字和语音对话](https://github.com/SuperHanZi/HygiOnto/issues/45)
- [#46 · L4-25 · 两个主智能体按权限接续同一件事](https://github.com/SuperHanZi/HygiOnto/issues/46)
- [#47 · L4-28 · 三种摄入各自授权，写回后按原事件读取](https://github.com/SuperHanZi/HygiOnto/issues/47)
- [#48 · L4-29 · 两套模型分别验收餐食识别](https://github.com/SuperHanZi/HygiOnto/issues/48)
- [#49 · L4-36 · 回放 28 天并核完所有适用场景](https://github.com/SuperHanZi/HygiOnto/issues/49)
- [#50 · L4-37 · 两套完整候选包无人指导首次使用](https://github.com/SuperHanZi/HygiOnto/issues/50)
- [#51 · L4-38 · 逐平台核实真实设备、对话与三类读写](https://github.com/SuperHanZi/HygiOnto/issues/51)
- [#52 · L4-39 · 每套连续 14 个自然日验证自主管理](https://github.com/SuperHanZi/HygiOnto/issues/52)
- [#53 · L4-40 · 核准三份单页和逐项交付结论](https://github.com/SuperHanZi/HygiOnto/issues/53)

### 其他产品需求

- [#1 · 设计 HygiOnto · 生活三康的项目 Logo](https://github.com/SuperHanZi/HygiOnto/issues/1)
- [#3 · 根据生活、工作和学习状态实时调整音乐与背景音乐，优先接入 YouTube Music](https://github.com/SuperHanZi/HygiOnto/issues/3)
