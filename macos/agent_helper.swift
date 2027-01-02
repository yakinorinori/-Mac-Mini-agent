// AI秘書が使うmacOSの機能（カレンダーと地図）を、JSONで受け渡す小さなコマンド。
//
// ビルド（Mac miniで1回。Xcodeのコマンドラインツールが必要）:
//   mkdir -p ~/agent/bin
//   swiftc -O macos/agent_helper.swift -o ~/agent/bin/agent-helper
//
// 使い方（結果は標準出力にJSON。失敗時は終了コード2と {"error": "..."}）:
//   agent-helper route --from 出発地 --to 行き先 --mode transit|automobile --arrive 2027-01-10T14:00:00+09:00
//   agent-helper add-event --title 件名 --start ISO8601 --end ISO8601 [--location 場所] [--notes メモ]
//                          [--alarm-minutes 95] [--all-day] [--calendar カレンダー名]
//   agent-helper events --from ISO8601 --to ISO8601
//   agent-helper ocr --image 画像のパス        # 画像の文字を読む（Vision、日本語と英語）
//
// 値はすべて引数で受け取る（シェルやAppleScriptに埋め込まない）。
// 初回はカレンダーへのアクセスの許可ダイアログが出る。

import CoreLocation
import EventKit
import Foundation
import MapKit
import Vision

struct HelperError: Error { let message: String }

func fail(_ message: String) -> Never {
    let data = try! JSONSerialization.data(withJSONObject: ["error": message])
    FileHandle.standardError.write(data)
    FileHandle.standardError.write("\n".data(using: .utf8)!)
    exit(2)
}

func output(_ object: Any) {
    let data = try! JSONSerialization.data(withJSONObject: object, options: [.sortedKeys])
    FileHandle.standardOutput.write(data)
    FileHandle.standardOutput.write("\n".data(using: .utf8)!)
}

func options(_ args: [String]) -> [String: String] {
    var result: [String: String] = [:]
    var index = 0
    while index < args.count {
        let key = args[index]
        guard key.hasPrefix("--") else { fail("不正な引数です: \(key)") }
        let name = String(key.dropFirst(2))
        if name == "all-day" {
            result[name] = "1"
            index += 1
            continue
        }
        guard index + 1 < args.count else { fail("\(key) の値がありません") }
        result[name] = args[index + 1]
        index += 2
    }
    return result
}

let iso: ISO8601DateFormatter = {
    let formatter = ISO8601DateFormatter()
    formatter.formatOptions = [.withInternetDateTime]
    return formatter
}()

func date(_ value: String?, _ name: String) -> Date {
    guard let value, let parsed = iso.date(from: value) else { fail("\(name) はISO8601の日時にしてください") }
    return parsed
}

// ── 地図 ─────────────────────────────────────

func place(_ query: String, near region: MKCoordinateRegion?) async throws -> MKMapItem {
    let request = MKLocalSearch.Request()
    request.naturalLanguageQuery = query
    if let region { request.region = region }
    let response = try await MKLocalSearch(request: request).start()
    guard let item = response.mapItems.first else { throw HelperError(message: "場所が見つかりません: \(query)") }
    return item
}

func route(_ opts: [String: String]) async throws {
    guard let from = opts["from"], let to = opts["to"] else { fail("--from と --to が必要です") }
    let mode = opts["mode"] ?? "automobile"
    let arrive = date(opts["arrive"], "--arrive")

    let source = try await place(from, near: nil)
    // 行き先は出発地の周辺から探す（「歯医者」のような名前でも近くを優先する）
    let region = MKCoordinateRegion(
        center: source.placemark.coordinate, latitudinalMeters: 60_000, longitudinalMeters: 60_000)
    let destination = try await place(to, near: region)

    let request = MKDirections.Request()
    request.source = source
    request.destination = destination
    request.transportType = mode == "transit" ? .transit : .automobile
    request.arrivalDate = arrive

    let eta = try await MKDirections(request: request).calculateETA()
    output([
        "minutes": Int((eta.expectedTravelTime / 60).rounded(.up)),
        "distance_m": Int(eta.distance),
        "from_name": source.name ?? from,
        "to_name": destination.name ?? to,
        "to_address": destination.placemark.title ?? "",
        "to_lat": destination.placemark.coordinate.latitude,
        "to_lon": destination.placemark.coordinate.longitude,
    ])
}

// ── カレンダー ────────────────────────────────

func store() async throws -> EKEventStore {
    let store = EKEventStore()
    let granted: Bool
    if #available(macOS 14.0, *) {
        granted = try await store.requestFullAccessToEvents()
    } else {
        granted = try await store.requestAccess(to: .event)
    }
    guard granted else { throw HelperError(message: "カレンダーへのアクセスが許可されていません") }
    return store
}

func addEvent(_ opts: [String: String]) async throws {
    guard let title = opts["title"], !title.isEmpty else { fail("--title が必要です") }
    let events = try await store()
    let event = EKEvent(eventStore: events)
    event.title = title
    event.startDate = date(opts["start"], "--start")
    event.endDate = date(opts["end"], "--end")
    event.isAllDay = opts["all-day"] != nil
    event.location = opts["location"]
    event.notes = opts["notes"]

    if let name = opts["calendar"], !name.isEmpty {
        guard let calendar = events.calendars(for: .event).first(where: { $0.title == name && $0.allowsContentModifications })
        else { throw HelperError(message: "書き込めるカレンダーが見つかりません: \(name)") }
        event.calendar = calendar
    } else {
        guard let calendar = events.defaultCalendarForNewEvents else { throw HelperError(message: "既定のカレンダーがありません") }
        event.calendar = calendar
    }

    if let minutes = opts["alarm-minutes"], let value = Double(minutes) {
        // 正の値は開始の何分前か。終日の予定では負の値で「当日の何分後」を表す
        event.addAlarm(EKAlarm(relativeOffset: -value * 60))
    }

    try events.save(event, span: .thisEvent, commit: true)
    output(["id": event.eventIdentifier ?? "", "calendar": event.calendar.title])
}

func listEvents(_ opts: [String: String]) async throws {
    let events = try await store()
    let predicate = events.predicateForEvents(
        withStart: date(opts["from"], "--from"), end: date(opts["to"], "--to"), calendars: nil)
    let items = events.events(matching: predicate).sorted { $0.startDate < $1.startDate }.map { event -> [String: Any] in
        [
            "title": event.title ?? "",
            "start": iso.string(from: event.startDate),
            "end": iso.string(from: event.endDate),
            "all_day": event.isAllDay,
            "location": event.location ?? "",
            "notes": event.notes ?? "",
            "calendar": event.calendar.title,
            "alarms": (event.alarms ?? []).map { Int(-$0.relativeOffset / 60) },
        ]
    }
    output(["events": items])
}

// ── 画像の文字（レシートなど） ─────────────────────

func ocr(_ opts: [String: String]) async throws {
    guard let path = opts["image"] else { fail("--image が必要です") }
    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    request.recognitionLanguages = ["ja-JP", "en-US"]
    request.usesLanguageCorrection = true
    try VNImageRequestHandler(url: URL(fileURLWithPath: path)).perform([request])
    let lines = (request.results ?? []).compactMap { $0.topCandidates(1).first?.string }
    output(["lines": lines])
}

// ── 入口 ─────────────────────────────────────

let arguments = Array(CommandLine.arguments.dropFirst())
guard let command = arguments.first else { fail("コマンドを指定してください: route / add-event / events / ocr") }
let opts = options(Array(arguments.dropFirst()))

Task {
    do {
        switch command {
        case "route": try await route(opts)
        case "add-event": try await addEvent(opts)
        case "events": try await listEvents(opts)
        case "ocr": try await ocr(opts)
        default: fail("不明なコマンドです: \(command)")
        }
        exit(0)
    } catch let error as HelperError {
        fail(error.message)
    } catch {
        fail(error.localizedDescription)
    }
}

dispatchMain()
