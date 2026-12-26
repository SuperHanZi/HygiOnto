// Synthetic input for the loopback receiver only. Never install this file in the app target.
import Foundation

@main
struct SyntheticSnapshot {
    static func main() throws {
        let now = Date()
        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = TimeZone(identifier: "UTC")!
        let rows = (0..<30).map { offset -> HealthDay in
            let date = calendar.date(byAdding:.day,value:offset-29,to:now)!
            return HealthDay(date: Metrics.key(date,calendar:calendar),partial:offset == 29,metrics:[
                "sleep_night_window":.observed(360,"min","asleep_interval_union"),
                "hrv_sdnn":.observed(Double(30+offset),"ms","sample_median",count:1,
                                     sources:["SyntheticTest"],productKinds:["AppleWatch"],
                                     latestWatchSampleEnd:date),
                "resting_hr":.observed(60,"bpm","healthkit_daily_average"),
                "steps":.observed(offset == 29 ? 0 : 20,"steps","healthkit_daily_sum"),
                "dietary_water":.missing("ml","healthkit_daily_sum")
            ])
        }
        let snapshot = Snapshot(schemaVersion:"0.1",generatedAt:now,timeZone:"UTC",
                                source:"HealthKit",days:rows,collectionTrigger:"observerBackground")
        FileHandle.standardOutput.write(try Snapshot.encoder().encode(snapshot))
    }
}
