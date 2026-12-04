# -*- coding: utf-8 -*-
"""
LiveYT - Aplikasi live YouTube ringan (sampai 15 live sekaligus)
FFmpeg sudah dibundel, tidak perlu instal apa pun. Khusus untuk siaran live dari file video.
"""
import os
import re
import sys
import time
import lzma
import shutil
import hashlib
import traceback
import subprocess
import threading
from collections import deque
from datetime import datetime, timedelta
import tkinter as tk
from tkinter import filedialog, messagebox

import customtkinter as ctk
import psutil

MAX_STREAMS = 15
RTMP_URL = "rtmp://a.rtmp.youtube.com/live2/"
IS_NT = os.name == "nt"
# Proses ffmpeg berjalan tanpa jendela dan berprioritas rendah agar PC/RDP tetap lancar
PROC_FLAGS = (0x08000000 | 0x00004000) if IS_NT else 0
BULAN = ["Jan", "Feb", "Mar", "Apr", "Mei", "Jun", "Jul", "Agu", "Sep", "Okt", "Nov", "Des"]
NCPU = psutil.cpu_count() or 1
try:
    TOTAL_RAM = psutil.virtual_memory().total
except Exception:
    TOTAL_RAM = 8 << 30
WEAK = NCPU <= 2 or TOTAL_RAM <= int(4.3 * (1 << 30))  # komputer spek rendah
SYS_CPU = 0.0  # diperbarui UI, dipakai untuk diagnosis kendala

DATA_DIR = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "LiveYT")
CACHE_DIR = os.path.join(DATA_DIR, "cache")
LOG_FILE = os.path.join(DATA_DIR, "log.txt")
# Optimasi video berjalan berprioritas paling rendah supaya live yang sedang jalan tidak terganggu
PREP_FLAGS = (0x08000000 | 0x00000040) if IS_NT else 0


def log(msg):
    """Catatan singkat ke log.txt (maks ~1 MB) untuk melacak penyebab error yang sebenarnya."""
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        if os.path.isfile(LOG_FILE) and os.path.getsize(LOG_FILE) > 1000000:
            os.replace(LOG_FILE, LOG_FILE + ".old")
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write("%s  %s\n" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg))
    except Exception:
        pass


class Cancelled(Exception):
    pass

STOP_OPTS = [("Nonstop (tanpa batas)", "none", 0), ("Setelah 8 jam", "hours", 8),
             ("Setelah 10 jam", "hours", 10), ("Setelah 12 jam", "hours", 12),
             ("Kustom (isi jumlah jam)", "custom", 0), ("Pada waktu tertentu", "at", 0)]


def resource_path(name):
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, name)


FFMPEG = "ffmpeg"  # diisi oleh prepare_ffmpeg()

RE_TIME = re.compile(r"time=\s*(\d+):(\d+):([\d.]+)")
RE_BR = re.compile(r"bitrate=\s*([\d.]+)\s*kbits/s")
RE_PTS = re.compile(r"pts_time:\s*([\d.]+)")
RE_ERR = re.compile(r"error|refused|failed|invalid|denied|forbidden|no such file|server returned|"
                    r"timed out|unreachable|resolve|broken pipe|reset by peer", re.I)


# ------------------------------------------------- Ikon & paket FFmpeg ---
def make_icon(path="icon.ico"):
    """Membuat ikon aplikasi (merah, tombol play + gelombang siaran)."""
    from PIL import Image, ImageDraw
    S = 512
    grad = Image.new("RGBA", (S, S))
    d = ImageDraw.Draw(grad)
    top, bot = (255, 86, 86), (186, 0, 46)
    for y in range(S):
        t = y / (S - 1)
        d.line([(0, y), (S, y)], fill=tuple(int(top[i] + (bot[i] - top[i]) * t) for i in range(3)) + (255,))
    mask = Image.new("L", (S, S), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, S - 1, S - 1], radius=118, fill=255)
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    img.paste(grad, (0, 0), mask)
    d = ImageDraw.Draw(img)
    d.polygon([(120, 138), (120, 374), (318, 256)], fill=(255, 255, 255, 255))
    for r in (66, 116):
        d.arc([318 - r, 256 - r, 318 + r, 256 + r], start=-40, end=40, fill=(255, 255, 255, 255), width=26)
    img.save(path, format="ICO", sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
    return path


def pack_ffmpeg(src="ffmpeg.exe", dst="ffmpeg.xz"):
    """Dipakai saat build: kompres ffmpeg.exe agar file unduhan jauh lebih kecil."""
    with open(src, "rb") as s, lzma.open(dst, "wb", preset=9) as d:
        shutil.copyfileobj(s, d, 1 << 20)
    return dst


def prepare_ffmpeg():
    """Ekstrak ffmpeg sekali saja ke folder pengguna (tanpa memuat ke RAM). Mengembalikan path ffmpeg."""
    xz = resource_path("ffmpeg.xz")
    if not os.path.isfile(xz):  # mode pengembangan
        local = resource_path("ffmpeg.exe" if IS_NT else "ffmpeg")
        return local if os.path.isfile(local) else "ffmpeg"
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    folder = os.path.join(base, "LiveYT")
    os.makedirs(folder, exist_ok=True)
    name = "ffmpeg_%d.exe" % os.path.getsize(xz)
    target = os.path.join(folder, name)
    if os.path.isfile(target) and os.path.getsize(target) > 1000000:
        return target
    tmp = "%s.%d.part" % (target, os.getpid())
    with lzma.open(xz, "rb") as s, open(tmp, "wb") as d:
        shutil.copyfileobj(s, d, 1 << 20)
    try:
        os.replace(tmp, target)
    except OSError:
        if not os.path.isfile(target):
            raise
        try:
            os.remove(tmp)
        except OSError:
            pass
    for f in os.listdir(folder):  # bersihkan versi lama
        if f.startswith("ffmpeg_") and f != name:
            try:
                os.remove(os.path.join(folder, f))
            except OSError:
                pass
    return target


# ------------------------------------------- Rekomendasi bitrate YouTube ---
# (tinggi, (min,max) 30fps, (min,max) 60fps) dalam kbps - sesuai panduan encoder live YouTube
YT_RANGE = [
    (240, (300, 700), (300, 700)),
    (360, (400, 1000), (400, 1000)),
    (480, (500, 2000), (500, 2000)),
    (720, (1500, 4000), (2250, 6000)),
    (1080, (3000, 6000), (4500, 9000)),
    (1440, (6000, 13000), (9000, 18000)),
    (2160, (13000, 34000), (20000, 51000)),
]


def yt_range(short, fps60):
    for h, r30, r60 in YT_RANGE:
        if short <= h:
            return r60 if fps60 else r30
    return YT_RANGE[-1][2] if fps60 else YT_RANGE[-1][1]


def yt_target(short, fps60):
    """Titik tengah rentang rekomendasi: tidak terlalu rendah, tidak terlalu tinggi."""
    lo, hi = yt_range(short, fps60)
    return int(round((lo + hi) / 2.0 / 50.0)) * 50


# ---------------------------------------------------------------- FFmpeg ---
def _run_ffmpeg(args, timeout):
    return subprocess.run(
        [FFMPEG, "-hide_banner"] + args,
        stderr=subprocess.PIPE, stdout=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
        text=True, encoding="utf-8", errors="replace",
        creationflags=PROC_FLAGS, timeout=timeout).stderr


def probe(path):
    """Baca info video tanpa ffprobe: codec, ukuran, fps, bitrate, audio, rotasi, durasi."""
    info = {"h264": False, "yuv420": False, "w": 0, "h": 0, "fps": 30.0, "vbr": None,
            "audio": False, "rot": False, "dur": None}
    try:
        text = _run_ffmpeg(["-i", path], 60)
    except Exception:
        return info
    seen_video = False
    cbr = None
    abr = None
    for line in text.splitlines():
        m = re.search(r"Duration:\s*(\d+):(\d+):([\d.]+).*?bitrate:\s*(\d+)\s*kb/s", line)
        if m:
            info["dur"] = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
            cbr = int(m.group(4))
        elif "Video:" in line and "Attached pic" not in line and not seen_video:
            seen_video = True
            info["h264"] = "Video: h264" in line
            info["yuv420"] = "yuv420p" in line
            m = re.search(r"[ ,\[](\d{2,5})x(\d{2,5})[ ,\[]", line)
            if m:
                info["w"], info["h"] = int(m.group(1)), int(m.group(2))
            m = re.search(r"(\d+(?:\.\d+)?) fps", line)
            if m:
                info["fps"] = float(m.group(1))
            m = re.search(r"(\d+)\s*kb/s", line)
            if m:
                info["vbr"] = int(m.group(1))
        elif "Audio:" in line:
            info["audio"] = True
            m = re.search(r"(\d+)\s*kb/s", line)
            if m:
                abr = int(m.group(1))
        elif "displaymatrix" in line.lower() and "rotation" in line.lower():
            m = re.search(r"rotation of\s*(-?[\d.]+)", line)
            if m and abs(abs(float(m.group(1))) - 90) < 1 or (m and abs(abs(float(m.group(1))) - 270) < 1):
                info["rot"] = True
    if info["vbr"] is None and cbr:
        info["vbr"] = max(100, cbr - (abr or 128))
    if info["rot"]:
        info["w"], info["h"] = info["h"], info["w"]
    return info


def scan_gop(path, dur):
    """Ukur jarak keyframe terpanjang di 60 detik pertama (YouTube minta maks. ~4 detik)."""
    try:
        text = _run_ffmpeg(["-skip_frame", "nokey", "-t", "60", "-i", path, "-map", "0:v:0",
                            "-an", "-vf", "showinfo", "-f", "null", "-"], 90)
    except Exception:
        return None
    ts = sorted(float(x) for x in RE_PTS.findall(text))
    if not ts:
        return None
    span = min(dur or 60.0, 60.0)
    gaps = [b - a for a, b in zip(ts, ts[1:])] + [max(0.0, span - ts[-1])]
    return max(gaps)


QUALITY = [("Otomatis (disarankan)", 0), ("1080p", 1080), ("720p", 720), ("480p", 480)]
Q_CAP = dict(QUALITY)
PREP_VER = "v2"


def source_issue(info, gop):
    """Alasan video belum standar YouTube ('' = sudah sesuai, boleh disalin langsung tanpa optimasi)."""
    if not info["h264"] or not info["yuv420"]:
        return "format video belum standar"
    if info["rot"]:
        return "video berotasi"
    fps = info["fps"]
    if fps > 60.5 or fps < 23:
        return "fps tidak standar"
    w, h = info["w"], info["h"]
    short = min(w, h) if w and h else 720
    lo, hi = yt_range(short, fps >= 50)
    vbr = info["vbr"]
    if not vbr:
        return "bitrate tidak diketahui"
    if vbr > hi * 1.1:
        return "bitrate terlalu tinggi"
    if vbr < lo * 0.75:
        return "bitrate terlalu rendah"
    if gop is None:
        return "keyframe tidak terbaca"
    if gop > 2.6:
        return "keyframe terlalu jarang"
    return ""


def make_plan(info, gop, optimize=True, cap=0):
    """Putuskan: salin langsung / optimasi sekali lalu salin / (opsional) encode langsung."""
    w, h = info["w"], info["h"]
    short = min(w, h) if w and h else 720
    reason = source_issue(info, gop)
    if not reason:
        return {"mode": "copy", "desc": "⚡ Tanpa encode · video sudah sesuai standar YouTube"}
    out_short = min(short, cap or (720 if WEAK else 1080))
    fps_src = info["fps"]
    if fps_src >= 50:
        fps = min(60, int(round(fps_src)))
    elif fps_src > 31:
        fps = 30
    else:
        fps = max(24, int(round(fps_src)))
    if WEAK and fps > 30:
        fps = 30
    kbps = yt_target(out_short, fps >= 50)
    plan = {"fps": fps, "kbps": kbps, "scale": out_short if out_short < short else None,
            "portrait": bool(w and h and w < h), "out_short": out_short, "reason": reason}
    if optimize:
        plan.update(mode="prepare",
                    desc="✨ Dioptimalkan sekali ke %dp%d · %.1f Mbps stabil (%s), lalu disalin tanpa encode"
                         % (out_short, fps, kbps / 1000.0, reason))
    else:
        plan.update(mode="live", preset="superfast" if WEAK else "veryfast", threads="1" if WEAK else "2",
                    desc="🔧 Encode langsung %dp%d · %.1f Mbps (%s) · CPU berat" % (out_short, fps, kbps / 1000.0, reason))
    return plan


# ---- optimasi sekali: hasilnya konsisten (CBR, keyframe tiap 2 detik, fps tetap, audio AAC 128k, loop mulus) ----
def prep_path(path, plan):
    st = os.stat(path)
    sig = "|".join(str(x) for x in (PREP_VER, os.path.abspath(path), st.st_size, int(st.st_mtime),
                                    plan["out_short"], plan["fps"], plan["kbps"]))
    return os.path.join(CACHE_DIR, hashlib.sha1(sig.encode("utf-8")).hexdigest()[:20] + ".mp4")


def prep_cmd(path, out_part, plan, has_audio):
    fps, br = plan["fps"], plan["kbps"]
    vf = ["fps=%d" % fps]
    if plan["scale"]:
        s = plan["scale"]
        vf.append("scale=%d:-2" % s if plan["portrait"] else "scale=-2:%d" % s)
    vf.append("format=yuv420p")
    cmd = [FFMPEG, "-hide_banner", "-nostdin", "-y", "-stats_period", "1", "-i", path]
    if has_audio:
        cmd += ["-map", "0:v:0", "-map", "0:a:0"]
    else:  # YouTube wajib ada audio: sisipkan senyap
        cmd += ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
                "-map", "0:v:0", "-map", "1:a:0"]
    cmd += ["-vf", ",".join(vf), "-c:v", "libx264", "-preset", "superfast" if WEAK else "veryfast",
            "-profile:v", "high", "-level", "4.2",
            "-b:v", "%dk" % br, "-minrate", "%dk" % br, "-maxrate", "%dk" % br, "-bufsize", "%dk" % (br * 2),
            "-x264-params", "nal-hrd=cbr:force-cfr=1",
            "-g", str(fps * 2), "-keyint_min", str(fps * 2), "-sc_threshold", "0",
            "-threads", str(max(1, NCPU - 1)),
            "-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2", "-shortest",
            "-movflags", "+faststart", "-f", "mp4", out_part]
    return cmd


def _cache_ok(p):
    try:
        return os.path.isfile(p) and os.path.getsize(p) > 10000
    except OSError:
        return False


_PREP_GUARD = threading.Lock()
_PREP_JOBS = {}  # path cache -> {"lock", "pct", "eta"}: live lain dengan video sama menunggu, tidak render dobel


def prepare_video(path, plan, info, stop_event, progress):
    """Render sekali ke folder cache. progress(persen, sisa_detik, menunggu_live_lain)."""
    out = prep_path(path, plan)
    os.makedirs(CACHE_DIR, exist_ok=True)
    if _cache_ok(out):
        _touch(out)
        return out
    with _PREP_GUARD:
        job = _PREP_JOBS.setdefault(out, {"lock": threading.Lock(), "pct": 0.0, "eta": None})
    while not job["lock"].acquire(timeout=0.5):
        if stop_event.is_set():
            raise Cancelled()
        progress(job["pct"], job["eta"], True)
    try:
        if _cache_ok(out):
            _touch(out)
            return out
        dur = info["dur"] or 0
        need = int(plan["kbps"] * 1000 / 8.0 * dur * 1.15) + (200 << 20)
        try:
            free = shutil.disk_usage(CACHE_DIR).free
        except OSError:
            free = need
        if free < need:
            raise RuntimeError("Ruang disk kurang untuk optimasi (butuh ±%.1f GB, tersisa %.1f GB)"
                               % (need / 1073741824.0, free / 1073741824.0))
        part = out + ".part"
        _remove(part)
        cmd = prep_cmd(path, part, plan, info["audio"])
        log("optimasi mulai: %s -> %s" % (os.path.basename(path), " ".join(cmd[-14:-1])))
        t0 = time.time()
        tail = deque(maxlen=10)
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                text=True, encoding="utf-8", errors="replace", creationflags=PREP_FLAGS)
        try:
            for line in proc.stderr:
                if stop_event.is_set():
                    proc.kill()
                    raise Cancelled()
                m = RE_TIME.search(line)
                if m and "bitrate=" in line:
                    t = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
                    if dur:
                        job["pct"] = min(99.0, t * 100.0 / dur)
                        el = time.time() - t0
                        job["eta"] = el * (dur - t) / t if t > 2 else None
                    progress(job["pct"], job["eta"], False)
                elif line.strip():
                    tail.append(line.strip())
            rc = proc.wait()
        except BaseException:
            if proc.poll() is None:
                proc.kill()
            _remove(part)
            raise
        if rc != 0 or not _cache_ok(part):
            _remove(part)
            log("optimasi gagal rc=%s: %s" % (rc, " | ".join(tail)))
            raise RuntimeError("Optimasi video gagal: %s" % (tail[-1][:70] if tail else "ffmpeg berhenti"))
        os.replace(part, out)
        log("optimasi selesai (%.0f dtk): %s" % (time.time() - t0, os.path.basename(out)))
        return out
    finally:
        job["lock"].release()


def _touch(p):
    try:
        os.utime(p, None)
    except OSError:
        pass


def _remove(p):
    try:
        os.remove(p)
    except OSError:
        pass


def cache_size():
    try:
        return sum(e.stat().st_size for e in os.scandir(CACHE_DIR) if e.is_file())
    except OSError:
        return 0


def clean_cache(max_age_days=14, everything=False):
    """Hapus hasil optimasi lama (atau semuanya). File yang sedang dipakai live dilewati otomatis oleh Windows."""
    try:
        entries = list(os.scandir(CACHE_DIR))
    except OSError:
        return
    limit = time.time() - max_age_days * 86400
    for e in entries:
        try:
            if e.is_file() and (everything or e.name.endswith(".part") or e.stat().st_mtime < limit):
                os.remove(e.path)
        except OSError:
            pass


def build_cmd(src, key, plan, has_audio, remaining):
    cmd = [FFMPEG, "-hide_banner", "-nostdin", "-stats_period", "2", "-fflags", "+genpts",
           "-re", "-stream_loop", "-1", "-i", src]
    if has_audio:
        cmd += ["-map", "0:v:0", "-map", "0:a:0"]
    else:  # YouTube wajib ada audio
        cmd += ["-re", "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
                "-map", "0:v:0", "-map", "1:a:0"]
    mode = plan["mode"]
    if mode == "prepared":  # file hasil optimasi: video & audio sudah sesuai, cukup disalin
        cmd += ["-c", "copy"]
    elif mode == "copy":
        cmd += ["-c:v", "copy", "-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2"]
    else:  # encode langsung (hanya jika optimasi dimatikan)
        vf = []
        if plan["scale"]:
            s = plan["scale"]
            vf.append("scale=%d:-2" % s if plan["portrait"] else "scale=-2:%d" % s)
        vf.append("format=yuv420p")
        br, fps = plan["kbps"], plan["fps"]
        cmd += ["-vf", ",".join(vf), "-r", str(fps),
                "-c:v", "libx264", "-preset", plan["preset"], "-profile:v", "high", "-threads", plan["threads"],
                "-b:v", "%dk" % br, "-minrate", "%dk" % br, "-maxrate", "%dk" % br, "-bufsize", "%dk" % (br * 2),
                "-x264-params", "nal-hrd=cbr:force-cfr=1",
                "-g", str(fps * 2), "-keyint_min", str(fps * 2), "-sc_threshold", "0",
                "-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2"]
    if remaining:
        cmd += ["-t", str(int(remaining))]
    cmd += ["-flvflags", "no_duration_filesize", "-f", "flv", RTMP_URL + key]
    return cmd


def known_error(line):
    """Terjemahkan baris error ffmpeg ke pesan yang jelas (None jika tidak dikenali)."""
    l = (line or "").lower()
    if "no such file" in l or "invalid data found" in l:
        return "Video tidak bisa dibaca / file hilang"
    if "403" in l or "401" in l or "forbidden" in l or "denied" in l or "authent" in l:
        return "Stream key ditolak YouTube (cek key, atau live belum dibuat di YouTube Studio)"
    if any(k in l for k in ("unreachable", "resolve", "getaddrinfo", "name or service")):
        return "Server YouTube tidak terjangkau (DNS / jaringan komputer ini)"
    if "timed out" in l:
        return "Waktu menyambung ke YouTube habis"
    if "refused" in l:
        return "Sambungan ditolak server YouTube"
    if any(k in l for k in ("reset by peer", "broken pipe", "input/output", "i/o error", "write header",
                            "connection reset")):
        return "Koneksi diputus di tengah jalan (oleh YouTube atau jaringan)"
    return None


def friendly_error(known, last):
    return known or (last or "").strip()[:70] or "Koneksi terputus"


def fmt(sec):
    sec = max(0, int(sec))
    return "%02d:%02d:%02d" % (sec // 3600, sec % 3600 // 60, sec % 60)


def fmt_dt(ts):
    d = datetime.fromtimestamp(ts)
    return "%d %s %d %02d:%02d" % (d.day, BULAN[d.month - 1], d.year, d.hour, d.minute)


# ---------------------------------------------------------------- Stream ---
class Stream:
    def __init__(self, name, key, path, start_at=None, hours=0, stop_at=None, optimize=True, cap=0):
        self.name = name
        self.key = key
        self.path = path
        self.src = path
        self.start_at = start_at
        self.hours = hours
        self.stop_at = stop_at
        self.optimize = optimize
        self.cap = cap
        self.sched = "Terjadwal" if start_at else "Menyiapkan..."
        self.status = self.sched
        self.mode_desc = ""
        self.plan = None
        self.has_audio = True
        self.opt_pct = 0.0
        self.opt_eta = None
        self.opt_wait = False
        self.done = False
        self.stopped = False
        self.failed = False
        self.proc = None
        self.ps = None
        self.start_ts = None
        self.end_ts = None
        self.speed = None
        self.bitrate = 0.0
        self.last_progress = time.time()
        self.err_msg = ""
        self.retries = 0
        self.stop_event = threading.Event()
        threading.Thread(target=self._run, daemon=True).start()

    @property
    def bounded(self):
        return bool(self.stop_at or self.hours)

    def _time_left(self):
        return None if self.end_ts is None else self.end_ts - time.time()

    def _on_prog(self, pct, eta, waiting):
        self.opt_pct, self.opt_eta, self.opt_wait = pct, eta, waiting

    def _run(self):
        try:
            if not self.stop_event.is_set():
                self._prepare()  # periksa video, optimasi sekali bila perlu (selagi menunggu jadwal)
            while self.start_at and not self.stop_event.is_set() and time.time() < self.start_at:
                self.stop_event.wait(max(0.1, min(5.0, self.start_at - time.time())))
            if not self.stop_event.is_set():
                self.start_ts = time.time()
                if self.stop_at:
                    self.end_ts = self.stop_at
                elif self.hours:
                    self.end_ts = self.start_ts + self.hours * 3600
                self.status = "Menyiapkan..."
                self._loop()
        except Cancelled:
            pass
        except Exception as e:
            self.failed = True
            self.err_msg = (str(e) or "Terjadi kesalahan")[:110]
            log("[%s] gagal: %s\n%s" % (self.name, e, traceback.format_exc()))
        self.status = "Gagal" if self.failed else ("Dihentikan" if self.stopped else "Selesai")
        self.done = True

    def _prepare(self):
        info = probe(self.path)
        if not info["w"] and not info["dur"]:
            raise RuntimeError("Video tidak bisa dibaca (format tidak didukung atau file rusak)")
        gop = scan_gop(self.path, info["dur"]) if info["h264"] and info["yuv420"] else None
        plan = make_plan(info, gop, self.optimize, self.cap)
        self.mode_desc = plan["desc"]
        self.plan = plan
        self.has_audio = info["audio"]
        if plan["mode"] == "prepare":
            self.status = "Mengoptimalkan"
            self.src = prepare_video(self.path, plan, info, self.stop_event, self._on_prog)
            self.has_audio = True
            self.plan = {"mode": "prepared"}
            self.mode_desc = "⚡ Hasil optimasi %dp%d · %.1f Mbps stabil · disalin tanpa encode (CPU ringan)" % (
                plan["out_short"], plan["fps"], plan["kbps"] / 1000.0)
            self.status = self.sched
        log("[%s] rencana: %s" % (self.name, self.mode_desc))

    def _watchdog(self, proc):
        """Jika tidak ada kemajuan 60 detik (macet), matikan ffmpeg supaya disambung ulang otomatis."""
        while proc.poll() is None:
            if self.stop_event.wait(5):
                return
            if time.time() - self.last_progress > 60:
                log("[%s] watchdog: tidak ada kemajuan 60 dtk, restart ffmpeg" % self.name)
                try:
                    proc.kill()
                except Exception:
                    pass
                return

    def _loop(self):
        fails = 0
        while not self.stop_event.is_set():
            left = self._time_left()
            if left is not None and left <= 2:
                break
            cmd = build_cmd(self.src, self.key, self.plan, self.has_audio, left)
            self.status = "Menyambung ke YouTube..."
            self.speed, self.bitrate = None, 0.0
            self.last_progress = time.time()
            tail = deque(maxlen=14)
            known_err = None
            live_since = None
            win = deque(maxlen=6)
            try:
                self.proc = subprocess.Popen(
                    cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                    creationflags=PROC_FLAGS)
                try:
                    self.ps = psutil.Process(self.proc.pid)
                    self.ps.cpu_percent(None)
                except Exception:
                    self.ps = None
                threading.Thread(target=self._watchdog, args=(self.proc,), daemon=True).start()
                for line in self.proc.stderr:
                    if self.stop_event.is_set():
                        break
                    if "time=" in line and "bitrate=" in line:
                        now = time.time()
                        if live_since is None:
                            live_since = now
                        self.status = "LIVE"
                        self.err_msg = ""
                        self.last_progress = now
                        m = RE_TIME.search(line)
                        if m:
                            t = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
                            win.append((now, t))
                            if len(win) >= 3 and win[-1][0] - win[0][0] >= 5:
                                self.speed = (win[-1][1] - win[0][1]) / (win[-1][0] - win[0][0])
                        m = RE_BR.search(line)
                        if m:
                            self.bitrate = float(m.group(1))
                    else:
                        s = line.strip()
                        if s:
                            tail.append(s)
                        if RE_ERR.search(line):
                            known_err = known_err or known_error(line)
                    left = self._time_left()
                    if left is not None and left <= 0:
                        self._kill()
                        break
                self.proc.wait()
            except Exception as e:
                tail.append(str(e))

            if self.stop_event.is_set():
                break
            left = self._time_left()
            if left is not None and left <= 2:
                break
            ran = (time.time() - live_since) if live_since else 0
            fails = 0 if ran >= 30 else fails + 1  # sempat lancar >30 dtk: anggap kegagalan baru
            self.retries += 1
            last = next((l for l in reversed(tail) if RE_ERR.search(l)), tail[-1] if tail else "")
            self.err_msg = friendly_error(known_err, last)
            log("[%s] putus setelah %.0f dtk live (rc=%s) -> %s | %s" % (
                self.name, ran, self.proc.returncode if self.proc else "?", self.err_msg, " | ".join(tail)))
            delay = 3 if fails <= 1 else min(20, 3 * 2 ** (fails - 1))
            if known_err and known_err.startswith("Stream key ditolak"):
                delay = max(delay, 20)
            self.status = "Terputus"
            self.stop_event.wait(delay)

    def _kill(self):
        p = self.proc
        if p and p.poll() is None:
            try:
                p.terminate()
                try:
                    p.wait(timeout=3)
                except Exception:
                    p.kill()
            except Exception:
                pass

    def stop(self):
        self.stopped = True
        self.stop_event.set()
        self._kill()

    # ----- info untuk tampilan -----
    def timer_text(self):
        if self.done:
            return "-"
        if self.status == "Mengoptimalkan":
            return "Optimasi %d%%" % self.opt_pct
        if self.status == "Terjadwal":
            return "Mulai %s lagi" % fmt(self.start_at - time.time())
        if self.start_ts is None:
            return "-"
        if self.end_ts is None:
            return "Jalan " + fmt(time.time() - self.start_ts)
        return "Sisa " + fmt(self.end_ts - time.time())

    def progress(self):
        if not self.start_ts or not self.end_ts or self.end_ts <= self.start_ts:
            return 0.0
        if self.done and not self.stopped:
            return 1.0
        return min(1.0, max(0.0, (time.time() - self.start_ts) / (self.end_ts - self.start_ts)))

    def get_health(self):
        """(level, teks) -> level: ok / warn / bad / idle"""
        if self.failed:
            return ("bad", self.err_msg or "Gagal")
        if self.done:
            return ("idle", self.status)
        if self.status == "Mengoptimalkan":
            eta = " · sisa ±%s" % fmt(self.opt_eta) if self.opt_eta else ""
            if self.opt_wait:
                return ("warn", "Menunggu optimasi video yang sama dari live lain (%d%%%s)" % (self.opt_pct, eta))
            return ("warn", "Mengoptimalkan video %d%%%s · sekali saja, setelah itu CPU ringan" % (self.opt_pct, eta))
        if self.status == "Terjadwal":
            return ("idle", "Video siap · menunggu waktu mulai" if self.plan else "Memeriksa video...")
        if self.status == "Terputus":
            return ("bad", "%s · sambung ulang ke-%d" % (self.err_msg or "Koneksi terputus", self.retries))
        if self.status == "LIVE":
            if time.time() - self.last_progress > 30:
                return ("bad", "Tidak ada data terkirim ke YouTube")
            if self.speed is not None and self.speed < 0.9:
                if SYS_CPU >= 90:
                    return ("warn", "Tersendat: CPU komputer hampir penuh")
                return ("warn", "Pengiriman ke YouTube tertahan (jaringan, rute ke YouTube, atau disk lambat)")
            mbps = self.bitrate / 1000.0
            return ("ok", "Lancar · %.1f Mbps" % mbps if mbps > 0 else "Lancar")
        if self.retries:
            return ("warn", "Menyambung ulang (percobaan %d)..." % (self.retries + 1))
        return ("warn", "Menyiapkan video..." if self.status == "Menyiapkan..." else "Menyambung ke YouTube...")

    def usage(self):
        try:
            if self.ps and self.proc and self.proc.poll() is None:
                return (self.ps.cpu_percent(None) / NCPU, self.ps.memory_info().rss / 1048576.0)
        except Exception:
            pass
        return None


# -------------------------------------------------------------------- UI ---
BG = "#0f1115"
SIDE = "#14171d"
CARD = "#181b22"
CARD2 = "#20242d"
TXT = "#e8eaf0"
MUTED = "#8b93a5"
GREEN = "#22c55e"
AMBER = "#f59e0b"
RED = "#ef4444"
BLUE = "#3b82f6"
GREY = "#4b5263"
ACCENT = "#6366f1"
HEALTH = {  # level: (warna latar, warna teks, simbol)
    "ok": ("#12301f", "#4ade80", "✓"),
    "warn": ("#3a2a0b", AMBER, "⚠"),
    "bad": ("#3a1517", "#f87171", "✕"),
    "idle": (CARD2, MUTED, "•"),
}


def level_color(p):
    return GREEN if p < 70 else (AMBER if p < 90 else RED)


def cfg(w, **kw):
    """configure hanya jika nilainya berubah (hemat CPU di komputer lemah)."""
    last = getattr(w, "_last", None)
    if last is None:
        last = w._last = {}
    changed = {k: v for k, v in kw.items() if last.get(k) != v}
    if changed:
        last.update(changed)
        w.configure(**changed)


def set_bar(bar, v):
    v = round(v * 200) / 200.0
    if getattr(bar, "_v", None) != v:
        bar._v = v
        bar.set(v)


def put(entry, text):
    entry.delete(0, "end")
    entry.insert(0, text)


class DTPicker(ctk.CTkFrame):
    """Pemilih tanggal & jam sederhana (ringan, tanpa pustaka tambahan)."""

    def __init__(self, parent, title):
        super().__init__(parent, fg_color=CARD2, corner_radius=12)
        self.mon = tk.StringVar()
        self.yr = tk.StringVar()
        lab = dict(text_color=MUTED, font=ctk.CTkFont(size=12))
        ctk.CTkLabel(self, text=title, **lab).grid(row=0, column=0, columnspan=3, sticky="w", padx=12, pady=(10, 2))
        ent = dict(width=52, height=32, corner_radius=8, fg_color=BG, border_width=0, justify="center")
        om = dict(height=32, corner_radius=8, fg_color=BG, button_color=GREY, button_hover_color=ACCENT,
                  dynamic_resizing=False)
        self.day = ctk.CTkEntry(self, **ent)
        self.day.grid(row=1, column=0, padx=(12, 4))
        ctk.CTkOptionMenu(self, values=BULAN, variable=self.mon, width=76, **om).grid(row=1, column=1, padx=4)
        y = datetime.now().year
        ctk.CTkOptionMenu(self, values=[str(y), str(y + 1)], variable=self.yr, width=84, **om
                          ).grid(row=1, column=2, padx=(4, 12))
        ctk.CTkLabel(self, text="Jam (00-23)  ·  Menit (00-59)", **lab
                     ).grid(row=2, column=0, columnspan=3, sticky="w", padx=12, pady=(8, 2))
        self.hr = ctk.CTkEntry(self, **ent)
        self.hr.grid(row=3, column=0, padx=(12, 4))
        self.mi = ctk.CTkEntry(self, **ent)
        self.mi.grid(row=3, column=1, padx=4, sticky="w")
        self.clock = ctk.CTkLabel(self, text="", text_color=MUTED, font=ctk.CTkFont(size=11))
        self.clock.grid(row=4, column=0, columnspan=3, sticky="w", padx=12, pady=(8, 10))

    def set(self, dt):
        put(self.day, "%d" % dt.day)
        self.mon.set(BULAN[dt.month - 1])
        self.yr.set(str(dt.year))
        put(self.hr, "%02d" % dt.hour)
        put(self.mi, "%02d" % dt.minute)

    def get(self):
        return datetime(int(self.yr.get()), BULAN.index(self.mon.get()) + 1, int(self.day.get().strip()),
                        int(self.hr.get().strip()), int(self.mi.get().strip()))


class App:
    def __init__(self, root):
        self.root = root
        root.title("LiveYT - YouTube Live Streamer")
        root.geometry("1220x780")
        root.minsize(980, 620)
        root.configure(fg_color=BG)
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        ico = resource_path("icon.ico")
        if IS_NT and os.path.isfile(ico):
            root.after(300, lambda: self._set_icon(ico))
        self.rows = []
        self.cols = 0
        self.tick = 0
        self.video_path = ""
        self.opt_var = tk.BooleanVar(value=True)
        self.q_var = tk.StringVar(value=QUALITY[0][0])
        self.mode_var = tk.StringVar(value="Sekarang")
        self.stop_var = tk.StringVar(value=STOP_OPTS[0][0])
        self.ready = threading.Event()
        self.prep_err = None
        self.me = psutil.Process()
        self.me.cpu_percent(None)
        psutil.cpu_percent(None)

        root.grid_columnconfigure(1, weight=1)
        root.grid_rowconfigure(0, weight=1)
        self.build_sidebar()
        self.build_main()
        threading.Thread(target=clean_cache, daemon=True).start()
        self.update_cache_lbl()
        threading.Thread(target=self._prep, daemon=True).start()
        self.refresh()

    def _prep(self):
        global FFMPEG
        try:
            FFMPEG = prepare_ffmpeg()
        except Exception as e:
            self.prep_err = str(e)
        self.ready.set()

    def _set_icon(self, ico):
        try:
            self.root.iconbitmap(ico)
        except Exception:
            pass

    # ---------------- sidebar (form) ----------------
    def section(self, text):
        ctk.CTkLabel(self.side, text=text, text_color=MUTED, anchor="w",
                     font=ctk.CTkFont(size=12)).pack(fill="x", padx=18, pady=(14, 4))

    def build_sidebar(self):
        self.sidebar = ctk.CTkFrame(self.root, fg_color=SIDE, corner_radius=0)
        self.sidebar.grid(row=0, column=0, sticky="ns")
        self.sidebar.grid_rowconfigure(0, weight=1)
        self.side = ctk.CTkScrollableFrame(self.sidebar, width=320, fg_color=SIDE, corner_radius=0)
        self.side.grid(row=0, column=0, sticky="nsew")

        brand = ctk.CTkFrame(self.side, fg_color="transparent")
        brand.pack(fill="x", padx=16, pady=(14, 4))
        ctk.CTkLabel(brand, text="●", text_color=RED, font=ctk.CTkFont(size=24)).pack(side="left")
        b = ctk.CTkFrame(brand, fg_color="transparent")
        b.pack(side="left", padx=8)
        ctk.CTkLabel(b, text="LiveYT", text_color=TXT, font=ctk.CTkFont(size=24, weight="bold")).pack(anchor="w")
        ctk.CTkLabel(b, text="Live YouTube nonstop, sampai %d sekaligus" % MAX_STREAMS, text_color=MUTED,
                     font=ctk.CTkFont(size=11)).pack(anchor="w")
        ctk.CTkLabel(b, text="By : Andiasyah", text_color=MUTED,
                     font=ctk.CTkFont(size=10)).pack(anchor="w")
        if WEAK:
            ctk.CTkLabel(self.side, text="💡 Komputer spek rendah terdeteksi: video dioptimalkan ke 720p supaya prosesnya cepat. "
                         "Saat live berjalan, CPU tetap sangat ringan.", text_color=AMBER, justify="left",
                         wraplength=290, font=ctk.CTkFont(size=11), anchor="w").pack(fill="x", padx=18, pady=(6, 0))

        self.section("Nama Live (opsional)")
        self.name_entry = ctk.CTkEntry(self.side, height=38, corner_radius=10, fg_color=CARD2,
                                       border_width=0, placeholder_text="mis. Live Musik 1")
        self.name_entry.pack(fill="x", padx=16)

        self.section("Stream Key")
        kb = ctk.CTkFrame(self.side, fg_color="transparent")
        kb.pack(fill="x", padx=16)
        kb.columnconfigure(0, weight=1)
        self.key_entry = ctk.CTkEntry(kb, height=38, corner_radius=10, fg_color=CARD2, border_width=0,
                                      show="•", placeholder_text="xxxx-xxxx-xxxx-xxxx-xxxx")
        self.key_entry.grid(row=0, column=0, sticky="ew")
        self.eye = ctk.CTkButton(kb, text="Lihat", width=58, height=38, corner_radius=10, fg_color=CARD2,
                                 hover_color=GREY, text_color=MUTED, command=self.toggle_key)
        self.eye.grid(row=0, column=1, padx=(6, 0))

        self.section("Video")
        self.video_entry = ctk.CTkEntry(self.side, height=38, corner_radius=10, fg_color=CARD2,
                                        border_width=0, placeholder_text="Belum ada video dipilih")
        self.video_entry.configure(state="readonly")
        self.video_entry.pack(fill="x", padx=16)
        ctk.CTkButton(self.side, text="📁  Pilih Video dari Komputer", height=36, corner_radius=10,
                      fg_color=ACCENT, hover_color="#4f46e5", command=self.pick_video
                      ).pack(fill="x", padx=16, pady=(6, 0))
        ctk.CTkSwitch(self.side, text="Optimalkan video (disarankan)", variable=self.opt_var,
                      progress_color=ACCENT, text_color=TXT, font=ctk.CTkFont(size=12)
                      ).pack(fill="x", padx=18, pady=(12, 0))
        ctk.CTkLabel(self.side, text="Dibuat sekali agar tampilan & bitrate di YouTube stabil, lalu live hanya "
                     "menyalin file (CPU sangat ringan, mulus untuk 2 sampai 15 live).", text_color=MUTED,
                     justify="left", anchor="w", wraplength=290, font=ctk.CTkFont(size=11)
                     ).pack(fill="x", padx=18, pady=(2, 0))
        self.section("Kualitas hasil optimasi")
        ctk.CTkOptionMenu(self.side, values=[q[0] for q in QUALITY], variable=self.q_var, height=36,
                          corner_radius=10, fg_color=CARD2, button_color=GREY, button_hover_color=ACCENT,
                          dynamic_resizing=False).pack(fill="x", padx=16)
        cb = ctk.CTkFrame(self.side, fg_color="transparent")
        cb.pack(fill="x", padx=16, pady=(8, 0))
        cb.columnconfigure((0, 1), weight=1)
        ctk.CTkButton(cb, text="Bersihkan cache", height=30, corner_radius=8, fg_color=CARD2, hover_color=GREY,
                      text_color=TXT, font=ctk.CTkFont(size=11), command=self.clear_cache
                      ).grid(row=0, column=0, sticky="ew", padx=(0, 4))
        ctk.CTkButton(cb, text="Buka folder log", height=30, corner_radius=8, fg_color=CARD2, hover_color=GREY,
                      text_color=TXT, font=ctk.CTkFont(size=11), command=self.open_data_dir
                      ).grid(row=0, column=1, sticky="ew", padx=(4, 0))
        self.cache_lbl = ctk.CTkLabel(self.side, text="", text_color=MUTED, anchor="w", font=ctk.CTkFont(size=11))
        self.cache_lbl.pack(fill="x", padx=18, pady=(4, 0))

        self.section("Mulai")
        self.seg_start = ctk.CTkSegmentedButton(
            self.side, values=["Sekarang", "Jadwalkan"], variable=self.mode_var, height=36,
            selected_color=ACCENT, selected_hover_color="#4f46e5", fg_color=CARD2,
            unselected_color=CARD2, unselected_hover_color=GREY, command=self.on_mode)
        self.seg_start.pack(fill="x", padx=16)
        self.start_picker = DTPicker(self.side, "Jadwal mulai  (hari · bulan · tahun)")

        self.section("Berhenti")
        self.stop_menu = ctk.CTkOptionMenu(
            self.side, values=[o[0] for o in STOP_OPTS], variable=self.stop_var, height=36, corner_radius=10,
            fg_color=CARD2, button_color=GREY, button_hover_color=ACCENT, dynamic_resizing=False,
            command=self.on_stop)
        self.stop_menu.pack(fill="x", padx=16)
        self.custom_frame = ctk.CTkFrame(self.side, fg_color="transparent")
        ctk.CTkLabel(self.custom_frame, text="Jumlah jam", text_color=MUTED,
                     font=ctk.CTkFont(size=12)).pack(side="left")
        self.custom_entry = ctk.CTkEntry(self.custom_frame, width=130, height=34, corner_radius=10,
                                         fg_color=CARD2, border_width=0, placeholder_text="mis. 6 atau 6.5")
        self.custom_entry.pack(side="right")
        self.stop_picker = DTPicker(self.side, "Jadwal berhenti  (hari · bulan · tahun)")

        self.prep_lbl = ctk.CTkLabel(self.sidebar, text="⏳ Menyiapkan mesin streaming (sekali saja)...",
                                     text_color=AMBER, font=ctk.CTkFont(size=11))
        self.prep_lbl.grid(row=1, column=0, pady=(6, 0))
        self.start_btn = ctk.CTkButton(self.sidebar, text="▶   Mulai Live", height=48, corner_radius=12,
                                       fg_color=GREEN, hover_color="#16a34a", text_color="#06240f",
                                       font=ctk.CTkFont(size=15, weight="bold"), command=self.start_live)
        self.start_btn.grid(row=2, column=0, sticky="ew", padx=18, pady=(6, 16))

    def on_mode(self, value):
        if value == "Jadwalkan":
            self.start_picker.set((datetime.now() + timedelta(hours=1)).replace(minute=0))
            self.start_picker.pack(fill="x", padx=16, pady=(8, 0), after=self.seg_start)
            self.start_btn.configure(text="🕒   Jadwalkan Live", fg_color=BLUE, hover_color="#2563eb",
                                     text_color="#ffffff")
        else:
            self.start_picker.pack_forget()
            self.start_btn.configure(text="▶   Mulai Live", fg_color=GREEN, hover_color="#16a34a",
                                     text_color="#06240f")
        if self.stop_kind() == "at":
            self.on_stop(self.stop_var.get())

    def stop_kind(self):
        for label, kind, val in STOP_OPTS:
            if label == self.stop_var.get():
                return kind
        return "none"

    def on_stop(self, value):
        self.custom_frame.pack_forget()
        self.stop_picker.pack_forget()
        kind = self.stop_kind()
        if kind == "custom":
            self.custom_frame.pack(fill="x", padx=18, pady=(8, 0), after=self.stop_menu)
        elif kind == "at":
            try:
                base = self.start_picker.get() if self.mode_var.get() == "Jadwalkan" else datetime.now()
            except ValueError:
                base = datetime.now()
            self.stop_picker.set((base + timedelta(hours=8)).replace(minute=0))
            self.stop_picker.pack(fill="x", padx=16, pady=(8, 0), after=self.stop_menu)

    def update_cache_lbl(self):
        cfg(self.cache_lbl, text="Cache optimasi: %.0f MB" % (cache_size() / 1048576.0))

    def clear_cache(self):
        if not messagebox.askyesno("Bersihkan cache", "Hapus semua hasil optimasi video?\n\nLive yang sedang "
                                   "berjalan tidak terganggu. Video akan dioptimalkan lagi saat dipakai berikutnya."):
            return
        clean_cache(everything=True)
        self.update_cache_lbl()

    @staticmethod
    def open_data_dir():
        try:
            os.makedirs(DATA_DIR, exist_ok=True)
            os.startfile(DATA_DIR)
        except Exception:
            pass

    def toggle_key(self):
        hidden = self.key_entry.cget("show") == "•"
        self.key_entry.configure(show="" if hidden else "•")
        self.eye.configure(text="Sembunyi" if hidden else "Lihat")

    def pick_video(self):
        vids = os.path.join(os.path.expanduser("~"), "Videos")
        path = filedialog.askopenfilename(
            title="Pilih video untuk live",
            initialdir=vids if os.path.isdir(vids) else os.path.expanduser("~"),
            filetypes=[("Video", "*.mp4 *.mkv *.mov *.avi *.flv *.webm *.ts *.m4v *.wmv"),
                       ("Semua file", "*.*")])
        if path:
            self.set_video(path)

    def set_video(self, path):
        self.video_path = path
        self.video_entry.configure(state="normal")
        self.video_entry.delete(0, "end")
        if path:
            self.video_entry.insert(0, os.path.basename(path))
        self.video_entry.configure(state="readonly")

    # ---------------- area utama ----------------
    def stat_card(self, parent, col, title, bar=True):
        c = ctk.CTkFrame(parent, fg_color=CARD, corner_radius=14)
        c.grid(row=0, column=col, sticky="ew", padx=(0 if col == 0 else 8, 0))
        ctk.CTkLabel(c, text=title, text_color=MUTED, font=ctk.CTkFont(size=11), anchor="w"
                     ).pack(fill="x", padx=14, pady=(10, 0))
        val = ctk.CTkLabel(c, text="-", text_color=TXT, font=ctk.CTkFont(size=18, weight="bold"), anchor="w")
        val.pack(fill="x", padx=14)
        pb = note = None
        if bar:
            pb = ctk.CTkProgressBar(c, height=6, corner_radius=3, fg_color=CARD2, progress_color=GREEN)
            pb.set(0)
            pb.pack(fill="x", padx=14, pady=(4, 0))
            note = ctk.CTkLabel(c, text="", text_color=MUTED, font=ctk.CTkFont(size=11), anchor="w")
            note.pack(fill="x", padx=14, pady=(2, 8))
        else:
            ctk.CTkFrame(c, height=6, fg_color="transparent").pack(pady=(4, 12))
        return val, pb, note

    def build_main(self):
        main = ctk.CTkFrame(self.root, fg_color="transparent")
        main.grid(row=0, column=1, sticky="nsew", padx=16, pady=14)
        bar = ctk.CTkFrame(main, fg_color="transparent")
        bar.pack(fill="x")
        ctk.CTkLabel(bar, text="Live Berjalan", text_color=TXT,
                     font=ctk.CTkFont(size=20, weight="bold")).pack(side="left")
        ctk.CTkButton(bar, text="Hentikan Semua", width=130, height=34, fg_color="transparent",
                      border_width=1, border_color=RED, text_color=RED, hover_color="#2a1517",
                      command=self.stop_all).pack(side="right")
        self.count_lbl = ctk.CTkLabel(bar, text="0 / %d aktif" % MAX_STREAMS, fg_color=CARD2, corner_radius=14,
                                      text_color=TXT, width=100, height=30,
                                      font=ctk.CTkFont(size=12, weight="bold"))
        self.count_lbl.pack(side="right", padx=12)

        stats = ctk.CTkFrame(main, fg_color="transparent")
        stats.pack(fill="x", pady=12)
        stats.columnconfigure((0, 1, 2), weight=1, uniform="stat")
        self.cpu_val, self.cpu_bar, self.cpu_note = self.stat_card(stats, 0, "CPU komputer / RDP")
        self.ram_val, self.ram_bar, self.ram_note = self.stat_card(stats, 1, "RAM terpakai")
        self.hl_val, _, _ = self.stat_card(stats, 2, "Kondisi live", bar=False)

        self.list_frame = ctk.CTkScrollableFrame(main, fg_color="transparent")
        self.list_frame.pack(fill="both", expand=True)
        self.empty_lbl = ctk.CTkLabel(
            self.list_frame, text="Belum ada live.\nIsi form di kiri lalu klik “Mulai Live”.",
            text_color=MUTED, font=ctk.CTkFont(size=13), justify="center")
        self.empty_lbl.grid(row=0, column=0, columnspan=3, pady=70)
        self.relayout(1)

    # ---------------- logika ----------------
    def active(self):
        return [r for r in self.rows if not r["s"].done]

    def start_live(self):
        key = self.key_entry.get().strip()
        path = self.video_path
        if not self.ready.is_set():
            return messagebox.showinfo("Tunggu", "Mesin streaming masih disiapkan (sekali saja). Coba lagi sebentar.")
        if self.prep_err:
            return messagebox.showerror("Error", "Gagal menyiapkan mesin streaming:\n" + self.prep_err)
        if not key or " " in key:
            return messagebox.showwarning("Stream Key", "Isi Stream Key YouTube dengan benar.")
        if not path or not os.path.isfile(path):
            return messagebox.showwarning("Video", "Pilih file video terlebih dahulu.")
        if len(self.active()) >= MAX_STREAMS:
            return messagebox.showinfo("Penuh", "Maksimal %d live berjalan bersamaan." % MAX_STREAMS)
        if any(r["s"].key == key for r in self.active()):
            return messagebox.showwarning("Duplikat", "Stream Key ini sedang dipakai live lain.")

        start_at = None
        if self.mode_var.get() == "Jadwalkan":
            try:
                start_at = self.start_picker.get().timestamp()
            except ValueError:
                return messagebox.showwarning("Jadwal mulai", "Tanggal atau jam mulai tidak valid.")
            if start_at <= time.time() + 5:
                return messagebox.showwarning("Jadwal mulai", "Waktu mulai sudah lewat. Pilih waktu yang akan datang.")
        base = start_at or time.time()

        hours, stop_at = 0, None
        kind = self.stop_kind()
        if kind == "hours":
            hours = [o[2] for o in STOP_OPTS if o[0] == self.stop_var.get()][0]
        elif kind == "custom":
            try:
                hours = float(self.custom_entry.get().strip().replace(",", "."))
                if not 0 < hours <= 240:
                    raise ValueError
            except ValueError:
                return messagebox.showwarning("Berhenti", "Isi jumlah jam dengan angka, mis. 6 atau 6.5 (maks 240).")
        elif kind == "at":
            try:
                stop_at = self.stop_picker.get().timestamp()
            except ValueError:
                return messagebox.showwarning("Jadwal berhenti", "Tanggal atau jam berhenti tidak valid.")
            if stop_at < base + 60:
                return messagebox.showwarning("Jadwal berhenti",
                                              "Waktu berhenti harus minimal 1 menit setelah waktu mulai.")

        if SYS_CPU >= 85 and self.active():
            if not messagebox.askyesno("CPU sudah tinggi",
                                       "CPU komputer sudah %d%%. Menambah live bisa membuat semua live tersendat.\n\n"
                                       "Tetap tambahkan?" % SYS_CPU):
                return

        name = self.name_entry.get().strip() or "Live %d" % (len(self.rows) + 1)
        s = Stream(name, key, path, start_at, hours, stop_at, bool(self.opt_var.get()), Q_CAP.get(self.q_var.get(), 0))
        self.add_row(s)
        self.name_entry.delete(0, "end")
        self.key_entry.delete(0, "end")
        self.set_video("")

    def add_row(self, s):
        f = ctk.CTkFrame(self.list_frame, fg_color=CARD, corner_radius=16, border_width=1, border_color=CARD2)
        f.columnconfigure(0, weight=1)
        title = ctk.CTkLabel(f, text=s.name[:32], text_color=TXT, anchor="w",
                             font=ctk.CTkFont(size=15, weight="bold"))
        title.grid(row=0, column=0, sticky="w", padx=(16, 4), pady=(14, 0))
        badge = ctk.CTkLabel(f, text="Menyiapkan", width=92, height=24, corner_radius=12, fg_color=AMBER,
                             text_color="#1c1300", font=ctk.CTkFont(size=11, weight="bold"))
        badge.grid(row=0, column=1, padx=(4, 16), pady=(14, 0))
        sub = ctk.CTkLabel(f, text="", text_color=MUTED, anchor="w", justify="left", wraplength=330,
                           font=ctk.CTkFont(size=11))
        sub.grid(row=1, column=0, columnspan=2, sticky="ew", padx=16, pady=(2, 8))
        health = ctk.CTkLabel(f, text="", anchor="w", justify="left", corner_radius=8, height=30,
                              wraplength=320, font=ctk.CTkFont(size=12, weight="bold"))
        health.grid(row=2, column=0, columnspan=2, sticky="ew", padx=16)
        stat = ctk.CTkLabel(f, text="", text_color=TXT, anchor="w", font=ctk.CTkFont(size=12, weight="bold"))
        stat.grid(row=3, column=0, columnspan=2, sticky="ew", padx=16, pady=(10, 0))
        bar = ctk.CTkProgressBar(f, height=5, corner_radius=3, fg_color=CARD2, progress_color=GREEN)
        bar.set(0)
        if s.bounded:
            bar.grid(row=4, column=0, columnspan=2, sticky="ew", padx=16, pady=(8, 0))
        btn = ctk.CTkButton(f, text="■  Hentikan", height=36, corner_radius=10, fg_color=RED, hover_color="#dc2626")
        btn.grid(row=5, column=0, columnspan=2, sticky="ew", padx=16, pady=(12, 16))

        row = {"s": s, "f": f, "badge": badge, "sub": sub, "health": health, "stat": stat, "bar": bar,
               "btn": btn, "u": None}
        btn.configure(command=lambda r=row: self.on_btn(r))
        self.rows.append(row)
        self.place_cards()

    def on_btn(self, row):
        if row["s"].done:
            row["f"].destroy()
            self.rows.remove(row)
            self.place_cards()
        else:
            row["btn"].configure(state="disabled")
            row["s"].stop()

    def stop_all(self):
        for r in self.active():
            r["s"].stop()

    def relayout(self, cols):
        self.cols = cols
        for c in range(4):
            if c < cols:
                self.list_frame.columnconfigure(c, weight=1, uniform="card")
            else:
                self.list_frame.columnconfigure(c, weight=0, uniform="")

    def place_cards(self):
        if not self.rows:
            self.empty_lbl.grid(row=0, column=0, columnspan=3, pady=70)
            return
        self.empty_lbl.grid_forget()
        for i, r in enumerate(self.rows):
            r["f"].grid(row=i // self.cols, column=i % self.cols, sticky="new", padx=6, pady=6)

    @staticmethod
    def sub_text(s):
        name = os.path.basename(s.path)
        lines = ["📄 " + (name if len(name) <= 34 else name[:31] + "...")]
        if s.mode_desc:
            lines.append(s.mode_desc)
        parts = []
        if s.start_at:
            parts.append("Mulai " + fmt_dt(s.start_at))
        if s.stop_at:
            parts.append("Berhenti " + fmt_dt(s.stop_at))
        elif s.hours:
            parts.append("Durasi %g jam" % s.hours)
        if s.start_at or s.stop_at:
            lines.append("🕒 " + " · ".join(parts))
        return "\n".join(lines)

    def refresh(self):
        global SYS_CPU
        try:
            minimized = self.root.state() == "iconic"
        except Exception:
            minimized = False
        if minimized:  # jendela diminimalkan: hemat CPU
            self.root.after(3000, self.refresh)
            return
        self.tick += 1
        if self.tick % 30 == 1:
            self.update_cache_lbl()
        if self.ready.is_set() and self.prep_lbl.winfo_ismapped():
            self.prep_lbl.grid_remove() if not self.prep_err else cfg(self.prep_lbl, text="✕ Gagal menyiapkan mesin streaming", text_color=RED)

        if self.tick % 2 == 1:  # statistik sistem tiap 2 detik
            cpu = psutil.cpu_percent(None)
            SYS_CPU = cpu
            vm = psutil.virtual_memory()
            cfg(self.cpu_val, text="%d%%" % cpu, text_color=level_color(cpu))
            set_bar(self.cpu_bar, cpu / 100.0)
            cfg(self.cpu_bar, progress_color=level_color(cpu))
            cfg(self.ram_val, text="%.1f / %.1f GB" % (vm.used / 1073741824.0, vm.total / 1073741824.0),
                text_color=level_color(vm.percent))
            set_bar(self.ram_bar, vm.percent / 100.0)
            cfg(self.ram_bar, progress_color=level_color(vm.percent))
            try:
                tot_cpu = self.me.cpu_percent(None) / NCPU
                tot_ram = self.me.memory_info().rss / 1048576.0
            except Exception:
                tot_cpu = tot_ram = 0.0
            for r in self.rows:
                r["u"] = r["s"].usage()
                if r["u"]:
                    tot_cpu += r["u"][0]
                    tot_ram += r["u"][1]
            cfg(self.cpu_note, text="LiveYT memakai %d%%" % round(tot_cpu))
            cfg(self.ram_note, text="LiveYT memakai %d MB" % round(tot_ram))

        ok = issues = 0
        for r in self.rows:
            s = r["s"]
            st = s.status
            if s.done:
                text, color, fg = ("Gagal", RED, "#ffffff") if s.failed else (st, GREY, TXT)
            elif st == "Mengoptimalkan":
                text, color, fg = "Optimasi", AMBER, "#1c1300"
            elif st == "Terjadwal":
                text, color, fg = "Terjadwal", BLUE, "#ffffff"
            elif st == "LIVE":
                text, color, fg = "● LIVE", GREEN, "#06240f"
            elif st == "Terputus":
                text, color, fg = "Terputus", RED, "#ffffff"
            else:
                text, color, fg = "Menyambung", AMBER, "#1c1300"
            cfg(r["badge"], text=text, fg_color=color, text_color=fg)
            cfg(r["sub"], text=self.sub_text(s))

            level, msg = s.get_health()
            bg, tc, icon = HEALTH[level]
            cfg(r["health"], text="  %s  %s" % (icon, msg), fg_color=bg, text_color=tc)
            if not s.done:
                if level == "ok":
                    ok += 1
                elif level in ("warn", "bad"):
                    issues += 1

            t = s.timer_text()
            u = r["u"]
            cfg(r["stat"], text="%s   ·   CPU %d%%  ·  RAM %d MB" % (t, round(u[0]), round(u[1])) if u else t)
            if s.bounded:
                set_bar(r["bar"], s.progress())
            if s.done:
                cfg(r["btn"], text="Hapus dari daftar", state="normal", fg_color=GREY, hover_color="#5b6378")

        n = len(self.active())
        cfg(self.count_lbl, text="%d / %d aktif" % (n, MAX_STREAMS))
        if n == 0:
            cfg(self.hl_val, text="Tidak ada live", text_color=MUTED)
        elif issues:
            cfg(self.hl_val, text="✓ %d lancar   ⚠ %d kendala" % (ok, issues), text_color=AMBER)
        else:
            cfg(self.hl_val, text="✓ %d lancar" % ok, text_color=GREEN)

        clock = "Jam komputer ini: %s" % datetime.now().strftime("%d-%m-%Y %H:%M:%S")
        for p in (self.start_picker, self.stop_picker):
            if p.winfo_ismapped():
                cfg(p.clock, text=clock)
        w = self.list_frame.winfo_width()
        cols = 1 if w < 700 else (2 if w < 1080 else 3)
        if cols != self.cols:
            self.relayout(cols)
            self.place_cards()
        self.root.after(1000, self.refresh)

    def on_close(self):
        if self.active():
            if not messagebox.askyesno("Keluar", "Masih ada live berjalan atau terjadwal. Hentikan semua dan keluar?"):
                return
        self.stop_all()
        time.sleep(0.5)
        self.root.destroy()


if __name__ == "__main__":
    if "--make-icon" in sys.argv:
        print("Ikon dibuat:", make_icon("icon.ico"))
        sys.exit(0)
    if "--pack-ffmpeg" in sys.argv:
        print("FFmpeg dikemas:", pack_ffmpeg())
        sys.exit(0)
    def _fmt(t, e, tb):
        return "".join(traceback.format_exception(t, e, tb))
    sys.excepthook = lambda t, e, tb: log("TAK TERDUGA: " + _fmt(t, e, tb))
    threading.excepthook = lambda a: log("THREAD: " + _fmt(a.exc_type, a.exc_value, a.exc_traceback))
    ctk.set_appearance_mode("dark")
    ctk.set_default_color_theme("blue")
    root = ctk.CTk()
    root.report_callback_exception = lambda t, e, tb: log("UI: " + _fmt(t, e, tb))
    log("LiveYT dibuka (CPU %d inti, RAM %.1f GB, spek rendah: %s)" % (NCPU, TOTAL_RAM / 1073741824.0, WEAK))
    App(root)
    root.mainloop()
