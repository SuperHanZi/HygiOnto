// swift-tools-version: 5.9
import PackageDescription
let package = Package(name: "PBHealthCore",
    platforms: [.macOS(.v14)],
    products: [.library(name: "PBHealthCore", targets: ["PBHealthCore"])],
    targets: [
        .target(name: "PBHealthCore", path:"ios/PBHealth",
                exclude:["HealthReader.swift","HealthModel.swift","PBHealthApp.swift","Bridge.swift","CheckInView.swift","MandarinSpeech.swift","TrendView.swift","LiveRoom.swift",
                         "Info.plist","PBHealth.entitlements","PrivacyInfo.xcprivacy"], sources:["Models.swift","Pairing.swift","CheckIn.swift","Dialogue.swift","VoiceClip.swift","HubInsights.swift","Live.swift"]),
        .testTarget(name:"PBHealthCoreTests",dependencies:["PBHealthCore"],path:"Tests/PBHealthCoreTests")
    ])
