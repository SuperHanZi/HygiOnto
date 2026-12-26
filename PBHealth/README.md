# 三康 iPhone 与三康 Hub

摘要：从同一源码树构建 SwiftUI 手机应用和 Python 私人主机。支持 HealthKit、个人趋势、口述和实时语音对话。项目处于开发验证阶段。

[实时对话](../docs/product/live-conversation.md) · [产品任务](BACKLOG.md) · [主机部署](packaging/ubuntu/README.md) · [模型配置](Tests/model-provider.md) · [监控](packaging/monitoring/probes.md)

## iPhone

在装有 Xcode 的 Mac 上打开 [PBHealth.xcodeproj](ios/PBHealth.xcodeproj)，使用 PBHealth scheme，最低部署目标 iOS 17。用自己的开发团队、App 标识和支持 HealthKit 的描述文件进行设备签名。若修改标识，同步更新后台任务标识、工程生成器和部署脚本。不要提交个人签名设置。

在本目录验证核心逻辑和模拟器编译。

```sh
swift test
xcodebuild -project ios/PBHealth.xcodeproj -scheme PBHealth -configuration Debug -destination 'generic/platform=iOS Simulator' CODE_SIGNING_ALLOWED=NO build
```

手机与个人 Hub 的完整配对需要独立的私网证书、收件与事件凭据和受信任的本地交付。详见[配对验证](Tests/acceptance/ios-pairing.md)。基础快照授权不包含实时对话。开发工具中的 PilotMac、PilotPhone、示例网段和机型是本地试验模板，部署前须按自己的设备配置。仅在可信的私人主机上使用。没有预装账号或通用密钥。

## Ubuntu 24.04 amd64

在此目录运行 Python 3.12 测试和打包。部分兼容性测试需要可选的 cryptography 库。构建脚本读取已提交的源码，使用独立输出目录。

```sh
python3.12 -B -m unittest discover -s Tests
rev=$(git rev-parse HEAD)
python3.12 -B packaging/release/build.py --version '0.1.1~l4.16' --revision "$rev" --phone-build 21 --model-agent agent --model-revision "$rev" --output .local-build/ubuntu
```

先核验安装件，再按[一页入门](packaging/ubuntu/START-HERE.md)检查服务、回放合成数据。实际配对和模型接入另行配置。仅授权后才发送健康资料。实时模式会持续收音并按轮送交文字与原声，请在私密场所主动开启并在使用后结束。模型可使用获准的文字和必要摘要，原声留在私人主机。请勿把真实语音、病历、健康记录、凭据或服务器日志作为 issue 附件。

自动化测试使用合成数据。无线安装、实际健康数据读取、声学回声、环境噪声和对话延迟需要单独真机核对。三康用于日常健康管理，不提供疾病诊断、处方或紧急监护。
