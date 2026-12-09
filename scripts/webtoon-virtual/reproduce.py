#!/usr/bin/env python3
"""Exercise the published Webtoon viewer link in NectarLink on one test AVD."""
import argparse
import csv
import io
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import time
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.request import urlopen
import xml.etree.ElementTree as ET

from PIL import Image, ImageChops, ImageStat
import zxingcpp


PHONE = "app.nectarlink"
WEBTOON = "com.nhn.android.webtoon"
CONTROL = "org.example.displayhandoff"
CHROME = "com.android.chrome"
TEST_PACKAGES = (WEBTOON, CONTROL, CHROME)
PUBLIC_EPISODE = "https://m.comic.naver.com/webtoon/detail?titleId=783053&no=86"
VIEWER_LINK = "webtoonkr://contentViewer?version=3&titleId=783053&no=86&league=WEBTOON"
LIST_LINK = "webtoonkr://contentList?version=2&league=WEBTOON&titleId=783053"
PAIR_COMPONENT = "app.nectarlink/.android.ui.MainActivity"


class Blocked(Exception):
    pass


def run(*args, timeout=25, source=None):
    # Captured output is never automatically echoed: Android startup and
    # activity logs can carry the transient pairing URI.
    return subprocess.run(
        args, input=source, capture_output=True, timeout=timeout, check=False
    )


def sanitize(text):
    return re.sub(r"(?:nectarlink|webtoonkr)://[^\s,}]+", "[app link]", text)


def result_text(result):
    return sanitize((result.stdout + result.stderr).decode(errors="replace")).strip()


def eventually(probe, seconds, condition):
    stop = time.monotonic() + seconds
    while time.monotonic() < stop:
        try:
            result = probe()
            if result:
                return result
        except subprocess.TimeoutExpired:
            pass
        time.sleep(1.25)
    raise Blocked(condition)


def center(rect):
    left, top, right, bottom = rect
    return (left + right) // 2, (top + bottom) // 2


def normalize(text):
    return re.sub(r"[^\w ]+", "", text.lower()).strip()


class Trial:
    def __init__(self, serial, display, output):
        if not re.fullmatch(r"emulator-\d+", serial):
            raise Blocked("This test requires an isolated Android emulator serial.")
        self.adb = ("adb", "-s", serial)
        self.display = display
        self.output = output
        self.outcomes = []
        self.main_window = None
        self.search_field = None

    def note(self, line):
        line = sanitize(line)
        print(line, flush=True)
        self.outcomes.append(line)

    def shell(self, *args, timeout=25):
        return run(*self.adb, "shell", shlex.join(args), timeout=timeout)

    def desktop_image(self):
        result = run(
            "ffmpeg", "-nostdin", "-loglevel", "error", "-f", "x11grab",
            "-draw_mouse", "0", "-video_size", "1440x1000", "-i", self.display,
            "-frames:v", "1", "-f", "image2pipe", "-vcodec", "png",
            "-threads", "1", "pipe:1", timeout=9
        )
        if result.returncode != 0:
            raise Blocked("The isolated NectarLink desktop could not be captured.")
        with Image.open(io.BytesIO(result.stdout)) as frame:
            return frame.copy()

    def android_image(self):
        result = run(*self.adb, "exec-out", "screencap", "-p", timeout=15)
        if result.returncode:
            raise Blocked("The emulator screen could not be captured.")
        with Image.open(io.BytesIO(result.stdout)) as frame:
            return frame.copy()

    def desktop_lines(self, image=None):
        image = image if image is not None else self.desktop_image()
        buffer = io.BytesIO()
        image.resize((image.width * 2, image.height * 2)).save(buffer, "PNG")
        result = run(
            "tesseract", "stdin", "stdout", "--psm", "11", "tsv",
            source=buffer.getvalue(), timeout=12
        )
        groups = {}
        for word in csv.DictReader(
            result.stdout.decode(errors="replace").splitlines(), delimiter="\t"
        ):
            if not word.get("text", "").strip() or word["conf"] in ("-1", ""):
                continue
            key = tuple(word[name] for name in ("block_num", "par_num", "line_num"))
            left, top, width, height = (
                int(word[name]) // 2 for name in ("left", "top", "width", "height")
            )
            groups.setdefault(key, []).append(
                (word["text"], (left, top, left + width, top + height))
            )
        return [
            (
                " ".join(word for word, _ in words),
                (
                    min(box[0] for _, box in words),
                    min(box[1] for _, box in words),
                    max(box[2] for _, box in words),
                    max(box[3] for _, box in words),
                ),
            )
            for words in groups.values()
        ]

    def desktop_click(self, box):
        x, y = center(box)
        run("xdotool", "mousemove", str(x), str(y), "click", "1")

    def desktop_label(self, pattern, image=None, region=None):
        for label, box in self.desktop_lines(image):
            if re.fullmatch(pattern, normalize(label)) is None:
                continue
            x, y = center(box)
            if not region or (region[0] <= x <= region[2] and region[1] <= y <= region[3]):
                return box
        return None

    def visible_windows(self):
        result = run("xdotool", "search", "--onlyvisible", "--name", ".")
        return set(result.stdout.decode().split())

    def window_title(self, window):
        return result_text(run("xdotool", "getwindowname", window))

    def window_geometry(self, window):
        if not window:
            return None
        output = run("xdotool", "getwindowgeometry", "--shell", window).stdout.decode()
        fields = dict(re.findall(r"^([A-Z]+)=(-?\d+)$", output, re.M))
        if not all(key in fields for key in ("X", "Y", "WIDTH", "HEIGHT")):
            return None
        return tuple(int(fields[key]) for key in ("X", "Y", "WIDTH", "HEIGHT"))

    def window_box(self, window):
        geometry = self.window_geometry(window)
        if not geometry:
            return None
        x, y, width, height = geometry
        if width < 120 or height < 220:
            return None
        return (max(0, x + 8), max(0, y + 64), min(1440, x + width - 8), min(1000, y + height - 12))

    def android_ui(self):
        result = self.shell("uiautomator", "dump", "/sdcard/window-test.xml", timeout=10)
        if result.returncode:
            return []
        data = self.shell("cat", "/sdcard/window-test.xml", timeout=6).stdout
        try:
            ui = ET.fromstring(data)
        except ET.ParseError:
            return []
        nodes = []
        for node in ui.iter("node"):
            box = tuple(map(int, re.findall(r"\d+", node.get("bounds", ""))))
            if len(box) == 4:
                nodes.append((node.get("text", ""), node.get("resource-id", ""), box))
        return nodes

    def android_click(self, box):
        x, y = center(box)
        self.shell("input", "tap", str(x), str(y), timeout=12)

    def pair(self):
        self.main_window = eventually(
            lambda: next(
                (wid for wid in self.visible_windows() if "nectarlink" in self.window_title(wid).lower()),
                None,
            ),
            30,
            "NectarLink desktop did not open.",
        )

        geometry = self.window_geometry(self.main_window)
        if geometry:
            x, y, width, height = geometry
            self.note(f"Fresh desktop window: {width}x{height}.")
            # The runner uses a disposable first-run profile. Open its setup
            # and pairing controls directly if text recognition misses them.
            run("xdotool", "mousemove", str(x + round(width * 0.935)),
                str(y + round(height * 0.097)), "click", "1")
            time.sleep(1.8)
            if not zxingcpp.read_barcode(self.desktop_image()):
                run("xdotool", "mousemove", str(x + round(width * 0.908)),
                    str(y + round(height * 0.284)), "click", "1")
                time.sleep(1.8)

        def qr_button():
            image = self.desktop_image()
            barcode = zxingcpp.read_barcode(image)
            if barcode and barcode.text.startswith("nectarlink://pair?"):
                return barcode.text
            box = self.desktop_label(r"(?:[a-z] )?(?:skip setup|pair a phone|pair phone|pair with a phone)", image)
            if box:
                self.desktop_click(box)
            return None

        raw_link = eventually(qr_button, 50, "The desktop QR pairing prompt did not appear.")
        uri = urlsplit(raw_link)
        fields = dict(parse_qsl(uri.query, keep_blank_values=True))
        addresses = fields.get("a", "")
        port = addresses.split(",", 1)[0].rpartition(":")[2]
        if port.isdigit() and 0 < int(port) <= 65535:
            fields["a"] = f"10.0.2.2:{port},{addresses}"
        link = urlunsplit(uri._replace(query=urlencode(fields)))
        launch = self.shell("am", "start", "-a", "android.intent.action.VIEW", "-d", link, "-n", PAIR_COMPONENT)
        if launch.returncode or b"Error:" in launch.stdout:
            raise Blocked("Android could not launch the official pairing confirmation.")

        def phone_consent():
            nodes = self.android_ui()
            labels = {normalize(label) for label, _, _ in nodes if label}
            for label, resource, box in nodes:
                if resource.endswith(":id/permission_allow_button") and any(
                    "nectarlink" in item and ("notification" in item or "nearby devices" in item)
                    for item in labels
                ):
                    self.android_click(box)
                    return False
                if normalize(label) == "wait" and any("isnt responding" in item for item in labels):
                    self.android_click(box)
                    return False
                if normalize(label) == "pair" and any("pair with " in item for item in labels):
                    self.android_click(box)
                    return True
            return False

        eventually(phone_consent, 75, "The emulator did not show the explicit NectarLink pairing consent.")
        self.note("Confirmed the isolated phone's NectarLink pairing prompt.")

        def paired():
            image = self.desktop_image()
            code = zxingcpp.read_barcode(image)
            if code and code.text.startswith("nectarlink://pair?"):
                return False
            lines = {normalize(text) for text, _ in self.desktop_lines(image)}
            if any("pairing didnt work" in line for line in lines):
                raise Blocked("Desktop pairing failed after phone approval.")
            if any("check the code" in line for line in lines):
                raise Blocked("NectarLink requested a second code comparison that this test cannot verify.")
            # NectarLink dismisses the QR dialog only after the pair succeeds.
            return bool(lines) and not any(
                "scan with your phone" in line or "no phone paired" in line for line in lines
            )

        try:
            eventually(paired, 80, "The PC did not confirm the approved phone pairing.")
        except Blocked:
            patterns = re.compile(r"couldn.t start|ecdsa|failed|pair again|timed out|unreachable", re.I)
            for label, _, _ in self.android_ui():
                if patterns.search(label):
                    self.note("Phone pairing status: " + label[:190])
            raise
        self.note("The desktop dismissed its pairing dialog after approval.")

    def activity_trace(self):
        raw = self.shell("dumpsys", "activity", "activities", timeout=15).stdout.decode(errors="replace")
        output = []
        current = None
        for line in raw.splitlines():
            display = re.match(r"\s*Display #?(\d+)\b", line)
            if display:
                current = int(display[1])
            if current is None or not any(pkg in line for pkg in TEST_PACKAGES):
                continue
            if any(item in line for item in ("topResumedActivity=", "mResumedActivity", "Hist ", "* Task{")):
                output.append((current, sanitize(line.strip())))
        return output

    def capture(self, phase):
        trace = self.activity_trace()
        flags = []
        window = self.shell("dumpsys", "window", "windows", timeout=15).stdout.decode(errors="replace")
        in_test_window = False
        for line in window.splitlines():
            if re.match(r"\s*Window #\d+ Window\{", line):
                in_test_window = any(pkg in line for pkg in TEST_PACKAGES)
                if in_test_window:
                    flags.append(sanitize(line.strip()))
            elif in_test_window and re.search(
                r"mDisplayId=|\bfl=|FLAG_SECURE|isSecure|canDisplayOnRemoteDevices|mHasSurface=|mViewVisibility=", line
            ):
                flags.append(sanitize(line.strip()))
        displays = self.shell("dumpsys", "window", "displays", timeout=15).stdout.decode(errors="replace")
        display_lines = [
            sanitize(line.strip()) for line in displays.splitlines()
            if re.search(r"Display: mDisplayId|DisplayContent|mDisplayInfo=|mCurrentFocus=", line)
        ]
        data = [f"display {display}: {line}" for display, line in trace] + flags + display_lines
        (self.output / f"{phase}.txt").write_text("\n".join(data) + "\n")
        return trace

    def capture_logs(self):
        result = run(
            *self.adb, "logcat", "-d", "-t", "3500", "-s", "ActivityTaskManager",
            "AndroidRuntime", "WindowManager", "DisplayManagerService",
            "GenericWindowPolicyController", "VirtualDeviceManagerService", "Webtoon",
            timeout=20
        )
        terms = re.compile(
            r"com\.nhn\.android\.webtoon|org\.example\.displayhandoff|canDisplayOnRemoteDevices"
            r"|FLAG_SECURE|not allowed to launch on|Display .*removed|START.*display", re.I
        )
        lines = [line for line in result_text(result).splitlines() if terms.search(line)]
        (self.output / "relevant-logcat.txt").write_text("\n".join(lines) + "\n")

    def open_apps(self):
        left = self.desktop_label(r"apps", region=(0, 0, 440, 1000))
        if left is None:
            raise Blocked("Apps was not found in the desktop navigation.")
        self.desktop_click(left)

        def search_box():
            return self.desktop_label(r"search.*apps", region=(220, 120, 1440, 510))

        self.search_field = eventually(
            search_box, 100,
            "The desktop did not expose its phone Apps search. Check the USB/Elevated capability for this paired AVD."
        )

    def open_window(self, package):
        before = self.visible_windows()
        self.desktop_click(self.search_field)
        run("xdotool", "key", "ctrl+a")
        run("xdotool", "type", "--clearmodifiers", package)
        time.sleep(3)
        run("xdotool", "key", "Return")
        result = eventually(
            lambda: next(
                (
                    display for display, line in self.activity_trace()
                    if display > 0 and package in line and (
                        "topResumedActivity" in line or "mResumedActivity" in line or "* Hist" in line
                    )
                ),
                None,
            ),
            65, f"{package} did not appear on a NectarLink virtual display."
        )
        def find_new_window():
            candidates = self.visible_windows() - before
            return next((wid for wid in candidates if self.window_box(wid)), None)

        try:
            window = eventually(find_new_window, 8, "No separate desktop surface was identified.")
        except Blocked:
            window = None
        self.note(f"Desktop Apps opened {package} on Android display {result}.")
        return result, window

    def frame_stats(self, label, desktop_window=None):
        if desktop_window:
            box = self.window_box(desktop_window)
            if not box or box[2] <= box[0] or box[3] <= box[1]:
                self.note(f"{label}: the desktop window could not be measured.")
                return
            image = self.desktop_image().crop(box)
        else:
            image = self.android_image()
            image = image.crop((image.width // 20, image.height // 10, image.width * 19 // 20, image.height * 9 // 10))
        histogram = image.convert("L").histogram()
        total = sum(histogram)
        self.note(f"{label}: frame {image.width}x{image.height}, luma < 12: {sum(histogram[:12]) / total:.1%}.")

    def route(self, display, link, phase):
        args = ["am", "start", "-W"]
        if display:
            args += ["--display", str(display)]
        result = self.shell(
            *args, "-a", "android.intent.action.VIEW", "-d", link, "-p", WEBTOON,
            timeout=45
        )
        (self.output / f"{phase}-launch.txt").write_text(result_text(result) + "\n")
        time.sleep(12)
        trace = self.capture(phase)
        viewers = sorted({where for where, line in trace if ".viewer." in line.lower() or "ViewerActivity" in line})
        self.note(f"{phase}: viewer activity display IDs {viewers}; requested display {display}.")
        return viewers

    def close_window(self, window):
        if window:
            run("xdotool", "windowclose", window)
        time.sleep(2)
        if self.main_window:
            run("xdotool", "windowfocus", self.main_window)

    def baseline(self):
        self.shell("am", "force-stop", WEBTOON)
        self.route(0, VIEWER_LINK, "physical-viewer")
        self.frame_stats("Default display after viewer link")
        self.shell("am", "force-stop", WEBTOON)

    def chrome_first_run(self):
        if "package:" not in result_text(self.shell("pm", "path", CHROME)):
            raise Blocked("Chrome is not installed on the test emulator.")
        launch = self.shell("am", "start", "-a", "android.intent.action.MAIN",
                            "-c", "android.intent.category.LAUNCHER", "-p", CHROME)
        if launch.returncode:
            raise Blocked("Chrome could not start for ordinary first-run setup.")
        optional = {
            "use without an account", "continue without an account", "no thanks",
            "not now", "maybe later", "skip", "got it",
        }

        def browser_ready():
            for label, _, box in self.android_ui():
                if normalize(label) in optional:
                    self.android_click(box)
                    return False
            return any(
                display == 0 and CHROME in line and "resumedactivity" in line.lower()
                and "firstrun" not in line.lower()
                for display, line in self.activity_trace()
            )

        eventually(browser_ready, 55, "Chrome did not finish ordinary first-run setup without signing in.")
        self.shell("am", "force-stop", CHROME)

    def chrome_panel_counts(self):
        try:
            import websocket
        except ImportError:
            self.note("Chrome DOM measurement needs optional websocket-client.")
            return None

        port = result_text(run(*self.adb, "forward", "tcp:0", "localabstract:chrome_devtools_remote"))
        if not port.isdecimal():
            return None
        # Read presentation metadata from the browser's standard debugging
        # interface. Never extract panel URLs, images, or page text.
        expression = """(() => {
          const meta = document.querySelector('meta[name="web-pv"]');
          const page = meta ? meta.dataset.page : '';
          const params = JSON.parse(meta?.dataset.params || '{}');
          const panels = Array.from(document.querySelectorAll('img.toon_image'));
          const rendered = panels.filter(img => img.complete && img.naturalWidth >= 200);
          return {
            episode: page === "MW_VIEWER" && String(params.titleNo) === "783053" &&
              String(params.episodeNo) === "86" && document.title.includes("86"),
            loaded: rendered.length,
            visible: rendered.filter(img => {
              const box = img.getBoundingClientRect();
              return box.height > 30 && box.bottom > 0 && box.top < innerHeight;
            }).length,
          };
        })()"""
        origin = f"127.0.0.1:{port}"
        try:
            with urlopen(f"http://{origin}/json/list", timeout=4) as response:
                tabs = json.load(response)
            for tab in tabs:
                page_url = urlsplit(tab.get("url", ""))
                params = dict(parse_qsl(page_url.query))
                if (page_url.hostname != "m.comic.naver.com" or page_url.path != "/webtoon/detail"
                        or params.get("titleId") != "783053" or params.get("no") != "86"):
                    continue
                session = urlsplit(tab.get("webSocketDebuggerUrl", ""))
                if session.scheme != "ws" or session.netloc != origin:
                    continue
                socket = websocket.create_connection(session.geturl(), timeout=5, suppress_origin=True)
                try:
                    socket.send(json.dumps({
                        "id": 1, "method": "Runtime.evaluate",
                        "params": {"expression": expression, "returnByValue": True},
                    }))
                    answer = json.loads(socket.recv())
                    counts = answer.get("result", {}).get("result", {}).get("value", {})
                    if answer.get("id") == 1 and set(counts) == {"episode", "loaded", "visible"}:
                        return counts
                finally:
                    socket.close()
        except (OSError, ValueError, websocket.WebSocketException):
            return None
        finally:
            run(*self.adb, "forward", "--remove", f"tcp:{port}")
        return None

    def chrome_frame(self, desktop_window):
        box = self.window_box(desktop_window)
        if not box or box[2] <= box[0] or box[3] <= box[1]:
            raise Blocked("Chrome has no measurable desktop app-window body.")
        frame = self.desktop_image().crop(box)
        body = frame.crop((frame.width // 8, frame.height // 5, frame.width * 7 // 8, frame.height * 9 // 10))
        return frame, body.convert("L")

    def public_web_on_phone(self):
        self.chrome_first_run()
        launch = self.shell("am", "start", "-W", "--display", "0",
                            "-a", "android.intent.action.VIEW", "-d", PUBLIC_EPISODE, "-p", CHROME,
                            timeout=40)
        if launch.returncode or b"Error:" in launch.stdout:
            raise Blocked("Chrome could not open the published episode on the default display.")
        try:
            def check():
                counts = self.chrome_panel_counts()
                return counts if counts and counts["episode"] and counts["visible"] > 0 else None

            counts = eventually(check, 30, "Chrome did not report a loaded visible panel for the public episode.")
            self.capture("chrome-default-display")
            self.frame_stats("Default Chrome display after public episode")
            self.note(f"Default Chrome display: exact public episode confirmed, visible loaded panels={counts['visible']}.")
        finally:
            self.shell("am", "force-stop", CHROME)

    def public_web(self):
        self.chrome_first_run()
        display, window = self.open_window(CHROME)
        try:
            if window is None:
                raise Blocked("The Chrome virtual display opened without an identifiable desktop app window.")
            self.capture("chrome-app-window-start")
            launch = self.shell("am", "start", "-W", "--display", str(display),
                                "-a", "android.intent.action.VIEW", "-d", PUBLIC_EPISODE, "-p", CHROME,
                                timeout=40)
            (self.output / "chrome-public-episode-launch.txt").write_text(result_text(launch) + "\n")
            if launch.returncode or b"Error:" in launch.stdout or b"Error:" in launch.stderr:
                raise Blocked("Android could not open the public episode in Chrome on its existing virtual display.")
            time.sleep(12)
            trace = self.capture("chrome-public-episode")
            if not any(where == display and CHROME in line and "resumedactivity" in line.lower() for where, line in trace):
                raise Blocked("Chrome did not remain resumed on its existing NectarLink display after the HTTPS navigation.")
            frame, before = self.chrome_frame(window)
            title_seen = any(
                re.search(r"(?<![\d.])86\s*화", text) for text, _ in self.desktop_lines(frame)
            )
            counts = self.chrome_panel_counts()
            box = self.window_box(window)
            x, y = center(box)
            run("xdotool", "mousemove", str(x), str(y), "click", "--repeat", "4", "5")
            time.sleep(3)
            _, after = self.chrome_frame(window)
            texture = ImageStat.Stat(after).stddev[0]
            change = ImageStat.Stat(ImageChops.difference(before, after.resize(before.size))).mean[0]
            self.note(f"Public Chrome episode on display {display}: 86화 visible in desktop OCR={title_seen}; "
                      f"desktop body luma stddev={texture:.1f}; scroll luma change={change:.1f}.")
            if not counts:
                counts = self.chrome_panel_counts()
            if counts:
                self.note(f"Public Chrome DOM: exact episode={counts['episode']}; "
                          f"loaded panels={counts['loaded']}; visible loaded panels={counts['visible']}.")
            else:
                self.note("The matching public Chrome page could not be inspected through the emulator's browser debugger.")
            if counts and counts["episode"] and counts["visible"] > 0 and texture > 15 and change > 3:
                self.note("Confirmed: the official public episode rendered and scrolled in a NectarLink Chrome app window.")
            else:
                self.note("Public Chrome playback was not confirmed by both page and desktop measurements.")
        finally:
            self.close_window(window)
            self.shell("am", "force-stop", CHROME)

    def measure(self):
        self.shell("input", "keyevent", "KEYCODE_WAKEUP")
        self.shell("wm", "dismiss-keyguard")
        if "1" != result_text(self.shell("getprop", "sys.boot_completed")):
            raise Blocked("Android did not finish booting.")
        for package in (PHONE, WEBTOON):
            if "package:" not in result_text(self.shell("pm", "path", package)):
                raise Blocked(f"{package} was not installed on the isolated AVD.")
        self.baseline()
        try:
            self.public_web_on_phone()
        except (Blocked, subprocess.TimeoutExpired) as error:
            message = error if isinstance(error, Blocked) else "a Chrome command timed out"
            self.note(f"Default Chrome check could not finish: {message}.")
        self.pair()
        self.open_apps()

        try:
            self.public_web()
        except (Blocked, subprocess.TimeoutExpired) as error:
            line = error if isinstance(error, Blocked) else "a Chrome test command timed out"
            self.note(f"Public Chrome check could not finish: {line}.")
        if "package:" in result_text(self.shell("pm", "path", CONTROL)):
            try:
                _, control_window = self.open_window(CONTROL)
                self.capture("control-app-window")
                if control_window:
                    self.frame_stats("Desktop control app", control_window)
                self.close_window(control_window)
            except Blocked as error:
                self.note(f"Control check: {error}")
        try:
            display, desktop_window = self.open_window(WEBTOON)
        except Blocked:
            self.capture("app-window-launch-failure")
            raise
        self.capture("app-window-home")
        if desktop_window:
            self.frame_stats("Desktop home before viewer", desktop_window)
        self.route(display, LIST_LINK, "app-window-list")
        self.route(display, VIEWER_LINK, "app-window-viewer")
        if desktop_window:
            self.frame_stats("Desktop after viewer link", desktop_window)
        else:
            self.note("Android activity routing was collected, but no desktop app-window surface was identified.")
        self.close_window(desktop_window)
        self.note("Both published VIEW intents were tested. The original in-app button path was not exercised by the intents.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serial", default="emulator-5554")
    parser.add_argument("--display", default=os.environ.get("DISPLAY", ":118"))
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    os.environ["DISPLAY"] = args.display
    args.output.mkdir(parents=True, exist_ok=True)
    trial = Trial(args.serial, args.display, args.output)
    status = 0
    try:
        trial.measure()
    except Blocked as error:
        trial.note(f"Blocked: {error}")
        status = 2
    except subprocess.TimeoutExpired:
        trial.note("Blocked: a required emulator or desktop command timed out.")
        status = 2
    finally:
        try:
            trial.capture_logs()
        except subprocess.TimeoutExpired:
            trial.note("Android log collection timed out.")
        (args.output / "outcome.txt").write_text("\n".join(trial.outcomes) + "\n")
    return status


if __name__ == "__main__":
    raise SystemExit(main())
