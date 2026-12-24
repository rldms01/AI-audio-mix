"""python -m aimix [--demo] [--ip ADDRESS] [--lan] | restore [FILE]"""
import argparse
import os
import sys
import threading
import time
import traceback
import webbrowser

from . import web, xair
from .engine import Engine, load_config, restore_file, save_json

MODELS = ("XR18", "X18", "MR18")


class App:
    def __init__(self, cfg, data, port):
        self.cfg, self.data, self.port = cfg, data, port
        self.link = self.engine = None
        self.note = "Looking for the mixer..."
        self.stop = threading.Event()

    def _save(self):
        if self.data:
            save_json(os.path.join(self.data, "settings.json"), self.cfg)

    def connect(self):
        ips = [self.cfg["ip"]] if self.cfg["ip"] else [f[0] for f in xair.discover()]
        for ip in ips:
            link = xair.UdpLink(ip, self.port)
            info = link.hello()
            if info and info[2].upper() in MODELS:
                engine = Engine(link.mixer, self.cfg, self.data or os.path.join(os.path.expanduser("~"), ".aimix-demo"))
                if not engine.scan():
                    self.link, self.engine = link, engine
                    engine.say("Connected to %s (%s) at %s" % (info[1], info[2], ip))
                    return True
            elif info:
                self.note = "Found a %s, but this program needs an XR18, X18 or MR18." % info[2]
            link.close()
        return False

    def run(self):
        """Background loop: connect, then listen and mix 20+ times a second."""
        while not self.stop.is_set():
            if not self.engine:
                if not self.connect():
                    if self.cfg["ip"]:
                        self.note = "No answer from the mixer at %s. Is this computer on the mixer's network?" % self.cfg["ip"]
                    elif not self.note.startswith("Found"):
                        self.note = "No mixer found yet. Join this computer to the mixer's network, or type its address below."
                    self.stop.wait(2)
                continue
            try:
                self.link.mixer.keepalive()
                self.engine.tick()
            except Exception as e:
                # Never leave a half-understood state running on a live desk: stop moving things.
                traceback.print_exc()
                self.engine.pause()
                self.engine.message = "The AI hit a problem and stopped (%r). The mix stays as it is. Press Start to retry." % e
            time.sleep(0.02)

    def status(self):
        if not self.engine:
            return {"online": False, "searching": True, "message": self.note, "ip": self.cfg["ip"]}
        return self.engine.status()

    def command(self, path, body):
        if path == "/api/connect":
            ip = str(body.get("ip", "")).strip()
            if ip and not (ip.count(".") == 3 and all(p.isdigit() and int(p) < 256 for p in ip.split("."))):
                return {"error": "That does not look like an address such as 192.168.1.1"}
            self.cfg["ip"], self.note = ip, "Looking for the mixer..."
            self._save()
            return {"ok": True}
        if not self.engine:
            return {"error": "Not connected to the mixer yet."}
        if path == "/api/start":
            return self.engine.start(force=body.get("force") is True)
        if path == "/api/pause":
            self.engine.pause()
            return {"ok": True}
        if path == "/api/undo":
            return self.engine.undo()
        if path == "/api/channel":
            result = self.engine.set_channel(int(body["n"]), body.get("role"), body.get("hands_off"))
            self._save()
            return result
        if path == "/api/options":
            if isinstance(body.get("shape_channels"), bool):
                self.cfg["shape_channels"] = body["shape_channels"]
                with self.engine.lock:
                    if not body["shape_channels"]:
                        for part in ("eq", "dyn", "gate", "preamp"):
                            for ch in range(1, 17):
                                self.engine.ramps.drop("/ch/%02d/%s" % (ch, part))
                self._save()
            return {"ok": True}
        return None


def restore(args):
    files = sorted(f for f in os.listdir(args.data) if f.startswith("backup-")) if os.path.isdir(args.data) else []
    path = args.file or (os.path.join(args.data, files[-1]) if files else None)
    if not path:
        sys.exit("No backup found.")
    found = [args.ip] if args.ip else [f[0] for f in xair.discover()]
    if not found:
        sys.exit("No mixer found. Add --ip followed by its address.")
    link = xair.UdpLink(found[0])
    if not link.hello():
        sys.exit("The mixer at %s does not answer." % found[0])
    failed = restore_file(link.mixer, path)
    link.close()
    sys.exit("%d settings could not be restored; run this again." % len(failed) if failed else "Restored " + path)


def main():
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    p = argparse.ArgumentParser(prog="aimix", description="AI auto-mixer for the XR18 livestream")
    p.add_argument("action", nargs="?", choices=["run", "restore"], default="run")
    p.add_argument("file", nargs="?", help="backup file for 'restore' (default: the newest)")
    p.add_argument("--demo", action="store_true", help="try it with a pretend mixer and band")
    p.add_argument("--ip", default="", help="mixer address (default: search the network)")
    p.add_argument("--port", type=int, default=8018, help="dashboard port")
    p.add_argument("--lan", action="store_true", help="let phones/tablets on this network open the dashboard")
    p.add_argument("--no-browser", action="store_true")
    p.add_argument("--data", default=os.path.join(here, "aimix-data"), help="where settings and backups are kept")
    args = p.parse_args()
    if args.action == "restore":
        return restore(args)

    osc_port = xair.PORT
    if args.demo:
        from .fake import FakeServer
        demo = FakeServer()
        osc_port = demo.port
        cfg = load_config("")
        cfg["ip"] = "127.0.0.1"
    else:
        cfg = load_config(os.path.join(args.data, "settings.json"))
        cfg["ip"] = args.ip or cfg["ip"]
    app = App(cfg, None if args.demo else args.data, osc_port)
    try:
        server = web.make_server(app, args.port, args.lan)
    except OSError:
        sys.exit("AI Mix already seems to be running. Open http://localhost:%d" % args.port)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    worker = threading.Thread(target=app.run, daemon=True)
    worker.start()
    url = "http://localhost:%d" % args.port
    print("\n  AI Mix is running%s.\n  Dashboard: %s\n  Keep this window open during the service. Ctrl+C stops it.\n" % (
        " (DEMO - no real mixer)" if args.demo else "", url))
    if not args.no_browser:
        webbrowser.open(url)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("Stopping. The mix stays as it is...")
        app.stop.set()
        worker.join(3)
        if app.engine:
            app.engine.pause()
        if app.link:
            app.link.close(linger=0 if args.demo else 6)


if __name__ == "__main__":
    main()
