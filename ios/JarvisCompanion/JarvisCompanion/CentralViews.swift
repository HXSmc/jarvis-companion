import PDFKit
import PhotosUI
import SwiftUI
import UniformTypeIdentifiers
import WebKit

/// Central chat (framing doc §3 + addendum §6): the Sessions kanban, the chat
/// thread screen and the Floor page. Every call goes to the gateway's
/// allowlisted /chat + /central/* routes with the ios token as bearer; the
/// gateway holds the router token, the phone never sees it.

/// Home view picked from the JARVIS wordmark menu (stored in @AppStorage).
enum HomeView: String, CaseIterable {
    case controls, sessions, floor

    var label: String {
        switch self {
        case .controls: return "Controls"
        case .sessions: return "Sessions"
        case .floor: return "Floor"
        }
    }
}

/// Project line on session cards (mono purple).
extension Color {
    static let centralPurple = Color(red: 177 / 255, green: 140 / 255, blue: 255 / 255) // #B18CFF
    static let centralGreen = Color(red: 74 / 255, green: 222 / 255, blue: 128 / 255) // #4ADE80
}

struct CentralError: LocalizedError {
    let message: String
    init(_ message: String) { self.message = message }
    var errorDescription: String? { message }
}

/// Request builder + status check shared by every central call. Error copy
/// matches AppModel.ask(): 401/403 → token hint; a gateway 502 carries a short
/// safe `detail` ("router unavailable", "router error N") shown verbatim.
enum Central {
    static func request(_ suffix: String, method: String = "GET",
                        json: [String: Any]? = nil, timeout: TimeInterval = 30) throws -> URLRequest {
        guard let url = AppModel.gatewayEndpoint(suffix) else {
            throw CentralError("gateway URL must be https")
        }
        var request = URLRequest(url: url)
        request.httpMethod = method
        request.timeoutInterval = timeout
        request.setValue("Bearer \(AppSettings.token)", forHTTPHeaderField: "Authorization")
        if let json = json {
            request.setValue("application/json", forHTTPHeaderField: "Content-Type")
            request.httpBody = try JSONSerialization.data(withJSONObject: json)
        }
        return request
    }

    static func check(_ response: URLResponse, data: Data?) throws {
        guard let http = response as? HTTPURLResponse else { throw CentralError("no HTTP response") }
        if (200...299).contains(http.statusCode) { return }
        if http.statusCode == 401 || http.statusCode == 403 {
            throw CentralError("unauthorized, check the token in Settings")
        }
        if let data = data,
           let obj = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any],
           let detail = obj["detail"] as? String {
            throw CentralError(detail)
        }
        throw CentralError("HTTP \(http.statusCode)")
    }

    static func data(_ request: URLRequest) async throws -> Data {
        let (data, response) = try await URLSession.shared.data(for: request)
        try check(response, data: data)
        return data
    }

    static func json(_ request: URLRequest) async throws -> [String: Any] {
        let data = try await data(request)
        guard let obj = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else {
            throw CentralError("malformed reply")
        }
        return obj
    }

    /// One file as the raw body; the gateway answers with its id.
    static func upload(_ file: ChatAttachment) async throws -> String {
        var request = try Self.request("/central/attachments", method: "POST", timeout: 90)
        if let url = request.url, var comps = URLComponents(url: url, resolvingAgainstBaseURL: false) {
            comps.queryItems = [URLQueryItem(name: "name", value: file.name)]
            request.url = comps.url
        }
        request.setValue(file.mimeType, forHTTPHeaderField: "Content-Type")
        request.httpBody = file.data
        guard let id = try await Self.json(request)["id"] as? String else {
            throw CentralError("upload failed")
        }
        return id
    }
}

/// One router session from GET /central/sessions. The gateway always fills
/// `phase` (in_progress / in_review / done), `device`, `doing` (plain line)
/// and `recap` (plain bullets); the rest may be missing.
struct CentralSession: Identifiable, Decodable, Equatable {
    let sessionId: String
    let kind: String?
    let title: String?
    let state: String?
    let cwd: String?
    let updatedAt: String?
    let project: String?
    let task: String?
    let summary: String?
    let phase: String?
    let device: String?
    let doing: String?
    let recap: [String]?
    let lastActivityAt: String?
    let health: String?
    // Watchdog + role fields (router session ce03d92a; NOT confirmed live as
    // of this build — see .orchestrator/reports/watchdog-roles-app-side.md).
    // All optional: Codable silently leaves them nil until the router sends
    // them, same as any other field an older router omits.
    let role: String?
    let attentionReason: String?
    let doneVerdict: String?
    let doneVerdictReason: String?
    let lifecycle: String?
    let purpose: String?
    /// Router's plain sentence for why a session failed/blocked; absent or null on older routers.
    let blockedReason: String?
    /// Engine owning this session ("claude" = Hub, nil = an older router).
    let engine: String?
    /// A local-only chat (no other model may touch it) and which machine answers it.
    let localOnly: Bool?
    let upstream: String?
    /// What the session put on its card with `jarvis-card` (gateway/cards.py):
    /// an ask with buttons, files, child sessions, the owner's last message.
    let card: CardInfo?

    var id: String { sessionId }

    /// True for a session the router marked failed (state or health).
    var isFailed: Bool { state == "failed" || health == "failed" }

    /// The router's failure reason, trimmed; nil when missing, null or blank.
    var failedReason: String? {
        guard isFailed, let text = blockedReason?.trimmingCharacters(in: .whitespacesAndNewlines), !text.isEmpty else { return nil }
        return text
    }

    /// Contract roles (fable2-watchdog-roles-app-side.md): the sprite route's
    /// allowlist (gateway/sprites.py ROLES) falls back to WORKER for anything
    /// else, so any string here is safe to pass straight through.
    static let knownRoles: Set<String> = [
        "ARCHITECT", "RESEARCHER", "REVIEWER", "BUILDER", "SCOUT", "FIXER", "VERIFIER",
        "SECURITY", "DESIGNER", "MARKETER", "SPEC_WRITER", "GLM_WORKER", "EXPLORER", "WORKER", "OWNER",
    ]

    /// Prefer the router's own `role`; fall back to the same keyword heuristic
    /// as the Floor's roleOf() (gateway/static/floor.html) when it's missing
    /// or not one of the contract's roles. GLM rows are labelled GLM worker,
    /// never "hub" — they were deliberate smoke tests, the phone can't pick GLM.
    var resolvedRole: String {
        if let role = role, Self.knownRoles.contains(role) { return role }
        let text = ((title ?? "") + " " + (task ?? "")).lowercased()
        if kind == "glm" && !(text.contains("review") || text.contains("research")) { return "GLM_WORKER" }
        let rules: [(String, String)] = [
            ("review", "REVIEWER"), ("audit", "REVIEWER"), ("secur", "SECURITY"),
            ("verif", "VERIFIER"), ("test", "VERIFIER"),
            ("research", "RESEARCHER"), ("investigat", "RESEARCHER"), ("explor", "RESEARCHER"), ("find", "RESEARCHER"),
            ("fix", "FIXER"), ("bug", "FIXER"), ("debug", "FIXER"),
            ("design", "DESIGNER"), ("layout", "DESIGNER"),
            ("market", "MARKETER"), ("seo", "MARKETER"), ("copy", "MARKETER"), ("launch", "MARKETER"),
            ("spec", "ARCHITECT"), ("plan", "ARCHITECT"), ("architect", "ARCHITECT"),
            ("note", "SPEC_WRITER"), ("doc", "SPEC_WRITER"), ("write", "SPEC_WRITER"),
        ]
        for (needle, role) in rules where text.contains(needle) { return role }
        return "BUILDER"
    }

    /// ARCHITECT and SPEC_WRITER are both labelled "Planner" in the UI (ask 2).
    var resolvedRoleLabel: String {
        switch resolvedRole {
        case "ARCHITECT", "SPEC_WRITER": return "Planner"
        case "GLM_WORKER": return "GLM worker"
        default: return resolvedRole.capitalized
        }
    }
    var displayTask: String {
        for text in [doing, title, task] {
            if let text = text, !text.isEmpty { return text }
        }
        return sessionId
    }
    /// One line for the card: the "Needs you:" bullet first, else the first bullet.
    var recapPreview: String? {
        let items = recap ?? []
        return items.first { $0.hasPrefix("Needs you") } ?? items.first
    }
    var displayProject: String? {
        if let project = project, !project.isEmpty { return project }
        guard let cwd = cwd, !cwd.isEmpty else { return nil }
        return (cwd as NSString).lastPathComponent
    }

    /// Honest live status ("Working, last activity 20s ago" / "Waiting for you" /
    /// "Stalled, no activity 14 min"); nil for finished sessions. Router `health`
    /// and `last_activity_at` win; older routers fall back to phase + updated_at.
    func statusLine(now: Date) -> (text: String, color: Color)? {
        let ago = CentralTime.parse(lastActivityAt ?? updatedAt).map { CentralTime.ago($0, now: now) }
        let fallback = phase == "in_review" ? "waiting" : phase == "in_progress" ? "working" : nil
        if isFailed { return ("Failed", .jarvisDanger) }
        // New health enum: working | quiet | waiting | idle | done | attention | failed
        // (router session ce03d92a). "waiting_for_owner"/"stalled" are the old
        // values, kept so an older router's cache doesn't go blank mid-rollout.
        switch health ?? fallback ?? "" {
        case "attention":
            return (attentionReason.map { "Needs attention: \($0)" } ?? "Needs attention", .jarvisDanger)
        case "waiting", "waiting_for_owner":
            return ("Waiting for you", .jarvisAccent)
        case "stalled":
            return (ago.map { "Stalled, no activity \($0)" } ?? "Stalled", .jarvisDanger)
        case "quiet":
            // Busy but silent, NOT stuck — this is the "fixes DONE card showing
            // 'Working, last activity...'" case from the contract: a quiet
            // session never shows "Working" so it stops looking stalled.
            return (ago.map { "Quiet, last activity \($0) ago" } ?? "Quiet", .jarvisMuted)
        case "idle":
            return ("Idle", .jarvisMuted)
        case "working":
            return (ago.map { "Working, last activity \($0) ago" } ?? "Working", .centralGreen)
        default:
            // A done session whose done_verdict says the DONE might be false
            // still gets a status line even though "done" otherwise shows none.
            if phase == "done" && doneVerdict == "suspect" {
                return (doneVerdictReason.map { "Check this DONE: \($0)" } ?? "Check this DONE", .jarvisDanger)
            }
            return nil
        }
    }
}

/// The gateway's ISO 8601 UTC times, with or without fractional seconds.
enum CentralTime {
    private static let whole = ISO8601DateFormatter()
    private static let fractional: ISO8601DateFormatter = {
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return formatter
    }()

    static func parse(_ text: String?) -> Date? {
        guard let text = text, !text.isEmpty else { return nil }
        return whole.date(from: text) ?? fractional.date(from: text)
    }

    static func ago(_ date: Date, now: Date) -> String {
        let seconds = max(0, Int(now.timeIntervalSince(date)))
        if seconds < 60 { return "\(seconds)s" }
        if seconds < 3600 { return "\(seconds / 60) min" }
        if seconds < 86400 { return "\(seconds / 3600) h" }
        return "\(seconds / 86400) d"
    }
}

/// The live status line; re-renders every 5 s on its own so "20s ago" keeps
/// counting between polls without a refetch.
struct StatusLine: View {
    let session: CentralSession

    var body: some View {
        TimelineView(.periodic(from: .now, by: 5)) { context in
            if let status = session.statusLine(now: context.date) {
                VStack(alignment: .leading, spacing: 2) {
                    HStack(spacing: 6) {
                        Circle().fill(status.color).frame(width: 6, height: 6)
                        Text(status.text)
                            .font(.system(size: 12, weight: .medium))
                            .foregroundColor(status.color)
                            .lineLimit(1)
                    }
                    if let reason = session.failedReason {
                        Text(reason)
                            .font(.footnote)
                            .foregroundColor(.jarvisMuted)
                            .fixedSize(horizontal: false, vertical: true)
                            .textSelection(.enabled)
                    }
                }
                .accessibilityElement(children: .combine)
            }
        }
    }
}

/// Which session's recap sheet is open.
struct RecapTarget: Identifiable {
    let id: String
}

/// What a chat sheet opens on: an existing session, or nil for a new thread.
struct ChatTarget: Identifiable {
    let id = UUID()
    let sessionID: String?
    let title: String
    /// Engine of the session this target opens (nil for a new thread).
    var engine: String? = nil
    /// Text already in the composer (card "Revise"), focused on open.
    var draft: String = ""
    /// The session is local-only: every message names `engine` (never the picker).
    var localOnly = false
}

@MainActor
final class SessionsModel: ObservableObject {
    @Published var sessions: [CentralSession] = []
    @Published var error: String?

    func refresh() async {
        do {
            let data = try await Central.data(Central.request("/central/sessions"))
            let decoder = JSONDecoder()
            decoder.keyDecodingStrategy = .convertFromSnakeCase
            sessions = try decoder.decode([CentralSession].self, from: data)
            error = nil
        } catch is CancellationError {
            return
        } catch {
            self.error = error.localizedDescription
        }
    }

    /// A card button: the gateway sends the session one plain message, then the card refreshes.
    /// Returns an error line for the card, or nil when it went through.
    /// `note` is only sent by the Message field of a `mac` ask (stored, not sent to a session).
    func answer(sessionID: String, needID: String, answer: String, checked: [Bool] = [],
                note: String = "") async -> String? {
        do {
            let body: [String: Any] = ["msg_id": UUID().uuidString, "need_id": needID,
                                       "answer": answer, "checked": checked, "note": note]
            _ = try await Central.data(Central.request("/central/cards/\(sessionID)/answer", method: "POST", json: body))
            await refresh()
            return nil
        } catch is CancellationError {
            return nil
        } catch {
            await refresh()
            return error.localizedDescription
        }
    }

    /// Hide every done session (gateway stores the time); reactivated ones come back.
    func clearDone() async {
        do {
            _ = try await Central.data(Central.request("/central/clear-done", method: "POST"))
            await refresh()
        } catch is CancellationError {
            return
        } catch {
            self.error = error.localizedDescription
        }
    }
}

/// Sessions kanban: three columns paged horizontally, each ~85% wide so the
/// next column peeks in. Refreshes every 5 s while on screen and the app is
/// in the foreground (`.task(id: scenePhase)` restarts/cancels the loop), and
/// on pull; cards move columns and update in place by session id. Tapping a
/// card opens its recap; the recap has "Open chat".
struct SessionsBoard: View {
    @StateObject private var model = SessionsModel()
    @State private var openChat: ChatTarget?
    @State private var openRecap: RecapTarget?
    @State private var openHardware: HWTarget?
    @State private var openFile: CardFileTarget?
    @Environment(\.scenePhase) private var scenePhase

    private struct Column {
        let key: String
        let label: String
        let matches: (CentralSession) -> Bool
    }

    // ATTENTION pulls out of whichever phase column a session would otherwise
    // sit in — health == "attention" is more urgent than a plain in_progress/
    // in_review bucket, so it gets its own lane instead of hiding inside one
    // of those (ask 4: "attention column/badge").
    private static let columns = [
        Column(key: "in_progress", label: "IN PROGRESS") { $0.phase == "in_progress" && $0.health != "attention" },
        Column(key: "in_review", label: "IN REVIEW") { $0.phase == "in_review" && $0.health != "attention" },
        Column(key: "attention", label: "ATTENTION") { $0.health == "attention" },
        Column(key: "done", label: "DONE") { $0.phase == "done" },
    ]

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack(spacing: 8) {
                if let error = model.error {
                    Text(error)
                        .font(.footnote)
                        .foregroundColor(.jarvisDanger)
                        .lineLimit(2)
                }
                Spacer(minLength: 8)
                Button {
                    Task { await model.clearDone() }
                } label: {
                    Label("Clear done", systemImage: "checkmark.circle")
                        .font(.subheadline)
                        .foregroundColor(.jarvisMuted)
                        .frame(minHeight: 44)
                }
                Button {
                    openChat = ChatTarget(sessionID: nil, title: "New chat")
                } label: {
                    Label("New chat", systemImage: "plus")
                        .font(.subheadline)
                        .foregroundColor(.jarvisAccent)
                        .frame(minHeight: 44)
                }
            }
            GeometryReader { geo in
                ScrollView(.horizontal, showsIndicators: false) {
                    HStack(alignment: .top, spacing: 12) {
                        ForEach(Self.columns, id: \.key) { column in
                            self.column(column)
                                .frame(width: geo.size.width * 0.85)
                        }
                    }
                    .modifier(ColumnTargets())
                }
                .modifier(ColumnPaging())
            }
        }
        .task(id: scenePhase) {
            guard scenePhase == .active else { return }
            while !Task.isCancelled {
                await model.refresh()
                try? await Task.sleep(nanoseconds: 5_000_000_000)
            }
        }
        .sheet(item: $openChat) { ChatView(target: $0) }
        .sheet(item: $openRecap) { RecapView(model: model, sessionID: $0.id) }
        .sheet(item: $openFile) { CardFileView(target: $0) }
        .fullScreenCover(item: $openHardware) { HardwareModeView(initialTask: $0.task, sessionId: $0.id) }
    }

    private func column(_ column: Column) -> some View {
        let items = model.sessions.filter(column.matches)
        return VStack(alignment: .leading, spacing: 8) {
            Text("\(column.label) · \(items.count)")
                .font(.system(size: 12, weight: .semibold, design: .monospaced))
                .tracking(1)
                .foregroundColor(.jarvisMuted)
            ScrollView {
                LazyVStack(spacing: 8) {
                    ForEach(items) { session in
                        Button {
                            openRecap = RecapTarget(id: session.sessionId)
                        } label: {
                            SessionCard(session: session)
                        }
                        .buttonStyle(.plain)
                        if let card = session.card, card.hasContent {
                            CardExtras(session: session, card: card, model: model, compact: true,
                                       openChat: { openChat = $0 },
                                       openFile: { openFile = $0 },
                                       openSession: { openRecap = RecapTarget(id: $0) },
                                       openHardware: { openHardware = $0 })
                        }
                    }
                    if items.isEmpty {
                        Text("nothing here")
                            .font(.footnote)
                            .foregroundColor(.jarvisMuted)
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .padding(.vertical, 8)
                    }
                }
            }
            .refreshable { await model.refresh() }
        }
    }
}

/// Snap columns into place on iOS 17+; iOS 16 scrolls freely (no API there).
private struct ColumnPaging: ViewModifier {
    func body(content: Content) -> some View {
        if #available(iOS 17.0, *) {
            content.scrollTargetBehavior(.viewAligned)
        } else {
            content
        }
    }
}

private struct ColumnTargets: ViewModifier {
    func body(content: Content) -> some View {
        if #available(iOS 17.0, *) {
            content.scrollTargetLayout()
        } else {
            content
        }
    }
}

/// Card: what it's doing (bold), device chip + project (mono purple), one
/// plain recap line (else the summary, 2 lines); radius 12 + 1 px border.
/// done → "done ✓" green, in review → "needs you" orange, attention → red,
/// a done session with done_verdict "suspect" → amber "check" instead of ✓.
struct SessionCard: View {
    let session: CentralSession

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack(alignment: .firstTextBaseline, spacing: 6) {
                RoleSprite(role: session.resolvedRole)
                    .accessibilityLabel(session.resolvedRoleLabel)
                Text(session.displayTask)
                    .font(.subheadline.weight(.semibold))
                    .foregroundColor(.jarvisText)
                    .lineLimit(2)
                Spacer(minLength: 6)
                badge
            }
            StatusLine(session: session)
            HStack(spacing: 6) {
                if let device = session.device, !device.isEmpty {
                    DeviceChip(device: device)
                }
                if let project = session.displayProject {
                    Text(project)
                        .font(.system(size: 12, design: .monospaced))
                        .foregroundColor(.centralPurple)
                        .lineLimit(1)
                }
            }
            if let note = EngineStore.upstreamNote(session.upstream) {
                Text(note).font(.caption).foregroundColor(.jarvisMuted)
            }
            if let line = session.recapPreview ?? session.summary, !line.isEmpty {
                Text(line)
                    .font(.footnote)
                    .foregroundColor(.jarvisMuted)
                    .lineLimit(2)
            }
        }
        .padding(12)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(RoundedRectangle(cornerRadius: 12).fill(Color.jarvisSurface))
        .overlay(RoundedRectangle(cornerRadius: 12).stroke(Color.white.opacity(0.08), lineWidth: 1))
        .contentShape(Rectangle())
    }

    @ViewBuilder
    private var badge: some View {
        if session.health == "attention" {
            badgeText("attention", color: .jarvisDanger)
        } else if session.state == "failed" || session.health == "failed" {
            badgeText("failed", color: .jarvisDanger)
        } else if session.phase == "done" {
            if session.doneVerdict == "suspect" {
                badgeText("done? check", color: .jarvisDanger)
            } else {
                badgeText("done ✓", color: .centralGreen)
            }
        } else if session.phase == "in_review" {
            badgeText("needs you", color: .jarvisAccent)
        }
    }

    private func badgeText(_ text: String, color: Color) -> some View {
        Text(text)
            .font(.system(size: 11, weight: .semibold, design: .monospaced))
            .foregroundColor(color)
            .lineLimit(1)
    }
}

struct DeviceChip: View {
    let device: String

    var body: some View {
        Text(device)
            .font(.system(size: 11, weight: .semibold))
            .foregroundColor(.jarvisText)
            .padding(.horizontal, 6)
            .padding(.vertical, 2)
            .background(Capsule().fill(Color.white.opacity(0.08)))
    }
}

// MARK: - Role sprites (ask 2)
//
// Ownership split (fable 2, 2026-10-16): the real art (per-role SVG + PNG
// @1x/2x/3x) is fable 2's own worktree (gateway/static/sprites/, branch
// `sprites`), not touched here. SwiftUI's AsyncImage can't decode SVG, so the
// board loads the @2x PNG — the gateway serves fable 2's real file once
// merged, or a generated placeholder (gateway/sprites.py) until then; either
// way this is just a URL to AsyncImage, no app-side rendering of the grid.
// GET /central/sprites/{role}@2x.png carries no data or secret (same as
// /central/floor), so no bearer header is needed here.

struct RoleSprite: View {
    let role: String
    @Environment(\.displayScale) private var displayScale

    /// 1/2/3 only — matches the @1x/@2x/@3x files fable 2's build_sprites.py
    /// actually produces (gateway/sprites.py's PNG fallback serves the same
    /// three). Round rather than floor/ceil so a non-integer scale still
    /// picks its closest real asset.
    private var scale: Int {
        min(3, max(1, Int(displayScale.rounded())))
    }

    var body: some View {
        AsyncImage(url: AppModel.gatewayEndpoint("/central/sprites/\(role)@\(scale)x.png")) { phase in
            switch phase {
            case .success(let image):
                image.resizable().interpolation(.none).aspectRatio(contentMode: .fit)
            default:
                // Loading, no gateway URL configured yet, or the fetch failed —
                // never a blank space, so role identity never just disappears.
                RoundedRectangle(cornerRadius: 3).fill(Color.jarvisMuted.opacity(0.3))
            }
        }
        .frame(width: 20, height: 22)
    }
}

/// Recap sheet: what the session is doing + short plain bullets ("I did…",
/// "Needs you: …"). Reads the shared SessionsModel, so the 5 s poll keeps it
/// live; "Open chat" opens the thread on top.
struct RecapView: View {
    @ObservedObject var model: SessionsModel
    let sessionID: String
    @Environment(\.dismiss) private var dismiss
    @State private var openChat: ChatTarget?
    @State private var openFile: CardFileTarget?
    @State private var openChild: RecapTarget?

    init(model: SessionsModel, sessionID: String) {
        self.model = model
        self.sessionID = sessionID
    }

    private var session: CentralSession? {
        model.sessions.first { $0.sessionId == sessionID }
    }

    var body: some View {
        NavigationView {
            ScrollView {
                VStack(alignment: .leading, spacing: 14) {
                    if let session = session {
                        Text(session.displayTask)
                            .font(.title3.weight(.semibold))
                            .foregroundColor(.jarvisText)
                        StatusLine(session: session)
                        HStack(spacing: 6) {
                            if let device = session.device, !device.isEmpty {
                                DeviceChip(device: device)
                            }
                            if let project = session.displayProject {
                                Text(project)
                                    .font(.system(size: 12, design: .monospaced))
                                    .foregroundColor(.centralPurple)
                            }
                        }
                        if let note = EngineStore.upstreamNote(session.upstream) {
                            Text(note).font(.footnote).foregroundColor(.jarvisMuted)
                        }
                        // An open card ask shows below with its buttons; don't say it twice.
                        let asking = session.card?.need.map { $0.answered == nil } ?? false
                        let bullets = (session.recap ?? []).filter { !(asking && $0.hasPrefix("Needs you")) }
                        if bullets.isEmpty {
                            Text(session.summary ?? "No recap yet.")
                                .font(.body)
                                .foregroundColor(.jarvisMuted)
                        } else {
                            ForEach(Array(bullets.enumerated()), id: \.offset) { _, line in
                                HStack(alignment: .firstTextBaseline, spacing: 8) {
                                    Text("•").foregroundColor(.jarvisMuted)
                                    Text(line)
                                        .font(.body)
                                        .foregroundColor(line.hasPrefix("Needs you") ? .jarvisAccent : .jarvisText)
                                }
                            }
                        }
                        if let card = session.card, card.hasContent {
                            CardExtras(session: session, card: card, model: model, compact: false,
                                       openChat: { openChat = $0 },
                                       openFile: { openFile = $0 },
                                       openSession: { openChild = RecapTarget(id: $0) })
                        }
                        Button {
                            openChat = ChatTarget(sessionID: session.sessionId, title: session.displayTask,
                                                  engine: session.engine, localOnly: session.localOnly == true)
                        } label: {
                            Label("Open chat", systemImage: "bubble.left.and.bubble.right")
                                .font(.headline)
                                .frame(maxWidth: .infinity, minHeight: 44)
                        }
                        .buttonStyle(.borderedProminent)
                        .padding(.top, 8)
                    } else {
                        Text("This session is gone.")
                            .foregroundColor(.jarvisMuted)
                    }
                }
                .padding(16)
                .frame(maxWidth: .infinity, alignment: .leading)
            }
            .navigationTitle("Recap")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("Close") { dismiss() }
                }
            }
        }
        .sheet(item: $openChat) { ChatView(target: $0) }
        .sheet(item: $openFile) { CardFileView(target: $0) }
        .sheet(item: $openChild) { RecapView(model: model, sessionID: $0.id) }
    }
}

struct ChatLine: Identifiable, Equatable {
    enum Role { case owner, jarvis, status, error }
    let id = UUID()
    let role: Role
    var text: String
    /// Per-message chip on owner lines: its birth label from the POST action
    /// (queued / delivered / resumed), then advanced by live SSE events to
    /// working and finally answered or needs_input.
    var chip: String?
    /// Files sent with an owner message (shown as chips above its text).
    var files: [ChatAttachment] = []
    /// Jarvis lines of a local chat: which machine answered (`gaming-pc` / `mini-pc`).
    var upstream: String? = nil
}

/// A file picked for the next message. `uploadedID` is set once the gateway
/// stored it (POST /central/attachments), so Retry re-sends the same ids
/// without uploading again.
struct ChatAttachment: Identifiable, Equatable {
    let id = UUID()
    let name: String
    let mimeType: String
    let data: Data
    /// Small thumbnail for images, made once at pick time.
    let preview: UIImage?
    var uploadedID: String?

    static let maxCount = 5
    static let maxBytes = 10 * 1024 * 1024
    static let fileTypes: [UTType] = [.image, .pdf, .plainText, .json, .commaSeparatedText]
        + [UTType(filenameExtension: "md")].compactMap { $0 }

    init(name: String, mimeType: String, data: Data) {
        self.name = name
        self.mimeType = mimeType
        self.data = data
        preview = mimeType.hasPrefix("image/") ? UIImage(data: data).map { Self.resized($0, longSide: 120) } : nil
    }

    /// A photo becomes a JPEG at most 2048 px on its long side: HEIC would not
    /// open in the session, and full-size photos blow the 10 MB cap.
    static func photo(_ data: Data, name: String = "photo.jpg") -> ChatAttachment? {
        guard let image = UIImage(data: data),
              let jpeg = resized(image, longSide: 2048).jpegData(compressionQuality: 0.8) else { return nil }
        return ChatAttachment(name: name, mimeType: "image/jpeg", data: jpeg)
    }

    /// A file from the Files picker -> attachment with the gateway's media type; nil if unsupported.
    static func file(url: URL, data: Data) -> ChatAttachment? {
        let name = url.lastPathComponent
        guard let type = UTType(filenameExtension: url.pathExtension) else { return nil }
        if type.conforms(to: .image) {
            let kept: [(UTType, String)] = [(.png, "image/png"), (.gif, "image/gif"), (.webP, "image/webp"), (.jpeg, "image/jpeg")]
            if let match = kept.first(where: { type.conforms(to: $0.0) }) {
                return ChatAttachment(name: name, mimeType: match.1, data: data)
            }
            return photo(data, name: (name as NSString).deletingPathExtension + ".jpg")
        }
        let mime: String
        if type.conforms(to: .pdf) {
            mime = "application/pdf"
        } else if type.conforms(to: .json) {
            mime = "application/json"
        } else if type.conforms(to: .commaSeparatedText) {
            mime = "text/csv"
        } else if url.pathExtension.lowercased() == "md" {
            mime = "text/markdown"
        } else if type.conforms(to: .text) {
            mime = "text/plain"
        } else {
            return nil
        }
        return ChatAttachment(name: name, mimeType: mime, data: data)
    }

    private static func resized(_ image: UIImage, longSide: CGFloat) -> UIImage {
        let scale = min(1, longSide / max(image.size.width, image.size.height, 1))
        let size = CGSize(width: image.size.width * scale, height: image.size.height * scale)
        let format = UIGraphicsImageRendererFormat()
        format.scale = 1
        return UIGraphicsImageRenderer(size: size, format: format).image { _ in
            image.draw(in: CGRect(origin: .zero, size: size))
        }
    }
}

/// One chat thread. A new thread posts to /chat (thread_id "app-<8 hex>");
/// once a session exists, messages go to /central/sessions/{id}/message. Each
/// send gets one msg_id, reused on Retry (the router is idempotent on it). The
/// SSE loop resumes with Last-Event-ID (the integer seq) and keeps listening
/// across turns (every turn ends with `done` or `error`) until a 401/403, close(), or
/// maxReconnects quiet attempts while a turn is still being answered.
@MainActor
final class ChatModel: ObservableObject {
    @Published var lines: [ChatLine] = []
    @Published var options: [String] = []
    @Published var sessionID: String?
    @Published var title: String
    @Published var isSending = false
    @Published var canRetry = false
    /// Files picked for the next message.
    @Published var attachments: [ChatAttachment] = []
    /// One-shot from the engine row: the next send detaches onto a fresh thread.
    @Published var newSession = false
    /// Engine owning sessionID ("claude" = Hub); what the picker shows while bound.
    @Published var sessionEngine: String?
    /// A local-only chat's engine id: sent on EVERY message (first send, follow-ups,
    /// Retry) whatever the picker says, never left to the gateway's memory. Cleared
    /// only when "New session" detaches onto a fresh thread.
    @Published private(set) var localEngine: String?
    /// Opened on a session whose engine we were not told (notification, floor, inbox):
    /// no send until the row is looked up, so a local chat never goes out unnamed.
    @Published private(set) var engineUnknown = false
    @Published private(set) var lookupFailed = false
    /// Why this thread takes no more sends (the server contradicted a local chat).
    @Published private(set) var sendBlock: String?
    /// The server said this thread belongs to another engine (409): the picker unlocks.
    @Published private(set) var wrongChat = false

    private(set) var threadID = "app-" + String(UUID().uuidString.prefix(8)).lowercased()
    private var pendingMsgID: String?
    /// `route` is the engine choice made when the owner sent it (nil = not made, the
    /// send was blocked): Retry reuses it and never re-reads the picker. `pick` is the
    /// picker id at the moment a send was refused: Retry refuses again if it moved.
    private var failed: (text: String, files: [ChatAttachment], ownerIndex: Int, route: Route?, pick: String?)?
    /// The running row lookup (one at a time; cancelled by a detach or close()).
    private var lookupTask: Task<Void, Never>?
    private var lookupRunning = false
    /// Wait before the one re-check of a row the list does not have yet (a new chat).
    static var lookupRecheckNanos: UInt64 = 1_000_000_000

    /// One message's engine, fixed synchronously at send time. `pick` is the picker id
    /// it came from (nil when the thread named it), so success resets only that pick.
    private struct Route {
        let engine: String?
        let pick: String?
    }
    /// Highest seq seen; nil until the first event (seq 0 is a real event).
    private var lastSeq: Int?
    /// Seq of every rendered event: a replay (fresh open of an old session, a
    /// reconnect) renders each event once, so old history shows once as history.
    private var seenSeqs: Set<Int> = []
    /// Texts /chat rendered without a seq; the stream's replay of each is skipped
    /// once (fallback for a router that sends no `seq` on /route).
    private var echoed: [String] = []
    /// A sent message is still being answered; only then do quiet reconnects count.
    private var turnActive = false
    /// Advances owner-line chips from SSE turn events (session sends only).
    private var chips = ChatChipMachine()
    /// The live loop holds an open SSE connection (cleared by whoever cancels it).
    private var streamConnected = false
    private var streamTask: Task<Void, Never>?
    /// Set by close(): no stream may start after the sheet went away.
    private var closed = false
    /// Reconnects in a row with no event before giving up.
    private static let maxReconnects = 8

    private enum StreamEnd { case unauthorized, dropped(gotEvent: Bool) }

    init(sessionID: String?, title: String, engine: String? = nil, localOnly: Bool = false) {
        self.sessionID = sessionID
        self.title = title
        self.sessionEngine = engine
        self.localEngine = (localOnly || EngineStore.isLocal(engine)) ? engine : nil
        self.engineUnknown = sessionID != nil && engine == nil
    }

    /// What the engine row is locked to (nil = the picker is live).
    var lockedEngine: String? {
        if newSession || (wrongChat && sessionID == nil) { return nil }
        if engineUnknown { return "" }  // shown as `lockedLabel`
        if sessionID == nil { return localEngine }
        return sessionEngine ?? localEngine ?? "claude"
    }

    var lockedLabel: String? {
        engineUnknown ? (lookupFailed ? "Engine unknown" : "Checking engine…") : nil
    }

    static let notListedNote = "This chat is not in the session list, so the app cannot tell which engine it uses. "
        + "Turn on New session to continue in a fresh chat, or tap Check engine again."

    /// Starts the row lookup unless one is already running ("Check engine again").
    func checkEngine() {
        guard engineUnknown, !lookupRunning else { return }
        lookupTask = Task { await resolveEngine() }
    }

    /// Looks up the row of a session opened without its engine. Until it is known,
    /// and when the lookup fails, sends stay blocked (never a guess, never Hub).
    func resolveEngine() async {
        guard engineUnknown, !lookupRunning, let sid = sessionID else { return }
        lookupRunning = true
        defer { lookupRunning = false }
        lookupFailed = false
        // a detach, close() or newer lookup while we waited: this answer is stale
        var stillWanted: Bool { !Task.isCancelled && sessionID == sid && engineUnknown }
        do {
            var row = try await Self.listedRow(sid)
            if row == nil, stillWanted {  // listed fine but not there: a new chat may lag
                try await Task.sleep(nanoseconds: Self.lookupRecheckNanos)
                if stillWanted { row = try await Self.listedRow(sid) }
            }
            guard stillWanted else { return }
            guard let row = row else {
                lookupFailed = true
                lines.append(ChatLine(role: .error, text: Self.notListedNote))
                return
            }
            if row.localOnly == true || EngineStore.isLocal(row.engine) {
                guard let engine = row.engine else { throw CentralError("local chat with no engine id") }
                localEngine = engine
            }
            sessionEngine = row.engine ?? "claude"
            engineUnknown = false
        } catch {
            guard stillWanted else { return }
            lookupFailed = true
            lines.append(ChatLine(role: .error, text: "Could not check this chat's engine: \(error.localizedDescription). Nothing was sent."))
        }
    }

    /// One row of GET /central/sessions (nil = not listed). Rows that do not decode
    /// are skipped, so one bad row never blocks the lookup.
    private static func listedRow(_ sid: String) async throws -> CentralSession? {
        struct Lossy: Decodable {
            let row: CentralSession?
            init(from decoder: Decoder) throws { row = try? CentralSession(from: decoder) }
        }
        let data = try await Central.data(Central.request("/central/sessions"))
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        return try decoder.decode([Lossy].self, from: data).lazy.compactMap(\.row).first { $0.sessionId == sid }
    }

    /// The engine for the next message, fixed now (before any upload or await).
    private func route() -> (route: Route?, blocked: String?) {
        if let block = sendBlock { return (nil, block) }
        if engineUnknown {
            return (nil, lookupFailed
                ? "This chat's engine is unknown. Turn on New session to continue in a fresh chat, or tap Check engine again."
                : "Still checking this chat's engine.")
        }
        if let local = localEngine { return (Route(engine: local, pick: nil), nil) }
        if sessionID != nil { return (Route(engine: nil, pick: nil), nil) }  // a bound cloud session names none
        let pick = UserDefaults.standard.string(forKey: "engineID") ?? EngineOption.hub.id
        // a picked engine that is down never silently becomes Hub
        let choice = EngineStore.sendChoice()
        if let blocked = choice.blocked { return (nil, blocked) }
        // set now: a failed or timed-out send, and every later message, stay local
        if EngineStore.isLocal(choice.engine) { localEngine = choice.engine }
        return (Route(engine: choice.engine, pick: pick), nil)
    }

    func addAttachment(_ file: ChatAttachment) {
        guard attachments.count < ChatAttachment.maxCount else {
            lines.append(ChatLine(role: .error, text: "up to \(ChatAttachment.maxCount) files per message"))
            return
        }
        guard file.data.count <= ChatAttachment.maxBytes else {
            lines.append(ChatLine(role: .error, text: "\(file.name) is over 10 MB"))
            return
        }
        attachments.append(file)
    }

    func removeAttachment(_ id: UUID) {
        attachments.removeAll { $0.id == id }
    }

    func send(_ raw: String) {
        let text = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty || !attachments.isEmpty, !isSending else { return }
        if newSession, sessionID != nil || localEngine != nil || sendBlock != nil || wrongChat {
            let hadSession = sessionID != nil
            // Detach onto a fresh thread: the old session keeps running on the
            // server and stays in the Sessions list; its lines stay above a divider.
            streamTask?.cancel()
            streamTask = nil
            streamConnected = false
            lookupTask?.cancel()
            lookupTask = nil
            sessionID = nil
            sessionEngine = nil
            localEngine = nil
            engineUnknown = false
            lookupFailed = false
            sendBlock = nil
            wrongChat = false
            lastSeq = nil
            seenSeqs = []
            echoed = []
            chips = ChatChipMachine()
            turnActive = false
            options = []
            if hadSession { lines.append(ChatLine(role: .status, text: "New session. The previous one stays in Sessions.")) }
            threadID = "app-" + String(UUID().uuidString.prefix(8)).lowercased()
            title = "New chat"
        }
        let files = attachments
        attachments = []
        lines.append(ChatLine(role: .owner, text: text, files: files))
        pendingMsgID = UUID().uuidString
        // Read before deliver flips it: true means a turn is already running,
        // so this message queues behind it (skip-counted dones).
        let midTurn = turnActive
        let chosen = route()
        guard let fixed = chosen.route else {
            return refuse(chosen.blocked ?? "", text: text, files: files, ownerIndex: lines.count - 1)
        }
        deliver(text, files: files, ownerIndex: lines.count - 1, midTurn: midTurn, route: fixed)
    }

    /// Resend the failed message with the SAME msg_id and the SAME engine choice
    /// (files already uploaded are not sent again).
    func retry() {
        guard let failed = failed, !isSending else { return }
        if let block = sendBlock { return refuse(block, text: failed.text, files: failed.files, ownerIndex: failed.ownerIndex) }
        let pickNow = UserDefaults.standard.string(forKey: "engineID") ?? EngineOption.hub.id
        if failed.route == nil, usesPicker, let refusedPick = failed.pick, refusedPick != pickNow {
            // the owner sent this with another pick: never resend it on the new one silently
            return refuse("The engine changed. Send again to use \(EngineStore.label(forSession: pickNow)).",
                          text: failed.text, files: failed.files, ownerIndex: failed.ownerIndex)
        }
        let chosen: (route: Route?, blocked: String?) = failed.route.map { ($0, nil) } ?? route()
        guard let fixed = chosen.route else {
            return refuse(chosen.blocked ?? "", text: failed.text, files: failed.files, ownerIndex: failed.ownerIndex)
        }
        deliver(failed.text, files: failed.files, ownerIndex: failed.ownerIndex, midTurn: false, route: fixed)
    }

    /// A send that may not go out: an error line and Retry, nothing uploaded or posted.
    private func refuse(_ reason: String, text: String, files: [ChatAttachment], ownerIndex: Int) {
        let pick = UserDefaults.standard.string(forKey: "engineID") ?? EngineOption.hub.id
        failed = (text: text, files: files, ownerIndex: ownerIndex, route: nil, pick: pick)
        canRetry = true
        lines.append(ChatLine(role: .error, text: EngineStore.errorText(reason, prefix: "send failed: ")))
        Haptics.error()
    }

    /// The next message's engine would come from the picker (an unbound, unmarked thread).
    private var usesPicker: Bool {
        sendBlock == nil && !engineUnknown && localEngine == nil && sessionID == nil
    }

    private func deliver(_ text: String, files: [ChatAttachment], ownerIndex: Int, midTurn: Bool, route: Route) {
        guard let msgID = pendingMsgID else { return }
        failed = nil
        canRetry = false
        options = []
        isSending = true
        // Set before the POST: this turn's `done` may arrive on the open stream first.
        turnActive = true
        Task {
            defer { isSending = false }
            var files = files
            do {
                for index in files.indices where files[index].uploadedID == nil {
                    files[index].uploadedID = try await Central.upload(files[index])
                }
                var body: [String: Any] = ["msg_id": msgID, "text": text]
                let ids = files.compactMap(\.uploadedID)
                if !ids.isEmpty { body["attachments"] = ids }
                if let engine = route.engine { body["engine"] = engine }
                if let sid = sessionID {
                    let obj = try await Central.json(Central.request(
                        "/central/sessions/\(sid)/message", method: "POST", json: body
                    ))
                    lines[ownerIndex].chip = obj["action"] as? String
                    chips.track(
                        lineIndex: ownerIndex, action: obj["action"] as? String ?? "",
                        sentMidTurn: midTurn
                    )
                } else {
                    body["thread_id"] = threadID
                    if newSession { body["new_session"] = true }
                    let obj = try await Central.json(Central.request(
                        "/chat", method: "POST", json: body, timeout: 45
                    ))
                    apply(route: obj, ownerIndex: ownerIndex)
                    newSession = false
                    // engine pick is one-shot too (also when the sheet closed mid-send)
                    EngineStore.resetAfterReply(ifStill: route.pick, reply: obj)
                }
                pendingMsgID = nil
                Haptics.success()
                wakeStream()
            } catch {
                turnActive = false
                failed = (text: text, files: files, ownerIndex: ownerIndex, route: route, pick: route.pick)
                canRetry = true
                let message = error.localizedDescription
                // not this engine's chat: unlock the picker, keep the server's words, resend nothing
                if message.hasPrefix("This chat belongs to") && sessionID == nil {
                    wrongChat = true
                    localEngine = nil
                }
                lines.append(ChatLine(role: .error, text: EngineStore.errorText(message, prefix: "send failed: ")))
                Haptics.error()
            }
        }
    }

    private func apply(route obj: [String: Any], ownerIndex: Int) {
        let action = obj["action"] as? String
        lines[ownerIndex].chip = action
        if let sid = obj["session_id"] as? String, !sid.isEmpty { sessionID = sid }
        if let title = obj["title"] as? String, !title.isEmpty { self.title = title }
        let upstream = obj["upstream"] as? String
        let engine = obj["engine"] as? String
        let contradicted = localEngine != nil && EngineStore.isKnownCloud(engine)
        if contradicted {
            // fail closed: the server put a local chat on a cloud engine; no more sends here
            sendBlock = "This chat was not answered by the local model. Start a new session."
            localEngine = nil
        }
        defer { if contradicted { lines.append(ChatLine(role: .error, text: sendBlock ?? "")) } }
        if let engine = engine {
            sessionEngine = engine
            // `upstream` proves local only for an engine that is not a known cloud one
            if localEngine == nil, sendBlock == nil, !EngineStore.isKnownCloud(engine),
               upstream != nil || EngineStore.isLocal(engine) { localEngine = engine }
        } else if let local = localEngine {
            sessionEngine = local  // the locked chip never says Hub on a local chat
        }
        // The stream replays this turn's reply: mark its seq rendered and resume after it.
        let seq = obj["seq"] as? Int
        if let seq = seq {
            seenSeqs.insert(seq)
            lastSeq = max(lastSeq ?? seq, seq)
        }
        if let reply = obj["reply"] as? String, !reply.isEmpty {
            lines.append(ChatLine(role: .jarvis, text: reply, upstream: upstream))
            if seq == nil { echoed.append(reply) }
        }
        if action == "needs_input" {
            if let prompt = obj["prompt"] as? String, !prompt.isEmpty {
                lines.append(ChatLine(role: .jarvis, text: prompt))
                if seq == nil { echoed.append(prompt) }
            }
            options = obj["options"] as? [String] ?? []
        }
    }

    /// The sheet appeared: allow streaming again and start it.
    func open() {
        closed = false
        startStream()
        checkEngine()
    }

    func startStream() {
        guard !closed, streamTask == nil, let sid = sessionID else { return }
        streamTask = Task { [weak self] in
            var delay: UInt64 = 1
            var quietAttempts = 0
            while !Task.isCancelled {
                guard let end = await self?.streamOnce(sid) else { return }
                guard case .dropped(let gotEvent) = end else {
                    self?.streamEnded()
                    return
                }
                // Only a connection that delivered something resets the backoff.
                if gotEvent {
                    delay = 1
                    quietAttempts = 0
                }
                // Between turns a quiet stream is normal: keep listening, never give up.
                if self?.turnActive == true {
                    quietAttempts += 1
                } else {
                    quietAttempts = 0
                }
                if quietAttempts >= ChatModel.maxReconnects {
                    self?.lines.append(ChatLine(role: .error, text: "live updates lost, reopen the chat"))
                    self?.streamEnded()
                    return
                }
                try? await Task.sleep(nanoseconds: delay * 1_000_000_000)
                delay = min(delay * 2, 30)
            }
        }
    }

    /// After a send: a loop asleep between reconnects would show the new turn
    /// late, so replace it with a fresh one. An open connection is kept.
    private func wakeStream() {
        guard !streamConnected else { return }
        streamTask?.cancel()
        streamTask = nil
        startStream()
    }

    /// The loop ended on its own; a later send may start a new one.
    /// A cancelled loop leaves streamTask alone (close() or a newer loop owns it).
    private func streamEnded() {
        if !Task.isCancelled { streamTask = nil }
    }

    func close() {
        closed = true
        lookupTask?.cancel()
        lookupTask = nil
        streamTask?.cancel()
        streamTask = nil
        streamConnected = false
    }

    func stop() {
        guard let sid = sessionID else { return }
        Task {
            do {
                _ = try await Central.json(Central.request("/central/sessions/\(sid)/stop", method: "POST"))
                lines.append(ChatLine(role: .status, text: "stopped"))
            } catch {
                lines.append(ChatLine(role: .error, text: "stop failed: \(error.localizedDescription)"))
            }
        }
    }

    /// One SSE connection. `bytes.lines` drops blank lines, so an event is
    /// dispatched on its `data:` line (the contract sends one-line JSON);
    /// the preceding `id:` becomes Last-Event-ID for the next reconnect.
    private func streamOnce(_ sid: String) async -> StreamEnd {
        var gotEvent = false
        // A cancelled loop leaves the flag to close()/wakeStream(), which reset it.
        defer { if !Task.isCancelled { streamConnected = false } }
        do {
            var request = try Central.request("/central/sessions/\(sid)/events", timeout: 660)
            request.setValue("text/event-stream", forHTTPHeaderField: "Accept")
            // Integer only: the gateway drops any non-numeric Last-Event-ID anyway.
            if let last = lastSeq { request.setValue(String(last), forHTTPHeaderField: "Last-Event-ID") }
            let (bytes, response) = try await URLSession.shared.bytes(for: request)
            if let http = response as? HTTPURLResponse, http.statusCode == 401 || http.statusCode == 403 {
                lines.append(ChatLine(role: .error, text: "unauthorized, check the token in Settings"))
                return .unauthorized
            }
            try Central.check(response, data: nil)
            streamConnected = true
            var eventID: String?
            for try await line in bytes.lines {
                if line.hasPrefix("id:") {
                    eventID = line.dropFirst(3).trimmingCharacters(in: .whitespaces)
                } else if line.hasPrefix("data:") {
                    gotEvent = true
                    handle(String(line.dropFirst(5)).trimmingCharacters(in: .whitespaces), id: eventID)
                    eventID = nil
                }
            }
        } catch {
            // Network drop, timeout or cancel: the caller decides whether to retry.
        }
        return .dropped(gotEvent: gotEvent)
    }

    /// Applies one event; junk and already-rendered seqs are ignored.
    private func handle(_ payload: String, id: String?) {
        guard let data = payload.data(using: .utf8),
              let event = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else { return }
        // Replays are dropped by seq; the SSE `id:` fills in a missing seq.
        if let seq = event["seq"] as? Int ?? id.flatMap({ Int($0) }) {
            guard seenSeqs.insert(seq).inserted else { return }
            lastSeq = max(lastSeq ?? seq, seq)
        }
        let type = event["type"] as? String
        // Option buttons only live while the session is waiting on them.
        if type != "needs_input" { options = [] }
        let text = event["text"] as? String ?? ""
        let upstream = event["upstream"] as? String
        switch type {
        case "text":
            showReply(text, upstream: upstream)
        case "status":
            if !text.isEmpty { lines.append(ChatLine(role: .status, text: text)) }
        case "needs_input":
            let prompt = event["prompt"] as? String ?? text
            if !prompt.isEmpty, !alreadyShown(prompt) { lines.append(ChatLine(role: .jarvis, text: prompt)) }
            options = event["options"] as? [String] ?? []
        case "error":
            // Terminal for the turn: show it once, then idle like after `done`
            // (no quiet-reconnect countdown for a turn that already failed).
            turnActive = false
            lines.append(ChatLine(role: .error, text: text.isEmpty ? "session error" : text))
            echoed = []
        case "done":
            turnActive = false
            showReply(text, upstream: upstream)
            echoed = []
        default:
            break
        }
        // Advance owner-line chips from the turn this event belongs to. With
        // nothing tracked (fresh open replaying history, /chat threads) this
        // is a no-op.
        let chipEvent: ChatChipMachine.Event?
        switch type {
        case "text", "status": chipEvent = .activity
        case "needs_input": chipEvent = .turnNeedsInput
        case "done": chipEvent = .turnDone
        case "error": chipEvent = .turnError
        default: chipEvent = nil
        }
        if let chipEvent = chipEvent {
            for change in chips.apply(chipEvent) {
                lines[change.lineIndex].chip = change.chip
            }
        }
    }

    /// A reply line; if /chat already showed it, the stream's `upstream` still tags that line.
    private func showReply(_ text: String, upstream: String?) {
        guard !text.isEmpty else { return }
        if !alreadyShown(text) {
            lines.append(ChatLine(role: .jarvis, text: text, upstream: upstream))
        } else if let upstream = upstream,
                  let index = lines.lastIndex(where: { $0.role == .jarvis && $0.text == text && $0.upstream == nil }) {
            lines[index].upstream = upstream
        }
    }

    /// True once for a text /chat already rendered; that copy is then forgotten.
    private func alreadyShown(_ text: String) -> Bool {
        guard let index = echoed.firstIndex(of: text) else { return false }
        echoed.remove(at: index)
        return true
    }
}

/// Chat thread sheet: messages with a per-message action chip, needs_input
/// option buttons, Retry on a failed send, Stop for a live session.
struct ChatView: View {
    @StateObject private var model: ChatModel
    @Environment(\.dismiss) private var dismiss
    @State private var draft = ""
    @State private var showPhotos = false
    @State private var showFiles = false
    @FocusState private var draftFocused: Bool
    @AppStorage("engineID") private var engineID = "hub"

    private let startsWithDraft: Bool

    init(target: ChatTarget) {
        _model = StateObject(wrappedValue: ChatModel(sessionID: target.sessionID, title: target.title,
                                                     engine: target.engine, localOnly: target.localOnly))
        _draft = State(initialValue: target.draft)
        startsWithDraft = !target.draft.isEmpty
    }

    var body: some View {
        VStack(spacing: 12) {
            header
            ScrollViewReader { proxy in
                ScrollView {
                    LazyVStack(alignment: .leading, spacing: 10) {
                        ForEach(model.lines) { line in
                            lineView(line).id(line.id)
                        }
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                }
                .onChange(of: model.lines.count) { _ in
                    if let last = model.lines.last?.id {
                        withAnimation(.easeOut(duration: 0.2)) { proxy.scrollTo(last, anchor: .bottom) }
                    }
                }
            }
            if !model.options.isEmpty {
                ScrollView(.horizontal, showsIndicators: false) {
                    HStack(spacing: 8) {
                        ForEach(model.options, id: \.self) { option in
                            Button { model.send(option) } label: { pill(option) }
                                .disabled(model.isSending)
                        }
                    }
                }
            }
            if model.canRetry {
                Button { model.retry() } label: { pill("Retry") }
                    .disabled(model.isSending)
                    .frame(maxWidth: .infinity, alignment: .leading)
            }
            if model.lookupFailed {
                Button { model.checkEngine() } label: { pill("Check engine again") }
                    .frame(maxWidth: .infinity, alignment: .leading)
            }
            if !model.attachments.isEmpty {
                ScrollView(.horizontal, showsIndicators: false) {
                    HStack(spacing: 8) {
                        ForEach(model.attachments) { file in
                            AttachmentChip(file: file) { model.removeAttachment(file.id) }
                        }
                    }
                }
            }
            inputRow
            // a local chat stays locked to its engine even before the router bound a session;
            // no pick changes while a send is on its way
            EnginePickerRow(engineID: $engineID, newSession: $model.newSession,
                            lockedEngine: model.lockedEngine,
                            lockedLocalOnly: model.localEngine != nil, lockedLabel: model.lockedLabel)
                .disabled(model.isSending)
        }
        .padding(16)
        .background(Color.jarvisBackground.ignoresSafeArea())
        .preferredColorScheme(.dark)
        .onAppear {
            model.open()
            if startsWithDraft { draftFocused = true }
        }
        .onDisappear { model.close() }
        .attachmentPickers(photos: $showPhotos, files: $showFiles,
                           count: { model.attachments.count },
                           add: { model.addAttachment($0) },
                           error: { model.lines.append(ChatLine(role: .error, text: $0)) })
    }

    private var header: some View {
        HStack(spacing: 12) {
            VStack(alignment: .leading, spacing: 2) {
                Text(model.title)
                    .font(.headline)
                    .foregroundColor(.jarvisText)
                    .lineLimit(1)
                Text(model.sessionID ?? model.threadID)
                    .font(.system(size: 11, design: .monospaced))
                    .foregroundColor(.jarvisMuted)
                    .lineLimit(1)
            }
            Spacer()
            if model.sessionID != nil {
                Button("Stop") { model.stop() }
                    .font(.body.weight(.medium))
                    .foregroundColor(.jarvisDanger)
                    .frame(minHeight: 44)
            }
            Button("Done") { dismiss() }
                .font(.body.weight(.medium))
                .foregroundColor(.jarvisAccent)
                .frame(minHeight: 44)
        }
    }

    @ViewBuilder
    private func lineView(_ line: ChatLine) -> some View {
        switch line.role {
        case .owner:
            VStack(alignment: .leading, spacing: 4) {
                if !line.files.isEmpty {
                    ScrollView(.horizontal, showsIndicators: false) {
                        HStack(spacing: 8) {
                            ForEach(line.files) { AttachmentChip(file: $0) }
                        }
                    }
                }
                if !line.text.isEmpty {
                    Text(line.text)
                        .font(.body)
                        .foregroundColor(.jarvisMuted)
                        .textSelection(.enabled)
                }
                if let chip = line.chip {
                    Text(chip.replacingOccurrences(of: "_", with: " "))
                        .font(.system(size: 11, weight: .medium, design: .monospaced))
                        .foregroundColor(.jarvisMuted)
                        .padding(.horizontal, 8)
                        .padding(.vertical, 3)
                        .background(Capsule().fill(Color.jarvisSurface))
                }
            }
        case .jarvis:
            VStack(alignment: .leading, spacing: 4) {
                MarkdownText(text: line.text)
                    .font(.body)
                    .foregroundColor(.jarvisText)
                    .textSelection(.enabled)
                if let note = EngineStore.upstreamNote(line.upstream) {
                    Text(note).font(.caption).foregroundColor(.jarvisMuted)
                }
            }
        case .status:
            Text(line.text)
                .font(.system(size: 12, design: .monospaced))
                .foregroundColor(.jarvisMuted)
        case .error:
            Text(line.text)
                .font(.footnote)
                .foregroundColor(.jarvisDanger)
        }
    }

    private func pill(_ text: String) -> some View {
        Text(text)
            .font(.subheadline)
            .foregroundColor(.jarvisText)
            .lineLimit(1)
            .padding(.horizontal, 16)
            .frame(minHeight: 44)
            .background(RoundedRectangle(cornerRadius: jarvisRadius).fill(Color.jarvisSurface))
    }

    private var inputRow: some View {
        HStack(alignment: .bottom, spacing: 8) {
            Menu {
                Button { showPhotos = true } label: { Label("Photo Library", systemImage: "photo.on.rectangle") }
                Button { showFiles = true } label: { Label("Files", systemImage: "doc") }
            } label: {
                Image(systemName: "paperclip")
                    .font(.system(size: 22))
                    .foregroundColor(.jarvisAccent)
                    .frame(width: 44, height: 44)
                    .contentShape(Rectangle())
            }
            .disabled(model.isSending || model.attachments.count >= ChatAttachment.maxCount)
            .accessibilityLabel("Attach")
            // Vertical axis: long text wraps onto new lines (up to 6, then it scrolls);
            // Return adds a line break, the arrow button sends.
            TextField("message…", text: $draft, prompt: Text("message…").foregroundColor(.jarvisMuted), axis: .vertical)
                .lineLimit(1...6)
                .fixedSize(horizontal: false, vertical: true)
                .focused($draftFocused)
                .font(.body)
                .foregroundColor(.jarvisText)
                .padding(.horizontal, 16)
                .padding(.vertical, 11)
                .frame(minHeight: 44)
                .background(RoundedRectangle(cornerRadius: jarvisRadius).fill(Color.jarvisSurface))
            Button(action: sendDraft) {
                Group {
                    if model.isSending {
                        ProgressView().tint(.jarvisAccent)
                    } else {
                        Image(systemName: "arrow.up.circle.fill")
                            .font(.system(size: 30))
                            .foregroundColor(.jarvisAccent)
                    }
                }
                .frame(width: 44, height: 44)
                .contentShape(Rectangle())
            }
            .disabled(model.isSending)
            .accessibilityLabel("Send")
        }
    }

    private func sendDraft() {
        let empty = draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
        guard !model.isSending, !empty || !model.attachments.isEmpty else { return }
        model.send(draft)
        draft = ""
        draftFocused = false  // drop the keyboard once the message is sent
    }
}

/// Photo Library + Files pickers shared by the chat sheet and the Home prompt:
/// photos become JPEGs, files keep their type; problems go to `error`.
private struct AttachmentPickers: ViewModifier {
    @Binding var photos: Bool
    @Binding var files: Bool
    let count: () -> Int
    let add: (ChatAttachment) -> Void
    let error: (String) -> Void
    @State private var photoItems: [PhotosPickerItem] = []

    func body(content: Content) -> some View {
        content
            .photosPicker(isPresented: $photos, selection: $photoItems,
                          maxSelectionCount: ChatAttachment.maxCount, matching: .images)
            .onChange(of: photoItems) { items in
                guard !items.isEmpty else { return }
                photoItems = []
                Task { @MainActor in
                    for item in items {
                        let name = "photo-\(count() + 1).jpg"
                        if let data = try? await item.loadTransferable(type: Data.self),
                           let file = ChatAttachment.photo(data, name: name) {
                            add(file)
                        } else {
                            error("could not load that photo")
                        }
                    }
                }
            }
            .fileImporter(isPresented: $files, allowedContentTypes: ChatAttachment.fileTypes,
                          allowsMultipleSelection: true) { result in
                guard case .success(let urls) = result else { return }
                for url in urls {
                    let scoped = url.startAccessingSecurityScopedResource()
                    defer { if scoped { url.stopAccessingSecurityScopedResource() } }
                    // Check the size first so a huge file is never read into memory.
                    if let size = try? url.resourceValues(forKeys: [.fileSizeKey]).fileSize, size > ChatAttachment.maxBytes {
                        error("\(url.lastPathComponent) is over 10 MB")
                        continue
                    }
                    if let data = try? Data(contentsOf: url), let file = ChatAttachment.file(url: url, data: data) {
                        add(file)
                    } else {
                        error("\(url.lastPathComponent): file type not supported")
                    }
                }
            }
    }
}

extension View {
    func attachmentPickers(photos: Binding<Bool>, files: Binding<Bool>, count: @escaping () -> Int,
                           add: @escaping (ChatAttachment) -> Void,
                           error: @escaping (String) -> Void) -> some View {
        modifier(AttachmentPickers(photos: photos, files: files, count: count, add: add, error: error))
    }
}

/// A picked or sent file: thumbnail for images, doc icon + name otherwise;
/// an ✕ when it can still be removed.
struct AttachmentChip: View {
    let file: ChatAttachment
    var onRemove: (() -> Void)?

    var body: some View {
        HStack(spacing: 6) {
            if let preview = file.preview {
                Image(uiImage: preview)
                    .resizable()
                    .aspectRatio(contentMode: .fill)
                    .frame(width: 36, height: 36)
                    .clipShape(RoundedRectangle(cornerRadius: 6))
            } else {
                Image(systemName: file.mimeType == "application/pdf" ? "doc.richtext" : "doc.text")
                    .font(.system(size: 18))
                    .foregroundColor(.jarvisAccent)
                    .frame(width: 36, height: 36)
            }
            Text(file.name)
                .font(.footnote)
                .foregroundColor(.jarvisText)
                .lineLimit(1)
                .frame(maxWidth: 120, alignment: .leading)
            if let onRemove = onRemove {
                Button(action: onRemove) {
                    Image(systemName: "xmark.circle.fill")
                        .foregroundColor(.jarvisMuted)
                        .frame(width: 32, height: 44)
                        .contentShape(Rectangle())
                }
                .accessibilityLabel("Remove \(file.name)")
            }
        }
        .padding(.leading, 4)
        .padding(.trailing, onRemove == nil ? 10 : 0)
        .frame(minHeight: 44)
        .background(RoundedRectangle(cornerRadius: 10).fill(Color.jarvisSurface))
    }
}

/// A Jarvis reply rendered as markdown: ChatMarkdown splits the blocks
/// (headings, bullets, numbered items, code fences, rules, tables) and each block's
/// inline marks (**bold**, *italic*, `code`, links) go through
/// AttributedString's inline parser, so no raw `**` shows in the chat.
struct MarkdownText: View {
    let text: String

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            ForEach(Array(ChatMarkdown.blocks(text).enumerated()), id: \.offset) { _, block in
                blockView(block)
            }
        }
    }

    @ViewBuilder
    private func blockView(_ block: ChatMarkdown.Block) -> some View {
        switch block {
        case .paragraph(let line):
            Text(Self.inline(line))
        case .heading(let line):
            Text(Self.inline(line)).font(.headline)
        case .bullet(let line):
            HStack(alignment: .firstTextBaseline, spacing: 8) {
                Text("•").foregroundColor(.jarvisMuted)
                Text(Self.inline(line))
            }
        case .numbered(let marker, let line):
            HStack(alignment: .firstTextBaseline, spacing: 6) {
                Text(marker).foregroundColor(.jarvisMuted).monospacedDigit()
                Text(Self.inline(line))
            }
        case .code(let code):
            ScrollView(.horizontal, showsIndicators: false) {
                Text(code)
                    .font(.system(.footnote, design: .monospaced))
                    .padding(10)
            }
            .background(RoundedRectangle(cornerRadius: 8).fill(Color.jarvisSurface))
        case .rule:
            Rectangle().fill(Color.jarvisMuted.opacity(0.4)).frame(height: 1)
        case .table(let header, let rows):
            // Columns are capped so long cells wrap; wide tables scroll sideways.
            // Each column gets a fixed width (see columnWidths) and each cell its full
            // height, so long cells wrap onto more lines instead of ending in "...".
            let widths = Self.columnWidths(header: header, rows: rows)
            ScrollView(.horizontal, showsIndicators: false) {
                Grid(alignment: .topLeading, horizontalSpacing: 12, verticalSpacing: 8) {
                    GridRow {
                        ForEach(Array(header.enumerated()), id: \.offset) { i, cell in
                            Text(Self.inline(cell)).font(.subheadline.bold())
                                .fixedSize(horizontal: false, vertical: true)
                                .frame(width: widths[i], alignment: .leading)
                        }
                    }
                    ForEach(Array(rows.enumerated()), id: \.offset) { _, row in
                        Divider().gridCellUnsizedAxes(.horizontal)
                        GridRow {
                            ForEach(Array(row.enumerated()), id: \.offset) { i, cell in
                                Text(Self.inline(cell)).font(.subheadline)
                                    .fixedSize(horizontal: false, vertical: true)
                                    .frame(width: widths[min(i, widths.count - 1)], alignment: .leading)
                            }
                        }
                    }
                }
                .padding(10)
            }
            .background(RoundedRectangle(cornerRadius: 8).fill(Color.jarvisSurface))
        }
    }

    /// Column width = its widest cell on one line, capped at 240pt so long cells wrap.
    /// A fixed width is needed: the sideways ScrollView measures its height with no width
    /// proposal, so a maxWidth-only cell measured one line tall and the rest was cut off.
    static func columnWidths(header: [String], rows: [[String]]) -> [CGFloat] {
        let body = UIFont.preferredFont(forTextStyle: .subheadline)
        let bold = UIFont(descriptor: body.fontDescriptor.withSymbolicTraits(.traitBold) ?? body.fontDescriptor, size: 0)
        func width(_ cell: String, _ font: UIFont) -> CGFloat {
            let plain = String(inline(cell).characters) as NSString
            return ceil(plain.size(withAttributes: [.font: font]).width) + 1
        }
        return header.indices.map { i in
            let cells = [width(header[i], bold)] + rows.compactMap { i < $0.count ? width($0[i], body) : nil }
            return min(240, cells.max() ?? 0)
        }
    }

    /// Inline markdown -> styled text; anything the parser rejects shows as plain text.
    static func inline(_ line: String) -> AttributedString {
        let options = AttributedString.MarkdownParsingOptions(interpretedSyntax: .inlineOnlyPreservingWhitespace)
        return (try? AttributedString(markdown: line, options: options)) ?? AttributedString(line)
    }
}

/// Floor: the gateway's /central/floor page (the Agency Floor) in its own
/// WKWebView. The page holds no data; it fetches /central/* itself with the
/// bearer injected below as `window.__JARVIS` (never in a URL or storage).
/// "Open chat" in its side sheet posts `{type:"openChat", session_id, title}`
/// to the `jarvis` handler. A 404 means the gateway predates the page.
struct FloorView: View {
    var onOpenChat: (ChatTarget) -> Void = { _ in }
    @State private var comingSoon = false

    var body: some View {
        if !comingSoon, let request = Self.pageRequest() {
            FloorWebView(request: request, onNotFound: { comingSoon = true }, onOpenChat: onOpenChat)
                .clipShape(RoundedRectangle(cornerRadius: jarvisRadius))
        } else {
            Text(comingSoon ? "Floor coming soon" : "set gateway in settings")
                .font(.body)
                .foregroundColor(.jarvisMuted)
                .frame(maxWidth: .infinity, maxHeight: .infinity)
        }
    }

    /// The page itself is public and holds no data: load it without the bearer,
    /// which only reaches the page's own /central/* fetches via `window.__JARVIS`.
    private static func pageRequest() -> URLRequest? {
        guard var request = try? Central.request("/central/floor") else { return nil }
        request.setValue(nil, forHTTPHeaderField: "Authorization")
        return request
    }
}

private struct FloorWebView: UIViewRepresentable {
    let request: URLRequest
    let onNotFound: () -> Void
    let onOpenChat: (ChatTarget) -> Void

    static let handlerName = "jarvis"

    func makeCoordinator() -> Coordinator {
        Coordinator(origin: request.url, onNotFound: onNotFound, onOpenChat: onOpenChat)
    }

    func makeUIView(context: Context) -> WKWebView {
        let config = WKWebViewConfiguration()
        let controller = WKUserContentController()
        controller.addUserScript(WKUserScript(source: Self.bootstrap(), injectionTime: .atDocumentStart,
                                              forMainFrameOnly: true))
        // The controller retains its handler; the proxy keeps that a weak ref (no cycle).
        controller.add(WeakScriptHandler(context.coordinator), name: Self.handlerName)
        config.userContentController = controller
        config.websiteDataStore = .nonPersistent()
        let view = WKWebView(frame: .zero, configuration: config)
        view.isOpaque = false
        view.backgroundColor = UIColor(Color.jarvisBackground)
        view.navigationDelegate = context.coordinator
        view.load(request)
        return view
    }

    func updateUIView(_ uiView: WKWebView, context: Context) {
        context.coordinator.onOpenChat = onOpenChat
    }

    static func dismantleUIView(_ uiView: WKWebView, coordinator: Coordinator) {
        uiView.configuration.userContentController.removeScriptMessageHandler(forName: handlerName)
        uiView.configuration.userContentController.removeAllUserScripts()
    }

    /// `window.__JARVIS = {token, base}` as a JSON literal (escaped by JSONSerialization).
    static func bootstrap() -> String {
        let payload: [String: String] = ["token": AppSettings.token, "base": ""]
        let json = (try? JSONSerialization.data(withJSONObject: payload))
            .flatMap { String(data: $0, encoding: .utf8) } ?? "{}"
        return "window.__JARVIS = Object.freeze(\(json));"
    }

    final class Coordinator: NSObject, WKNavigationDelegate, WKScriptMessageHandler {
        let origin: URL?
        let onNotFound: () -> Void
        var onOpenChat: (ChatTarget) -> Void

        init(origin: URL?, onNotFound: @escaping () -> Void, onOpenChat: @escaping (ChatTarget) -> Void) {
            self.origin = origin
            self.onNotFound = onNotFound
            self.onOpenChat = onOpenChat
        }

        /// The bearer is injected into every main-frame page, so stay on the gateway origin.
        func webView(_ webView: WKWebView, decidePolicyFor navigationAction: WKNavigationAction,
                     decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
            let url = navigationAction.request.url
            let same = url?.scheme == origin?.scheme && url?.host == origin?.host && url?.port == origin?.port
            decisionHandler(same ? .allow : .cancel)
        }

        func webView(_ webView: WKWebView, decidePolicyFor navigationResponse: WKNavigationResponse,
                     decisionHandler: @escaping (WKNavigationResponsePolicy) -> Void) {
            if navigationResponse.isForMainFrame,
               let http = navigationResponse.response as? HTTPURLResponse, http.statusCode == 404 {
                decisionHandler(.cancel)
                DispatchQueue.main.async { self.onNotFound() }
                return
            }
            decisionHandler(.allow)
        }

        func userContentController(_ userContentController: WKUserContentController,
                                   didReceive message: WKScriptMessage) {
            guard message.frameInfo.isMainFrame,
                  let body = message.body as? [String: Any],
                  body["type"] as? String == "openChat",
                  let sid = body["session_id"] as? String,
                  sid.range(of: "^[A-Za-z0-9-]{1,64}$", options: .regularExpression) != nil
            else { return }
            let title = (body["title"] as? String).map { String($0.prefix(80)) } ?? "Chat"
            onOpenChat(ChatTarget(sessionID: sid, title: title))
        }
    }
}

/// Forwards script messages to a weakly held handler so the user content
/// controller (which retains its handlers) does not keep the coordinator alive.
private final class WeakScriptHandler: NSObject, WKScriptMessageHandler {
    weak var target: WKScriptMessageHandler?
    init(_ target: WKScriptMessageHandler) { self.target = target }

    func userContentController(_ userContentController: WKUserContentController,
                               didReceive message: WKScriptMessage) {
        target?.userContentController(userContentController, didReceive: message)
    }
}

// MARK: - Session cards (gateway/cards.py, owner ask 2026-10-21)
//
// A session declares what it needs with `jarvis-card` on the box; the gateway
// adds it to every /central/sessions row as `card`. The board shows a compact
// block under the card, the Recap the full one: the ask with buttons that fit
// it, files (markdown/PDF/image), links, child sessions and the owner's last
// message with its delivery status.

struct CardInfo: Decodable, Equatable {
    struct Answered: Decodable, Equatable {
        let answer: String?
        let text: String?
        let at: String?
    }

    struct Need: Decodable, Equatable {
        let id: String
        let kind: String
        let question: String
        let options: [String]?
        let items: [String]?
        let fileId: String?
        let at: String?
        let answered: Answered?
    }

    struct File: Decodable, Equatable, Identifiable {
        let id: String
        let name: String?
        let title: String?
        let type: String?
        let view: String?
        let size: Int?

        var label: String { title ?? name ?? "File" }
        var icon: String {
            switch view {
            case "pdf": return "doc.richtext"
            case "image": return "photo"
            case "markdown": return "doc.text"
            default: return "doc.plaintext"
            }
        }
    }

    struct Link: Decodable, Equatable {
        let url: String
        let title: String?
    }

    struct Child: Decodable, Equatable, Identifiable {
        let sessionId: String
        let what: String?
        let title: String?
        let phase: String?
        let health: String?
        let onBoard: Bool?

        var id: String { sessionId }
    }

    struct Parent: Decodable, Equatable {
        let sessionId: String
        let title: String?
        let onBoard: Bool?
    }

    struct Receipt: Decodable, Equatable {
        let text: String
        let at: String?
        let status: String

        /// sent -> received (or queued behind the current step) -> being worked on -> answered.
        var label: (text: String, icon: String, color: Color) {
            switch status {
            case "sent": return ("Sending", "paperplane", .jarvisMuted)
            case "queued": return ("Received, after the current step", "tray.full", .jarvisMuted)
            case "working": return ("Being worked on", "gearshape", .centralGreen)
            case "answered": return ("Answered", "checkmark.circle", .centralGreen)
            case "failed": return ("Not delivered, send again", "exclamationmark.triangle", .jarvisDanger)
            default: return ("Received", "checkmark", .jarvisText)
            }
        }
    }

    /// Live step progress (`card.steps`, gateway/cards.py): the named steps a
    /// task walks through, which one is active now, and whether the whole
    /// session is done. Absent or null for cards without steps.
    struct Steps: Decodable, Equatable {
        struct Item: Decodable, Equatable {
            let name: String
            let status: String
            let detail: String?
        }

        let items: [Item]
        let current: Int
        let total: Int
        let active: String?
        let finished: Bool
        let sessionDone: Bool?
        let updatedAt: String?

        /// The first still-open step, shown as "Next:" when nothing is active.
        var nextName: String {
            items.first { $0.status == "todo" }?.name ?? ""
        }

        /// The step running now; nil when none is (the gateway's `active` then names the next todo).
        var activeName: String? {
            items.first { $0.status == "active" }?.name
        }

        /// VoiceOver text for the collapsed row.
        var accessibilityLabel: String {
            if finished { return "All \(total) steps done" }
            if let name = activeName { return "Step \(current) of \(total): \(name)" }
            return "\(current) of \(total) done, next: \(nextName)"
        }
    }

    let need: Need?
    let files: [File]?
    let links: [Link]?
    let children: [Child]?
    let parent: Parent?
    let receipt: Receipt?
    let doing: String?
    let steps: Steps?

    var hasContent: Bool {
        need != nil || !(files ?? []).isEmpty || !(links ?? []).isEmpty
            || !(children ?? []).isEmpty || parent != nil || receipt != nil
            || !(steps?.items ?? []).isEmpty
    }

    /// The buttons a session's ask gets; nil label = opens the chat composer instead.
    static func buttons(for need: Need) -> [(label: String, sends: Bool)] {
        switch need.kind {
        case "approve": return [("Approve", true), ("Revise", false)]
        case "preview": return [("Looks good", true), ("Change it", false)]
        case "yesno": return [("Yes", true), ("No", true)]
        case "choice": return (need.options ?? []).map { (label: $0, sends: true) } + [(label: "Something else", sends: false)]
        case "checklist": return [("Send results", true), ("Add a note", false)]
        case "hardware": return [("Open in Hardware Mode", false), ("Reply", false)]
        case "mac": return [("Free", true), ("Message", false)]  // Message opens a field on the card
        default: return [("OK", true), ("Reply", false)]
        }
    }
}

/// Step progress on a session card (`card.steps`): one collapsed row
/// ("3/4  Render hook video") with a thin progress bar; tapping opens the
/// full step list. Done sessions fade back so the live card stands out.
struct StepsView: View {
    let steps: CardInfo.Steps
    let compact: Bool
    @State private var expanded: Bool
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    /// `expanded` seeds the initial fold state; later card refreshes keep it.
    init(steps: CardInfo.Steps, compact: Bool, expanded: Bool = false) {
        self.steps = steps
        self.compact = compact
        _expanded = State(initialValue: expanded)
    }

    /// Bar fill as 0...1; the whole track goes green when the session finished.
    private var fraction: Double {
        steps.finished ? 1 : min(1, max(0, Double(steps.current) / Double(max(1, steps.total))))
    }

    private var headline: String {
        if steps.finished { return "All steps done" }
        return steps.activeName ?? "Next: \(steps.nextName)"
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            Button {
                expanded.toggle()
            } label: {
                HStack(spacing: 6) {
                    Text("\(steps.current)/\(steps.total)")
                        .font(.subheadline.weight(.semibold).monospacedDigit())
                        .foregroundColor(.jarvisAccent)
                        .opacity(steps.sessionDone == true ? 0.75 : 1)  // AA on the dark card
                    Text(headline)
                        .font(.subheadline)
                        .foregroundColor(.jarvisText)
                        .lineLimit(1)
                        .truncationMode(.tail)
                    Spacer(minLength: 8)
                    Image(systemName: expanded ? "chevron.up" : "chevron.down")
                        .font(.footnote.weight(.medium))
                        .foregroundColor(.jarvisMuted)
                }
                .frame(minHeight: 44)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityElement(children: .ignore)
            .accessibilityLabel((steps.sessionDone == true ? "Session finished. " : "") + steps.accessibilityLabel)
            .accessibilityValue(expanded ? "expanded" : "collapsed")
            .accessibilityAddTraits(.isButton)
            bar
            if expanded {
                list
            }
        }
    }

    /// A finished session fades only its count (to 0.75, above) and bar, so the step names keep full contrast.
    private var dim: Double { steps.sessionDone == true ? 0.55 : 1 }

    private var bar: some View {
        GeometryReader { geo in
            Capsule()
                .fill(Color.jarvisMuted.opacity(0.25))
                .overlay(alignment: .leading) {
                    Capsule()
                        .fill(steps.finished ? Color.centralGreen : Color.jarvisAccent)
                        .frame(width: geo.size.width * fraction)
                }
        }
        .frame(height: 3)
        .opacity(dim)
        .animation(steps.sessionDone == true || reduceMotion ? nil : .easeOut(duration: 0.25), value: fraction)
        .accessibilityHidden(true)
    }

    private var list: some View {
        let shown = compact && steps.items.count > 8 ? Array(steps.items.prefix(8)) : steps.items
        return VStack(alignment: .leading, spacing: 6) {
            ForEach(Array(shown.enumerated()), id: \.offset) { _, item in
                itemRow(item)
            }
            if shown.count < steps.items.count {
                Text("+\(steps.items.count - shown.count) more")
                    .font(.footnote)
                    .foregroundColor(.jarvisMuted)
            }
        }
        .padding(.top, 2)
    }

    @ViewBuilder
    private func itemRow(_ item: CardInfo.Steps.Item) -> some View {
        switch item.status {
        case "done":
            HStack(alignment: .firstTextBaseline, spacing: 8) {
                Image(systemName: "checkmark.circle.fill").foregroundColor(.jarvisMuted)
                Text(item.name).foregroundColor(.jarvisMuted)
            }
            .font(.subheadline)
            .accessibilityElement(children: .ignore)
            .accessibilityLabel("Done: \(item.name)")
        case "active":
            HStack(alignment: .firstTextBaseline, spacing: 8) {
                Image(systemName: "circle.circle").foregroundColor(.jarvisAccent).font(.subheadline)
                VStack(alignment: .leading, spacing: 2) {
                    Text(item.name).font(.subheadline.weight(.semibold)).foregroundColor(.jarvisText)
                    if let detail = item.detail, !detail.isEmpty {
                        Text(detail).font(.footnote).foregroundColor(.jarvisMuted)
                    }
                }
            }
            .accessibilityElement(children: .ignore)
            .accessibilityLabel("Now: \(item.name)\(detailSuffix(item))")
        default:
            HStack(alignment: .firstTextBaseline, spacing: 8) {
                Image(systemName: "circle").foregroundColor(Color.jarvisMuted.opacity(0.6))
                Text(item.name).foregroundColor(Color.jarvisMuted)
            }
            .font(.subheadline)
            .accessibilityElement(children: .ignore)
            .accessibilityLabel("To do: \(item.name)")
        }
    }

    private func detailSuffix(_ item: CardInfo.Steps.Item) -> String {
        if let detail = item.detail, !detail.isEmpty { return ", \(detail)" }
        return ""
    }
}

/// Which card file is open in the viewer.
struct CardFileTarget: Identifiable {
    let sessionID: String
    let file: CardInfo.File
    var id: String { file.id }
}

/// The Message field of a `mac` ask. It belongs to one ask (need id): a re-posted
/// ask opens empty and closed, and a sent message is cleared.
struct MacMessageDraft: Equatable {
    static let maxLength = 300  // the gateway keeps the first 300 characters
    private(set) var needID: String?
    private(set) var isOpen = false
    var text = "" { didSet { if text.count > Self.maxLength { text = String(text.prefix(Self.maxLength)) } } }

    func isOpen(for id: String) -> Bool { isOpen && needID == id }
    mutating func open(for id: String) {
        if needID != id { needID = id; text = "" }
        isOpen = true
    }
    /// Cancel: closed, the text kept for this same ask.
    mutating func cancel() { isOpen = false }
    mutating func sent() { isOpen = false; text = "" }
}

struct CardExtras: View {
    let session: CentralSession
    let card: CardInfo
    @ObservedObject var model: SessionsModel
    let compact: Bool
    let openChat: (ChatTarget) -> Void
    let openFile: (CardFileTarget) -> Void
    let openSession: (String) -> Void
    /// Opens Hardware Mode for this session (card ask kind `hardware`); default no-op
    /// for callers whose view cannot present it.
    let openHardware: (HWTarget) -> Void
    @State private var sending: String?
    @State private var error: String?
    @State private var checked: [Bool] = []
    @State private var draft: MacMessageDraft

    /// `messageOpen` is for the snapshot test only; the app always starts closed.
    init(session: CentralSession, card: CardInfo, model: SessionsModel, compact: Bool,
         openChat: @escaping (ChatTarget) -> Void, openFile: @escaping (CardFileTarget) -> Void,
         openSession: @escaping (String) -> Void,
         openHardware: @escaping (HWTarget) -> Void = { _ in }, messageOpen: Bool = false) {
        var draft = MacMessageDraft()
        if messageOpen, let id = card.need?.id { draft.open(for: id) }
        _draft = State(initialValue: draft)
        self.session = session
        self.card = card
        self.model = model
        self.compact = compact
        self.openChat = openChat
        self.openFile = openFile
        self.openSession = openSession
        self.openHardware = openHardware
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            // First child on every refresh, so its fold state survives the 5 s poll.
            if let steps = card.steps, !steps.items.isEmpty {
                // The open-session sheet shows every step; list cards start folded.
                StepsView(steps: steps, compact: compact, expanded: !compact)
            }
            if let need = card.need {
                needView(need)
            }
            let files = (card.files ?? []).filter { $0.id != card.need?.fileId || card.need?.answered != nil }
            if !files.isEmpty {
                ScrollView(.horizontal, showsIndicators: false) {
                    HStack(spacing: 8) {
                        ForEach(compact ? Array(files.suffix(2)) : files) { file in
                            Button {
                                openFile(CardFileTarget(sessionID: session.sessionId, file: file))
                            } label: {
                                chip(file.label, icon: file.icon)
                            }
                        }
                    }
                }
            }
            if !compact {
                ForEach(Array((card.links ?? []).enumerated()), id: \.offset) { _, link in
                    if let url = URL(string: link.url), url.scheme == "https" {
                        Link(destination: url) { chip(link.title ?? link.url, icon: "link") }
                    }
                }
            }
            if let parent = card.parent {
                Button {
                    if parent.onBoard == true { openSession(parent.sessionId) }
                } label: {
                    relation("Part of", title: parent.title, id: parent.sessionId, icon: "arrow.turn.left.up")
                }
                .disabled(parent.onBoard != true)
            }
            let children = card.children ?? []
            if !children.isEmpty {
                VStack(alignment: .leading, spacing: 6) {
                    Text(children.count == 1 ? "Handed to 1 session" : "Handed to \(children.count) sessions")
                        .font(.system(size: 12, weight: .semibold))
                        .foregroundColor(.jarvisMuted)
                    ForEach(compact ? Array(children.prefix(2)) : children) { child in
                        Button {
                            if child.onBoard == true { openSession(child.sessionId) }
                        } label: {
                            relation(child.what.flatMap { $0.isEmpty ? nil : $0 } ?? "Helper",
                                     title: child.title, id: child.sessionId,
                                     icon: child.phase == "done" ? "checkmark.circle" : "arrow.turn.down.right")
                        }
                        .disabled(child.onBoard != true)
                    }
                }
            }
            if let receipt = card.receipt {
                receiptView(receipt)
            }
            if let error = error {
                Text(error).font(.footnote).foregroundColor(.jarvisDanger).lineLimit(2)
            }
        }
        .padding(compact ? 10 : 0)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(compactBackground)
    }

    @ViewBuilder
    private var compactBackground: some View {
        if compact {
            RoundedRectangle(cornerRadius: 10).fill(Color.jarvisSurface.opacity(0.6))
        }
    }

    @ViewBuilder
    private func needView(_ need: CardInfo.Need) -> some View {
        if let answered = need.answered {
            HStack(spacing: 6) {
                Image(systemName: "checkmark.circle.fill").foregroundColor(.centralGreen)
                Text(answered.answer == "reply" ? "You replied in the chat"
                     : need.kind == "mac" && answered.answer == "Message" ? "You sent a message"
                     : "You answered: \(answered.answer ?? "")")
                    .font(.footnote.weight(.semibold))
                    .foregroundColor(.jarvisText)
                    .lineLimit(1)
            }
        } else {
            VStack(alignment: .leading, spacing: 8) {
                Label(need.question, systemImage: "hand.raised.fill")
                    .font(.subheadline.weight(.semibold))
                    .foregroundColor(.jarvisAccent)
                    .lineLimit(compact ? 3 : nil)
                if let fid = need.fileId, let file = card.files?.first(where: { $0.id == fid }) {
                    Button {
                        openFile(CardFileTarget(sessionID: session.sessionId, file: file))
                    } label: {
                        Label("Read \(file.label)", systemImage: file.icon)
                            .font(.subheadline.weight(.semibold))
                            .frame(maxWidth: .infinity, minHeight: 44)
                            .background(RoundedRectangle(cornerRadius: 10).stroke(Color.jarvisAccent, lineWidth: 1))
                            .foregroundColor(.jarvisAccent)
                    }
                }
                if need.kind == "checklist" {
                    ForEach(Array((need.items ?? []).enumerated()), id: \.offset) { index, item in
                        Toggle(isOn: checkBinding(index)) {
                            Text(item).font(.subheadline).foregroundColor(.jarvisText)
                        }
                        .toggleStyle(CheckToggleStyle())
                    }
                }
                buttonRows(need)
                if need.kind == "mac" && draft.isOpen(for: need.id) {
                    messageField(need)
                }
            }
            .onAppear {
                if checked.count != (need.items ?? []).count { checked = Array(repeating: false, count: (need.items ?? []).count) }
            }
        }
    }

    private func checkBinding(_ index: Int) -> Binding<Bool> {
        Binding(get: { index < checked.count && checked[index] },
                set: { value in
                    if checked.count <= index { checked += Array(repeating: false, count: index + 1 - checked.count) }
                    checked[index] = value
                })
    }

    @ViewBuilder
    private func buttonRows(_ need: CardInfo.Need) -> some View {
        let buttons = CardInfo.buttons(for: need)
        // Two short buttons sit side by side; longer lists (choices) and the long
        // hardware label stack full width so the label never truncates.
        if buttons.count == 2, need.kind != "hardware" {
            HStack(spacing: 8) {
                ForEach(Array(buttons.enumerated()), id: \.offset) { index, button in
                    actionButton(need, button.label, sends: button.sends, primary: index == 0)
                }
            }
        } else {
            VStack(spacing: 8) {
                ForEach(Array(buttons.enumerated()), id: \.offset) { index, button in
                    actionButton(need, button.label, sends: button.sends,
                                 primary: need.kind == "hardware" ? index == 0 : button.sends)
                }
            }
        }
    }

    /// Inline field under the `mac` ask's buttons: the text is stored on the card
    /// for the waiting tester to read, so it never opens the chat.
    private func messageField(_ need: CardInfo.Need) -> some View {
        let text = draft.text.trimmingCharacters(in: .whitespacesAndNewlines)
        return VStack(alignment: .leading, spacing: 4) {
            Text("Message for the tester")
                .font(.footnote.weight(.semibold))
                .foregroundColor(.jarvisText)
                .accessibilityHidden(true)  // the field carries the same label
            TextField("Message for the tester", text: $draft.text,
                      prompt: Text("For example: give me 10 minutes").foregroundColor(.jarvisMuted), axis: .vertical)
                .lineLimit(2...5)
                .font(.subheadline)
                .foregroundColor(.jarvisText)
                .padding(.horizontal, 12)
                .padding(.vertical, 10)
                .frame(minHeight: 44)
                .background(RoundedRectangle(cornerRadius: 10).fill(Color.white.opacity(0.08)))
                .disabled(sending != nil)
                .accessibilityLabel("Message for the tester")
                .accessibilityHint("The waiting test reads it. Up to 300 characters.")
            HStack(spacing: 8) {
                Button {
                    draft.cancel()
                } label: {
                    Text("Cancel")
                        .font(.subheadline.weight(.bold))
                        .frame(maxWidth: .infinity, minHeight: 44)
                        .background(RoundedRectangle(cornerRadius: 10).fill(Color.white.opacity(0.08)))
                        .foregroundColor(.jarvisText)
                }
                .disabled(sending != nil)
                Button {
                    Task {
                        sending = "Send"
                        error = await model.answer(sessionID: session.sessionId, needID: need.id,
                                                   answer: "Message", note: text)
                        if error == nil { draft.sent() }
                        sending = nil
                    }
                } label: {
                    HStack(spacing: 6) {
                        if sending == "Send" { ProgressView().tint(Color.black) }
                        Text("Send")
                    }
                    .font(.subheadline.weight(.bold))
                    .frame(maxWidth: .infinity, minHeight: 44)
                    .background(RoundedRectangle(cornerRadius: 10)
                        .fill(text.isEmpty ? Color.jarvisAccent.opacity(0.4) : Color.jarvisAccent))
                    .foregroundColor(Color.black)
                }
                .disabled(text.isEmpty || sending != nil)
                .accessibilityHint(text.isEmpty ? "Write a message first" : "Sends the message to the waiting test")
            }
            .padding(.top, 4)
        }
    }

    private func actionButton(_ need: CardInfo.Need, _ label: String, sends: Bool, primary: Bool) -> some View {
        let opensHardware = need.kind == "hardware" && label == "Open in Hardware Mode"
        let opensMessage = need.kind == "mac" && label == "Message"
        return Button {
            if opensMessage {
                draft.open(for: need.id)
            } else if opensHardware {
                // No answer is posted here; the gateway's Hardware Mode report-back marks it done.
                openHardware(HWTarget(id: session.sessionId, task: need.question))
            } else if sends {
                Task {
                    sending = label
                    error = await model.answer(sessionID: session.sessionId, needID: need.id,
                                               answer: label, checked: checked)
                    sending = nil
                }
            } else {
                let prefix = need.kind == "approve" ? "Revise: " : need.kind == "checklist" ? "Test note: " : ""
                openChat(ChatTarget(sessionID: session.sessionId, title: session.displayTask,
                                    engine: session.engine, draft: prefix, localOnly: session.localOnly == true))
            }
        } label: {
            HStack(spacing: 6) {
                if sending == label { ProgressView().tint(primary ? Color.black : Color.jarvisAccent) }
                if opensHardware { Image(systemName: "wrench.and.screwdriver") }
                Text(label).lineLimit(1).minimumScaleFactor(0.85)
            }
            .font(.subheadline.weight(.bold))
            .frame(maxWidth: .infinity, minHeight: 44)
            .background(RoundedRectangle(cornerRadius: 10).fill(primary ? Color.jarvisAccent : Color.white.opacity(0.08)))
            .foregroundColor(primary ? Color.black : Color.jarvisText)
        }
        .disabled(sending != nil)
        .accessibilityHint(opensHardware ? need.question
                           : opensMessage ? "Opens a field to write to the waiting test"
                           : need.kind == "mac" ? "Tells the waiting test the Mac is free"
                           : sends ? "Sends \(label) to the session"
                           : "Opens the chat to write what to change")
    }

    private func chip(_ text: String, icon: String) -> some View {
        Label(text, systemImage: icon)
            .font(.footnote.weight(.medium))
            .lineLimit(1)
            .padding(.horizontal, 10)
            .frame(minHeight: 32)
            .background(Capsule().fill(Color.white.opacity(0.08)))
            .foregroundColor(.jarvisText)
    }

    private func relation(_ label: String, title: String?, id: String, icon: String) -> some View {
        HStack(spacing: 6) {
            Image(systemName: icon).foregroundColor(.centralPurple)
            Text(label).font(.footnote.weight(.semibold)).foregroundColor(.jarvisText).lineLimit(1)
            Text(title.flatMap { $0.isEmpty ? nil : $0 } ?? String(id.prefix(8)))
                .font(.footnote)
                .foregroundColor(.jarvisMuted)
                .lineLimit(1)
            Spacer(minLength: 0)
            Image(systemName: "chevron.right").font(.caption).foregroundColor(.jarvisMuted)
        }
        .frame(minHeight: 32)
        .contentShape(Rectangle())
    }

    private func receiptView(_ receipt: CardInfo.Receipt) -> some View {
        let label = receipt.label
        return HStack(spacing: 6) {
            Image(systemName: label.icon).foregroundColor(label.color).font(.caption)
            Text("You: \u{201C}\(receipt.text)\u{201D}")
                .font(.footnote)
                .foregroundColor(.jarvisMuted)
                .lineLimit(1)
            Spacer(minLength: 4)
            Text(label.text)
                .font(.system(size: 11, weight: .semibold))
                .foregroundColor(label.color)
                .lineLimit(1)
        }
        .accessibilityElement(children: .combine)
    }
}

/// Checkbox look for the "test this on your phone" list.
struct CheckToggleStyle: ToggleStyle {
    func makeBody(configuration: Configuration) -> some View {
        Button {
            configuration.isOn.toggle()
        } label: {
            HStack(alignment: .firstTextBaseline, spacing: 8) {
                Image(systemName: configuration.isOn ? "checkmark.square.fill" : "square")
                    .foregroundColor(configuration.isOn ? .centralGreen : .jarvisMuted)
                configuration.label
                Spacer(minLength: 0)
            }
            .frame(minHeight: 32)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
    }
}

/// A card file, fetched with the ios token (never a bare URL): markdown is
/// rendered (headings, lists, tables), PDFs in PDFKit, images fit to width.
struct CardFileView: View {
    let target: CardFileTarget
    @Environment(\.dismiss) private var dismiss
    @State private var data: Data?
    @State private var error: String?

    init(target: CardFileTarget, preloaded: Data? = nil) {
        self.target = target
        _data = State(initialValue: preloaded)
    }

    var body: some View {
        NavigationView {
            Group {
                if let data = data {
                    Self.content(data, view: target.file.view)
                } else if let error = error {
                    Text(error).foregroundColor(.jarvisDanger).padding(16)
                } else {
                    ProgressView()
                }
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity)
            .background(Color.jarvisBackground.ignoresSafeArea())
            .navigationTitle(target.file.label)
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("Close") { dismiss() }
                }
            }
        }
        .preferredColorScheme(.dark)
        .task {
            guard data == nil else { return }
            do {
                data = try await Central.data(Central.request(
                    "/central/cards/\(target.sessionID)/files/\(target.file.id)", timeout: 60))
            } catch is CancellationError {
                return
            } catch {
                self.error = error.localizedDescription
            }
        }
    }

    @ViewBuilder
    static func content(_ data: Data, view: String?) -> some View {
        switch view {
        case "pdf":
            PDFKitView(data: data)
        case "image":
            if let image = UIImage(data: data) {
                ScrollView {
                    Image(uiImage: image).resizable().scaledToFit()
                }
            } else {
                Text("This image can't be shown.").foregroundColor(.jarvisMuted)
            }
        case "markdown":
            ScrollView {
                MarkdownText(text: String(decoding: data, as: UTF8.self))
                    .foregroundColor(.jarvisText)
                    .padding(16)
                    .frame(maxWidth: .infinity, alignment: .leading)
            }
        default:
            ScrollView {
                Text(String(decoding: data, as: UTF8.self))
                    .font(.system(.footnote, design: .monospaced))
                    .foregroundColor(.jarvisText)
                    .textSelection(.enabled)
                    .padding(16)
                    .frame(maxWidth: .infinity, alignment: .leading)
            }
        }
    }
}

struct PDFKitView: UIViewRepresentable {
    let data: Data

    func makeUIView(context: Context) -> PDFView {
        let view = PDFView()
        view.autoScales = true
        view.backgroundColor = .black
        view.document = PDFDocument(data: data)
        return view
    }

    func updateUIView(_ uiView: PDFView, context: Context) {}
}
