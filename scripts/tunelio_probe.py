#!/usr/bin/env python3
"""Standalone MediaHub diagnostic for https://tunelio.dev/docs/.

Use --status without an account. Run --credits-only or --live in an SSH
terminal. --live --allow-api-warning permits a single confirmed sample when
only API readiness is impaired and info, create and tunnel are all healthy.
This option never changes the default readiness check. No app imports,
settings, Telegram calls, retries, or persistent secrets. The only test media
is Big Buck Bunny (Blender Foundation, CC BY, https://peach.blender.org/about/).
Use only where this test is permitted. A passing result is for this sample only.
"""
import contextlib
from email.utils import parsedate_to_datetime
import getpass
import http.client
import json
import math
import re
import resource
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.parse
import warnings

HOST = "tunelio.dev"
STATUS_HOST = "status.tunelio.dev"
SERVICES = ("ready", "info", "create", "tunnel")
STATES = ("OK", "DEGRADED", "DISRUPTION")
SAMPLE = "https://www.youtube.com/watch?v=YE7VzlLtp-4"
LIMIT = 64 * 1024 * 1024
COST = 6 + 10
QUALITIES = ("360p", "240p", "144p", "480p", "720p")
TOOLS = ("--network=none", "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges",
         "--user=65534:65534", "--pids-limit=64", "--cpus=0.75", "--memory=256m",
         "--memory-swap=256m", "--log-driver=none", "--workdir=/tmp",
         "--tmpfs=/tmp:rw,noexec,nosuid,nodev,size=72m,mode=1777")
# Reading a complete seekable file works even when the MP4 index comes last.
# Only media bytes are sent to Docker, never the key or the signed URL.
INSPECT = """import shutil, signal, subprocess, sys
signal.alarm(35)
with open('/tmp/sample.mp4', 'xb') as f:
    shutil.copyfileobj(sys.stdin.buffer, f, 131072)
report = subprocess.run(['ffprobe', *sys.argv[1:], '/tmp/sample.mp4'],
                        capture_output=True, timeout=30)
if report.returncode or report.stderr.strip():
    sys.exit(3)
sys.stdout.buffer.write(report.stdout)
"""
FFPROBE = [
    "-v", "error", "-protocol_whitelist", "file", "-f", "mov", "-count_packets",
    "-show_entries", "stream=codec_type,codec_name,duration,nb_read_packets,nb_frames,height",
    "-of", "json",
]


class Failure(Exception):
    """Only locally defined, non-sensitive labels are printed."""


class HTTPFailure(Failure):
    """Keep the original code even for malformed or non-JSON error bodies."""

    def __init__(self, response):
        super().__init__(f"HTTP_{int(response.status)}")
        self.details = []
        self.retry_after = response.getheader("Retry-After")
        if self.retry_after:
            delay = self.retry_after.strip()
            if re.fullmatch(r"[0-9]{1,8}", delay):
                self.details.append(f"RETRY_AFTER_SEC={int(delay)}")
            else:
                try:
                    deadline = parsedate_to_datetime(delay)
                    if deadline.tzinfo is not None:
                        seconds = max(0, math.ceil(deadline.timestamp() - time.time()))
                        self.details.append(f"RETRY_AFTER_SEC={seconds}")
                except (ValueError, TypeError, OverflowError, OSError):
                    pass
        # Never echo upstream text, identifiers, signed URLs or headers.
        if response.status >= 400:
            self.details.append("DETAIL=" + error_detail(response))


def error_detail(response):
    if "text/html" in response.getheader("Content-Type", "").lower():
        return "HTML"
    try:
        raw = response.read(8193)
        if not raw:
            return "EMPTY"
        if raw.lstrip().startswith(b"<"):
            return "HTML"
        body = json.loads(raw) if len(raw) <= 8192 else None
    except (ValueError, RecursionError, OSError, http.client.HTTPException):
        return "UNREADABLE"
    if not isinstance(body, dict):
        return "UNKNOWN"
    message = " ".join(body[k].lower() for k in ("status", "detail", "error", "message")
                       if isinstance(body.get(k), str))
    for label, markers in (
        ("MAINTENANCE", ("maintenance",)),
        ("RATE_LIMIT", ("rate limit", "rate_limit", "too many requests")),
        ("UPSTREAM", ("upstream", "youtube changed", "changes on youtube")),
        ("VERIFICATION", ("sign in", "verification", "not a bot")),
        ("TEMPORARY", ("temporar", "try again", "service unavailable", "overload")),
    ):
        if any(marker in message for marker in markers):
            return label
    return "JSON"


def require(condition, label):
    if not condition:
        raise Failure(label)


def read_key():
    require(sys.stdin.isatty(), "INTERACTIVE_TERMINAL_REQUIRED")
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        key = getpass.getpass("Tunelio API key (hidden): ").strip()
    require(re.fullmatch(r"[!-~]{1,2048}", key), "INVALID_KEY_INPUT")
    return key


def timeout_handler(*_):
    raise TimeoutError()


@contextlib.contextmanager
def request(host, target, key=None):
    """Direct verified HTTPS. No redirect, proxy, cookies or automatic retries."""
    headers = {"Accept-Encoding": "identity", "User-Agent": "MediaHub-Tunelio-Probe/1.2"}
    if host == STATUS_HOST:
        require(key is None and target == "/status.json", "UNSAFE_STATUS_TARGET")
        headers.update({"Accept": "application/json", "Cache-Control": "no-cache"})
    if key is not None:
        require(host == HOST and target.partition("?")[0] in {"/credits", "/info", "/create"},
                "UNSAFE_AUTH_TARGET")
        headers.update({"Authorization": "Bearer " + key, "Accept": "application/json"})
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_default_certs()
    conn = http.client.HTTPSConnection(host, timeout=35, context=context)
    previous = signal.signal(signal.SIGALRM, timeout_handler)
    signal.alarm(12 if host == STATUS_HOST else (55 if key is not None else 150))
    try:
        conn.request("GET", target, headers=headers)
        with conn.getresponse() as response:
            if response.status != 200:
                raise HTTPFailure(response)
            yield response
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)
        conn.close()


def read_json(response):
    raw = response.read(1024 * 1024 + 1)
    require(len(raw) <= 1024 * 1024, "RESPONSE_TOO_LARGE")
    try:
        body = json.loads(raw)
    except (ValueError, RecursionError):
        raise Failure("INVALID_JSON") from None
    require(isinstance(body, dict), "INVALID_RESPONSE")
    return body


def service_status(*, allow_api_warning=False):
    """Only trust a recent observation for each step of the video path."""
    try:
        with request(STATUS_HOST, "/status.json") as response:
            data = read_json(response)
        checked = data.get("checked")
        require(type(checked) is int, "INVALID_TIMESTAMP")
        # Tunelio marks checks older than three minutes as unknown.
        require(-30 <= time.time() - checked <= 180, "STALE_OR_CLOCK_SKEW")
        rows = data.get("rows")
        require(isinstance(rows, dict), "MISSING_SERVICES")
        states = {}
        for name in SERVICES:
            row = rows.get(name)
            require(isinstance(row, dict), "MISSING_SERVICE")
            state = row.get("state")
            require(type(state) is int and 0 <= state < len(STATES), "INVALID_STATE")
            states[name] = STATES[state] if row.get("recent") is True else "UNKNOWN"
        result = "READY" if all(s == "OK" for s in states.values()) else "WAIT"
        # A manual sample can measure actual delivery during a readiness
        # incident. Missing, stale or degraded media stages always stop it.
        if (allow_api_warning and states["ready"] in ("DEGRADED", "DISRUPTION")
                and all(states[name] == "OK" for name in ("info", "create", "tunnel"))):
            result = "WARNING"
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(checked))
        print(f"TUNELIO={result} API={states['ready']} INFO={states['info']} "
              f"CREATE={states['create']} TUNNEL={states['tunnel']} CHECKED_UTC={stamp}")
        return checked if result in ("READY", "WARNING") else None
    except Exception as exc:
        print("TUNELIO=UNKNOWN REASON=" + error_label(exc))
        return None


def api(key, endpoint, **params):
    target = endpoint + ("?" + urllib.parse.urlencode(params) if params else "")
    with request(HOST, target, key) as response:
        body = read_json(response)
        require(body.get("status", "ok") == "ok", "API_ERROR")
        # Stop if another key on the same account has spent the remaining budget.
        remaining = response.getheader("X-Credits-Remaining")
        if endpoint == "/info" and remaining is not None:
            require(remaining.isdecimal() and int(remaining) >= 10, "INSUFFICIENT_CREDITS")
        return body


def balance(key):
    body = api(key, "/credits")
    credits = body.get("credits")
    require(type(credits) is int and credits >= 0, "INVALID_CREDITS")
    plan = body.get("plan")
    return credits, plan if plan in ("trial", "pro", "ultra", "mega") else "other"


def allowed_size(value):
    return value is None or (type(value) is int and 0 <= value <= LIMIT)


def select_video(data):
    duration = data.get("duration_seconds")
    require(type(duration) in (int, float) and 0 < duration <= 1200, "INVALID_DURATION")
    require(isinstance(data.get("title"), str) and data["title"].strip(), "NO_TITLE")
    formats = data.get("formats")
    require(isinstance(formats, list), "INVALID_FORMATS")
    options = {f.get("quality"): f for f in formats
               if isinstance(f, dict) and f.get("quality") in QUALITIES}
    require(options, "NO_SUPPORTED_VIDEO")
    for quality in QUALITIES:
        if quality in options and allowed_size(options[quality].get("file_size")):
            return duration, quality, options
    raise Failure("SIZE_LIMIT")


def media_target(url):
    require(isinstance(url, str) and url.isascii() and len(url) <= 32768
            and not re.search(r"[\s\\#\x00-\x1f\x7f]", url), "INVALID_LINK")
    if url.startswith("/tunnel?"):
        url = "https://" + HOST + url
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname or ""
        require(parts.scheme == "https" and parts.port in (None, 443)
                and parts.username is None and parts.password is None
                and re.fullmatch(r"(?:[a-z0-9][a-z0-9-]{0,62}\.)*tunelio\.dev", host)
                and parts.path in ("/tunnel", "/tunnel/") and parts.query, "UNTRUSTED_LINK")
    except ValueError:
        raise Failure("INVALID_LINK") from None
    return host, parts.path + "?" + parts.query


def download(target, file):
    # The tunnel is a separate, unauthenticated connection with no bearer header.
    with request(*target) as response:
        content_type = response.getheader("Content-Type", "").lower()
        require(not content_type.startswith(("text/", "application/json", "application/xml")),
                "NOT_MEDIA")
        length = response.getheader("Content-Length")
        if length is not None:
            require(re.fullmatch(r"\d{1,15}", length.strip()), "INVALID_LENGTH")
            length = int(length)
            require(length <= LIMIT, "SIZE_LIMIT")
        total = 0
        while chunk := response.read(min(131072, LIMIT - total + 1)):
            total += len(chunk)
            require(total <= LIMIT, "SIZE_LIMIT")
            file.write(chunk)
        require(total and (length is None or length == total), "INCOMPLETE_FILE")
        file.seek(0)
        return total


def docker_cmd(image, tool):
    return ["docker", "run", "--pull=never", "--rm", "-i", *TOOLS, "--entrypoint=" + tool, image]


def preflight():
    require(shutil.which("docker"), "DOCKER_MISSING")
    require(shutil.disk_usage("/tmp").free > LIMIT + 128 * 1024 * 1024, "LOW_DISK")
    with open("/proc/meminfo", encoding="ascii") as f:
        mem = re.search(r"MemAvailable:\s+(\d+)", f.read())
    require(mem and int(mem[1]) >= 384 * 1024, "LOW_MEMORY")
    image = subprocess.run(
        ["docker", "inspect", "--type=container", "--format", "{{.Image}}", "mediahub-backend"],
        capture_output=True, timeout=10, text=True, check=True,
    ).stdout.strip()
    require(re.fullmatch(r"sha256:[a-f0-9]{64}", image), "NO_IMAGE")
    check = subprocess.run(docker_cmd(image, "ffprobe") + ["-version"], input=b"",
                           capture_output=True, timeout=20)
    require(check.returncode == 0 and b"ffprobe version" in check.stdout, "FFPROBE_UNAVAILABLE")
    return image


def check_tracks(data, duration, height):
    valid = set()
    for track in data.get("streams", []):
        kind = track.get("codec_type")
        if kind not in ("audio", "video") or not track.get("codec_name"):
            continue
        if kind == "video" and track.get("height") != height:
            continue
        try:
            seconds = float(track.get("duration", 0))
            packets = int(track.get("nb_read_packets", 0))
            frames = int(track["nb_frames"]) if track.get("nb_frames") not in (None, "N/A") else 0
        except (ValueError, TypeError):
            continue
        if (math.isfinite(seconds) and abs(seconds - duration) <= 3
                and packets > 0 and packets + 2 >= frames):
            valid.add(kind)
    require(valid == {"video", "audio"}, "INCOMPLETE_TRACKS")


def verify(image, file, duration, height):
    result = subprocess.run(docker_cmd(image, "python") + ["-IBc", INSPECT, *FFPROBE],
                            stdin=file, capture_output=True, timeout=45)
    require(result.returncode == 0, "MEDIA_CHECK_FAILED")
    check_tracks(json.loads(result.stdout), duration, height)


def error_label(exc):
    if isinstance(exc, Failure):
        return str(exc)
    if isinstance(exc, getpass.GetPassWarning):
        return "NO_HIDDEN_INPUT"
    if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)):
        return "TIMEOUT"
    if isinstance(exc, socket.gaierror):
        return "DNS_ERROR"
    if isinstance(exc, ssl.SSLError):
        return "TLS_ERROR"
    if isinstance(exc, http.client.IncompleteRead):
        return "INCOMPLETE_FILE"
    if isinstance(exc, (http.client.HTTPException, ConnectionError)):
        return "CONNECTION_ERROR"
    if isinstance(exc, subprocess.CalledProcessError):
        return "DOCKER_ERROR"
    if isinstance(exc, OSError):
        return "IO_ERROR"
    return "FAILED"


def run(live, *, status_only=False, allow_api_warning=False):
    stage, refresh = "KEY", False
    try:
        if live or status_only:
            checked = service_status(allow_api_warning=live and not status_only and allow_api_warning)
            if status_only:
                return 0 if checked is not None else 2
            if checked is None:
                print("TEST=SKIPPED VERIFIED=NONE")
                return 2
        key = read_key()
        stage = "CREDITS"
        before, plan = balance(key)
        print(f"AUTH=OK PLAN={plan} CREDITS_BEFORE={before}")
        if not live:
            return 0
        require(before >= COST, "INSUFFICIENT_CREDITS")
        stage = "PREFLIGHT"
        image = preflight()
        print("SAMPLE=Big Buck Bunny (Blender Foundation, CC BY) " + SAMPLE)
        print(f"MAX_COST={COST} credits (info 6 + create 10). LIMIT_MIB={LIMIT // 1048576}")
        if allow_api_warning:
            print("Manual sample only. Successful API calls can cost credits even if delivery fails.")
        if input("Type YES for one authorized test, or Enter to cancel: ").strip().upper() != "YES":
            print("TEST=CANCELLED")
            return 0
        # The operator may have left the terminal at either prompt.
        if not -30 <= time.time() - checked <= 180:
            if service_status(allow_api_warning=allow_api_warning) is None:
                print("TEST=SKIPPED VERIFIED=NONE")
                return 2
        started = time.monotonic()
        stage, refresh = "INFO", True
        duration, quality, options = select_video(api(key, "/info", url=SAMPLE))
        print(f"INFO=OK DURATION_SEC={duration} REQUESTED={quality}")
        stage = "CREATE"
        result = api(key, "/create", url=SAMPLE, quality=quality)
        actual = result.get("quality", quality)
        require(result.get("mode", "video") == "video" and actual in options, "UNEXPECTED_FORMAT")
        require(allowed_size(result.get("file_size")), "SIZE_LIMIT")
        height = options[actual].get("height") or int(actual[:-1])
        require(type(height) is int and 0 < height <= 720, "INVALID_HEIGHT")
        target = media_target(result.get("url"))
        print(f"CREATE=OK QUALITY={actual}")
        stage = "DOWNLOAD"
        with tempfile.TemporaryFile(dir="/tmp") as file:
            size = download(target, file)
            print(f"DOWNLOAD=OK BYTES={size}")
            stage = "CHECK"
            verify(image, file, duration, height)
        print(f"CHECK=OK AUDIO=OK VIDEO=OK HEIGHT={height} TOTAL_SEC={time.monotonic()-started:.1f}")
        print("VERIFIED=tunelio")
        return 0
    except (KeyboardInterrupt, EOFError):
        refresh = False
        print("\nTEST=CANCELLED")
        return 130
    except Exception as exc:
        label = error_label(exc)
        if label == "HTTP_429" or (stage != "DOWNLOAD" and label in ("HTTP_401", "HTTP_403")):
            refresh = False
        print(f"{stage}={label} VERIFIED=NONE")
        if isinstance(exc, HTTPFailure):
            if exc.details:
                print(" ".join(exc.details))
            if refresh and exc.retry_after:
                refresh = False
                print("CREDITS_AFTER=NOT_QUERIED")
        return 1
    finally:
        if refresh:
            try:
                after, _ = balance(key)
                print(f"CREDITS_AFTER={after} BALANCE_DELTA={before - after}")
            except (Exception, KeyboardInterrupt):
                print("CREDITS_AFTER=UNKNOWN")


if __name__ == "__main__":
    args = sys.argv[1:]
    if args not in (["--live"], ["--live", "--allow-api-warning"], ["--credits-only"], ["--status"]):
        sys.exit("Usage: mediahub-tunelio-probe --status | --live [--allow-api-warning] | --credits-only")
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    sys.exit(run(args[0] == "--live", status_only=args[0] == "--status",
                 allow_api_warning="--allow-api-warning" in args))
