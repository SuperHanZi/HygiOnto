# HygiOnto · 生活三康

摘要：HygiOnto 把健康女神 Hygieia 与本体 Ontology 连在一起。我们希望智能体能理清吃、睡、走的日常记录，让人少操心，多些时间走进自然。

[中文](#中文) · [English](#english)

[手机 App 源码 · iOS source](PBHealth/ios/PBHealth) · [Xcode 工程](PBHealth/ios/PBHealth.xcodeproj) · [三康 Hub](PBHealth/agent) · [编译与安装 · Build](PBHealth/README.md) · [任务清单 · Backlog](PBHealth/BACKLOG.md)

首版为开发试用，使用自己的 Apple 签名、私人主机和模型服务。开源代码采用 [Apache 2.0](LICENSE)。

This developer preview includes the iPhone app and the self-hosted Hub. Bring your own signing identity, private host and model configuration.

[产品手册](docs/product/quick-start.md) · [产品介绍](docs/product/product-overview.md) · [销售手册](docs/product/sales-guide.md) · [首版规格草案](docs/superpowers/specs/2026-12-25-hygionto-daily-management-design.md)

## 中文

### 为什么叫 HygiOnto

2026 年 12 月 15 日（北京时间），我们给项目起了一个新名字。从 [Hygieia 和 Ontology](https://github.com/SuperHanZi/HygiOnto/issues/1) 各取前四个字母，**Hygi + Onto** 就成了 **HygiOnto**。前半个词说的是我们想守护什么，后半个词说的是智能体怎样理解日常生活。

**Hygi** 取自 [Hygieia（Ὑγίεια）](https://collection.sciencemuseumgroup.org.uk/people/cp97864/hygeia)。在希腊神话中，她是医神 Asclepius 的女儿，也是健康的化身。古代[《希波克拉底誓言》](https://www.nlm.nih.gov/hmd/topics/greek-medicine/index.html)开篇就提到了她和她的姐妹 Panacea。英语里的 [hygiene（卫生、保健）](https://www.etymonline.com/word/hygiene) 与她的名字同源。选她的名字，是因为我们相信，照顾好自己可以从吃好一顿饭、睡个好觉、出门走走开始。

**Onto** 取自 [Ontology（存在论）](https://en.wikisource.org/wiki/1911_Encyclop%C3%A6dia_Britannica/Ontology)。这个词的希腊语词根分别与「存在」和「论述」有关。哲学中的存在论探究哪些事物存在，以及存在意味着什么。在知识工程中，[本体](https://www.w3.org/TR/owl-overview/)用来描述一个领域里的实体、属性和关系。比如，一次散步有开始和结束时间，手机和手表可以各自留下记录。两条记录可能说的是同一次散步。

### 生活三康

> 智能体去工作，人回到大自然。

我们的[产品北极星](docs/product/north-star.md)是让人**吃好、睡好、走够量、心情好**。早期我们用「食对位、睡到点、走够里」描述这三件事。首版首页定为**吃到位、睡够时、练够力**。「走够里」归入「练够力」，和登山、球类、力量训练放在一起。

**允许模糊、逐渐精准。** 一句「中午喝了一杯茶」就值得记下。等有了可靠的参照，三康可以估量。后来发现那天用的是另一只杯子，就撤回不合适的估计，保留你说过的事实。详见[个人健康本体](docs/product/health-ontology.md)。

**差了 200 米，谁来查？** 假设晚饭后，你沿着河边散步，顺便和同事通了个电话。回家后，原应用显示走了 5.2 公里，三康按当天的记录重算是 5.0 公里。

按我们的[开发哲学](docs/product/development-philosophy.md)，你应该只需要一个入口。打开三康就能看今天的吃、睡、走。看到散步这一项写着 5.0 公里，想知道怎么算的，在这里就能追问。即使你没打开三康，智能体也应该在后台核对两份记录覆盖的时段。

如果查不清差在哪儿，原因就保留为未知。有一段没记录，也不能算作走了零米。等有了新证据，智能体再悄悄修正当天的记录。你不用补录，不会收到提醒，更不用为了这 200 米再出门绕一圈。**够了就好。**

长远看，我们会结合个人历史、医学研究和实际反馈来修正判断。衡量三康有没有用，要看人是不是越来越少为健康管理操心，身体状态越来越好，工作也照常推进。

## English

### How HygiOnto got its name

On December 15, 2026 (Beijing time), we coined **HygiOnto** by combining the first four letters of each of two words, [Hygieia and Ontology](https://github.com/SuperHanZi/HygiOnto/issues/1). **Hygi** names what we want to protect. **Onto** points to how a software agent can make sense of everyday life.

**Hygi** comes from [Hygieia (Ὑγίεια)](https://collection.sciencemuseumgroup.org.uk/people/cp97864/hygeia), the daughter of Asclepius, the Greek god of medicine. She personified health. The ancient [Hippocratic Oath](https://www.nlm.nih.gov/hmd/topics/greek-medicine/index.html) opens by invoking her and her sister Panacea, among others. Her name and the English word [hygiene](https://www.etymonline.com/word/hygiene) share a Greek root. For us, Hygieia brings to mind the everyday ways we look after ourselves, one meal, one good night’s sleep, one walk at a time.

**Onto** comes from [ontology](https://en.wikisource.org/wiki/1911_Encyclop%C3%A6dia_Britannica/Ontology), whose Greek roots refer to being and discourse. In philosophy, ontology asks what exists and what it means to be. In knowledge engineering, [an ontology](https://www.w3.org/TR/owl-overview/) describes the entities in a domain, their properties and the relationships between them. A walk, for instance, has a start time and an end time. Your phone and your watch might each record it. Two records can describe a single walk.

### Three everyday habits

Our [vision](docs/product/north-star.md) is for agents to take on work so people have more time to spend in nature. We want people to eat well, sleep well, walk enough and feel good. The Chinese name **生活三康** points to three habits that can help us get there.

Our earlier wording was 食对位, 睡到点 and 走够里. The first release is designed around three sections.

- **吃到位** — Eat what suits your needs.
- **睡够时** — Get enough sleep.
- **练够力** — Get enough exercise. Walking (走够里) sits alongside hiking, sports and strength training.

**Start with what you know. Refine it as you learn.** “I had a cup of tea at lunch” is worth remembering on its own. HygiOnto can estimate the volume once it has a useful reference. If you later mention using a different cup, it should withdraw the estimate and keep the original observation. See the [personal health ontology](docs/product/health-ontology.md).

**Who should sort out the extra 200 metres?** Imagine taking a work call as you walk along the river after dinner. By the time you get home, one app puts the walk at 5.2 km. HygiOnto calculates 5.0 km from the day’s records.

Here’s how we want that evening to play out. Our [design principles](docs/product/development-philosophy.md) call for one place to check your meals, sleep and walks. You’d see 5.0 km there and could ask how the distance was calculated. Even if you never open the app, the agent should check which parts of the walk each record covers.

If the agent can’t explain the difference, the cause stays unknown. A gap in the record doesn’t mean you walked zero metres. When new evidence comes in, the agent should quietly update that day’s entry. No alerts, no forms to fill in, no extra lap around the block to make up those 200 metres. **Once you’ve walked enough, you’re done.**

Over time, we aim to refine those judgments using personal history, medical research and feedback. The real test is whether people spend less time managing their health, feel healthier and keep their work on track.
