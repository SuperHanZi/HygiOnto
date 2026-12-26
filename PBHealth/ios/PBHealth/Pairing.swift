import CryptoKit
import Foundation
import Security

enum PairingFailure: LocalizedError, Equatable {
    case invalid, replay, mismatch

    var errorDescription: String? {
        switch self {
        case .invalid: return "配对文件无效或已过期，请向自己的主机索取新文件。"
        case .replay: return "本机已使用过此配对编号，请索取新文件。"
        case .mismatch: return "地址、证书或配对实例不一致，已停止同步。"
        }
    }
}

enum SnapshotOrigin { case fresh, saved, retry }

struct SnapshotBinding: Codable {
    let id: UUID
    let endpoint: String
    let confirmedAt: Date

    func allows(_ origin: SnapshotOrigin, generatedAt: Date) -> Bool {
        origin == .fresh && generatedAt > confirmedAt
    }
}

// The file is a short-lived invitation. Only a confirmed, device-local binding can use it.
struct SnapshotPairing: Codable {
    let version: Int
    let pairingID: UUID
    let endpoint: String
    let scope: String
    let token: String
    let rootDER: Data
    let serviceSHA256: String
    let issuedAt: Date
    let expiresAt: Date

    static let limit = 16384

    static func address(_ input: String) -> URL? {
        guard let url = URL(string:input), let host=url.host, let port=url.port,
              (1...65535).contains(port), input == "https://\(host):\(port)/v1/snapshot" else { return nil }
        let parts = host.split(separator:".",omittingEmptySubsequences:false)
        let octets = parts.compactMap { UInt8($0) }
        guard parts.count==4, octets.count==4, octets.map(String.init).joined(separator:".")==host,
              octets[0]==10 || (octets[0]==172 && (16...31).contains(octets[1])) ||
              (octets[0]==192 && octets[1]==168) else { return nil }
        return url
    }

    static func preview(_ data: Data, now: Date) throws -> Self {
        let keys: Set<String> = ["version","pairingID","endpoint","scope","token",
                                 "rootDER","serviceSHA256","issuedAt","expiresAt"]
        guard data.count <= limit,
              let object = try? JSONSerialization.jsonObject(with:data) as? [String:Any],
              Set(object.keys) == keys,
              let pair = try? Snapshot.decoder().decode(Self.self,from:data),
              pair.version==1, pair.scope=="snapshot", address(pair.endpoint) != nil,
              (32...256).contains(pair.token.utf8.count),
              pair.token.utf8.allSatisfy({ (33...126).contains($0) }),
              pair.serviceSHA256.utf8.count==64,
              pair.serviceSHA256.utf8.allSatisfy({ (48...57).contains($0) || (97...102).contains($0) }),
              SecCertificateCreateWithData(nil,pair.rootDER as CFData) != nil,
              pair.valid(at:now) else { throw PairingFailure.invalid }
        return pair
    }

    private func valid(at now: Date) -> Bool {
        issuedAt <= now && now < expiresAt && expiresAt.timeIntervalSince(issuedAt) <= 600
    }

    func confirm(expectedAddress: String, now: Date, consume: (UUID) throws -> Void) throws -> SnapshotBinding {
        guard valid(at:now) else { throw PairingFailure.invalid }
        guard endpoint==expectedAddress else { throw PairingFailure.mismatch }
        try consume(pairingID)
        return SnapshotBinding(id:pairingID,endpoint:endpoint,confirmedAt:now)
    }

    func matches(_ binding: SnapshotBinding) -> Bool {
        binding.id == pairingID && binding.endpoint == endpoint && valid(at:binding.confirmedAt)
    }
}

struct PrivateTrust {
    let address: URL
    let rootDER: Data
    let serviceSHA256: String?

    func accepts(_ trust: SecTrust, host: String, port: Int) -> Bool {
        guard let expected = address.host, host.lowercased()==expected.lowercased(),
              port==(address.port ?? 443), address.scheme=="https",
              let anchor=SecCertificateCreateWithData(nil,rootDER as CFData),
              SecTrustSetPolicies(trust,SecPolicyCreateSSL(true,expected as CFString))==errSecSuccess,
              SecTrustSetAnchorCertificates(trust,[anchor] as CFArray)==errSecSuccess,
              SecTrustSetAnchorCertificatesOnly(trust,true)==errSecSuccess,
              SecTrustSetNetworkFetchAllowed(trust,false)==errSecSuccess,
              SecTrustEvaluateWithError(trust,nil) else { return false }
        guard let serviceSHA256 else { return true } // Existing USB pairing pins only its private root.
        guard let chain=SecTrustCopyCertificateChain(trust) as? [SecCertificate], chain.count>=2,
              let leaf=chain.first else { return false }
        let digest=SHA256.hash(data:SecCertificateCopyData(leaf) as Data)
        return digest.map { String(format:"%02x",$0) }.joined()==serviceSHA256
    }
}

final class NoRedirect: NSObject, URLSessionTaskDelegate {
    private let policy: PrivateTrust?
    init(policy: PrivateTrust?) { self.policy = policy }

    func urlSession(_ session: URLSession, didReceive challenge: URLAuthenticationChallenge,
                    completionHandler: @escaping (URLSession.AuthChallengeDisposition, URLCredential?) -> Void) {
        guard let policy else { return completionHandler(.performDefaultHandling, nil) }
        let space = challenge.protectionSpace
        guard space.authenticationMethod == NSURLAuthenticationMethodServerTrust,
              let trust = space.serverTrust, policy.accepts(trust,host:space.host,port:space.port)
        else { return completionHandler(.cancelAuthenticationChallenge, nil) }
        completionHandler(.useCredential, URLCredential(trust:trust))
    }
    func urlSession(_ session:URLSession,task:URLSessionTask,willPerformHTTPRedirection response:HTTPURLResponse,
                    newRequest request:URLRequest,completionHandler:@escaping (URLRequest?)->Void) {
        completionHandler(nil)
    }
}

// Only the app-container transfer path accepts this grant. The document picker remains v1-only.
struct OwnerTransfer: Codable {
    enum Failure: String, Error {
        case malformed, authentication, expired, scope, wrongSource, replay, keychain, cleanup
    }
    static let sourceEndpoint="https://pilotmac.local:8443/v1/snapshot"
    static let activeKey="PBHealth.ownerInstance"
    static let limit=32768
    let version:Int
    let scope:String
    let source:String
    let pairingID:UUID
    let endpoint:String
    let rootDER:Data
    let serviceSHA256:String
    let token:String
    let eventsToken:String
    let issuedAt:Date
    let expiresAt:Date
    let migrateHistory:Bool
    let allowWriteback:Bool

    static func verify(_ data:Data,oldToken:String,now:Date) throws -> Self {
        guard data.count<=limit,
              let wrapper=try? JSONDecoder().decode([String:String].self,from:data),
              wrapper.count==2,let encoded=wrapper["payload"],let raw=Data(base64Encoded:encoded),
              let mac=wrapper["mac"],mac.utf8.count==64,
              mac.utf8.allSatisfy({ (48...57).contains($0) || (97...102).contains($0) }) else {
            throw Failure.malformed
        }
        var tag=Data()
        for i in stride(from:0,to:64,by:2) {
            guard let byte=UInt8(mac.dropFirst(i).prefix(2),radix:16) else { throw Failure.malformed }
            tag.append(byte)
        }
        guard HMAC<SHA256>.isValidAuthenticationCode(tag,authenticating:raw,
                using:SymmetricKey(data:Data(oldToken.utf8))) else { throw Failure.authentication }
        guard let obj=try? JSONSerialization.jsonObject(with:raw) as? [String:Any],obj.count==13,
              let grant=try? Snapshot.decoder().decode(Self.self,from:raw) else { throw Failure.malformed }
        guard grant.source==sourceEndpoint else { throw Failure.wrongSource }
        guard grant.issuedAt<=now, now<grant.expiresAt,
              grant.expiresAt.timeIntervalSince(grant.issuedAt)<=1800 else { throw Failure.expired }
        guard grant.version==2, grant.scope=="owner-transfer",grant.migrateHistory,!grant.allowWriteback,
              SnapshotPairing.address(grant.endpoint) != nil,
              Set([oldToken,grant.token,grant.eventsToken]).count==3,
              [grant.token,grant.eventsToken].allSatisfy({ value in
                  (32...256).contains(value.utf8.count) && value.utf8.allSatisfy { (33...126).contains($0) }
              }),grant.serviceSHA256.utf8.count==64,
              grant.serviceSHA256.utf8.allSatisfy({ (48...57).contains($0) || (97...102).contains($0) }),
              SecCertificateCreateWithData(nil,grant.rootDER as CFData) != nil else { throw Failure.scope }
        return grant
    }

    static func pendingKey(_ id:UUID) -> String { "PBHealth.ownerPending."+id.uuidString }

    // Retain HealthKit query anchors and completed day cursors only for an explicitly migrated host.
    static func activate(id:UUID,prefs:UserDefaults) {
        guard prefs.string(forKey:activeKey) != id.uuidString else { return }
        for key in ["PBHealth.pairedSnapshotPending","PBHealth.archive1.deltaQueue",
                    "PBHealth.archive1.unfinished","PBHealth.writeStart","PBHealth.bridgeURL",
                    "PBHealth.snapshotBinding","PBHealth.snapshotDisconnectPending"] {
            prefs.removeObject(forKey:key)
        }
        prefs.set(false,forKey:"PBHealth.autoWrite")
        prefs.set(true,forKey:"PBHealth.askedForIntake")
        prefs.set(false,forKey:"PBHealth.pauseArchive")
        prefs.set(true,forKey:"PBHealth.readPending")
        prefs.set(id.uuidString,forKey:activeKey)
    }
}
