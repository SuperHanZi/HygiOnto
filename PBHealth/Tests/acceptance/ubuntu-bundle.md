# 三康 Ubuntu 试验包独立复验

摘要：锁定服务、日常和模型三份提交。分别核对安装件、隔离回放及真实 Ubuntu 服务。本表不代表已通过现场验收。

## 构建与校验

在干净的服务克隆根目录执行。使用三个固定提交 ID 和相应 Git 工作区中 agent 目录的绝对路径。构建只读取指定提交列出的文件。合并后的单一仓库也可将三个目录设为相同位置。模型模块使用独立开关，候选验收需明确指定。若只测安装器，用 `--sample` 替代两组外部输入，且版本必须含 `~dev`。

```sh
python3.12 -B PBHealth/packaging/release/build.py --version "$version" \
  --revision "$service_commit" --arch amd64 --phone-build "$phone_build" \
  --day-agent "$day_agent" --day-revision "$day_commit" \
  --model-agent "$model_agent" --model-revision "$model_commit" --output "$dest"
```

保留 .deb、同名 .json 构建记录及 .sha256。用已知可信摘要校验，切勿把同一来源的文件和校验值作为签名。以下检查比对所有文件、脚本及版本，启动隔离实例，核对回放、暂停重启、恢复和 92 秒的任务停滞。去掉 `--stall` 并改用 `--exercise` 可缩短为无停滞检查。只检查文件时省略两个选项。

```sh
python3.12 -B PBHealth/packaging/release/verify.py "$deb" --expect "$trusted_sha256" --stall
```

## 现场记录

按照[包内说明](../../packaging/ubuntu/README.md)和[探测手册](../../packaging/monitoring/probes.md)复验。需要隔离的 Ubuntu 24.04 amd64、独立验证员和本机监控读数。每行登记系统版本、包摘要、执行时间、实际结果、证据位置和通过或待验结论。

| 验收点 | 要核对的证据 |
| --- | --- |
| 新装 | 空白系统仅凭 apt 安装件与系统软件源，核对 Python 3.12、服务账户、目录权限、自动启动和实际版本 |
| 断开开发机 | 主机重启后自行运行，三项 HTTP 探测恢复，不依赖桌面登录 |
| 合成回放 | 先查回放凭据，再比较暂停、重启、恢复后的历史、目标、待办、已发送记录 |
| 监控 | 核对无手机数据、工作停滞、服务停机和恢复。保留实际 Beszel 采集时间 |
| 升级与回退 | 验证旧包升级、控制性失败、恢复旧包。确认数据和权限不变，没有补发 |
| 停用与卸载 | 卸载后端口关闭，数据目录、所有权及证据仍在，再安装可用 |
| 真机 | 配对身份、旧凭据拒绝、手表新增样本与复查均需独立授权和现场证据 |

## 升级前先验数据兼容

将两个已核对的本地安装件及可信摘要交给以下程序。程序在临时目录中依次运行旧版、新版、旧版和新版。同一份合成资料含历史记录、确认目标、待办和一份投递结果未知的回执。每轮检查服务确认的任务数、数据库结构完整性及逐行内容。该检查只验已解包的程序，系统安装与回退仍按现场记录单执行。

```sh
python3.12 -I -B PBHealth/Tests/acceptance/ubuntu_upgrade.py \
  "$old_deb" "$old_sha256" "$new_deb" "$new_sha256"
```

## 无网络验收

在 `verify.py` 中使用 `--offline`，可以核对安装件及其合成日报、饮水和默认本地模型状态。在 `ubuntu_upgrade.py` 中使用 `--offline`，只调用包内目录初始化和日常处理检查存储兼容。此模式不启动网络监听，也不代表系统服务或手机配对验收通过。

第五版的模拟请求可在仓库根独立执行。测试将请求送入内存中的处理程序，使用合成凭据。覆盖 HTTPS 路由的授权边界、日期选择、跨站拒绝、禁止缓存、后台重传与历史增量、独立回读及回读失败。证书和实际客户端访问另验。

```sh
python3.12 -I -B -m unittest discover -s PBHealth/Tests -p test_private_web.py
```
