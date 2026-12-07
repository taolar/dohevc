import Foundation
import AVFoundation
import VideoToolbox
import CoreMedia
import CoreVideo
import AudioToolbox

// MARK: - Helper: FourCC String
func fourCCString(_ code: FourCharCode) -> String {
    let bytes: [CChar] = [
        CChar(truncatingIfNeeded: (code >> 24) & 0xFF),
        CChar(truncatingIfNeeded: (code >> 16) & 0xFF),
        CChar(truncatingIfNeeded: (code >> 8) & 0xFF),
        CChar(truncatingIfNeeded: code & 0xFF),
        0
    ]
    return String(cString: bytes).trimmingCharacters(in: .whitespaces)
}

func printUsage() {
    fputs("""
    Usage:
      dohevc_engine --probe <input_path>
      dohevc_engine <input_path> <output_path> <bitrate_bps> [--8bit]
    \n
    """, stderr)
}

let args = CommandLine.arguments
guard args.count >= 3 else {
    printUsage()
    exit(1)
}

let isProbeOnly = (args[1] == "--probe")
let inputPath = isProbeOnly ? args[2] : args[1]
let inputURL = URL(fileURLWithPath: inputPath)

let asset = AVURLAsset(url: inputURL, options: [AVURLAssetPreferPreciseDurationAndTimingKey: true])
let loadSem = DispatchSemaphore(value: 0)

var assetDurationSeconds: Double = 0
var videoTracks: [AVAssetTrack] = []
var audioTracks: [AVAssetTrack] = []
var assetMetadata: [AVMetadataItem] = []
var loadError: Error? = nil

Task {
    do {
        let duration = try await asset.load(.duration)
        assetDurationSeconds = CMTimeGetSeconds(duration)
        videoTracks = try await asset.loadTracks(withMediaType: .video)
        audioTracks = try await asset.loadTracks(withMediaType: .audio)
        assetMetadata = (try? await asset.load(.metadata)) ?? []
    } catch {
        loadError = error
    }
    loadSem.signal()
}
loadSem.wait()

if let err = loadError {
    fputs("Error loading asset: \(err.localizedDescription)\n", stderr)
    exit(1)
}

guard let videoTrack = videoTracks.first else {
    fputs("Error: no video track found in \(inputPath)\n", stderr)
    exit(2)
}

let trackSem = DispatchSemaphore(value: 0)
var naturalSize = CGSize.zero
var preferredTransform = CGAffineTransform.identity
var nominalFrameRate: Float = 0.0
var minFrameDuration = CMTime.invalid
var naturalTimeScale: CMTimeScale = 60000
var estimatedDataRate: Float = 0.0
var formatDescriptions: [CMFormatDescription] = []
var audioFormatDescriptions: [CMFormatDescription] = []
var trackLoadError: Error? = nil

Task {
    do {
        naturalSize = try await videoTrack.load(.naturalSize)
        preferredTransform = try await videoTrack.load(.preferredTransform)
        nominalFrameRate = try await videoTrack.load(.nominalFrameRate)
        minFrameDuration = (try? await videoTrack.load(.minFrameDuration)) ?? .invalid
        naturalTimeScale = try await videoTrack.load(.naturalTimeScale)
        estimatedDataRate = (try? await videoTrack.load(.estimatedDataRate)) ?? 0.0
        formatDescriptions = try await videoTrack.load(.formatDescriptions)
        if let aTrack = audioTracks.first {
            audioFormatDescriptions = try await aTrack.load(.formatDescriptions)
        }
    } catch {
        trackLoadError = error
    }
    trackSem.signal()
}
trackSem.wait()

if let err = trackLoadError {
    fputs("Error loading track properties: \(err.localizedDescription)\n", stderr)
    exit(1)
}

var videoCodec = "unknown"
var sourceIs10Bit = false
var colorPrimaries: String = AVVideoColorPrimaries_ITU_R_709_2
var transferFunction: String = AVVideoTransferFunction_ITU_R_709_2
var ycbcrMatrix: String = AVVideoYCbCrMatrix_ITU_R_709_2
var hasExplicitColorTags = false

if let firstDesc = formatDescriptions.first {
    videoCodec = fourCCString(CMFormatDescriptionGetMediaSubType(firstDesc))
    let dim = CMVideoFormatDescriptionGetDimensions(firstDesc)
    if naturalSize.width <= 0 || naturalSize.height <= 0 {
        naturalSize = CGSize(width: Int(dim.width), height: Int(dim.height))
    }
    if let exts = CMFormatDescriptionGetExtensions(firstDesc) as? [String: Any] {
        if let depth = exts["BitsPerComponent"] as? Int, depth >= 10 {
            sourceIs10Bit = true
        }
        if let atoms = exts["SampleDescriptionExtensionAtoms"] as? [String: Data] {
            if let hvcc = atoms["hvcC"], hvcc.count >= 18 {
                let profile = hvcc[1] & 0x1F
                let bitDepthLuma = (hvcc[16] & 0x07) + 8
                if profile == 2 || bitDepthLuma >= 10 {
                    sourceIs10Bit = true
                }
            }
            if atoms["dvcC"] != nil || atoms["dvvC"] != nil {
                sourceIs10Bit = true
            }
        }
        if let cp = exts[kCMFormatDescriptionExtension_ColorPrimaries as String] as? String {
            colorPrimaries = cp
            hasExplicitColorTags = true
        }
        if let tf = exts[kCMFormatDescriptionExtension_TransferFunction as String] as? String {
            transferFunction = tf
            hasExplicitColorTags = true
        }
        if let ym = exts[kCMFormatDescriptionExtension_YCbCrMatrix as String] as? String {
            ycbcrMatrix = ym
            hasExplicitColorTags = true
        }
    }
}

let isHDR = (transferFunction == AVVideoTransferFunction_ITU_R_2100_HLG ||
             transferFunction == AVVideoTransferFunction_SMPTE_ST_2084_PQ ||
             transferFunction.lowercased().contains("hlg") ||
             transferFunction.lowercased().contains("2084"))
if isHDR {
    sourceIs10Bit = true
}

let width = Int(round(naturalSize.width))
let height = Int(round(naturalSize.height))
let transformedRect = CGRect(origin: .zero, size: naturalSize).applying(preferredTransform)
let displayWidth = Int(round(abs(transformedRect.width)))
let displayHeight = Int(round(abs(transformedRect.height)))

var fps = Double(nominalFrameRate)
if fps <= 0.1 && minFrameDuration.isValid && minFrameDuration.seconds > 0 {
    fps = 1.0 / minFrameDuration.seconds
}
if fps <= 0.1 {
    fps = 30.0
}

var audioCodec = "none"
var origAudioChannels: Int = 0
var origAudioSampleRate: Double = 0.0
if let aDesc = audioFormatDescriptions.first {
    audioCodec = fourCCString(CMFormatDescriptionGetMediaSubType(aDesc))
    if let asbdPtr = CMAudioFormatDescriptionGetStreamBasicDescription(aDesc) {
        let asbd = asbdPtr.pointee
        origAudioChannels = Int(asbd.mChannelsPerFrame)
        origAudioSampleRate = asbd.mSampleRate
    }
}

if isProbeOnly {
    let info: [String: Any] = [
        "width": width,
        "height": height,
        "display_width": displayWidth > 0 ? displayWidth : width,
        "display_height": displayHeight > 0 ? displayHeight : height,
        "fps": fps,
        "duration": assetDurationSeconds.isFinite ? assetDurationSeconds : 0.0,
        "video_codec": videoCodec,
        "video_bitrate": Double(estimatedDataRate),
        "is_10bit": sourceIs10Bit,
        "is_hdr": isHDR,
        "color_primaries": colorPrimaries,
        "transfer_function": transferFunction,
        "ycbcr_matrix": ycbcrMatrix,
        "audio_codec": audioCodec,
        "audio_channels": origAudioChannels,
        "audio_sample_rate": origAudioSampleRate
    ]
    if let jsonData = try? JSONSerialization.data(withJSONObject: info, options: []),
       let jsonStr = String(data: jsonData, encoding: .utf8) {
        print(jsonStr)
        exit(0)
    }
    exit(1)
}

guard args.count >= 4 else {
    printUsage()
    exit(1)
}

let outputPath = args[2]
guard let bitrateBps = Int(args[3]), bitrateBps > 0 else {
    fputs("Error: invalid bitrate_bps\n", stderr)
    exit(1)
}
let force8BitFlag = args.contains("--8bit")
let outputURL = URL(fileURLWithPath: outputPath)
let targetDuration = max(0.001, assetDurationSeconds.isFinite ? assetDurationSeconds : 0.001)
let prefer10Bit = !force8BitFlag && (max(width, height) >= 720 || sourceIs10Bit || isHDR)

func runTranscode(use10Bit: Bool, allowAudioPassthrough: Bool) -> Bool {
    if FileManager.default.fileExists(atPath: outputPath) {
        try? FileManager.default.removeItem(at: outputURL)
    }

    let reader: AVAssetReader
    do {
        reader = try AVAssetReader(asset: asset)
    } catch {
        fputs("Error creating AVAssetReader: \(error.localizedDescription)\n", stderr)
        return false
    }

    let pixelFormat = use10Bit
        ? kCVPixelFormatType_420YpCbCr10BiPlanarVideoRange
        : kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange

    let videoReaderSettings: [String: Any] = [
        kCVPixelBufferPixelFormatTypeKey as String: pixelFormat
    ]
    let videoReaderOutput = AVAssetReaderTrackOutput(track: videoTrack, outputSettings: videoReaderSettings)
    videoReaderOutput.alwaysCopiesSampleData = false

    guard reader.canAdd(videoReaderOutput) else {
        fputs("Error: cannot add video reader output\n", stderr)
        return false
    }
    reader.add(videoReaderOutput)

    let writer: AVAssetWriter
    do {
        writer = try AVAssetWriter(outputURL: outputURL, fileType: .mp4)
    } catch {
        fputs("Error creating AVAssetWriter: \(error.localizedDescription)\n", stderr)
        return false
    }
    writer.shouldOptimizeForNetworkUse = true
    if !assetMetadata.isEmpty {
        writer.metadata = assetMetadata
    }

    let encoderSpec: [String: Any] = [
        kVTVideoEncoderSpecification_RequireHardwareAcceleratedVideoEncoder as String: true
    ]
    let profileLevel = use10Bit
        ? (kVTProfileLevel_HEVC_Main10_AutoLevel as String)
        : (kVTProfileLevel_HEVC_Main_AutoLevel as String)

    var compressionProps: [String: Any] = [
        AVVideoAverageBitRateKey: bitrateBps,
        AVVideoProfileLevelKey: profileLevel,
        AVVideoAllowFrameReorderingKey: true,
        AVVideoExpectedSourceFrameRateKey: fps,
        kVTCompressionPropertyKey_RealTime as String: false,
        kVTCompressionPropertyKey_MaximizePowerEfficiency as String: false,
        kVTCompressionPropertyKey_PrioritizeEncodingSpeedOverQuality as String: false
    ]

    // Preserve HDR10 static metadata if present on source format description
    if let firstDesc = formatDescriptions.first,
       let exts = CMFormatDescriptionGetExtensions(firstDesc) as? [String: Any] {
        if let mdcv = exts[kCMFormatDescriptionExtension_MasteringDisplayColorVolume as String] {
            compressionProps[kVTCompressionPropertyKey_MasteringDisplayColorVolume as String] = mdcv
        }
        if let clli = exts[kCMFormatDescriptionExtension_ContentLightLevelInfo as String] {
            compressionProps[kVTCompressionPropertyKey_ContentLightLevelInfo as String] = clli
        }
    }

    var videoWriterSettings: [String: Any] = [
        AVVideoCodecKey: AVVideoCodecType.hevc,
        AVVideoWidthKey: width,
        AVVideoHeightKey: height,
        AVVideoEncoderSpecificationKey: encoderSpec,
        AVVideoCompressionPropertiesKey: compressionProps
    ]

    if hasExplicitColorTags || isHDR {
        videoWriterSettings[AVVideoColorPropertiesKey] = [
            AVVideoColorPrimariesKey: colorPrimaries,
            AVVideoTransferFunctionKey: transferFunction,
            AVVideoYCbCrMatrixKey: ycbcrMatrix
        ]
    } else {
        videoWriterSettings[AVVideoColorPropertiesKey] = [
            AVVideoColorPrimariesKey: AVVideoColorPrimaries_ITU_R_709_2,
            AVVideoTransferFunctionKey: AVVideoTransferFunction_ITU_R_709_2,
            AVVideoYCbCrMatrixKey: AVVideoYCbCrMatrix_ITU_R_709_2
        ]
    }

    let videoWriterInput: AVAssetWriterInput
    if writer.canApply(outputSettings: videoWriterSettings, forMediaType: .video) {
        videoWriterInput = AVAssetWriterInput(mediaType: .video, outputSettings: videoWriterSettings)
    } else if !isHDR {
        videoWriterSettings[AVVideoColorPropertiesKey] = [
            AVVideoColorPrimariesKey: AVVideoColorPrimaries_ITU_R_709_2,
            AVVideoTransferFunctionKey: AVVideoTransferFunction_ITU_R_709_2,
            AVVideoYCbCrMatrixKey: AVVideoYCbCrMatrix_ITU_R_709_2
        ]
        guard writer.canApply(outputSettings: videoWriterSettings, forMediaType: .video) else {
            fputs("Error: writer cannot apply video output settings (10bit=\(use10Bit))\n", stderr)
            return false
        }
        videoWriterInput = AVAssetWriterInput(mediaType: .video, outputSettings: videoWriterSettings)
    } else {
        fputs("Error: writer rejected HDR video output settings\n", stderr)
        return false
    }

    videoWriterInput.expectsMediaDataInRealTime = false
    videoWriterInput.transform = preferredTransform
    if naturalTimeScale > 0 {
        videoWriterInput.mediaTimeScale = naturalTimeScale
    }

    guard writer.canAdd(videoWriterInput) else {
        fputs("Error: cannot add video writer input\n", stderr)
        return false
    }
    writer.add(videoWriterInput)

    var audioReaderOutput: AVAssetReaderTrackOutput? = nil
    var audioWriterInput: AVAssetWriterInput? = nil
    var usedAudioPassthrough = false

    if let audioTrack = audioTracks.first {
        let aDesc = audioFormatDescriptions.first
        let subType = aDesc.map { CMFormatDescriptionGetMediaSubType($0) } ?? 0
        let isAAC = (subType == kAudioFormatMPEG4AAC)

        if allowAudioPassthrough && isAAC, let validDesc = aDesc {
            let aOut = AVAssetReaderTrackOutput(track: audioTrack, outputSettings: nil)
            aOut.alwaysCopiesSampleData = false
            let aIn = AVAssetWriterInput(mediaType: .audio, outputSettings: nil, sourceFormatHint: validDesc)
            aIn.expectsMediaDataInRealTime = false
            if reader.canAdd(aOut) && writer.canAdd(aIn) {
                reader.add(aOut)
                writer.add(aIn)
                audioReaderOutput = aOut
                audioWriterInput = aIn
                usedAudioPassthrough = true
            }
        }

        if audioReaderOutput == nil {
            let outChannels = max(1, min(2, origAudioChannels > 0 ? origAudioChannels : 2))
            let outSampleRate: Double = (origAudioSampleRate > 0 && abs(origAudioSampleRate - 44100.0) < 100.0) ? 44100.0 : 48000.0
            let audioReadSettings: [String: Any] = [
                AVFormatIDKey: kAudioFormatLinearPCM,
                AVSampleRateKey: outSampleRate,
                AVNumberOfChannelsKey: outChannels,
                AVLinearPCMBitDepthKey: 16,
                AVLinearPCMIsFloatKey: false,
                AVLinearPCMIsBigEndianKey: false,
                AVLinearPCMIsNonInterleaved: false
            ]
            let aOut = AVAssetReaderTrackOutput(track: audioTrack, outputSettings: audioReadSettings)
            aOut.alwaysCopiesSampleData = false
            let aBitrate = (outChannels == 1) ? 128_000 : 256_000
            let aWriteSettings: [String: Any] = [
                AVFormatIDKey: kAudioFormatMPEG4AAC,
                AVEncoderBitRateKey: aBitrate,
                AVSampleRateKey: outSampleRate,
                AVNumberOfChannelsKey: outChannels
            ]
            let aIn = AVAssetWriterInput(mediaType: .audio, outputSettings: aWriteSettings)
            aIn.expectsMediaDataInRealTime = false
            if reader.canAdd(aOut) && writer.canAdd(aIn) {
                reader.add(aOut)
                writer.add(aIn)
                audioReaderOutput = aOut
                audioWriterInput = aIn
            }
        }
    }

    guard reader.startReading() else {
        fputs("Error starting reader: \(String(describing: reader.error))\n", stderr)
        return false
    }
    guard writer.startWriting() else {
        fputs("Error starting writer: \(String(describing: writer.error))\n", stderr)
        return false
    }
    writer.startSession(atSourceTime: .zero)

    let startTime = Date()
    let group = DispatchGroup()

    let videoQueue = DispatchQueue(label: "io.github.taolar.dohevc.video", qos: .userInitiated)
    group.enter()
    var videoFinished = false
    var videoFailed = false
    var audioFailed = false
    var frameCount: Int64 = 0
    var lastPrintTime = Date(timeIntervalSince1970: 0)
    var lastPrintPct: Int = -2

    videoWriterInput.requestMediaDataWhenReady(on: videoQueue) {
        if videoFinished { return }
        while videoWriterInput.isReadyForMoreMediaData {
            var shouldStop = false
            autoreleasepool {
                if let sampleBuffer = videoReaderOutput.copyNextSampleBuffer() {
                    if !videoWriterInput.append(sampleBuffer) {
                        videoFailed = true
                        shouldStop = true
                        return
                    }
                    frameCount += 1
                    let pts = CMSampleBufferGetPresentationTimeStamp(sampleBuffer).seconds
                    if targetDuration > 0 && pts.isFinite {
                        let pct = min(100, max(0, Int((pts / targetDuration) * 100.0)))
                        let now = Date()
                        if pct >= lastPrintPct + 2 || now.timeIntervalSince(lastPrintTime) >= 0.3 {
                            let elapsed = now.timeIntervalSince(startTime)
                            let speedX = elapsed > 0 ? pts / elapsed : 0
                            let encodeFps = elapsed > 0 ? Double(frameCount) / elapsed : 0
                            print(String(format: "PROGRESS %d %lld %.2f %.2f %.2f",
                                         pct, frameCount, encodeFps, speedX, pts))
                            fflush(stdout)
                            lastPrintPct = pct
                            lastPrintTime = now
                        }
                    }
                } else {
                    shouldStop = true
                }
            }
            if shouldStop {
                if !videoFinished {
                    videoFinished = true
                    videoWriterInput.markAsFinished()
                    group.leave()
                }
                break
            }
        }
    }

    if let aOut = audioReaderOutput, let aIn = audioWriterInput {
        let audioQueue = DispatchQueue(label: "io.github.taolar.dohevc.audio", qos: .userInitiated)
        group.enter()
        var audioFinished = false
        aIn.requestMediaDataWhenReady(on: audioQueue) {
            if audioFinished { return }
            while aIn.isReadyForMoreMediaData {
                var shouldStop = false
                autoreleasepool {
                    if let sampleBuffer = aOut.copyNextSampleBuffer() {
                        if !aIn.append(sampleBuffer) {
                            audioFailed = true
                            shouldStop = true
                        }
                    } else {
                        shouldStop = true
                    }
                }
                if shouldStop {
                    if !audioFinished {
                        audioFinished = true
                        aIn.markAsFinished()
                        group.leave()
                    }
                    break
                }
            }
        }
    }

    group.wait()

    if videoFailed || audioFailed || reader.status == .failed {
        writer.cancelWriting()
        if audioFailed && usedAudioPassthrough && !videoFailed {
            fputs("Notice: AAC passthrough rejected on sample append, retrying with AAC re-encode...\n", stderr)
            return runTranscode(use10Bit: use10Bit, allowAudioPassthrough: false)
        }
        fputs("Error during transcode: reader=\(String(describing: reader.error)) writer=\(String(describing: writer.error))\n", stderr)
        return false
    }

    let finishSem = DispatchSemaphore(value: 0)
    writer.finishWriting {
        finishSem.signal()
    }
    finishSem.wait()

    if writer.status != .completed {
        if usedAudioPassthrough {
            fputs("Notice: finishWriting failed with audio passthrough, retrying with AAC re-encode...\n", stderr)
            return runTranscode(use10Bit: use10Bit, allowAudioPassthrough: false)
        }
        fputs("Error finishing writer: \(String(describing: writer.error))\n", stderr)
        return false
    }

    let totalElapsed = max(0.001, Date().timeIntervalSince(startTime))
    let avgFps = Double(frameCount) / totalElapsed
    let avgSpeedX = targetDuration / totalElapsed
    print(String(format: "DONE %lld %.3f %.2f %.2f %@",
                 frameCount, totalElapsed, avgFps, avgSpeedX,
                 use10Bit ? "10bit" : "8bit"))
    fflush(stdout)
    return true
}

if prefer10Bit {
    if runTranscode(use10Bit: true, allowAudioPassthrough: true) {
        exit(0)
    }
    if isHDR {
        fputs("Error: HDR video failed Main10 hardware encoding; refusing to downgrade HDR to 8-bit.\n", stderr)
        exit(1)
    }
    fputs("Warning: Main10 encoding failed for \(width)x\(height), falling back to 8-bit HEVC Main...\n", stderr)
    if runTranscode(use10Bit: false, allowAudioPassthrough: true) {
        exit(0)
    }
    exit(1)
} else {
    if runTranscode(use10Bit: false, allowAudioPassthrough: true) {
        exit(0)
    }
    exit(1)
}
