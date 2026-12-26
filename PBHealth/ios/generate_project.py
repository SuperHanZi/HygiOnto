from pathlib import Path
import hashlib
base=Path(__file__).resolve().parent
project=base/"PBHealth.xcodeproj"
project.mkdir(exist_ok=True)
def ident(s): return hashlib.sha1(s.encode()).hexdigest()[:24].upper()
objects=[]
def add(name,body):
    i=ident(name);objects.append(f"\t\t{i} = {{ {body} }};");return i
def refs(names): return ", ".join(ident(n) for n in names)+","
swift=["Models.swift","Pairing.swift","HealthReader.swift","HealthModel.swift","PBHealthApp.swift","Bridge.swift","CheckIn.swift","Dialogue.swift","VoiceClip.swift","HubInsights.swift","TrendView.swift","Live.swift","LiveRoom.swift","CheckInView.swift","MandarinSpeech.swift"]
other=["Info.plist","PBHealth.entitlements","PrivacyInfo.xcprivacy"]
for n in swift+other:
    kind="sourcecode.swift" if n.endswith(".swift") else "text.plist.xml" if n.endswith(".plist") or n.endswith(".xcprivacy") else "text.plist.entitlements"
    add("file-"+n,f'isa = PBXFileReference; lastKnownFileType = {kind}; path = "{n}"; sourceTree = "<group>";')
for n in swift+["PrivacyInfo.xcprivacy"]:
    add("build-"+n,f'isa = PBXBuildFile; fileRef = {ident("file-"+n)};')
add("product",'isa = PBXFileReference; explicitFileType = wrapper.application; includeInIndex = 0; path = PBHealth.app; sourceTree = BUILT_PRODUCTS_DIR;')
add("source-group",f'isa = PBXGroup; children = ({refs(["file-"+n for n in swift+other])}); path = PBHealth; sourceTree = "<group>";')
add("products",f'isa = PBXGroup; children = ({refs(["product"])}); name = Products; sourceTree = "<group>";')
add("signing",'isa = PBXFileReference; lastKnownFileType = text.xcconfig; path = Signing.xcconfig; sourceTree = "<group>";')
add("main-group",f'isa = PBXGroup; children = ({refs(["source-group","products","signing"])}); sourceTree = "<group>";')
add("sources",f'isa = PBXSourcesBuildPhase; buildActionMask = 2147483647; files = ({refs(["build-"+n for n in swift])}); runOnlyForDeploymentPostprocessing = 0;')
add("resources",f'isa = PBXResourcesBuildPhase; buildActionMask = 2147483647; files = ({refs(["build-PrivacyInfo.xcprivacy"])}); runOnlyForDeploymentPostprocessing = 0;')
add("frameworks",'isa = PBXFrameworksBuildPhase; buildActionMask = 2147483647; files = (); runOnlyForDeploymentPostprocessing = 0;')
for conf in ["Debug","Release"]:
    add("proj-"+conf, f'isa = XCBuildConfiguration; baseConfigurationReference = {ident("signing")}; buildSettings = {{ CLANG_ENABLE_MODULES = YES; IPHONEOS_DEPLOYMENT_TARGET = 17.0; SDKROOT = iphoneos; SWIFT_VERSION = 5.0; }}; name = {conf};')
    debug = "SWIFT_OPTIMIZATION_LEVEL = \"-Onone\"; DEBUG_INFORMATION_FORMAT = dwarf;" if conf=="Debug" else "SWIFT_COMPILATION_MODE = wholemodule; DEBUG_INFORMATION_FORMAT = \"dwarf-with-dsym\";"
    add("target-"+conf,f'isa = XCBuildConfiguration; buildSettings = {{ CODE_SIGN_ENTITLEMENTS = PBHealth/PBHealth.entitlements; CODE_SIGN_STYLE = Automatic; GENERATE_INFOPLIST_FILE = NO; INFOPLIST_FILE = PBHealth/Info.plist; PRODUCT_BUNDLE_IDENTIFIER = org.pbhealth.personal; PRODUCT_NAME = PBHealth; TARGETED_DEVICE_FAMILY = 1; CURRENT_PROJECT_VERSION = 21; MARKETING_VERSION = 0.1.1; SWIFT_VERSION = 5.0; {debug} }}; name = {conf};')
for kind in ["proj","target"]:
    add(kind+"-configs",f'isa = XCConfigurationList; buildConfigurations = ({refs([kind+"-Debug",kind+"-Release"])}); defaultConfigurationIsVisible = 0; defaultConfigurationName = Release;')
add("native-target",f'isa = PBXNativeTarget; buildConfigurationList = {ident("target-configs")}; buildPhases = ({refs(["sources","frameworks","resources"])}); buildRules = (); dependencies = (); name = PBHealth; productName = PBHealth; productReference = {ident("product")}; productType = "com.apple.product-type.application";')
add("root",f'isa = PBXProject; attributes = {{ LastSwiftUpdateCheck = 1600; LastUpgradeCheck = 1600; TargetAttributes = {{ {ident("native-target")} = {{ CreatedOnToolsVersion = 16.0; SystemCapabilities = {{ com.apple.HealthKit = {{ enabled = 1; }}; }}; }}; }}; }}; buildConfigurationList = {ident("proj-configs")}; compatibilityVersion = "Xcode 14.0"; developmentRegion = zh_CN; hasScannedForEncodings = 0; knownRegions = (en, zh_CN, Base,); mainGroup = {ident("main-group")}; productRefGroup = {ident("products")}; projectDirPath = ""; projectRoot = ""; targets = ({refs(["native-target"])});')
(project/"project.pbxproj").write_text("// !$*UTF8*$!\n{\n\tarchiveVersion = 1;\n\tclasses = {};\n\tobjectVersion = 56;\n\tobjects = {\n"+"\n".join(objects)+"\n\t};\n\trootObject = "+ident("root")+";\n}\n")
print(project)
