import Foundation
import Security
import CryptoKit
import Testing
@testable import PBHealthCore

struct PairingTests {
    private let now = Date(timeIntervalSince1970: 1800000000)
    private let endpoint = "https://192.168.50.7:8443/v1/snapshot"

    private func fixture(_ replacements: [String:Any] = [:]) throws -> Data {
        let fields: [String:Any] = [
            "version":1, "scope":"snapshot", "endpoint":endpoint,
            "pairingID":"5EB27364-6571-40F9-AF32-76271F8DEC4B",
            "issuedAt":ISO8601DateFormatter().string(from:now),
            "expiresAt":ISO8601DateFormatter().string(from:now.addingTimeInterval(300)),
            "token":String(repeating:"x",count:48), "rootDER":"ZmFrZQ==",
            "serviceSHA256":String(repeating:"a",count:64)]
        return try JSONSerialization.data(withJSONObject:fields.merging(replacements){ _,new in new })
    }

    @Test func strictPrivateAddressAndScope() throws {
        for host in ["192.168.50.7","10.0.0.1","172.31.5.1"] {
            #expect(SnapshotPairing.address("https://\(host):8443/v1/snapshot") != nil)
        }
        for address in ["http://10.1.1.2:443/v1/snapshot","https://10.1.1.2/v1/snapshot",
                        "https://10.1.1.2:0/v1/snapshot","https://10.1.1.2:8443/v1/history",
                        "https://10.1.1.2:8443/v1/snapshot?x","https://10.1.1.2:8443/v1/snapshot#x",
                        "https://user@10.1.1.2:443/v1/snapshot","https://10.01.1.2:443/v1/snapshot",
                        "https://example.invalid:443/v1/snapshot","https://172.32.1.1:443/v1/snapshot",
                        "https://127.0.0.1:443/v1/snapshot","https://192.168.1.256:443/v1/snapshot"] {
            #expect(SnapshotPairing.address(address) == nil)
        }
        #expect(throws: PairingFailure.self) { try SnapshotPairing.preview(fixture(), now:now) }
    }

    @Test func refuseRedirectBeforeAnyTransfer() throws {
        let url=try #require(URL(string:endpoint))
        let response=try #require(HTTPURLResponse(url:url,statusCode:307,httpVersion:nil,headerFields:nil))
        let other=try #require(URL(string:"https://192.168.50.8:8443/v1/snapshot"))
        let session=URLSession(configuration:.ephemeral)
        defer { session.invalidateAndCancel() }
        let task=session.dataTask(with:url) // Suspended. No connections.
        var refused=false
        NoRedirect(policy:nil).urlSession(session,task:task,willPerformHTTPRedirection:response,
                                         newRequest:URLRequest(url:other)) { refused=($0 == nil) }
        #expect(refused)
    }

    @Test func rejectStaleAndQueuedSnapshots() {
        let id=UUID()
        let scope=SnapshotBinding(id:id,endpoint:endpoint,confirmedAt:now)
        let fresh=now.addingTimeInterval(1)
        #expect(scope.allows(.fresh,generatedAt:fresh))
        #expect(!scope.allows(.fresh,generatedAt:now))
        #expect(!scope.allows(.saved,generatedAt:fresh))
        #expect(!scope.allows(.retry,generatedAt:fresh))
    }
}

extension PairingTests {
    // Generated in an isolated temporary directory. Never import keys or change system trust.
    @Test func privateTLSAndSingleUseConfirmation() throws {
        let tmp=FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at:tmp,withIntermediateDirectories:false,attributes:[.posixPermissions:0o700])
        defer { try? FileManager.default.removeItem(at:tmp) }
        func openssl(_ args:String) throws {
            let process=Process()
            process.currentDirectoryURL=tmp
            process.executableURL=URL(fileURLWithPath:"/usr/bin/env")
            process.arguments=["openssl"] + args.components(separatedBy:" ")
            process.standardError=FileHandle.nullDevice
            try process.run()
            process.waitUntilExit()
            try #require(process.terminationStatus==0)
        }
        try openssl("req -x509 -newkey rsa:2048 -nodes -keyout ca.key -out ca.pem -days 2 -subj /CN=Test-Root -addext basicConstraints=critical,CA:TRUE")
        try openssl("req -new -newkey rsa:2048 -nodes -keyout test.key -out test.csr -subj /CN=Fixture")
        try "subjectAltName=IP:192.168.50.7\nextendedKeyUsage=serverAuth\nbasicConstraints=CA:FALSE\n"
            .write(to:tmp.appendingPathComponent("ext"),atomically:true,encoding:.utf8)
        try openssl("x509 -req -in test.csr -CA ca.pem -CAkey ca.key -CAcreateserial -days 1 -extfile ext -outform DER -out leaf.der")
        try openssl("x509 -in ca.pem -outform DER -out root.der")
        let leaf=try Data(contentsOf:tmp.appendingPathComponent("leaf.der"))
        let root=try Data(contentsOf:tmp.appendingPathComponent("root.der"))
        let pin=SHA256.hash(data:leaf).map { String(format:"%02x",$0) }.joined()
        let valid:[String:Any]=["rootDER":root.base64EncodedString(),"serviceSHA256":pin]
        let file=try fixture(valid)
        for item: [String:Any] in [["scope":"history"],["version":2],["events":"x"],["token":"x"],
                    ["serviceSHA256":"invalid"],["expiresAt":ISO8601DateFormatter().string(from:now)],
                    ["expiresAt":ISO8601DateFormatter().string(from:now.addingTimeInterval(601))]] {
            #expect(throws: PairingFailure.self) { try SnapshotPairing.preview(fixture(valid.merging(item){ _,new in new }), now:now) }
        }
        try checkOwnerTransfer(file)
        let pair=try SnapshotPairing.preview(file,now:now)
        let url=try #require(SnapshotPairing.address(endpoint))
        let server=PrivateTrust(address:url,rootDER:root,serviceSHA256:pin)
        func check(_ server:PrivateTrust, _ host:String="192.168.50.7", _ port:Int=8443) throws -> Bool {
            let cert=try #require(SecCertificateCreateWithData(nil,leaf as CFData))
            var trust:SecTrust?
            try #require(SecTrustCreateWithCertificates(cert,SecPolicyCreateBasicX509(),&trust)==errSecSuccess)
            return server.accepts(try #require(trust),host:host,port:port)
        }
        #expect(try check(server))
        #expect(try check(PrivateTrust(address:url,rootDER:root,serviceSHA256:nil)))
        #expect(try !check(server,"192.168.50.6"))
        #expect(try !check(server,"192.168.50.7",443))
        let other=try #require(URL(string:"https://192.168.50.6:8443/v1/snapshot"))
        #expect(try !check(PrivateTrust(address:other,rootDER:root,serviceSHA256:pin),"192.168.50.6"))
        #expect(try !check(PrivateTrust(address:url,rootDER:root,serviceSHA256:String(repeating:"0",count:64))))
        #expect(try !check(PrivateTrust(address:url,rootDER:leaf,serviceSHA256:pin)))

        var used=Set<UUID>()
        func consume(_ id:UUID) throws {
            guard used.insert(id).inserted else { throw PairingFailure.replay }
        }
        #expect(throws: PairingFailure.mismatch) { try pair.confirm(expectedAddress:other.absoluteString,now:now,consume:consume) }
        #expect(throws: PairingFailure.invalid) { try pair.confirm(expectedAddress:endpoint,now:now.addingTimeInterval(300),consume:consume) }
        let binding=try pair.confirm(expectedAddress:endpoint,now:now,consume:consume)
        #expect(pair.matches(binding))
        #expect(!pair.matches(SnapshotBinding(id:UUID(),endpoint:endpoint,confirmedAt:now)))
        #expect(!pair.matches(SnapshotBinding(id:binding.id,endpoint:other.absoluteString,confirmedAt:now)))
        #expect(throws: PairingFailure.replay) { try pair.confirm(expectedAddress:endpoint,now:now,consume:consume) }
    }
}

extension PairingTests {
    @Test func ownerTransferResetKeepsOnlyExistingHealthCursors() throws {
        let name="test.owner."+UUID().uuidString
        let prefs=try #require(UserDefaults(suiteName:name))
        defer { prefs.removePersistentDomain(forName:name) }
        prefs.set(true,forKey:"PBHealth.collectionEnabled")
        prefs.set(true,forKey:"PBHealth.autoWrite")
        prefs.set(Date(),forKey:"PBHealth.writeStart")
        prefs.set("stale",forKey:"PBHealth.pairedSnapshotPending")
        prefs.set(Data([1]),forKey:"PBHealth.archive1.deltaQueue")
        prefs.set(Data([42]),forKey:"PBHealth.archive1.sources1.steps")
        prefs.set(now,forKey:"PBHealth.archive1.before")
        let id=UUID()
        OwnerTransfer.activate(id:id,prefs:prefs)
        #expect(prefs.bool(forKey:"PBHealth.collectionEnabled"))
        #expect(!prefs.bool(forKey:"PBHealth.autoWrite"))
        #expect(prefs.object(forKey:"PBHealth.writeStart")==nil)
        #expect(prefs.object(forKey:"PBHealth.pairedSnapshotPending")==nil)
        #expect(prefs.object(forKey:"PBHealth.archive1.deltaQueue")==nil)
        #expect(prefs.data(forKey:"PBHealth.archive1.sources1.steps")==Data([42]))
        #expect(prefs.object(forKey:"PBHealth.archive1.before") as? Date == now)
        #expect(prefs.bool(forKey:"PBHealth.readPending"))
        prefs.set("new",forKey:OwnerTransfer.pendingKey(id))
        OwnerTransfer.activate(id:id,prefs:prefs)
        #expect(prefs.string(forKey:OwnerTransfer.pendingKey(id))=="new")
    }
}

extension PairingTests {
    private func checkOwnerTransfer(_ original:Data) throws {
        let old=String(repeating:"o",count:64)
        let fields=try #require(JSONSerialization.jsonObject(with:original) as? [String:Any])
        let owner=fields.merging(["version":2,"scope":"owner-transfer","source":OwnerTransfer.sourceEndpoint,
            "eventsToken":String(repeating:"e",count:64),"migrateHistory":true,"allowWriteback":false]) { _,v in v }
        func envelope(_ changes:[String:Any]=[:],signer:String?=nil) throws -> Data {
            let raw=try JSONSerialization.data(withJSONObject:owner.merging(changes){ _,v in v })
            let tag=HMAC<SHA256>.authenticationCode(for:raw,using:SymmetricKey(data:Data((signer ?? old).utf8)))
            return try JSONSerialization.data(withJSONObject:["payload":raw.base64EncodedString(),
                "mac":tag.map { String(format:"%02x",$0) }.joined()])
        }
        let wrapped=try envelope()
        let grant=try OwnerTransfer.verify(wrapped,oldToken:old,now:now)
        #expect(grant.endpoint==endpoint)
        #expect(throws:PairingFailure.self) { try SnapshotPairing.preview(wrapped,now:now) }
        #expect(throws:OwnerTransfer.Failure.self) { try OwnerTransfer.verify(wrapped,oldToken:"not-the-key",now:now) }
        #expect(throws:OwnerTransfer.Failure.self) { try OwnerTransfer.verify(wrapped,oldToken:old,now:now.addingTimeInterval(300)) }
        for changes:[String:Any] in [["version":1],["source":endpoint],["scope":"snapshot"],["migrateHistory":false],
            ["eventsToken":owner["token"]!],["token":old],["allowWriteback":true],["endpoint":"http://bad.invalid"],
            ["unexpected":"override"],["serviceSHA256":"bad"]] {
            #expect(throws:OwnerTransfer.Failure.self) { try OwnerTransfer.verify(envelope(changes),oldToken:old,now:now) }
        }
    }
}
