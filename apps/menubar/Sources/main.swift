// recall in the menu bar: what needs you across your coding agents, and what they are working on.
// It reads `recall api` (/v1/status) when the panel opens. The icon's 15-minute check uses the API only
// when a server is already up, and otherwise runs `recall status --json` (the command is set in Info.plist
// by build.sh), which is also the fallback when the API can't start.
// "Open recall" (⌘O) opens the window, which reads everything through `recall api` (Window.swift).

import AppKit

// MARK: - Data

struct Status: Decodable {
    let level: String
    let sessions: [Session]
    let overlaps: [Overlap]
    let outlived: [Outlived]?  // absent from releases before it

    // One line per agent whose recall server predates the install: restarting the agent fixes it.
    var restarts: [(agent: String, detail: String)] {
        var order: [String] = []
        var servers: [String: [Outlived]] = [:]
        for o in outlived ?? [] {
            if servers[o.agent] == nil { order.append(o.agent) }
            servers[o.agent, default: []].append(o)
        }
        let now = Date().timeIntervalSince1970
        return order.map { agent in
            let xs = servers[agent]!  // oldest first
            let oldest = ago(Int(now - xs.first!.started_at)), newest = ago(Int(now - xs.last!.started_at))
            let when = xs.count == 1 ? "started \(oldest)" : oldest == newest ? "all started \(oldest)" : "started \(oldest) to \(newest)"
            let what = xs.count == 1 ? "its recall server" : "\(xs.count) recall servers"
            return (agent, "\(what) predate\(xs.count == 1 ? "s" : "") \(xs.last!.installed) · \(when)")
        }
    }
}

struct Outlived: Decodable {
    let pid: Int
    let agent: String
    let chat: String?
    let started_at: Double
    let installed: String
}

struct Session: Decodable {
    let id: String
    let agent: String
    let title: String
    let repo: String?
    let branch: String?
    let age_seconds: Int
    let live: Bool
}

struct Side: Decodable {
    let session: String
    let checkout: String
    let branch: String?
    let base: String?
}

struct Letter: Decodable {
    let at: Double
    let from: String
    let to: String
    let text: String
}

struct Overlap: Decodable {
    let repo: String
    let file: String
    let sessions: [String]
    let same_checkout: Bool
    let branches: [String]
    let conflict: Bool?
    let situation: String?
    let level: String
    let sides: [Side]
    let notes: [String: String]
    let messages: [Letter]?
    let key: String?
    let sent_at: Double?  // when the person pressed Resolve; gone once the overlap clears

    var id: String { key ?? repo + "/" + file }
}

let agentNames = ["claude": "Claude Code", "codex": "Codex", "cursor": "Cursor (Grok Build)", "grok": "Grok Build", "chatgpt": "ChatGPT", "claudeai": "claude.ai", "cowork": "Claude Cowork"]

func ago(_ s: Int) -> String {
    s < 60 ? "just now" : s < 3600 ? "\(s / 60)m ago" : s < 86400 ? "\(s / 3600)h ago" : "\(s / 86400)d ago"
}

// A branch keeps its start and end ("claude/affec…6418d5"); those are what tell it apart.
func short(_ branch: String?, _ n: Int = 18) -> String {
    guard let b = branch else { return "" }
    if b.count <= n { return b }
    let head = (n - 1) / 2
    return String(b.prefix(head)) + "…" + String(b.suffix(n - 1 - head))
}

func clip(_ s: String, _ n: Int) -> String {
    s.count <= n ? s : String(s.prefix(n - 1)) + "…"
}

// MARK: - The mark

// recall's accent: amber, darker on a light menu bar so it holds its contrast.
let amber = NSColor(name: nil) { a in
    a.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua
        ? NSColor(srgbRed: 0xF2 / 255, green: 0xC1 / 255, blue: 0x4E / 255, alpha: 1)
        : NSColor(srgbRed: 0xA8 / 255, green: 0x78 / 255, blue: 0x0A / 255, alpha: 1)
}

// How much needs you, from `recall status`: nothing; a file two agents edited that merges
// clean or that one of them has left (the outer leaves light); a real conflict, or two live
// agents in one working tree (the whole mark lights).
enum Level: String { case none, watch, act }

// The site's logomark: a block over a narrow stalk with filleted shoulders, three lines cut
// down the stalk, the outer two bending out to the block's edges. Drawn on a 32-unit grid.
// The site turns the SVG 180°; in AppKit's y-up space that turn cancels the flip, and the
// mark is symmetric, so the SVG's own coordinates draw it the right way up.
func drawMark(fill: NSColor, leaves: NSColor? = nil, line: CGFloat = 1.5) {
    guard let ctx = NSGraphicsContext.current else { return }
    let k: CGFloat = 1.6569  // 3 × 0.5523: a quarter circle of radius 3 as one cubic
    let block = NSBezierPath()
    block.move(to: NSPoint(x: 2, y: 30))
    block.line(to: NSPoint(x: 2, y: 16))
    block.line(to: NSPoint(x: 9, y: 16))
    block.curve(to: NSPoint(x: 12, y: 13), controlPoint1: NSPoint(x: 9 + k, y: 16), controlPoint2: NSPoint(x: 12, y: 13 + k))
    block.line(to: NSPoint(x: 12, y: 2))
    block.line(to: NSPoint(x: 20, y: 2))
    block.line(to: NSPoint(x: 20, y: 13))
    block.curve(to: NSPoint(x: 23, y: 16), controlPoint1: NSPoint(x: 20, y: 13 + k), controlPoint2: NSPoint(x: 23 - k, y: 16))
    block.line(to: NSPoint(x: 30, y: 16))
    block.line(to: NSPoint(x: 30, y: 30))
    block.close()
    fill.setFill()
    block.fill()

    // The outer leaves: everything outside the two bending lines, split along their centres
    // so the cut lines below become the seams.
    if let leaves {
        let outer = NSBezierPath()
        outer.move(to: NSPoint(x: 13.5, y: 0))
        outer.line(to: NSPoint(x: 13.5, y: 19))
        outer.curve(to: NSPoint(x: 10.5, y: 22), controlPoint1: NSPoint(x: 13.5, y: 19 + k), controlPoint2: NSPoint(x: 10.5 + k, y: 22))
        outer.line(to: NSPoint(x: 0, y: 22))
        outer.line(to: NSPoint(x: 0, y: 0))
        outer.close()
        outer.move(to: NSPoint(x: 18.5, y: 0))
        outer.line(to: NSPoint(x: 18.5, y: 19))
        outer.curve(to: NSPoint(x: 21.5, y: 22), controlPoint1: NSPoint(x: 18.5, y: 19 + k), controlPoint2: NSPoint(x: 21.5 - k, y: 22))
        outer.line(to: NSPoint(x: 32, y: 22))
        outer.line(to: NSPoint(x: 32, y: 0))
        outer.close()
        NSGraphicsContext.saveGraphicsState()
        outer.addClip()
        leaves.setFill()
        block.fill()
        NSGraphicsContext.restoreGraphicsState()
    }

    let lines = NSBezierPath()
    lines.move(to: NSPoint(x: 16, y: 2))
    lines.line(to: NSPoint(x: 16, y: 30))
    lines.move(to: NSPoint(x: 13.5, y: 2))
    lines.line(to: NSPoint(x: 13.5, y: 19))
    lines.curve(to: NSPoint(x: 10.5, y: 22), controlPoint1: NSPoint(x: 13.5, y: 19 + k), controlPoint2: NSPoint(x: 10.5 + k, y: 22))
    lines.line(to: NSPoint(x: 2, y: 22))
    lines.move(to: NSPoint(x: 18.5, y: 2))
    lines.line(to: NSPoint(x: 18.5, y: 19))
    lines.curve(to: NSPoint(x: 21.5, y: 22), controlPoint1: NSPoint(x: 18.5, y: 19 + k), controlPoint2: NSPoint(x: 21.5 - k, y: 22))
    lines.line(to: NSPoint(x: 30, y: 22))
    lines.lineWidth = line
    ctx.compositingOperation = .destinationOut  // cut the lines out, as the site's mask does
    lines.stroke()

    ctx.compositingOperation = .sourceOver
}

/// `badge` adds the small square at the top right that says something waits: an update, or a failed night's run.
/// It is cut out of the mark first, so it reads on any bar; a marked icon is drawn in colour, not as a template.
func markImage(size: CGFloat, level: Level = .none, badge: Bool = false) -> NSImage {
    let img = NSImage(size: NSSize(width: size, height: size), flipped: false) { _ in
        let t = NSAffineTransform()
        t.scale(by: size / 32)
        t.concat()
        // Drawn when shown, so labelColor and amber resolve against the menu bar's own appearance.
        switch level {
        case .none: drawMark(fill: badge ? .labelColor : .black)
        case .watch: drawMark(fill: .labelColor, leaves: amber)
        case .act: drawMark(fill: amber)
        }
        if badge, let ctx = NSGraphicsContext.current {
            ctx.compositingOperation = .destinationOut
            NSRect(x: 21, y: 21, width: 11, height: 11).fill()
            ctx.compositingOperation = .sourceOver
            (level == .act ? NSColor.labelColor : amber).setFill()
            NSRect(x: 23, y: 23, width: 9, height: 9).fill()
        }
        return true
    }
    // At rest it is a template, so macOS tints it like every other menu bar icon.
    img.isTemplate = level == .none && !badge
    return img
}

// MARK: - App

final class App: NSObject, NSApplicationDelegate, NSMenuDelegate {
    let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
    let menu = NSMenu()
    let store = Store()
    let windows = WindowController()
    let setup = SetupController()
    let mover = MoveController()
    lazy var panel = PanelController(store: store, actions: Actions(
        refresh: { [weak self] in self?.refresh() },
        open: { [weak self] in self?.openWindow() },
        resolve: { [weak self] o in self?.resolve(o) },
        showChanges: { [weak self] o, titles in self?.showChanges(o, titles: titles) },
        quit: { NSApp.terminate(nil) }
    ))
    var status: Status?
    var error: String?
    var updated: Date?
    var running = false
    var usingAPI = false  // the last status came from recall api, so a stream may be held while the panel is open
    var events: Events?   // /v1/events, only while the panel is open, so recall api can exit when it's idle
    var again = false  // a refresh was asked for while one ran (after Resolve, say)
    // The panel by default; `"ui": "menu"` in ~/.agents/recall/app.json for the plain menu.
    let usesMenu = AppState.load().ui == "menu"

    func applicationDidFinishLaunching(_ note: Notification) {
        PaperMono.register()
        NSApp.mainMenu = mainMenu()
        if usesMenu {
            menu.delegate = self
            menu.autoenablesItems = false
            item.menu = menu
        } else {
            item.button?.target = self
            item.button?.action = #selector(togglePanel)
        }
        if CommandLine.arguments.contains("--no-api") { Self.apiSkipUntil = .distantFuture }  // measure today's path
        panel.onClose = { [weak self] in self?.stopListening() }
        rebuild()
        tick()
        // Opening the panel or menu always refreshes; the timer only keeps the icon honest, so it can be slow.
        // Measured: a status run costs 0.6 s of CPU as `recall status --json` and 0.8 s when it has to start
        // recall api first (which then sits at 60 MB until it idles out), so a tick uses the API only when one
        // is already up (the panel or window is open) and otherwise the one-shot command. Every 15 minutes, with
        // slack that lets macOS fold it into other wakeups.
        let timer = Timer.scheduledTimer(withTimeInterval: 900, repeats: true) { [weak self] _ in self?.tick() }
        timer.tolerance = 120
        Probe.appearance()
        wire()
        if CommandLine.arguments.contains("--open") { openWindow() }
        if let scene = Probe.value("--scene") { Probe.scenes(self, scene) }
        if let dir = Probe.value("--shot") { openWindow(); Probe.shots(windows, to: dir) }
        if let dir = Probe.value("--write-shots") { openWindow(); Probe.writeShots(windows, to: dir) }
        if let option = Probe.value("--model-test") { openWindow(); Probe.modelTest(windows, option, to: Probe.value("--shots-to")) }
        if let path = Probe.value("--import-test") { openWindow(); Probe.importTest(windows, path, to: Probe.value("--shots-to")) }
        if CommandLine.arguments.contains("--scroll-notes") { openWindow(); Probe.scrollNotes(windows) }
        if CommandLine.arguments.contains("--scroll-chat") { openWindow(); Probe.scrollChat(windows) }
        if let s = Probe.value("--open-after").flatMap(Double.init) {
            DispatchQueue.main.asyncAfter(deadline: .now() + s) { self.openWindow() }
        }
        if CommandLine.arguments.contains("--ui-test") { openWindow(); Probe.uiTest(windows) }
        if CommandLine.arguments.contains("--scroll-info") { openWindow(); Probe.scrollInfo(windows) }
        if CommandLine.arguments.contains("--switch-test") { openWindow(); Probe.switchSections(windows) }
        if let n = Probe.value("--event-storm").flatMap(Int.init) { openWindow(); Probe.storm(windows, n) }
        if let s = Probe.value("--panel-open-after").flatMap(Double.init) {
            DispatchQueue.main.asyncAfter(deadline: .now() + s) { if !self.panel.isOpen { self.togglePanel() } }
        }
        if let s = Probe.value("--panel-close-after").flatMap(Double.init) {
            DispatchQueue.main.asyncAfter(deadline: .now() + s) { self.panel.close() }
        }
        if let s = Probe.value("--close-after").flatMap(Double.init) {
            DispatchQueue.main.asyncAfter(deadline: .now() + s) { self.windows.window?.performClose(nil) }
        }
    }

    /// Setup, updates and the run watch: what they do when they have something to say.
    func wire() {
        Notifier.shared.setUp()
        Notifier.shared.onClick = { [weak self] in self?.openRunPanel() }
        Updates.shared.onChange = { [weak self] in self?.rebuild() }
        Updates.shared.onRecallUpgraded = { [weak self] in
            self?.windows.library?.connect()
            self?.refresh()
        }
        RunWatch.shared.onChange = { [weak self] in self?.rebuild() }
        SetupHook.again = { [weak self] in self?.setup.show(force: true) }
        setup.skip = { [weak self] in self?.openWindow() }
        setup.done = { [weak self] in
            self?.openWindow()
            self?.windows.library?.welcome = true
            self?.windows.library?.go(.memory)
        }
        setup.left = { AppState.update { $0.setupLeft = true } }
        Updates.shared.start()
        if !Probe.background || Probe.fixture != nil { RunWatch.shared.start() }
        if !Probe.background { launchChecks() }
    }

    /// At launch: the move question first (updates need the app in Applications), then setup if this Mac needs it.
    /// Opened by hand with neither to ask, the window comes up. Started at login, the app stays in the menu bar.
    func launchChecks() {
        if Placement.needsMove, AppState.load().moveDeclined != true { mover.show(); return }
        // The launch's Apple event can only be read during applicationDidFinishLaunching.
        let event = NSAppleEventManager.shared().currentAppleEvent
        let atLogin = event?.eventID == kAEOpenApplication
            && event?.paramDescriptor(forKeyword: keyAEPropData)?.enumCodeValue == keyAELaunchedAsLogInItem
        let open = { [weak self] in if !atLogin { self?.openWindow() } }
        let state = AppState.load()
        // Once setup has finished, been skipped or turned out not to be needed, `recall doctor` is never asked again here.
        guard state.setupLeft != true, state.setupDone != true else { open(); return }
        DispatchQueue.global(qos: .utility).async {
            let need = Self.needsSetup()
            DispatchQueue.main.async {
                switch need {
                case .yes: self.setup.show()
                case .no:
                    AppState.update { $0.setupDone = true }
                    open()
                case .unknown: open()
                }
            }
        }
    }

    /// Opened again while it's running (Finder, Spotlight, the Dock): whichever window is waiting, else the main one.
    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        if setup.isOpen {
            setup.show()
        } else if mover.mini.isOpen {
            mover.show()
        } else {
            openWindow()
        }
        return false
    }

    enum Need { case yes, no, unknown }

    /// recall isn't installed, or none of the agents on this Mac is connected to it. When recall can't be asked,
    /// the answer is unknown: a hiccup neither puts a setup window in front of someone whose Mac is set up nor
    /// counts as setup done.
    static func needsSetup() -> Need {
        guard let recall = Tool.find("recall") else { return .yes }
        let r = Shell.run([recall, "doctor", "--json"], timeout: 60)
        guard r.ok, let rows = try? JSONDecoder().decode([Doctor.Root].self, from: Data(r.out.utf8)) else { return .unknown }
        return rows.contains { $0.connected == true } ? .no : .yes
    }

    /// A notification was clicked: the run panel on This Mac, with the fix.
    func openRunPanel() {
        openWindow()
        windows.library?.go(.thisMac)
        windows.library?.thisMacFocus.id = "Last memory run"
        windows.library?.thisMacFocus.tick += 1
    }

    @objc func openWindow() {
        if Tool.find("recall") == nil, API.commands().isEmpty, !Probe.background { setup.show(); return }
        Probe.start()
        panel.close()
        windows.show()
        logUse("window")
    }

    func applicationWillTerminate(_ note: Notification) {
        if windows.isOpen { windows.saveState() }
    }

    /// The window's menus. With no main menu, ⌘C, ⌘V and ⌘K would do nothing in the window.
    func mainMenu() -> NSMenu {
        let main = NSMenu()
        func add(_ title: String, _ items: [NSMenuItem]) {
            let top = NSMenuItem(title: title, action: nil, keyEquivalent: "")
            let sub = NSMenu(title: title)
            items.forEach(sub.addItem)
            top.submenu = sub
            main.addItem(top)
        }
        func item(_ title: String, _ action: Selector, _ key: String, target: AnyObject? = nil) -> NSMenuItem {
            let i = NSMenuItem(title: title, action: action, keyEquivalent: key)
            i.target = target
            return i
        }
        add("recall", [
            item("Open Recall", #selector(openWindow), "o", target: self),
            .separator(),
            item("Quit Recall", #selector(NSApplication.terminate(_:)), "q"),
        ])
        add("Edit", [
            item("Undo", Selector(("undo:")), "z"),
            item("Redo", Selector(("redo:")), "Z"),
            .separator(),
            item("Cut", #selector(NSText.cut(_:)), "x"),
            item("Copy", #selector(NSText.copy(_:)), "c"),
            item("Paste", #selector(NSText.paste(_:)), "v"),
            item("Select All", #selector(NSText.selectAll(_:)), "a"),
            .separator(),
            {
                let i = item("Copy Note as Markdown", #selector(WindowController.copyNote), "c", target: windows)
                i.keyEquivalentModifierMask = [.command, .shift]
                return i
            }(),
            item("Find in Chat", #selector(WindowController.findInChat), "f", target: windows),
            .separator(),
            item("Edit Note", #selector(WindowController.editNote), "e", target: windows),
            item("Save Note", #selector(WindowController.saveNote), "s", target: windows),
        ])
        add("Go", [
            item("Search, or Go Anywhere", #selector(WindowController.focusSearch), "k", target: windows),
            .separator(),
            item("Memory", #selector(WindowController.goMemory), "1", target: windows),
            item("Chats", #selector(WindowController.goChats), "2", target: windows),
            item("Now", #selector(WindowController.goNow), "3", target: windows),
            item("This Mac", #selector(WindowController.goThisMac), "4", target: windows),
        ])
        add("Window", [
            item("Close", #selector(NSWindow.performClose(_:)), "w"),
            item("Minimize", #selector(NSWindow.performMiniaturize(_:)), "m"),
        ])
        return main
    }

    func menuWillOpen(_ menu: NSMenu) { refresh() }

    @objc func togglePanel() {
        guard let button = item.button else { return }
        if !panel.isOpen { Probe.start(); refresh(); logUse("open") }
        panel.toggle(below: button)
    }

    @objc func refresh() { run(spawn: true) }
    func tick() { run(spawn: false) }

    /// `spawn: false` (the icon's own checks) never starts recall api, only uses one that is running.
    func run(spawn: Bool) {
        guard !running else { again = true; return }
        running = true
        DispatchQueue.global(qos: .utility).async {
            let result = Self.fetch(spawn: spawn)
            DispatchQueue.main.async {
                self.running = false
                if self.again { self.again = false; DispatchQueue.main.async { self.refresh() } }
                switch result {
                case .success(let s):
                    self.status = s
                    self.error = nil
                    self.updated = Date()
                case .failure(let e):
                    self.error = e.message
                }
                if self.panel.isOpen { Probe.drawn(Self.apiLive ? "panel, api" : "panel, cli") }
                self.usingAPI = Self.apiLive
                self.listen()
                self.rebuild()
            }
        }
    }

    /// One line in recall's usage log (the action and the time, nothing else), so a later look at
    /// whether the menu bar earns its place has numbers: `recall menubar-use open|show|resolve`.
    func logUse(_ action: String) {
        guard var command = API.recallCommand() else { return }
        if let at = command.lastIndex(of: "status") { command.removeSubrange(at...) }
        command += ["menubar-use", action]
        DispatchQueue.global(qos: .utility).async { _ = Self.run(command) }
    }

    struct RunError: Error { let message: String }

    /// While the panel is open, a status event (the Needs-you answer changed) refreshes it. Closing the
    /// panel ends the stream, so recall api has no client and exits after its idle time.
    func listen() {
        guard panel.isOpen, usingAPI, events == nil else { return }
        let e = Events(onChange: { [weak self] topics in
            if topics.contains("status") { self?.refresh() }
        }, onEnd: { [weak self] in self?.events = nil })
        events = e
        e.start()
    }

    func stopListening() {
        events?.stop()
        events = nil
    }

    /// Seconds a recall api that the menu bar starts waits with no client before it exits.
    static let apiIdle = 30
    nonisolated(unsafe) static var apiSkipUntil = Date.distantPast
    nonisolated(unsafe) static var apiLive = false

    /// Status from recall api, computed fresh. Nil when the API can't be used: an older release has no
    /// `recall api`, or it didn't start. That is remembered for an hour, then tried again.
    static func fetchAPI(spawn: Bool) -> Result<Status, RunError>? {
        apiLive = false
        guard Date() >= apiSkipUntil else { return nil }
        if !spawn {
            guard let fd = API.connect(timeout: 1) else { return nil }
            close(fd)
        } else if let failure = API.ensureRunning(idle: apiIdle) {
            if failure.code == "too_old" || failure.code == "not_installed" { apiSkipUntil = Date().addingTimeInterval(3600) }
            return nil
        }
        guard case .success(let data) = API.raw("/v1/status?fresh=1"),
              let s = try? JSONDecoder().decode(Status.self, from: data) else { return nil }
        apiLive = true
        return .success(s)
    }

    static func fetch(spawn: Bool = true) -> Result<Status, RunError> {
        fetchAPI(spawn: spawn) ?? fetchCLI()
    }

    /// Today's way, and the fallback: one `recall status --json` run.
    static func fetchCLI() -> Result<Status, RunError> {
        guard let command = API.recallCommand() else { return .failure(RunError(message: API.notInstalled)) }
        switch run(command) {
        case .success(let data):
            do { return .success(try JSONDecoder().decode(Status.self, from: data)) } catch {
                return .failure(RunError(message: "Couldn't read recall's output"))
            }
        case .failure(let e): return .failure(e)
        }
    }

    static func run(_ command: [String], in folder: String? = nil) -> Result<Data, RunError> {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: command[0])
        p.arguments = Array(command.dropFirst())
        p.currentDirectoryURL = URL(fileURLWithPath: folder ?? FileManager.default.homeDirectoryForCurrentUser.path)
        p.environment = Tool.env
        let out = Pipe(), err = Pipe()
        p.standardOutput = out
        p.standardError = err
        do { try p.run() } catch { return .failure(RunError(message: "Couldn't start \(command[0])")) }
        // Drain stderr alongside stdout: a child that fills one pipe while we wait on the
        // other would block forever.
        var errData = Data()
        let drained = DispatchGroup()
        drained.enter()
        DispatchQueue.global().async {
            errData = err.fileHandleForReading.readDataToEndOfFile()
            drained.leave()
        }
        let data = out.fileHandleForReading.readDataToEndOfFile()
        drained.wait()
        p.waitUntilExit()
        if p.terminationStatus != 0 {
            let msg = String(data: errData, encoding: .utf8)?.split(separator: "\n").last.map(String.init)
            return .failure(RunError(message: msg ?? "\(command[0]) exited \(p.terminationStatus)"))
        }
        return .success(data)
    }

    // MARK: Menu

    func rebuild() {
        let overlaps = status?.overlaps ?? []
        let problem = RunWatch.shared.problem
        item.button?.image = markImage(size: 18, level: Level(rawValue: status?.level ?? "") ?? .none, badge: problem != nil || Updates.shared.anyUpdate)
        item.button?.toolTip = problem.map { "Recall: \($0.title)" }
            ?? (Updates.shared.desktopLatest.map { "Recall \($0) is ready. Open This Mac to update." }
                ?? (Updates.shared.recallBehind ? "recall-agents \(Updates.shared.recallLatest ?? "") is ready. Open This Mac to update." : nil))
            ?? (overlaps.isEmpty ? "Recall" : "Recall: \(overlaps.count) files open in more than one chat")
        store.status = status
        store.error = error
        store.updated = updated
        if panel.isOpen { panel.place() }
        guard usesMenu else { return }
        menu.removeAllItems()
        if let error { menu.addItem(note(error)) }
        guard let status else {
            if error == nil { menu.addItem(note("Reading your agents…")) }
            footer()
            return
        }

        // What needs you: files two chats both have open changes to, conflicts first.
        let byId = Dictionary(uniqueKeysWithValues: status.sessions.map { ($0.id, $0) })
        // Conflicts always show; past three rows, the quieter overlaps fold into one.
        if overlaps.isEmpty && status.restarts.isEmpty { menu.addItem(note("Nothing needs you")) }
        for r in status.restarts {
            let row = note("Restart \(r.agent)")
            row.attributedTitle = line("Restart \(r.agent)", r.detail)
            menu.addItem(row)
        }
        let shown = overlaps.enumerated().filter { $0.offset < 3 || $0.element.level == "act" }.map(\.element)
        for o in shown { menu.addItem(overlapRow(o, byId)) }
        let rest = overlaps.filter { o in !shown.contains { $0.file == o.file && $0.repo == o.repo } }
        if !rest.isEmpty {
            let more = NSMenuItem(title: "", action: nil, keyEquivalent: "")
            more.attributedTitle = line("\(rest.count) more files open in two chats", Set(rest.map(\.repo)).sorted().joined(separator: ", "))
            more.submenu = NSMenu()
            for o in rest { more.submenu!.addItem(overlapRow(o, byId)) }
            menu.addItem(more)
        }

        // What is running: one line per repo with a live chat.
        menu.addItem(.separator())
        menu.addItem(.sectionHeader(title: "Working now"))
        var order: [String] = []
        var repos: [String: [Session]] = [:]
        for s in status.sessions where s.live {
            let key = s.repo ?? "No folder"
            if repos[key] == nil { order.append(key) }
            repos[key, default: []].append(s)
        }
        if order.isEmpty { menu.addItem(note("No agents working")) }
        for repo in order {
            let chats = repos[repo]!
            var branches: [String] = []
            for s in chats where !branches.contains(s.branch ?? "?") { branches.append(s.branch ?? "?") }
            let row = NSMenuItem(title: repo, action: nil, keyEquivalent: "")
            row.attributedTitle = line(repo, "\(chats.count) live · \(branches.map { short($0) }.joined(separator: ", "))")
            let sub = NSMenu()
            sub.autoenablesItems = false
            for s in chats {
                let r = NSMenuItem(title: s.title, action: nil, keyEquivalent: "")
                r.attributedTitle = line(clip(s.title, 48), [agentNames[s.agent] ?? s.agent, short(s.branch), ago(s.age_seconds)].filter { !$0.isEmpty }.joined(separator: " · "))
                sub.addItem(r)
            }
            row.submenu = sub
            menu.addItem(row)
        }
        footer()
    }

    func overlapRow(_ o: Overlap, _ byId: [String: Session]) -> NSMenuItem {
        let name = (o.file as NSString).lastPathComponent
        let chats = o.sessions.count == 2 ? "two" : "\(o.sessions.count)"
        let open = o.situation == "apart" ? "is open in \(chats) chats, on different lines" : "is open in \(chats) chats"
        let verdict = o.conflict.map { $0 ? "will conflict" : "merges clean" } ?? open
        let row = NSMenuItem(title: name, action: nil, keyEquivalent: "")
        let where_ = o.same_checkout ? "same working copy" : o.branches.map { short($0, 14) }.joined(separator: " ↔ ")
        row.attributedTitle = line("\(name) \(verdict)", "\(o.repo) · \(where_)")
        row.submenu = overlapMenu(o, byId)
        return row
    }

    func overlapMenu(_ o: Overlap, _ byId: [String: Session]) -> NSMenu {
        let sub = NSMenu()
        sub.autoenablesItems = false
        sub.addItem(note(o.file))
        for id in o.sessions {
            guard let s = byId[id] else { continue }
            let who = [agentNames[s.agent] ?? s.agent, short(s.branch), ago(s.age_seconds)].filter { !$0.isEmpty }
            let r = NSMenuItem(title: s.title, action: nil, keyEquivalent: "")
            r.attributedTitle = line(clip(s.title, 48), who.joined(separator: " · "))
            r.isEnabled = false
            sub.addItem(r)
        }
        // What the agents have said to each other about it.
        if let letters = o.messages, !letters.isEmpty {
            sub.addItem(.separator())
            sub.addItem(.sectionHeader(title: "Between the chats"))
            let now = Date().timeIntervalSince1970
            for m in letters.suffix(6) {
                let who = "\(clip(byId[m.from]?.title ?? m.from, 22)) → \(clip(byId[m.to]?.title ?? m.to, 22))"
                let r = NSMenuItem(title: m.text, action: nil, keyEquivalent: "")
                r.attributedTitle = line(clip(m.text, 64), "\(who) · \(ago(Int(now - m.at)))")
                r.toolTip = m.text
                sub.addItem(r)
            }
        }
        sub.addItem(.separator())
        if let at = o.sent_at {
            sub.addItem(note("Sent \(ago(Int(Date().timeIntervalSince1970 - at)))"))
        } else {
            let resolve = NSMenuItem(title: "Resolve", action: #selector(resolveItem(_:)), keyEquivalent: "")
            resolve.target = self
            resolve.representedObject = ResolveRequest(overlap: o)
            resolve.toolTip = "Message every chat here to agree who goes first, at their next turn"
            sub.addItem(resolve)
        }
        let show = NSMenuItem(title: o.same_checkout ? "Show Changes" : "Show Both Changes", action: #selector(showChanges(_:)), keyEquivalent: "")
        show.target = self
        show.representedObject = ChangesRequest(overlap: o, titles: byId.mapValues(\.title))
        sub.addItem(show)
        return sub
    }

    func footer() {
        menu.addItem(.separator())
        if let updated {
            let f = DateFormatter()
            f.timeStyle = .short
            menu.addItem(note("Updated \(f.string(from: updated))"))
        }
        let r = NSMenuItem(title: "Refresh", action: #selector(refresh), keyEquivalent: "r")
        r.target = self
        menu.addItem(r)
        let o = NSMenuItem(title: "Open recall", action: #selector(openWindow), keyEquivalent: "o")
        o.target = self
        menu.addItem(o)
        menu.addItem(NSMenuItem(title: "Quit Recall", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q"))
    }

    // MARK: Actions

    final class ResolveRequest: NSObject {
        let overlap: Overlap
        init(overlap: Overlap) { self.overlap = overlap }
    }

    @objc func resolveItem(_ sender: NSMenuItem) {
        if let req = sender.representedObject as? ResolveRequest { resolve(req.overlap) }
    }

    /// Resolve: `recall resolve` messages every chat in the overlap; each reads it at its next
    /// edit, turn end or prompt. The row shows Sending… until the refresh brings back sent_at.
    func resolve(_ o: Overlap) {
        logUse("resolve")
        guard var command = API.recallCommand() else { return }
        if let at = command.lastIndex(of: "status") { command.removeSubrange(at...) }
        command += ["resolve", "--repo", o.repo, "--file", o.file, "--json"]
        store.sending.insert(o.id)
        DispatchQueue.global(qos: .userInitiated).async {
            _ = Self.run(command)
            DispatchQueue.main.async {
                self.store.sending.remove(o.id)
                self.refresh()
            }
        }
    }

    final class ChangesRequest: NSObject {
        let overlap: Overlap
        let titles: [String: String]
        init(overlap: Overlap, titles: [String: String]) { self.overlap = overlap; self.titles = titles }
    }

    // Each side's change to the file since it forked from the default branch, uncommitted
    // edits included, in one file opened in Cursor (or whatever opens .diff files).
    @objc func showChanges(_ sender: NSMenuItem) {
        guard let req = sender.representedObject as? ChangesRequest else { return }
        showChanges(req.overlap, titles: req.titles)
    }

    func showChanges(_ o: Overlap, titles: [String: String]) {
        logUse("show")
        DispatchQueue.global(qos: .userInitiated).async {
            var text = ""
            var done = Set<String>()
            for side in o.sides where !done.contains(side.checkout) {
                done.insert(side.checkout)
                let who = o.sides.filter { $0.checkout == side.checkout }.map { "“\(titles[$0.session] ?? $0.session)”" }
                text += "# \(o.file) on \(side.branch ?? "detached") (\(side.checkout))\n# changed by \(who.joined(separator: " and "))\n\n"
                // No textconv or external diff driver (a repo's own config would run a program), and a base
                // that looks like an option is not one; `--` keeps the file from being read as an option.
                let base = side.base.flatMap { $0.hasPrefix("-") ? nil : $0 } ?? "HEAD"
                let diff = Self.run(["/usr/bin/git", "-C", side.checkout, "diff", "--no-textconv", "--no-ext-diff", base, "--", o.file])
                if case .success(let data) = diff, let s = String(data: data, encoding: .utf8), !s.isEmpty {
                    text += s + "\n"
                } else {
                    text += "(no changes)\n\n"
                }
            }
            // With recall's other files, not in ~/Library/Caches.
            let dir = URL(fileURLWithPath: API.recallHome + "/cache/diffs")
            let fm = FileManager.default
            try? fm.createDirectory(at: dir, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
            // A diff holds code: drop the ones from earlier than a day ago before writing another.
            let cutoff = Date().addingTimeInterval(-86400)
            for old in (try? fm.contentsOfDirectory(at: dir, includingPropertiesForKeys: [.contentModificationDateKey])) ?? [] {
                if let m = try? old.resourceValues(forKeys: [.contentModificationDateKey]).contentModificationDate, m < cutoff {
                    try? fm.removeItem(at: old)
                }
            }
            let url = dir.appendingPathComponent("\((o.file as NSString).lastPathComponent)-both-changes.diff")
            try? fm.removeItem(at: url)
            fm.createFile(atPath: url.path, contents: Data(text.utf8), attributes: [.posixPermissions: 0o600])
            DispatchQueue.main.async {
                if let cursor = NSWorkspace.shared.urlForApplication(withBundleIdentifier: "com.todesktop.230313mzl4w4u92") {
                    NSWorkspace.shared.open([url], withApplicationAt: cursor, configuration: NSWorkspace.OpenConfiguration())
                } else {
                    NSWorkspace.shared.open(url)
                }
            }
        }
    }

    // MARK: Text

    func note(_ text: String) -> NSMenuItem {
        let i = NSMenuItem(title: text, action: nil, keyEquivalent: "")
        i.isEnabled = false
        return i
    }

    // The menu is as wide as its widest row, so every row has a length cap.
    func line(_ main: String, _ meta: String) -> NSAttributedString {
        let font = NSFont.menuFont(ofSize: 0)
        let out = NSMutableAttributedString(string: clip(main, 48), attributes: [.font: font])
        if !meta.isEmpty {
            out.append(NSAttributedString(string: "   " + clip(meta, 42), attributes: [
                .font: NSFont.systemFont(ofSize: font.pointSize - 2),
                .foregroundColor: NSColor.secondaryLabelColor,
            ]))
        }
        return out
    }
}

// `Recall --render-mark out.png` draws each level on a light and a dark menu bar at 4x, to
// compare them without a screenshot.
if CommandLine.arguments.count == 3, CommandLine.arguments[1] == "--render-mark" {
    let cell: CGFloat = 32, scale: CGFloat = 4
    let sheet = NSImage(size: NSSize(width: cell * 3 * scale, height: cell * 2 * scale), flipped: false) { _ in
        for (row, name) in [NSAppearance.Name.darkAqua, .aqua].enumerated() {
            NSAppearance(named: name)!.performAsCurrentDrawingAppearance {
                let y = CGFloat(row) * cell * scale
                (name == .darkAqua ? NSColor(white: 0.13, alpha: 1) : NSColor(white: 0.93, alpha: 1)).setFill()
                NSRect(x: 0, y: y, width: cell * 3 * scale, height: cell * scale).fill()
                for (col, level) in [Level.none, .watch, .act].enumerated() {
                    // Its own image, so the cut-outs show the bar rather than punching through it.
                    let mark = NSImage(size: NSSize(width: 18 * scale, height: 18 * scale), flipped: false) { _ in
                        let t = NSAffineTransform()
                        t.scale(by: scale * 18 / 32)
                        t.concat()
                        drawMark(fill: level == .act ? amber : .labelColor, leaves: level == .watch ? amber : nil)
                        return true
                    }
                    mark.draw(in: NSRect(x: (CGFloat(col) * cell + 7) * scale, y: y + 7 * scale, width: 18 * scale, height: 18 * scale))
                }
            }
        }
        return true
    }
    let rep = NSBitmapImageRep(data: sheet.tiffRepresentation!)!
    try! rep.representation(using: .png, properties: [:])!.write(to: URL(fileURLWithPath: CommandLine.arguments[2]))
    exit(0)
}

// `Recall --render-icon DIR` draws the app icon (board F, "a": amber on ink) at every iconset size,
// for build.sh to turn into an .icns with iconutil. The squircle is Apple's icon grid: an 824 px
// body on a 1024 px canvas, corner radius 185.4; the mark's 32-unit box is half the body.
if CommandLine.arguments.count == 3, CommandLine.arguments[1] == "--render-icon" {
    let dir = CommandLine.arguments[2]
    try? FileManager.default.createDirectory(atPath: dir, withIntermediateDirectories: true)
    for (name, px) in [("16x16", 16), ("16x16@2x", 32), ("32x32", 32), ("32x32@2x", 64), ("128x128", 128),
                       ("128x128@2x", 256), ("256x256", 256), ("256x256@2x", 512), ("512x512", 512), ("512x512@2x", 1024)] {
        let rep = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: px, pixelsHigh: px, bitsPerSample: 8, samplesPerPixel: 4,
                                   hasAlpha: true, isPlanar: false, colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0)!
        NSGraphicsContext.saveGraphicsState()
        NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: rep)
        let k = CGFloat(px) / 1024
        let body = NSRect(x: 100 * k, y: 100 * k, width: 824 * k, height: 824 * k)
        let shape = NSBezierPath(roundedRect: body, xRadius: 185.4 * k, yRadius: 185.4 * k)
        NSGradient(starting: NSColor(srgbRed: 0x1C / 255, green: 0x1C / 255, blue: 0x20 / 255, alpha: 1),
                   ending: NSColor(srgbRed: 0x0C / 255, green: 0x0C / 255, blue: 0x0E / 255, alpha: 1))!.draw(in: shape, angle: -90)
        // A 1 px inner line, inset half a pixel so it stays inside the shape.
        let line = NSBezierPath(roundedRect: body.insetBy(dx: 0.5, dy: 0.5), xRadius: 185.4 * k - 0.5, yRadius: 185.4 * k - 0.5)
        line.lineWidth = 1
        NSColor(white: 1, alpha: 0.12).setStroke()
        line.stroke()
        // The mark on its own layer, so its cut lines show the squircle rather than punching through it.
        let box = 412 * k
        let mark = NSImage(size: NSSize(width: box, height: box), flipped: false) { _ in
            let t = NSAffineTransform()
            t.scale(by: box / 32)
            t.concat()
            drawMark(fill: NSColor(srgbRed: 0xF2 / 255, green: 0xC1 / 255, blue: 0x4E / 255, alpha: 1), line: 1.2)
            return true
        }
        mark.draw(in: NSRect(x: body.midX - box / 2, y: body.midY - box / 2, width: box, height: box))
        NSGraphicsContext.restoreGraphicsState()
        try? rep.representation(using: .png, properties: [:])?.write(to: URL(fileURLWithPath: "\(dir)/icon_\(name).png"))
    }
    exit(0)
}

// `Recall --render-dmg out.png SCALE` draws the window the .dmg opens to (640 by 400 points, origin top left below),
// for release.sh. The icons themselves are Finder's, placed by dmg-settings.py at (170, 190) and (470, 190).
if CommandLine.arguments.count == 4, CommandLine.arguments[1] == "--render-dmg", let scale = Int(CommandLine.arguments[3]) {
    PaperMono.register()
    let (w, h): (CGFloat, CGFloat) = (640, 400)
    let rep = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: Int(w) * scale, pixelsHigh: Int(h) * scale, bitsPerSample: 8, samplesPerPixel: 4,
                               hasAlpha: true, isPlanar: false, colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0)!
    NSGraphicsContext.saveGraphicsState()
    NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: rep)
    let zoom = NSAffineTransform()
    zoom.scale(by: CGFloat(scale))
    zoom.concat()
    func rgb(_ hex: Int, _ a: CGFloat = 1) -> NSColor {
        NSColor(srgbRed: CGFloat(hex >> 16 & 255) / 255, green: CGFloat(hex >> 8 & 255) / 255, blue: CGFloat(hex & 255) / 255, alpha: a)
    }
    func mono(_ size: CGFloat, _ weight: CGFloat) -> NSFont {
        NSFont(descriptor: NSFontDescriptor(fontAttributes: [.family: "Paper Mono", .variation: [NSNumber(value: 0x7767_6874): weight]]), size: size)
            ?? .monospacedSystemFont(ofSize: size, weight: .regular)
    }
    func line(_ a: NSPoint, _ b: NSPoint, _ color: NSColor) {
        let path = NSBezierPath()
        path.move(to: NSPoint(x: a.x, y: h - a.y))
        path.line(to: NSPoint(x: b.x, y: h - b.y))
        path.lineWidth = 1
        color.setStroke()
        path.stroke()
    }
    let ink = 0xE8E6DF, amber = 0xF2C14E
    rgb(0x101012).setFill()
    NSRect(x: 0, y: 0, width: w, height: h).fill()
    let box: CGFloat = 20
    NSImage(size: NSSize(width: box, height: box), flipped: false) { _ in
        let t = NSAffineTransform()
        t.scale(by: box / 32)
        t.concat()
        drawMark(fill: rgb(amber), line: 1.2)
        return true
    }.draw(in: NSRect(x: 28, y: h - 22 - box, width: box, height: box))
    NSAttributedString(string: "Recall", attributes: [.font: mono(14, 600), .foregroundColor: rgb(ink)]).draw(at: NSPoint(x: 56, y: h - 41))
    line(NSPoint(x: 28, y: 58.5), NSPoint(x: 612, y: 58.5), rgb(ink, 0.16))
    // The arrow: a small amber square, a 1 px line, and a head at 45 degrees.
    rgb(amber).setFill()
    NSRect(x: 252, y: h - 193.5, width: 7, height: 7).fill()
    let arrow = rgb(ink, 0.55)
    line(NSPoint(x: 259, y: 190), NSPoint(x: 381, y: 190), arrow)
    line(NSPoint(x: 381, y: 190), NSPoint(x: 373, y: 182), arrow)
    line(NSPoint(x: 381, y: 190), NSPoint(x: 373, y: 198), arrow)
    let caption = NSAttributedString(string: "Drag to Applications", attributes: [.font: mono(13, 450), .foregroundColor: rgb(ink, 0.76)])
    caption.draw(at: NSPoint(x: (w - caption.size().width) / 2, y: h - 330))
    NSGraphicsContext.restoreGraphicsState()
    rep.size = NSSize(width: w, height: h)
    try? rep.representation(using: .png, properties: [:])?.write(to: URL(fileURLWithPath: CommandLine.arguments[2]))
    exit(0)
}

// `Recall --render-panel out.png [demo | status.json]` draws the panel in dark and light, with
// live data, the demo or a saved `recall status --json`, to judge it without opening the menu bar.
if CommandLine.arguments.count >= 3, CommandLine.arguments[1] == "--render-panel" {
    var status: Status?
    if CommandLine.arguments.count > 3, CommandLine.arguments[3] == "demo" {
        status = try? JSONDecoder().decode(Status.self, from: Data(demoStatus.utf8))
    } else if CommandLine.arguments.count > 3 {
        status = try? JSONDecoder().decode(Status.self, from: Data(contentsOf: URL(fileURLWithPath: CommandLine.arguments[3])))
    } else if case .success(let s) = App.fetch() {
        status = s
    }
    MainActor.assumeIsolated { renderPanel(to: CommandLine.arguments[2], status: status) }
    exit(0)
}

// `Recall --dump-menu` fetches once and prints the menu as text, to check it without a screen.
if CommandLine.arguments.count == 2, CommandLine.arguments[1] == "--dump-menu" {
    let a = App()
    if case .success(let s) = App.fetch() { a.status = s }
    a.rebuild()
    print("menu bar: [mark \(a.status?.level ?? "?")]")
    func dump(_ m: NSMenu, _ depth: Int) {
        for i in m.items {
            let text = i.isSeparatorItem ? "────" : (i.attributedTitle?.string ?? i.title)
            print(String(repeating: "    ", count: depth) + text + (i.isEnabled || i.isSeparatorItem ? "" : "  (disabled)"))
            if let s = i.submenu { dump(s, depth + 1) }
        }
    }
    dump(a.menu, 0)
    exit(0)
}

// `Recall --print-home` says where the app thinks home is, before anything else runs, to check that a
// sandboxed test run writes nowhere but its own folder.
if CommandLine.arguments.count == 2, CommandLine.arguments[1] == "--print-home" {
    print("NSHomeDirectory:", NSHomeDirectory())
    print("homeDirectoryForCurrentUser:", FileManager.default.homeDirectoryForCurrentUser.path)
    print("API.home:", API.home)
    print("API.recallHome:", API.recallHome)
    print("HOME:", ProcessInfo.processInfo.environment["HOME"] ?? "(unset)")
    print("CFFIXED_USER_HOME:", ProcessInfo.processInfo.environment["CFFIXED_USER_HOME"] ?? "(unset)")
    print("Tool.path:", Tool.path)
    exit(0)
}

let app = NSApplication.shared
let delegate = App()
app.delegate = delegate
app.setActivationPolicy(.accessory)
app.run()
