import AppKit
import SwiftUI
import Foundation
import Darwin

// MARK: - Payload models (all optional, tolerant to server evolution)

struct PillCooldown: Codable, Sendable {
    var resetAt: String?
    var reason: String?
    var recordedAt: String?
}

struct PillToday: Codable, Sendable {
    var calls: Double?
    var inputTokens: Double?
    var cachedInputTokens: Double?
    var uncachedInputTokens: Double?
    var outputTokens: Double?
    var cacheHitRatio: Double?
    var passRate: Double?
}

struct PillQuota: Codable, Sendable {
    var state: String?
    var remainingRatio: Double?
    var capDimension: String?
    var used: Double?
    var cap: Double?
    var balanceAmount: Double?
    var balanceCurrency: String?
    var balanceCap: Double?
    var cooldownResetAt: String?
    var cooldownRecordedAt: String?
    var cooldownReason: String?
}

struct PillMember: Codable, Sendable {
    var id: String?
    var name: String?
    var family: String?
    var paused: Bool?
    var pausedReason: String?
    var cooldown: PillCooldown?
    var isPm: Bool?
    var today: PillToday?
    var quota: PillQuota?
}

struct PillUsage: Codable, Sendable {
    var inputTokens: Double?
    var cachedInputTokens: Double?
    var uncachedInputTokens: Double?
    var outputTokens: Double?
}

struct PillRun: Codable, Sendable {
    var attemptId: String?
    var taskId: String?
    var member: String?
    var worker: String?
    var workerMember: String?
    var role: String?
    var mode: String?
    var model: String?
    var effort: String?
    var status: String?
    var outcome: String?
    var pid: Int?
    var pidAlive: Bool?
    var startedAt: String?
    var startedTs: Double?
    var updatedAt: String?
    var updatedTs: Double?
    var lastEvent: String?
    var durationMs: Double?
    var usage: PillUsage?
    var tokens: PillUsage?
    var error: String?
    var endedAt: String?

    var isActive: Bool {
        status == "running" && pidAlive != false
    }

    var isErrorState: Bool {
        status == "error" || status == "timeout" || outcome == "error" || outcome == "timeout"
    }

    var activityTimestamp: Double? {
        if let updated = updatedTs { return updated }
        if let started = startedTs { return started }
        let parser = DateFormatter()
        parser.locale = Locale(identifier: "en_US_POSIX")
        parser.dateFormat = "yyyy-MM-dd'T'HH:mm:ssZ"
        if let raw = updatedAt ?? startedAt, let date = parser.date(from: raw) {
            return date.timeIntervalSince1970
        }
        return nil
    }

    var runID: String {
        if let attempt = attemptId, !attempt.isEmpty { return attempt }
        if let task = taskId, !task.isEmpty { return task }
        return "\(worker ?? member ?? "run")-\(startedTs ?? 0)"
    }
}

struct PillTotals: Codable, Sendable {
    var calls: Double?
    var inputTokens: Double?
    var cachedInputTokens: Double?
    var uncachedInputTokens: Double?
    var outputTokens: Double?
}

struct PillBudget: Codable, Sendable {
    var day: String?
    var totals: PillTotals?
}

struct PillReport: Codable, Sendable {
    var ok: Bool?
    var cacheHitRatio: Double?
    var totalInputTokens: Double?
    var totalCachedInputTokens: Double?
    var totalUncachedInputTokens: Double?
    var firstPassRate: Double?
    var totalCalls: Double?
}

struct PillTimelineBucket: Codable, Sendable, Equatable {
    var hour: String?
    var label: String?
    var tokens: Double?
    var cached: Double?
    var uncached: Double?
    var output: Double?
    var calls: Double?
}

struct PillMemberTimeline: Codable, Sendable {
    var totalTokens: Double?
    var totalCalls: Double?
    var buckets: [PillTimelineBucket]?
}

struct PillTokenTimeline: Codable, Sendable {
    var bucketMinutes: Double?
    var windowHours: Double?
    var totalTokens: Double?
    var totalCalls: Double?
    var buckets: [PillTimelineBucket]?
    var byMember: [String: PillMemberTimeline]?
}

// Server payload field token_timeline (snake_case) decodes into tokenTimeline.
struct PillOverview: Codable, Sendable {
    var ok: Bool?
    var generatedAt: String?
    var activePm: String?
    var members: [PillMember]?
    var runs: [PillRun]?
    var report: PillReport?
    var budget: PillBudget?
    var tokenTimeline: PillTokenTimeline?
    var liveTail: [String]?
}

// MARK: - Theme & metrics

enum PillTheme {
    // Agent HUD native palette (Theme+Palettes.swift): pitch-black obsidian surface,
    // crisp white hairlines, strict three-step type scale, restrained semantic accents.
    static let surface = Color.black
    static let surfaceFill = Color.black
    static let hairline = Color.white.opacity(0.14)
    static let meterTrack = Color.white.opacity(0.14)
    static let divider = Color.white.opacity(0.10)
    static let track = Color.white.opacity(0.12)
    static let textPrimary = Color(red: 245.0 / 255.0, green: 245.0 / 255.0, blue: 247.0 / 255.0)
    static let textSecondary = Color(red: 152.0 / 255.0, green: 152.0 / 255.0, blue: 157.0 / 255.0)
    static let textTertiary = Color(red: 110.0 / 255.0, green: 110.0 / 255.0, blue: 115.0 / 255.0)
    static let idleText = Color(red: 154.0 / 255.0, green: 154.0 / 255.0, blue: 160.0 / 255.0)
    static let green = Color(red: 61.0 / 255.0, green: 220.0 / 255.0, blue: 132.0 / 255.0)
    static let amber = Color(red: 255.0 / 255.0, green: 210.0 / 255.0, blue: 63.0 / 255.0)
    static let red = Color(red: 255.0 / 255.0, green: 69.0 / 255.0, blue: 58.0 / 255.0)
    static let idle = Color(red: 110.0 / 255.0, green: 110.0 / 255.0, blue: 115.0 / 255.0)
    static let accent = Color(red: 96.0 / 255.0, green: 165.0 / 255.0, blue: 250.0 / 255.0)
    static let accentSoft = Color(red: 192.0 / 255.0, green: 132.0 / 255.0, blue: 252.0 / 255.0)
    static let crownGold = Color(red: 255.0 / 255.0, green: 210.0 / 255.0, blue: 63.0 / 255.0)
}

enum PillMetrics {
    static let standbyWidth: CGFloat = 142
    static let maxExpandedHeight: CGFloat = 640

    // Agent HUD native SimpleMeter proportions: 28pt rings, 15.5pt logo, 1.5pt ring.
    static let collapsedHeight: CGFloat = 42
    static let collapsedCornerRadius: CGFloat = 21
    static let expandedCornerRadius: CGFloat = 22
    static let circleSize: CGFloat = 28
    static let logoSize: CGFloat = 15.5
    static let circleSpacing: CGFloat = 10
    static let verticalCircleSpacing: CGFloat = 12
    static let quotaRingWidth: CGFloat = 1.5
    static let stripHorizontalPadding: CGFloat = 12
    static let stripSpacing: CGFloat = 10
    static let iconButtonSize: CGFloat = 14
    static let timerWidth: CGFloat = 34
    static let timerVerticalHeight: CGFloat = 14
    static let collapseButtonWidth: CGFloat = 18
    static let memberCardWidth: CGFloat = 372
    static let allCardWidth: CGFloat = 396
    static let panelHorizontalPadding: CGFloat = 16
    static let headerHeight: CGFloat = 46
    static let sessionRowHeight: CGFloat = 42
    static let teamRowHeight: CGFloat = 26
    static let footerHeight: CGFloat = 34
    static let memberHeaderHeight: CGFloat = 48
    static let metricsRowHeight: CGFloat = 26
    static let metricsVerticalPadding: CGFloat = 10
    static let bubbleGap: CGFloat = 6
    static let bubbleHeight: CGFloat = 26
    static let bubbleMaxWidth: CGFloat = 360
    static let bubbleCornerRadius: CGFloat = 13
    static let bubbleWindowHeight: CGFloat = 74
    static let bubblePointerHeight: CGFloat = 0
    static let bubblePointerWidth: CGFloat = 0
    static let bubbleEdgeMargin: CGFloat = 2
    static let sidePopupGap: CGFloat = 6
    static let flightStageHeight: CGFloat = 70
    static let verticalFlightBulge: CGFloat = 28
    static let memberTokenChartHeight: CGFloat = 76
    static let tokenBarsHeight: CGFloat = 42
    static let teamTokenChartHeight: CGFloat = 76
    static let teamTokenBarsHeight: CGFloat = 42
    static let planeSize: CGFloat = 8.5
    static let magnetSpringThreshold: CGFloat = 24
    static let topEdgeMargin: CGFloat = 6
    static let sideEdgeMargin: CGFloat = 6
    static let verticalStripPadding: CGFloat = 12

    static func circleTrackWidth(_ count: Int, vertical: Bool = false) -> CGFloat {
        guard count > 0 else { return 0 }
        let gap = vertical ? verticalCircleSpacing : circleSpacing
        return CGFloat(count) * circleSize + CGFloat(count - 1) * gap
    }

    static func timerSegmentWidth(activeCount: Int) -> CGFloat {
        activeCount > 1 ? 46 : timerWidth
    }

    static func runsListHeight(runCount: Int) -> CGFloat {
        let count = max(0, min(3, runCount))
        guard count > 0 else { return 0 }
        return 38 + CGFloat(count) * sessionRowHeight
    }

    static func memberRunsListHeight(runCount: Int) -> CGFloat {
        let count = max(0, min(2, runCount))
        guard count > 0 else { return 0 }
        return 38 + CGFloat(count) * sessionRowHeight
    }

    static func memberRunsSectionHeight(runCount: Int) -> CGFloat {
        memberRunsListHeight(runCount: runCount)
    }

    static func teamQuotaRowsHeight(memberCount: Int) -> CGFloat {
        16 + CGFloat(max(1, memberCount)) * teamRowHeight
    }

    static func metricsHeight(rows: Int) -> CGFloat {
        metricsVerticalPadding * 2 + CGFloat(max(1, rows)) * metricsRowHeight
    }

    static func allExpandedUnclampedHeight(memberCount: Int, activeRunCount: Int) -> CGFloat {
        var height = headerHeight
        height += 1 + teamQuotaRowsHeight(memberCount: memberCount)
        if activeRunCount > 0 {
            height += 1 + runsListHeight(runCount: activeRunCount)
        }
        height += 1 + teamTokenChartHeight
        height += 1 + footerHeight
        return height
    }

    static func allExpandedHeight(memberCount: Int, activeRunCount: Int) -> CGFloat {
        min(maxExpandedHeight, allExpandedUnclampedHeight(memberCount: memberCount, activeRunCount: activeRunCount))
    }

    static func memberDetailHeight(activeRunCount: Int, metricRows: Int = 2) -> CGFloat {
        var height = memberHeaderHeight
        height += 1 + metricsHeight(rows: metricRows)
        if activeRunCount > 0 {
            height += 1 + memberRunsSectionHeight(runCount: activeRunCount)
        }
        height += 1 + memberTokenChartHeight
        height += 1 + footerHeight
        return height
    }
}

enum DockEdge: String, CaseIterable, Sendable {
    case top
    case left
    case right

    var isVertical: Bool { self != .top }
}

enum ExpandMode: Equatable, Sendable {
    case collapsed
    case all
    case member(String)

    var isExpanded: Bool {
        if case .collapsed = self { return false }
        return true
    }
}

enum BubbleKind: String, Equatable, Sendable {
    case hover
    case event
    case completion
    case error
    case revive
    case daily
    case demo

    var priority: Int {
        switch self {
        case .hover: return 100
        case .revive: return 86
        case .completion: return 84
        case .error: return 82
        case .demo: return 72
        case .daily: return 64
        case .event: return 40
        }
    }
}

struct SpeechBubbleMessage: Equatable, Sendable {
    let memberID: String
    let text: String
    let kind: BubbleKind
    let isGreen: Bool
    let createdAt: TimeInterval
    let expiresAt: TimeInterval?
}

enum MemberBotState: String, Equatable, Sendable {
    case idle
    case working
    case celebrating
    case error
}

enum BotSignKind: String, Equatable, Sendable {
    case cross
    case hourglass
    case ellipsis
    case exclamation
}

enum OrigamiFlightKind: Equatable, Sendable {
    case launch
    case heartbeat
    case returnFlight
    case fail
    case demo
}

enum OrigamiPlaneRole: Equatable, Sendable {
    case author
    case reviewer
    case completed
    case failed
    case demo

    var strokeColor: Color {
        switch self {
        case .author, .reviewer, .demo:
            return PillTheme.textPrimary
        case .completed:
            return PillTheme.green
        case .failed:
            return PillTheme.red
        }
    }
}

struct OrigamiFlightAnimation: Identifiable, Equatable, Sendable {
    let id: String
    let kind: OrigamiFlightKind
    let fromMemberID: String
    let toMemberID: String
    let startedAt: TimeInterval
    let role: OrigamiPlaneRole
    let isReviewer: Bool

    var duration: TimeInterval {
        switch kind {
        case .fail:
            return OrigamiFlightTiming.fall
        default:
            return OrigamiFlightTiming.total
        }
    }
}

enum OrigamiFlightTiming {
    static let pack: Double = 0.40
    static let fold: Double = 0.46
    static let fly: Double = 1.35
    static let unfold: Double = 0.44
    static let deliver: Double = 0.44
    static let fall: Double = 0.65
    static let packEnd: Double = pack
    static let foldEnd: Double = pack + fold
    static let flyEnd: Double = pack + fold + fly
    static let unfoldEnd: Double = pack + fold + fly + unfold
    static let total: Double = pack + fold + fly + unfold + deliver
    static let heartbeatPeriod: Double = 10.0
    static let demoPeriod: Double = 4.6
    static let celebratingDuration: Double = 2.8
    static let errorDuration: Double = 3.0
}

struct PillUsageError: Error {
    let message: String
}

enum PillURLPolicy {
    static let defaultServerURL = "http://127.0.0.1:8765"
    static let allowedHosts: Set<String> = ["127.0.0.1", "localhost", "::1"]

    static func validate(_ raw: String) throws -> String {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else {
            throw PillUsageError(message: "--server-url 不能为空")
        }
        guard let components = URLComponents(string: trimmed) else {
            throw PillUsageError(message: "--server-url 格式无效: \(raw)")
        }
        guard let scheme = components.scheme?.lowercased(),
              scheme == "http" || scheme == "https" else {
            throw PillUsageError(message: "--server-url 仅支持 http/https")
        }
        let rawHost = components.host?.lowercased() ?? ""
        let host = rawHost.hasPrefix("[") && rawHost.hasSuffix("]")
            ? String(rawHost.dropFirst().dropLast())
            : rawHost
        guard allowedHosts.contains(host) else {
            throw PillUsageError(message: "--server-url 仅支持本机地址（127.0.0.1 / localhost / [::1]）")
        }
        guard components.user == nil, components.password == nil else {
            throw PillUsageError(message: "--server-url 不允许携带用户信息")
        }
        guard components.query == nil, components.fragment == nil else {
            throw PillUsageError(message: "--server-url 不允许携带查询串或片段")
        }
        let path = components.path
        guard path.isEmpty || path == "/" else {
            throw PillUsageError(message: "--server-url 不允许携带路径")
        }
        if let port = components.port {
            guard (1...65535).contains(port) else {
                throw PillUsageError(message: "--server-url 端口必须在 1...65535 之间")
            }
        }
        let hostPart = host.contains(":") ? "[\(host)]" : host
        let portPart = components.port.map { ":\($0)" } ?? ""
        return "\(scheme)://\(hostPart)\(portPart)"
    }
}

// MARK: - Store / stream client

@MainActor
final class PillModel: ObservableObject {
    @Published private(set) var overview: PillOverview?
    @Published private(set) var isConnected = false
    @Published private(set) var expandMode: ExpandMode
    @Published private(set) var toast: String?
    @Published private(set) var toastIsError = false
    @Published private(set) var resumingTaskId: String?
    @Published private(set) var isOffsetFromCenter = false
    @Published private(set) var dockEdge: DockEdge
    @Published private(set) var edgeFraction: CGFloat
    @Published private(set) var clampedBarOrigin: CGPoint?
    @Published private(set) var barHoveredMemberID: String?
    @Published private(set) var pressedMemberID: String?
    @Published private(set) var isDraggingDock = false
    @Published private(set) var bubble: SpeechBubbleMessage?
    @Published private(set) var quietMode: Bool
    @Published private(set) var origamiFlights: [OrigamiFlightAnimation] = []
    @Published private(set) var botStates: [String: MemberBotState] = [:]
    @Published private(set) var unreadCompletedMembers: Set<String> = []
    private(set) var activeFirstSeen: [String: TimeInterval] = [:]
    private(set) var hoveredMemberID: String?

    var onLayoutChange: (() -> Void)?
    var onResetOffset: (() -> Void)?
    var onQuit: (() -> Void)?

    let serverBase: String
    private let demoFlyMember: String?
    private let demoBubbleMember: String?
    private let demoBotMember: String?
    private var streamTask: Task<Void, Never>?
    private var toastTask: Task<Void, Never>?
    private var bubbleExpiryTask: Task<Void, Never>?
    private var hoverOverrideExpiryTask: Task<Void, Never>?
    private var hoverClearTask: Task<Void, Never>?
    private var heartbeatTask: Task<Void, Never>?
    private var demoFlightTask: Task<Void, Never>?
    private var botTransient: [String: (state: MemberBotState, until: TimeInterval)] = [:]
    private var autoBubble: SpeechBubbleMessage?
    private var hoverOverride: SpeechBubbleMessage?
    private var bubbleHovered = false
    private var autoBubbleRemaining: TimeInterval?
    private var hoverOverrideRemaining: TimeInterval?
    private var reconnectAttempt = 0
    private var hoverSuppressedUntil: TimeInterval = 0
    private var clampedBarVisualSize: CGSize = .zero
    private var clampedBarSize: CGSize = .zero
    private var clampedBarEdge: DockEdge?

    nonisolated static let coreMemberIDs: [String] = [
        "antigravity", "agy_worker", "aws_quick", "claude", "codebuddy", "codex", "deepseek", "doubao", "gemini_pi", "grok",
    ]
    nonisolated static let webChannelIDs: Set<String> = [
        "google_flow", "chatgpt_web",
    ]
    nonisolated static let quietDefaultsKey = "cowork.pill.quietMode"
    nonisolated static let dailyDefaultsKey = "cowork.pill.dailyGreetingDate"
    nonisolated static let dockEdgeDefaultsKey = "cowork.pill.dockEdge"
    nonisolated static let edgeFractionDefaultsKey = "cowork.pill.edgeFraction"
    nonisolated static let bubbleLifetime: Double = 4.0

    init(
        serverURL: String,
        initiallyExpanded: Bool,
        selectedMember: String? = nil,
        demoFlyMember: String? = nil,
        demoBubbleMember: String? = nil,
        demoBotMember: String? = nil,
        dockEdgeOverride: DockEdge? = nil
    ) {
        self.serverBase = PillModel.normalizeBase(serverURL)
        if let selected = selectedMember, !selected.isEmpty {
            self.expandMode = .member(PillModel.canonicalMemberID(selected))
        } else {
            self.expandMode = initiallyExpanded ? .all : .collapsed
        }
        self.demoFlyMember = demoFlyMember.flatMap { $0.isEmpty ? nil : PillModel.canonicalMemberID($0) }
        self.demoBubbleMember = demoBubbleMember.flatMap { $0.isEmpty ? nil : PillModel.canonicalMemberID($0) }
        self.demoBotMember = demoBotMember.flatMap { $0.isEmpty ? nil : ($0 == "all" ? "all" : PillModel.canonicalMemberID($0)) }
        self.quietMode = UserDefaults.standard.bool(forKey: PillModel.quietDefaultsKey)
        let storedEdgeRaw = UserDefaults.standard.string(forKey: PillModel.dockEdgeDefaultsKey)
        let storedEdge = storedEdgeRaw.flatMap { DockEdge(rawValue: $0) }
        let resolvedEdge = dockEdgeOverride ?? storedEdge ?? .top
        self.dockEdge = resolvedEdge
        if let dockEdgeOverride {
            UserDefaults.standard.set(
                dockEdgeOverride.rawValue,
                forKey: PillModel.dockEdgeDefaultsKey
            )
        }
        let storedFraction: Double = {
            guard UserDefaults.standard.object(forKey: PillModel.edgeFractionDefaultsKey) != nil else {
                return 0.5
            }
            return UserDefaults.standard.double(forKey: PillModel.edgeFractionDefaultsKey)
        }()
        let resolvedFraction = storedFraction.isFinite
            ? min(max(CGFloat(storedFraction), 0.0), 1.0)
            : 0.5
        self.edgeFraction = resolvedFraction
    }

    nonisolated static func normalizeBase(_ raw: String) -> String {
        (try? PillURLPolicy.validate(raw)) ?? PillURLPolicy.defaultServerURL
    }

    nonisolated static func canonicalMemberID(_ raw: String) -> String {
        if raw == "agy_ro" || raw == "agy_rw" || raw == "agy_worker" || raw == "agy_cli" {
            return "agy_worker"
        }
        for suffix in ["_ro", "_rw"] where raw.hasSuffix(suffix) {
            return String(raw.dropLast(suffix.count))
        }
        return raw
    }

    nonisolated static let memberBadges: [String: String] = [
        "antigravity": "A",
        "agy_worker": "A",
        "gemini_pi": "G",
        "aws_quick": "Q",
        "codex": "C",
        "deepseek": "D",
        "grok": "X",
        "doubao": "B",
        "codebuddy": "K",
        "claude": "L",
        "google_flow": "F",
        "chatgpt_web": "G",
    ]

    nonisolated static func isWebChannelID(_ raw: String) -> Bool {
        let id = canonicalMemberID(raw).lowercased()
        return webChannelIDs.contains(id) || id.contains("_web")
    }

    nonisolated static func isWebChannel(_ member: PillMember) -> Bool {
        let id = (member.id ?? "").lowercased()
        let name = (member.name ?? "").lowercased()
        return isWebChannelID(id)
            || name.contains("chatgpt web")
            || name.contains("google flow")
    }

    nonisolated static func badge(for member: PillMember) -> String {
        if let id = member.id, let mapped = memberBadges[id] {
            return mapped
        }
        if let name = member.name?.trimmingCharacters(in: .whitespacesAndNewlines),
           let first = name.first {
            return String(first)
        }
        if let id = member.id?.trimmingCharacters(in: .whitespacesAndNewlines),
           let first = id.first {
            return String(first).uppercased()
        }
        return "?"
    }

    // MARK: Derived state

    var expanded: Bool { expandMode.isExpanded }

    var allRuns: [PillRun] {
        overview?.runs ?? []
    }

    var activeRuns: [PillRun] {
        allRuns.filter(\.isActive)
    }

    var activePMIdentifier: String? {
        if let pm = overview?.activePm?.trimmingCharacters(in: .whitespacesAndNewlines), !pm.isEmpty {
            return PillModel.canonicalMemberID(pm)
        }
        if let flagged = overview?.members?.first(where: { $0.isPm == true }), let id = flagged.id {
            return PillModel.canonicalMemberID(id)
        }
        return overview?.members?.first?.id.map(PillModel.canonicalMemberID)
    }

    /// 固定品牌首字母排序键（与 Logo 品牌名一一对应，不因 PM 切换或暂停/冷却而漂移位置）。
    nonisolated static func fixedSortKey(for rawID: String?) -> String {
        guard let raw = rawID?.trimmingCharacters(in: .whitespacesAndNewlines), !raw.isEmpty else {
            return "zzz"
        }
        switch canonicalMemberID(raw) {
        case "antigravity": return "antigravity"
        case "agy_worker": return "antigravity_cli"
        case "aws_quick": return "aws quick"
        case "chatgpt_web": return "chatgpt web"
        case "claude": return "claude"
        case "codebuddy": return "codebuddy"
        case "codex": return "codex"
        case "deepseek": return "deepseek"
        case "doubao": return "doubao"
        case "gemini_pi": return "gemini"
        case "google_flow": return "google flow"
        case "grok": return "grok"
        default: return canonicalMemberID(raw).lowercased()
        }
    }

    var orderedMembers: [PillMember] {
        let members = overview?.members ?? []
        guard !members.isEmpty else { return [] }
        return members.enumerated().sorted { lhs, rhs in
            let leftWeb = PillModel.isWebChannel(lhs.element) ? 1 : 0
            let rightWeb = PillModel.isWebChannel(rhs.element) ? 1 : 0
            if leftWeb != rightWeb { return leftWeb < rightWeb }
            let leftKey = PillModel.fixedSortKey(for: lhs.element.id)
            let rightKey = PillModel.fixedSortKey(for: rhs.element.id)
            if leftKey != rightKey { return leftKey < rightKey }
            return lhs.offset < rhs.offset
        }.map(\.element)
    }

    var collapsedMembers: [PillMember] {
        cliMembers
    }

    var cliMembers: [PillMember] {
        orderedMembers.filter { !PillModel.isWebChannel($0) }
    }

    func isCoreMember(_ rawID: String) -> Bool {
        if let member = member(forID: rawID) {
            return !PillModel.isWebChannel(member)
        }
        return !PillModel.isWebChannelID(rawID)
    }

    /// Circle center relative to the collapsed bar's top-leading corner.
    func collapsedCircleCenter(for rawID: String) -> CGPoint? {
        let canonical = PillModel.canonicalMemberID(rawID)
        let members = collapsedMembers
        guard let index = members.firstIndex(where: {
            $0.id.map(PillModel.canonicalMemberID) == canonical
        }) else {
            return nil
        }
        if dockEdge == .top {
            let step = PillMetrics.circleSize + PillMetrics.circleSpacing
            let x = PillMetrics.stripHorizontalPadding
                + PillMetrics.circleSize / 2
                + CGFloat(index) * step
            return CGPoint(x: x, y: PillMetrics.collapsedHeight / 2)
        }
        let step = PillMetrics.circleSize + PillMetrics.verticalCircleSpacing
        let y = PillMetrics.verticalStripPadding
            + PillMetrics.circleSize / 2
            + CGFloat(index) * step
        return CGPoint(x: PillMetrics.collapsedHeight / 2, y: y)
    }

    func member(forID raw: String) -> PillMember? {
        let canonical = PillModel.canonicalMemberID(raw)
        let members = overview?.members ?? []
        if let exact = members.first(where: { $0.id == raw }) { return exact }
        if let canonicalMatch = members.first(where: { $0.id == canonical }) { return canonicalMatch }
        return orderedMembers.first(where: { $0.id == canonical })
    }

    func memberName(forID raw: String) -> String? {
        let members = overview?.members ?? []
        let canonical = PillModel.canonicalMemberID(raw)
        for target in [raw, canonical] {
            if let found = members.first(where: { $0.id == target }) {
                return found.name ?? target
            }
        }
        return nil
    }

    func runMemberID(_ run: PillRun) -> String? {
        for candidate in [run.worker, run.member, run.workerMember] {
            guard let candidate = candidate?.trimmingCharacters(in: .whitespacesAndNewlines),
                  !candidate.isEmpty else { continue }
            return PillModel.canonicalMemberID(candidate)
        }
        return nil
    }

    func runMemberName(_ run: PillRun) -> String {
        for candidate in [run.worker, run.member, run.workerMember] {
            guard let candidate, !candidate.isEmpty else { continue }
            if let name = memberName(forID: candidate) { return name }
        }
        if let raw = run.worker ?? run.member ?? run.workerMember, !raw.isEmpty {
            return raw
        }
        return "成员"
    }

    var activeMemberIDs: Set<String> {
        var result = Set<String>()
        for run in activeRuns {
            if let id = runMemberID(run) { result.insert(id) }
        }
        return result
    }

    func isMemberActive(_ member: PillMember) -> Bool {
        guard let id = member.id else { return false }
        return activeMemberIDs.contains(PillModel.canonicalMemberID(id))
    }

    // MARK: Token timeline & pixel bots

    var flightStageActive: Bool {
        !quietMode && !origamiFlights.isEmpty
    }

    nonisolated static func emptyTimelineBuckets(now: Date = Date()) -> [PillTimelineBucket] {
        let calendar = Calendar.current
        var components = calendar.dateComponents([.year, .month, .day, .hour], from: now)
        components.minute = 0
        components.second = 0
        let currentHour = calendar.date(from: components) ?? now
        let start = calendar.date(byAdding: .hour, value: -23, to: currentHour) ?? currentHour
        let hourFormatter = DateFormatter()
        hourFormatter.locale = Locale(identifier: "en_US_POSIX")
        hourFormatter.dateFormat = "yyyy-MM-dd'T'HH:mm"
        let labelFormatter = DateFormatter()
        labelFormatter.locale = Locale(identifier: "en_US_POSIX")
        labelFormatter.dateFormat = "HH:mm"
        return (0..<24).map { offset in
            let hour = calendar.date(byAdding: .hour, value: offset, to: start) ?? start
            return PillTimelineBucket(
                hour: hourFormatter.string(from: hour),
                label: labelFormatter.string(from: hour),
                tokens: 0,
                cached: 0,
                uncached: 0,
                output: 0,
                calls: 0
            )
        }
    }

    func tokenBuckets(forMember rawID: String?) -> [PillTimelineBucket] {
        guard let timeline = overview?.tokenTimeline else {
            return PillModel.emptyTimelineBuckets()
        }
        let stored: [PillTimelineBucket]
        if let rawID {
            let canonical = PillModel.canonicalMemberID(rawID)
            stored = timeline.byMember?[canonical]?.buckets ?? []
        } else {
            stored = timeline.buckets ?? []
        }
        guard !stored.isEmpty else { return PillModel.emptyTimelineBuckets() }
        if stored.count == 24 { return stored }
        var normalized = stored
        if normalized.count > 24 {
            normalized = Array(normalized.suffix(24))
        }
        let filler = PillTimelineBucket(
            hour: nil, label: nil, tokens: 0, cached: 0, uncached: 0,
            output: 0, calls: 0
        )
        while normalized.count < 24 {
            normalized.insert(filler, at: 0)
        }
        return normalized
    }

    func tokenTotals(forMember rawID: String?) -> (tokens: Double, calls: Double) {
        let buckets = tokenBuckets(forMember: rawID)
        let tokens = buckets.reduce(0.0) { $0 + max(0.0, $1.tokens ?? 0.0) }
        let calls = buckets.reduce(0.0) { $0 + max(0.0, $1.calls ?? 0.0) }
        return (tokens, calls)
    }

    func botState(for rawID: String?, now _: Date = Date()) -> MemberBotState {
        guard let rawID else { return .idle }
        let canonical = PillModel.canonicalMemberID(rawID)
        if let member = member(forID: canonical), member.paused == true {
            return .idle
        }
        return botStates[canonical] ?? .idle
    }

    func isDemoBotAwake(_ rawID: String) -> Bool {
        guard let demo = demoBotMember else { return false }
        if demo == "all" { return true }
        return PillModel.canonicalMemberID(demo) == PillModel.canonicalMemberID(rawID)
    }

    func botSign(for member: PillMember, botState: MemberBotState, now _: Date) -> BotSignKind? {
        let quota = effectiveQuota(for: member)
        let state = quotaStateValue(state: quota.state, member: member)
        // Depleted / paused / cooldown circles stay clean grey-dashed + dimmed like Claude.
        if state == "paused" || state == "cooldown" || state == "exhausted" {
            return nil
        }
        if botState == .error {
            return .cross
        }
        if botState == .working && !quietMode {
            return .ellipsis
        }
        return nil
    }

    func activeRunsForMember(_ rawID: String) -> [PillRun] {
        let canonical = PillModel.canonicalMemberID(rawID)
        return activeRuns.filter { runMemberID($0) == canonical }
    }

    func isMemberReviewerActive(_ member: PillMember) -> Bool {
        guard let id = member.id else { return false }
        return activeRunsForMember(id).contains { $0.role == "reviewer" }
    }

    var hasCooldownMembers: Bool {
        orderedMembers.contains { member in
            let quota = effectiveQuota(for: member)
            return quotaStateValue(state: quota.state, member: member) == "cooldown"
        }
    }

    func isMemberSelected(_ member: PillMember) -> Bool {
        guard let id = member.id else { return false }
        return expandMode == .member(PillModel.canonicalMemberID(id))
    }

    func effectiveQuota(for member: PillMember) -> PillQuota {
        if let quota = member.quota { return quota }
        if member.paused == true {
            return PillQuota(
                state: "paused",
                remainingRatio: 0.0,
                capDimension: nil,
                used: nil,
                cap: nil,
                cooldownResetAt: nil,
                cooldownRecordedAt: nil,
                cooldownReason: nil
            )
        }
        if let cooldown = member.cooldown {
            return PillQuota(
                state: "cooldown",
                remainingRatio: 0.0,
                capDimension: "cooldown",
                used: nil,
                cap: nil,
                cooldownResetAt: cooldown.resetAt,
                cooldownRecordedAt: cooldown.recordedAt,
                cooldownReason: cooldown.reason
            )
        }
        return PillQuota(
            state: "available",
            remainingRatio: 1.0,
            capDimension: nil,
            used: nil,
            cap: nil,
            cooldownResetAt: nil,
            cooldownRecordedAt: nil,
            cooldownReason: nil
        )
    }

    func runs(forMember raw: String) -> [PillRun] {
        let canonical = PillModel.canonicalMemberID(raw)
        let matching = allRuns.filter { run in
            runMemberID(run) == canonical
        }
        let active = matching.filter(\.isActive)
        let inactive = matching
            .filter { !$0.isActive }
            .sorted { ($0.activityTimestamp ?? 0) > ($1.activityTimestamp ?? 0) }
        var ordered: [PillRun] = []
        var seenRunIDs = Set<String>()
        var seenTaskKeys = Set<String>()
        for run in active {
            if ordered.count >= 3 { break }
            if seenRunIDs.insert(run.runID).inserted {
                ordered.append(run)
                if let task = run.taskId, !task.isEmpty {
                    seenTaskKeys.insert(task)
                }
            }
        }
        for run in inactive {
            if ordered.count >= 3 { break }
            let taskKey = (run.taskId ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            if !taskKey.isEmpty && !seenTaskKeys.insert(taskKey).inserted {
                continue
            }
            if seenRunIDs.insert(run.runID).inserted {
                ordered.append(run)
            }
        }
        return ordered
    }

    func displayRunsForMember(_ raw: String, limit: Int = 2) -> [PillRun] {
        Array(runs(forMember: raw).prefix(limit))
    }

    func displayTeamRuns(limit: Int = 3) -> [PillRun] {
        let active = activeRuns
        let inactive = allRuns
            .filter { !$0.isActive }
            .sorted { ($0.activityTimestamp ?? 0) > ($1.activityTimestamp ?? 0) }
        var ordered: [PillRun] = []
        var seenRunIDs = Set<String>()
        var seenMemberTasks = Set<String>()
        for run in active {
            if ordered.count >= limit { break }
            if seenRunIDs.insert(run.runID).inserted {
                ordered.append(run)
                let key = "\(runMemberID(run) ?? "")::\(run.taskId ?? "")"
                if !(run.taskId ?? "").isEmpty {
                    seenMemberTasks.insert(key)
                }
            }
        }
        for run in inactive {
            if ordered.count >= limit { break }
            let task = (run.taskId ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            if !task.isEmpty {
                let key = "\(runMemberID(run) ?? "")::\(task)"
                if !seenMemberTasks.insert(key).inserted {
                    continue
                }
            }
            if seenRunIDs.insert(run.runID).inserted {
                ordered.append(run)
            }
        }
        return ordered
    }

    var topBarWidth: CGFloat {
        let members = cliMembers
        let activeCount = activeRuns.count
        var width = PillMetrics.stripHorizontalPadding * 2
        if !members.isEmpty {
            width += PillMetrics.circleTrackWidth(members.count, vertical: false)
        }
        if activeCount > 0 {
            width += PillMetrics.stripSpacing + PillMetrics.timerSegmentWidth(activeCount: activeCount)
        }
        return max(PillMetrics.collapsedHeight, width)
    }

    var verticalBarLength: CGFloat {
        let members = cliMembers
        let activeCount = activeRuns.count
        var height = PillMetrics.verticalStripPadding * 2
        if !members.isEmpty {
            height += PillMetrics.circleTrackWidth(members.count, vertical: true)
        }
        if activeCount > 0 {
            height += PillMetrics.verticalCircleSpacing + PillMetrics.timerVerticalHeight
        }
        return max(PillMetrics.collapsedHeight, height)
    }

    var barSize: CGSize {
        if dockEdge == .top {
            return CGSize(width: topBarWidth, height: PillMetrics.collapsedHeight)
        }
        return CGSize(width: PillMetrics.collapsedHeight, height: verticalBarLength)
    }

    var collapsedVisualSize: CGSize {
        let bar = barSize
        if dockEdge == .top {
            var width = bar.width
            var height = bar.height
            if flightStageActive {
                height = max(height, PillMetrics.flightStageHeight)
            }
            if let bubble {
                width = max(width, bubbleWidth(for: bubble) + PillMetrics.bubbleEdgeMargin * 2)
                height = max(height, PillMetrics.bubbleWindowHeight)
            }
            return CGSize(width: width, height: height)
        }
        var popupWidth: CGFloat = 0
        if flightStageActive {
            popupWidth = max(popupWidth, PillMetrics.verticalFlightBulge)
        }
        if let bubble {
            popupWidth = max(popupWidth, bubbleWidth(for: bubble))
        }
        let width = bar.width + (popupWidth > 0 ? PillMetrics.sidePopupGap + popupWidth : 0)
        return CGSize(width: width, height: max(bar.height, PillMetrics.collapsedHeight))
    }

    func measureBubbleText(
        _ text: String,
        size: CGFloat = 10.5,
        weight: NSFont.Weight = .semibold
    ) -> CGFloat {
        guard !text.isEmpty else { return 0 }
        let font = NSFont.systemFont(ofSize: size, weight: weight)
        return ceil((text as NSString).size(withAttributes: [.font: font]).width)
    }

    func speechBubbleDisplayParts(for bubble: SpeechBubbleMessage, now: Date) -> (speaker: String?, text: String, timer: String?) {
        let member = member(forID: bubble.memberID)
        let speakerName = member?.name ?? member?.id
        let text = bubble.text.trimmingCharacters(in: .whitespacesAndNewlines)
        let showSpeaker: String? = {
            guard let speakerName, !speakerName.isEmpty else { return nil }
            if text.hasPrefix(speakerName) { return nil }
            return speakerName
        }()
        let canonical = PillModel.canonicalMemberID(bubble.memberID)
        let activeTimer: String? = activeRunsForMember(canonical).first.map { runElapsedText($0, now: now) }
        return (showSpeaker, text, activeTimer)
    }

    func peekSummaryText(for member: PillMember, now: Date) -> String {
        let name = member.name ?? member.id ?? "成员"
        let quota = effectiveQuota(for: member)
        let state = quotaStateValue(state: quota.state, member: member)
        if state == "paused" || member.paused == true {
            return "\(name) 已停用"
        }
        if state == "cooldown" {
            let resetRaw = quota.cooldownResetAt ?? member.cooldown?.resetAt
            return "\(name) 冷却中 剩余 \(cooldownShortRemaining(resetRaw, now: now))"
        }
        let memberID = member.id.map(PillModel.canonicalMemberID) ?? ""
        let active = activeRunsForMember(memberID)
        let callsText = formatCount(member.today?.calls)
        let cacheText = peekPercentText(member.today?.cacheHitRatio)
        if let run = active.first {
            let label = run.role == "reviewer" ? "审稿" : "写码"
            let modelTag = runModelEffortCompactTag(run)
            let parts = [name, label, modelTag, runElapsedText(run, now: now), "缓存 \(cacheText)"].compactMap { $0 }
            return parts.joined(separator: " ")
        }
        if let bal = quota.balanceAmount, bal.isFinite {
            let balText = formatBalanceAmount(bal, currency: quota.balanceCurrency)
            return "\(name) \(balText) \(callsText)次 缓存 \(cacheText)"
        }
        let remainingRatio = quota.remainingRatio ?? (state == "available" ? 1.0 : 0.0)
        if remainingRatio < 0.999 && remainingRatio > 0.001 {
            let pct = max(1, min(99, Int((remainingRatio * 100).rounded())))
            return (member.today?.calls ?? 0) > 0
                ? "\(name) 余 \(pct)% \(callsText)次 缓存 \(cacheText)"
                : "\(name) 余 \(pct)% \(callsText)次"
        }
        let statusText: String
        switch state {
        case "warn": statusText = "预警"
        case "low": statusText = "告急"
        case "exhausted": statusText = "已用尽"
        default: statusText = "正常"
        }
        return "\(name) \(callsText)次 缓存 \(cacheText) \(statusText)"
    }

    func bubbleWidth(for bubble: SpeechBubbleMessage, now: Date = Date()) -> CGFloat {
        if bubble.kind == .hover, let member = member(forID: bubble.memberID) {
            let summary = peekSummaryText(for: member, now: now)
            // Account for HStack spacing across up to 6 discrete segments in AgentPeekView.
            let tokenCount = max(2, summary.split(separator: " ").count)
            let measured = measureBubbleText(summary, size: 10.5, weight: .semibold)
            let gaps = CGFloat(tokenCount) * 6.0
            let total = 5.5 + gaps + measured + 24.0 + 12.0
            return min(PillMetrics.bubbleMaxWidth, max(108, total))
        }
        let parts = speechBubbleDisplayParts(for: bubble, now: now)
        var width: CGFloat = 5.5 + 24.0 + 12.0
        if let speaker = parts.speaker {
            width += 6.0 + measureBubbleText(speaker, size: 10.5, weight: .semibold)
            width += 4.0 + measureBubbleText("·", size: 10.5, weight: .regular)
        }
        width += 6.0 + measureBubbleText(parts.text, size: 10.5, weight: .medium)
        if let timer = parts.timer {
            width += 6.0 + measureBubbleText(timer, size: 10.0, weight: .medium)
        }
        return min(PillMetrics.bubbleMaxWidth, max(108, width))
    }

    var memberPanelWidth: CGFloat {
        PillMetrics.memberCardWidth
    }

    var allPanelWidth: CGFloat {
        PillMetrics.allCardWidth
    }

    var expandedVisualHeight: CGFloat {
        PillMetrics.allExpandedHeight(
            memberCount: cliMembers.count,
            activeRunCount: displayTeamRuns(limit: 3).count
        )
    }

    func memberMetricRowCount(for id: String) -> Int {
        guard let member = member(forID: id) else { return 2 }
        let quota = effectiveQuota(for: member)
        let state = quotaStateValue(state: quota.state, member: member)
        return state == "cooldown" ? 3 : 2
    }

    func memberDetailHeight(for id: String) -> CGFloat {
        PillMetrics.memberDetailHeight(
            activeRunCount: displayRunsForMember(id, limit: 2).count,
            metricRows: memberMetricRowCount(for: id)
        )
    }

    func expandedVisualSize(panel: CGSize) -> CGSize {
        let bar = barSize
        if dockEdge == .top {
            return CGSize(
                width: max(bar.width, panel.width),
                height: bar.height + PillMetrics.bubbleGap + panel.height
            )
        }
        return CGSize(
            width: bar.width + PillMetrics.sidePopupGap + panel.width,
            height: max(bar.height, panel.height)
        )
    }

    func setClampedBarOrigin(_ origin: CGPoint, for visual: CGSize, edge: DockEdge) {
        let currentBar = barSize
        if clampedBarOrigin == origin
            && clampedBarVisualSize == visual
            && clampedBarSize == currentBar
            && clampedBarEdge == edge {
            return
        }
        clampedBarOrigin = origin
        clampedBarVisualSize = visual
        clampedBarSize = currentBar
        clampedBarEdge = edge
    }

    func barOrigin(in visual: CGSize) -> CGPoint {
        let currentBar = barSize
        if let clamped = clampedBarOrigin,
           clampedBarEdge == dockEdge,
           abs(clampedBarVisualSize.width - visual.width) < 0.5,
           abs(clampedBarVisualSize.height - visual.height) < 0.5,
           abs(clampedBarSize.width - currentBar.width) < 0.5,
           abs(clampedBarSize.height - currentBar.height) < 0.5 {
            return clamped
        }
        switch dockEdge {
        case .top:
            return CGPoint(x: (visual.width - barSize.width) / 2, y: 0)
        case .left:
            return .zero
        case .right:
            return CGPoint(x: visual.width - barSize.width, y: 0)
        }
    }

    func barRect(in visual: CGSize) -> CGRect {
        let origin = barOrigin(in: visual)
        return CGRect(origin: origin, size: barSize)
    }

    func setBarHoveredMember(_ rawID: String?) {
        let canonical = rawID.map(PillModel.canonicalMemberID)
        if barHoveredMemberID != canonical {
            barHoveredMemberID = canonical
        }
    }

    func setPressedMember(_ rawID: String?) {
        let canonical = rawID.map(PillModel.canonicalMemberID)
        if pressedMemberID != canonical {
            pressedMemberID = canonical
        }
    }

    /// Seamless full-bar Voronoi hit-test (top-left coordinates): zero dead pixels
    /// between circles or along top/bottom capsule padding. Returns `nil` only outside
    /// the bar or on the right/bottom active timer readout.
    func memberID(atBarPoint point: CGPoint, in visual: CGSize) -> String? {
        let rect = barRect(in: visual)
        guard rect.contains(point) else { return nil }
        let members = collapsedMembers
        guard !members.isEmpty else { return nil }
        let localX = point.x - rect.minX
        let localY = point.y - rect.minY
        if dockEdge == .top {
            let step = PillMetrics.circleSize + PillMetrics.circleSpacing
            if !activeRuns.isEmpty {
                let lastCenter = PillMetrics.stripHorizontalPadding
                    + PillMetrics.circleSize / 2
                    + CGFloat(members.count - 1) * step
                if localX > lastCenter + PillMetrics.circleSize / 2 + PillMetrics.circleSpacing / 2 {
                    return nil
                }
            }
            var bestIndex = 0
            var bestDistance = CGFloat.greatestFiniteMagnitude
            for index in members.indices {
                let center = PillMetrics.stripHorizontalPadding
                    + PillMetrics.circleSize / 2
                    + CGFloat(index) * step
                let distance = abs(localX - center)
                if distance < bestDistance {
                    bestDistance = distance
                    bestIndex = index
                }
            }
            return members[bestIndex].id.map(PillModel.canonicalMemberID)
        }
        let step = PillMetrics.circleSize + PillMetrics.verticalCircleSpacing
        if !activeRuns.isEmpty {
            let lastCenter = PillMetrics.verticalStripPadding
                + PillMetrics.circleSize / 2
                + CGFloat(members.count - 1) * step
            if localY > lastCenter + PillMetrics.circleSize / 2 + PillMetrics.verticalCircleSpacing / 2 {
                return nil
            }
        }
        var bestIndex = 0
        var bestDistance = CGFloat.greatestFiniteMagnitude
        for index in members.indices {
            let center = PillMetrics.verticalStripPadding
                + PillMetrics.circleSize / 2
                + CGFloat(index) * step
            let distance = abs(localY - center)
            if distance < bestDistance {
                bestDistance = distance
                bestIndex = index
            }
        }
        return members[bestIndex].id.map(PillModel.canonicalMemberID)
    }

    func expandedCardRect(in visual: CGSize) -> CGRect? {
        switch expandMode {
        case .collapsed:
            return nil
        case .all:
            let size = CGSize(width: allPanelWidth, height: expandedVisualHeight)
            return CGRect(origin: expandedCardOrigin(in: visual, panelSize: size), size: size)
        case .member(let id):
            let size = CGSize(width: memberPanelWidth, height: memberDetailHeight(for: id))
            return CGRect(origin: expandedCardOrigin(in: visual, panelSize: size), size: size)
        }
    }

    func expandedCardOrigin(in visual: CGSize, panelSize: CGSize) -> CGPoint {
        switch dockEdge {
        case .top:
            return CGPoint(
                x: (visual.width - panelSize.width) / 2,
                y: barSize.height + PillMetrics.bubbleGap
            )
        case .left:
            return CGPoint(x: barSize.width + PillMetrics.sidePopupGap, y: 0)
        case .right:
            return CGPoint(x: 0, y: 0)
        }
    }

    func popupOrigin(
        for bubble: SpeechBubbleMessage,
        visual: CGSize,
        width: CGFloat
    ) -> CGPoint {
        let origin = barOrigin(in: visual)
        let center = collapsedCircleCenter(for: bubble.memberID)
            ?? CGPoint(x: barSize.width / 2, y: barSize.height / 2)
        let height = PillMetrics.bubbleHeight
        switch dockEdge {
        case .top:
            let cx = origin.x + center.x
            let x = min(
                max(cx - width / 2, PillMetrics.bubbleEdgeMargin),
                max(PillMetrics.bubbleEdgeMargin, visual.width - width - PillMetrics.bubbleEdgeMargin)
            )
            return CGPoint(
                x: x,
                y: origin.y + barSize.height + PillMetrics.bubbleGap
            )
        case .left:
            let x = origin.x + barSize.width + PillMetrics.sidePopupGap
            let y = min(
                max(origin.y + center.y - height / 2, 2),
                max(2, visual.height - height - 2)
            )
            return CGPoint(x: x, y: y)
        case .right:
            let x = max(2, origin.x - PillMetrics.sidePopupGap - width)
            let y = min(
                max(origin.y + center.y - height / 2, 2),
                max(2, visual.height - height - 2)
            )
            return CGPoint(x: x, y: y)
        }
    }

    var visualSize: CGSize {
        switch expandMode {
        case .collapsed:
            return collapsedVisualSize
        case .all:
            return expandedVisualSize(
                panel: CGSize(width: allPanelWidth, height: expandedVisualHeight)
            )
        case .member(let id):
            return expandedVisualSize(
                panel: CGSize(
                    width: memberPanelWidth,
                    height: memberDetailHeight(for: id)
                )
            )
        }
    }

    // MARK: UI actions

    func setExpandMode(_ mode: ExpandMode) {
        guard expandMode != mode else { return }
        expandMode = mode
        if mode != .collapsed {
            hoveredMemberID = nil
            hoverOverride = nil
            autoBubble = nil
            hoverOverrideExpiryTask?.cancel()
            hoverOverrideExpiryTask = nil
            autoBubbleRemaining = nil
            hoverOverrideRemaining = nil
            bubbleExpiryTask?.cancel()
            bubbleExpiryTask = nil
            hoverClearTask?.cancel()
            hoverClearTask = nil
            bubbleHovered = false
        }
        refreshBubble(notify: false)
        onLayoutChange?()
    }

    func toggleAll() {
        let willCollapse = expandMode == .all
        if !willCollapse {
            unreadCompletedMembers.removeAll()
        }
        if willCollapse {
            maybeTriggerDailyGreeting(sourceMemberID: activePMIdentifier)
        }
        setExpandMode(willCollapse ? .collapsed : .all)
    }

    func toggleMember(_ rawID: String) {
        let canonical = PillModel.canonicalMemberID(rawID)
        unreadCompletedMembers.remove(canonical)
        if expandMode == .member(canonical) {
            setExpandMode(.collapsed)
        } else {
            setExpandMode(.member(canonical))
        }
    }

    func collapse() {
        setExpandMode(.collapsed)
    }

    func setOffsetFromCenter(_ value: Bool) {
        if isOffsetFromCenter != value {
            isOffsetFromCenter = value
        }
    }

    func setDockState(
        edge: DockEdge? = nil,
        fraction: CGFloat? = nil,
        persist: Bool = true,
        notify: Bool = true
    ) {
        var changed = false
        if let edge, edge != dockEdge {
            dockEdge = edge
            changed = true
            if persist {
                UserDefaults.standard.set(edge.rawValue, forKey: PillModel.dockEdgeDefaultsKey)
            }
        }
        if let fraction, fraction.isFinite {
            let clamped = min(max(fraction, 0.0), 1.0)
            if abs(clamped - edgeFraction) > 0.0001 {
                edgeFraction = clamped
                changed = true
                if persist {
                    UserDefaults.standard.set(
                        Double(clamped),
                        forKey: PillModel.edgeFractionDefaultsKey
                    )
                }
            }
        }
        if changed && notify {
            onLayoutChange?()
        }
    }

    func beginDrag() {
        isDraggingDock = true
        hoveredMemberID = nil
        hoverOverride = nil
        hoverClearTask?.cancel()
        hoverClearTask = nil
        hoverOverrideExpiryTask?.cancel()
        hoverOverrideExpiryTask = nil
        bubbleHovered = false
        if bubble?.kind == .hover {
            bubble = nil
        }
    }

    func endDrag() {
        isDraggingDock = false
        hoverSuppressedUntil = Date().timeIntervalSinceReferenceDate + 0.45
        hoveredMemberID = nil
        hoverOverride = nil
        hoverClearTask?.cancel()
        hoverClearTask = nil
        refreshBubble()
    }

    func setDockEdge(_ edge: DockEdge) {
        setDockState(edge: edge)
    }

    func quit() {
        onQuit?()
    }

    func openDashboard() {
        guard let url = URL(string: serverBase + "/dashboard") else { return }
        NSWorkspace.shared.open(url)
    }

    // MARK: Origami flights, reactions & pixel bot states

    private func recomputeBotStates(now: Date) {
        let nowTs = now.timeIntervalSinceReferenceDate
        let active = activeMemberIDs
        var next: [String: MemberBotState] = [:]
        for id in PillModel.coreMemberIDs {
            if let member = member(forID: id), member.paused == true {
                next[id] = .idle
                continue
            }
            if let transient = botTransient[id], transient.until > nowTs {
                next[id] = transient.state
            } else if active.contains(id) || isDemoBotAwake(id) {
                next[id] = .working
            } else {
                next[id] = .idle
            }
        }
        if next != botStates {
            botStates = next
        }
    }

    private func triggerBotTransient(
        memberID: String,
        state: MemberBotState,
        duration: Double,
        now: TimeInterval
    ) {
        let canonical = PillModel.canonicalMemberID(memberID)
        guard PillModel.coreMemberIDs.contains(canonical) else { return }
        if let member = member(forID: canonical), member.paused == true { return }
        botTransient[canonical] = (state, now + duration)
        recomputeBotStates(now: Date(timeIntervalSinceReferenceDate: now))
        Task { [weak self] in
            try? await Task.sleep(for: .seconds(duration))
            if Task.isCancelled { return }
            guard let self else { return }
            let current = Date().timeIntervalSinceReferenceDate
            if let transient = self.botTransient[canonical], transient.until <= current + 0.05 {
                self.botTransient.removeValue(forKey: canonical)
                self.recomputeBotStates(now: Date())
            }
        }
    }

    private func appendOrigamiFlight(_ flight: OrigamiFlightAnimation) {
        guard !quietMode else { return }
        let wasActive = flightStageActive
        origamiFlights.append(flight)
        if wasActive != flightStageActive {
            onLayoutChange?()
        }
        let flightID = flight.id
        let duration = flight.duration
        Task { [weak self] in
            try? await Task.sleep(for: .seconds(duration))
            if Task.isCancelled { return }
            guard let self else { return }
            self.removeOrigamiFlight(flightID)
        }
    }

    private func removeOrigamiFlight(_ flightID: String) {
        let wasActive = flightStageActive
        origamiFlights.removeAll { $0.id == flightID }
        if wasActive != flightStageActive {
            onLayoutChange?()
        }
    }

    private func triggerOrigamiLaunch(
        run: PillRun,
        from pmID: String,
        to memberID: String,
        now: TimeInterval,
        heartbeat: Bool
    ) {
        guard !quietMode, pmID != memberID else { return }
        let role: OrigamiPlaneRole = run.role == "reviewer" ? .reviewer : .author
        let flight = OrigamiFlightAnimation(
            id: "\(heartbeat ? "heartbeat" : "launch")-\(run.runID)-\(Int(now * 1000))",
            kind: heartbeat ? .heartbeat : .launch,
            fromMemberID: pmID,
            toMemberID: memberID,
            startedAt: now,
            role: role,
            isReviewer: run.role == "reviewer"
        )
        appendOrigamiFlight(flight)
    }

    private func triggerOrigamiCompletion(
        memberID: String,
        pmID: String,
        now: TimeInterval,
        isReviewer: Bool
    ) {
        guard !quietMode, memberID != pmID else { return }
        appendOrigamiFlight(OrigamiFlightAnimation(
            id: "return-\(memberID)-\(Int(now * 1000))",
            kind: .returnFlight,
            fromMemberID: memberID,
            toMemberID: pmID,
            startedAt: now,
            role: .completed,
            isReviewer: isReviewer
        ))
    }

    private func triggerOrigamiFailure(
        memberID: String,
        pmID: String?,
        now: TimeInterval
    ) {
        guard !quietMode else { return }
        appendOrigamiFlight(OrigamiFlightAnimation(
            id: "fall-\(memberID)-\(Int(now * 1000))",
            kind: .fail,
            fromMemberID: memberID,
            toMemberID: pmID ?? memberID,
            startedAt: now,
            role: .failed,
            isReviewer: false
        ))
    }

    private func syncHeartbeatTask() {
        if activeRuns.isEmpty || quietMode {
            heartbeatTask?.cancel()
            heartbeatTask = nil
            return
        }
        guard heartbeatTask == nil else { return }
        heartbeatTask = Task { [weak self] in
            while !Task.isCancelled {
                do {
                    try await Task.sleep(for: .seconds(OrigamiFlightTiming.heartbeatPeriod))
                } catch {
                    break
                }
                if Task.isCancelled { break }
                guard let self else { break }
                if self.quietMode || self.activeRuns.isEmpty { break }
                let stamp = Date().timeIntervalSinceReferenceDate
                guard let pmID = self.activePMIdentifier, !pmID.isEmpty else { continue }
                var seen = Set<String>()
                for run in self.activeRuns {
                    guard let to = self.runMemberID(run),
                          to != pmID,
                          seen.insert(to).inserted else { continue }
                    self.triggerOrigamiLaunch(
                        run: run,
                        from: pmID,
                        to: to,
                        now: stamp,
                        heartbeat: true
                    )
                }
            }
        }
    }

    private func syncDemoFlightTask() {
        if demoFlyMember == nil || quietMode {
            demoFlightTask?.cancel()
            demoFlightTask = nil
            return
        }
        guard demoFlightTask == nil else { return }
        demoFlightTask = Task { [weak self] in
            do {
                try await Task.sleep(for: .milliseconds(350))
            } catch {
                return
            }
            while !Task.isCancelled {
                guard let self else { return }
                if self.overview != nil,
                   !self.quietMode,
                   self.activeRuns.isEmpty,
                   let demo = self.demoFlightTarget,
                   let pmID = self.activePMIdentifier,
                   demo != pmID {
                    let stamp = Date().timeIntervalSinceReferenceDate
                    self.appendOrigamiFlight(OrigamiFlightAnimation(
                        id: "demo-\(demo)-\(Int(stamp * 1000))",
                        kind: .demo,
                        fromMemberID: pmID,
                        toMemberID: demo,
                        startedAt: stamp,
                        role: .demo,
                        isReviewer: false
                    ))
                }
                do {
                    try await Task.sleep(for: .seconds(OrigamiFlightTiming.demoPeriod))
                } catch {
                    break
                }
            }
        }
    }

    // MARK: Smart speech bubble

    func hoverMember(_ rawID: String, hovering: Bool) {
        let now = Date().timeIntervalSinceReferenceDate
        if hovering && (isDraggingDock || now < hoverSuppressedUntil) {
            return
        }
        let canonical = PillModel.canonicalMemberID(rawID)
        if hovering {
            hoverClearTask?.cancel()
            hoverClearTask = nil
            if hoveredMemberID != canonical {
                hoveredMemberID = canonical
                if let override = hoverOverride, override.memberID != canonical {
                    hoverOverride = nil
                    hoverOverrideExpiryTask?.cancel()
                    hoverOverrideExpiryTask = nil
                }
            }
            maybeTriggerDailyGreeting(sourceMemberID: canonical)
            refreshBubble()
        } else {
            scheduleHoverClear(for: canonical)
        }
    }

    private func scheduleHoverClear(for canonical: String) {
        hoverClearTask?.cancel()
        hoverClearTask = Task { [weak self] in
            try? await Task.sleep(for: .milliseconds(220))
            if Task.isCancelled { return }
            guard let self else { return }
            if self.bubbleHovered { return }
            if self.hoveredMemberID == canonical {
                self.hoveredMemberID = nil
                self.refreshBubble()
            }
        }
    }

    func setBubbleHovered(_ hovering: Bool) {
        guard bubbleHovered != hovering else { return }
        bubbleHovered = hovering
        if hovering {
            hoverClearTask?.cancel()
            hoverClearTask = nil
            pauseBubbleTimers()
        } else if let hovered = hoveredMemberID {
            resumeBubbleTimers()
            scheduleHoverClear(for: hovered)
        } else {
            resumeBubbleTimers()
        }
    }

    private func pauseBubbleTimers() {
        let now = Date().timeIntervalSinceReferenceDate
        if let auto = autoBubble, let expires = auto.expiresAt {
            autoBubbleRemaining = max(0, expires - now)
            bubbleExpiryTask?.cancel()
            bubbleExpiryTask = nil
        }
        if let override = hoverOverride, let expires = override.expiresAt {
            hoverOverrideRemaining = max(0, expires - now)
            hoverOverrideExpiryTask?.cancel()
            hoverOverrideExpiryTask = nil
        }
    }

    private func resumeBubbleTimers() {
        let now = Date().timeIntervalSinceReferenceDate
        if let remaining = autoBubbleRemaining, let auto = autoBubble {
            autoBubbleRemaining = nil
            autoBubble = SpeechBubbleMessage(
                memberID: auto.memberID,
                text: auto.text,
                kind: auto.kind,
                isGreen: auto.isGreen,
                createdAt: auto.createdAt,
                expiresAt: now + remaining
            )
            scheduleAutoBubbleExpiry(
                remaining: remaining,
                createdAt: auto.createdAt
            )
        }
        if let remaining = hoverOverrideRemaining, let override = hoverOverride {
            hoverOverrideRemaining = nil
            hoverOverride = SpeechBubbleMessage(
                memberID: override.memberID,
                text: override.text,
                kind: override.kind,
                isGreen: override.isGreen,
                createdAt: override.createdAt,
                expiresAt: now + remaining
            )
            scheduleHoverOverrideExpiry(
                remaining: remaining,
                createdAt: override.createdAt
            )
        }
        refreshBubble()
    }

    private func scheduleAutoBubbleExpiry(remaining: TimeInterval, createdAt: TimeInterval) {
        bubbleExpiryTask?.cancel()
        if bubbleHovered {
            autoBubbleRemaining = remaining
            bubbleExpiryTask = nil
            return
        }
        bubbleExpiryTask = Task { [weak self] in
            try? await Task.sleep(for: .seconds(max(0.01, remaining)))
            if Task.isCancelled { return }
            guard let self else { return }
            if self.autoBubble?.createdAt == createdAt, !self.bubbleHovered {
                self.autoBubble = nil
                self.autoBubbleRemaining = nil
                self.refreshBubble()
            }
        }
    }

    private func scheduleHoverOverrideExpiry(remaining: TimeInterval, createdAt: TimeInterval) {
        hoverOverrideExpiryTask?.cancel()
        if bubbleHovered {
            hoverOverrideRemaining = remaining
            hoverOverrideExpiryTask = nil
            return
        }
        hoverOverrideExpiryTask = Task { [weak self] in
            try? await Task.sleep(for: .seconds(max(0.01, remaining)))
            if Task.isCancelled { return }
            guard let self else { return }
            if self.hoverOverride?.createdAt == createdAt, !self.bubbleHovered {
                self.hoverOverride = nil
                self.hoverOverrideRemaining = nil
                self.refreshBubble()
            }
        }
    }

    func openMemberFromBubble(_ rawID: String) {
        let canonical = PillModel.canonicalMemberID(rawID)
        if expandMode == .member(canonical) {
            setExpandMode(.collapsed)
        } else {
            setExpandMode(.member(canonical))
        }
    }

    func memberHoverText(for member: PillMember, now: Date) -> String {
        let quota = effectiveQuota(for: member)
        let state = quotaStateValue(state: quota.state, member: member)
        if state == "paused" || member.paused == true {
            if member.id == "claude" { return "休眠中，叫我再醒" }
            return "已停用休眠"
        }
        if state == "cooldown" {
            let resetRaw = quota.cooldownResetAt ?? member.cooldown?.resetAt
            if let resetRaw, !resetRaw.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                return clipBubbleText("没额度了，\(cooldownClockText(resetRaw, now: now)) 回来")
            }
            return "没额度了，HH:MM 回来"
        }
        let memberID = member.id.map(PillModel.canonicalMemberID) ?? ""
        let isPM = member.isPm == true || memberID == activePMIdentifier
        if isPM {
            return activeRunsForMember(memberID).isEmpty ? "PM 坐镇中" : "PM 坐镇盯盘中"
        }
        let active = activeRunsForMember(memberID)
        if !active.isEmpty {
            if active.contains(where: { $0.role == "reviewer" }) {
                return "只读代码复核中…"
            }
            if let first = active.first {
                let translated = bubbleEventTranslation(
                    first.lastEvent,
                    memberID: memberID,
                    role: first.role,
                    isCompleted: false,
                    isFailed: false
                )
                if !translated.isEmpty { return translated }
            }
            return memberWorkingText(memberID)
        }
        return "待命中，随时听候差遣"
    }

    private func dailyGreetingText() -> String? {
        guard let overview else { return nil }
        let members = overview.members ?? []
        let ready = members.filter { member in
            if member.paused == true { return false }
            let quota = effectiveQuota(for: member)
            let state = quotaStateValue(state: quota.state, member: member)
            return state != "cooldown" && state != "paused"
        }.count
        let report = overview.report
        let ratio: Double? = {
            if let ratio = report?.cacheHitRatio { return ratio }
            let totals = overview.budget?.totals
            let input = totals?.inputTokens ?? 0
            let cached = totals?.cachedInputTokens ?? 0
            return input > 0 ? cached / input : nil
        }()
        if let ratio {
            let pct = Int((max(0, min(1, ratio)) * 100).rounded())
            return "早安 · \(ready) 位成员待命 · 缓存命中 \(pct)%"
        }
        return "早安 · \(ready) 位成员待命"
    }

    private func maybeTriggerDailyGreeting(sourceMemberID: String?) {
        guard !quietMode else { return }
        guard overview != nil else { return }
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "en_US_POSIX")
        formatter.dateFormat = "yyyy-MM-dd"
        let dayKey = formatter.string(from: Date())
        guard UserDefaults.standard.string(forKey: PillModel.dailyDefaultsKey) != dayKey else { return }
        guard let text = dailyGreetingText() else { return }
        guard let memberID = sourceMemberID.map(PillModel.canonicalMemberID),
              isCoreMember(memberID) else { return }
        UserDefaults.standard.set(dayKey, forKey: PillModel.dailyDefaultsKey)
        let now = Date().timeIntervalSinceReferenceDate
        hoverOverride = SpeechBubbleMessage(
            memberID: memberID,
            text: text,
            kind: .daily,
            isGreen: true,
            createdAt: now,
            expiresAt: now + PillModel.bubbleLifetime
        )
        hoverOverrideRemaining = nil
        scheduleHoverOverrideExpiry(
            remaining: PillModel.bubbleLifetime,
            createdAt: now
        )
        refreshBubble()
    }

    private func triggerAutoBubble(
        memberID: String,
        text: String,
        kind: BubbleKind,
        isGreen: Bool,
        now: TimeInterval
    ) {
        let canonical = PillModel.canonicalMemberID(memberID)
        guard isCoreMember(canonical) else { return }
        let clipped = clipBubbleText(text)
        guard !clipped.isEmpty else { return }
        if quietMode && kind != .demo { return }
        if let existing = autoBubble,
           let expires = existing.expiresAt,
           expires > now,
           kind.priority < existing.kind.priority {
            return
        }
        autoBubble = SpeechBubbleMessage(
            memberID: canonical,
            text: clipped,
            kind: kind,
            isGreen: isGreen,
            createdAt: now,
            expiresAt: now + PillModel.bubbleLifetime
        )
        autoBubbleRemaining = nil
        scheduleAutoBubbleExpiry(
            remaining: PillModel.bubbleLifetime,
            createdAt: now
        )
        refreshBubble()
    }

    private func refreshBubble(notify: Bool = true) {
        let now = Date().timeIntervalSinceReferenceDate
        let oldVisualSize = visualSize
        var nextBubble: SpeechBubbleMessage?
        if expandMode == .collapsed {
            if let override = hoverOverride,
               let expires = override.expiresAt,
               expires > now {
                nextBubble = override
            } else if let hovered = hoveredMemberID,
                      let member = member(forID: hovered),
                      isCoreMember(hovered) {
                nextBubble = SpeechBubbleMessage(
                    memberID: PillModel.canonicalMemberID(hovered),
                    text: memberHoverText(for: member, now: Date()),
                    kind: .hover,
                    isGreen: false,
                    createdAt: now,
                    expiresAt: nil
                )
            } else if let auto = autoBubble,
                      let expires = auto.expiresAt,
                      expires > now {
                nextBubble = auto
            } else if let demo = demoBubbleMember,
                      isCoreMember(demo),
                      let member = member(forID: demo) {
                nextBubble = SpeechBubbleMessage(
                    memberID: demo,
                    text: memberHoverText(for: member, now: Date()),
                    kind: .demo,
                    isGreen: false,
                    createdAt: 0,
                    expiresAt: nil
                )
            }
        }
        if nextBubble != bubble {
            bubble = nextBubble
            if notify && expandMode == .collapsed && visualSize != oldVisualSize {
                onLayoutChange?()
            }
        }
    }

    func toggleQuietMode() {
        quietMode.toggle()
        UserDefaults.standard.set(quietMode, forKey: PillModel.quietDefaultsKey)
        if quietMode {
            autoBubble = nil
            autoBubbleRemaining = nil
            bubbleExpiryTask?.cancel()
            bubbleExpiryTask = nil
            hoverOverride = nil
            hoverOverrideRemaining = nil
            hoverOverrideExpiryTask?.cancel()
            hoverOverrideExpiryTask = nil
            let hadFlights = !origamiFlights.isEmpty
            origamiFlights.removeAll()
            if hadFlights {
                onLayoutChange?()
            }
        }
        syncHeartbeatTask()
        syncDemoFlightTask()
        refreshBubble()
    }

    // MARK: Lifecycle

    func start() {
        guard streamTask == nil else { return }
        streamTask = Task { [weak self] in
            guard let self else { return }
            await self.fetchOverviewOnce()
            if Task.isCancelled { return }
            await self.streamLoop()
        }
    }

    func stop() {
        streamTask?.cancel()
        streamTask = nil
        toastTask?.cancel()
        toastTask = nil
        heartbeatTask?.cancel()
        heartbeatTask = nil
        demoFlightTask?.cancel()
        demoFlightTask = nil
        bubbleExpiryTask?.cancel()
        bubbleExpiryTask = nil
        hoverOverrideExpiryTask?.cancel()
        hoverOverrideExpiryTask = nil
        hoverClearTask?.cancel()
        hoverClearTask = nil
        isConnected = false
    }

    // MARK: Networking

    private func fetchOverviewOnce() async {
        guard let url = URL(string: serverBase + "/api/overview") else { return }
        var request = URLRequest(url: url)
        request.cachePolicy = .reloadIgnoringLocalAndRemoteCacheData
        request.timeoutInterval = 8
        do {
            let (data, response) = try await URLSession.shared.data(for: request)
            guard let http = response as? HTTPURLResponse, http.statusCode == 200 else { return }
            if let payload = decodeOverview(data) {
                applyOverview(payload)
            }
        } catch {
            // SSE loop will report connectivity state.
        }
    }

    private func streamLoop() async {
        let delays: [Double] = [1, 2, 5]
        while !Task.isCancelled {
            do {
                try await consumeStream()
            } catch is CancellationError {
                break
            } catch {
                if Task.isCancelled { break }
            }
            if Task.isCancelled { break }
            setConnected(false)
            let delay = delays[min(reconnectAttempt, delays.count - 1)]
            reconnectAttempt += 1
            do {
                try await Task.sleep(for: .seconds(delay))
            } catch {
                break
            }
        }
        setConnected(false)
    }

    private func consumeStream() async throws {
        guard let url = URL(string: serverBase + "/api/stream") else {
            throw URLError(.badURL)
        }
        var request = URLRequest(url: url)
        request.setValue("text/event-stream", forHTTPHeaderField: "Accept")
        request.cachePolicy = .reloadIgnoringLocalAndRemoteCacheData
        request.timeoutInterval = 86_400
        let (bytes, response) = try await URLSession.shared.bytes(for: request)
        guard let http = response as? HTTPURLResponse, http.statusCode == 200 else {
            throw URLError(.badServerResponse)
        }
        reconnectAttempt = 0
        setConnected(true)
        var currentEvent = ""
        var dataLines: [String] = []
        var dataBytes = 0
        var lineBuffer = Data()
        var lineOverflow = false
        var dropEvent = false
        let maxEventBytes = 4 * 1024 * 1024
        for try await byte in bytes {
            if Task.isCancelled { break }
            if byte == 0x0A {
                if lineBuffer.last == 0x0D {
                    lineBuffer.removeLast()
                }
                let overflowed = lineOverflow
                let line = overflowed ? "" : String(decoding: lineBuffer, as: UTF8.self)
                lineBuffer.removeAll(keepingCapacity: true)
                lineOverflow = false
                if overflowed {
                    currentEvent = ""
                    dataLines.removeAll(keepingCapacity: false)
                    dataBytes = 0
                    dropEvent = true
                    continue
                }
                if line.isEmpty {
                    if dropEvent {
                        currentEvent = ""
                        dataLines.removeAll(keepingCapacity: false)
                        dataBytes = 0
                        dropEvent = false
                        continue
                    }
                    if !dataLines.isEmpty {
                        handleSSEEvent(name: currentEvent, data: dataLines.joined(separator: "\n"))
                    }
                    currentEvent = ""
                    dataLines.removeAll(keepingCapacity: true)
                    dataBytes = 0
                    continue
                }
                if line.hasPrefix(":") { continue }
                if dropEvent { continue }
                if line.hasPrefix("event:") {
                    currentEvent = String(line.dropFirst(6)).trimmingCharacters(in: .whitespaces)
                } else if line.hasPrefix("data:") {
                    var value = String(line.dropFirst(5))
                    if value.hasPrefix(" ") { value.removeFirst() }
                    let byteCount = value.utf8.count + 1
                    if dataBytes + byteCount > maxEventBytes {
                        currentEvent = ""
                        dataLines.removeAll(keepingCapacity: false)
                        dataBytes = 0
                        dropEvent = true
                        continue
                    }
                    dataLines.append(value)
                    dataBytes += byteCount
                }
            } else if !lineOverflow {
                if lineBuffer.count >= maxEventBytes {
                    lineOverflow = true
                    lineBuffer.removeAll(keepingCapacity: false)
                } else {
                    lineBuffer.append(byte)
                }
            }
        }
        if !dropEvent, !dataLines.isEmpty {
            handleSSEEvent(name: currentEvent, data: dataLines.joined(separator: "\n"))
        }
    }

    private func handleSSEEvent(name: String, data: String) {
        let accepted = name == "overview" || name.isEmpty || name == "message" || data.contains("\"runs\"")
        guard accepted, let raw = data.data(using: .utf8), let payload = decodeOverview(raw) else {
            return
        }
        if name == "overview" || payload.runs != nil || data.contains("\"runs\"") {
            applyOverview(payload)
        }
    }

    private func decodeOverview(_ raw: Data) -> PillOverview? {
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        return try? decoder.decode(PillOverview.self, from: raw)
    }

    private func applyOverview(_ payload: PillOverview) {
        let previousOverview = overview
        let previousSize = visualSize
        let previousBarSize = barSize
        let previousRuns = Dictionary(
            uniqueKeysWithValues: (previousOverview?.runs ?? []).map { ($0.runID, $0) }
        )
        var previousQuotaStates: [String: String] = [:]
        for member in previousOverview?.members ?? [] {
            guard let id = member.id.map(PillModel.canonicalMemberID) else { continue }
            let quota = effectiveQuota(for: member)
            previousQuotaStates[id] = quotaStateValue(state: quota.state, member: member)
        }
        overview = payload
        let now = Date().timeIntervalSinceReferenceDate
        let newRuns = payload.runs ?? []
        var activeIDs = Set<String>()
        for run in newRuns where run.isActive {
            let runID = run.runID
            activeIDs.insert(runID)
            let wasActive = previousRuns[runID]?.isActive ?? false
            if activeFirstSeen[runID] == nil {
                activeFirstSeen[runID] = now
            }
            if !wasActive {
                if let memberID = runMemberID(run) {
                    let text = bubbleEventTranslation(
                        run.lastEvent,
                        memberID: memberID,
                        role: run.role,
                        isCompleted: false,
                        isFailed: false
                    )
                    triggerAutoBubble(
                        memberID: memberID,
                        text: text,
                        kind: .event,
                        isGreen: false,
                        now: now
                    )
                    if let pmID = activePMIdentifier, pmID != memberID {
                        triggerOrigamiLaunch(
                            run: run,
                            from: pmID,
                            to: memberID,
                            now: now,
                            heartbeat: false
                        )
                    }
                }
            } else if let previous = previousRuns[runID],
                      previous.lastEvent != run.lastEvent
                        || previous.updatedAt != run.updatedAt
                        || previous.updatedTs != run.updatedTs {
                if let memberID = runMemberID(run) {
                    let text = bubbleEventTranslation(
                        run.lastEvent,
                        memberID: memberID,
                        role: run.role,
                        isCompleted: false,
                        isFailed: false
                    )
                    triggerAutoBubble(
                        memberID: memberID,
                        text: text,
                        kind: .event,
                        isGreen: false,
                        now: now
                    )
                }
            }
        }
        for run in newRuns {
            let runID = run.runID
            let wasActive = previousRuns[runID]?.isActive ?? false
            guard wasActive, !run.isActive else { continue }
            guard let memberID = runMemberID(run) else { continue }
            let completed = run.status == "completed"
                && (run.outcome == "ok" || run.outcome == nil)
            let failed = run.isErrorState
                || run.status == "failed"
                || run.status == "timeout"
                || run.outcome == "error"
                || run.outcome == "timeout"
            if completed {
                let elapsedSec: Double = {
                    if let ms = run.durationMs, ms > 0 { return ms / 1000.0 }
                    if let first = activeFirstSeen[runID] { return max(0, now - first) }
                    return 0
                }()
                let viewingMember = expandMode == .member(memberID) || expandMode == .all
                if !viewingMember {
                    unreadCompletedMembers.insert(memberID)
                }
                if elapsedSec >= 30.0 {
                    let memberLabel = memberName(forID: memberID) ?? memberID
                    let taskLabel = (run.taskId ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
                    let target = taskLabel.isEmpty ? "后台任务" : taskLabel
                    let secs = Int(elapsedSec.rounded())
                    let durText = secs >= 60 ? "\(secs / 60)m\(secs % 60)s" : "\(secs)s"
                    postSystemNotification(
                        title: "Co-Work · 任务完成",
                        subtitle: "\(memberLabel)（用时 \(durText)）",
                        body: "\(target) 已完成，点开胶囊可一键看卡"
                    )
                }
                if let pmID = activePMIdentifier, pmID != memberID {
                    triggerOrigamiCompletion(
                        memberID: memberID,
                        pmID: pmID,
                        now: now,
                        isReviewer: run.role == "reviewer"
                    )
                }
                triggerAutoBubble(
                    memberID: memberID,
                    text: completionBubbleText(memberID, role: run.role),
                    kind: .completion,
                    isGreen: true,
                    now: now
                )
                triggerBotTransient(
                    memberID: memberID,
                    state: .celebrating,
                    duration: OrigamiFlightTiming.celebratingDuration,
                    now: now
                )
            } else if failed {
                let memberLabel = memberName(forID: memberID) ?? memberID
                let taskLabel = (run.taskId ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
                let target = taskLabel.isEmpty ? "后台任务" : taskLabel
                postSystemNotification(
                    title: "Co-Work · 任务异常",
                    subtitle: memberLabel,
                    body: "\(target) 执行失败，点开胶囊可一键接管"
                )
                triggerAutoBubble(
                    memberID: memberID,
                    text: "卡壳了，点我看看",
                    kind: .error,
                    isGreen: false,
                    now: now
                )
                triggerOrigamiFailure(
                    memberID: memberID,
                    pmID: activePMIdentifier,
                    now: now
                )
                triggerBotTransient(
                    memberID: memberID,
                    state: .error,
                    duration: OrigamiFlightTiming.errorDuration,
                    now: now
                )
            }
        }
        for member in payload.members ?? [] {
            guard let id = member.id.map(PillModel.canonicalMemberID) else { continue }
            guard let previousState = previousQuotaStates[id] else { continue }
            let quota = effectiveQuota(for: member)
            let newState = quotaStateValue(state: quota.state, member: member)
            if previousState == "cooldown" && newState == "available" {
                triggerAutoBubble(
                    memberID: id,
                    text: "冷却已结束，恢复可用 ⚡",
                    kind: .revive,
                    isGreen: true,
                    now: now
                )
            } else if previousState != "cooldown" && newState == "cooldown" {
                let memberLabel = member.name ?? id
                let resetRaw = quota.cooldownResetAt ?? member.cooldown?.resetAt
                let remaining = cooldownShortRemaining(resetRaw, now: Date(timeIntervalSinceReferenceDate: now))
                triggerAutoBubble(
                    memberID: id,
                    text: "额度耗尽 · 已切冷却 \(remaining)",
                    kind: .error,
                    isGreen: false,
                    now: now
                )
                postSystemNotification(
                    title: "Co-Work · 额度自动冷却",
                    subtitle: memberLabel,
                    body: "已自动切冷却（预计 \(remaining) 后恢复），跨会话派单已拦截"
                )
            }
        }
        activeFirstSeen = activeFirstSeen.filter { activeIDs.contains($0.key) }
        recomputeBotStates(now: Date(timeIntervalSinceReferenceDate: now))
        syncHeartbeatTask()
        syncDemoFlightTask()
        if let hovered = hoveredMemberID {
            maybeTriggerDailyGreeting(sourceMemberID: hovered)
        }
        refreshBubble()
        if visualSize != previousSize || barSize != previousBarSize {
            onLayoutChange?()
        }
    }

    private func setConnected(_ value: Bool) {
        if isConnected != value {
            isConnected = value
        }
    }

    func showToast(_ message: String, error: Bool) {
        toastTask?.cancel()
        toast = message
        toastIsError = error
        toastTask = Task { [weak self] in
            try? await Task.sleep(for: .seconds(2.6))
            if Task.isCancelled { return }
            self?.toast = nil
        }
    }

    private static func escapeAppleScriptString(_ raw: String) -> String {
        raw
            .replacingOccurrences(of: "\\", with: "\\\\")
            .replacingOccurrences(of: "\"", with: "\\\"")
            .replacingOccurrences(of: "\n", with: " ")
            .replacingOccurrences(of: "\r", with: " ")
    }

    private func postSystemNotification(title: String, subtitle: String, body: String) {
        guard !quietMode else { return }
        let safeTitle = Self.escapeAppleScriptString(title)
        let safeSubtitle = Self.escapeAppleScriptString(subtitle)
        let safeBody = Self.escapeAppleScriptString(body)
        let script = "display notification \"\(safeBody)\" with title \"\(safeTitle)\" subtitle \"\(safeSubtitle)\""
        DispatchQueue.global(qos: .utility).async {
            let proc = Process()
            proc.executableURL = URL(fileURLWithPath: "/usr/bin/osascript")
            proc.arguments = ["-e", script]
            proc.standardOutput = FileHandle.nullDevice
            proc.standardError = FileHandle.nullDevice
            try? proc.run()
            proc.waitUntilExit()
        }
    }

    private func resolvedRepoRoot() -> URL {
        if let exeURL = Bundle.main.executableURL?.resolvingSymlinksInPath() {
            let candidate = exeURL
                .deletingLastPathComponent()
                .deletingLastPathComponent()
                .deletingLastPathComponent()
            if FileManager.default.fileExists(atPath: candidate.appendingPathComponent("config/team.json").path) {
                return candidate
            }
        }
        return URL(fileURLWithPath: FileManager.default.currentDirectoryPath, isDirectory: true)
    }

    func openTaskDeliverable(taskId: String) {
        let trimmed = taskId.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty,
              !trimmed.contains("/"),
              !trimmed.contains("\\"),
              !trimmed.contains("..") else {
            showToast("任务编号无效", error: true)
            return
        }
        let repoRoot = resolvedRepoRoot()
        let taskDir = repoRoot.appendingPathComponent("tasks", isDirectory: true)
            .appendingPathComponent(trimmed, isDirectory: true)
        let briefFile = taskDir.appendingPathComponent("brief.md")
        let fm = FileManager.default
        if fm.fileExists(atPath: briefFile.path) {
            expandMode = .collapsed
            NSWorkspace.shared.open(briefFile)
            showToast("已打开任务卡", error: false)
            return
        }
        if fm.fileExists(atPath: taskDir.path) {
            expandMode = .collapsed
            NSWorkspace.shared.open(taskDir)
            showToast("已打开任务目录", error: false)
            return
        }
        if let dashURL = URL(string: serverBase + "/dashboard") {
            expandMode = .collapsed
            NSWorkspace.shared.open(dashURL)
            showToast("已打开中台看板", error: false)
            return
        }
        showToast("未找到任务卡文件", error: true)
    }

    private func bringTerminalToFront() {
        if let app = NSRunningApplication.runningApplications(
            withBundleIdentifier: "com.apple.Terminal"
        ).first {
            app.unhide()
            app.activate()
        }
        if let terminalURL = NSWorkspace.shared.urlForApplication(
            withBundleIdentifier: "com.apple.Terminal"
        ) {
            let cfg = NSWorkspace.OpenConfiguration()
            cfg.activates = true
            NSWorkspace.shared.openApplication(at: terminalURL, configuration: cfg) { _, _ in }
        }
    }

    func resume(taskId: String, member: String?) {
        guard resumingTaskId == nil else { return }
        guard let url = URL(string: serverBase + "/api/resume") else {
            showToast("接管失败：服务地址无效", error: true)
            return
        }
        resumingTaskId = taskId
        var body: [String: Any] = ["task_id": taskId, "dry_run": false]
        if let member, !member.isEmpty {
            body["member"] = member
        }
        guard let httpBody = try? JSONSerialization.data(withJSONObject: body) else {
            resumingTaskId = nil
            showToast("接管失败：请求编码错误", error: true)
            return
        }
        var request = URLRequest(url: url)
        request.httpMethod = "POST"
        request.httpBody = httpBody
        request.timeoutInterval = 20
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.setValue(serverBase, forHTTPHeaderField: "Origin")
        Task { [weak self] in
            guard let self else { return }
            defer { self.resumingTaskId = nil }
            do {
                let (data, response) = try await URLSession.shared.data(for: request)
                let status = (response as? HTTPURLResponse)?.statusCode ?? 0
                let json = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
                let ok = json?["ok"] as? Bool ?? false
                if ok && (200..<300).contains(status) {
                    self.expandMode = .collapsed
                    self.bringTerminalToFront()
                    self.showToast("已打开并置顶 Terminal", error: false)
                } else {
                    let reason = json?["reason"] as? String ?? "接管失败（HTTP \(status)）"
                    self.showToast(reason, error: true)
                }
            } catch {
                self.showToast("接管失败：\(error.localizedDescription)", error: true)
            }
        }
    }

    var demoFlightTarget: String? {
        demoFlyMember
    }

}

// MARK: - Formatting helpers

func formatElapsed(_ seconds: Double) -> String {
    let total = max(0, Int(seconds.rounded(.down)))
    let hours = total / 3600
    let minutes = (total % 3600) / 60
    let secs = total % 60
    if hours > 0 {
        return String(format: "%d:%02d:%02d", hours, minutes, secs)
    }
    return String(format: "%02d:%02d", minutes, secs)
}

func formatCompactDuration(_ seconds: Double) -> String {
    let total = max(0, Int(seconds.rounded()))
    if total < 60 { return "\(total)s" }
    let minutes = total / 60
    let secs = total % 60
    if minutes < 60 {
        return secs > 0 ? "\(minutes)m\(secs)s" : "\(minutes)m"
    }
    let hours = minutes / 60
    let remMinutes = minutes % 60
    return remMinutes > 0 ? "\(hours)h\(remMinutes)m" : "\(hours)h"
}

func runRelativeAgeText(_ run: PillRun, now: Date) -> String? {
    guard let ts = run.activityTimestamp else { return nil }
    let delta = max(0, now.timeIntervalSince1970 - ts)
    if delta < 60 { return "刚刚" }
    if delta < 3600 { return "\(Int(delta / 60))m前" }
    if delta < 86400 { return "\(Int(delta / 3600))h前" }
    return "\(Int(delta / 86400))d前"
}

func runElapsedText(_ run: PillRun, now: Date) -> String {
    if run.isActive {
        if let started = run.startedTs {
            return formatElapsed(now.timeIntervalSince1970 - started)
        }
        if let duration = run.durationMs, duration >= 0 {
            return formatElapsed(duration / 1000.0)
        }
        return "--:--"
    }
    if let age = runRelativeAgeText(run, now: now) {
        return age
    }
    if let duration = run.durationMs, duration >= 0 {
        return formatElapsed(duration / 1000.0)
    }
    return "--:--"
}

func runDurationAndAgeText(_ run: PillRun, now: Date) -> String {
    if run.isActive {
        return runElapsedText(run, now: now)
    }
    let dur: String? = {
        if let duration = run.durationMs, duration >= 0 {
            return formatCompactDuration(duration / 1000.0)
        }
        return nil
    }()
    let age = runRelativeAgeText(run, now: now)
    if let dur, let age { return "\(dur) · \(age)" }
    if let dur { return dur }
    if let age { return age }
    return "--:--"
}

func runStatusLabel(_ run: PillRun) -> String {
    if run.isActive { return "运行中" }
    if run.status == "completed" && (run.outcome == nil || run.outcome == "ok") {
        return "完成"
    }
    if run.status == "timeout" || run.outcome == "timeout" {
        return "超时"
    }
    if run.isErrorState || run.status == "failed" {
        return "失败"
    }
    if run.status == "stopped" || run.status == "aborted" {
        return "已停"
    }
    return "已结"
}

func runStatusColor(_ run: PillRun) -> Color {
    if run.isActive { return PillTheme.green }
    if run.status == "completed" && (run.outcome == nil || run.outcome == "ok") {
        return PillTheme.green.opacity(0.75)
    }
    if run.status == "timeout" || run.outcome == "timeout" {
        return PillTheme.amber
    }
    if run.isErrorState || run.status == "failed" || run.status == "stopped" || run.status == "aborted" {
        return PillTheme.red
    }
    return PillTheme.textSecondary
}

let runEffortSuffixes: [String] = ["xhigh", "minimal", "medium", "high", "low", "off", "max"]

let runModelShortNames: [String: String] = [
    "flash-lite": "Flash Lite",
    "flash": "Flash",
    "pro": "Pro",
    "ultra": "Ultra",
    "auto": "Auto",
    "gpt-5-mini": "GPT-5 Mini",
    "gpt-5-vision": "GPT-5 Vision",
    "gpt-5": "GPT-5",
    "gpt-5-pro": "GPT-5 Pro",
    "deepseek-reasoner": "DeepSeek Reasoner",
    "deepseek-v3": "DeepSeek V3",
    "quick-fast": "Quick Fast",
    "quick-balanced": "Quick Balanced",
    "quick-smart": "Quick Smart",
    "grok-3": "Grok 3",
    "hunyuan-turbo-free": "Hunyuan Turbo",
    "doubao-1.5-pro": "Doubao 1.5 Pro",
    "glm-4-plus": "GLM-4 Plus",
    "kimi-k2": "Kimi K2",
    "qwen-max": "Qwen Max",
]

func runModelEffortParts(_ run: PillRun) -> (model: String?, effort: String?) {
    let rawModel = (run.model ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
    var effort: String? = {
        let trimmed = (run.effort ?? "").trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        return trimmed.isEmpty ? nil : trimmed
    }()
    guard !rawModel.isEmpty else {
        return (nil, effort)
    }

    var base = rawModel
    var hasLongContext = false
    if base.lowercased().hasSuffix("[1m]") {
        hasLongContext = true
        base = String(base.dropLast(4)).trimmingCharacters(in: .whitespacesAndNewlines)
    }

    var lower = base.lowercased()
    var strippedGeminiPrefix = false
    if lower.hasPrefix("gemini-2.5-") {
        base = String(base.dropFirst("gemini-2.5-".count))
        lower = base.lowercased()
        strippedGeminiPrefix = true
    } else if lower.hasPrefix("gemini-") {
        base = String(base.dropFirst("gemini-".count))
        lower = base.lowercased()
        strippedGeminiPrefix = true
    }

    if strippedGeminiPrefix {
        for suffix in runEffortSuffixes {
            let token = "-\(suffix)"
            if lower.hasSuffix(token) && lower.count > token.count {
                base = String(base.dropLast(token.count))
                lower = base.lowercased()
                if effort == nil {
                    effort = suffix
                }
                break
            }
        }
    }

    let mapped = runModelShortNames[lower] ?? base
    let finalModel = mapped.isEmpty ? nil : (hasLongContext ? "\(mapped) [1M]" : mapped)
    return (finalModel, effort)
}

func runModelEffortCompactTag(_ run: PillRun) -> String? {
    let parts = runModelEffortParts(run)
    let items = [parts.model, parts.effort].compactMap { value -> String? in
        guard let value, !value.isEmpty else { return nil }
        return value
    }
    return items.isEmpty ? nil : items.joined(separator: " · ")
}

func runModelEffortTooltip(_ run: PillRun) -> String? {
    let rawModel = (run.model ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
    let rawEffort = (run.effort ?? "").trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    var items: [String] = []
    if !rawModel.isEmpty {
        items.append("模型: \(rawModel)")
    }
    if !rawEffort.isEmpty {
        items.append("档位: \(rawEffort)")
    }
    return items.isEmpty ? nil : items.joined(separator: " · ")
}

func runEffortColor(_ effort: String) -> Color {
    switch effort.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() {
    case "high", "xhigh", "max":
        return PillTheme.amber.opacity(0.92)
    case "medium":
        return PillTheme.accent.opacity(0.92)
    default:
        return PillTheme.textSecondary
    }
}

func cleanMarkdown(_ raw: String) -> String {
    var text = raw
    text = text.replacingOccurrences(
        of: "(?m)^\\s{0,3}#{1,6}\\s*",
        with: "",
        options: .regularExpression
    )
    text = text.replacingOccurrences(of: "**", with: "")
    text = text.replacingOccurrences(of: "__", with: "")
    text = text.replacingOccurrences(of: "`", with: "")
    text = text.replacingOccurrences(of: "\\s+", with: " ", options: .regularExpression)
    return text.trimmingCharacters(in: .whitespacesAndNewlines)
}

func clipBubbleText(_ raw: String, limit: Int = 16) -> String {
    let cleaned = cleanMarkdown(raw)
        .replacingOccurrences(of: "\n", with: " ")
        .trimmingCharacters(in: .whitespacesAndNewlines)
    guard !cleaned.isEmpty else { return "" }
    if cleaned.count <= limit { return cleaned }
    return String(cleaned.prefix(limit))
}

func extractBubbleFileName(_ raw: String) -> String? {
    let pattern = #"([A-Za-z0-9_\-]+\.[A-Za-z0-9]{1,8})"#
    guard let regex = try? NSRegularExpression(pattern: pattern) else { return nil }
    let ns = raw as NSString
    let matches = regex.matches(in: raw, range: NSRange(location: 0, length: ns.length))
    for match in matches.reversed() where match.numberOfRanges > 1 {
        let name = ns.substring(with: match.range(at: 1))
        if !name.isEmpty { return name }
    }
    return nil
}

func containsCJK(_ raw: String) -> Bool {
    raw.unicodeScalars.contains { scalar in
        (0x4E00...0x9FFF).contains(Int(scalar.value))
    }
}

func memberWorkingText(_ memberID: String?) -> String {
    switch memberID ?? "" {
    case "deepseek":
        return "写代码推进中…"
    case "gemini_pi":
        return "创作落盘中…"
    case "codex":
        return "严谨审查中…"
    case "antigravity":
        return "PM 坐镇盯盘中"
    case "agy_worker":
        return "AGY 写码推进中…"
    case "claude":
        return "休眠中，叫我再醒"
    default:
        return "推进处理中…"
    }
}

func completionBubbleText(_ memberID: String?, role: String?) -> String {
    if role == "reviewer" {
        return "搞定交差啦 ✓"
    }
    switch memberID ?? "" {
    case "deepseek":
        return "跑完测试交差 ✓"
    case "gemini_pi":
        return "初稿搞定交差 ✓"
    default:
        return "搞定交差啦 ✓"
    }
}

func bubbleEventTranslation(
    _ rawEvent: String?,
    memberID: String?,
    role: String?,
    isCompleted: Bool,
    isFailed: Bool
) -> String {
    if isCompleted {
        return clipBubbleText(completionBubbleText(memberID, role: role))
    }
    if isFailed {
        return "卡壳了，点我看看"
    }
    let raw = clipBubbleText(rawEvent ?? "")
    if role == "reviewer" {
        return "只读代码复核中…"
    }
    let lower = raw.lowercased()
    if lower.contains("step_start") {
        return "思考方案中…"
    }
    if raw.contains("Updated") || lower.contains("updated")
        || lower.contains("write") || lower.contains("edit") {
        if let name = extractBubbleFileName(raw) {
            return clipBubbleText("在改 \(name)…")
        }
        return "写代码中…"
    }
    if lower.contains("unittest") || lower.contains("pytest") || lower.contains("check") {
        return "跑测试验一下…"
    }
    if lower.contains("tool_call") || lower.contains("tool_execution_update") {
        return "推进处理中…"
    }
    if containsCJK(raw) {
        return clipBubbleText(raw)
    }
    return memberWorkingText(memberID)
}

func cooldownRechargeProgress(quota: PillQuota, member: PillMember, now: Date) -> Double? {
    let resetRaw = quota.cooldownResetAt ?? member.cooldown?.resetAt
    let recordedRaw = quota.cooldownRecordedAt ?? member.cooldown?.recordedAt
    guard let reset = parseCooldownDate(resetRaw, now: now),
          let recorded = parseCooldownDate(recordedRaw, now: now) else {
        return nil
    }
    let total = reset.timeIntervalSince(recorded)
    guard total > 0 else { return nil }
    let ratio = now.timeIntervalSince(recorded) / total
    return max(0.06, min(0.95, ratio))
}

func formatPercent(_ value: Double?) -> String {
    guard let value, value.isFinite else { return "—" }
    return String(format: "%.1f%%", max(0.0, min(1.0, value)) * 100.0)
}

func formatCompactNumber(_ value: Double?) -> String {
    guard let value, value.isFinite else { return "—" }
    let clamped = max(0.0, value)
    if clamped >= 1_000_000_000 {
        return String(format: "%.1fB", clamped / 1_000_000_000.0)
    }
    if clamped >= 1_000_000 {
        return String(format: "%.1fM", clamped / 1_000_000.0)
    }
    if clamped >= 1_000 {
        return String(format: "%.1fK", clamped / 1_000.0)
    }
    return String(format: "%.0f", clamped)
}

func formatCount(_ value: Double?) -> String {
    guard let value, value.isFinite else { return "0" }
    let clamped = max(0.0, value)
    if clamped >= 1_000_000_000 {
        return String(format: "%.1fB", clamped / 1_000_000_000.0)
    }
    if clamped >= 1_000_000 {
        return String(format: "%.1fM", clamped / 1_000_000.0)
    }
    if clamped >= 1_000 {
        return String(format: "%.1fK", clamped / 1_000.0)
    }
    return String(format: "%.0f", clamped)
}

func formatTokenReading(_ value: Double?) -> String {
    guard let value, value.isFinite else { return "0" }
    let clamped = max(0.0, value)
    if clamped >= 1_000_000_000 {
        return String(format: "%.2fB", clamped / 1_000_000_000.0)
    }
    if clamped >= 1_000_000 {
        return String(format: "%.2fM", clamped / 1_000_000.0)
    }
    if clamped >= 1_000 {
        return String(format: "%.1fK", clamped / 1_000.0)
    }
    return String(format: "%.0f", clamped)
}

func formatBalanceAmount(_ amount: Double, currency: String?) -> String {
    let cur = (currency ?? "CNY").uppercased()
    let symbol = cur == "CNY" ? "¥" : "\(cur) "
    return String(format: "%@%.2f", symbol, max(0.0, amount))
}

func quotaStateValue(state: String?, member: PillMember) -> String {
    if let state, !state.isEmpty { return state }
    if member.paused == true { return "paused" }
    if member.cooldown != nil { return "cooldown" }
    return "available"
}

/// Unified quota ring / bar semantic color by remaining percentage:
/// - 0% / exhausted / cooldown / paused -> muted grey (matches paused Claude)
/// - (0%, 20%] or state == "low" -> red
/// - (20%, 45%] or state == "warn" -> yellow
/// - (45%, 100%] -> green
func quotaRingColor(state: String, remainingRatio: Double) -> Color {
    if state == "paused" || state == "cooldown" || state == "exhausted" || remainingRatio <= 0.001 {
        return PillTheme.idle
    }
    if state == "low" || remainingRatio <= 0.20 {
        return PillTheme.red
    }
    if state == "warn" || remainingRatio <= 0.45 {
        return PillTheme.amber
    }
    return PillTheme.green
}

func quotaStateLabel(_ state: String) -> String {
    switch state {
    case "available": return "有额度"
    case "warn": return "额度偏低"
    case "low": return "快没额度"
    case "exhausted": return "额度用尽"
    case "cooldown": return "冷却中"
    case "paused": return "已停用"
    default: return "有额度"
    }
}

func parseCooldownDate(_ raw: String?, now: Date) -> Date? {
    guard let raw, !raw.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return nil }
    let text = raw.trimmingCharacters(in: .whitespacesAndNewlines)
    let iso = ISO8601DateFormatter()
    iso.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
    if let date = iso.date(from: text) { return date }
    iso.formatOptions = [.withInternetDateTime]
    if let date = iso.date(from: text) { return date }
    let parser = DateFormatter()
    parser.locale = Locale(identifier: "en_US_POSIX")
    parser.dateFormat = "yyyy-MM-dd'T'HH:mm:ssZ"
    if let date = parser.date(from: text) { return date }
    for format in ["HH:mm:ss", "HH:mm"] {
        let clock = DateFormatter()
        clock.locale = Locale(identifier: "en_US_POSIX")
        clock.dateFormat = format
        if let parsed = clock.date(from: text) {
            let calendar = Calendar.current
            let time = calendar.dateComponents([.hour, .minute, .second], from: parsed)
            var components = calendar.dateComponents([.year, .month, .day], from: now)
            components.hour = time.hour
            components.minute = time.minute
            components.second = time.second ?? 0
            return calendar.date(from: components)
        }
    }
    return nil
}

func cooldownClockText(_ raw: String?, now: Date = Date()) -> String {
    guard let date = parseCooldownDate(raw, now: now) else { return "--:--" }
    let formatter = DateFormatter()
    formatter.locale = Locale(identifier: "en_US_POSIX")
    formatter.dateFormat = "HH:mm"
    return formatter.string(from: date)
}

func cooldownShortRemaining(_ raw: String?, now: Date) -> String {
    guard let date = parseCooldownDate(raw, now: now) else { return "—" }
    let seconds = max(0, date.timeIntervalSince(now))
    let minutes = Int((seconds / 60.0).rounded(.up))
    let hours = minutes / 60
    if hours >= 24 {
        let days = hours / 24
        let remHours = hours % 24
        return remHours > 0 ? "\(days)d\(remHours)h" : "\(days)d"
    }
    if hours >= 1 {
        let remMinutes = minutes % 60
        return remMinutes > 0 ? "\(hours)h\(remMinutes)m" : "\(hours)h"
    }
    return "\(minutes)m"
}

func peekPercentText(_ value: Double?) -> String {
    guard let value, value.isFinite else { return "—" }
    return String(
        format: "%.0f%%",
        max(0.0, min(1.0, value)) * 100.0
    )
}

// MARK: - Member avatar circle

// MARK: - Native Gemini 4-point sparkle + artwork cache

struct GeminiStarShape: Shape, Sendable {
    func path(in rect: CGRect) -> Path {
        let side = min(rect.width, rect.height)
        let ox = rect.midX - side / 2
        let oy = rect.midY - side / 2
        let s = side / 24.0
        func pt(_ x: CGFloat, _ y: CGFloat) -> CGPoint {
            CGPoint(x: ox + x * s, y: oy + y * s)
        }
        var path = Path()
        path.move(to: pt(12, 0))
        path.addCurve(to: pt(24, 12), control1: pt(12, 6.6), control2: pt(17.4, 12))
        path.addCurve(to: pt(12, 24), control1: pt(17.4, 12), control2: pt(12, 17.4))
        path.addCurve(to: pt(0, 12), control1: pt(12, 17.4), control2: pt(6.6, 12))
        path.addCurve(to: pt(12, 0), control1: pt(6.6, 12), control2: pt(12, 6.6))
        path.closeSubpath()
        return path
    }
}

@MainActor
enum HUDArtworkCache {
    private static var customDir: URL?
    private static var cache: [String: NSImage] = [:]
    private static var missing: Set<String> = []

    private static let openAIGreen = NSColor(
        srgbRed: 16.0 / 255.0,
        green: 163.0 / 255.0,
        blue: 127.0 / 255.0,
        alpha: 1.0
    )

    static func configure(assetsDir: String?) {
        guard let assetsDir, !assetsDir.isEmpty else { return }
        customDir = URL(fileURLWithPath: assetsDir, isDirectory: true)
        cache.removeAll()
        missing.removeAll()
    }

    private static func candidateDirectories() -> [URL] {
        var dirs: [URL] = []
        if let customDir {
            dirs.append(customDir)
        }
        let exe = URL(fileURLWithPath: CommandLine.arguments[0]).resolvingSymlinksInPath()
        let repoFromBin = exe
            .deletingLastPathComponent()
            .deletingLastPathComponent()
            .deletingLastPathComponent()
            .appendingPathComponent("src/cowork/pill/assets", isDirectory: true)
        dirs.append(repoFromBin)
        let cwdAssets = URL(
            fileURLWithPath: FileManager.default.currentDirectoryPath,
            isDirectory: true
        ).appendingPathComponent("src/cowork/pill/assets", isDirectory: true)
        dirs.append(cwdAssets)
        return dirs
    }

    private static func assetSpec(for canonicalID: String) -> (file: String, tint: NSColor?)? {
        switch canonicalID {
        case "antigravity": return ("antigravity", nil)
        case "agy_worker": return ("agy_worker", nil)
        case "codex", "chatgpt_web": return ("chatgpt", openAIGreen)
        case "deepseek": return ("deepseek", nil)
        case "aws_quick": return ("aws_quick", nil)
        case "grok": return ("grok", .white)
        case "doubao": return ("doubao", nil)
        case "codebuddy": return ("codebuddy", nil)
        case "claude": return ("claude", nil)
        default: return nil
        }
    }

    private static func tinted(_ source: NSImage, color: NSColor) -> NSImage {
        let targetSize = source.size.width > 0 && source.size.height > 0
            ? source.size
            : NSSize(width: 128, height: 128)
        return NSImage(size: targetSize, flipped: false) { rect in
            source.draw(in: rect)
            color.setFill()
            rect.fill(using: .sourceAtop)
            return true
        }
    }

    static func image(for rawID: String?) -> NSImage? {
        guard let rawID = rawID?.trimmingCharacters(in: .whitespacesAndNewlines),
              !rawID.isEmpty else {
            return nil
        }
        let canonical = PillModel.canonicalMemberID(rawID)
        if let hit = cache[canonical] { return hit }
        if missing.contains(canonical) { return nil }
        guard let spec = assetSpec(for: canonical) else {
            missing.insert(canonical)
            return nil
        }
        for dir in candidateDirectories() {
            let fileURL = dir.appendingPathComponent("\(spec.file).png")
            if let loaded = NSImage(contentsOf: fileURL) {
                let finalImage = spec.tint.map { tinted(loaded, color: $0) } ?? loaded
                cache[canonical] = finalImage
                return finalImage
            }
        }
        missing.insert(canonical)
        return nil
    }
}

struct ModelLogoView: View {
    let memberID: String?
    let fallbackBadge: String
    var size: CGFloat = 15.5
    var isPaused: Bool = false

    private static var isGemini: (String?) -> Bool = { raw in
        guard let raw = raw?.trimmingCharacters(in: .whitespacesAndNewlines), !raw.isEmpty else {
            return false
        }
        let id = PillModel.canonicalMemberID(raw)
        return id == "gemini_pi" || id == "google_flow"
    }

    private static func hex(_ rgb: UInt32) -> Color {
        Color(
            red: Double((rgb >> 16) & 0xFF) / 255.0,
            green: Double((rgb >> 8) & 0xFF) / 255.0,
            blue: Double(rgb & 0xFF) / 255.0
        )
    }

    private static var geminiGradient: LinearGradient {
        LinearGradient(
            colors: [hex(0x4285F4), hex(0x8B7CF6), hex(0xD96570)],
            startPoint: .topLeading,
            endPoint: .bottomTrailing
        )
    }

    var body: some View {
        Group {
            if let artwork = HUDArtworkCache.image(for: memberID) {
                Image(nsImage: artwork)
                    .interpolation(.high)
                    .resizable()
                    .scaledToFit()
            } else if Self.isGemini(memberID) {
                GeminiStarShape()
                    .fill(Self.geminiGradient, style: FillStyle(eoFill: false))
            } else {
                Text(fallbackBadge)
                    .font(.system(size: max(7, size * 0.72), weight: .bold))
                    .foregroundStyle(isPaused ? Color.white.opacity(0.65) : PillTheme.textPrimary)
                    .lineLimit(1)
                    .minimumScaleFactor(0.6)
            }
        }
        .frame(width: size, height: size)
        .saturation(isPaused ? 0.35 : 1.0)
        .opacity(isPaused ? 0.45 : 1.0)
    }
}

// MARK: - Pixel bot states, eyes & 5×7 (5x7) pixel signs
// Signs: cross ×, hourglass ⧗, ellipsis ..., exclamation !

enum BotSignSpec {
    static let cross: [String] = [
        "10001",
        "10001",
        "01010",
        "00100",
        "01010",
        "10001",
        "10001",
    ]
    static let hourglass: [String] = [
        "11111",
        "10001",
        "01010",
        "00100",
        "01010",
        "10001",
        "11111",
    ]
    static let ellipsis: [String] = [
        "00000",
        "00000",
        "00000",
        "10101",
        "00000",
        "00000",
        "00000",
    ]
    static let exclamation: [String] = [
        "00100",
        "00100",
        "00100",
        "00100",
        "00100",
        "00000",
        "00100",
    ]

    static func pattern(for sign: BotSignKind) -> [String] {
        switch sign {
        case .cross: return cross
        case .hourglass: return hourglass
        case .ellipsis: return ellipsis
        case .exclamation: return exclamation
        }
    }
}

struct BotSignView: View {
    let sign: BotSignKind
    var pixelSize: CGFloat = 1.0

    private func canvasView(time: TimeInterval) -> some View {
        Canvas { context, size in
            let rows = BotSignSpec.pattern(for: sign)
            let columnCount = rows.first?.count ?? 0
            guard columnCount > 0, !rows.isEmpty else { return }
            let cell = min(
                size.width / CGFloat(columnCount),
                size.height / CGFloat(rows.count)
            )
            let originX = (size.width - cell * CGFloat(columnCount)) / 2
            let originY = (size.height - cell * CGFloat(rows.count)) / 2
            let outlinePad = max(0.65, cell * 0.52)
            for (rowIndex, row) in rows.enumerated() {
                for (columnIndex, bit) in row.enumerated() where bit == "1" {
                    let rect = CGRect(
                        x: originX + CGFloat(columnIndex) * cell,
                        y: originY + CGFloat(rowIndex) * cell,
                        width: cell,
                        height: cell
                    )
                    let outline = rect.insetBy(dx: -outlinePad, dy: -outlinePad)
                    context.fill(Path(outline), with: .color(Color.black.opacity(0.88)))
                    var alpha = 1.0
                    if sign == .ellipsis {
                        let wave = sin(time * 5.0 - Double(columnIndex) * 1.1)
                        alpha = 0.58 + 0.42 * (wave * 0.5 + 0.5)
                    }
                    context.fill(Path(rect), with: .color(Color.white.opacity(alpha)))
                }
            }
        }
    }

    var body: some View {
        Group {
            if sign == .ellipsis {
                TimelineView(.animation) { timeline in
                    canvasView(time: timeline.date.timeIntervalSinceReferenceDate)
                }
            } else {
                canvasView(time: 0)
            }
        }
        .frame(
            width: 5 * pixelSize + 1.4,
            height: 7 * pixelSize + 1.4
        )
        .allowsHitTesting(false)
        .accessibilityHidden(true)
    }
}

struct MemberAvatarCircle: View {
    let member: PillMember
    let quota: PillQuota
    let badge: String
    let diameter: CGFloat
    let isActive: Bool
    let isReviewerActive: Bool
    let isSelected: Bool
    let isPm: Bool
    let now: Date
    let quiet: Bool
    let botState: MemberBotState
    let sign: BotSignKind?
    var hasUnreadCompletion: Bool = false

    private var state: String {
        quotaStateValue(state: quota.state, member: member)
    }

    private var remainingRatio: Double {
        if let ratio = quota.remainingRatio, ratio.isFinite {
            return max(0.0, min(1.0, ratio))
        }
        return state == "available" ? 1.0 : 0.0
    }

    private var ringDiameter: CGFloat {
        diameter
    }

    private var isPaused: Bool {
        state == "paused" || member.paused == true
    }

    private var isDepleted: Bool {
        isPaused || state == "cooldown" || state == "exhausted" || remainingRatio <= 0.001
    }

    private var hasExplicitCap: Bool {
        quota.cap != nil && quota.capDimension != nil && quota.capDimension != "cooldown"
    }

    private var shouldBreathe: Bool {
        (isActive || botState == .working) && !quiet && !isDepleted
    }

    private var breathingColor: Color {
        isReviewerActive ? PillTheme.accent : PillTheme.green
    }

    var body: some View {
        ZStack {
            Circle()
                .strokeBorder(PillTheme.meterTrack, lineWidth: PillMetrics.quotaRingWidth)
                .frame(width: ringDiameter, height: ringDiameter)
            if shouldBreathe {
                ActiveBreathingRingView(
                    color: breathingColor,
                    diameter: ringDiameter,
                    ring: quotaRing
                )
            } else {
                quotaRing
                    .frame(width: ringDiameter, height: ringDiameter)
            }
            ModelLogoView(
                memberID: member.id,
                fallbackBadge: badge,
                size: PillMetrics.logoSize,
                isPaused: isDepleted
            )
            .scaleEffect(!isDepleted && botState == .celebrating ? 1.08 : 1.0)
            .rotationEffect(.degrees(!isDepleted && botState == .error ? -6 : 0))
            if let sign {
                BotSignView(sign: sign, pixelSize: 0.85)
                    .offset(x: diameter * 0.31, y: -diameter * 0.27)
            }
            if hasUnreadCompletion && !shouldBreathe && !isDepleted {
                Circle()
                    .fill(PillTheme.green)
                    .frame(width: 4.5, height: 4.5)
                    .overlay(
                        Circle()
                            .stroke(PillTheme.surface, lineWidth: 1.0)
                    )
                    .offset(x: diameter * 0.34, y: diameter * 0.32)
            }
            if isPm {
                ZStack {
                    Circle()
                        .fill(PillTheme.surface)
                        .frame(width: 10, height: 10)
                    Image(systemName: "crown.fill")
                        .font(.system(size: 5.5, weight: .semibold))
                        .foregroundStyle(PillTheme.crownGold.opacity(0.95))
                }
                .offset(x: diameter * 0.34, y: -diameter * 0.34)
            }
            if isSelected {
                Circle()
                    .strokeBorder(Color.white.opacity(0.65), lineWidth: 0.75)
                    .frame(width: diameter + 2, height: diameter + 2)
            }
        }
        .frame(width: diameter, height: diameter)
        .opacity(isDepleted ? 0.48 : 1.0)
    }

    @ViewBuilder
    private var quotaRing: some View {
        if isDepleted {
            // Unified depleted / cooldown / paused ring: muted grey dashed outline (matches Claude).
            Circle()
                .strokeBorder(
                    PillTheme.idle.opacity(0.75),
                    style: StrokeStyle(
                        lineWidth: PillMetrics.quotaRingWidth,
                        lineCap: .butt,
                        dash: [2.4, 2.4]
                    )
                )
        } else {
            let ratio = max(0.05, min(1.0, remainingRatio))
            let color = quotaRingColor(state: state, remainingRatio: remainingRatio)
            let isFullIdleGreen = color == PillTheme.green && ratio >= 0.999 && !isActive && !hasExplicitCap
            let strokeOpacity: Double = isFullIdleGreen ? 0.45 : (color == PillTheme.green && !isActive ? 0.85 : 1.0)
            if ratio >= 0.999 {
                Circle()
                    .inset(by: PillMetrics.quotaRingWidth / 2)
                    .stroke(
                        color.opacity(strokeOpacity),
                        lineWidth: PillMetrics.quotaRingWidth
                    )
            } else {
                Circle()
                    .inset(by: PillMetrics.quotaRingWidth / 2)
                    .trim(from: 0.0, to: CGFloat(ratio))
                    .stroke(
                        color.opacity(strokeOpacity),
                        style: StrokeStyle(
                            lineWidth: PillMetrics.quotaRingWidth,
                            lineCap: .round
                        )
                    )
                    .rotationEffect(.degrees(-90))
            }
        }
    }
}

private struct ActiveBreathingRingView<Ring: View>: View {
    let color: Color
    let diameter: CGFloat
    let ring: Ring

    private func rippleWave(progress raw: Double) -> some View {
        let u = raw - floor(raw)
        let eased = 1.0 - pow(1.0 - u, 1.55)
        let scale = 1.0 + 0.46 * eased
        let fadeIn = min(1.0, u / 0.14)
        let smoothIn = fadeIn * fadeIn * (3.0 - 2.0 * fadeIn)
        let opacity = 0.94 * smoothIn * pow(1.0 - eased, 1.35)
        let strokeW = max(0.6, 1.9 - 1.3 * eased)
        return Circle()
            .stroke(color.opacity(opacity), lineWidth: strokeW)
            .frame(width: diameter, height: diameter)
            .scaleEffect(scale)
            .shadow(color: color.opacity(opacity * 0.80), radius: 3.2)
    }

    var body: some View {
        TimelineView(.animation) { timeline in
            let t = timeline.date.timeIntervalSinceReferenceDate
            let cycle = t / 3.8
            let corePulse = 0.5 + 0.5 * sin(t * 1.65)
            ZStack {
                rippleWave(progress: cycle)
                rippleWave(progress: cycle + 0.5)
                ring
                    .frame(width: diameter, height: diameter)
                    .shadow(
                        color: color.opacity(0.36 + 0.42 * corePulse),
                        radius: 2.0 + 2.8 * corePulse
                    )
                    .opacity(0.86 + 0.14 * corePulse)
            }
        }
    }
}

struct MemberCircleButton: View {
    @ObservedObject var model: PillModel
    let member: PillMember
    let now: Date

    var body: some View {
        let id = member.id ?? ""
        let canonical = PillModel.canonicalMemberID(id)
        let active = model.isMemberActive(member)
        let selected = model.isMemberSelected(member)
        let isHovered = model.barHoveredMemberID == canonical
        let isPressed = model.pressedMemberID == canonical
        let isPm = member.isPm == true || id == model.activePMIdentifier
        let quota = model.effectiveQuota(for: member)
        let reviewerActive = model.isMemberReviewerActive(member)
        let state = quotaStateValue(state: quota.state, member: member)
        let botState = model.botState(for: id, now: now)
        let sign = model.botSign(for: member, botState: botState, now: now)
        Button(action: {
            model.toggleMember(id)
        }) {
            MemberAvatarCircle(
                member: member,
                quota: quota,
                badge: PillModel.badge(for: member),
                diameter: PillMetrics.circleSize,
                isActive: active,
                isReviewerActive: reviewerActive,
                isSelected: selected,
                isPm: isPm,
                now: now,
                quiet: model.quietMode,
                botState: botState,
                sign: sign,
                hasUnreadCompletion: model.unreadCompletedMembers.contains(id)
            )
        }
        .buttonStyle(.plain)
        .frame(width: PillMetrics.circleSize, height: PillMetrics.circleSize)
        .contentShape(Circle())
        .overlay(
            Circle()
                .stroke(
                    Color.white.opacity(isPressed ? 0.55 : (isHovered && !selected ? 0.34 : 0.0)),
                    lineWidth: isPressed ? 1.2 : 0.75
                )
                .frame(width: PillMetrics.circleSize + 3, height: PillMetrics.circleSize + 3)
                .allowsHitTesting(false)
        )
        .help("\(member.name ?? id) · \(quotaStateLabel(state))")
    }
}

// MARK: - Paper plane flight overlay

struct OrigamiPlaneShape: Shape, Sendable {
    var foldProgress: CGFloat

    // Minimalist monoline landscape envelope (88x60) -> symmetric razor-sharp dart plane.
    static let envelopeVertices: [CGPoint] = [
        CGPoint(x: 6, y: 20),
        CGPoint(x: 50, y: 20),
        CGPoint(x: 94, y: 20),
        CGPoint(x: 94, y: 80),
        CGPoint(x: 50, y: 80),
        CGPoint(x: 6, y: 80),
    ]
    static let planeVertices: [CGPoint] = [
        CGPoint(x: 10, y: 16),
        CGPoint(x: 53, y: 33),
        CGPoint(x: 96, y: 50),
        CGPoint(x: 53, y: 67),
        CGPoint(x: 10, y: 84),
        CGPoint(x: 28, y: 50),
    ]

    func path(in rect: CGRect) -> Path {
        let progress = max(0.0, min(1.0, foldProgress))
        let scale = min(rect.width / 100.0, rect.height / 100.0)
        let originX = rect.midX - 50.0 * scale
        let originY = rect.midY - 50.0 * scale
        var path = Path()
        for index in 0..<6 {
            let envelope = Self.envelopeVertices[index]
            let plane = Self.planeVertices[index]
            let x = envelope.x + (plane.x - envelope.x) * progress
            let y = envelope.y + (plane.y - envelope.y) * progress
            let point = CGPoint(x: originX + x * scale, y: originY + y * scale)
            if index == 0 {
                path.move(to: point)
            } else {
                path.addLine(to: point)
            }
        }
        path.closeSubpath()
        return path
    }
}

private func origamiPoint(_ x: CGFloat, _ y: CGFloat, in rect: CGRect) -> CGPoint {
    let scale = min(rect.width / 100.0, rect.height / 100.0)
    let originX = rect.midX - 50.0 * scale
    let originY = rect.midY - 50.0 * scale
    return CGPoint(x: originX + x * scale, y: originY + y * scale)
}

struct OrigamiFlapShape: Shape, Sendable {
    // Open/close minimalist V-flap stroke anchored at top edge y=20.
    func path(in rect: CGRect) -> Path {
        var path = Path()
        path.move(to: origamiPoint(6, 20, in: rect))
        path.addLine(to: origamiPoint(50, 54, in: rect))
        path.addLine(to: origamiPoint(94, 20, in: rect))
        return path
    }
}

struct OrigamiPlaneDetailShape: Shape, Sendable {
    // Minimalist single center spine: M28 50 L96 50
    func path(in rect: CGRect) -> Path {
        var path = Path()
        path.move(to: origamiPoint(28, 50, in: rect))
        path.addLine(to: origamiPoint(96, 50, in: rect))
        return path
    }
}

struct OrigamiPlaneView: View {
    let foldProgress: CGFloat
    let role: OrigamiPlaneRole
    let flapOpen: Bool
    let letterProgress: CGFloat
    let showLetter: Bool
    var size: CGFloat = 18

    var body: some View {
        let _ = letterProgress
        let _ = showLetter
        let clampedFold = max(0.0, min(1.0, foldProgress))
        // Flap flips up while packing/delivering (scaleY: -1) and closes before folding (scaleY: 1).
        let flapScaleY: CGFloat = flapOpen ? -1 : 1
        let envelopeOpacity = Double(max(0.0, min(1.0, 1.0 - clampedFold * 1.55)))
        let planeOpacity = Double(max(0.0, min(1.0, (clampedFold - 0.35) * 2.0)))
        let lineStyle = StrokeStyle(lineWidth: 1.25, lineCap: .round, lineJoin: .round)
        let innerStyle = StrokeStyle(lineWidth: 1.0, lineCap: .round, lineJoin: .round)
        let ink = role.strokeColor
        ZStack(alignment: .center) {
            // Subtle dark obsidian backing matches the capsule and guarantees crisp contrast
            // over both bright (browser/web) and dark (IDE) windows with zero white paper clutter.
            OrigamiPlaneShape(foldProgress: clampedFold)
                .fill(Color.black.opacity(0.84))
            OrigamiPlaneShape(foldProgress: clampedFold)
                .stroke(ink, style: lineStyle)
            if envelopeOpacity > 0.01 {
                OrigamiFlapShape()
                    .stroke(ink.opacity(0.85), style: innerStyle)
                    .scaleEffect(x: 1, y: flapScaleY, anchor: UnitPoint(x: 0.5, y: 0.2))
                    .opacity(envelopeOpacity)
            }
            if planeOpacity > 0.01 {
                OrigamiPlaneDetailShape()
                    .stroke(ink.opacity(0.62), style: innerStyle)
                    .opacity(planeOpacity)
            }
        }
        .frame(width: size, height: size)
    }
}

struct OrigamiFlightRoute: Sendable {
    static let segmentCount = 64
    let start: CGPoint
    let end: CGPoint
    let control1: CGPoint
    let control2: CGPoint
    private let samplePoints: [CGPoint]
    private let cumulativeLengths: [CGFloat]
    private let sampleAngles: [CGFloat]
    let totalLength: CGFloat

    init(from start: CGPoint, to end: CGPoint, bounds: CGRect, edge: DockEdge = .top) {
        self.start = start
        self.end = end
        let c1: CGPoint
        let c2: CGPoint
        switch edge {
        case .top:
            let dx = end.x - start.x
            let direction: CGFloat = dx >= 0 ? 1 : -1
            let distance = abs(dx)
            let baseY = max(start.y, end.y)
            let availableDrop = max(4.0, bounds.maxY - baseY - 3.0)
            let near = distance < 96.0
            let bulge = min(
                availableDrop,
                near ? max(10.0, min(availableDrop, 22.0)) : max(6.0, min(availableDrop, 12.0))
            )
            let minX = bounds.minX + 2.0
            let maxX = max(minX, bounds.maxX - 2.0)
            func clampedX(_ value: CGFloat) -> CGFloat {
                min(max(value, minX), maxX)
            }
            if near {
                let overshoot = min(18.0, max(8.0, distance * 0.35))
                c1 = CGPoint(
                    x: clampedX(start.x - direction * overshoot),
                    y: start.y + bulge * 0.78
                )
                c2 = CGPoint(
                    x: clampedX(end.x + direction * overshoot),
                    y: end.y + bulge * 0.78
                )
            } else {
                c1 = CGPoint(x: start.x + dx * 0.25, y: start.y + bulge)
                c2 = CGPoint(x: start.x + dx * 0.75, y: end.y + bulge)
            }
        case .left, .right:
            let inward: CGFloat = edge == .left ? 1 : -1
            let dy = end.y - start.y
            let direction: CGFloat = dy >= 0 ? 1 : -1
            let distance = abs(dy)
            let baseX = edge == .left ? max(start.x, end.x) : min(start.x, end.x)
            let available = edge == .left
                ? max(4.0, bounds.maxX - baseX - 3.0)
                : max(4.0, baseX - bounds.minX - 3.0)
            let near = distance < 96.0
            let bulge = min(
                available,
                near ? max(10.0, min(available, 22.0)) : max(6.0, min(available, 12.0))
            )
            let minY = bounds.minY + 2.0
            let maxY = max(minY, bounds.maxY - 2.0)
            func clampedY(_ value: CGFloat) -> CGFloat {
                min(max(value, minY), maxY)
            }
            if near {
                let overshoot = min(18.0, max(8.0, distance * 0.35))
                c1 = CGPoint(
                    x: start.x + inward * bulge * 0.78,
                    y: clampedY(start.y - direction * overshoot)
                )
                c2 = CGPoint(
                    x: end.x + inward * bulge * 0.78,
                    y: clampedY(end.y + direction * overshoot)
                )
            } else {
                c1 = CGPoint(
                    x: start.x + inward * bulge,
                    y: start.y + dy * 0.25
                )
                c2 = CGPoint(
                    x: start.x + inward * bulge,
                    y: start.y + dy * 0.75
                )
            }
        }
        self.control1 = c1
        self.control2 = c2
        var points: [CGPoint] = []
        var lengths: [CGFloat] = []
        var angles: [CGFloat] = []
        var cumulative: CGFloat = 0
        var previousPoint: CGPoint?
        var previousAngle: CGFloat?
        let count = Self.segmentCount
        for index in 0...count {
            let t = CGFloat(index) / CGFloat(count)
            let point = Self.cubic(start, c1, c2, end, t)
            points.append(point)
            if let previousPoint {
                cumulative += hypot(point.x - previousPoint.x, point.y - previousPoint.y)
            }
            lengths.append(cumulative)
            let tangent = Self.cubicTangent(start, c1, c2, end, t)
            let rawAngle = atan2(tangent.y, tangent.x)
            let angle = previousAngle.map { Self.unwrap(rawAngle, previous: $0) } ?? rawAngle
            angles.append(angle)
            previousAngle = angle
            previousPoint = point
        }
        self.samplePoints = points
        self.cumulativeLengths = lengths
        self.sampleAngles = angles
        self.totalLength = max(cumulative, 0.0001)
    }

    static func unwrap(_ angle: CGFloat, previous: CGFloat) -> CGFloat {
        var value = angle
        let twoPi = CGFloat.pi * 2.0
        while value - previous > CGFloat.pi {
            value -= twoPi
        }
        while previous - value > CGFloat.pi {
            value += twoPi
        }
        return value
    }

    private static func cubic(
        _ p0: CGPoint,
        _ p1: CGPoint,
        _ p2: CGPoint,
        _ p3: CGPoint,
        _ t: CGFloat
    ) -> CGPoint {
        let oneMinus = 1.0 - t
        let a = oneMinus * oneMinus * oneMinus
        let b = 3.0 * oneMinus * oneMinus * t
        let c = 3.0 * oneMinus * t * t
        let d = t * t * t
        return CGPoint(
            x: a * p0.x + b * p1.x + c * p2.x + d * p3.x,
            y: a * p0.y + b * p1.y + c * p2.y + d * p3.y
        )
    }

    private static func cubicTangent(
        _ p0: CGPoint,
        _ p1: CGPoint,
        _ p2: CGPoint,
        _ p3: CGPoint,
        _ t: CGFloat
    ) -> CGPoint {
        let oneMinus = 1.0 - t
        let x = 3.0 * oneMinus * oneMinus * (p1.x - p0.x)
            + 6.0 * oneMinus * t * (p2.x - p1.x)
            + 3.0 * t * t * (p3.x - p2.x)
        let y = 3.0 * oneMinus * oneMinus * (p1.y - p0.y)
            + 6.0 * oneMinus * t * (p2.y - p1.y)
            + 3.0 * t * t * (p3.y - p2.y)
        return CGPoint(x: x, y: y)
    }

    /// Constant-speed arc-length position lookup via 64-segment table + binary search.
    func position(at progress: Double) -> CGPoint {
        let clamped = min(max(progress, 0.0), 1.0)
        if clamped <= 0 { return samplePoints[0] }
        if clamped >= 1 { return samplePoints[samplePoints.count - 1] }
        let total = cumulativeLengths[cumulativeLengths.count - 1]
        let target = CGFloat(clamped) * total
        var low = 0
        var high = cumulativeLengths.count - 1
        while low + 1 < high {
            let middle = (low + high) / 2
            if cumulativeLengths[middle] <= target {
                low = middle
            } else {
                high = middle
            }
        }
        let span = cumulativeLengths[high] - cumulativeLengths[low]
        let local = span > 0.0001 ? (target - cumulativeLengths[low]) / span : 0
        let a = samplePoints[low]
        let b = samplePoints[high]
        return CGPoint(x: a.x + (b.x - a.x) * local, y: a.y + (b.y - a.y) * local)
    }

    func unwrappedAngle(at progress: Double) -> CGFloat {
        let clamped = min(max(progress, 0.0), 1.0)
        if clamped <= 0 { return sampleAngles[0] }
        let scaled = CGFloat(clamped) * CGFloat(Self.segmentCount)
        let lower = min(Int(floor(scaled)), Self.segmentCount)
        let upper = min(lower + 1, Self.segmentCount)
        let local = scaled - CGFloat(lower)
        return sampleAngles[lower] + (sampleAngles[upper] - sampleAngles[lower]) * local
    }

    func trailPath(upTo progress: Double) -> Path {
        let clamped = min(max(progress, 0.0), 1.0)
        var path = Path()
        guard clamped > 0 else { return path }
        let scaled = CGFloat(clamped) * CGFloat(Self.segmentCount)
        let fullIndex = min(Int(floor(scaled)), Self.segmentCount)
        path.move(to: samplePoints[0])
        if fullIndex > 0 {
            for index in 1...fullIndex {
                path.addLine(to: samplePoints[index])
            }
        }
        path.addLine(to: position(at: clamped))
        return path
    }
}

private struct OrigamiPhaseState {
    let position: CGPoint
    let foldProgress: CGFloat
    let flapOpen: Bool
    let letterProgress: CGFloat
    let showLetter: Bool
    let rotation: CGFloat
    let opacity: Double
    let scale: CGFloat
    let trailProgress: Double?
}

struct OrigamiFlightStageView: View {
    @ObservedObject var model: PillModel
    let edge: DockEdge
    let visualSize: CGSize
    let barOrigin: CGPoint

    private func lanePoint(for memberID: String) -> CGPoint? {
        guard let rel = model.collapsedCircleCenter(for: memberID) else { return nil }
        switch edge {
        case .top:
            return CGPoint(
                x: barOrigin.x + rel.x,
                y: barOrigin.y + model.barSize.height + PillMetrics.bubbleGap
            )
        case .left:
            return CGPoint(
                x: barOrigin.x + model.barSize.width + PillMetrics.sidePopupGap,
                y: barOrigin.y + rel.y
            )
        case .right:
            return CGPoint(
                x: barOrigin.x - PillMetrics.sidePopupGap,
                y: barOrigin.y + rel.y
            )
        }
    }

    private func easeInOut(_ value: CGFloat) -> CGFloat {
        let t = max(0.0, min(1.0, value))
        return t * t * (3.0 - 2.0 * t)
    }

    private func easeOut(_ value: CGFloat) -> CGFloat {
        let t = max(0.0, min(1.0, value))
        return 1.0 - (1.0 - t) * (1.0 - t)
    }

    var body: some View {
        if model.flightStageActive {
            TimelineView(.animation) { timeline in
                stageContent(time: timeline.date.timeIntervalSinceReferenceDate)
            }
            .frame(width: visualSize.width, height: visualSize.height, alignment: .topLeading)
            .allowsHitTesting(false)
        } else {
            EmptyView()
        }
    }

    private func stageContent(time: TimeInterval) -> some View {
        ZStack(alignment: .topLeading) {
            ForEach(model.origamiFlights) { flight in
                let elapsed = time - flight.startedAt
                if elapsed >= 0 && elapsed <= flight.duration,
                   let start = lanePoint(for: flight.fromMemberID) {
                    let end = lanePoint(for: flight.toMemberID) ?? start
                    let route = OrigamiFlightRoute(
                        from: start,
                        to: end,
                        bounds: CGRect(origin: .zero, size: visualSize),
                        edge: edge
                    )
                    if flight.kind == .fail {
                        failureFlightView(
                            flight: flight,
                            route: route,
                            elapsed: elapsed
                        )
                    } else {
                        narrativeFlightView(
                            flight: flight,
                            route: route,
                            elapsed: elapsed
                        )
                    }
                }
            }
        }
        .frame(width: visualSize.width, height: visualSize.height, alignment: .topLeading)
    }

    private func phaseState(
        route: OrigamiFlightRoute,
        elapsed: TimeInterval
    ) -> OrigamiPhaseState {
        let packEnd = OrigamiFlightTiming.packEnd
        let foldEnd = OrigamiFlightTiming.foldEnd
        let flyEnd = OrigamiFlightTiming.flyEnd
        let unfoldEnd = OrigamiFlightTiming.unfoldEnd
        if elapsed < packEnd {
            let progress = easeOut(CGFloat(elapsed / OrigamiFlightTiming.pack))
            return OrigamiPhaseState(
                position: route.start,
                foldProgress: 0,
                flapOpen: true,
                letterProgress: progress,
                showLetter: true,
                rotation: 0,
                opacity: 1,
                scale: 0.72 + 0.28 * progress,
                trailProgress: nil
            )
        }
        if elapsed < foldEnd {
            let local = elapsed - packEnd
            let progress = easeInOut(CGFloat(local / OrigamiFlightTiming.fold))
            return OrigamiPhaseState(
                position: route.start,
                foldProgress: progress,
                flapOpen: false,
                letterProgress: 1,
                showLetter: false,
                rotation: 0,
                opacity: 1,
                scale: 1,
                trailProgress: nil
            )
        }
        if elapsed < flyEnd {
            let local = elapsed - foldEnd
            let progress = max(0.0, min(1.0, local / OrigamiFlightTiming.fly))
            return OrigamiPhaseState(
                position: route.position(at: progress),
                foldProgress: 1,
                flapOpen: false,
                letterProgress: 0,
                showLetter: false,
                rotation: route.unwrappedAngle(at: progress),
                opacity: 1,
                scale: 1,
                trailProgress: progress
            )
        }
        if elapsed < unfoldEnd {
            let local = elapsed - flyEnd
            let progress = easeInOut(CGFloat(local / OrigamiFlightTiming.unfold))
            let endAngle = route.unwrappedAngle(at: 1)
            return OrigamiPhaseState(
                position: route.end,
                foldProgress: 1.0 - progress,
                flapOpen: progress > 0.58,
                letterProgress: 0,
                showLetter: false,
                rotation: endAngle * (1.0 - progress),
                opacity: 1,
                scale: 1,
                trailProgress: nil
            )
        }
        let local = max(0.0, elapsed - unfoldEnd)
        let progress = easeInOut(CGFloat(min(1.0, local / OrigamiFlightTiming.deliver)))
        let fade = local > OrigamiFlightTiming.deliver * 0.72
            ? max(0.0, 1.0 - local / OrigamiFlightTiming.deliver)
            : 1.0
        return OrigamiPhaseState(
            position: route.end,
            foldProgress: 0,
            flapOpen: true,
            letterProgress: 1.0 - progress,
            showLetter: progress < 0.82,
            rotation: 0,
            opacity: fade,
            scale: 1,
            trailProgress: nil
        )
    }

    @ViewBuilder
    private func narrativeFlightView(
        flight: OrigamiFlightAnimation,
        route: OrigamiFlightRoute,
        elapsed: TimeInterval
    ) -> some View {
        let state = phaseState(route: route, elapsed: elapsed)
        let isHeartbeat = flight.kind == .heartbeat
        let planeSize: CGFloat = isHeartbeat ? 16 : 18
        ZStack(alignment: .topLeading) {
            if let progress = state.trailProgress, progress > 0 {
                let trail = route.trailPath(upTo: progress)
                trail
                    .stroke(
                        Color(white: 0.52).opacity(0.62),
                        style: StrokeStyle(
                            lineWidth: 0.8,
                            lineCap: .round,
                            dash: [2.0, 4.0]
                        )
                    )
                    .opacity(isHeartbeat ? 0.55 : 0.9)
            }
            OrigamiPlaneView(
                foldProgress: state.foldProgress,
                role: flight.role,
                flapOpen: state.flapOpen,
                letterProgress: state.letterProgress,
                showLetter: state.showLetter,
                size: planeSize
            )
            .rotationEffect(.radians(state.rotation))
            .scaleEffect(state.scale)
            .opacity(state.opacity * (isHeartbeat ? 0.72 : 1.0))
            .position(state.position)
        }
        .frame(width: visualSize.width, height: visualSize.height, alignment: .topLeading)
    }

    @ViewBuilder
    private func failureFlightView(
        flight: OrigamiFlightAnimation,
        route: OrigamiFlightRoute,
        elapsed: TimeInterval
    ) -> some View {
        let fall = OrigamiFlightTiming.fall
        let travel = easeOut(CGFloat(min(1.0, elapsed / 0.26)))
        let midProgress = 0.48 * Double(travel)
        let basePoint = route.position(at: midProgress)
        let fallProgress = max(0.0, (elapsed - 0.16) / max(0.01, fall - 0.16))
        let position = CGPoint(
            x: basePoint.x,
            y: basePoint.y + CGFloat(fallProgress) * 18.0
        )
        let rotation = route.unwrappedAngle(at: midProgress)
            + CGFloat(fallProgress) * CGFloat.pi * 2.4
        let opacity = Double(max(0.0, 1.0 - fallProgress * 1.08))
        OrigamiPlaneView(
            foldProgress: 1,
            role: .failed,
            flapOpen: false,
            letterProgress: 0,
            showLetter: false,
            size: 17
        )
        .rotationEffect(.radians(rotation))
        .opacity(opacity)
        .position(position)
        .frame(width: visualSize.width, height: visualSize.height, alignment: .topLeading)
        .id(flight.id)
    }
}

// MARK: - Shared minimal controls

struct MinimalTextLink: View {
    let title: String
    var fontSize: CGFloat = 10.5
    var normalColor: Color = PillTheme.textSecondary
    var hoverColor: Color = PillTheme.textPrimary
    let action: () -> Void
    @State private var hovering = false

    var body: some View {
        Button(action: action) {
            Text(title)
                .font(.system(size: fontSize, weight: .medium))
                .foregroundStyle(hovering ? hoverColor : normalColor)
                .lineLimit(1)
                .padding(.horizontal, 6)
                .padding(.vertical, 5)
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .onHover { hovering = $0 }
    }
}

struct MinimalCloseButton: View {
    let action: () -> Void
    @State private var hovering = false

    var body: some View {
        Button(action: action) {
            Text("×")
                .font(.system(size: 14, weight: .regular))
                .foregroundStyle(hovering ? PillTheme.textPrimary : PillTheme.textTertiary)
                .frame(width: 24, height: 24)
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .onHover { hovering = $0 }
    }
}

// MARK: - Top / side circle strip (shared header)

struct CircleStripBar: View {
    @ObservedObject var model: PillModel
    let highlightCowork: Bool
    let showCollapse: Bool
    let onCollapse: (() -> Void)?
    let horizontalPadding: CGFloat

    init(
        model: PillModel,
        highlightCowork: Bool = false,
        showCollapse: Bool = false,
        onCollapse: (() -> Void)? = nil,
        horizontalPadding: CGFloat = PillMetrics.stripHorizontalPadding
    ) {
        self.model = model
        self.highlightCowork = highlightCowork
        self.showCollapse = showCollapse
        self.onCollapse = onCollapse
        self.horizontalPadding = horizontalPadding
    }

    var body: some View {
        if !model.activeRuns.isEmpty || model.hasCooldownMembers {
            TimelineView(.periodic(from: Date(), by: 1.0)) { context in
                stripContent(now: context.date)
            }
        } else {
            stripContent(now: Date())
        }
    }

    @ViewBuilder
    private func stripContent(now: Date) -> some View {
        if model.dockEdge == .top {
            topContent(now: now)
        } else {
            sideContent(now: now)
        }
    }

    private func topContent(now: Date) -> some View {
        let members = model.cliMembers
        let activeRuns = model.activeRuns
        return HStack(spacing: 0) {
            if !members.isEmpty {
                HStack(spacing: PillMetrics.circleSpacing) {
                    ForEach(Array(members.enumerated()), id: \.offset) { _, member in
                        MemberCircleButton(model: model, member: member, now: now)
                    }
                }
            }
            if !activeRuns.isEmpty {
                Spacer().frame(width: PillMetrics.stripSpacing)
                timerView(runs: activeRuns, now: now, vertical: false)
            }
            if showCollapse {
                Spacer(minLength: 0)
                collapseButton
            }
        }
        .padding(.horizontal, horizontalPadding)
        .frame(height: PillMetrics.collapsedHeight)
    }

    private func sideContent(now: Date) -> some View {
        let members = model.cliMembers
        let activeRuns = model.activeRuns
        return VStack(spacing: 0) {
            if !members.isEmpty {
                VStack(spacing: PillMetrics.verticalCircleSpacing) {
                    ForEach(Array(members.enumerated()), id: \.offset) { _, member in
                        MemberCircleButton(model: model, member: member, now: now)
                    }
                }
            }
            if !activeRuns.isEmpty {
                Spacer().frame(height: PillMetrics.verticalCircleSpacing)
                timerView(runs: activeRuns, now: now, vertical: true)
            }
            if showCollapse {
                Spacer(minLength: 0)
                collapseButton
            }
        }
        .padding(.vertical, PillMetrics.verticalStripPadding)
        .frame(width: PillMetrics.collapsedHeight)
    }

    private func timerView(runs: [PillRun], now: Date, vertical: Bool) -> some View {
        let elapsed = runs.first.map { runElapsedText($0, now: now) } ?? "00:00"
        if vertical {
            return AnyView(
                Text(elapsed)
                    .font(.system(size: 8.5, weight: .medium).monospacedDigit())
                    .foregroundStyle(PillTheme.textSecondary)
                    .lineLimit(1)
                    .minimumScaleFactor(0.78)
                    .frame(width: PillMetrics.collapsedHeight, height: PillMetrics.timerVerticalHeight)
            )
        }
        let text = runs.count > 1 ? "\(elapsed) ·\(runs.count)" : elapsed
        return AnyView(
            Text(text)
                .font(.system(size: 9.5, weight: .medium).monospacedDigit())
                .foregroundStyle(PillTheme.textSecondary)
                .lineLimit(1)
                .minimumScaleFactor(0.78)
                .frame(
                    width: PillMetrics.timerSegmentWidth(activeCount: runs.count),
                    alignment: .trailing
                )
        )
    }

    private var collapseButton: some View {
        Button(action: {
            if let onCollapse {
                onCollapse()
            } else {
                model.collapse()
            }
        }) {
            Image(systemName: "chevron.up")
                .font(.system(size: 8, weight: .semibold))
                .foregroundStyle(PillTheme.textTertiary)
                .frame(width: PillMetrics.collapseButtonWidth, height: 18)
        }
        .buttonStyle(.plain)
    }
}

// MARK: - Collapsed view

struct CollapsedPillView: View {
    @ObservedObject var model: PillModel

    var body: some View {
        let bar = model.barSize
        CircleStripBar(
            model: model,
            highlightCowork: false,
            showCollapse: false,
            onCollapse: nil,
            horizontalPadding: PillMetrics.stripHorizontalPadding
        )
        .frame(width: bar.width, height: bar.height)
        .background(capsuleBackground)
        .clipShape(Capsule(style: .continuous))
        .overlay(capsuleOutline)
        .contentShape(Capsule(style: .continuous))
        .accessibilityLabel(model.activeRuns.isEmpty ? "Co-Work · 待命" : "Co-Work")
    }

    private var capsuleBackground: some View {
        Capsule(style: .continuous)
            .fill(PillTheme.surfaceFill)
    }

    @ViewBuilder
    private var capsuleOutline: some View {
        if model.isDraggingDock {
            Capsule(style: .continuous)
                .strokeBorder(
                    Color.white.opacity(0.88),
                    style: StrokeStyle(lineWidth: 1.25, dash: [4, 3])
                )
        } else {
            Capsule(style: .continuous)
                .strokeBorder(PillTheme.hairline, lineWidth: 1)
        }
    }
}

// MARK: - Smart speech bubble & hover peek

struct SpeechBubbleShape: InsettableShape {
    let tipX: CGFloat
    let cornerRadius: CGFloat
    let tipWidth: CGFloat
    let tipHeight: CGFloat
    var insetAmount: CGFloat = 0

    init(
        tipX: CGFloat,
        cornerRadius: CGFloat = PillMetrics.bubbleCornerRadius,
        tipWidth: CGFloat = PillMetrics.bubblePointerWidth,
        tipHeight: CGFloat = PillMetrics.bubblePointerHeight
    ) {
        self.tipX = tipX
        self.cornerRadius = cornerRadius
        self.tipWidth = tipWidth
        self.tipHeight = tipHeight
    }

    func inset(by amount: CGFloat) -> SpeechBubbleShape {
        var copy = self
        copy.insetAmount += amount
        return copy
    }

    func path(in rect: CGRect) -> Path {
        let inset = max(0, insetAmount)
        let body = rect.insetBy(dx: inset, dy: inset)
        let radius = max(0, min(cornerRadius - inset, min(body.width / 2, body.height / 2)))
        return Path(
            roundedRect: body,
            cornerRadius: radius,
            style: .continuous
        )
    }
}

struct SpeechBubbleView: View {
    @ObservedObject var model: PillModel
    let bubble: SpeechBubbleMessage
    let width: CGFloat

    private var dotColor: Color {
        if bubble.isGreen { return PillTheme.green }
        if let member = model.member(forID: bubble.memberID) {
            let quota = model.effectiveQuota(for: member)
            let state = quotaStateValue(state: quota.state, member: member)
            let ratio = quota.remainingRatio ?? (state == "available" ? 1.0 : 0.0)
            if model.isMemberActive(member) {
                return model.isMemberReviewerActive(member) ? PillTheme.accent : PillTheme.green
            }
            return quotaRingColor(state: state, remainingRatio: ratio)
        }
        return PillTheme.accent
    }

    var body: some View {
        let now = Date()
        let parts = model.speechBubbleDisplayParts(for: bubble, now: now)
        let shape = SpeechBubbleShape(tipX: width / 2)
        Button(action: {
            model.openMemberFromBubble(bubble.memberID)
        }) {
            ZStack {
                shape.fill(PillTheme.surfaceFill)
                HStack(spacing: 6) {
                    Circle()
                        .fill(dotColor)
                        .frame(width: 5.5, height: 5.5)
                        .shadow(color: dotColor == PillTheme.idle ? .clear : dotColor.opacity(0.8), radius: 2.5)
                    if let speaker = parts.speaker {
                        Text(speaker)
                            .font(.system(size: 10.5, weight: .semibold))
                            .foregroundStyle(PillTheme.textPrimary)
                            .lineLimit(1)
                            .fixedSize(horizontal: true, vertical: false)
                        Text("·")
                            .font(.system(size: 10.5, weight: .regular))
                            .foregroundStyle(PillTheme.textTertiary)
                    }
                    Text(parts.text)
                        .font(.system(size: 10.5, weight: .medium))
                        .foregroundStyle(
                            bubble.isGreen ? PillTheme.green : PillTheme.textSecondary
                        )
                        .lineLimit(1)
                        .fixedSize(horizontal: true, vertical: false)
                    if let timer = parts.timer {
                        Text(timer)
                            .font(.system(size: 10.0, weight: .semibold).monospacedDigit())
                            .foregroundStyle(dotColor)
                            .lineLimit(1)
                            .fixedSize(horizontal: true, vertical: false)
                    }
                    Spacer(minLength: 0)
                }
                .padding(.horizontal, 12)
                .frame(width: width, height: PillMetrics.bubbleHeight)
                shape
                    .stroke(PillTheme.hairline, lineWidth: 1)
            }
            .frame(width: width, height: PillMetrics.bubbleHeight)
            .contentShape(RoundedRectangle(
                cornerRadius: PillMetrics.bubbleCornerRadius,
                style: .continuous
            ))
        }
        .buttonStyle(.plain)
        .onHover { inside in
            model.setBubbleHovered(inside)
        }
    }
}

struct AgentPeekView: View {
    @ObservedObject var model: PillModel
    let bubble: SpeechBubbleMessage
    let width: CGFloat

    private struct PeekSegment {
        let label: String
        let value: String
        let color: Color
    }

    private var member: PillMember? {
        model.member(forID: bubble.memberID)
    }

    private var dotColor: Color {
        guard let member else { return PillTheme.accent }
        let quota = model.effectiveQuota(for: member)
        let state = quotaStateValue(state: quota.state, member: member)
        let ratio = quota.remainingRatio ?? (state == "available" ? 1.0 : 0.0)
        if state == "paused" || state == "cooldown" || state == "exhausted" || ratio <= 0.001 {
            return PillTheme.idle
        }
        if model.isMemberActive(member) {
            return model.isMemberReviewerActive(member) ? PillTheme.accent : PillTheme.green
        }
        return quotaRingColor(state: state, remainingRatio: ratio)
    }

    private func shortActivityLabel(for run: PillRun) -> String {
        if run.role == "reviewer" { return "审稿" }
        let raw = (run.lastEvent ?? "").lowercased()
        if raw.contains("unittest") || raw.contains("pytest")
            || raw.contains("check") || raw.contains("test") {
            return "测试"
        }
        if raw.contains("write") || raw.contains("edit") || raw.contains("updated") {
            return "写码"
        }
        if raw.contains("step_start") { return "思考" }
        return "推进"
    }

    private func segments(for member: PillMember?, now: Date) -> [PeekSegment] {
        guard let member else {
            return [PeekSegment(label: "", value: bubble.text, color: PillTheme.textPrimary)]
        }
        let quota = model.effectiveQuota(for: member)
        let state = quotaStateValue(state: quota.state, member: member)
        if state == "paused" || member.paused == true {
            return [PeekSegment(label: "", value: "已停用", color: PillTheme.idleText)]
        }
        if state == "cooldown" {
            let resetRaw = quota.cooldownResetAt ?? member.cooldown?.resetAt
            return [
                PeekSegment(label: "冷却中", value: "", color: PillTheme.textTertiary),
                PeekSegment(
                    label: "",
                    value: "剩余 \(cooldownShortRemaining(resetRaw, now: now))",
                    color: PillTheme.textSecondary
                ),
            ]
        }
        let memberID = member.id.map(PillModel.canonicalMemberID) ?? bubble.memberID
        let active = model.activeRunsForMember(memberID)
        let calls = Int((member.today?.calls ?? 0).rounded())
        let cacheText = peekPercentText(member.today?.cacheHitRatio)
        let remainingRatio = quota.remainingRatio ?? (state == "available" ? 1.0 : 0.0)
        let ringColor = quotaRingColor(state: state, remainingRatio: remainingRatio)
        if let run = active.first {
            let activeTint = run.role == "reviewer" ? PillTheme.accent : PillTheme.green
            var result: [PeekSegment] = [
                PeekSegment(
                    label: shortActivityLabel(for: run),
                    value: "",
                    color: activeTint
                ),
            ]
            if let modelTag = runModelEffortCompactTag(run) {
                result.append(PeekSegment(label: "", value: modelTag, color: PillTheme.textSecondary))
            }
            result.append(PeekSegment(label: "", value: runElapsedText(run, now: now), color: activeTint))
            result.append(PeekSegment(label: "缓存", value: cacheText, color: PillTheme.textSecondary))
            return result
        }
        if let bal = quota.balanceAmount, bal.isFinite {
            let balText = formatBalanceAmount(bal, currency: quota.balanceCurrency)
            return [
                PeekSegment(label: "", value: balText, color: ringColor),
                PeekSegment(label: "", value: "\(calls)次", color: PillTheme.textSecondary),
                PeekSegment(label: "缓存", value: cacheText, color: PillTheme.textTertiary),
            ]
        }
        if remainingRatio < 0.999 && remainingRatio > 0.001 {
            let pct = max(1, min(99, Int((remainingRatio * 100).rounded())))
            var result: [PeekSegment] = [
                PeekSegment(label: "", value: "余 \(pct)%", color: ringColor),
                PeekSegment(label: "", value: "\(calls)次", color: PillTheme.textSecondary),
            ]
            if calls > 0 {
                result.append(PeekSegment(label: "缓存", value: cacheText, color: PillTheme.textTertiary))
            }
            return result
        }
        let statusText: String
        switch state {
        case "warn": statusText = "预警"
        case "low": statusText = "告急"
        case "exhausted": statusText = "已用尽"
        default: statusText = "正常"
        }
        return [
            PeekSegment(label: "", value: "\(calls)次", color: PillTheme.textPrimary),
            PeekSegment(label: "缓存", value: cacheText, color: PillTheme.textSecondary),
            PeekSegment(label: "", value: statusText, color: ringColor),
        ]
    }

    private var memberName: String {
        member?.name ?? member?.id ?? bubble.memberID
    }

    var body: some View {
        let now = Date()
        let shape = SpeechBubbleShape(tipX: width / 2)
        let items = segments(for: member, now: now)
        Button(action: {
            model.openMemberFromBubble(bubble.memberID)
        }) {
            ZStack {
                shape.fill(PillTheme.surfaceFill)
                HStack(spacing: 6) {
                    Circle()
                        .fill(dotColor)
                        .frame(width: 5.5, height: 5.5)
                        .shadow(color: dotColor == PillTheme.idle ? .clear : dotColor.opacity(0.8), radius: 2.5)
                    Text(memberName)
                        .font(.system(size: 10.5, weight: .semibold))
                        .foregroundStyle(PillTheme.textPrimary)
                        .lineLimit(1)
                        .fixedSize(horizontal: true, vertical: false)
                    ForEach(Array(items.enumerated()), id: \.offset) { _, item in
                        if !item.label.isEmpty {
                            Text(item.label)
                                .font(.system(size: 9.5, weight: .regular))
                                .foregroundStyle(PillTheme.textTertiary)
                                .lineLimit(1)
                                .fixedSize(horizontal: true, vertical: false)
                        }
                        if !item.value.isEmpty {
                            Text(item.value)
                                .font(.system(size: 10.5, weight: .semibold).monospacedDigit())
                                .foregroundStyle(item.color)
                                .lineLimit(1)
                                .fixedSize(horizontal: true, vertical: false)
                        }
                    }
                    Spacer(minLength: 0)
                }
                .padding(.horizontal, 12)
                .frame(width: width, height: PillMetrics.bubbleHeight)
                shape
                    .stroke(PillTheme.hairline, lineWidth: 1)
            }
            .frame(width: width, height: PillMetrics.bubbleHeight)
            .contentShape(RoundedRectangle(
                cornerRadius: PillMetrics.bubbleCornerRadius,
                style: .continuous
            ))
        }
        .buttonStyle(.plain)
        .onHover { inside in
            model.setBubbleHovered(inside)
        }
    }
}

// MARK: - 24h token bar chart

private final class ChartHoverTrackingView: NSView {
    var bucketCount: Int = 24
    var onHoverChange: ((Int?) -> Void)?
    private var trackingAreaRef: NSTrackingArea?
    private var lastBucket: Int?

    override func updateTrackingAreas() {
        super.updateTrackingAreas()
        if let existing = trackingAreaRef {
            removeTrackingArea(existing)
        }
        let area = NSTrackingArea(
            rect: .zero,
            options: [.mouseEnteredAndExited, .mouseMoved, .activeAlways, .inVisibleRect],
            owner: self,
            userInfo: nil
        )
        addTrackingArea(area)
        trackingAreaRef = area
    }

    private func updateBucket(for event: NSEvent) {
        let count = bucketCount
        guard count > 0, bounds.width > 0 else {
            emit(nil)
            return
        }
        let local = convert(event.locationInWindow, from: nil)
        guard bounds.contains(local) else {
            emit(nil)
            return
        }
        let ratio = max(0.0, min(0.999999, local.x / bounds.width))
        emit(Int(floor(ratio * CGFloat(count))))
    }

    private func emit(_ index: Int?) {
        guard index != lastBucket else { return }
        lastBucket = index
        onHoverChange?(index)
    }

    override func mouseEntered(with event: NSEvent) {
        updateBucket(for: event)
    }

    override func mouseMoved(with event: NSEvent) {
        updateBucket(for: event)
    }

    override func mouseExited(with event: NSEvent) {
        emit(nil)
    }
}

private struct ChartHoverOverlay: NSViewRepresentable {
    let bucketCount: Int
    let onHoverChange: (Int?) -> Void

    func makeNSView(context: Context) -> ChartHoverTrackingView {
        let view = ChartHoverTrackingView(frame: .zero)
        view.bucketCount = bucketCount
        view.onHoverChange = onHoverChange
        return view
    }

    func updateNSView(_ nsView: ChartHoverTrackingView, context: Context) {
        nsView.bucketCount = bucketCount
        nsView.onHoverChange = onHoverChange
    }
}

struct TokenBarChartView: View {
    @ObservedObject var model: PillModel
    let memberID: String?
    var height: CGFloat = PillMetrics.memberTokenChartHeight
    var barsHeight: CGFloat = PillMetrics.tokenBarsHeight
    @State private var hoveredIndex: Int?

    private static let zeroBarHeight: CGFloat = 1.5

    private func normalizedLabel(_ bucket: PillTimelineBucket, index: Int) -> String {
        if let label = bucket.label, !label.isEmpty {
            return label
        }
        if let hour = bucket.hour, let marker = hour.firstIndex(of: "T") {
            let suffix = hour[hour.index(after: marker)...]
            if suffix.count >= 5 {
                return String(suffix.prefix(5))
            }
        }
        return String(format: "%02d:00", index)
    }

    var body: some View {
        let buckets = model.tokenBuckets(forMember: memberID)
        let totals = model.tokenTotals(forMember: memberID)
        let maxTokens = max(1.0, buckets.map { max(0.0, $0.tokens ?? 0.0) }.max() ?? 1.0)
        let titleHeight = max(14.0, height - 4.0 - barsHeight)
        let readout: String = {
            if let index = hoveredIndex, buckets.indices.contains(index) {
                let bucket = buckets[index]
                let label = normalizedLabel(bucket, index: index)
                let tokens = max(0.0, bucket.tokens ?? 0.0)
                let calls = Int((bucket.calls ?? 0).rounded())
                return "\(label) · \(formatTokenReading(tokens)) · \(calls)次"
            }
            return "24h · \(formatTokenReading(totals.tokens)) tok"
        }()
        VStack(spacing: 6) {
            HStack(spacing: 4) {
                Text("Tokens")
                    .font(.system(size: 12.5, weight: .semibold))
                    .foregroundStyle(PillTheme.textPrimary)
                Spacer(minLength: 0)
                Text(readout)
                    .font(.system(size: 11.5, weight: .regular).monospacedDigit())
                    .foregroundStyle(PillTheme.textSecondary)
                    .lineLimit(1)
                    .minimumScaleFactor(0.68)
            }
            .frame(height: max(18, titleHeight - 10))
            ZStack(alignment: .bottom) {
                HStack(alignment: .bottom, spacing: 2) {
                    ForEach(Array(buckets.enumerated()), id: \.offset) { index, bucket in
                        let tokens = max(0.0, bucket.tokens ?? 0.0)
                        let cached = min(tokens, max(0.0, bucket.cached ?? 0.0))
                        let isHovered = hoveredIndex == index
                        ZStack(alignment: .bottom) {
                            if tokens <= 0 {
                                Capsule(style: .continuous)
                                    .fill(Color.white.opacity(isHovered ? 0.24 : 0.10))
                                    .frame(height: TokenBarChartView.zeroBarHeight)
                            } else {
                                let barHeight = max(
                                    3.0,
                                    barsHeight * CGFloat(tokens / maxTokens)
                                )
                                let cachedHeight = barHeight * CGFloat(cached / tokens)
                                let otherHeight = max(0.0, barHeight - cachedHeight)
                                VStack(spacing: 0) {
                                    Rectangle()
                                        .fill(PillTheme.accent)
                                        .frame(height: otherHeight)
                                    Rectangle()
                                        .fill(PillTheme.accentSoft)
                                        .frame(height: cachedHeight)
                                }
                                .frame(height: barHeight)
                                .clipShape(
                                    RoundedRectangle(cornerRadius: 2, style: .continuous)
                                )
                                .opacity(hoveredIndex == nil || isHovered ? 1.0 : 0.68)
                            }
                        }
                        .frame(maxWidth: .infinity, maxHeight: barsHeight, alignment: .bottom)
                        .background(
                            RoundedRectangle(cornerRadius: 2, style: .continuous)
                                .fill(isHovered ? Color.white.opacity(0.08) : Color.clear)
                        )
                    }
                }
                .frame(height: barsHeight)
                Rectangle()
                    .fill(PillTheme.divider)
                    .frame(height: 0.5)
                ChartHoverOverlay(bucketCount: buckets.count) { next in
                    if hoveredIndex != next {
                        hoveredIndex = next
                    }
                }
                .frame(maxWidth: .infinity, maxHeight: barsHeight)
            }
            .frame(height: barsHeight)
            .transaction { $0.animation = nil }
        }
        .padding(.top, 10)
        .frame(height: height, alignment: .top)
        .padding(.horizontal, PillMetrics.panelHorizontalPadding)
    }
}

// MARK: - Expanded all panel (Agent HUD 3-block minimalist card)

struct MinimalIconButton: View {
    let systemName: String
    let helpText: String
    let action: () -> Void
    @State private var hovering = false

    var body: some View {
        Button(action: action) {
            Image(systemName: systemName)
                .font(.system(size: 12, weight: .regular))
                .foregroundStyle(hovering ? PillTheme.textPrimary : PillTheme.textTertiary)
                .frame(width: 24, height: 24)
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .onHover { hovering = $0 }
        .help(helpText)
    }
}

struct ExpandedPillView: View {
    @ObservedObject var model: PillModel

    var body: some View {
        Group {
            if !model.activeRuns.isEmpty || model.hasCooldownMembers {
                TimelineView(.periodic(from: Date(), by: 1.0)) { context in
                    content(now: context.date)
                }
            } else {
                content(now: Date())
            }
        }
        .frame(width: model.allPanelWidth, height: model.expandedVisualHeight, alignment: .top)
        .background(panelBackground)
        .clipShape(RoundedRectangle(cornerRadius: PillMetrics.expandedCornerRadius, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: PillMetrics.expandedCornerRadius, style: .continuous)
                .strokeBorder(PillTheme.hairline, lineWidth: 1)
        )
        .overlay(alignment: .bottom) { toastOverlay }
    }

    private var panelBackground: some View {
        RoundedRectangle(cornerRadius: PillMetrics.expandedCornerRadius, style: .continuous)
            .fill(PillTheme.surfaceFill)
    }

    private var sectionDivider: some View {
        Rectangle()
            .fill(PillTheme.divider)
            .frame(height: 0.5)
            .frame(height: 1)
    }

    private func content(now: Date) -> some View {
        let recentRuns = model.displayTeamRuns(limit: 3)
        let unclampedHeight = PillMetrics.allExpandedUnclampedHeight(
            memberCount: model.cliMembers.count,
            activeRunCount: recentRuns.count
        )
        let needsScroll = unclampedHeight > PillMetrics.maxExpandedHeight
        return VStack(spacing: 0) {
            header(now: now)
                .frame(height: PillMetrics.headerHeight)
            sectionDivider
            if needsScroll {
                ScrollView(.vertical, showsIndicators: false) {
                    middleContent(recentRuns: recentRuns, now: now)
                }
                .frame(maxHeight: .infinity, alignment: .top)
            } else {
                middleContent(recentRuns: recentRuns, now: now)
            }
            sectionDivider
            footer
                .frame(height: PillMetrics.footerHeight)
        }
    }

    private func middleContent(recentRuns: [PillRun], now: Date) -> some View {
        VStack(spacing: 0) {
            teamQuotaSection(now: now)
                .frame(height: PillMetrics.teamQuotaRowsHeight(memberCount: model.cliMembers.count))
            if !recentRuns.isEmpty {
                sectionDivider
                activeRunsSection(runs: recentRuns, now: now)
                    .frame(height: PillMetrics.runsListHeight(runCount: recentRuns.count))
            }
            sectionDivider
            TokenBarChartView(
                model: model,
                memberID: nil,
                height: PillMetrics.teamTokenChartHeight,
                barsHeight: PillMetrics.teamTokenBarsHeight
            )
            .frame(height: PillMetrics.teamTokenChartHeight)
        }
    }

    private func header(now: Date) -> some View {
        let activeCount = model.activeRuns.count
        return HStack(spacing: 7) {
            Text("团队总览")
                .font(.system(size: 13.5, weight: .semibold))
                .foregroundStyle(PillTheme.textPrimary)
            if activeCount > 0 {
                Text("· \(activeCount) 运行中")
                    .font(.system(size: 11, weight: .medium).monospacedDigit())
                    .foregroundStyle(PillTheme.green)
            } else {
                Text("· 全部待命")
                    .font(.system(size: 11))
                    .foregroundStyle(PillTheme.textTertiary)
            }
            Spacer(minLength: 0)
            MinimalCloseButton {
                model.collapse()
            }
        }
        .padding(.horizontal, PillMetrics.panelHorizontalPadding)
        .frame(height: PillMetrics.headerHeight)
    }

    private func teamQuotaSection(now: Date) -> some View {
        let members = model.cliMembers
        return VStack(spacing: 0) {
            ForEach(Array(members.enumerated()), id: \.offset) { _, member in
                teamMemberRow(member: member, now: now)
            }
        }
        .padding(.vertical, 8)
    }

    private func teamMemberRow(member: PillMember, now: Date) -> some View {
        let id = member.id ?? ""
        let canonical = PillModel.canonicalMemberID(id)
        let quota = model.effectiveQuota(for: member)
        let state = quotaStateValue(state: quota.state, member: member)
        let remainingRatio = quota.remainingRatio ?? (state == "available" ? 1.0 : 0.0)
        let isDepleted = state == "paused" || state == "cooldown" || state == "exhausted" || remainingRatio <= 0.001
        let activeRun = model.activeRunsForMember(canonical).first
        let isActive = activeRun != nil || model.isMemberActive(member)
        let isReviewer = model.isMemberReviewerActive(member)
        let isPm = member.isPm == true || canonical == model.activePMIdentifier
        let callsText = formatCount(member.today?.calls)
        let activeTint = isReviewer ? PillTheme.accent : PillTheme.green
        let semanticColor = quotaRingColor(state: state, remainingRatio: remainingRatio)
        let dotColor = isActive ? activeTint : semanticColor
        let progress: Double = {
            if isDepleted { return 0.0 }
            return max(0, min(1, remainingRatio))
        }()
        let statusValue: String = {
            if state == "paused" { return "已停用" }
            if let activeRun {
                return runElapsedText(activeRun, now: now)
            }
            if state == "cooldown" {
                let resetRaw = quota.cooldownResetAt ?? member.cooldown?.resetAt
                return cooldownShortRemaining(resetRaw, now: now)
            }
            if state == "exhausted" || remainingRatio <= 0.001 { return "已用尽" }
            if isActive { return "执行中" }
            if let bal = quota.balanceAmount, bal.isFinite {
                return formatBalanceAmount(bal, currency: quota.balanceCurrency)
            }
            if remainingRatio < 0.999 {
                let pct = max(1, min(99, Int((remainingRatio * 100).rounded())))
                return "余 \(pct)%"
            }
            return "可用"
        }()
        let valueColor: Color = {
            if isDepleted { return PillTheme.textTertiary }
            if isActive { return activeTint }
            if semanticColor == PillTheme.red { return PillTheme.red }
            if semanticColor == PillTheme.amber { return PillTheme.amber }
            return PillTheme.textSecondary
        }()
        return Button(action: {
            model.setExpandMode(.member(canonical))
        }) {
            HStack(spacing: 8) {
                Circle()
                    .fill(dotColor)
                    .frame(width: 6, height: 6)
                    .shadow(color: isDepleted ? .clear : dotColor.opacity(0.85), radius: 3)
                ModelLogoView(
                    memberID: member.id,
                    fallbackBadge: PillModel.badge(for: member),
                    size: 14,
                    isPaused: isDepleted
                )
                HStack(spacing: 4) {
                    Text(member.name ?? id)
                        .font(.system(size: 12, weight: .medium))
                        .foregroundStyle(isDepleted ? PillTheme.textTertiary : PillTheme.textPrimary)
                        .lineLimit(1)
                    if isPm {
                        Text("PM")
                            .font(.system(size: 8.5, weight: .semibold))
                            .foregroundStyle(PillTheme.crownGold.opacity(0.9))
                    }
                }
                .frame(width: 92, alignment: .leading)
                GeometryReader { geometry in
                    ZStack(alignment: .leading) {
                        Capsule().fill(PillTheme.track)
                        Capsule()
                            .fill(dotColor.opacity(state == "available" && !isActive ? 0.55 : 1.0))
                            .frame(width: max(0, geometry.size.width * CGFloat(progress)))
                    }
                }
                .frame(height: 4)
                Text(statusValue)
                    .font(.system(size: 11.5, weight: .semibold).monospacedDigit())
                    .foregroundStyle(valueColor)
                    .frame(width: 56, alignment: .trailing)
                    .lineLimit(1)
                    .minimumScaleFactor(0.85)
                Text("\(callsText)次")
                    .font(.system(size: 11).monospacedDigit())
                    .foregroundStyle(PillTheme.textTertiary)
                    .frame(width: 42, alignment: .trailing)
                    .lineLimit(1)
                    .minimumScaleFactor(0.85)
            }
            .padding(.horizontal, PillMetrics.panelHorizontalPadding)
            .frame(height: PillMetrics.teamRowHeight)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
    }

    private func activeRunsSection(runs: [PillRun], now: Date) -> some View {
        let activeCount = runs.filter(\.isActive).count
        return VStack(spacing: 0) {
            HStack(spacing: 6) {
                Text("任务动态")
                    .font(.system(size: 11.5, weight: .semibold))
                    .foregroundStyle(PillTheme.textPrimary)
                Spacer(minLength: 0)
                Text(activeCount > 0 ? "\(activeCount) 进行中" : "最近 \(runs.count) 条")
                    .font(.system(size: 10.5, weight: .medium).monospacedDigit())
                    .foregroundStyle(activeCount > 0 ? PillTheme.green : PillTheme.textTertiary)
            }
            .padding(.horizontal, PillMetrics.panelHorizontalPadding)
            .frame(height: 22)
            .padding(.top, 8)
            .padding(.bottom, 2)
            ForEach(runs, id: \.runID) { run in
                RunCardView(model: model, run: run, now: now, showMemberName: true)
                    .frame(height: PillMetrics.sessionRowHeight)
            }
        }
        .padding(.bottom, 6)
    }

    private var footer: some View {
        HStack(spacing: 8) {
            MinimalIconButton(systemName: "chart.bar.xaxis", helpText: "打开完整 Web 看板") {
                model.openDashboard()
            }
            Spacer(minLength: 0)
            MinimalIconButton(systemName: "power", helpText: "退出") {
                model.quit()
            }
        }
        .padding(.horizontal, PillMetrics.panelHorizontalPadding - 4)
        .frame(height: PillMetrics.footerHeight)
    }

    @ViewBuilder
    private var toastOverlay: some View {
        PillToastOverlay(model: model)
    }
}

// MARK: - Member detail view (Agent HUD 3-block minimalist card)

struct MemberDetailView: View {
    @ObservedObject var model: PillModel
    let memberID: String

    var body: some View {
        Group {
            if !model.activeRuns.isEmpty || model.hasCooldownMembers {
                TimelineView(.periodic(from: Date(), by: 1.0)) { context in
                    content(now: context.date)
                }
            } else {
                content(now: Date())
            }
        }
        .frame(
            width: model.memberPanelWidth,
            height: model.memberDetailHeight(for: memberID),
            alignment: .top
        )
        .background(panelBackground)
        .clipShape(RoundedRectangle(cornerRadius: PillMetrics.expandedCornerRadius, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: PillMetrics.expandedCornerRadius, style: .continuous)
                .strokeBorder(PillTheme.hairline, lineWidth: 1)
        )
        .overlay(alignment: .bottom) {
            PillToastOverlay(model: model)
        }
    }

    private var panelBackground: some View {
        RoundedRectangle(cornerRadius: PillMetrics.expandedCornerRadius, style: .continuous)
            .fill(PillTheme.surfaceFill)
    }

    private var sectionDivider: some View {
        Rectangle()
            .fill(PillTheme.divider)
            .frame(height: 0.5)
            .frame(height: 1)
    }

    private var placeholderMember: PillMember {
        PillMember(
            id: memberID,
            name: memberID,
            family: nil,
            paused: false,
            pausedReason: nil,
            cooldown: nil,
            isPm: memberID == model.activePMIdentifier,
            today: nil,
            quota: nil
        )
    }

    private func content(now: Date) -> some View {
        let member = model.member(forID: memberID) ?? placeholderMember
        let memberRuns = model.displayRunsForMember(memberID, limit: 2)
        let activeCount = memberRuns.filter(\.isActive).count
        let metricRows = model.memberMetricRowCount(for: memberID)
        return VStack(spacing: 0) {
            summaryHeader(member: member, now: now)
                .frame(height: PillMetrics.memberHeaderHeight)
            sectionDivider
            metricsBlock(member: member, metricRows: metricRows, now: now)
                .frame(height: PillMetrics.metricsHeight(rows: metricRows))
            if !memberRuns.isEmpty {
                sectionDivider
                VStack(spacing: 0) {
                    HStack(spacing: 6) {
                        Text("任务状态")
                            .font(.system(size: 11.5, weight: .semibold))
                            .foregroundStyle(PillTheme.textPrimary)
                        Spacer(minLength: 0)
                        Text(activeCount > 0 ? "\(activeCount) 进行中" : "最近 \(memberRuns.count) 条")
                            .font(.system(size: 10.5, weight: .medium).monospacedDigit())
                            .foregroundStyle(activeCount > 0 ? PillTheme.green : PillTheme.textTertiary)
                    }
                    .padding(.horizontal, PillMetrics.panelHorizontalPadding)
                    .frame(height: 22)
                    .padding(.top, 8)
                    .padding(.bottom, 2)
                    ForEach(memberRuns, id: \.runID) { run in
                        RunCardView(model: model, run: run, now: now, showMemberName: false)
                            .frame(height: PillMetrics.sessionRowHeight)
                    }
                }
                .padding(.bottom, 6)
                .frame(height: PillMetrics.memberRunsSectionHeight(runCount: memberRuns.count))
            }
            sectionDivider
            TokenBarChartView(
                model: model,
                memberID: memberID,
                height: PillMetrics.memberTokenChartHeight,
                barsHeight: PillMetrics.tokenBarsHeight
            )
            .frame(height: PillMetrics.memberTokenChartHeight)
            sectionDivider
            footer(memberID: memberID)
                .frame(height: PillMetrics.footerHeight)
        }
    }

    private func summaryHeader(member: PillMember, now: Date) -> some View {
        let quota = model.effectiveQuota(for: member)
        let state = quotaStateValue(state: quota.state, member: member)
        let isPm = member.isPm == true
            || member.id.map(PillModel.canonicalMemberID) == model.activePMIdentifier
        let activeRun = model.activeRunsForMember(memberID).first
        let isActive = activeRun != nil || model.isMemberActive(member)
        let isReviewer = model.isMemberReviewerActive(member)
        let name = member.name ?? member.id ?? "成员"
        return HStack(spacing: 9) {
            ModelLogoView(
                memberID: member.id,
                fallbackBadge: PillModel.badge(for: member),
                size: 18,
                isPaused: state == "paused" || member.paused == true
            )
            Text(name)
                .font(.system(size: 13.5, weight: .semibold))
                .foregroundStyle(PillTheme.textPrimary)
                .lineLimit(1)
            if isPm {
                Text("PM")
                    .font(.system(size: 9.5, weight: .semibold))
                    .foregroundStyle(PillTheme.crownGold)
            }
            if let activeRun {
                Text("· 执行中 \(runElapsedText(activeRun, now: now))")
                    .font(.system(size: 11, weight: .medium).monospacedDigit())
                    .foregroundStyle(isReviewer ? PillTheme.accent : PillTheme.green)
            } else if isActive {
                Text("· 执行中")
                    .font(.system(size: 11, weight: .medium))
                    .foregroundStyle(isReviewer ? PillTheme.accent : PillTheme.green)
            }
            Spacer(minLength: 0)
            MinimalTextLink(title: "全部", fontSize: 11) {
                model.setExpandMode(.all)
            }
            MinimalCloseButton {
                model.collapse()
            }
        }
        .padding(.horizontal, PillMetrics.panelHorizontalPadding)
        .frame(height: PillMetrics.memberHeaderHeight)
    }

    private func metricsBlock(member: PillMember, metricRows: Int, now: Date) -> some View {
        let quota = model.effectiveQuota(for: member)
        let state = quotaStateValue(state: quota.state, member: member)
        let today = member.today
        let calls = max(0, today?.calls ?? 0)
        let hasCap = quota.cap != nil && quota.capDimension != nil && quota.capDimension != "cooldown"
        let remainingRatio = quota.remainingRatio ?? (state == "available" ? 1.0 : 0.0)
        let isDepleted = state == "paused" || state == "cooldown" || state == "exhausted" || remainingRatio <= 0.001
        let quotaSemanticColor = quotaRingColor(state: state, remainingRatio: remainingRatio)
        let quotaProgress: Double = isDepleted ? 0.0 : max(0, min(1, remainingRatio))
        let hasBalance = quota.balanceAmount != nil && quota.balanceAmount?.isFinite == true
        let quotaRowLabel = hasBalance ? "当前余额" : "额度状态"
        let quotaValue: String = {
            if state == "paused" { return "已停用" }
            if state == "cooldown" { return "冷却中" }
            if state == "exhausted" || remainingRatio <= 0.001 { return "已用尽" }
            if let bal = quota.balanceAmount, bal.isFinite {
                return formatBalanceAmount(bal, currency: quota.balanceCurrency)
            }
            if hasCap || quota.capDimension == "official_window" || remainingRatio < 0.999 {
                let pct = max(1, min(100, Int((remainingRatio * 100).rounded())))
                return "余 \(pct)%"
            }
            return "可用 · 无探针"
        }()
        let quotaDetail = "今日 \(formatCount(calls))次"
        let cacheRatio = max(0, min(1, today?.cacheHitRatio ?? 0))
        let resetAt = quota.cooldownResetAt ?? member.cooldown?.resetAt
        let recharge = cooldownRechargeProgress(quota: quota, member: member, now: now) ?? 0.0
        return VStack(spacing: 0) {
            ModelUsageRow(
                dotColor: quotaSemanticColor,
                label: quotaRowLabel,
                progress: quotaProgress,
                barColor: quotaSemanticColor,
                value: quotaValue,
                detail: quotaDetail
            )
            ModelUsageRow(
                dotColor: PillTheme.accent,
                label: "缓存命中",
                progress: cacheRatio,
                barColor: PillTheme.green,
                value: formatPercent(today?.cacheHitRatio),
                detail: "净入 \(formatCompactNumber(today?.uncachedInputTokens))"
            )
            if metricRows >= 3 || state == "cooldown" {
                ModelUsageRow(
                    dotColor: PillTheme.red,
                    label: "冷却恢复",
                    progress: recharge,
                    barColor: PillTheme.red,
                    value: "剩余 \(cooldownShortRemaining(resetAt, now: now))",
                    detail: nil
                )
            }
        }
        .padding(.vertical, PillMetrics.metricsVerticalPadding)
    }

    private func footer(memberID: String) -> some View {
        HStack(spacing: 8) {
            MinimalIconButton(systemName: "chart.bar.xaxis", helpText: "打开完整 Web 看板") {
                model.openDashboard()
            }
            Spacer(minLength: 0)
            MinimalIconButton(systemName: "power", helpText: "退出") {
                model.quit()
            }
        }
        .padding(.horizontal, PillMetrics.panelHorizontalPadding - 4)
        .frame(height: PillMetrics.footerHeight)
    }
}

struct ModelUsageRow: View {
    let dotColor: Color
    let label: String
    let progress: Double
    let barColor: Color
    let value: String
    let detail: String?

    var body: some View {
        let clamped = max(0.0, min(1.0, progress.isFinite ? progress : 0))
        HStack(spacing: 10) {
            Circle()
                .fill(dotColor)
                .frame(width: 6, height: 6)
                .shadow(color: dotColor.opacity(0.85), radius: 3)
            Text(label)
                .font(.system(size: 12, weight: .semibold))
                .foregroundStyle(PillTheme.textPrimary)
                .lineLimit(1)
                .frame(width: 58, alignment: .leading)
            GeometryReader { geometry in
                ZStack(alignment: .leading) {
                    Capsule().fill(PillTheme.track)
                    Capsule()
                        .fill(barColor)
                        .frame(width: max(0, geometry.size.width * CGFloat(clamped)))
                }
            }
            .frame(height: 4)
            Text(value)
                .font(.system(size: 12, weight: .semibold).monospacedDigit())
                .foregroundStyle(barColor == PillTheme.idle ? PillTheme.textTertiary : barColor)
                .lineLimit(1)
                .fixedSize()
                .frame(minWidth: 42, alignment: .trailing)
            if let detail, !detail.isEmpty {
                Text(detail)
                    .font(.system(size: 11).monospacedDigit())
                    .foregroundStyle(PillTheme.textSecondary)
                    .lineLimit(1)
                    .fixedSize()
                    .frame(minWidth: 56, alignment: .trailing)
            }
        }
        .padding(.horizontal, PillMetrics.panelHorizontalPadding)
        .frame(height: PillMetrics.metricsRowHeight)
    }
}

struct PillToastOverlay: View {
    @ObservedObject var model: PillModel

    var body: some View {
        if let toast = model.toast {
            Text(toast)
                .font(.system(size: 9.5, weight: .medium))
                .foregroundStyle(model.toastIsError ? PillTheme.red : PillTheme.textPrimary)
                .lineLimit(2)
                .padding(.horizontal, 9)
                .padding(.vertical, 4)
                .background(
                    Capsule(style: .continuous)
                        .fill(PillTheme.surface.opacity(0.94))
                        .overlay(
                            Capsule(style: .continuous)
                                .strokeBorder(PillTheme.hairline, lineWidth: 0.5)
                        )
                )
                .padding(.bottom, 30)
                .transition(.opacity)
        }
    }
}

struct RunCardView: View {
    @ObservedObject var model: PillModel
    let run: PillRun
    let now: Date
    var showMemberName: Bool = true
    @State private var resumeHovering = false
    @State private var openCardHovering = false

    var body: some View {
        let statusColor = runStatusColor(run)
        let needsGlow = run.isActive || run.isErrorState || run.status == "failed"
        let hasTaskId = !(run.taskId ?? "").trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
        let modelParts = runModelEffortParts(run)
        let modelTooltip = runModelEffortTooltip(run)
        VStack(alignment: .leading, spacing: 3) {
            HStack(spacing: 6) {
                Circle()
                    .fill(statusColor)
                    .frame(width: 5.5, height: 5.5)
                    .shadow(color: needsGlow ? statusColor.opacity(0.85) : .clear, radius: 3)
                if hasTaskId, let taskId = run.taskId {
                    Button(action: {
                        model.openTaskDeliverable(taskId: taskId)
                    }) {
                        Text(summaryLine)
                            .font(.system(size: 11.5, weight: .medium))
                            .foregroundStyle(openCardHovering ? Color.white : PillTheme.textPrimary)
                            .lineLimit(1)
                            .truncationMode(.tail)
                            .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                    .onHover { openCardHovering = $0 }
                    .help("点击打开任务卡 / 产物")
                } else {
                    Text(summaryLine)
                        .font(.system(size: 11.5, weight: .medium))
                        .foregroundStyle(PillTheme.textPrimary)
                        .lineLimit(1)
                        .truncationMode(.tail)
                }
                Spacer(minLength: 4)
                Text(runStatusLabel(run))
                    .font(.system(size: 10, weight: .semibold))
                    .foregroundStyle(statusColor)
                    .fixedSize()
                Text(runDurationAndAgeText(run, now: now))
                    .font(.system(size: 10, weight: .medium).monospacedDigit())
                    .foregroundStyle(run.isActive ? statusColor : PillTheme.textTertiary)
                    .fixedSize()
            }
            HStack(spacing: 6) {
                modelBadge(parts: modelParts, tooltip: modelTooltip)
                Spacer(minLength: 4)
                if hasTaskId, let taskId = run.taskId {
                    if !run.isActive && !run.isErrorState && run.status != "failed" {
                        Button(action: {
                            model.openTaskDeliverable(taskId: taskId)
                        }) {
                            Text("看卡")
                                .font(.system(size: 10, weight: .medium))
                                .foregroundStyle(openCardHovering ? PillTheme.green : PillTheme.textSecondary)
                                .lineLimit(1)
                                .fixedSize()
                                .padding(.vertical, 2)
                                .padding(.horizontal, 3)
                                .contentShape(Rectangle())
                        }
                        .buttonStyle(.plain)
                        .onHover { openCardHovering = $0 }
                        .help("一步打开任务卡 / 成果目录")
                    }
                    Button(action: {
                        model.resume(taskId: taskId, member: run.member ?? run.worker)
                    }) {
                        HStack(spacing: 2) {
                            if model.resumingTaskId == taskId {
                                ProgressView()
                                    .controlSize(.mini)
                                    .scaleEffect(0.55)
                            }
                            Text("接管 ↗")
                                .font(.system(size: 10, weight: .medium))
                                .foregroundStyle(
                                    model.resumingTaskId == taskId
                                        ? PillTheme.textTertiary
                                        : (resumeHovering ? PillTheme.textPrimary : PillTheme.textSecondary)
                                )
                                .lineLimit(1)
                                .fixedSize()
                        }
                        .padding(.vertical, 2)
                        .padding(.leading, 3)
                        .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                    .disabled(model.resumingTaskId != nil)
                    .onHover { resumeHovering = $0 }
                    .help("Terminal 接管")
                }
            }
            .padding(.leading, 11.5)
        }
        .padding(.horizontal, PillMetrics.panelHorizontalPadding)
        .frame(height: PillMetrics.sessionRowHeight)
    }

    @ViewBuilder
    private func modelBadge(parts: (model: String?, effort: String?), tooltip: String?) -> some View {
        let pill = HStack(spacing: 3.5) {
            if let modelName = parts.model, !modelName.isEmpty {
                Text(modelName)
                    .font(.system(size: 9.5, weight: .medium))
                    .foregroundStyle(PillTheme.textSecondary)
                    .lineLimit(1)
                if let effort = parts.effort, !effort.isEmpty {
                    Text("·")
                        .font(.system(size: 9.5, weight: .regular))
                        .foregroundStyle(PillTheme.textTertiary)
                    Text(effort)
                        .font(.system(size: 9.5, weight: .semibold).monospacedDigit())
                        .foregroundStyle(runEffortColor(effort))
                        .lineLimit(1)
                }
            } else if let effort = parts.effort, !effort.isEmpty {
                Text(effort)
                    .font(.system(size: 9.5, weight: .semibold).monospacedDigit())
                    .foregroundStyle(runEffortColor(effort))
                    .lineLimit(1)
            } else {
                Text(run.role == "reviewer" ? "审稿" : "执行")
                    .font(.system(size: 9.5, weight: .medium))
                    .foregroundStyle(PillTheme.textTertiary)
                    .lineLimit(1)
            }
        }
        .padding(.horizontal, 5)
        .padding(.vertical, 1.5)
        .background(
            RoundedRectangle(cornerRadius: 4, style: .continuous)
                .fill(Color.white.opacity(0.07))
        )
        .overlay(
            RoundedRectangle(cornerRadius: 4, style: .continuous)
                .strokeBorder(PillTheme.hairline, lineWidth: 0.5)
        )
        if let tooltip, !tooltip.isEmpty {
            pill.help(tooltip)
        } else {
            pill
        }
    }

    private var summaryLine: String {
        let task = (run.taskId ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        let event = cleanMarkdown(run.error ?? run.lastEvent ?? "")
        if showMemberName {
            let member = model.runMemberName(run)
            if !task.isEmpty { return "\(member) · \(task)" }
            if !event.isEmpty { return "\(member) · \(event)" }
            return "\(member) · 暂无进度"
        }
        if !task.isEmpty && !event.isEmpty {
            return "\(task) · \(event)"
        }
        if !task.isEmpty { return task }
        if !event.isEmpty { return event }
        return "暂无进度"
    }
}

// MARK: - Pill panel

@MainActor
final class PillHostingView: NSHostingView<PillRootView> {
    var onMouseMoved: ((CGPoint) -> Void)?
    var onMouseExited: (() -> Void)?
    private var trackingArea: NSTrackingArea?

    override func acceptsFirstMouse(for event: NSEvent?) -> Bool {
        true
    }

    override func updateTrackingAreas() {
        super.updateTrackingAreas()
        if let trackingArea {
            removeTrackingArea(trackingArea)
        }
        let area = NSTrackingArea(
            rect: bounds,
            options: [.mouseEnteredAndExited, .mouseMoved, .activeAlways, .inVisibleRect],
            owner: self,
            userInfo: nil
        )
        addTrackingArea(area)
        trackingArea = area
    }

    override func mouseEntered(with event: NSEvent) {
        super.mouseEntered(with: event)
        reportPointer(event)
    }

    override func mouseMoved(with event: NSEvent) {
        super.mouseMoved(with: event)
        reportPointer(event)
    }

    override func mouseExited(with event: NSEvent) {
        super.mouseExited(with: event)
        onMouseExited?()
    }

    private func reportPointer(_ event: NSEvent) {
        let loc = event.locationInWindow
        onMouseMoved?(CGPoint(x: loc.x, y: bounds.height - loc.y))
    }
}

@MainActor
final class PillPanel: NSPanel {
    override var canBecomeKey: Bool { false }
    override var canBecomeMain: Bool { false }

    override func constrainFrameRect(_ frameRect: NSRect, to screen: NSScreen?) -> NSRect {
        frameRect
    }

    var barHitTestProvider: ((CGPoint) -> Bool)?
    var barMemberHitProvider: ((CGPoint) -> String?)?
    var isExpandedProvider: (() -> Bool)?
    var onBarPressChange: ((String?) -> Void)?
    var onBarClick: ((String?) -> Void)?
    var onDragBegan: (() -> Void)?
    var onDragDelta: ((CGFloat, CGFloat) -> Void)?
    var onDragEnded: (() -> Void)?
    var onContextMenu: ((NSEvent) -> Void)?

    private let dragThreshold: CGFloat = 6
    private let expandedDragThreshold: CGFloat = 14
    private var pendingMouseDown: NSEvent?
    private var pendingDownMemberID: String?
    private var dragStartMouseX: CGFloat = 0
    private var dragStartMouseY: CGFloat = 0
    private var isDragging = false
    private var cursorPushed = false

    override func sendEvent(_ event: NSEvent) {
        if event.type == .rightMouseDown {
            if let onContextMenu {
                onContextMenu(event)
            } else {
                super.sendEvent(event)
            }
            return
        }
        switch event.type {
        case .leftMouseDown:
            guard event.window === self else {
                super.sendEvent(event)
                return
            }
            let point = topLeftPoint(for: event)
            guard barHitTestProvider?(point) ?? true else {
                super.sendEvent(event)
                return
            }
            isDragging = false
            dragStartMouseX = NSEvent.mouseLocation.x
            dragStartMouseY = NSEvent.mouseLocation.y
            pendingMouseDown = event
            pendingDownMemberID = barMemberHitProvider?(point)
            onBarPressChange?(pendingDownMemberID)
            // Dispatch bar clicks natively on mouseUp (matching agent-hud-native-open
            // StatusMenuPanel / HUDDragView) so non-key SwiftUI Button never drops clicks.
            return
        case .leftMouseDragged:
            guard pendingMouseDown != nil else {
                super.sendEvent(event)
                return
            }
            let deltaX = NSEvent.mouseLocation.x - dragStartMouseX
            let deltaY = NSEvent.mouseLocation.y - dragStartMouseY
            let threshold = (isExpandedProvider?() == true)
                ? expandedDragThreshold
                : dragThreshold
            if !isDragging {
                if hypot(deltaX, deltaY) < threshold {
                    return
                }
                isDragging = true
                cursorPushed = true
                onBarPressChange?(nil)
                NSCursor.closedHand.push()
                onDragBegan?()
            }
            onDragDelta?(deltaX, deltaY)
            return
        case .leftMouseUp:
            if isDragging {
                isDragging = false
                pendingMouseDown = nil
                pendingDownMemberID = nil
                onBarPressChange?(nil)
                if cursorPushed {
                    NSCursor.pop()
                    cursorPushed = false
                }
                onDragEnded?()
                return
            }
            if pendingMouseDown != nil {
                let targetID = pendingDownMemberID ?? barMemberHitProvider?(topLeftPoint(for: event))
                pendingMouseDown = nil
                pendingDownMemberID = nil
                onBarPressChange?(nil)
                onBarClick?(targetID)
                return
            }
            super.sendEvent(event)
            return
        default:
            super.sendEvent(event)
        }
    }

    private func topLeftPoint(for event: NSEvent) -> CGPoint {
        let bounds = contentView?.bounds ?? CGRect(origin: .zero, size: frame.size)
        let location = event.locationInWindow
        return CGPoint(x: location.x, y: bounds.height - location.y)
    }
}

struct PillRootView: View {
    @ObservedObject var model: PillModel

    var body: some View {
        let visual = model.visualSize
        let bar = model.barSize
        let barOrigin = model.barOrigin(in: visual)
        ZStack(alignment: .topLeading) {
            CollapsedPillView(model: model)
                .frame(width: bar.width, height: bar.height)
                .offset(x: barOrigin.x, y: barOrigin.y)
                .animation(nil, value: barOrigin)
            if model.expandMode == .collapsed {
                if let bubble = model.bubble {
                    let width = model.bubbleWidth(for: bubble)
                    let origin = model.popupOrigin(for: bubble, visual: visual, width: width)
                    Group {
                        if bubble.kind == .hover {
                            AgentPeekView(model: model, bubble: bubble, width: width)
                        } else {
                            SpeechBubbleView(model: model, bubble: bubble, width: width)
                        }
                    }
                    .frame(width: width, height: PillMetrics.bubbleHeight)
                    .offset(x: origin.x, y: origin.y)
                    .zIndex(5)
                }
                if model.flightStageActive {
                    OrigamiFlightStageView(
                        model: model,
                        edge: model.dockEdge,
                        visualSize: visual,
                        barOrigin: barOrigin
                    )
                    .frame(width: visual.width, height: visual.height, alignment: .topLeading)
                    .zIndex(20)
                }
            } else if model.expandMode == .all {
                let panelSize = CGSize(
                    width: model.allPanelWidth,
                    height: model.expandedVisualHeight
                )
                let cardOrigin = model.expandedCardOrigin(in: visual, panelSize: panelSize)
                ExpandedPillView(model: model)
                    .frame(width: panelSize.width, height: panelSize.height)
                    .offset(x: cardOrigin.x, y: cardOrigin.y)
            } else if case .member(let id) = model.expandMode {
                let panelSize = CGSize(
                    width: model.memberPanelWidth,
                    height: model.memberDetailHeight(for: id)
                )
                let cardOrigin = model.expandedCardOrigin(in: visual, panelSize: panelSize)
                MemberDetailView(model: model, memberID: id)
                    .frame(width: panelSize.width, height: panelSize.height)
                    .offset(x: cardOrigin.x, y: cardOrigin.y)
            }
        }
        .frame(width: visual.width, height: visual.height, alignment: .topLeading)
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
        .animation(nil, value: visual)
        .animation(nil, value: model.expandMode)
        .background(Color.clear)
    }
}

@MainActor
final class PillController: NSObject {
    let model: PillModel
    private let panel: PillPanel
    private let hosting: PillHostingView
    private let pidFilePath: String?
    private var offsetOverride: CGFloat?
    private var dragStartFrame: NSRect = .zero
    private var dragging = false
    private var lastExpanded: Bool
    private var outsideGlobal: Any?
    private var outsideLocal: Any?
    private var didShutdown = false

    init(
        serverURL: String,
        pidFile: String?,
        initiallyExpanded: Bool,
        selectedMember: String? = nil,
        offsetOverride: CGFloat? = nil,
        edgeOverride: DockEdge? = nil,
        demoFlyMember: String? = nil,
        demoBubbleMember: String? = nil,
        demoBotMember: String? = nil
    ) {
        let model = PillModel(
            serverURL: serverURL,
            initiallyExpanded: initiallyExpanded,
            selectedMember: selectedMember,
            demoFlyMember: demoFlyMember,
            demoBubbleMember: demoBubbleMember,
            demoBotMember: demoBotMember,
            dockEdgeOverride: edgeOverride
        )
        self.model = model
        self.pidFilePath = pidFile
        self.offsetOverride = offsetOverride
        self.hosting = PillHostingView(rootView: PillRootView(model: model))
        self.panel = PillPanel(
            contentRect: NSRect(
                x: 0,
                y: 0,
                width: PillMetrics.standbyWidth,
                height: PillMetrics.collapsedHeight
            ),
            styleMask: [.borderless, .nonactivatingPanel],
            backing: .buffered,
            defer: false
        )
        self.lastExpanded = model.expanded
        super.init()
        configurePanel()
        configureCallbacks()
        updateOffsetIndicator()
        NotificationCenter.default.addObserver(
            self,
            selector: #selector(screenParametersChanged(_:)),
            name: NSApplication.didChangeScreenParametersNotification,
            object: nil
        )
        updateFrame(animated: false)
    }

    private func configurePanel() {
        panel.level = NSWindow.Level(rawValue: Int(CGWindowLevelForKey(.statusWindow)))
        panel.collectionBehavior = [
            .canJoinAllSpaces,
            .fullScreenAuxiliary,
            .stationary,
            .ignoresCycle,
        ]
        panel.isOpaque = false
        panel.backgroundColor = .clear
        panel.hasShadow = true
        panel.acceptsMouseMovedEvents = true
        panel.isRestorable = false
        panel.isMovableByWindowBackground = false
        panel.hidesOnDeactivate = false
        panel.becomesKeyOnlyIfNeeded = true
        panel.isReleasedWhenClosed = false
        panel.animationBehavior = .none
        if #available(macOS 13.0, *) {
            hosting.sizingOptions = []
        }
        panel.contentView = hosting
        hosting.autoresizingMask = [.width, .height]
        hosting.onMouseMoved = { [weak self] point in
            guard let self, !self.dragging else { return }
            let hovered = self.model.memberID(atBarPoint: point, in: self.model.visualSize)
            let previous = self.model.barHoveredMemberID
            self.model.setBarHoveredMember(hovered)
            if self.model.expandMode == .collapsed {
                if let hovered {
                    self.model.hoverMember(hovered, hovering: true)
                } else if let previous {
                    self.model.hoverMember(previous, hovering: false)
                }
            }
        }
        hosting.onMouseExited = { [weak self] in
            guard let self else { return }
            let previous = self.model.barHoveredMemberID
            self.model.setBarHoveredMember(nil)
            if let previous {
                self.model.hoverMember(previous, hovering: false)
            }
        }
        panel.barHitTestProvider = { [weak self] point in
            guard let self else { return false }
            let visual = self.model.visualSize
            return self.model.barRect(in: visual).contains(point)
        }
        panel.barMemberHitProvider = { [weak self] point in
            guard let self else { return nil }
            let visual = self.model.visualSize
            return self.model.memberID(atBarPoint: point, in: visual)
        }
        panel.isExpandedProvider = { [weak self] in
            self?.model.expanded ?? false
        }
        panel.onBarPressChange = { [weak self] memberID in
            self?.model.setPressedMember(memberID)
        }
        panel.onBarClick = { [weak self] memberID in
            guard let self else { return }
            if let memberID {
                self.model.toggleMember(memberID)
            } else {
                self.model.toggleAll()
            }
        }
        panel.onDragBegan = { [weak self] in
            guard let self else { return }
            self.dragging = true
            self.dragStartFrame = self.panel.frame
            self.offsetOverride = nil
            self.model.beginDrag()
        }
        panel.onDragDelta = { [weak self] deltaX, deltaY in
            self?.applyDragDelta(deltaX: deltaX, deltaY: deltaY)
        }
        panel.onDragEnded = { [weak self] in
            self?.finishDragWithSnap()
        }
        panel.onContextMenu = { [weak self] event in
            self?.showContextMenu(event)
        }
    }

    private func configureCallbacks() {
        model.onLayoutChange = { [weak self] in
            self?.handleLayoutChange()
        }
        model.onResetOffset = { [weak self] in
            self?.resetHorizontalOffset()
        }
        model.onQuit = {
            NSApp.terminate(nil)
        }
    }

    func start() {
        writePidFile()
        updateFrame(animated: false)
        panel.orderFrontRegardless()
        if model.expanded {
            setOutsideMonitor(true)
        }
        model.start()
    }

    func shutdown() {
        guard !didShutdown else { return }
        didShutdown = true
        model.stop()
        setOutsideMonitor(false)
        NotificationCenter.default.removeObserver(self)
        panel.orderOut(nil)
        cleanupPidFile()
    }

    private func targetScreen() -> NSScreen? {
        NSScreen.screens.first(where: { $0.frame.origin == .zero })
            ?? NSScreen.main
            ?? NSScreen.screens.first
    }

    private func updateOffsetIndicator() {
        let offset = abs(model.edgeFraction - 0.5) > 0.001 || model.dockEdge != .top
        model.setOffsetFromCenter(offset)
    }

    private func clampedOrigin(
        _ origin: NSPoint,
        frameSize: CGSize,
        visible: NSRect
    ) -> NSPoint {
        let xMin = visible.minX
        let xMax = max(xMin, visible.maxX - frameSize.width)
        let yMin = visible.minY
        let yMax = max(yMin, visible.maxY - frameSize.height)
        return NSPoint(
            x: min(max(origin.x, xMin), xMax),
            y: min(max(origin.y, yMin), yMax)
        )
    }

    private func visualFrameLayout(
        on screen: NSScreen,
        total: CGSize
    ) -> (frame: NSRect, barOrigin: CGPoint) {
        let visible = screen.visibleFrame
        let bar = model.barSize
        let edge = model.dockEdge
        let fraction = model.edgeFraction.isFinite
            ? min(max(model.edgeFraction, 0.0), 1.0)
            : 0.5
        var origin = NSPoint.zero
        switch edge {
        case .top:
            let inset = (total.width - bar.width) / 2
            let rawBarMinX: CGFloat
            if let legacyOffset = offsetOverride {
                let centerX = screen.frame.midX + legacyOffset
                rawBarMinX = centerX - bar.width / 2
            } else {
                rawBarMinX = visible.minX + fraction * max(0, visible.width - bar.width)
            }
            let barMinX = min(
                max(rawBarMinX, visible.minX),
                max(visible.minX, visible.maxX - bar.width)
            )
            let frameMaxY = visible.maxY - PillMetrics.topEdgeMargin
            origin = NSPoint(
                x: barMinX - inset,
                y: frameMaxY - total.height
            )
            let clamped = clampedOrigin(origin, frameSize: total, visible: visible)
            let localX = min(max(barMinX - clamped.x, 0), max(0, total.width - bar.width))
            return (
                frame: NSRect(origin: clamped, size: total),
                barOrigin: CGPoint(x: localX, y: 0)
            )
        case .left, .right:
            origin.x = edge == .left
                ? visible.minX + PillMetrics.sideEdgeMargin
                : visible.maxX - PillMetrics.sideEdgeMargin - total.width
            let rawBarMinY = visible.minY + fraction * max(0, visible.height - bar.height)
            let barMinY = min(
                max(rawBarMinY, visible.minY),
                max(visible.minY, visible.maxY - bar.height)
            )
            let barMaxY = barMinY + bar.height
            origin.y = barMaxY - total.height
            let clamped = clampedOrigin(origin, frameSize: total, visible: visible)
            let clampedMaxY = clamped.y + total.height
            let localX: CGFloat = edge == .left ? 0 : max(0, total.width - bar.width)
            let localY = min(max(clampedMaxY - barMaxY, 0), max(0, total.height - bar.height))
            return (
                frame: NSRect(origin: clamped, size: total),
                barOrigin: CGPoint(x: localX, y: localY)
            )
        }
    }

    private func updateFrame(animated: Bool) {
        guard !dragging else { return }
        guard let screen = targetScreen() else { return }
        let visual = model.visualSize
        let layout = visualFrameLayout(on: screen, total: visual)
        let target = layout.frame
        let hostFrame = NSRect(origin: .zero, size: visual)
        let _ = animated
        // Port of agent-hud-native-open IslandWindowController.setFrame:
        // update panel frame without premature display, rebase bar origin inside
        // a non-animated SwiftUI transaction, commit layout, then draw once.
        let frameChanged = !panel.frame.equalTo(target)
        NSAnimationContext.beginGrouping()
        NSAnimationContext.current.duration = 0
        NSAnimationContext.current.allowsImplicitAnimation = false
        var transaction = Transaction()
        transaction.disablesAnimations = true
        withTransaction(transaction) {
            model.setClampedBarOrigin(layout.barOrigin, for: visual, edge: model.dockEdge)
            if frameChanged {
                panel.setFrame(target, display: false)
            }
            if !hosting.frame.equalTo(hostFrame) {
                hosting.frame = hostFrame
            }
            hosting.layoutSubtreeIfNeeded()
        }
        panel.displayIfNeeded()
        if frameChanged {
            panel.invalidateShadow()
        }
        NSAnimationContext.endGrouping()
    }

    private func handleLayoutChange() {
        guard !dragging else { return }
        let expanded = model.expanded
        if expanded != lastExpanded {
            lastExpanded = expanded
            setOutsideMonitor(expanded)
        }
        updateOffsetIndicator()
        updateFrame(animated: false)
    }

    private func applyDragDelta(deltaX: CGFloat, deltaY: CGFloat) {
        guard dragging, let screen = targetScreen() else { return }
        let visible = screen.visibleFrame
        let frameSize = panel.frame.size
        var origin = NSPoint(
            x: dragStartFrame.origin.x + deltaX,
            y: dragStartFrame.origin.y + deltaY
        )
        let minX = visible.minX - frameSize.width + PillMetrics.collapsedHeight
        let maxX = visible.maxX - PillMetrics.collapsedHeight
        let minY = visible.minY - frameSize.height + PillMetrics.collapsedHeight
        let maxY = visible.maxY - PillMetrics.collapsedHeight
        origin.x = min(max(origin.x, minX), maxX)
        origin.y = min(max(origin.y, minY), maxY)
        panel.setFrame(NSRect(origin: origin, size: frameSize), display: true)
        hosting.frame = NSRect(origin: .zero, size: frameSize)
        panel.invalidateShadow()
    }

    private func finishDragWithSnap() {
        dragging = false
        guard let screen = targetScreen() else {
            model.endDrag()
            return
        }
        let visible = screen.visibleFrame
        let visual = model.visualSize
        let barRect = model.barRect(in: visual)
        let frame = panel.frame
        let barAppKit = NSRect(
            x: frame.minX + barRect.minX,
            y: frame.maxY - barRect.maxY,
            width: barRect.width,
            height: barRect.height
        )
        let distanceTop = abs(visible.maxY - barAppKit.maxY)
        let distanceLeft = abs(barAppKit.minX - visible.minX)
        let distanceRight = abs(visible.maxX - barAppKit.maxX)
        var edge: DockEdge = .top
        var best = distanceTop
        if distanceLeft < best - 0.001 {
            best = distanceLeft
            edge = .left
        }
        if distanceRight < best - 0.001 {
            edge = .right
        }
        var fraction: CGFloat = 0.5
        switch edge {
        case .top:
            let targetWidth = model.topBarWidth
            let targetMinX = barAppKit.midX - targetWidth / 2
            let span = max(0.001, visible.width - targetWidth)
            fraction = min(max((targetMinX - visible.minX) / span, 0.0), 1.0)
            if abs(barAppKit.midX - visible.midX) <= PillMetrics.magnetSpringThreshold {
                fraction = 0.5
            }
        case .left, .right:
            let targetHeight = model.verticalBarLength
            let targetMinY = barAppKit.midY - targetHeight / 2
            let span = max(0.001, visible.height - targetHeight)
            fraction = min(max((targetMinY - visible.minY) / span, 0.0), 1.0)
        }
        offsetOverride = nil
        model.setDockState(edge: edge, fraction: fraction, persist: true, notify: false)
        model.endDrag()
        model.setOffsetFromCenter(
            abs(fraction - 0.5) > 0.001 || edge != .top
        )
        updateFrame(animated: false)
    }

    private func showContextMenu(_ event: NSEvent) {
        guard let view = panel.contentView else { return }
        NSMenu.popUpContextMenu(buildContextMenu(), with: event, for: view)
    }

    private func buildContextMenu() -> NSMenu {
        let menu = NSMenu()
        menu.autoenablesItems = false
        let toggleTitle = model.expandMode == .all ? "收起胶囊" : "展开全部面板"
        let toggleItem = NSMenuItem(
            title: toggleTitle,
            action: #selector(menuToggleAll),
            keyEquivalent: ""
        )
        toggleItem.target = self
        toggleItem.isEnabled = true
        menu.addItem(toggleItem)
        menu.addItem(.separator())
        for (title, action) in [
            ("贴顶部横排", #selector(menuEdgeTop)),
            ("贴左侧竖排", #selector(menuEdgeLeft)),
            ("贴右侧竖排", #selector(menuEdgeRight)),
            ("顶部居中", #selector(menuSnapTopCenter)),
        ] {
            let item = NSMenuItem(title: title, action: action, keyEquivalent: "")
            item.target = self
            item.isEnabled = true
            menu.addItem(item)
        }
        menu.addItem(.separator())
        let quietItem = NSMenuItem(
            title: "静默模式",
            action: #selector(menuToggleQuiet),
            keyEquivalent: ""
        )
        quietItem.target = self
        quietItem.isEnabled = true
        quietItem.state = model.quietMode ? .on : .off
        menu.addItem(quietItem)
        menu.addItem(.separator())
        let dashboardItem = NSMenuItem(
            title: "打开完整看板",
            action: #selector(menuOpenDashboard),
            keyEquivalent: ""
        )
        dashboardItem.target = self
        dashboardItem.isEnabled = true
        menu.addItem(dashboardItem)
        let quitItem = NSMenuItem(
            title: "退出",
            action: #selector(menuQuit),
            keyEquivalent: ""
        )
        quitItem.target = self
        quitItem.isEnabled = true
        menu.addItem(quitItem)
        return menu
    }

    @objc private func menuToggleAll() {
        model.toggleAll()
    }

    @objc private func menuEdgeTop() {
        offsetOverride = nil
        model.setDockEdge(.top)
        updateFrame(animated: true)
    }

    @objc private func menuEdgeLeft() {
        offsetOverride = nil
        model.setDockEdge(.left)
        updateFrame(animated: true)
    }

    @objc private func menuEdgeRight() {
        offsetOverride = nil
        model.setDockEdge(.right)
        updateFrame(animated: true)
    }

    @objc private func menuSnapTopCenter() {
        offsetOverride = nil
        model.setDockState(edge: .top, fraction: 0.5, persist: true)
        model.setOffsetFromCenter(false)
        updateFrame(animated: true)
    }

    @objc private func menuToggleQuiet() {
        model.toggleQuietMode()
    }

    @objc private func menuOpenDashboard() {
        model.openDashboard()
    }

    @objc private func menuQuit() {
        NSApp.terminate(nil)
    }

    private func resetHorizontalOffset() {
        offsetOverride = nil
        model.setDockState(edge: .top, fraction: 0.5, persist: true)
        model.setOffsetFromCenter(false)
        updateFrame(animated: true)
    }

    private func setOutsideMonitor(_ enabled: Bool) {
        if enabled {
            guard outsideGlobal == nil else { return }
            outsideGlobal = NSEvent.addGlobalMonitorForEvents(
                matching: [.leftMouseDown, .rightMouseDown]
            ) { [weak self] _ in
                let location = NSEvent.mouseLocation
                Task { @MainActor in self?.collapseIfOutside(at: location) }
            }
            outsideLocal = NSEvent.addLocalMonitorForEvents(
                matching: [.leftMouseDown, .rightMouseDown]
            ) { [weak self] event in
                MainActor.assumeIsolated {
                    self?.collapseIfOutside(at: NSEvent.mouseLocation)
                }
                return event
            }
        } else {
            if let monitor = outsideGlobal {
                NSEvent.removeMonitor(monitor)
                outsideGlobal = nil
            }
            if let monitor = outsideLocal {
                NSEvent.removeMonitor(monitor)
                outsideLocal = nil
            }
        }
    }

    private func screenRect(forTopLeftRect local: CGRect) -> CGRect {
        let frame = panel.frame
        return CGRect(
            x: frame.minX + local.minX,
            y: frame.maxY - local.maxY,
            width: local.width,
            height: local.height
        )
    }

    private func collapseIfOutside(at location: NSPoint) {
        guard model.expanded else { return }
        let visual = model.visualSize
        if screenRect(forTopLeftRect: model.barRect(in: visual)).contains(location) {
            return
        }
        if let card = model.expandedCardRect(in: visual),
           screenRect(forTopLeftRect: card).contains(location) {
            return
        }
        model.collapse()
    }

    @objc private func screenParametersChanged(_ notification: Notification) {
        updateFrame(animated: false)
    }

    private func writePidFile() {
        guard let path = pidFilePath, !path.isEmpty else { return }
        let url = URL(fileURLWithPath: path)
        do {
            try FileManager.default.createDirectory(
                at: url.deletingLastPathComponent(),
                withIntermediateDirectories: true
            )
            try "\(getpid())\n".write(to: url, atomically: true, encoding: .utf8)
        } catch {
            // Lifecycle manager still has the child PID while running.
        }
    }

    private func cleanupPidFile() {
        guard let path = pidFilePath, !path.isEmpty else { return }
        let url = URL(fileURLWithPath: path)
        let mine = "\(getpid())"
        if let existing = try? String(contentsOf: url, encoding: .utf8)
            .trimmingCharacters(in: .whitespacesAndNewlines),
           existing == mine {
            try? FileManager.default.removeItem(at: url)
        }
    }
}

// MARK: - Launch options & app delegate

struct PillLaunchOptions {
    var serverURL: String
    var pidFile: String?
    var expanded: Bool
    var selectedMember: String?
    var offset: CGFloat?
    var edge: DockEdge?
    var demoFlyMember: String?
    var demoBubbleMember: String?
    var demoBotMember: String?
    var assetsDir: String?

    static let demoBotWhitelist: Set<String> = [
        "all", "antigravity", "agy_worker", "codex", "deepseek", "gemini_pi", "aws_quick", "grok", "doubao", "codebuddy", "claude",
    ]

    static func validateMemberID(_ raw: String, flag: String) throws -> String {
        let value = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        let allowed = CharacterSet(charactersIn: "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-")
        guard !value.isEmpty,
              value.count <= 64,
              value.unicodeScalars.allSatisfy({ allowed.contains($0) }) else {
            throw PillUsageError(message: "\(flag) 成员标识无效: \(raw)")
        }
        return value
    }

    static func validateDemoBot(_ raw: String, flag: String = "--demo-bot") throws -> String {
        let value = try validateMemberID(raw, flag: flag)
        if value == "all" {
            return value
        }
        let canonical = PillModel.canonicalMemberID(value)
        guard demoBotWhitelist.contains(canonical) else {
            throw PillUsageError(message: "\(flag) 成员不在白名单中: \(raw)")
        }
        return canonical
    }

    static func parseOffset(_ raw: String, flag: String) throws -> CGFloat {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard let value = Double(trimmed), value.isFinite, abs(value) <= 100_000 else {
            throw PillUsageError(message: "\(flag) 必须为有限数值（像素）")
        }
        return CGFloat(value)
    }

    static func parseEdge(_ raw: String, flag: String = "--edge") throws -> DockEdge {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard let edge = DockEdge(rawValue: trimmed) else {
            throw PillUsageError(message: "\(flag) 仅支持 top/left/right: \(raw)")
        }
        return edge
    }

    static func parse(_ arguments: [String]) throws -> PillLaunchOptions {
        var serverURL = PillURLPolicy.defaultServerURL
        var pidFile: String?
        var expanded = false
        var selectedMember: String?
        var offset: CGFloat?
        var edge: DockEdge?
        var demoFlyMember: String?
        var demoBubbleMember: String?
        var demoBotMember: String?
        var assetsDir: String?
        var index = 1
        while index < arguments.count {
            let arg = arguments[index]
            if arg == "--expanded" {
                expanded = true
            } else if arg == "--server-url" {
                guard index + 1 < arguments.count else {
                    throw PillUsageError(message: "--server-url 缺少数值")
                }
                serverURL = arguments[index + 1]
                index += 1
            } else if arg.hasPrefix("--server-url=") {
                let value = String(arg.dropFirst("--server-url=".count))
                guard !value.isEmpty else {
                    throw PillUsageError(message: "--server-url 不能为空")
                }
                serverURL = value
            } else if arg == "--pid-file" {
                guard index + 1 < arguments.count else {
                    throw PillUsageError(message: "--pid-file 缺少数值")
                }
                pidFile = arguments[index + 1]
                index += 1
            } else if arg.hasPrefix("--pid-file=") {
                pidFile = String(arg.dropFirst("--pid-file=".count))
            } else if arg == "--select-member" {
                guard index + 1 < arguments.count else {
                    throw PillUsageError(message: "--select-member 缺少数值")
                }
                selectedMember = try validateMemberID(arguments[index + 1], flag: arg)
                index += 1
            } else if arg.hasPrefix("--select-member=") {
                let value = String(arg.dropFirst("--select-member=".count))
                guard !value.isEmpty else {
                    throw PillUsageError(message: "--select-member 不能为空")
                }
                selectedMember = try validateMemberID(value, flag: "--select-member")
            } else if arg == "--offset" {
                guard index + 1 < arguments.count else {
                    throw PillUsageError(message: "--offset 缺少数值")
                }
                offset = try parseOffset(arguments[index + 1], flag: arg)
                index += 1
            } else if arg.hasPrefix("--offset=") {
                let value = String(arg.dropFirst("--offset=".count))
                offset = try parseOffset(value, flag: "--offset")
            } else if arg == "--edge" {
                guard index + 1 < arguments.count else {
                    throw PillUsageError(message: "--edge 缺少数值")
                }
                edge = try parseEdge(arguments[index + 1], flag: arg)
                index += 1
            } else if arg.hasPrefix("--edge=") {
                let value = String(arg.dropFirst("--edge=".count))
                guard !value.isEmpty else {
                    throw PillUsageError(message: "--edge 不能为空")
                }
                edge = try parseEdge(value, flag: "--edge")
            } else if arg == "--demo-fly" {
                guard index + 1 < arguments.count else {
                    throw PillUsageError(message: "--demo-fly 缺少数值")
                }
                demoFlyMember = try validateMemberID(arguments[index + 1], flag: arg)
                index += 1
            } else if arg.hasPrefix("--demo-fly=") {
                let value = String(arg.dropFirst("--demo-fly=".count))
                guard !value.isEmpty else {
                    throw PillUsageError(message: "--demo-fly 不能为空")
                }
                demoFlyMember = try validateMemberID(value, flag: "--demo-fly")
            } else if arg == "--demo-bubble" {
                guard index + 1 < arguments.count else {
                    throw PillUsageError(message: "--demo-bubble 缺少数值")
                }
                demoBubbleMember = try validateMemberID(arguments[index + 1], flag: arg)
                index += 1
            } else if arg.hasPrefix("--demo-bubble=") {
                let value = String(arg.dropFirst("--demo-bubble=".count))
                guard !value.isEmpty else {
                    throw PillUsageError(message: "--demo-bubble 不能为空")
                }
                demoBubbleMember = try validateMemberID(value, flag: "--demo-bubble")
            } else if arg == "--demo-bot" {
                guard index + 1 < arguments.count else {
                    throw PillUsageError(message: "--demo-bot 缺少数值")
                }
                demoBotMember = try validateDemoBot(arguments[index + 1], flag: arg)
                index += 1
            } else if arg.hasPrefix("--demo-bot=") {
                let value = String(arg.dropFirst("--demo-bot=".count))
                guard !value.isEmpty else {
                    throw PillUsageError(message: "--demo-bot 不能为空")
                }
                demoBotMember = try validateDemoBot(value, flag: "--demo-bot")
            } else if arg == "--assets-dir" {
                guard index + 1 < arguments.count else {
                    throw PillUsageError(message: "--assets-dir 缺少路径")
                }
                assetsDir = arguments[index + 1]
                index += 1
            } else if arg.hasPrefix("--assets-dir=") {
                assetsDir = String(arg.dropFirst("--assets-dir=".count))
            }
            index += 1
        }
        return PillLaunchOptions(
            serverURL: try PillURLPolicy.validate(serverURL),
            pidFile: pidFile,
            expanded: expanded,
            selectedMember: selectedMember,
            offset: offset,
            edge: edge,
            demoFlyMember: demoFlyMember,
            demoBubbleMember: demoBubbleMember,
            demoBotMember: demoBotMember,
            assetsDir: assetsDir
        )
    }
}

@MainActor
final class PillAppDelegate: NSObject, NSApplicationDelegate {
    private let options: PillLaunchOptions
    private var controller: PillController?
    private var signalSources: [DispatchSourceSignal] = []

    init(options: PillLaunchOptions) {
        self.options = options
        super.init()
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.accessory)
        HUDArtworkCache.configure(assetsDir: options.assetsDir)
        let controller = PillController(
            serverURL: options.serverURL,
            pidFile: options.pidFile,
            initiallyExpanded: options.expanded,
            selectedMember: options.selectedMember,
            offsetOverride: options.offset,
            edgeOverride: options.edge,
            demoFlyMember: options.demoFlyMember,
            demoBubbleMember: options.demoBubbleMember,
            demoBotMember: options.demoBotMember
        )
        self.controller = controller
        controller.start()
        installSignalHandlers()
    }

    func applicationWillTerminate(_ notification: Notification) {
        controller?.shutdown()
    }

    private func installSignalHandlers() {
        for sig in [SIGTERM, SIGINT] {
            signal(sig, SIG_IGN)
            let source = DispatchSource.makeSignalSource(signal: sig, queue: .main)
            source.setEventHandler { [weak self] in
                Task { @MainActor in
                    self?.controller?.shutdown()
                    NSApp.terminate(nil)
                }
            }
            source.resume()
            signalSources.append(source)
        }
    }
}

@main
struct CoWorkPillMain {
    @MainActor
    static func main() {
        let options: PillLaunchOptions
        do {
            options = try PillLaunchOptions.parse(CommandLine.arguments)
        } catch {
            let message = (error as? PillUsageError)?.message ?? "参数解析失败: \(error)"
            FileHandle.standardError.write(Data(("cowork-pill: \(message)\n").utf8))
            exit(2)
        }
        let app = NSApplication.shared
        let delegate = PillAppDelegate(options: options)
        app.delegate = delegate
        withExtendedLifetime(delegate) {
            app.run()
        }
    }
}
