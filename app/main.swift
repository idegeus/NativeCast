// GPL-3.0-or-later. Menu bar app: shows the Chromecasts and lets dienst.py do the work.
import AppKit
import os
import ServiceManagement

/// Text in the user's language, from talen/<language>.lproj; English if that language is not available.
func L(_ key: String, _ args: CVarArg...) -> String {
    let text = NSLocalizedString(key, comment: "")
    return args.isEmpty ? text : String(format: text, arguments: args)
}

/// The service reports reasons in Dutch, as in the log; this maps them to translated menu texts.
func reasonKey(_ s: String) -> String {
    if s.contains("neemt geen geluid aan") { return "reason.nosound" }
    if s.contains("reageert niet meer") { return "reason.silent" }
    if s.contains("spiegel-app gesloten") { return "reason.closed" }
    if s.hasPrefix("noodrem") { return "reason.frozen" }
    if s.hasPrefix("verbinding verbroken") { return "reason.lost" }
    if s.contains("spiegel-app startte niet") || s.contains("niet aangenomen") { return "reason.refused" }
    return "reason.error"
}

struct Tv: Decodable {
    let id, naam, model, staat, uitleg: String
    let aan, speaker: Bool
    var playing: Bool { ["speelt", "verbinden", "geluid"].contains(staat) }
    var subtitle: String {
        switch staat {
        case "speelt": return L("state.mirroring")
        case "geluid": return L("state.audio")
        case "verbinden": return L("state.connecting")
        case "klaar": return uitleg.isEmpty ? model : L("state.last", L(reasonKey(uitleg)))
        case "uit": return L("state.off")
        default: return uitleg.isEmpty ? L("state.preparing") : L("state.last", L(reasonKey(uitleg)))
        }
    }
}
struct Update: Decodable { let tvs: [Tv] }

/// The familiar cast symbol on a 22 by 18 grid; the screen is filled while casting.
func castIcon(playing: Bool) -> NSImage {
    let scale = 17.0 / 22
    let image = NSImage(size: NSSize(width: 22 * scale, height: 18 * scale), flipped: false) { _ in
        let t = NSAffineTransform()
        t.scale(by: scale)
        t.concat()
        let line = NSBezierPath()
        line.lineWidth = 2
        line.move(to: NSPoint(x: 1, y: 13))
        line.line(to: NSPoint(x: 1, y: 16))
        line.appendArc(withCenter: NSPoint(x: 2, y: 16), radius: 1, startAngle: 180, endAngle: 90, clockwise: true)
        line.line(to: NSPoint(x: 20, y: 17))
        line.appendArc(withCenter: NSPoint(x: 20, y: 16), radius: 1, startAngle: 90, endAngle: 0, clockwise: true)
        line.line(to: NSPoint(x: 21, y: 2))
        line.appendArc(withCenter: NSPoint(x: 20, y: 2), radius: 1, startAngle: 0, endAngle: 270, clockwise: true)
        line.line(to: NSPoint(x: 13, y: 1))
        for radius in [6.0, 10.0] {
            line.move(to: NSPoint(x: 0, y: radius))
            line.appendArc(withCenter: .zero, radius: radius, startAngle: 90, endAngle: 0, clockwise: true)
        }
        line.stroke()
        let fill = NSBezierPath()
        fill.move(to: .zero)
        fill.appendArc(withCenter: .zero, radius: 3, startAngle: 0, endAngle: 90)
        fill.close()
        if playing {  // the screen, with the waves left out
            fill.move(to: NSPoint(x: 4, y: 14))
            fill.line(to: NSPoint(x: 18, y: 14))
            fill.line(to: NSPoint(x: 18, y: 4))
            fill.line(to: NSPoint(x: 12.37, y: 4))
            fill.appendArc(withCenter: .zero, radius: 13, startAngle: 17.9, endAngle: 72.1)
            fill.close()
        }
        fill.fill()
        return true
    }
    image.isTemplate = true  // macOS adapts the colour to light and dark
    image.accessibilityDescription = "NativeCast"
    return image
}

/// What should happen to the TV's display once casting starts.
enum ScreenMode: String, CaseIterable {
    case system = "macos", mirror = "dupliceren", extend = "uitbreiden"
    var title: String {
        switch self {
        case .system: return L("mode.system")
        case .mirror: return L("mode.mirror")
        case .extend: return L("mode.extend")
        }
    }
}

struct Display: Equatable {
    let id, mirrors: CGDirectDisplayID
    let airplay: Bool
}

/// Decides which display to change, and to what (0 = extend). Returns nil when in doubt: then we leave the displays alone.
func screenChange(_ mode: ScreenMode, online: [Display], main: CGDirectDisplayID)
    -> (display: CGDirectDisplayID, mirror: CGDirectDisplayID)? {
    let airplay = online.filter(\.airplay)
    guard mode != .system, airplay.count == 1, let tv = airplay.first else { return nil }
    // Another display follows the TV, or the TV is the main display: someone chose that on purpose
    if online.contains(where: { $0.mirrors == tv.id }) || tv.id == main { return nil }
    if mode == .mirror { return tv.mirrors == 0 ? (tv.id, main) : nil }
    return tv.mirrors != 0 ? (tv.id, 0) : nil
}

func onlineDisplays() -> [Display] {
    var ids = [CGDirectDisplayID](repeating: 0, count: 32), n: UInt32 = 0
    guard CGGetOnlineDisplayList(32, &ids, &n) == .success else { return [] }
    return ids.prefix(Int(n)).map {
        // macOS gives every AirPlay display vendor 'aapl' and model 'airp'
        Display(id: $0, mirrors: CGDisplayMirrorsDisplay($0),
                airplay: CGDisplayVendorNumber($0) == 0x6161_706C && CGDisplayModelNumber($0) == 0x6169_7270)
    }
}

func apply(_ mode: ScreenMode) {
    let log = Logger(subsystem: "local.nativecast", category: "scherm")
    guard let change = screenChange(mode, online: onlineDisplays(), main: CGMainDisplayID()) else {
        log.notice("\(mode.rawValue, privacy: .public): niets te doen")
        return
    }
    var config: CGDisplayConfigRef?
    guard CGBeginDisplayConfiguration(&config) == .success, let config else { return }
    guard CGConfigureDisplayMirrorOfDisplay(config, change.display, change.mirror) == .success else {
        CGCancelDisplayConfiguration(config)
        log.error("\(mode.rawValue, privacy: .public): geweigerd")
        return
    }
    let result = CGCompleteDisplayConfiguration(config, .forSession)
    log.notice("\(mode.rawValue, privacy: .public): scherm \(change.display) -> \(change.mirror), resultaat \(result.rawValue)")
}

@MainActor
final class App: NSObject, NSApplicationDelegate, NSMenuDelegate {
    let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
    let menu = NSMenu()
    var tvs: [Tv] = []
    var service: Process?
    var input: FileHandle?
    var problem: String?
    var quitting = false
    var restarts = 0
    let defaults = UserDefaults.standard

    var off: [String] {
        get { defaults.stringArray(forKey: "uit") ?? [] }
        set { defaults.set(newValue, forKey: "uit") }
    }
    var screenMode: ScreenMode {
        get { ScreenMode(rawValue: defaults.string(forKey: "scherm") ?? "") ?? .system }
        set { defaults.set(newValue.rawValue, forKey: "scherm") }
    }

    func applicationDidFinishLaunching(_: Notification) {
        menu.delegate = self
        menu.autoenablesItems = false
        item.menu = menu
        if !defaults.bool(forKey: "eerderGestart") {
            defaults.set(true, forKey: "eerderGestart")
            if Bundle.main.bundlePath.contains("/Applications/") { try? SMAppService.mainApp.register() }
        }
        startService()
        refresh()
    }

    // MARK: dienst.py

    func startService() {
        let resources = Bundle.main.resourceURL!
        let home = resources.appendingPathComponent("python")
        let python = home.appendingPathComponent("bin/python3")
        guard FileManager.default.isExecutableFile(atPath: python.path) else {
            problem = L("problem.python")
            return
        }
        let p = Process(), toService = Pipe(), fromService = Pipe()
        p.executableURL = python
        p.arguments = ["-s", "-u", resources.appendingPathComponent("src/dienst.py").path]
        var env = ProcessInfo.processInfo.environment
        env["PYTHONPATH"] = nil
        env["PYTHONHOME"] = home.path
        env["PYTHONDONTWRITEBYTECODE"] = "1"  // otherwise the signed app would change
        p.environment = env
        p.standardInput = toService
        p.standardOutput = fromService
        p.standardError = FileHandle.nullDevice
        p.terminationHandler = { p in
            let code = p.terminationStatus
            Task { @MainActor in self.serviceEnded(code) }
        }
        do { try p.run() } catch {
            problem = L("problem.start", error.localizedDescription)
            return
        }
        service = p
        input = toService.fileHandleForWriting
        problem = nil
        send(["uit": off])
        let output = fromService.fileHandleForReading
        Thread.detachNewThread {
            var buffer = Data()
            while case let part = output.availableData, !part.isEmpty {
                buffer.append(part)
                while let end = buffer.firstIndex(of: 10) {
                    let line = Data(buffer[buffer.startIndex..<end])
                    buffer = Data(buffer[buffer.index(after: end)...])
                    if let update = try? JSONDecoder().decode(Update.self, from: line) {
                        Task { @MainActor in
                            let before = Set(self.tvs.filter { $0.staat == "speelt" }.map(\.id))
                            self.tvs = update.tvs
                            // Only at the start; if the user switches later, that choice stays
                            if update.tvs.contains(where: { $0.staat == "speelt" && !before.contains($0.id) }) {
                                apply(self.screenMode)
                            }
                            self.refresh()
                        }
                    }
                }
            }
        }
    }

    func serviceEnded(_ code: Int32) {
        service = nil
        input = nil
        tvs = []
        if quitting {
            NSApp.reply(toApplicationShouldTerminate: true)
            return
        }
        restarts += 1
        problem = code == 3 ? L("problem.running") : L("problem.stopped", code)
        refresh()
        DispatchQueue.main.asyncAfter(deadline: .now() + Double(min(60, 2 << min(restarts, 5)))) {
            if self.service == nil && !self.quitting { self.startService(); self.refresh() }
        }
    }

    func send(_ message: [String: Any]) {
        guard let input, var data = try? JSONSerialization.data(withJSONObject: message) else { return }
        data.append(10)
        try? input.write(contentsOf: data)
    }

    func applicationShouldTerminate(_: NSApplication) -> NSApplication.TerminateReply {
        guard service != nil else { return .terminateNow }
        quitting = true
        try? input?.close()  // dienst.py then closes every TV cleanly
        return .terminateLater
    }

    // MARK: menu

    func refresh() {
        let playing = tvs.contains(where: \.playing)
        item.button?.image = castIcon(playing: playing)
        build()
    }

    func menuNeedsUpdate(_: NSMenu) { build() }

    func add(_ title: String, _ action: Selector? = nil, subtitle: String? = nil, key: String = "", object: Any? = nil) -> NSMenuItem {
        let i = NSMenuItem(title: title, action: action, keyEquivalent: key)
        i.target = self
        i.isEnabled = action != nil
        i.subtitle = subtitle
        i.representedObject = object
        menu.addItem(i)
        return i
    }

    func build() {
        menu.removeAllItems()
        if let problem {
            _ = add(problem)
        } else if tvs.isEmpty {
            _ = add(L("menu.searching"))
        } else {
            for tv in tvs where tv.playing { _ = add(L("menu.stop", tv.naam), #selector(stopTv), object: tv.id) }
            if menu.items.isEmpty { _ = add(L("menu.choose")) }
            for (title, group) in [(L("menu.screens"), tvs.filter { !$0.speaker }), (L("menu.speakers"), tvs.filter(\.speaker))]
            where !group.isEmpty {
                menu.addItem(.separator())
                menu.addItem(.sectionHeader(title: title))
                for tv in group { add(tv.naam, #selector(toggleTv), subtitle: tv.subtitle, object: tv.id).state = tv.aan ? .on : .off }
            }
        }
        menu.addItem(.separator())
        let modes = NSMenu()
        for mode in ScreenMode.allCases {
            let i = NSMenuItem(title: mode.title, action: #selector(chooseMode), keyEquivalent: "")
            i.target = self
            i.representedObject = mode.rawValue
            i.state = mode == screenMode ? .on : .off
            modes.addItem(i)
        }
        let choice = add(L("mode.title"))
        choice.isEnabled = true
        choice.submenu = modes
        _ = add(L("menu.search"), #selector(search))
        _ = add(L("menu.displays"), #selector(displays))
        _ = add(L("menu.logs"), #selector(logs))
        let login = SMAppService.mainApp.status
        add(L("menu.login"), #selector(toggleLogin),
            subtitle: login == .requiresApproval ? L("menu.login.approve") : nil).state = login == .enabled ? .on : .off
        menu.addItem(.separator())
        _ = add(L("menu.quit"), #selector(NSApplication.terminate(_:)), key: "q")
        menu.items.last?.target = NSApp
    }

    @objc func stopTv(_ sender: NSMenuItem) { send(["stop": sender.representedObject as! String]) }

    @objc func toggleTv(_ sender: NSMenuItem) {
        let id = sender.representedObject as! String
        off = off.contains(id) ? off.filter { $0 != id } : off + [id]
        send(["uit": off])
    }

    @objc func chooseMode(_ sender: NSMenuItem) {
        screenMode = ScreenMode(rawValue: sender.representedObject as! String) ?? .system
        if tvs.contains(where: { $0.staat == "speelt" }) { apply(screenMode) }  // already casting: apply right away
    }

    @objc func search() { send(["zoek": true]) }

    @objc func displays() {
        NSWorkspace.shared.open(URL(string: "x-apple.systempreferences:com.apple.Displays-Settings.extension")!)
    }

    @objc func logs() {
        NSWorkspace.shared.open(FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/Logs/NativeCast"))
    }

    @objc func toggleLogin() {
        let login = SMAppService.mainApp
        do {
            if login.status == .enabled { try login.unregister() }
            else if login.status == .requiresApproval { SMAppService.openSystemSettingsLoginItems() }
            else { try login.register() }
        } catch {
            let alert = NSAlert(error: error)
            NSApp.activate()
            alert.runModal()
        }
    }
}

let app = NSApplication.shared
let delegate = MainActor.assumeIsolated { App() }
app.delegate = delegate
app.run()
