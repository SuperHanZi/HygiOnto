import Foundation
import Combine
import UIKit
import Security

enum BridgeError: LocalizedError {
    case badURL, badToken, keychain, httpError(Int), staleConfig, pairing
    var errorDescription: String? {
        switch self {
        case .badURL: return "请输入 HTTPS 同步地址，路径为 /v1/snapshot，不含账户、查询参数或片段。"
        case .badToken: return "写入令牌至少需要 32 个 ASCII 可打印非空白字符。"
        case .keychain: return "无法保存或读取同步令牌。"
        case .httpError(let code): return "同步服务器返回 HTTP \(code)。"
        case .staleConfig: return "同步配置已关闭或改变。"
        case .pairing: return "未找到有效的 PilotMac 配对文件。请通过 USB 重新配对。"
        }
    }
}

struct PrivatePairing: Codable {
    static let endpoint = OwnerTransfer.sourceEndpoint
    let token: String
    let rootDER: Data
    static var file: URL {
        URL.cachesDirectory.appendingPathComponent("PBHealth-pairing.json")
    }
    static func load(_ data: Data) throws -> Self {
        guard data.count < 8192,
              let fields=try? JSONSerialization.jsonObject(with:data) as? [String:Any],
              Set(fields.keys)==["token","rootDER"], let pair = try? JSONDecoder().decode(Self.self, from:data),
              pair.token.utf8.count == 64,
              pair.token.utf8.allSatisfy({ (33...126).contains($0) }),
              SecCertificateCreateWithData(nil, pair.rootDER as CFData) != nil
        else { throw BridgeError.pairing }
        return pair
    }
}

@MainActor
final class Bridge: ObservableObject {
    private static let bindingKey="PBHealth.snapshotBinding"
    private var binding: SnapshotBinding?
    @Published private(set) var endpoint: String
    var snapshotOnly: Bool { binding != nil }
    private var ownerID: UUID?
    private static let ownerAddress="PBHealth.ownerAddress"
    private static let blockedKey="PBHealth.ownerTransferBlocked"
    private var blocked=UserDefaults.standard.bool(forKey:Bridge.blockedKey)
    var ownerHost: Bool { ownerID != nil }
    private var legacyHost: Bool { binding == nil && !ownerHost && endpoint == PrivatePairing.endpoint }
    var historyHost: Bool { !blocked && !paused && (legacyHost || ownerHost) }
    var canWriteBack: Bool { !blocked && !ownerHost && !snapshotOnly }
    var hostName:String { ownerHost ? "三康 Hub" : "PilotMac" }
    var transferFailure:String? { blocked ? message : nil }
    @Published private(set) var sendFailed = false
    var needsAttention: Bool { blocked || paused || (enabled && sendFailed) }

    init() {
        let prefs=UserDefaults.standard
        if let id=prefs.string(forKey:OwnerTransfer.activeKey),let uuid=UUID(uuidString:id) {
            ownerID=uuid
            endpoint=prefs.string(forKey:Self.ownerAddress) ?? ""
        } else if let data=prefs.data(forKey:Self.bindingKey) {
            let saved=try? JSONDecoder().decode(SnapshotBinding.self,from:data)
            binding=saved
            endpoint=saved?.endpoint ?? ""
        } else {
            endpoint=prefs.string(forKey:"PBHealth.bridgeURL") ?? ""
        }
        if !endpoint.isEmpty {
            message = paused ? "已暂停发送，请解锁并重试关闭同步。" : "已配置，等待同步"
        }
        bootstrapTransfer()
    }
    @Published private(set) var message: String = "未启用"
    private let service = "com.pbhealth.bridge"
    private let account = "write-token"
    private var active: Task<(Data,URLResponse),Error>?
    private(set) var generation = 0
    private var retryKey: String { ownerID.map(OwnerTransfer.pendingKey) ?? "PBHealth.pairedSnapshotPending" }
    var onQueueChange:(()->Void)?
    var onDisconnect:(()->Void)?
    private(set) var retryDisposition=CachePlan.Retry.later
    private var queueRevision=0
    var transferring:Bool { active != nil }
    private var heldKey:String { retryKey+".held" }
    var pendingSnapshot: Bool {
        historyHost && UserDefaults.standard.string(forKey:retryKey) != nil
    }
    func cacheAction(saved:Date?) -> SyncAction {
        SyncAction.cached(paired:historyHost && !UserDefaults.standard.bool(forKey:heldKey),pending:UserDefaults.standard.string(forKey:retryKey),saved:saved)
    }
    func syncAction(saved:Date?) -> SyncAction {
        SyncAction.choose(readable:UIApplication.shared.isProtectedDataAvailable,
                          paired:historyHost,
                          pending:UserDefaults.standard.string(forKey:retryKey),saved:saved)
    }
    var enabled: Bool { !endpoint.isEmpty }
    private var key: [String:Any] { [kSecClass as String:kSecClassGenericPassword,
        kSecAttrService as String:service,kSecAttrAccount as String:account] }
    private func validated(_ input:String) throws -> URL {
        guard let parts = URLComponents(string:input),parts.scheme?.lowercased() == "https",
              let host = parts.host,!host.isEmpty,parts.user == nil,parts.password == nil,
              parts.query == nil,parts.fragment == nil,parts.path == "/v1/snapshot",
              let url = parts.url else { throw BridgeError.badURL }
        return url
    }
    private func scopedKey(_ account: String) -> [String:Any] {
        var query=key
        query[kSecAttrAccount as String]=account
        return query
    }

    // SecItemAdd is atomic. Never delete consumed identifiers on disconnect.
    private func addOnce(_ account:String, data:Data) throws {
        var attributes=scopedKey(account)
        attributes[kSecValueData as String]=data
        attributes[kSecAttrAccessible as String]=kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
        let status=SecItemAdd(attributes as CFDictionary,nil)
        if status==errSecDuplicateItem { throw PairingFailure.replay }
        guard status==errSecSuccess else { throw BridgeError.keychain }
    }

    func accept(_ invitation:SnapshotPairing, expectedAddress:String) throws {
        guard !enabled, binding==nil else { throw BridgeError.staleConfig }
        let confirmed=try invitation.confirm(expectedAddress:expectedAddress,now:Date()) { id in
            try addOnce("used-"+id.uuidString,data:Data([1]))
        }
        let metadata=try JSONEncoder().encode(confirmed)
        try addOnce("snapshot-"+confirmed.id.uuidString,data:Snapshot.encoder().encode(invitation))
        let prefs=UserDefaults.standard
        prefs.removeObject(forKey:"PBHealth.bridgeURL")
        prefs.removeObject(forKey:retryKey)
        prefs.set(metadata,forKey:Self.bindingKey)
        generation += 1
        binding=confirmed
        endpoint=confirmed.endpoint
        message="已授权新汇总，等待下次读取并核验主机证书。"
    }

    func pairPilotMac() throws {
        let data = try Data(contentsOf: PrivatePairing.file)
        _ = try PrivatePairing.load(data)
        try FileManager.default.removeItem(at:PrivatePairing.file)
        try store(endpoint:PrivatePairing.endpoint, secret:data)
    }
    func configure(url:String,token:String) throws {
        let url = try validated(url.trimmingCharacters(in:.whitespacesAndNewlines))
        guard url.host?.lowercased() != "pilotmac.local" else { throw BridgeError.pairing }
        guard token.utf8.count >= 32, token.utf8.allSatisfy({ $0 >= 33 && $0 <= 126 }) else { throw BridgeError.badToken }
        try store(endpoint:url.absoluteString,secret:Data(token.utf8))
    }
    private func store(endpoint address:String, secret:Data) throws {
        guard !enabled, binding==nil else { throw BridgeError.staleConfig }
        active?.cancel()
        active = nil
        var attributes = key
        attributes[kSecValueData as String] = secret
        attributes[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
        SecItemDelete(key as CFDictionary)
        guard SecItemAdd(attributes as CFDictionary,nil) == errSecSuccess else {
            disable()
            throw BridgeError.keychain
        }
        UserDefaults.standard.removeObject(forKey:retryKey)
        generation += 1
        UserDefaults.standard.removeObject(forKey:Self.bindingKey)
        endpoint = address
        UserDefaults.standard.set(endpoint,forKey:"PBHealth.bridgeURL")
        message = "已启用，等待首次成功同步"
    }
    private func secret(_ selector:[String:Any]) throws -> Data {
        var query=selector
        query[kSecReturnData as String]=true
        query[kSecMatchLimit as String]=kSecMatchLimitOne
        var result:CFTypeRef?
        guard SecItemCopyMatching(query as CFDictionary,&result)==errSecSuccess,
              let data=result as? Data else { throw BridgeError.keychain }
        return data
    }

    private func ownerCredential(_ data:Data) throws -> OwnerTransfer {
        let grant=try PropertyListDecoder().decode(OwnerTransfer.self,from:data)
        guard grant.pairingID==ownerID, grant.endpoint==endpoint else { throw PairingFailure.mismatch }
        return grant
    }

    private func credential() throws -> (token:String, policy:PrivateTrust?) {
        guard !blocked else { throw BridgeError.staleConfig }
        let data=try secret(binding.map { scopedKey("snapshot-"+$0.id.uuidString) } ?? key)
        if ownerHost {
            let grant=try ownerCredential(data)
            guard let address=SnapshotPairing.address(grant.endpoint) else { throw PairingFailure.mismatch }
            return (grant.token,PrivateTrust(address:address,rootDER:grant.rootDER,serviceSHA256:grant.serviceSHA256))
        }
        if let binding {
            let pair=try SnapshotPairing.preview(data,now:binding.confirmedAt)
            guard pair.matches(binding), endpoint==pair.endpoint,
                  let address=SnapshotPairing.address(endpoint) else { throw PairingFailure.mismatch }
            return (pair.token,PrivateTrust(address:address,rootDER:pair.rootDER,serviceSHA256:pair.serviceSHA256))
        }
        if legacyHost {
            let pair = try PrivatePairing.load(data)
            return (pair.token,PrivateTrust(address:try validated(endpoint),rootDER:pair.rootDER,serviceSHA256:nil))
        }
        guard let token = String(data:data,encoding:.utf8),
              token.utf8.allSatisfy({ (33...126).contains($0) }),
              (try? PrivatePairing.load(data)) == nil else { throw BridgeError.keychain }
        return (token,nil)
    }
    private static let pausedKey="PBHealth.snapshotDisconnectPending"
    private var paused=UserDefaults.standard.bool(forKey:Bridge.pausedKey)
    func disable() {
        sendFailed = false
        generation += 1
        onDisconnect?()
        UserDefaults.standard.removeObject(forKey:heldKey)
        active?.cancel()
        active=nil
        let prefs=UserDefaults.standard
        if let binding {
            paused=true
            prefs.set(true,forKey:Self.pausedKey)
            let status=SecItemDelete(scopedKey("snapshot-"+binding.id.uuidString) as CFDictionary)
            guard status==errSecSuccess || status==errSecItemNotFound else {
                message="无法移除凭据，已暂停发送。请解锁并重试关闭同步。"
                return
            }
            self.binding=nil
            prefs.removeObject(forKey:Self.bindingKey)
        } else {
            if ownerHost {
                paused=true
                prefs.set(true,forKey:Self.pausedKey)
                let status=SecItemDelete(key as CFDictionary)
                guard status==errSecSuccess || status==errSecItemNotFound else {
                    message="无法移除凭据，已暂停发送。请解锁后重试。"
                    return
                }
                prefs.removeObject(forKey:retryKey)
                ownerID=nil
                prefs.removeObject(forKey:OwnerTransfer.activeKey)
                prefs.removeObject(forKey:Self.ownerAddress)
            }
            SecItemDelete(scopedKey("events-v1") as CFDictionary)
            try? FileManager.default.removeItem(at:URL.cachesDirectory.appendingPathComponent("PBHealth-feed.token"))
            try? FileManager.default.removeItem(at:PrivatePairing.file)
            SecItemDelete(key as CFDictionary)
        }
        paused=false
        blocked=false
        prefs.removeObject(forKey:Self.blockedKey)
        prefs.removeObject(forKey:Self.pausedKey)
        prefs.removeObject(forKey:retryKey)
        prefs.removeObject(forKey:"PBHealth.bridgeURL")
        endpoint=""
        message="已关闭。请在主机另行撤销凭据，已同步的文件仍保留在主机。"
    }
    @discardableResult
    func send(_ snapshot:Snapshot, origin:SnapshotOrigin, expectedGeneration:Int,
              prepared:(() -> Void)?=nil) async -> Bool {
        let replay = origin == .retry
        guard !blocked,!paused, generation==expectedGeneration, enabled, snapshot.canReplaceSnapshot,
              binding?.allows(origin,generatedAt:snapshot.generatedAt) ?? true,
              !replay || cacheAction(saved:snapshot.generatedAt) == .replay else { return false }
        let current = generation
        let stamp = ISO8601DateFormatter().string(from:snapshot.generatedAt)
        if historyHost && !replay {
            queueRevision+=1
            UserDefaults.standard.set(stamp,forKey:retryKey)
            UserDefaults.standard.removeObject(forKey:heldKey)
            retryDisposition = .later
            prepared?()
        }
        let revision=queueRevision
        defer { if current==generation && historyHost { onQueueChange?() } }
        guard active == nil, !Task.isCancelled else { return false }
        do {
            var request = URLRequest(url:try validated(endpoint),timeoutInterval:20)
            request.httpMethod = "POST"
            request.setValue("application/json",forHTTPHeaderField:"Content-Type")
            let auth = try credential()
            request.setValue("Bearer " + auth.token,forHTTPHeaderField:"Authorization")
            request.httpBody = try Snapshot.encoder().encode(snapshot)
            if replay, auth.policy != nil, !UIApplication.shared.isProtectedDataAvailable {
                request.setValue("protectedDataUnavailableRetry",forHTTPHeaderField:"X-PB-Delivery")
            }
            let configuration = URLSessionConfiguration.ephemeral
            configuration.requestCachePolicy = .reloadIgnoringLocalCacheData
            configuration.urlCache = nil
            configuration.timeoutIntervalForResource = UIApplication.shared.applicationState == .background ? 7 : 30
            configuration.urlCredentialStorage = nil
            if auth.policy != nil { configuration.connectionProxyDictionary = [:] }
            let session = URLSession(configuration:configuration,delegate:NoRedirect(policy:auth.policy),delegateQueue:nil)
            defer { session.finishTasksAndInvalidate() }
            let transport = Task { try await session.data(for:request) }
            active = transport
            let (data,response) = try await withTaskCancellationHandler {
                try await transport.value
            } onCancel: { transport.cancel() }
            guard generation == current, enabled else { return false }
            active = nil
            guard let http = response as? HTTPURLResponse,(200..<300).contains(http.statusCode) else {
                throw BridgeError.httpError((response as? HTTPURLResponse)?.statusCode ?? 0)
            }
            if auth.policy != nil {
                guard Snapshot.stored(status:http.statusCode,body:data) else { throw BridgeError.httpError(http.statusCode) }
                if revision==queueRevision,UserDefaults.standard.string(forKey:retryKey) == stamp {
                    UserDefaults.standard.removeObject(forKey:retryKey)
                    UserDefaults.standard.removeObject(forKey:heldKey)
                }
            }
            sendFailed = false
            message = "同步成功 · " + Date().formatted(date:.omitted,time:.shortened)
            return true
        } catch {
            guard generation == current,enabled else { return false }
            active = nil
            if historyHost && revision==queueRevision {
                if case BridgeError.httpError(let status)=error {
                    retryDisposition = CachePlan.http(status)
                } else if case BridgeError.keychain=error {
                    retryDisposition = .later
                } else { retryDisposition = CachePlan.after(error) }
                if retryDisposition == .stop { UserDefaults.standard.set(true,forKey:heldKey) }
            }
            if !Task.isCancelled, !(error is CancellationError), (error as? URLError)?.code != .cancelled,
               UIApplication.shared.applicationState == .active, UIApplication.shared.isProtectedDataAvailable {
                sendFailed = true
            }
            message = "同步未完成，保留本地数据：" + error.localizedDescription
            return false
        }
    }
}

extension Bridge {
    // A device-only credential scoped to the event feed, separate from both snapshot tokens.
    private func feedToken() throws -> Data {
        if ownerHost { return try Data(ownerCredential(secret(key)).eventsToken.utf8) }
        let file=URL.cachesDirectory.appendingPathComponent("PBHealth-feed.token")
        var item=key
        item[kSecAttrAccount as String]="events-v1"
        if FileManager.default.fileExists(atPath:file.path) {
            let raw=try Data(contentsOf:file)
            guard raw.count==64, raw.allSatisfy({ (33...126).contains($0) }) else { throw BridgeError.pairing }
            let value=[kSecValueData as String:raw,kSecAttrAccessible as String:kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly] as [String:Any]
            let code=SecItemUpdate(item as CFDictionary,value as CFDictionary)
            if code == errSecItemNotFound {
                guard SecItemAdd(item.merging(value){ _,v in v } as CFDictionary,nil)==errSecSuccess else { throw BridgeError.keychain }
            } else if code != errSecSuccess { throw BridgeError.keychain }
            try FileManager.default.removeItem(at:file)
        }
        item[kSecReturnData as String]=true
        var result: CFTypeRef?
        guard SecItemCopyMatching(item as CFDictionary,&result)==errSecSuccess,
              let raw=result as? Data,raw.count==64 else { throw BridgeError.keychain }
        return raw
    }
    func fetchFeed() async throws -> LocalFeed {
        let current=generation
        guard historyHost,let policy=try credential().policy else { throw BridgeError.pairing }
        var request=URLRequest(url:try validated(endpoint).deletingLastPathComponent().appendingPathComponent("events"),timeoutInterval:8)
        request.setValue("Bearer "+String(decoding:try feedToken(),as:UTF8.self),forHTTPHeaderField:"Authorization")
        let config=URLSessionConfiguration.ephemeral
        config.connectionProxyDictionary=[:]
        config.urlCache=nil
        config.urlCredentialStorage=nil
        config.timeoutIntervalForResource=UIApplication.shared.applicationState == .background ? 4 : 10
        let session=URLSession(configuration:config,delegate:NoRedirect(policy:policy),delegateQueue:nil)
        defer { session.finishTasksAndInvalidate() }
        let (data,response)=try await session.data(for:request)
        guard current==generation,enabled,(response as? HTTPURLResponse)?.statusCode==200,
              data.count<=1048576 else { throw BridgeError.staleConfig }
        let result=try Snapshot.decoder().decode(LocalFeed.self,from:data)
        guard result.checked(now:Date()) else { throw BridgeError.staleConfig }
        return result
    }
}

extension Bridge {
    func archive<T:Encodable>(_ page:T, background:Bool=false, reportBackground:Bool=false) async throws {
        let current=generation
        guard historyHost else { throw BridgeError.pairing }
        let auth=try credential()
        guard let policy=auth.policy else { throw BridgeError.pairing }
        var request=URLRequest(url:try validated(endpoint).deletingLastPathComponent().appendingPathComponent("history"),timeoutInterval:35)
        request.httpMethod="POST"
        request.setValue("Bearer "+auth.token,forHTTPHeaderField:"Authorization")
        request.setValue("application/json",forHTTPHeaderField:"Content-Type")
        let encoder=JSONEncoder()
        encoder.dateEncodingStrategy = .iso8601
        let raw=try encoder.encode(page)
        if raw.count>32768,let packed=try? (raw as NSData).compressed(using:.zlib) {
            request.setValue("deflate",forHTTPHeaderField:"X-PB-Compression")
            request.httpBody=packed as Data
        } else {
            request.httpBody=raw
        }
        let config=URLSessionConfiguration.ephemeral
        config.connectionProxyDictionary=[:]
        config.urlCache=nil
        config.urlCredentialStorage=nil
        if background, reportBackground, UIApplication.shared.applicationState == .background {
            request.setValue("backgroundDelta",forHTTPHeaderField:"X-PB-Delivery")
        }
        config.timeoutIntervalForResource=background ? 6 : 50
        let session=URLSession(configuration:config,delegate:NoRedirect(policy:policy),delegateQueue:nil)
        defer { session.finishTasksAndInvalidate() }
        let (body,response)=try await session.data(for:request)
        guard current==generation,enabled else { throw BridgeError.staleConfig }
        guard let http=response as? HTTPURLResponse,http.statusCode==200,
              (try? JSONDecoder().decode([String:Bool].self,from:body))?["stored"]==true else {
            throw BridgeError.httpError((response as? HTTPURLResponse)?.statusCode ?? 0)
        }
    }
}

extension Bridge {
    private static var transferFile:URL { URL.cachesDirectory.appendingPathComponent("PBHealth-owner-transfer.json") }

    private func transferReceipt(_ failure:OwnerTransfer.Failure?) {
        let fields=["status":failure == nil ? "accepted" : "rejected",
                    "reason":failure?.rawValue ?? "activated","at":ISO8601DateFormatter().string(from:Date())]
        let file=URL.cachesDirectory.appendingPathComponent("PBHealth-owner-transfer-status.json")
        try? JSONEncoder().encode(fields).write(to:file,options:[.atomic,.completeFileProtectionUntilFirstUserAuthentication])
    }

    private func activateOwner(_ grant:OwnerTransfer) {
        let prefs=UserDefaults.standard
        ownerID=grant.pairingID
        endpoint=grant.endpoint
        prefs.set(endpoint,forKey:Self.ownerAddress)
        OwnerTransfer.activate(id:grant.pairingID,prefs:prefs)
        blocked=false
        paused=false
        prefs.removeObject(forKey:Self.blockedKey)
        generation+=1
        message="已切换至 三康 Hub，等待首次同步。自动写入已关闭。"
        SecItemDelete(scopedKey("events-v1") as CFDictionary)
        try? FileManager.default.removeItem(at:URL.cachesDirectory.appendingPathComponent("PBHealth-feed.token"))
        try? FileManager.default.removeItem(at:PrivatePairing.file)
    }

    // Runs synchronously before HealthKit observers are registered. The old credential is replaced
    // in one keychain update. A crash before defaults are published can only resume the signed grant.
    private func bootstrapTransfer() {
        let file=Self.transferFile
        let manager=FileManager.default
        let present=manager.fileExists(atPath:file.path)
        if !legacyHost {
            if present {
                try? manager.removeItem(at:file)
                transferReceipt(ownerHost ? .replay : .wrongSource)
            }
            return
        }
        if !present && !blocked { return }
        blocked=true
        UserDefaults.standard.set(true,forKey:Self.blockedKey)
        do {
            let current=try secret(key)
            if let committed=try? PropertyListDecoder().decode(OwnerTransfer.self,from:current) {
                activateOwner(committed)
            } else {
                guard present else { throw OwnerTransfer.Failure.malformed }
                guard let old=try? PrivatePairing.load(current) else { throw OwnerTransfer.Failure.wrongSource }
                let info=try file.resourceValues(forKeys:[.isSymbolicLinkKey,.isRegularFileKey])
                guard info.isRegularFile==true,info.isSymbolicLink != true else { throw OwnerTransfer.Failure.malformed }
                let handle=try FileHandle(forReadingFrom:file)
                defer { try? handle.close() }
                let data=try handle.read(upToCount:OwnerTransfer.limit+1) ?? Data()
                let grant=try OwnerTransfer.verify(data,oldToken:old.token,now:Date())
                if let previous=try? secret(scopedKey("events-v1")) {
                    guard previous != Data(grant.token.utf8),previous != Data(grant.eventsToken.utf8)
                    else { throw OwnerTransfer.Failure.scope }
                }
                let encoder=PropertyListEncoder()
                encoder.outputFormat = .binary
                let value:[String:Any]=[kSecValueData as String:try encoder.encode(grant),
                    kSecAttrAccessible as String:kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly]
                try addOnce("used-"+grant.pairingID.uuidString,data:Data([1]))
                guard SecItemUpdate(key as CFDictionary,value as CFDictionary)==errSecSuccess else {
                    throw OwnerTransfer.Failure.keychain
                }
                activateOwner(grant)
            }
            if present { try manager.removeItem(at:file) }
            transferReceipt(nil)
        } catch {
            let reason:OwnerTransfer.Failure
            if ownerHost { reason = .cleanup }
            else if error as? PairingFailure == .replay { reason = .replay }
            else if error is BridgeError { reason = .keychain }
            else { reason=(error as? OwnerTransfer.Failure) ?? .malformed }
            if !ownerHost && reason != .keychain { try? manager.removeItem(at:file) }
            message=ownerHost ? "新主机已配置，请核对临时文件清理。" :
                "主机迁移未完成，已暂停联网。请核对授权文件后重新启动（"+reason.rawValue+"）。"
            transferReceipt(reason)
        }
    }
}

extension Bridge {
    // The manual, legacy and snapshot-only grants never authorize self-reports.
    var checkInOwner: UUID? { historyHost && enabled ? ownerID : nil }

    private enum CheckInRoute: String { case checkins, dialogue, live, audio = "checkins/audio" }

    private func post(_ payload: Data, to route: CheckInRoute, for owner: UUID, audio: AudioAttachment? = nil) async throws -> (Data, Int) {
        let current = generation
        guard owner == checkInOwner else { throw BridgeError.staleConfig }
        let auth = try credential()
        guard let policy = auth.policy else { throw BridgeError.pairing }
        let url = policy.address.deletingLastPathComponent().appendingPathComponent(route.rawValue)
        var request = URLRequest(url: url, timeoutInterval: route == .audio ? 45 : 12)
        request.httpBody = payload
        request.httpMethod = "POST"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        switch route {
        case .checkins:
            request.setValue("Bearer " + auth.token, forHTTPHeaderField: "Authorization")
        case .audio:
            guard let audio else { throw BridgeError.pairing }
            request.setValue("Bearer " + auth.token, forHTTPHeaderField: "Authorization")
            request.setValue("audio/mp4", forHTTPHeaderField: "Content-Type")
            request.setValue(audio.id, forHTTPHeaderField: "X-PB-Checkin-ID")
            request.setValue(String(audio.revision), forHTTPHeaderField: "X-PB-Revision")
        case .dialogue, .live:
            request.setValue("Bearer " + String(decoding: try feedToken(), as: UTF8.self), forHTTPHeaderField: "Authorization")
        }
        let config = URLSessionConfiguration.ephemeral
        config.connectionProxyDictionary = [:]
        config.urlCache = nil
        config.urlCredentialStorage = nil
        config.httpCookieStorage = nil
        config.timeoutIntervalForResource = route == .audio ? 90 : 20
        let session = URLSession(configuration: config, delegate: NoRedirect(policy: policy), delegateQueue: nil)
        defer { session.invalidateAndCancel() }
        try Task.checkCancellation()
        let (data, response) = try await session.data(for: request)
        try Task.checkCancellation()
        guard current == generation, owner == checkInOwner, let http = response as? HTTPURLResponse
        else { throw BridgeError.staleConfig }
        return (data, http.statusCode)
    }

    func uploadAudio(_ attachment: AudioAttachment, url: URL, for owner: UUID) async throws -> CheckInDelivery {
        guard owner == checkInOwner else { throw BridgeError.staleConfig }
        let bytes = try Data(contentsOf: url, options: .mappedIfSafe)
        guard (1...VoiceClip.maximum).contains(bytes.count) else { return .conflict }
        let (data, status) = try await post(bytes, to: .audio, for: owner, audio: attachment)
        switch status {
        case 200:
            guard data.count <= 4096, let reply = CheckIn.matched(data, id: attachment.id, revision: attachment.revision),
                  reply["status"] as? String == "stored" else { return .invalidReceipt }
            return .stored
        case 400, 409, 413, 415, 422: return .conflict
        case 401, 403: return .unauthorized
        default: throw BridgeError.httpError(status)
        }
    }

    func requestDialogue(_ item: CheckIn, for owner: UUID, live: Bool = false) async throws -> DialogueReply {
        let (data, status) = try await post(item.dialogueBody(), to: live ? .live : .dialogue, for: owner)
        switch status {
        case 200: return item.reply(data) ?? .error
        case 401, 403: return .disabled
        case 409: return .expired
        default: return .error
        }
    }

    func postCheckIn(_ item: CheckIn, for owner: UUID) async throws -> CheckInDelivery {
        let (data, status) = try await post(item.body(), to: .checkins, for: owner)
        switch status {
        case 200: return item.accepts(200, data) ? .stored : .invalidReceipt
        case 400, 409, 413, 422: return .conflict
        case 401, 403: return .unauthorized
        default: throw BridgeError.httpError(status)
        }
    }
}

extension Bridge {
    /// Owner-only read. Neither the feed token alone nor a manual snapshot pairing is sufficient.
    func fetchInsights(for owner: UUID) async throws -> HubInsights {
        let current = generation
        guard owner == checkInOwner else { throw HubInsights.Failure.unauthorized }
        let auth = try credential()
        guard let policy = auth.policy else { throw HubInsights.Failure.unauthorized }
        let url = policy.address.deletingLastPathComponent().appendingPathComponent("insights")
        var request = URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 12)
        request.httpMethod = "GET"
        request.setValue("Bearer " + String(decoding: try feedToken(), as: UTF8.self), forHTTPHeaderField: "Authorization")
        request.setValue(auth.token, forHTTPHeaderField: "X-PB-Pair-Write")
        request.setValue("no-store", forHTTPHeaderField: "Cache-Control")
        let config = URLSessionConfiguration.ephemeral
        config.connectionProxyDictionary = [:]
        config.urlCache = nil
        config.urlCredentialStorage = nil
        config.httpCookieStorage = nil
        config.timeoutIntervalForResource = 15
        let session = URLSession(configuration: config, delegate: NoRedirect(policy: policy), delegateQueue: nil)
        defer { session.invalidateAndCancel() }
        try Task.checkCancellation()
        let (data, response) = try await session.data(for: request)
        try Task.checkCancellation()
        guard current == generation, owner == checkInOwner, let http = response as? HTTPURLResponse,
              http.statusCode != 401, http.statusCode != 403 else { throw HubInsights.Failure.unauthorized }
        guard http.statusCode == 200 else { throw BridgeError.httpError(http.statusCode) }
        return try HubInsights.parse(data)
    }
}
