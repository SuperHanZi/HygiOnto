# 生活三康 · 开源健康管理产品调研

摘要：HealthMes 最接近三康的行动复盘。建议优先借鉴睡眠证据、写入后核对和误提醒测试，用减少打扰及长期改善评价产品。

2026-12-24 · 公开资料与源码审阅 · 未运行第三方客户端，未提供个人数据

## 判断依据

按[产品北极星](north-star.md)和[开发哲学](development-philosophy.md)，我们关心人能否少操心、能否回到自然生活，以及效果可否长期检验。逐项找采集、证据、判断、行动、健康写回和复盘的代码或测试。没有找到一套在这些环节都给出可验证实现的项目。这里的空白表示本轮未证实，不能当作独创性证明。

## 值得借鉴的实现

| 项目和仓库许可证 | 有什么证据 | 三康可采用的做法与限制 |
| --- | --- | --- |
| [HealthMes](https://github.com/NomaDamas/healthmes-agent) · [AGPL-3.0](https://github.com/NomaDamas/healthmes-agent/blob/main/LICENSE) | [健康读取](https://github.com/NomaDamas/healthmes-agent/blob/main/apps/ios-companion/Sources/App/HealthKitSyncManager.swift#L121-L133)、[营养值、区间、未知](https://github.com/NomaDamas/healthmes-agent/blob/main/healthmes/nutrition/schema.py#L35-L70)、[行动状态](https://github.com/NomaDamas/healthmes-agent/blob/main/healthmes/decision/contracts.py#L278-L340)、[静默与频次限制](https://github.com/NomaDamas/healthmes-agent/blob/main/healthmes/engine/triggers.py#L1721-L1764)、[周报](https://github.com/NomaDamas/healthmes-agent/blob/main/healthmes/api/reports.py#L204-L216) | 最接近目标。借鉴低打扰决策和记录链。还需独立核实行动执行、删除传播、双周复盘及写回 |
| [Apple Health AI Bridge](https://github.com/roian6/apple-health-ai-bridge) · [Apache-2.0](https://github.com/roian6/apple-health-ai-bridge/blob/main/LICENSE) | [睡眠证据](https://github.com/roian6/apple-health-ai-bridge/blob/main/src/health_bridge/queries/sleep_evidence.py#L28-L82)、[跨午夜测试](https://github.com/roian6/apple-health-ai-bridge/blob/main/tests/queries/test_sleep_report.py#L96-L271)、[两周合成演示](https://github.com/roian6/apple-health-ai-bridge/blob/main/docs/examples/weekly-review.md) | 借睡眠可见时段与空白处理。演示只验证查询。避免沿用[空步数回退成零](https://github.com/roian6/apple-health-ai-bridge/blob/main/ios/HealthBridgeCompanion/Sources/HealthBridgeCompanionCore/HealthKitStepCountReader.swift#L192-L200) |
| [OpenIntake](https://github.com/Eason556-dev/openintake) · [MIT](https://github.com/Eason556-dev/openintake/blob/main/LICENSE) | [按事件写入并读回](https://github.com/Eason556-dev/openintake/blob/main/App/HealthWriter.swift#L42-L70)、[核对唯一记录与来源](https://github.com/Eason556-dev/openintake/blob/main/Sources/IntakeCore/HealthVerification.swift#L26-L36)、[反例](https://github.com/Eason556-dev/openintake/blob/main/Tests/IntakeCoreTests/HealthVerificationTests.swift) | 逐项检验同步标识、时间、值、来源与数量。必须另证实际摄入及本人归属 |
| [fitdash](https://github.com/pranshavpatel/fitbit-mcp) · [MIT](https://github.com/pranshavpatel/fitbit-mcp/blob/main/LICENSE) | [目标和缺失日](https://github.com/pranshavpatel/fitbit-mcp/blob/main/.claude/skills/stats/scripts/data.py#L734-L791)、[估算标记](https://github.com/pranshavpatel/fitbit-mcp/blob/main/.claude/skills/stats/scripts/food.py#L93-L105)、[误催评测](https://github.com/pranshavpatel/fitbit-mcp/blob/main/.claude/skills/stats/evals/checks.py#L187-L247) | 数据端是 Google Health 与 Fitbit。可把虚构数值、半日误催等反例改为产品运行时检查 |
| [Open Health Sync](https://github.com/soma-intelligence/open-health-sync) · [AGPL-3.0-only](https://github.com/soma-intelligence/open-health-sync/blob/main/README.md#L74-L81) | [人工输入三态](https://github.com/soma-intelligence/open-health-sync/blob/main/connectors/applehealth/provenance_test.go#L51-L67)、[跨日睡眠](https://github.com/soma-intelligence/open-health-sync/blob/main/internal/etl/sleep_sessionize.go#L17-L36)、[迟到数据重算](https://github.com/soma-intelligence/open-health-sync/blob/main/internal/etl/daily.go#L19-L35) | 借来源和更正处理。不同设备分时互补时，取最大日总量可能漏掉一段 |
| [Open Wearables](https://github.com/the-momentum/open-wearables) · [MIT](https://github.com/the-momentum/open-wearables/blob/main/LICENSE) | [按写入方整理睡眠](https://github.com/the-momentum/open-wearables/blob/main/backend/app/services/sdk/sleep_service.py#L348-L386)、[餐次](https://github.com/the-momentum/open-wearables/blob/main/backend/app/models/meal_details.py)、[智能体查询](https://github.com/the-momentum/open-wearables/blob/main/mcp/app/tools/sleep.py#L17-L42) | 多设备接入可参考。审视[仅有卧床时的行为](https://github.com/the-momentum/open-wearables/blob/main/backend/tests/services/test_sleep_service.py#L340-L372)，三康保留卧床与睡眠区别 |
| [Stanford HealthGPT](https://github.com/StanfordBDHG/HealthGPT) · [MIT](https://github.com/StanfordBDHG/HealthGPT/blob/main/LICENSE.md) | [本机、局域网及远端选项](https://github.com/StanfordBDHG/HealthGPT/blob/main/HealthGPT/HealthGPTAppDelegate.swift#L27-L31)、[14 天问答上下文](https://github.com/StanfordBDHG/HealthGPT/blob/main/HealthGPT/HealthGPT/PromptGenerator.swift#L21-L48) | 借同入口追问。保留真零和分钟精度。自动回顾还需要触发、复查和结果记录 |

[Open mHealth 的来源字段](https://github.com/openmhealth/schemas/blob/main/schema/omh/header-1.2.json#L33-L64)可参考。[项目说明](https://github.com/openmhealth/schemas/blob/main/README.md#L7-L10)指出部分规范已由 IEEE 1752.1 接替。引入标准前应再核适用版本。[SparkyFitness](https://github.com/CodeWithCJ/SparkyFitness/blob/main/LICENSE)、[HiMe](https://github.com/thinkwee/HiMe/blob/main/LICENSE) 的使用范围有限制，单列作可读源码的对照。以上链接指向可变化的分支。本文只提炼思路，未复制代码或引入依赖。实际引入前复核具体提交及许可。

## 三康应优先验证什么

1. **换设备也不误判。** 给同一人安排两段相同生活、不同手表和不同写入应用的合成历史。区分[保存设备](https://developer.apple.com/documentation/healthkit/hksourcerevision/producttype)、[测量设备](https://developer.apple.com/documentation/healthkit/hkobject/device)和本人回忆。测试同步延迟、同日重复、撤权、真零和空白。采集与统计阶段断开模型，验收模型调用、重复计入和把未知写成零的次数均为零。[Apple 授权说明](https://developer.apple.com/documentation/healthkit/authorizing-access-to-health-data)解释了为何空读不能证明拒绝授权。
2. **一次饮茶能回查。** 用倒出、闻香、分给别人、洒漏、本人饮用和看不清六类情境，观察阶段不写入。在隔离的授权测试中，同一摄入重放十次只保留一份。时间更正后核对新版本。用户已删除时不补写。缺少含量证据时咖啡因仍未知。
3. **够了就好，长期可复查。** 用 28 天合成数据做四次周回顾和两次双周回顾。分开看当天运动量与特定动作的能力。已达目标、覆盖不足时误催为零。可选行动最多一项，逐项区分选择、执行和结果。与普通提醒比较每周主动打扰次数、用户操作时间、有效日达标率和主观感受，同时报告缺失天数。

这些是实验设计。只有真实生活验证后，才评估是否省心、是否有效。详见[健康本体草案](health-ontology.md)和[观察任务](observation-epic.md)。
