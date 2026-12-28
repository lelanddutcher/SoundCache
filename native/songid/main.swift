// Sound prints and song names for Sound Cache, with Apple's ShazamKit.
//
// It is a separate small app because ShazamKit's public catalog only answers a signed app with
// its own App ID. Sound Cache starts it and talks to it in JSON lines: one request per line on
// stdin, answers with the same "seq" on stdout. It quits when stdin closes.
//
//   {"seq":1,"cmd":"read","path":"a.m4a","print":"prints/1.plist","ask":true}
//     Reads the audio once. Writes its sound print (if "print" is set) and asks Shazam about a
//     few parts of it (if "ask" is true). Only the print of a part goes to Apple, not the audio.
//     With "now" the questions go before those of the other requests: the user waits for them.
//   {"seq":2,"cmd":"match","prints":["prints/1.plist",...],"only":["1"]}
//     Compares sound prints with each other on this Mac. Nothing is sent. "only" limits which
//     sounds are looked for. One answer for each pair, then {"seq":2,"done":true}.
import AVFoundation
import Foundation
import ShazamKit

let rate = 44100.0
let format = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: rate, channels: 1, interleaved: false)!
let printStep = 6.0  // seconds in each part of a sound print
let askLength = 9.0, askMost = 5  // seconds in each part Shazam hears, and how many parts

struct Print: Codable {
  var version = 1
  var length: Double
  var whole: Data
  var parts: [Data]
}

func decode(_ path: String) -> AVAudioPCMBuffer? {
  guard let file = try? AVAudioFile(forReading: URL(fileURLWithPath: path)), file.length > 0,
    let converter = AVAudioConverter(from: file.processingFormat, to: format),
    let input = AVAudioPCMBuffer(pcmFormat: file.processingFormat, frameCapacity: AVAudioFrameCount(file.length)),
    (try? file.read(into: input)) != nil,
    let output = AVAudioPCMBuffer(
      pcmFormat: format, frameCapacity: AVAudioFrameCount(Double(file.length) * rate / file.processingFormat.sampleRate) + 4096)
  else { return nil }
  var fed = false
  var error: NSError?
  converter.convert(to: output, error: &error) { _, status in
    if fed { status.pointee = .endOfStream; return nil }
    fed = true
    status.pointee = .haveData
    return input
  }
  return error == nil && output.frameLength > 0 ? output : nil
}

func seconds(_ buffer: AVAudioPCMBuffer) -> Double { Double(buffer.frameLength) / rate }

func signature(_ buffer: AVAudioPCMBuffer, from start: Double = 0, length: Double? = nil) -> SHSignature? {
  let first = max(0, Int(start * rate))
  let count = min(Int((length ?? seconds(buffer)) * rate), Int(buffer.frameLength) - first)
  guard count > Int(rate), let part = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: AVAudioFrameCount(count)) else { return nil }
  part.frameLength = AVAudioFrameCount(count)
  memcpy(part.floatChannelData![0], buffer.floatChannelData![0] + first, count * MemoryLayout<Float>.size)
  let generator = SHSignatureGenerator()
  do { try generator.append(part, at: nil) } catch { return nil }
  return generator.signature()
}

// MARK: answers

let outputLock = NSLock()
func say(_ answer: [String: Any]) {
  guard var line = try? JSONSerialization.data(withJSONObject: answer, options: [.withoutEscapingSlashes]) else { return }
  line.append(10)
  outputLock.withLock { FileHandle.standardOutput.write(line) }
}

/// Asks the public catalog one question at a time, with a pause between them.
actor Shazam {
  private var last = Date.distantPast
  private var queue: Task<Void, Never>?

  func ask(_ signature: SHSignature, now: Bool) async -> [String: Any] {
    if now { return await askNow(signature) }
    let previous = queue
    let turn = Task { () -> [String: Any] in
      await previous?.value
      return await self.askNow(signature)
    }
    queue = Task { _ = await turn.value }
    return await turn.value
  }

  private func askNow(_ signature: SHSignature) async -> [String: Any] {
    var problem = ""
    for pause in [0.25, 2, 5] {  // the first questions fail while the system gets its token
      let wait = pause - Date().timeIntervalSince(last)
      if wait > 0 { try? await Task.sleep(nanoseconds: UInt64(wait * 1e9)) }
      let result = await SHSession().result(from: signature)
      last = Date()
      switch result {
      case .match(let match):
        return ["songs": match.mediaItems.prefix(5).map { item -> [String: Any] in
          ["title": item.title ?? "", "artist": item.artist ?? "", "isrc": item.isrc ?? "",
           "apple_music_url": item.appleMusicURL?.absoluteString ?? "", "offset": item.matchOffset, "skew": Double(item.frequencySkew)]
        }]
      case .noMatch: return ["songs": []]
      case .error(let error, _): problem = "\((error as NSError).domain) \((error as NSError).code)"
      @unknown default: return ["songs": []]
      }
    }
    return ["error": problem]
  }
}
let shazam = Shazam()

// MARK: requests

func read(_ request: [String: Any]) async -> [String: Any] {
  guard let path = request["path"] as? String, let audio = decode(path) else { return ["error": "unreadable"] }
  let length = seconds(audio)
  var answer: [String: Any] = ["length": length]
  if let target = request["print"] as? String, let whole = signature(audio) {
    let parts = stride(from: 0, to: max(length - 2.5, 0.1), by: printStep).compactMap { signature(audio, from: $0, length: printStep)?.dataRepresentation }
    let encoder = PropertyListEncoder()
    encoder.outputFormat = .binary
    if let data = try? encoder.encode(Print(length: length, whole: whole.dataRepresentation, parts: parts)),
      (try? data.write(to: URL(fileURLWithPath: target), options: .atomic)) != nil
    { answer["printed"] = true }
  }
  if request["ask"] as? Bool == true {
    let count = max(1, min(askMost, Int(((length - 2) / askLength).rounded(.up))))
    var parts: [[String: Any]] = []
    var titles: [String] = []
    // First the start, the end and the middle. The rest only when these three do not agree.
    let order = count > 3 ? [0, count - 1, count / 2] + (1..<count - 1).filter { $0 != count / 2 } : Array(0..<count)
    for index in order {
      if parts.count == 3, Set(titles).count == 1 { break }
      let start = count == 1 ? 0 : (length - askLength) * Double(index) / Double(count - 1)
      guard let part = signature(audio, from: start, length: askLength) else { continue }
      var heard = await shazam.ask(part, now: request["now"] as? Bool == true)
      heard["at"] = start
      titles.append(((heard["songs"] as? [[String: Any]])?.first?["title"] as? String ?? "").lowercased())
      parts.append(heard)
      if heard["error"] != nil { break }
    }
    answer["parts"] = parts.sorted { ($0["at"] as? Double ?? 0) < ($1["at"] as? Double ?? 0) }
  }
  return answer
}

func match(_ request: [String: Any]) async {
  let seq = request["seq"] ?? 0
  let paths = request["prints"] as? [String] ?? []
  let only = (request["only"] as? [String]).map(Set.init)
  let key = SHMediaItemProperty(rawValue: "sound")
  let catalog = SHCustomCatalog()
  var prints: [String: Print] = [:]
  for path in paths {
    let name = URL(fileURLWithPath: path).deletingPathExtension().lastPathComponent
    guard let data = FileManager.default.contents(atPath: path), let print = try? PropertyListDecoder().decode(Print.self, from: data),
      let whole = try? SHSignature(dataRepresentation: print.whole),
      (try? catalog.addReferenceSignature(whole, representing: [SHMediaItem(properties: [key: name])])) != nil
    else { continue }
    prints[name] = print
  }
  let all = prints
  await withTaskGroup(of: Void.self) { group in
    var waiting = all.keys.filter { only?.contains($0) ?? true }.makeIterator()
    func next() {
      guard let name = waiting.next(), let print = all[name] else { return }
      group.addTask {
        let session = SHSession(catalog: catalog)
        var hits: [String: [[Double]]] = [:]
        for (index, part) in print.parts.enumerated() {
          guard let query = try? SHSignature(dataRepresentation: part), case .match(let found) = await session.result(from: query) else { continue }
          for item in found.mediaItems {
            guard let other = item[key] as? String, other != name else { continue }
            hits[other, default: []].append([Double(index) * printStep, item.matchOffset, Double(item.frequencySkew)])
          }
        }
        for (other, found) in hits {
          say(["seq": seq, "sound": name, "in": other, "length": print.length, "in_length": all[other]?.length ?? 0, "parts": print.parts.count, "hits": found])
        }
      }
    }
    for _ in 0..<8 { next() }
    for await _ in group { next() }
  }
  say(["seq": seq, "done": true, "prints": all.count])
}

actor Slots {
  private var free = 4
  private var waiting: [CheckedContinuation<Void, Never>] = []
  func take() async {
    if free > 0 { free -= 1 } else { await withCheckedContinuation { waiting.append($0) } }
  }
  func give() { if waiting.isEmpty { free += 1 } else { waiting.removeFirst().resume() } }
}
let slots = Slots()

let input = Thread {
  while let line = readLine() {
    guard let request = try? JSONSerialization.jsonObject(with: Data(line.utf8)) as? [String: Any] else { continue }
    Task {
      await slots.take()
      if request["cmd"] as? String == "match" {
        await match(request)
      } else {
        var answer = await read(request)
        answer["seq"] = request["seq"] ?? 0
        say(answer)
      }
      await slots.give()
    }
  }
  exit(0)
}
input.start()
RunLoop.main.run()
