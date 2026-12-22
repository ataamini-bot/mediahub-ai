#!/usr/bin/env python3
"""One-shot MediaHub YouTube comparison. Run as a file with --live on the Docker host.

Tests the public Big Buck Bunny film by Blender Foundation (CC BY 3.0,
https://peach.blender.org/about/). Use --live --only youtube.js for a single
adaptive test. This diagnostic never changes the bot's routing or settings.
"""
import json
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import time

VIDEO = "aqz-KE-bpKQ"
URL = "https://www.youtube.com/watch?v=" + VIDEO
ENGINES = ("yt-dlp", "pytubefix", "youtube.js")
PYTUBE_VERSION = "11.4.0"
YTJS_VERSION = "18.3.0"
MIB = 1024 * 1024
LIMIT = 64 * MIB
OUTPUT = Path("/tmp/probe.mp4")
STAGES = ("SETUP", "INFO", "DOWNLOAD", "CHECK")
ERRORS = {
    "HUMAN_CHECK": ("not a bot", "botdetection", "human_check", "captcha"),
    "HTTP_429": ("too many requests", "http 429", "http error 429", "ratelimit", "status 429", "returned 429"),
    "PRIVATE": ("private video", "videoprivate", "members-only", "members only"),
    "AGE_CHECK": ("confirm your age", "agerestricted", "age restricted"),
    "LOGIN_REQUIRED": ("login_required", "login required", "sign in"),
    "HTTP_403": ("http error 403", "http 403", "status 403", "403 forbidden", "returned 403"),
    "UNAVAILABLE": ("videounavailable", "video unavailable", "unplayable", "video is unavailable"),
    "NO_FORMAT_18": ("no_format_18", "requested format is not available"),
    "NO_COMPATIBLE_PAIR": ("no_compatible_pair", "no matching formats", "could not select formats"),
    "NO_STREAM_URL": ("no_stream_url", "no valid url"),
    "MANIFEST_ONLY": ("manifest_only",),
    "PROTECTED_MEDIA": ("protected_media",),
    "VERIFICATION_PENDING": ("verification_pending", "stream protection attestation pending"),
    "VERIFICATION_REQUIRED": ("verification_required", "stream protection attestation rejected",
                              "stream protection attestation required"),
    "VERIFICATION_UNKNOWN": ("verification_unknown",),
    "SABR_CONFIG": ("sabr_config",),
    "SABR_DEPENDENCY": ("sabr_dependency",),
    "SHORT_READ": ("short_read",),
    "MUX_FAILED": ("mux_failed",),
    "NO_STREAMS": ("no_streams", "no video formats", "streaming data not available"),
    "INCOMPLETE_INFO": ("incomplete_info",),
    "SIZE_LIMIT": ("size_limit", "file too large", "max-filesize"),
    "NO_SPACE": ("no space left",),
    "TIMEOUT": ("timed out", "timeout", "timeouterror"),
    "NETWORK": ("name resolution", "resolve host", "dns error", "connection refused",
                     "network is unreachable", "certificate_verify_failed", "connection reset"),
    "JS_RUNTIME": ("js_runtime", "interpreter", "playererror", "challenge solving failed"),
    "DEPENDENCY": ("no module named", "modulenotfound", "no matching distribution",
                         "no package", "module not found", "failed loading npm", "importerror"),
    "INVALID_MEDIA": ("invalid_media", "invalid data found", "moov atom not found"),
    "MISSING_TOOL": ("missing_tool",),
}


def reason(error):
    """Only these labels may leave the test, never a URL, exception or log."""
    msg = str(error).lower()
    for label, phrases in ERRORS.items():
        if any(phrase in msg for phrase in phrases):
            return label
    return "FAILED"


def verify(path, expected, height=360):
    """Check both tracks through the end, not just HTTP status or an MP4 header."""
    size = path.stat().st_size if path.is_file() else 0
    if size > LIMIT:
        raise ValueError("SIZE_LIMIT")
    if not size or not math.isfinite(expected) or expected <= 0 or not 1 <= height <= 720:
        raise ValueError("INVALID_MEDIA")
    res = subprocess.run([
        "ffprobe", "-v", "error", "-protocol_whitelist", "file", "-f", "mov",
        "-count_packets", "-show_entries",
        "stream=codec_type,codec_name,duration,nb_read_packets,nb_frames,height",
        "-of", "json", str(path),
    ], capture_output=True, timeout=30)
    if res.returncode or res.stderr.strip():
        raise ValueError("INVALID_MEDIA")
    tracks = set()
    for track in json.loads(res.stdout).get("streams", []):
        kind = track.get("codec_type")
        if kind not in ("audio", "video") or not track.get("codec_name"):
            continue
        if kind == "video" and track.get("height") != height:
            continue
        duration = float(track.get("duration") or 0)
        packets = int(track.get("nb_read_packets") or 0)
        frames = int(track.get("nb_frames") or 0)
        if (math.isfinite(duration) and abs(duration - expected) <= 3
                and packets > 0 and packets + 2 >= frames):
            tracks.add(kind)
    if tracks != {"audio", "video"}:
        raise ValueError("INVALID_MEDIA")
    return size


def mark(value):
    print("MH:" + value, flush=True)


def ready(video_id, title, duration, count):
    if video_id != VIDEO or not title or not duration or not 0 < float(duration) <= 1200:
        raise ValueError("INCOMPLETE_INFO")
    if not count:
        raise ValueError("NO_STREAMS")
    mark("DOWNLOAD")


def ytdlp():
    from importlib.metadata import version
    import yt_dlp
    mark("VERSION=" + version("yt-dlp"))
    # Use the deployed image and the same provider settings as MediaHub.
    opts = {
        "quiet": True, "noprogress": True, "noplaylist": True,
        "socket_timeout": 15, "retries": 0, "extractor_retries": 0,
        "fragment_retries": 0, "cachedir": False, "max_filesize": LIMIT,
        "js_runtimes": {"deno": {}}, "outtmpl": str(OUTPUT), "format": "18",
        "extractor_args": {
            "youtube": {"player_client": ["mweb"]},
            "youtubepot-bgutilhttp": {"base_url": ["http://bgutil-provider:4416"]},
        },
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        mark("INFO")
        info = ydl.extract_info(URL, download=False, process=False)
        formats = info.get("formats") or []
        ready(info.get("id"), info.get("title"), info.get("duration"), len(formats))
        choices = [f for f in formats if f.get("format_id") == "18"]
        if not choices:
            raise ValueError("NO_FORMAT_18")
        if (choices[0].get("filesize") or 0) > LIMIT:
            raise ValueError("SIZE_LIMIT")
        ydl.process_ie_result(info, download=True)
        return float(info["duration"])


def pytube():
    import resource
    deps = "/tmp/deps"
    setup = subprocess.run([
        sys.executable, "-IB", "-m", "pip", "--isolated", "--disable-pip-version-check",
        "install", "--no-cache-dir", "--no-input", "--no-compile", "--only-binary=:all:",
        "--target", deps, "--retries", "0", "--timeout", "20",
        "pytubefix==" + PYTUBE_VERSION,
    ], capture_output=True, timeout=100)
    if setup.returncode:
        raise RuntimeError(setup.stderr.decode(errors="replace")[-4096:])
    resource.setrlimit(resource.RLIMIT_FSIZE, (LIMIT, LIMIT))
    sys.path.insert(0, deps)
    os.environ["PATH"] = deps + "/bin:" + os.environ["PATH"]
    from pytubefix import YouTube
    mark("VERSION=" + PYTUBE_VERSION)
    mark("INFO")
    video = YouTube(URL, use_oauth=False, allow_oauth_cache=False)
    streams = video.streams
    duration = video.length
    ready(video.video_id, video.title, duration, len(streams))
    stream = streams.get_by_itag(18)
    if stream is None:
        raise ValueError("NO_FORMAT_18")
    if (stream.filesize or 0) > LIMIT:
        raise ValueError("SIZE_LIMIT")
    stream.download(output_path=str(OUTPUT.parent), filename=OUTPUT.name,
                    skip_existing=False, timeout=15, max_retries=0)
    return float(duration)


YTJS = r"""
import { Innertube, Platform, Constants } from "npm:youtubei.js@VERSION_HERE";
const [id, file, limit] = Deno.args;
console.log("MH:VERSION=VERSION_HERE");
// Keep the library's JavaScript evaluator in a separate, permissionless worker.
Platform.shim.eval = async ({output}) => {
  const script = 'onmessage = e => postMessage(new Function(e.data)())';
  const w = new Worker("data:application/javascript;base64," + btoa(script),
    { type: "module", deno: { permissions: "none" } });
  let timer;
  try {
    return await new Promise((ok, fail) => {
      timer = setTimeout(() => fail(Error("JS_RUNTIME timeout")), 8000);
      w.onerror = e => { e.preventDefault(); fail(Error("JS_RUNTIME")); };
      w.onmessage = e => ok(e.data);
      w.postMessage(output);
    });
  } finally { clearTimeout(timer); w.terminate(); }
};
// Use a single selection from this response. Never retry a refused request.
function pick(streams) {
  const all = [...(streams?.formats ?? []), ...(streams?.adaptive_formats ?? [])];
  const direct = f => Boolean(f.url || f.signature_cipher || f.cipher);
  const av = all.filter(f => f.has_audio || f.has_video);
  const urlCount = av.filter(direct).length;
  const sabr = !!streams?.server_abr_streaming_url;
  const manifests = !!(streams?.hls_manifest_url || streams?.dash_manifest_url);
  const mux = av.filter(f => f.has_audio && f.has_video).length;
  const video = av.filter(f => !f.has_audio).length;
  const audio = av.filter(f => !f.has_video).length;
  console.log("MH:MUXED=" + mux + " VIDEO_ONLY=" + video + " AUDIO_ONLY=" + audio +
              " DIRECT=" + urlCount + " SABR=" + Number(sabr) + " MANIFEST=" + Number(manifests));
  if (!av.length) throw Error(manifests ? "MANIFEST_ONLY" : "NO_STREAMS");
  const clear = av.filter(f => !f.drm_families?.length && !f.drm_track_type);
  if (!clear.length) throw Error("PROTECTED_MEDIA");
  const usable = clear.filter(f => Number.isInteger(f.itag) && f.itag > 0 &&
    !f.is_type_otf && !f.has_text && /^(video|audio)\/(mp4|webm)\b/.test(f.mime_type));
  // YouTube.js resolves an itag to the first occurrence, including language variants.
  const accessible = usable.filter(f => direct(f) && all.find(x => x.itag === f.itag) === f);
  const cost = f => Number(f.content_length) || 0;
  let tooBig = false;
  function fits(parts) {
    if (parts.reduce((n, f) => n + cost(f), 0) <= Number(limit)) return true;
    tooBig = true;
    return false;
  }
  const heightOK = f => Number.isInteger(f.height) && f.height > 0 && f.height <= 720;
  const vScore = f => (f.height > 360 ? 10000 : 0) + Math.abs(360 - f.height) * 10 +
    (f.mime_type.includes("avc1") ? 0 : f.mime_type.includes("mp4") ? 1 : 2);
  const aScore = f => (f.is_original || f.audio_track?.audio_is_default ? 0 : 20) +
    (f.mime_type.includes("mp4") ? 0 : 5) + (f.is_drc ? 2 : 0) +
    Math.abs((f.bitrate || 128000) - 128000) / 100000;
  const combined = accessible.filter(f => f.has_audio && f.has_video &&
    f.mime_type.startsWith("video/mp4") && heightOK(f)).sort((a,b) => vScore(a) - vScore(b));
  const one = combined.find(f => fits([f]));
  if (one) return {mode: "MUXED", v: one};
  function pair(list, mode) {
    const vs = list.filter(f => f.has_video && !f.has_audio && heightOK(f))
                   .sort((a,b) => vScore(a) - vScore(b));
    const as = list.filter(f => f.has_audio && !f.has_video)
                   .sort((a,b) => aScore(a) - aScore(b));
    for (const v of vs) for (const a of as) {
      if (fits([v,a])) return {mode, v, a};
    }
  }
  const selection = pair(accessible, "PAIR") ||
    (sabr && pair(usable.filter(f => streams.adaptive_formats?.includes(f)), "SABR"));
  if (selection) return selection;
  if (tooBig) throw Error("SIZE_LIMIT");
  if (manifests && !urlCount && !sabr) throw Error("MANIFEST_ONLY");
  if (!urlCount && !sabr) throw Error("NO_STREAM_URL");
  throw Error("NO_COMPATIBLE_PAIR");
}

let bytes = 0;
async function save(body, path, expected) {
  const out = await Deno.open(path, {createNew: true, write: true});
  let written = 0;
  await body.pipeThrough(new TransformStream({transform(chunk, controller) {
    bytes += chunk.byteLength;
    written += chunk.byteLength;
    if (bytes > Number(limit)) throw Error("SIZE_LIMIT");
    controller.enqueue(chunk);
  }})).pipeTo(out.writable);
  if (!written || (expected && written !== Number(expected))) throw Error("SHORT_READ");
}

// Status 2 is provisional. Give the same stream a bounded window to resolve it.
// Do not start a second session, supply credentials, or retry a refusal.
async function observeSabr(stream, read, pendingMs = 8000) {
  let state = "UNREPORTED", sawPending = false, done = false;
  let timer, terminal, rejectStop;
  const stopped = new Promise((_, reject) => { rejectStop = reject; });
  function stop(label) {
    if (done || terminal) return;
    terminal = Error(label);
    rejectStop(terminal);
    void stream.abort().catch(() => {});
  }
  stream.on("streamProtectionStatusUpdate", ({status}) => {
    if (done || terminal) return;
    if (status === 2) {
      state = "PENDING";
      sawPending = true;
      // Repeated pending events cannot extend the deadline.
      timer ??= setTimeout(() => stop("VERIFICATION_PENDING"), pendingMs);
    } else if (status === 1) {
      state = "OK";
      clearTimeout(timer);
      timer = undefined;
    } else {
      state = status === 3 ? "REQUIRED" : "UNKNOWN";
      stop("VERIFICATION_" + state);
    }
  });
  try {
    await Promise.race([stopped, Promise.resolve().then(read)]);
    if (terminal) throw terminal;
    // EOF alone cannot settle an outstanding verification.
    if (state === "PENDING") throw Error("VERIFICATION_PENDING");
  } catch (e) {
    done = true;
    if (!terminal) await stream.abort().catch(() => {});
    throw terminal ?? e;
  } finally {
    done = true;
    clearTimeout(timer);
    console.log("MH:SABR_STATUS=" + state + " PENDING_SEEN=" + Number(sawPending));
  }
}

async function saveSabr(yt, info, v, a) {
  const config = info.player_config?.media_common_config?.media_ustreamer_request_config
                      ?.video_playback_ustreamer_config;
  const client = yt.session.context.client;
  const name = Number(Constants.CLIENT_NAME_IDS[client.clientName]);
  if (!config || !name || !yt.session.player) throw Error("SABR_CONFIG");
  const [{ SabrStream }, { buildSabrFormat }] = await Promise.all([
    import("npm:googlevideo@5.2.0/sabr-stream"),
    import("npm:googlevideo@5.2.0/utils"),
  ]).catch(() => { throw Error("SABR_DEPENDENCY"); });
  const videoFormat = buildSabrFormat(v), audioFormat = buildSabrFormat(a);
  const url = await yt.session.player.decipher(info.streaming_data.server_abr_streaming_url);
  const stream = new SabrStream({
    videoId: id, serverAbrStreamingUrl: url, videoPlaybackUstreamerConfig: config,
    clientInfo: {clientName: name, clientVersion: client.clientVersion},
    formats: [videoFormat, audioFormat],
  });
  await observeSabr(stream, async () => {
    const {videoStream, audioStream} = stream.start({
      videoFormat, audioFormat, maxRetries: 0, isPostLiveDvr: false, stallDetectionMs: 15000
    });
    await Promise.all([save(videoStream, file + ".video"), save(audioStream, file + ".audio")]);
  });
}

console.log("MH:INFO");
try {
  const yt = await Innertube.create();
  const info = await yt.getBasicInfo(id);
  const state = info.playability_status;
  if (state?.status !== "OK") throw Error([state?.status, state?.reason].join(" "));
  const meta = info.basic_info;
  if (meta?.id !== id || !meta.title || !(meta.duration > 0 && meta.duration <= 1200)
      || meta.is_live || meta.is_post_live_dvr) throw Error("INCOMPLETE_INFO");
  console.log("MH:DOWNLOAD");
  const {mode, v, a} = pick(info.streaming_data);
  console.log("MH:MODE=" + mode + " HEIGHT=" + v.height + " ITAGS=" + v.itag + (a ? "+" + a.itag : ""));
  if (mode === "SABR") {
    await saveSabr(yt, info, v, a);
  } else {
    const get = async (f, type, suffix) => {
      const body = await info.download({itag: f.itag, type, format: f.mime_type.includes("mp4") ? "mp4" : "webm"});
      await save(body, file + suffix, f.content_length);
    };
    if (a) {
      await get(v, "video", ".video");
      await get(a, "audio", ".audio");
    } else await get(v, "video+audio", "");
  }
  console.log("MH:DURATION=" + meta.duration);
} catch (e) {
  console.error(e?.name, e?.message ?? String(e), e?.info?.error_type, "HTTP", e?.info?.response?.status);
  Deno.exit(1);
}
"""


TRACK_INFO = re.compile(
    r"MUXED=\d{1,5} VIDEO_ONLY=\d{1,5} AUDIO_ONLY=\d{1,5} DIRECT=\d{1,5} SABR=[01] MANIFEST=[01]"
)
PLAN = re.compile(r"MODE=(MUXED|PAIR|SABR) HEIGHT=([1-9]\d{0,2}) ITAGS=(\d{1,5})(?:\+(\d{1,5}))?")
SABR_STATUS = re.compile(r"SABR_STATUS=(UNREPORTED|OK|PENDING|REQUIRED|UNKNOWN) PENDING_SEEN=[01]")


def mux(path):
    """Join local tracks without re-encoding or fetching URLs via FFmpeg."""
    video, audio = Path(str(path) + ".video"), Path(str(path) + ".audio")
    if any(not p.is_file() or not p.stat().st_size for p in (video, audio)):
        raise ValueError("SHORT_READ")
    if video.stat().st_size + audio.stat().st_size > LIMIT:
        raise ValueError("SIZE_LIMIT")
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-n"]
    for track in (video, audio):
        with track.open("rb") as f:
            webm = f.read(4) == bytes.fromhex("1a45dfa3")
        cmd += ["-protocol_whitelist", "file", "-f", "matroska" if webm else "mov",
                "-i", str(track)]
    cmd += ["-map", "0:v:0", "-map", "1:a:0", "-map_metadata", "-1",
            "-c", "copy", "-f", "mp4", str(path)]
    proc = subprocess.run(cmd, capture_output=True, timeout=20)
    if proc.returncode:
        raise ValueError("MUX_FAILED")


def js_progress(log):
    plan = None
    for line in log.splitlines():
        if not line.startswith("MH:"):
            continue
        tag = line[3:]
        if (tag in {"INFO", "DOWNLOAD", "VERSION=" + YTJS_VERSION}
                or TRACK_INFO.fullmatch(tag) or SABR_STATUS.fullmatch(tag)):
            mark(tag)
        elif match := PLAN.fullmatch(tag):
            plan = match
            mark(tag)
    return plan


def youtubejs():
    js = Path("/tmp/probe.mjs")
    js.write_text(YTJS.replace("VERSION_HERE", YTJS_VERSION), encoding="utf-8")
    outputs = ",".join(str(OUTPUT) + suffix for suffix in ("", ".video", ".audio"))
    try:
        proc = subprocess.run([
            "deno", "run", "--quiet", "--no-config", "--no-lock", "--no-prompt",
            "--unstable-worker-options", "--allow-net", "--allow-env=TMPDIR,TMP,TEMP",
            "--allow-read=/tmp", "--allow-write=" + outputs, str(js),
            VIDEO, str(OUTPUT), str(LIMIT),
        ], capture_output=True, text=True, timeout=115)
    except subprocess.TimeoutExpired as exc:
        js_progress((exc.stdout or b"").decode(errors="replace"))
        raise
    plan = js_progress(proc.stdout)
    duration = re.search(r"^MH:DURATION=(\d{1,4})$", proc.stdout, re.M)
    if proc.returncode or not plan or not duration:
        raise RuntimeError(proc.stderr[-4096:])
    if plan[1] != "MUXED":
        mux(OUTPUT)
    return float(duration[1]), int(plan[2])


def inside(engine):
    import resource
    try:
        if not shutil.which("ffprobe") or engine != "pytubefix" and not shutil.which("deno"):
            raise RuntimeError("MISSING_TOOL")
        # No host paths or persistent volumes. Only temporary files inside this container.
        if engine != "pytubefix":
            resource.setrlimit(resource.RLIMIT_FSIZE, (LIMIT, LIMIT))
        if engine == "youtube.js":
            if not shutil.which("ffmpeg"):
                raise RuntimeError("MISSING_TOOL")
            duration, height = youtubejs()
        else:
            duration = {"yt-dlp": ytdlp, "pytubefix": pytube}[engine]()
            height = 360
        mark("CHECK")
        size = verify(OUTPUT, duration, height)
        mark(f"OK={size}")
    except Exception as exc:
        mark("ERROR=" + reason(type(exc).__name__ + " " + str(exc)))
        return 1
    return 0


def result(proc):
    # Never relay engine logs. A success must include all stage markers in order.
    stage = 0
    version = "-"
    problem = "FAILED"
    size = 0
    details = {}
    for line in proc.stdout.decode(errors="replace").splitlines():
        if line.startswith("MH:VERSION=") and re.fullmatch(r"[0-9][0-9.]{0,24}", line[11:]):
            version = line[11:]
        elif stage + 1 < len(STAGES) and line == "MH:" + STAGES[stage + 1]:
            stage += 1
        elif line.startswith("MH:") and TRACK_INFO.fullmatch(line[3:]):
            details["tracks"] = line[3:]
        elif line.startswith("MH:") and PLAN.fullmatch(line[3:]):
            details["plan"] = line[3:]
        elif line.startswith("MH:") and SABR_STATUS.fullmatch(line[3:]):
            details["verification"] = line[3:]
        elif line.startswith("MH:ERROR=") and line[9:] in ERRORS:
            problem = line[9:]
        elif stage == 3 and re.fullmatch(r"MH:OK=\d{1,9}", line):
            size = int(line[6:])
    extra = "".join(" " + value for value in details.values())
    if proc.returncode == 125:
        problem = "DOCKER_ERROR"
    elif proc.returncode == 137:
        problem = "KILLED"
    elif proc.returncode == 0 and stage == 3 and 0 < size <= LIMIT:
        return f"VERSION={version} INFO=OK DOWNLOAD=OK CHECK=OK BYTES={size}{extra}", "OK"
    fields = [f"VERSION={version}"]
    for i, name in enumerate(STAGES):
        if i or not stage:
            state = "OK" if i < stage else problem if i == stage else "SKIP"
            fields.append(f"{name}={state}")
    return " ".join(fields) + extra, problem


def isolated(engine, image, network, code):
    name = "mh-yt-probe-" + secrets.token_hex(8)
    args = [
        "docker", "run", "--pull=never", "--rm", "--init", "-i", "--name", name,
        "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges",
        "--memory=512m", "--memory-swap=512m", "--cpus=0.75", "--pids-limit=96",
        "--tmpfs", "/tmp:rw,exec,nosuid,nodev,size=320m,mode=1777",
        "--workdir=/tmp", "--env=HOME=/tmp", "--env=DENO_DIR=/tmp/denocache",
        "--env=DENO_NO_UPDATE_CHECK=1", "--log-driver=none",
        "--network", network if engine == "yt-dlp" else "bridge",
    ]
    # The backend's existing Deno symlink points inside /root.
    if engine == "pytubefix":
        args += ["--user=65534:65534"]
    args += ["--entrypoint=python", image, "-IBu", "-", "--in-container", engine]
    try:
        proc = subprocess.run(args, input=code, capture_output=True, timeout=180)
    except (subprocess.TimeoutExpired, KeyboardInterrupt) as exc:
        try:
            subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=12)
        except (OSError, subprocess.TimeoutExpired):
            print("CLEANUP_CHECK=" + name, flush=True)
        if isinstance(exc, KeyboardInterrupt):
            raise
        return "RUN=TIMEOUT", "TIMEOUT"
    return result(proc)


def backend():
    info = subprocess.check_output([
        "docker", "inspect", "--type=container", "--format",
        "{{.Image}} {{.State.Running}} {{range $k, $_ := .NetworkSettings.Networks}}{{$k}} {{end}}",
        "mediahub-backend",
    ], stderr=subprocess.DEVNULL, timeout=12, text=True).split()
    if (len(info) < 3 or not re.fullmatch(r"sha256:[a-f0-9]{64}", info[0])
            or info[1] != "true"):
        raise ValueError("BACKEND_UNAVAILABLE")
    networks = [n for n in info[2:] if re.fullmatch(r"[a-zA-Z0-9_.-]*_mediahub", n)]
    if len(networks) != 1:
        raise ValueError("BACKEND_NETWORK_UNKNOWN")
    return info[0], networks[0]


def live(engines=ENGINES):
    if not shutil.which("docker"):
        print("PROBE=DOCKER_NOT_FOUND")
        return 2
    try:
        image, network = backend()
    except (OSError, ValueError, subprocess.SubprocessError):
        print("PROBE=CHECK_MEDIAHUB_BACKEND_AND_NETWORK")
        return 2
    source = Path(__file__).read_bytes()
    print(f"VIDEO={VIDEO} LIMIT_MIB={LIMIT // MIB} IMAGE={image[7:19]}", flush=True)
    verified = []
    attempted = 0
    for engine in engines:
        available = re.search(r"MemAvailable:\s+(\d+)", Path("/proc/meminfo").read_text())
        if not available or int(available[1]) < 640 * 1024:
            print("STOP=LOW_MEMORY", flush=True)
            break
        print("RUNNING=" + engine, flush=True)
        start = time.monotonic()
        summary, outcome = isolated(engine, image, network, source)
        attempted += 1
        print(f"{engine} {summary} TOTAL_SEC={time.monotonic() - start:.1f}", flush=True)
        if outcome == "OK":
            verified.append(engine)
        if outcome in {"HTTP_429", "KILLED", "DOCKER_ERROR"}:
            print("STOP=" + outcome, flush=True)
            break
    print(f"TESTED={attempted}/{len(engines)} VERIFIED=" + (",".join(verified) or "NONE"))
    return 0 if len(verified) == len(engines) else 1


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["--live"] and __file__ != "<stdin>":
            sys.exit(live())
        if (__file__ != "<stdin>" and len(sys.argv) == 4
                and sys.argv[1:3] == ["--live", "--only"] and sys.argv[3] in ENGINES):
            sys.exit(live((sys.argv[3],)))
        if (__file__ == "<stdin>" and len(sys.argv) == 3
                and sys.argv[1] == "--in-container" and sys.argv[2] in ENGINES
                and Path("/.dockerenv").exists() and Path.cwd() == Path("/tmp")):
            sys.exit(inside(sys.argv[2]))
        print("Usage: python3 -IB youtube_probe.py --live [--only yt-dlp|pytubefix|youtube.js]")
        sys.exit(2)
    except KeyboardInterrupt:
        print("PROBE=CANCELLED")
        sys.exit(130)
