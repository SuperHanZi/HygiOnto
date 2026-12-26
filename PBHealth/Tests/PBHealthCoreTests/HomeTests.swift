import Foundation
import Testing
@testable import PBHealthCore

struct HomeTests {
    @Test func homeOrderDoesNotDependOnData() {
        #expect(HomeSection.allCases.map(\.rawValue) == ["吃到位", "睡够时", "练够力"])
        #expect(HomeSection.exercise.walkingTitle == "走够里")
        #expect(HomeSection.meals.walkingTitle == nil)
        #expect(HomeSection.sleep.walkingTitle == nil)
    }

    @Test func legacyWalkingHistoryIsAReadOnlyView() throws {
        let data = Data("""
        {"schemaVersion":"0.1","generatedAt":"2026-11-02T10:20:00Z","source":"HealthKit","timeZone":"UTC",
         "days":[{"date":"2026-11-01","partial":false,"metrics":{
            "walking_distance":{"state":"observed","value":1.5,"unit":"km","method":"daily","sources":["fixture"]},
            "steps":{"state":"observed","value":0,"unit":"steps","method":"daily"}},
            "hikingMinutes":12,"ring":{"date":"2026-11-01","minutes":7,"goal":35}},
            {"date":"2026-11-02","partial":true,"metrics":{}}]}
        """.utf8)
        let snapshot = try Snapshot.decoder().decode(Snapshot.self, from:data)
        let before = try Snapshot.encoder().encode(snapshot)
        for _ in 0..<2 {
            let rows = snapshot.walkingHistory
            #expect(rows.map(\.date) == ["2026-11-02", "2026-11-01"])
            #expect(rows[0].metrics["steps"] == nil)
            #expect(rows[1].metrics["steps"]?.value == 0)
            #expect(rows[1].metrics["walking_distance"]?.sources == ["fixture"])
            #expect(rows[1].metrics["walking_distance"]?.value == 1.5)
            #expect(rows[1].hikingMinutes == 12)
            #expect(rows[1].ring?.goal == 35)
        }
        #expect(try Snapshot.encoder().encode(snapshot) == before)
    }
}
