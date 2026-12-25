// Main display -> H.264 access units on stdout (ScreenCaptureKit + VideoToolbox, hardware only).
// Built by scripts/install-screen-stream.sh, run by gateway/stream.py as a child process.
// stdout: <I len><B flags(bit0=key)><d capture unix ms> little-endian, then Annex-B AU; len 0 = 1 s heartbeat.
// stdin : JSON lines {"keyframe":true} | {"pause":bool} | {"bitrate":bps}; EOF = exit.
// Exits non-zero without a display, a hardware encoder or an awake screen: the page then falls back to JPEG.
import CoreMedia
import CoreVideo
import Foundation
import ScreenCaptureKit
import VideoToolbox

func die(_ m: String) -> Never { FileHandle.standardError.write((m + "\n").data(using: .utf8)!); exit(1) }
// Encoder callbacks and the heartbeat write from different threads; a torn write would corrupt the stream.
let outLock = NSLock()
func writeFrame(_ au: Data, flags: UInt8, ts: Double) {
    var out = Data(capacity: 13 + au.count)
    var l = UInt32(au.count).littleEndian, t = ts.bitPattern.littleEndian
    withUnsafeBytes(of: &l) { out.append(contentsOf: $0) }
    out.append(flags)
    withUnsafeBytes(of: &t) { out.append(contentsOf: $0) }
    out.append(au)
    outLock.lock(); defer { outLock.unlock() }
    FileHandle.standardOutput.write(out)
}
func arg(_ n: String, _ d: Int) -> Int {
    let a = CommandLine.arguments
    if let i = a.firstIndex(of: "--" + n), i + 1 < a.count, let v = Int(a[i + 1]) { return v }
    return d
}

final class Streamer: NSObject, SCStreamOutput, SCStreamDelegate {
    let fps = arg("fps", 30)
    let bitrate = arg("bitrate", 1_500_000)
    let q = DispatchQueue(label: "enc")
    var session: VTCompressionSession!
    var stream: SCStream!
    var last: CVPixelBuffer?
    var lastNew = DispatchTime.now()
    var refines = 0
    var forceKey = true
    var n: Int64 = 0
    let rcfps = arg("rcfps", 30) // rate control clock: skipped frames must not fatten the next one
    var paused = false, dirtyTs: Double? = nil

    func start() async throws {
        let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: true)
        guard let d = content.displays.first(where: { $0.displayID == CGMainDisplayID() }) else { die("no display") }
        let px = CGDisplayCopyDisplayMode(d.displayID).map { ($0.pixelWidth, $0.pixelHeight) } ?? (d.width, d.height)
        let w = min(arg("width", 1440), px.0) & ~1
        let h = Int((Double(w) * Double(px.1) / Double(px.0)).rounded()) & ~1
        try makeEncoder(w, h)
        let c = SCStreamConfiguration()
        c.width = w; c.height = h
        c.minimumFrameInterval = CMTime(value: 1, timescale: CMTimeScale(fps))
        c.pixelFormat = kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange
        c.queueDepth = 5
        c.showsCursor = true
        stream = SCStream(filter: SCContentFilter(display: d, excludingWindows: []), configuration: c, delegate: self)
        try stream.addStreamOutput(self, type: .screen, sampleHandlerQueue: q)
        try await stream.startCapture()
    }

    func makeEncoder(_ w: Int, _ h: Int) throws {
        let spec = [kVTVideoEncoderSpecification_RequireHardwareAcceleratedVideoEncoder: true,
                    kVTVideoEncoderSpecification_EnableLowLatencyRateControl: true] as CFDictionary
        let rc = VTCompressionSessionCreate(allocator: nil, width: Int32(w), height: Int32(h), codecType: kCMVideoCodecType_H264,
            encoderSpecification: spec, imageBufferAttributes: nil, compressedDataAllocator: nil,
            outputCallback: nil, refcon: nil, compressionSessionOut: &session)
        if rc != noErr { die("no hardware encoder: \(rc)") }
        func set(_ k: CFString, _ v: Any) {
            let r = VTSessionSetProperty(session, key: k, value: v as CFTypeRef)
            if r != noErr { FileHandle.standardError.write("prop \(k): \(r)\n".data(using: .utf8)!) }
        }
        set(kVTCompressionPropertyKey_RealTime, true)
        set(kVTCompressionPropertyKey_AllowFrameReordering, false)
        set(kVTCompressionPropertyKey_ProfileLevel, kVTProfileLevel_H264_ConstrainedHigh_AutoLevel)
        set(kVTCompressionPropertyKey_ExpectedFrameRate, rcfps > 0 ? rcfps : fps)
        set(kVTCompressionPropertyKey_AverageBitRate, bitrate)
        set(kVTCompressionPropertyKey_MaxKeyFrameInterval, 100_000)
        VTCompressionSessionPrepareToEncodeFrames(session)
    }

    func stream(_ s: SCStream, didOutputSampleBuffer sb: CMSampleBuffer, of type: SCStreamOutputType) {
        guard type == .screen, let px = sb.imageBuffer,
              let at = CMSampleBufferGetSampleAttachmentsArray(sb, createIfNecessary: false) as? [[SCStreamFrameInfo: Any]],
              let st = at.first?[.status] as? Int, SCFrameStatus(rawValue: st) == .complete else { return }
        let age = CMTimeGetSeconds(CMTimeSubtract(CMClockGetTime(CMClockGetHostTimeClock()), sb.presentationTimeStamp))
        last = px; lastNew = .now(); refines = 6
        let ts = Date().timeIntervalSince1970 * 1000 - age * 1000
        if paused { dirtyTs = ts } else { encode(px, ts) }
    }
    func stream(_ s: SCStream, didStopWithError e: Error) { die("capture stopped: \(e)") }

    // An idle screen sends nothing, so a late keyframe or a sharper picture must come from the last frame.
    func tick() {
        guard let px = last, !paused else { return }
        let quiet = DispatchTime.now().uptimeNanoseconds - lastNew.uptimeNanoseconds > 100_000_000
        if forceKey || (quiet && refines > 0) {
            if quiet { refines -= 1 }
            encode(px, Date().timeIntervalSince1970 * 1000)
        }
    }

    func encode(_ px: CVPixelBuffer, _ ts: Double) {
        let props = forceKey ? [kVTEncodeFrameOptionKey_ForceKeyFrame: true] as CFDictionary : nil
        forceKey = false; n += 1
        VTCompressionSessionEncodeFrame(session, imageBuffer: px, presentationTimeStamp: rcfps > 0 ? CMTime(value: n, timescale: CMTimeScale(rcfps)) : CMTime(value: Int64(ts * 1000), timescale: 1_000_000),
            duration: .invalid, frameProperties: props, infoFlagsOut: nil) { rc, _, sb in
            if rc == noErr, let sb { self.emit(sb, ts) }
        }
    }

    func emit(_ sb: CMSampleBuffer, _ ts: Double) {
        guard let bb = CMSampleBufferGetDataBuffer(sb), let fd = CMSampleBufferGetFormatDescription(sb) else { return }
        let at = CMSampleBufferGetSampleAttachmentsArray(sb, createIfNecessary: false) as? [[CFString: Any]]
        let key = !((at?.first?[kCMSampleAttachmentKey_NotSync] as? Bool) ?? false)
        let sc: [UInt8] = [0, 0, 0, 1]
        var au = Data()
        if key {
            for i in 0..<2 {
                var p: UnsafePointer<UInt8>?; var n = 0
                CMVideoFormatDescriptionGetH264ParameterSetAtIndex(fd, parameterSetIndex: i, parameterSetPointerOut: &p,
                    parameterSetSizeOut: &n, parameterSetCountOut: nil, nalUnitHeaderLengthOut: nil)
                if let p { au.append(contentsOf: sc); au.append(p, count: n) }
            }
        }
        var d = Data(count: CMBlockBufferGetDataLength(bb))
        let len = d.count
        d.withUnsafeMutableBytes { _ = CMBlockBufferCopyDataBytes(bb, atOffset: 0, dataLength: len, destination: $0.baseAddress!) }
        var o = 0
        while o + 4 <= len {
            let n = d[o..<(o + 4)].reduce(0) { $0 << 8 | Int($1) }
            au.append(contentsOf: sc); au.append(d[(o + 4)..<(o + 4 + n)]); o += 4 + n
        }
        writeFrame(au, flags: key ? 1 : 0, ts: ts)
    }
}

setvbuf(stdout, nil, _IONBF, 0)
signal(SIGPIPE, SIG_DFL)
let s = Streamer()
Task { do { try await s.start() } catch { die("start: \(error)") } }
let timer = DispatchSource.makeTimerSource(queue: s.q)
timer.schedule(deadline: .now() + 0.1, repeating: 0.05)
timer.setEventHandler { s.tick() }
timer.resume()
let heartbeat = DispatchSource.makeTimerSource(queue: DispatchQueue(label: "heartbeat"))
heartbeat.schedule(deadline: .now(), repeating: 1)
heartbeat.setEventHandler {
    if CGDisplayIsAsleep(CGMainDisplayID()) != 0 { die("display asleep") }
    writeFrame(Data(), flags: 0, ts: Date().timeIntervalSince1970 * 1000)
}
heartbeat.resume()
Thread.detachNewThread {
    while let line = readLine() {
        guard let m = try? JSONSerialization.jsonObject(with: Data(line.utf8)) as? [String: Any] else { continue }
        s.q.async {
            if m["keyframe"] as? Bool == true { s.forceKey = true }
            if let p = m["pause"] as? Bool {
                s.paused = p
                if !p, let ts = s.dirtyTs, let px = s.last { s.dirtyTs = nil; s.encode(px, ts) }
            }
            if let b = m["bitrate"] as? Int, s.session != nil {
                VTSessionSetProperty(s.session, key: kVTCompressionPropertyKey_AverageBitRate, value: b as CFNumber)
            }
        }
    }
    exit(0)
}
dispatchMain()
