"""HYB Clipper: replay de 15 s da janela do MSI App Player (FFmpeg gfxcapture + NVENC)."""
import collections, traceback, ctypes, json, os, queue, shutil, subprocess, sys, threading, time
import tkinter as tk
from ctypes import wintypes
from pathlib import Path
from types import SimpleNamespace
from tkinter import filedialog

APP = Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve().parent
# dados do usuário fora da pasta do programa: atualizar ou reinstalar não os apaga
DATA = Path(os.environ.get("LOCALAPPDATA") or APP) / "HYB Clipper"
CFG = DATA / "config.json"
SECONDS = 15
NOWIN = 0x08000000  # CREATE_NO_WINDOW
KEYS = {f"F{n}": 0x6F + n for n in range(6, 13)}
local = APP / "ffmpeg.exe"
FFMPEG = str(local) if local.exists() else shutil.which("ffmpeg")

def load():
    cfg = {"pasta": str(Path.home() / "Videos" / "HYB Clipper"), "tecla": "F9",
           "processo": "^HD-Player\\.exe$"}
    try:
        cfg.update(json.loads(CFG.read_text("utf-8-sig")))
    except (OSError, ValueError, TypeError):
        pass
    return cfg

def video_pts(p):
    o = 4 + (1 + p[4] if p[3] & 32 else 0) + 9
    q = p[o:o + 5]
    return (q[0] & 14) << 29 | q[1] << 22 | (q[2] & 254) << 14 | q[3] << 7 | q[4] >> 1

def span(a, b):
    return (b - a) % 2**33 / 90000

class Ring:
    """Últimos 15 s de MPEG-TS em RAM, em blocos que começam num keyframe."""
    def __init__(self, limit=15):
        self.limit, self.out = limit, None
        self.gops = collections.deque()  # (bytes, pts inicial, quadros)
        self.cur, self.rest, self.psi = bytearray(), b"", {}
        self.start, self.end, self.frames, self.last = None, 0, 0, 0
        self.lock = threading.Lock()
        self.pmt = self.vpid = None

    def tables(self, p, pid):
        """PAT diz onde está a PMT; a PMT diz qual PID carrega H.264."""
        o = 4 + (1 + p[4] if p[3] & 32 else 0)
        s = p[o + 1 + p[o]:]
        end = ((s[1] & 15) << 8 | s[2]) - 1
        if pid == 0:
            for i in range(8, end, 4):
                if s[i] << 8 | s[i + 1]:
                    self.pmt = (s[i + 2] & 31) << 8 | s[i + 3]
        elif s[0] == 2:
            i = 12 + ((s[10] & 15) << 8 | s[11])
            while i < end:
                if s[i] == 0x1B:
                    self.vpid = (s[i + 1] & 31) << 8 | s[i + 2]
                i += 5 + ((s[i + 3] & 15) << 8 | s[i + 4])

    def feed(self, data):
        data = self.rest + data
        size = len(data) - len(data) % 188
        self.rest = data[size:]
        with self.lock:
            a = 0
            for n, flag in enumerate(data[1:size:188]):
                if not flag & 64:
                    continue
                i = n * 188
                p = data[i:i + 188]
                pid = (flag & 31) << 8 | p[2]
                if pid == 0 or pid == self.pmt:
                    self.psi[pid] = p
                    self.tables(p, pid)
                if pid != self.vpid:
                    continue
                pts = video_pts(p)
                if p[3] & 32 and p[4] and p[5] & 64:  # keyframe
                    if self.start is not None:
                        self.cur += data[a:i]
                        self.gops.append((bytes(self.cur), self.start, self.frames))
                        if self.out:
                            self.out(self, self.gops[-1], pts)
                        while len(self.gops) > 1 and span(self.gops[1][1], pts) >= self.limit:
                            self.gops.popleft()
                    self.cur, self.start, self.frames, a = bytearray(), pts, 0, i
                self.frames += 1
                self.end, self.last = pts, time.time()
            if self.start is not None:
                self.cur += data[a:size]

    def snapshot(self, limit=None):
        """(pedaços, segundos, quadros). Só copia o bloco em aberto."""
        with self.lock:
            if self.start is None:
                return None
            blocks = [*self.gops, (bytes(self.cur), self.start, self.frames)]
            end, psi = self.end, list(self.psi.values())
        limit = self.limit if limit is None else limit
        while len(blocks) > 1 and span(blocks[1][1], end) >= limit:
            del blocks[0]
        return (psi + [b[0] for b in blocks], span(blocks[0][1], end),
                sum(b[2] for b in blocks))

    def stats(self):
        """(fps dos últimos ~2 s, MB no buffer)."""
        with self.lock:
            g, end, open_frames = list(self.gops), self.end, self.frames
        if not g:
            return 0, 0
        s = span(g[-4:][0][1], end)
        n = sum(x[2] for x in g[-4:]) + open_frames
        return ((n - 1) / s if s else 0), sum(len(x[0]) for x in g) / 1e6

    def seconds(self):
        with self.lock:
            if self.start is None:
                return 0
            first = self.gops[0][1] if self.gops else self.start
            return min(span(first, self.end), self.limit)

def win(dll, name, res, *args):
    f = getattr(ctypes.WinDLL(dll, use_last_error=True), name)
    f.restype, f.argtypes = res, args
    return f

def find_msi(exe="HD-Player.exe"):
    """(hwnd, pid) da maior janela válida e não minimizada do emulador."""
    W, H, D = wintypes, wintypes.HWND, wintypes.DWORD
    CB = ctypes.WINFUNCTYPE(W.BOOL, H, W.LPARAM)
    enum = win("user32", "EnumWindows", W.BOOL, CB, W.LPARAM)
    visible = win("user32", "IsWindowVisible", W.BOOL, H)
    iconic = win("user32", "IsIconic", W.BOOL, H)
    rect = win("user32", "GetClientRect", W.BOOL, H, ctypes.POINTER(W.RECT))
    owner = win("user32", "GetWindowThreadProcessId", D, H, ctypes.POINTER(D))
    opened = win("kernel32", "OpenProcess", W.HANDLE, D, W.BOOL, D)
    image = win("kernel32", "QueryFullProcessImageNameW", W.BOOL, W.HANDLE, D, W.LPWSTR, ctypes.POINTER(D))
    close = win("kernel32", "CloseHandle", W.BOOL, W.HANDLE)
    found = []

    def each(hwnd, _):
        r, pid = W.RECT(), D()
        if (visible(hwnd) and not iconic(hwnd) and rect(hwnd, ctypes.byref(r))
                and r.right >= 200 and r.bottom >= 200):
            owner(hwnd, ctypes.byref(pid))
            h = opened(0x1000, False, pid.value)
            if h:
                buf, n = ctypes.create_unicode_buffer(520), D(520)
                if image(h, 0, buf, ctypes.byref(n)) and buf.value.lower().endswith("\\" + exe.lower()):
                    found.append((r.right * r.bottom, hwnd, pid.value))
                close(h)
        return True

    enum(CB(each), 0)
    return max(found)[1:] if found else None

def align(t0):
    """Põe o 1º quadro na linha de tempo do áudio (t0 = início do áudio, em µs)."""
    return f"setpts='PTS+if(eq(N,0),st(0,(RTCTIME-{t0})/(TB*1000000)-PTS),ld(0))'"

def log(msg):
    try:
        with open(DATA / "hyb.log", "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%F %T')} {msg}\n")
    except OSError:
        pass

def check_ffmpeg():
    """Testa de fato o filtro de captura e o NVENC; devolve o erro ou None."""
    def run(*a):
        return subprocess.run([FFMPEG, "-hide_banner", *a], capture_output=True,
                              text=True, timeout=20, stdin=subprocess.DEVNULL, creationflags=NOWIN)
    if "dup_frames" not in run("-h", "filter=ddagrab").stdout:
        return "Este FFmpeg não tem ddagrab (use 8.1+)"
    if "max_framerate" not in run("-h", "filter=gfxcapture").stdout:
        return "Este FFmpeg não tem gfxcapture (use 8.1+)"
    return None  # o codificador é testado em Recorder.detect

# no máximo 60 fps sem repetir quadros (o Windows 10 não limita a captura sozinho)
CAP60 = "select='if(gte(t,ld(0)),st(0,max(ld(0)+1/60,t))*0+1,0)'"

# se a tela não for 1920x1080, redimensiona (usa um pouco mais de CPU)
SCALE = "hwdownload,format=bgra,scale=1920:1080:flags=bicubic"

def screen_size():
    """Resolução real do monitor principal."""
    W, I = wintypes, ctypes.c_int
    hdc = win("user32", "GetDC", W.HDC, W.HWND)(None)
    caps = win("gdi32", "GetDeviceCaps", I, W.HDC, I)
    size = caps(hdc, 118), caps(hdc, 117)
    win("user32", "ReleaseDC", I, W.HWND, W.HDC)(None, hdc)
    return size

SIZES = {720: 1280, 1080: 1920, 1440: 2560, 2160: 3840}  # altura: largura

NVENC = ["-preset", "p4", "-tune", "hq", "-profile:v", "high", "-spatial_aq", "1", "-rc", "vbr", "-cq", "19",
         "-delay", "0", "-multipass", "disabled", "-forced-idr", "1", "-force_key_frames", "expr:gte(t,n_forced*0.5)", "-g", "600"]
OTHER = ["-bsf:v", "dump_extra=freq=keyframe"]  # cabeçalhos em todo keyframe
AMF = ["-usage", "transcoding", "-quality", "quality", "-rc", "vbr_peak", "-profile:v", "high", *OTHER]
ENCODERS = [  # (codificador, copia o quadro pela CPU?, opções), do mais leve ao mais pesado
    ("h264_nvenc", False, NVENC), ("h264_nvenc", True, NVENC),
    ("h264_amf", False, AMF), ("h264_amf", True, AMF),
    ("h264_qsv", True, ["-preset", "medium", "-profile:v", "high", *OTHER]),
    ("h264_mf", True, OTHER),
    ("libx264", True, ["-preset", "veryfast", "-profile:v", "high", *OTHER])]
VENDOR = {"h264_nvenc": "NVIDIA", "h264_amf": "AMD", "h264_qsv": "Intel", "h264_mf": "Windows", "libx264": "CPU"}

class Recorder:
    pipeline, started = None, 0

    recording, clip, notify = False, None, staticmethod(print)

    def length(self):
        value = self.cfg.get("duracao", 15)
        return value if value in (15, 30, 45, 60) else 15

    def write_gop(self, ring, block, end_pts):
        with self.pcm_lock:
            if not self.recording:
                return
            try:
                if self.clip and self.clip["ring"] is not ring:  # captura reiniciou: nova parte
                    self.finish(self.clip)
                    self.clip = None
                if not self.clip:
                    out = Path(self.cfg["pasta"])
                    out.mkdir(parents=True, exist_ok=True)
                    dest = out / f"HYB_REC_{time.strftime('%Y%m%d_%H%M%S')}_{time.time_ns() % 1000:03d}.mp4"
                    self.clip = {"ring": ring, "dest": dest, "start": block[1],
                                 "ts": open(dest.with_suffix(".rec"), "wb"), "pcm": open(dest.with_suffix(".raw"), "wb")}
                    self.clip["ts"].writelines(list(ring.psi.values()))
                    self.clip["pcm"].write(b"".join(self.pcm))
                self.clip["ts"].write(block[0])
                self.clip.update(end=end_pts, time=time.time())
            except OSError as e:
                self.recording = False
                log(f"gravação parou: {e}")
                self.notify("A gravação parou: veja hyb.log")

    def finish(self, clip, wait=False):
        lag = max((self.pcm_t or clip["time"]) - clip["time"], 0)
        clip["ts"].close()
        clip["pcm"].close()

        def work():
            ts, raw, dest = Path(clip["ts"].name), Path(clip["pcm"].name), clip["dest"]
            seconds = span(clip["start"], clip["end"])
            args = ["-c", "copy"]
            if raw.stat().st_size:
                extra = raw.stat().st_size / 192000 - lag - seconds  # < 0: o áudio começou depois
                start = max(extra, 0)
                args = ["-itsoffset", f"{max(-extra, 0):.3f}", "-f", "s16le", "-ar", "48000", "-ac", "2", "-ss", f"{start:.3f}", "-i", str(raw),
                        "-map", "0:v", "-map", "1:a", "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-t", f"{seconds:.3f}"]
            r = subprocess.run([FFMPEG, "-v", "error", "-f", "mpegts", "-i", str(ts), *args, "-movflags", "+faststart",
                                str(dest)], stdin=subprocess.DEVNULL, creationflags=NOWIN)
            if r.returncode == 0:
                ts.unlink()
                raw.unlink()
                self.notify(f"Gravação salva · {int(seconds // 60)}:{int(seconds % 60):02d}")
            else:
                self.notify("Falha ao salvar a gravação (arquivos mantidos)")
        thread = threading.Thread(target=work)
        thread.start()
        if wait:
            thread.join(120)

    def toggle_record(self, wait=False):
        with self.pcm_lock:
            self.recording = not self.recording
            if not self.recording:
                if self.clip:
                    self.finish(self.clip, wait)
                    self.clip = None
                else:
                    self.notify("Nada foi gravado: sem imagem")

    def quality(self):
        height = self.cfg.get("altura", 1080)
        height = height if height in SIZES else 1080
        fps = self.cfg.get("fps", 60)
        fps = fps if fps in (30, 60, 120) else 60
        return SIZES[height], height, min(fps, 60) if height == 2160 else fps  # H.264 não vai a 4K120

    def bitrate(self):
        """Mbps: cresce com resolução e fps para a qualidade não cair."""
        w, h, fps = self.quality()
        return min(90, round(30 * (w * h * fps / (1920 * 1080 * 60)) ** 0.75))

    def encode(self, codec, options):
        m = self.bitrate()
        gop = [] if codec == "h264_nvenc" else ["-g", str(self.quality()[2] // 2)]
        return ["-c:v", codec, *options, *gop, "-b:v", f"{m}M", "-maxrate", f"{m * 3 // 2}M",
                "-bufsize", f"{m * 2}M", "-bf", "0"]

    def source(self, download):
        w, h, fps = self.quality()
        monitor = int(self.cfg.get("monitor", 0))
        size = f"capture_cursor=0:max_framerate={fps}:width={w}:height={h}:resize_mode=scale_aspect"
        if self.cfg.get("captura", "tela") == "janela":
            src = f"gfxcapture=hwnd={self.hwnd}:{size}"
        elif not monitor and screen_size() == (w, h):  # resolução da tela: caminho mais leve
            src = f"ddagrab=output_idx={monitor}:draw_mouse=0:framerate={fps}:dup_frames=1"
        else:  # outra resolução: a própria placa redimensiona
            src = f"gfxcapture=monitor_idx={monitor}:{size}"
        if download:
            src += ",hwdownload,format=bgra,scale=out_color_matrix=bt709,format=nv12"
        return src + "[v]"

    def detect(self):
        """Grava 5 quadros com cada opção e fica com a primeira que funciona neste PC."""
        for codec, download, options in ENCODERS:
            try:
                r = subprocess.run([FFMPEG, "-hide_banner", "-v", "error", "-filter_complex", self.source(download),
                                    "-map", "[v]", "-frames:v", "1", *self.encode(codec, options), "-f", "null", "-"],
                                   capture_output=True, timeout=15, stdin=subprocess.DEVNULL, creationflags=NOWIN)
            except subprocess.TimeoutExpired:
                continue
            if r.returncode == 0:
                log(f"codificador escolhido: {codec} (cópia pela CPU: {download})")
                return codec, download, options
            log(f"{codec} não funcionou: {r.stderr.decode(errors='replace')[-200:].strip()}")
        return None

    def __init__(self, cfg):
        self.cfg, self.proc, self.audio, self.log = cfg, None, None, None
        self.ring, self.hwnd, self.busy = Ring(), None, threading.Lock()
        self.sound, self.error, self.starting, self.closed = "", "", False, False
        self.t0, self.pid, self.audio_pid = 0, 0, 0
        self.pcm, self.pcm_lock, self.pcm_t = collections.deque(), threading.Lock(), 0
        self.history = []  # buffers de antes dos reinícios

    def read_audio(self, p, pcm):
        """Áudio fica na RAM, fora do FFmpeg: assim ele nunca segura o vídeo."""
        rest, size = b"", 0
        while data := p.stdout.read1(65536):
            data = rest + data
            n = len(data) & ~3
            data, rest = data[:n], data[n:]
            with self.pcm_lock:
                pcm.append(data)
                if self.clip:
                    self.clip["pcm"].write(data)
                self.pcm_t = time.time()
                size += n
                while size - len(pcm[0]) >= 192000 * 90:
                    size -= len(pcm.popleft())

    def segments(self):
        """[(buffer, trecho)] dos últimos 15 s, mesmo que a captura tenha reiniciado."""
        parts, missing = [], self.length()
        for ring in [self.ring, *reversed(self.history)]:
            if missing <= 0.5 or time.time() - ring.last >= self.length() + 15:
                break
            clip = ring.snapshot(missing)
            if clip:
                parts.insert(0, (ring, clip))
                missing -= clip[1]
        return parts

    def available(self):
        rings = [self.ring, *self.history]
        return min(sum(r.seconds() for r in rings if time.time() - r.last < self.length() + 15), self.length())

    def audio_for(self, ring, seconds):
        """PCM do mesmo intervalo de tempo real que o vídeo do buffer."""
        with self.pcm_lock:
            data, newest = b"".join(self.pcm), self.pcm_t
        if not data:
            return b""
        lag = newest - ring.last  # > 0: o áudio é mais novo que o vídeo
        if lag >= 0:
            data = data[:max(len(data) - int(lag * 48000) * 4, 0)]
        else:
            data += bytes(int(min(-lag, seconds) * 48000) * 4)
        want = int(seconds * 48000) * 4
        cut = data[-want:] if want else b""
        return bytes(want - len(cut)) + cut if cut else b""

    def start_audio(self, pid):
        """Só devolve o helper se a ativação foi confirmada; senão o vídeo segue sem som."""
        self.sound = ""
        helper = APP / "hyb_audio.exe"
        if not helper.exists():
            return None
        p = subprocess.Popen([str(helper), str(pid)], stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, creationflags=NOWIN)
        ready = threading.Event()

        def listen():
            states = {b"AUDIO OK": "SEM ATIVIDADE", b"AUDIO ATIVO": "CAPTURANDO",
                      b"AUDIO SILENCIO": "SEM ATIVIDADE"}
            with open(DATA / "audio.log", "wb") as log:
                for line in p.stderr:
                    log.write(line)
                    log.flush()
                    if line.strip() == b"AUDIO OK":
                        self.t0 = time.time_ns() // 1000
                    self.sound = states.get(line.strip(), "")
                    ready.set()
            self.sound = ""
            ready.set()

        threading.Thread(target=listen, daemon=True).start()
        if ready.wait(7) and self.sound:
            return p
        p.kill()
        return None

    def start(self):
        try:
            target = find_msi()
            if not target or self.closed:
                return
            self.hwnd, pid = target
            self.pid = pid
            # o áudio só é reiniciado se o emulador mudou ou o motor caiu
            if not (self.audio and self.audio.poll() is None and self.audio_pid == pid):
                if self.audio:
                    self.audio.kill()
                self.audio, self.audio_pid = self.start_audio(pid), pid
                self.pcm = collections.deque()
                if self.audio:
                    threading.Thread(target=self.read_audio, args=(self.audio, self.pcm), daemon=True).start()
            self.pipeline = self.pipeline or self.detect()
            if not self.pipeline:
                self.error = "Não consegui gravar neste PC: veja hyb.log"
                time.sleep(20)  # nada funcionou: espera antes de testar de novo
                return
            codec, download, options = self.pipeline
            self.started = time.time()
            self.log = open(DATA / "ffmpeg.log", "a")
            cmd = [FFMPEG, "-hide_banner", "-loglevel", "warning", "-nostats",
                   "-filter_complex", self.source(download), "-map", "[v]", *self.encode(codec, options),
                   "-fps_mode", "cfr", "-r", str(self.quality()[2]), "-muxdelay", "0", "-flush_packets", "1", "-f", "mpegts", "pipe:1"]
            self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=self.log, creationflags=NOWIN)
            threading.Thread(target=self.read, args=(self.proc,), daemon=True).start()
            self.error = ""
        except (OSError, ValueError) as e:
            self.error = f"Falha ao iniciar: {e}"
        finally:
            self.starting = False
            if self.closed:
                self.stop()

    def read(self, proc):
        ring = None
        while data := proc.stdout.read1(65536):
            if ring is None:  # o buffer antigo só é trocado quando há imagem nova
                if self.ring.start is not None:
                    recent = [r for r in self.history if time.time() - r.last < 75]
                    self.history = [*recent, self.ring]
                ring = self.ring = Ring(self.length())
                ring.out = self.write_gop
            ring.feed(data)

    def alive(self):
        return self.proc is not None and self.proc.poll() is None

    def lost(self):
        return self.alive() and not win("user32", "IsWindow", wintypes.BOOL, wintypes.HWND)(self.hwnd)

    def save(self):
        if not self.busy.acquire(blocking=False):
            return "Já estou salvando"
        p = part = None
        temps = []
        try:
            parts = self.segments()
            if not parts:
                return "Replay ainda não disponível"
            seconds = sum(c[1] for _, c in parts)
            frames = sum(c[2] for _, c in parts)
            out = Path(self.cfg["pasta"])
            out.mkdir(parents=True, exist_ok=True)
            dest = out / f"HYB_{time.strftime('%Y%m%d_%H%M%S')}_{time.time_ns() % 1000000:06d}.mp4"
            part = dest.with_suffix(".part")
            listing = dest.with_suffix(".lst")
            temps.append(listing)
            for i, (_, c) in enumerate(parts):
                temps.append(dest.with_suffix(f".{i}.ts"))
                with open(temps[-1], "wb") as f:
                    f.writelines(c[0])
            listing.write_text("".join(f"file '{t.name}'\n" for t in temps[1:]), "utf-8")
            args = ["-c", "copy"]
            sounds = [self.audio_for(ring, c[1]) for ring, c in parts]
            if all(sounds):
                raw = dest.with_suffix(".pcm")
                temps.append(raw)
                raw.write_bytes(b"".join(sounds))
                args = ["-itsoffset", str(self.cfg.get("ajuste_audio_ms", 0) / 1000),
                        "-f", "s16le", "-ar", "48000", "-ac", "2", "-i", str(raw),
                        "-map", "0:v", "-map", "1:a", "-c:v", "copy", "-c:a", "aac", "-b:a", "192k"]
            p = subprocess.Popen([FFMPEG, "-v", "error", "-f", "concat", "-safe", "0", "-i", str(listing), *args,
                                  "-movflags", "+faststart", "-f", "mp4", str(part)], creationflags=NOWIN)
            if p.wait(60):
                return "Falha ao salvar"
            part.replace(dest)
            fps = (frames - 1) / seconds if seconds else 0
            return f"Salvo: {dest.name} · {seconds:.1f} s · {fps:.1f} fps no arquivo"
        except (OSError, subprocess.TimeoutExpired) as e:
            return f"Falha ao salvar: {e}"
        finally:
            if p and p.poll() is None:
                p.kill()
            for leftover in (part, *temps):
                if leftover:
                    leftover.unlink(missing_ok=True)
            self.busy.release()

    def stop(self, keep_audio=False):
        if self.alive():
            try:
                self.proc.stdin.write(b"q")
                self.proc.stdin.close()
                self.proc.wait(3)
            except (OSError, subprocess.TimeoutExpired):
                pass
            if self.alive():
                self.proc.kill()
        if self.audio and not keep_audio:
            self.audio.kill()
            self.audio = None
        self.proc = None
        if self.log:
            self.log.close()

def key_name(vk):
    names = {8: "Backspace", 9: "Tab", 13: "Enter", 16: "Shift", 17: "Ctrl", 18: "Alt", 19: "Pause",
             20: "Caps", 32: "Espaço", 33: "PgUp", 34: "PgDn", 35: "End", 36: "Home", 37: "←", 38: "↑",
             39: "→", 40: "↓", 44: "PrtSc", 45: "Insert", 46: "Delete", 91: "Win", 106: "Num *",
             107: "Num +", 109: "Num -", 110: "Num ,", 111: "Num /", 145: "ScrLk"}
    if 48 <= vk <= 57 or 65 <= vk <= 90:
        return chr(vk)
    if 96 <= vk <= 105:
        return f"Num {vk - 96}"
    if 112 <= vk <= 135:
        return f"F{vk - 111}"
    if vk in names:
        return names[vk]
    ch = win("user32", "MapVirtualKeyW", wintypes.UINT, wintypes.UINT, wintypes.UINT)(vk, 2) & 0xFFFF
    return chr(ch).upper() if ch > 32 else f"Tecla {vk}"

class Hotkey:
    """Lê a tecla direto: funciona com o jogo em foco e não bloqueia o MSI."""
    def __init__(self, vk, events):
        self.vk, self.running, self.learning = vk, True, None
        threading.Thread(target=self.run, args=(events,), daemon=True).start()

    def learn(self):
        self.learning = "novo"

    def run(self, events):
        key = win("user32", "GetAsyncKeyState", ctypes.c_short, ctypes.c_int)
        was = False
        while self.running:
            if self.learning is not None:
                now = {k for k in range(8, 255) if key(k) & 0x8000}  # 1 a 6 são o mouse
                if self.learning == "novo":
                    self.learning = now  # ignora o que já estava apertado
                elif now - self.learning:
                    new = min(now - self.learning)
                    if new != 0x1B:  # Esc cancela
                        self.vk = new
                    self.learning, was = None, True
                    events.put(("tecla", self.vk))
                else:
                    self.learning = now
            else:
                down = bool(key(self.vk) & 0x8000)
                if down and not was:
                    log("tecla de salvar recebida")
                    events.put("save")
                was = down
            time.sleep(0.03)

    def stop(self):
        self.running = False

def beep():  # confirma o salvamento sem sair do jogo
    try:
        import winsound
        winsound.MessageBeep()
    except (ImportError, RuntimeError):
        pass

def ffmpeg_tail():
    try:
        return " | ".join((DATA / "ffmpeg.log").read_text(errors="replace").splitlines()[-4:])
    except OSError:
        return ""

def kill_children_on_exit():
    """Job Object: FFmpeg e helper morrem junto com o app, mesmo se ele travar."""
    W = wintypes
    job = win("kernel32", "CreateJobObjectW", W.HANDLE, ctypes.c_void_p, W.LPCWSTR)(None, None)
    info = (ctypes.c_byte * 144)()
    ctypes.c_uint32.from_buffer(info, 16).value = 0x2000  # KILL_ON_JOB_CLOSE
    win("kernel32", "SetInformationJobObject", W.BOOL, W.HANDLE, ctypes.c_int, ctypes.c_void_p,
        W.DWORD)(job, 9, info, 144)
    me = win("kernel32", "GetCurrentProcess", W.HANDLE)()
    win("kernel32", "AssignProcessToJobObject", W.BOOL, W.HANDLE, W.HANDLE)(job, me)

# imagens da interface (PNG em base64)
IMG = {
    "note": "iVBORw0KGgoAAAANSUhEUgAAABQAAAAUCAYAAACNiR0NAAABhklEQVR42q2UvWoVURSFvz33xqCkUCHB1kbRIhJ/Gm1C3iAI6QI+gp21ryOCbyAhxAcwgoWVhZ2CP4UkmJkvhfvAyc1xbi644XCYOWuvs/eatSdYMNQAAugAI6Kvz+OCyWUNETGM5USDpMvbm8nqJeAmsAH0wGuAiPAiFZbkdeAx8AS4A6wk5Bi4ERE/1IgIp3VlETGoD4GnwBZwN5N74DPwHngD7APbwPM8a1bT5X7g33ilvlA31WsN/MvErVR6M21wLwPvImKn8YE6YAn484/c9ktgWZ0Ak2xpSNH71KpXXYSQkjTPJrPR8Z+jJowi7JwYxXXVFy46OeLLGtcmTJEHYJL2mLZIG7gYm4gH6gf1q3qivp3xZtkfqYfqt8R+V6/WPkS9on5Mkw659gqRGrkuq588Gz/V6zVhMepaFnuUrfyufx6p2RKwWuHIUfyVY2vd8q56nLd+Ue9nVaXVSe7P1KMKd6+WpB4p1Nvqlrp6RpPzuFtjOM7d0HheBBczhzHPZ/Nwpxs/ahS4neBRAAAAAElFTkSuQmCC",
    "bg": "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2WxGxPELWQuFQv/vfKH3GRHR7Xb7F5x2u91ot9vxkz/5k3HPPffE3r1747bbbot169ZFp9OJzOx/PBHfv6j24x//uCskAAA4f/281o8CC4VCbtu2LY8dO/ac2zueaotKZuaxY8dy9+7d+drXvvaMz7af6sx7oVDI66+/Pj//+c+ven8nv3Lqib++chHsybecNMZZHWfcjXHG3Tjj7oz7yzhr/w9f2Wpyyy23ZGZmq9U6ZTSf6sWRms1m3nPPPXn11VefcUivvN1NN92U//mf//mcC05P975X9t83Go38wR/8QeFujHA3Rrgb4S7cL46tMiu63W6USqX4m7/5m7jzzjtjZGQkIqK/TeVEhUKhf+/15eXlqFQq8ba3vS3q9XpkZn/LzPNZ2YLzyle+Mn70R3802u12//7xK/eIX/WUxLP3bi+VStFut+PGG2+M//3f/+3/PQAA8HIrRcQHB+EDWdlH/u///u9x7Nix+Jmf+Zn+3vVutxu9Xq8/Ky+uVC6X49ChQ/HWt741vvjFL55xSK/8+S9+8YvR6XTiTW96U/8FlE5+XyuhXyqV4vHHH4+3ve1t8YUvfKG/Nx448YF1McbH18UzzzRe8HoTuNCNj6+LZnM5Op22g8Ear82FqNfHY3HxGWvzOVSvj0er1ey/IOh5a+YYsKdzIiJf97rX5ac//ek8duzYKbetLCws5N133527du066zu7rPyZ6667Lr/85S/n6ezbty8//OEP5/T0tLvIGGOrjDG2yhhbZcyabJUpPPuDgXtkuPKIcMeOHXH11VfHpZdeGhs2bIiFhYX45je/Gffff398+9vfPv60wUs4+33in73iiiviqquuip07d8bIyEgcOHAgHnroodizZ0/Mz897aAkvoFgsxebN2+Kpp74bvZ5npLi4bd68Lebnj8bS0oKDwRqvzcWYnd0chw49ZYvvOTQ7uzkajflYXl46b++zPIgHolarxdLS8YOwb9++2Ldv32mjOzNf0paVlf31vV4v9u7dG3v37n2BhXhzPPXUU6seXAAAwMv+IGzQHhFGROzatSvuueee+LEf+7HVjzLK5ajValGtVvsXqJ6LeO71elEoFGJkZKT/9698LBHH7xN/ww03xJe//OXYsWNHRMQZXQQLAADnykCdce/1elEqleK///u/Y3p6Or761a/Gl770pfjMZz4TX/jCF+Jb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3AEAAOEOAADCHQAAEO4AAIBwBwAA4Q4AAAh3AABAuAMAgHAHAACEOwAACHcAAEC4AwAAwh0AAIQ7AAAg3AEAAOEOAADCHQAAEO4AAIBwBwAA4Q4AAAh3AAAQ7gAAgHAHAACEOwAACHcAAEC4AwAAwh0AAIQ7AAAg3AEAQLgDAADCHQAAEO4AACDcAQAA4Q4AAAh3AAAQ7gAAgHAHAACEOwAACHcAAEC4AwCAcAcAAIQ7AAAg3AEAQLgDAADCHQAAEO4AACDcAQAA4Q4AAMIdAAAQ7gAAgHAHAADhDgAACHcAAEC4AwCAcAcAAIQ7AAAg3AEAQLgDAADCHQAAhDsAACDcAQAA4Q4AAMIdAAAQ7gAAgHAHAADhDgAACHcAABDuAACAcAcAAIQ7AAAIdwAAQLgDAADCHQAAhDsAACDcAQAA4Q4AAMIdAAAQ7gAAINwBAADhDgAACHcAABDuAACAcAcAAIQ7AAAIdwAAQLgDAIBwBwAAhDsAACDcAQBAuAMAAMIdAAAQ7gAAINwBAADhDgAACHcAABDuAACAcAcAAOEOAAAIdwAAQLgDAIBwBwAAhDsAACDcAQBAuAMAAMIdAACEOwAAINwBAADhDgAAwh0AABDuAACAcAcAAOEOAAAIdwAAQLgDAIBwBwAAhDsAAAh3AABAuAMAAMIdAACEOwAAINwBAADhDgAAwh0AABDuAAAg3AEAAOEOAAAIdwAAEO4AAIBwBwAAhDsAAAh3AABAuAMAAMIdAACEOwAAINwBAEC4AwAAwh0AABDuAAAg3AEAAOEOAAAIdwAAEO4AAIBwBwAA4Q4AAAh3AABAuAMAgHAHAACEOwAAINwBAEC4AwAAwh0AABDuAAAg3AEAAOEOAADCHQAAEO4AAIBwBwAA4Q4AAAh3AABAuAMAgHAHAACEOwAACHcAAEC4AwAAwh0AAIQ7AAAg3AEAAOEOAADCHQAAEO4AAIBwBwAA4Q4AAAh3AAAQ7gAAgHAHAACEOwAACHcAAEC4AwAAwh0AAIQ7AAAg3AEAQLgDAADCHQAAEO4AACDcAQAA4Q4AAAh3AAAQ7gAAgHAHAACEOwAACHcAAEC4AwCAcAcAAIQ7AAAg3AEAQLgDAADCHQAAEO4AACDcAQAA4Q4AAMIdAAAQ7gAAgHAHAADhDgAACHcAAEC4AwCAcAcAAIQ7AAAg3AEAQLgDAADCHQAAhDsAACDcAQAA4Q4AAMIdAAAQ7gAAgHAHAADhDgAACHcAABDuDgEAAAh3AABAuAMAgHAHAACEOwAAINwBAEC4AwAAwh0AABDuAAAg3AEAAOEOAADCHQAAEO4AAIBwBwAA4Q4AAAh3AABAuAMAgHAHAACEOwAAINwBAEC4AwAAwh0AAIQ7AAAg3AEAAOEOAADCHQAAEO4AAIBwBwAA4Q4AAAh3AAAQ7gAAgHAHAACEOwAACHcAAEC4AwAAwh0AAIQ7AAAg3AEAAOEOAADCHQAAEO4AACDcAQAA4Q4AAAh3AAAQ7i9dwZEHWFPWYQDh/jx6vV70er0YGRlx5AHOduEuFqNYLEar1bIOAwzZOjwk4X787E6n045Kpbrq1wA4c+XySGRm9Hpd6zDAUK3DQxPuGRERy8tLUauNrvo1AM7c6OjYCWd5Xkx4W4cB1nYdHppwj/43jGKx5GlagLNQKBSiVhuLhYXGWYe3dRhgbdfhoQn3zIylpYWYmFh/3h+lAAy7sbHx6Ha70W6f/b5K6zDA2q7DQxPuERGNxnyMjFSefarW07QAZ7RgF0sxMTEZR48+bR0GGPJ1eGjCPTPjyJHDsWHDTBSLJZ8FAGdgenpjLCw0otNpW4cBhnwdHppwj4hotZpx7NjRmJnZFMXiyofh6VqAU5mamo1Opx2Nxrx1GOACWYdfrEKs8XOk9fpETExMxtzc4Wi1ln1WAJygWCzF9PTG6HTaceTIYeswwAW4Dg9NuEdE1GqjsX79dCwtLUajMX/e74kJMGgKhULU6+MxPj4ZCwuNl/0Mj3UYYG3X4aEJ9+OPZooxOTkV1WotWq3lWFxciHa7Fd2ubx7AxaFYLEa5XInR0dGo1Uaj1+vF0aNz5+3OBdZhwDq8tuvw0IT7ilKpHPX6eFQqtSiVitHrZbjjAXCxfMPo9TLa7VYsLj4TrVbTOgxwEa7DQxPup3rUc/yiKd80gAvV8aV4EM9uW4cB67BwBwAAXoSiQwAAAMIdAAAQ7gAAINwBAADhDgAACHcAABDuAACAcAcAAIQ7AAAMm3KlUnUUAABg0MN9bKzuKAAAwIArREQ6DAAAMNjscQcAAOEOAAAIdwAAEO4AAIBwBwAAhDsAAAh3AABAuAMAAMIdAACEOwAAINwBAEC4AwAAwh0AABDuAAAg3AEAAOEOAAAIdwAAEO4AAIBwBwAAhDsAAAh3AABAuAMAgHAHAACEOwAAINwBAEC4AwAAwh0AABDuAAAg3AEAAOEOAADCHQAAEO4AAIBwBwAA4Q4AAAh3AABAuAMAgHAHAACEOwAAINwBAEC4AwAAwh0AAIQ7AAAg3AEAAOEOAADCHQAAEO4AAIBwBwAA4Q4AAAh3AAAQ7gAAgHAHAACEOwAACHcAAEC4AwAAwh0AAIQ7AAAg3AEAAOEOAADCHQAAEO4AACDcAQAA4Q4AAAh3AAAQ7gAAgHAHAACEOwAADKP/B4+owQb7CtQUAAAAAElFTkSuQmCC",
    "check0": "iVBORw0KGgoAAAANSUhEUgAAABgAAAAYCAYAAADgdz34AAACCElEQVR42u2Vz2pTQRTGv3Nmcu9V0hIagtKFUBcNpbGkFN2LoFBEV4IP4BOIG1/DjYpYoQs3voIrSwsiUkmvdOET1FRC2ube27kz57iwrd0oaU3BRT8YmNX3m/k4fwi/xACk1WpdYk4eq+o978umKgjDqaxUonUietPpfHoNoDz0pMPL7OzCbSJ5lef5lcFgD845ADqUOxEhjhNUq2OIovhDCPJoc/PLNwBMADAzM3+LGe+3t7eQZYNAxExEw74eAKAqogqt1SbM+HitS1S5lqYfv3O73W4wy3K3u6VZlgVjrOED/5McZsPGGNPr/Sh3d/sNonIJgLL39klR7E/meSbGGIN/lLW20u/3xDm3ODd3/Q6rhgeDwZ6eNJK/SUS0KHIA8tCGEKac28coAUREzjmEIHM8dKmcDhQYAJ0VQBXEOGOdA84B/z+AGIAf4ZQ43sUKaMnW2q9xnKiqyug6WDWOE2I2q8xML6rVMVJVHZW5tZbiOC5VwzJ7ny9FUbRWq00Y73158MHThAJVVRHx9XqDjYmepel6hwBgevrGVBT5tZ2d/uV+v6ciIidfmarWWlOvN5AkF1fS9OpN4B2Oln6z2ZyMoupL59zdosjh3P6wxmBmxHGCJLmQWWufb2zgKfDZH8+CAQgAtFoLi8x8XyTMH47cP1fK0S4pme2KSPk2Tdc7+J2z/gR2y+ttAUfiYAAAAABJRU5ErkJggg==",
    "check1": "iVBORw0KGgoAAAANSUhEUgAAABgAAAAYCAYAAADgdz34AAADxElEQVR42p2Vz0tcVxTHv+fc++ZnzOhoHFEoZNVNLdpAFDGhTU0TQmkDjagZd/UvKN10JS5K9jbSlmIqWZSEzLboInRR7bSmlUJIVoUolcRSZ5xx3pv3Mr537+1Cx+hkYpweeIvHe3y+58f3nksAMDk5yVNTU7qv70IqEgl9prX6yPf9NwFDAOF1QUS+ZYX+JOLvHWd+dmUFPgAGoKkKHxi4+AGz+c51nTdKpW3s7FRgDI4RBsyMcDiKRKIF4XD0Z9/XE8vL9/8CwAQAg4ND7wN0f2NjHY5jK2ZmIiI0EMZobYwxra0pkUwmN3d2dPfy8k//8uDg5VPG6NsbG+umXLaVZVmiym/kYZYshBS53D9+sVg4ZVniFgDDQujPPc/rLJdtLaUlzPH6UrdVACClZeXzm9r3K1fOnbt0iYNADZdKRUNE9H/gu9nzoXetlXFdF0RmlJVSpyuVChEd+KsBuDEGtu3sixhjQET0/LkHpdTbvF9bg8HMCIIAzIyhoQuwbRu1viAixTiO0evAtdbwPA83bnyJe/fuYGLiU9i2DSHEwbkQHwWp59Qq3HEczMxMI50eQ7FYxOrqKqSUqJ1jXQEhBFzXhe/7hwZ4EH7z5jTS6esoFAoYGbmO+fkFxONxaK2PFhBCoFAo4MyZd9DV1QXHcSCE2HPHC/j4+C58dDSNbPY3tLe3Qyn1csW15ZfLZfT392Fh4UfMzc2ipaUFnueBmV8Jb2trhe/79Vt9+LgbSCmRy+Xx6NFjdHe/hUzmLk6ePIlcLoeZma8aggOArBUIhUJYW1vD1aufIJO5i97eHszNzeLJk1Wk02MNwQGA+vvfNU+f/g2lgn3XVIecSCSQydxBT08PAOzBx5HN/nokXGulT5xIcCrV8UddFymlEIvFsL29jeHhMTx48DuePdvA2Ng4stnssTKvFiABCohIvkqkVCrh2rURRCIR5PN5JJPJY8GZ2QDw2bLE40gkaoypMfCeSDgchlIKtm0jHo/XtWKd/WSi0RgJIX9hZvFNc3MLGWNMva2htQYzQ0r50iGq339tpAxRNBr1laLbvLm5fsuyQtm2tnYRBDt+NYtad71ulVcz11oFHR2dLIQ1vbS08JAA4OzZi6fDYWQLha2Ora1No7XSREyNLFpjjJEyJFKpTsRiscXFxeb3hod3e8IAdG/vQGdTU9O3lYr3oeu6qFS8hi79aDSGWCzuChH62nVzX6ysrAR4saonGZjSAHD+/OUrQtDHvh/07l4e5oh1TnspkC+EXFTK/LC0tPCw+hGA+Q8BLf+UlDDeegAAAABJRU5ErkJggg==",
    "field0": "iVBORw0KGgoAAAANSUhEUgAAAIIAAAAgCAYAAADe16AYAAACRklEQVR42u2bwWoTURSG/3PmzkxG2yYaaqXQ0qRBLaLgI4igUEVXgg/gE4gbX8ONilihiz6FK4vdCkVRasgsFVtqQ9tJJnfmHBch6AO4cXK+1V3f+e7/n4F7CWMYgLRarQXm5Imq3i9Lf1kVBKMyEME7F34kCt52u5/eAPCTb0+TxcrKlduAvh4MTpez7Bjej6CqgLlQERREjDiOMTNTRxzX3gOjx71e7xsAJgBot9duqcq7/f3vyLKTkoiZiMyAKuqgKqqqjUYzqNfP7wP5tTRNf7pOpzNfFOXmwcEPzbJTCYIwANR2rLL1QAwAR0cHnojm5+bObQC4y6rR0+EwWxxL4EyCKSEIXNjvH0pRjNZXV6/eYRF5eHJyrOMqMAmmKBsgIjoYZADkkSvLouX9CDYTTOPwSJTnQ4jIdYbFgGUDUcn2f2ioYjxBGoaJYJgIholgmAiGiWCYCIaJYJgIholgmAiGiWCYCIaJYJgIholg/DuIARR2S22Kk4BZicizc+5zFMWqqmLbMlUhAFXVOK4RM39gZno5O1snHT9rMqYEVVHnQqrVEl+WfpOjiDaiqLbTaDSDsiz8xBaj2kkgIkWzeYGdC5+n6d4uAcDy8qWWc7zT7/+62O8fqoiIXW+vahKoOueCZnMBSXJmu9f7enNy9BmALC0tLUbRzKs8z+8NhxlGoyGsLCqlAJgZcZwgSc5mYehedLtfngEo/u4ABiAA0G6vrTPzA5Hyxtgg64n/vgxo8naFfBC47aLIt9J0bxd/5gD9DUq47eQcLa8rAAAAAElFTkSuQmCC",
    "field1": "iVBORw0KGgoAAAANSUhEUgAAAIIAAAAgCAYAAADe16AYAAACV0lEQVR42u2bwWoTURSG/3PvHWam0ESioaULoStXSkNJA1IFERSq6CrgA/gE4sZVyCu4URErdOFTdGVq6VCCpeDKB9Aaa2hIJ5m5c+9xEakv4MbJ+R7h8vGfcy7nEAAAHQV0favVWgKiZ8z+kbX2GgCCUCLIBkHwWSl6f3Awfgf0LQAFwFOn01Hdbtevr9+8R6TeTibp1fPzEfI8BzPL25VJA1KIohCLi1WEYfgxz+3To6PkKwBFANBsbt4FsHty8g1pOnZEShGRpEEJYWbPzFyrXdbVam2gVH49SZIfZm1ts+497wwG3zlNz73WgQYkCcqbCqQA4PT0pyVS9Uqlug3ggQpD/Xw6nazMJDAiwZxgjAmGw1Nvrd1qNm/dV84V7fF4xLNSIBLMUTbAe8+TSQoiemKcc6t5nkF6grnrFkBElGVTeO9uKEgMSDYQOSV/BQIzZh2kIIgIgoggiAiCiCCICIKIIIgIgoggiAiCiCCICIKIIIgIgoggiAjCv4MUgEK21ObYAFIMwCqtgy9hGDEze3mWuVIAzMxxHJMx+pMyRr2uVC4Ry1nTXMHs2RhDYRhbZrejRqPBtjHBfq12RRdFYWdxIaWivKVglgTe+6JeX1Za65dJsndMALCxsbEKhPtnZ8Pl4fAXe++9rLeXNQmYjTG6Xl9CFC30Dg97d9rtNujP5OAbjcZKECy+yfPs4XSaIssyOYIt24ioFKIoRhwvpFrrV86lL/r9fjHrGP6OkR4AWq3bW0T6sXO2ATCYJRn+/3JwcbtitdY9ZvchSfaOL7pGgH8Djmjy4brUUmoAAAAASUVORK5CYII=",
    "btn0": "iVBORw0KGgoAAAANSUhEUgAAATQAAAAkCAYAAAAHIMawAAACiElEQVR42u3dy2pTURSH8f/aZ+dyvJW0BEVQKIhatPXyBiIoqOhI8AF8AnHiazhRERUc+BSOFDstlUpLBZ0pVq1F0sScy14OYsBHSMr3mySTM9mDj7VOAts0EiSl+fmzh/O8ec+9vllV5Sl3mQBgspSNRnMly+zF2trKM0nluGE2/nL69Lkr7ulpv797vNf7rbIs5O4STQMwMVxmQe12WwcPzqjVyt8URXH306f1j5KCSdLCwuLllPT627cv6vd7tVkIZkbJAExm1jwld3mnM5d1OnPfh8O0+Pnz2lY8ceJ8t66rl1tbX73f301Z1sgk58QATCyzLEjS9vaPMoTQnZnpPJd0PTSbuj8Y9I+OYhaJGYCpEWNs/Pr1MxVFce3MmYtXQ0r17V7vt49WTGIGYKpmNaWUfDDYVUrpTqyqer4oCvHODMD0cZmZDYd/lFJaCmIsA7AXZjVTHcT/MgDskaYFzgDAXkHQABA0ACBoAEDQAICgASBoAEDQAICgAQBBAwCCBoCgAQBBAwCCBgAEDQBBAwCCBgAEDQAIGgAQNAB7iwVJFTfYAZjqkllwMytDjPFDq9V2d08cC4ApS5nc3fM8txDCu2CWPT50aMbcnfs5AUwV9+QxNqzdzsuy1MtgNnzeaLSWZ2fnsqqqytH4xgoKYJJXzNFkllKqut3DIcbmw83NlfcmSSdPLs2HYMs7Oz+P7Oxse0opGVUDMLGTmXuMMet2jyjP97/d2Fi9NFpAR790pmPHTh09cCB/UhR/bgwGuxoOh2ILBTB501lQnufK8339GBuP1tdXH0iqxkHTOGqStLBw/loI4VZdVxfGz3OEACZhMPv3WWZZfFuW/mpzc+X9f53yv0LY7e8iOOTgAAAAAElFTkSuQmCC",
    "btn1": "iVBORw0KGgoAAAANSUhEUgAAATQAAAAkCAYAAAAHIMawAAACqElEQVR42u3dv2ocZxSG8fd838xq1kHyIixZuAi4SpVAGgmWlcF/Yhk72JUgF5ArCGlSCd1CmiSEyOAi1+DCpLBkgYrFIHDl0hDwWouMtNnd2dn5TgrFuYZd8fza6U7xcM4wMCZJOzs7YXd3N21s3LleFI0fUqofV1X1hSQTAMwQM6vyvPHaTE8Hg5M/ut1uJSlISvYpZu327fshxN9Ho+Hn5+dnqqqJ3J3pAZixoAUtLBRaWrqqRqN4WVXp+6OjF28lBZOkTufeXcle9Hp/azAY1CGEYGZsZwBmUkopSe7Lyyux1Wp9mEzSl0dHf/WyTqez4p6e9XrvfTgcpCzLo8RmBmB2xRiDJPX7vcrMVpaWWnuSHgWzKz+Ox+Mbw+E/KUZiBmB+ZFmen57203Q6ebi5ubUV6rreHgzO/OLEJGYA5okppeSj0Uju/l1Iqb5ZlqWZWWA4AOaLy8ysLMdKqf4qiLUMwGXY1czqIL41A3A5tjXOTACXB0EDQNAAgKABAEEDAIIGgKABAEEDAIIGAAQNAAgaAIIGAAQNAAgaABA0AAQNAAgaABA0ACBoAEDQAFwi7rIg2dSM/6QAmF9mwSVVIcvim6JoursnxgJgzlImd/eiaFqM2atgFn9dXLxq7u780Q7AfJ2ZybMst6IoKnd7Fvr9d3t5nh8uL1+L0+mkuljfCBuAWT4xLzazlOrp6ur1EGP288HB82OTpPX1b242Gjo8O/u4dnra95RSMqoGYDb3Mrm7Z1keV1fXVBTN/f391u3t7YsbM0hK7Xb7RpZ99ltZTr4dj0cqyzFzAzBjJ6YrhKCiaKrZvDKMMf9lODz5qdvtTqX/X5rtBGk3SdKtWw8emtmTuq6+dpckZ1MDMAuHpv93N1Yx5vt17X8eHDw//vRQkv8Lwo768wbvDbcAAAAASUVORK5CYII=",
    "replay0": "iVBORw0KGgoAAAANSUhEUgAAACIAAAAiCAYAAAA6RwvCAAAENUlEQVR42u1WTWhcVRQ+576feTP5IymOTXRRKaUyIglRkEohFYqBUJQuJqArrTAxncyk4iSNxfbm+ZeoNYyZpJGBriSiPuPGTVeF6iJGKIrIRCmRdtMEpUmJMe/Nm3fvcTHvYdBKZpLWRcgHj7e45x6+e853fgB2sYsdCPS/nf/KSmyIc64WCgWyLEsAAHLOEQBYYOSfSQCge0EEiQh6evJqKLTwDSLeWFz89flYLEamaco7XYjHP1csq7tqQuom5wQAuLLSKJuboYFIPu5HBE6dGnyEiHVKKcOMMSDCbxsb9Sum2e0BAHDO2X+R3VJqAofp9OBlIrgPAM+oqjKqKEpMSgFE5Ydrmg7ForNMRNO3btmvT0/nVqshwzYzKBQKPlla03XtAGMwQwS/27bT4zjyAJHdsr7uPLi+bndJCZc0TUtFo3U/9va++phpmpJzzu6KRgAAUqmUjhier62tfci2HRCidFVR1IgQ4rfx8feObLzQ13e61TD0i57n7jMMPDgyMrI8PDyMm0VG2YwpEeHc3Bw4TmmPEMKWUvwMAIAIGhEstLYevXTs2BGKRpN4+PBRdWpq6Ob+/Y/ORCJGX7EoHujqevqraDTKCoUC3ZO6T6cHX0wmB57ZWC3lP9fLURw4l8mcpZMnM22B1rZTNRvKMq7EYjFaXl7WlpaWPERora+v60+lBj9SFPeNbLZ7sZzKgij/1S8Q0VQUfA4AfvD1KLcs1gCWZQnTNGVTU5OwLEsQ0boQHum69jKA8X1//+kTAECWZQnOOY6PvzNfLNoLiNDpu5Dbqhq/i6r/Di0yAEDXdR0p6f5wOHIxnR6YTSYHWsoaQgLAa0RInHPVFytuJzVkmqZ3ZyFLCQCaYYTAceyClDRVKtXcDkpeStqDiGCapkdEWCZXPREEAOrtHWqMRFiGiD4eGxv5JYgiIghdN1ix6Dqu644J8edbExO51eBuJpPZK4TaKoSY8VPLAEBUnRp/qIGq0r6amroznueN+i2f+WVd6zjOdwDyiWx2dDCXy63G43ElkUhoAECuyzrD4YgOQJ+UiWyjof3d3gcmGFOSxaIdm5r6cD6RSGiGUXeQyL2Wy+WKnHPVFyML0tjfPzRLJPc6Drbl8++ubphdW5++yeRwja67VxWF3XYc9/jk5Ps3A4NEIqE1NzeLoHN2dHSo7e2H3mRMHXIc58nJyfOzlcyciodeMpk5ZBihL6WkJiG8s54nPrtw4YMbgV0qlaoHiDzFGJyLRCLta2t/vJLLnc9WOvgqWv0CZydOJFsaGurfVlXthVKpBETyJynpOiI2IVJbKBSOuG7xuuc5L01MZC/H43ElWBvuCpF/7hd9fa89rCj0LJE8DgB1AEgA8DUifGrbK7P5fL5UDYmqQURYyViPx+NKtb63tJX7ZBgAyKBjcs6V7e6t/8cCvotd7Bz8Be7SJOsl5mDCAAAAAElFTkSuQmCC",
    "replay1": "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",
    "rec0": "iVBORw0KGgoAAAANSUhEUgAAACIAAAAiCAYAAAA6RwvCAAAEzElEQVR42u1WXWwUVRT+zszsMDu7LQI12gi+kWgh8cUIiSZWCDGoTXyZmlheBLK0pd12d1MWysN4fTLWBmzT0hRMbAwBmRclEkl4IE3Q8GYisf6ToNJKBdvQzuzu7Mw9PuyuqQotW/DBpCeZZGbuPfd+59zv3O8AK7Zi/xOj+/fnhUvxchdSq3VgZgKgNTY2Ynx8nAGB0gNY1hl10yYoExMTVQPRqpls27ZCRBJAUP42Pc9TAcA0zYIQzf7CuUII+cCPxrIs1XGcMJFI15mm/iKAFmbezswRIgKAOWb+hEg7NTt7/eLY2Fi+4vPAgFQWbG9PP6fr+jnDiNZ6nnudmS8Qkc/MTEQPEeHlWCwed13viuu6L504MfjrvWaG7hVEZ2fPbsOIvl8s+uNBEBy+cePa5X9G29PTU5PL0Q5NU4+qqmq6rvvKyMiRy9Ue0x1BAEBHR2bboUNvcVfXwVMLSWvbtl4JaME79u/fvy6dPvx1KtU7m0r1PraA5MsiKzmOI3ftysRUVXsvl3MnJiev7gJAlmVHiMgH4Gez2dWGYRSFEF6ZpLoQ4lZbW3dTNBr7yvcLY4lEYicRgvIJ3LHElUUqRAXAa9cqLfF4zWbf9zOO44SWZUccR/itrZnN6fShs/k8/zA7W/i2q+vg8T17UmuFEL5t2/qxY0evFgr5wZqa2u2mufopgNiyrLvupyySEWnbtgJgz9zc7RmgcMm2bcVxRLG7+8Amw4hc0DS9CaCHibAhGo3ujcX0s21tB9dMTEyEAJOm0UdhGEJKagaAhoYGqhIIkxBCep4XA+gZZnl+eHh4fmpqSgUAKblP11c9ms/nCszMYRjy/Px8wTTNZzVNtpcy16xMTl67kst5vwD8fCW45WTkL1QA3QaA0dHRYjabrWXGlkIhz8ysAyAiIkUhrVj0JRF2VBwdxwmJ6HdmfjKTycRKlXNn0t4LECJSZIX5c3NGSEQ+EfG/0li62HIAMD09TZXfAHk3b95c9GJbFIiUUgIoMsvHAWDfvlFteFjMM/M5w4gq5coJmTlkZqlpmgLgDAA0NjbKVCoVBWgDgO/GxsbyJc5RNVVDbFmW2t/f7wI4r6rqjnQ6XVdfPxlalqVK6WU9z/vcNGOrIpGIquur1Fgsrruue3zNmuiHiUQiIoRgKfUt8XhNHTM+XSrwRTJilc+FT8bjNXqhQE1CCNnQ0KAODQ3dmp+XO/P5/OEgCC4GQXDO89y9g4N9CSFEUF9fTwBYSvlGsViEouDjpci6KDeYmdrb7Xgymf0ine79I5lMPlK5tO6mzpWxtrbUC9nsm9zZeWCofPMqi0kKLSX7QgiZTPZs1DT9S2b+uVDwtw0Pv/tbeVwDgKmpKZqZmZEV7Wlvz2wxzeh4EATfhGH91oGBpF8mMi9b9CpgWltTW00zdppZ1oVh0KeqyskjR97+ceHc7u7ep5nl65qmpZh53PPyzSMj/dMlcSa+7zagAqalpaV23br1o4ZhvBYERYRh+JOU8nsiMhRF2ajr+vogCBEExQ8GBt7ZXar4pUFU1RgtlPKOjvQTihJ5lQhNzLKGGYqiqFPM8nQY8mdDQ32Ty+nSqulYaSk5rwCotjFfVhdf3kgBICsRW5allkVN/kdZWLEVW7G/2Z8FAHT1BWiLRAAAAABJRU5ErkJggg==",
    "rec1": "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",
    "video0": "iVBORw0KGgoAAAANSUhEUgAAACIAAAAiCAYAAAA6RwvCAAAD00lEQVR42u1WT2gcVRz+fu/NzKaTpGWTg6UUT5IKHmoNgsageMpBPATUXux1Dx12I83mzyFxGUNlk0zZ7i7TQq4BoRIMWDwEEawJtBGiXnoJHkuN0G5okk4y8+a952E2mqokm1Skhf1uA+/3vW++3/y++QFNNNHE4UBPU1woFNjeZ9d11f8pnP7Dc4d3RGtNRKTrThgAVK22nTNNfgEAhJCzHR3HKgCY67rx32sOgtGgDCIiPTg42Lq5uald1w0cZ7STc7hxrG4CABHcBw/CWd8vPsxkMnZ7ezsR0WNAE3CwGGrUiXw+fzKK+BJjlNIaH2gtO03T+oax6DgAKGVtCBG9R8QfEmFOKR1aluz1PG+tEWeMBkTAcUY7o0jdAdQ8EbunNfuWMW4LEc+l07YAgPX1nTnG+NdaU0CkXECdjiJ2x3FGu4modpCYfYUQJYbZtozCkJjWZJVKk1cGBvLfKcXbKpXJpT3HP8zlRnqJ4q1Syfslmx32icBsW0Z7uY7cmkKhYLmuG2Wzw2+kUqnb29s73b4//RMA5HK5F7RueSe5aOdWpVL5HQAcZ+g1225ZCYLtHt/3bu9y7HcPO0jIXwSqWwjxWGt9P7lsuI9ze9U0zRumad7g3F51nOG+ekvvR5GocU7nnuQ4miOUyWSMVOrEOGPsXcMweqNIlKrVqUu53MiLjOEuQF8JgcsAYBh6jAj9AO+6evXz37LZoaVUquUtIaJFpdT3YfhoYmZmJgagD+GIpqQgbXPOx5VSS3FML4fhsbFEvHybMaMtisSnvl9c9f3iqtYY49xoi2PxMQDiHJ+EYfimUvIW53wcSNsJp6YjtebQ0VufjJ6e138msh4C3HiKQCOdvPl6IOWJiaQ1ejSV2i4BuATwH5SKtyzL/MxxRi8nAvSYlPGWUvoLAHpx8ccrltUyEMdYklJOAI+ChPPfR7jhiM9m8w5jxqQQ8UvXrnlrjjPcZ1nsSyJ+PPlA5UYUqY98f2rh4sX8SdM0flUqHqlWPb8RftbI+NaPrpim2UpEpwDA96cWpAy6hBDnhRDnpQy6fH9qod6eU6ZptgJs5UmOo+cIAcDQ0FBbGNJdrXGzWp1yBgbyr2r9j0BDEmhyq1z+M9DeT6X0K9PT01u7U3AkIXsivoNztQLoec7ZPaVYgUjbSun5dLrlQj3iZxmjfq0pYEy5UqrTAPVLybp9v1jTWmO/iH9mfnqssXHU5HnemmnGZ4OgdqZcLi5LyZeFEBthyK6HIbsuhNiQki+Xy8XlIKidMc34rOd5a7srxHOzGD1/q+Kztjw30UQTfwCIkxuU66o/VAAAAABJRU5ErkJggg==",
    "video1": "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",
    "info0": "iVBORw0KGgoAAAANSUhEUgAAACIAAAAiCAYAAAA6RwvCAAAEiElEQVR42u1WTWwUZRh+3pmv0+3sT922HhrRkyZQTDhohEYTEUKMPyQeHIy2SSMmC3RLod1sNF6mczEEaJbusqVRTNwDEd2DmkgkGjEVD+DFA3ENETSi1KolEsrOdndmvtfD7uKCbNtd8WDSN5nDfJnvned53l9gxVbsf2L07+9zrStu1pHa6AVmJgBi48aNmJ6eZsBC+QEM43117VoouVyuYSCikY9N01SISAJwK++6bdsqAOi6XrSsbaXaby3Lknc8NIZhqNls1otERrt0XXsSQB8zb2bmFiICgHlm/ohIvHv16uUvMpnMQvXOHQNSdTg4OPqYpmknfL62kG3nLzPjM4A9AJKIQkR4xu8PBPJ5+1w+n3/66NHUL8tVhpYLYvfu+Hafr+1txylNe558fXb2x7O3so3H48FCgbYIoR5SVVXP5/PPTk0lziwHDC0HxNBQbFMw2P65bdvHJyb2vVh7f3g4/pSUNHf48P6vq4fRaLSztfWuL5n5HgBrE4k3LjMzEVHdqlIWA5nNZmV/f8yvqmKiUMjnZmYu9jMzDQyYPgC0Z8+rO/3+4AkhlLPRaPxhADQwYPrS6fSVQiG/lYiE45QykUikpZxG9Ykri1SICoA7OpS+QCD4YKlUimWzWW9sbEy17ZxTrmRvtlgszgO4JATmAXAmg1IkEmk5cuTQD8XiQioYDG3W9fZ1ALFhGEozikjTNBUAr8zPX/sTKH4FgCzL8iq5QcnkwQ8cx+lhLqybmDhwvszYkt3d3R4zkxD0nud5kJK2AUBPT0+jijBZliVt2/YD9AizPDk5OXm9wuhGnCshOsSsvWUYplY9tyxLEhHPzPx0rlCwfwb48Sq5ZhS5gQqga5X0vSnJOzquEREeVRTxfDg8HyqHi6kmxzwi+oOZ18RiMX+5cpiaBUJEivxnp2ckEokCM1+Q0nP8fpb11AXInpubW7SxLQpESikBOMzyvnKMv+XbgNTq+OGRkZE2gO4FcD6TySyUc+72JVwHCLFhGOr4+HgewElVVbeMjo52WZZVK31VGQdgvrX/MDNJqa0PBIJdzPh4KeKLKGJUKPOxQCCoFYu0FQDv2LFD1JS4RoS7iRRBRDd8hcNhhYhYSvmy4zhQFHy4VLIu1lmJmRGNjvmFWPhUCHW1615fk0wmfzNNU8vlcl44HG5tbW0/A0AK4fb29vaWTp8+LVKpVHHXrpEnQqH2U7ZtT6ZS+4dM0yTLsrjezkJLjX3LsuTwcPwBIbRvmPlSsVjaNDl5cPbvdv5aJwCk0/uuVM8GB2Prdb1t2nXd7zyve0MyOVyqTGhueuhVwezcObJB1/3HmWWX57kHVFU5lkjsu1Dra+/e+EPM6ktCiBFmnrbthW1TU+O/LzVnlr0GVMH09fWFOjtXvenz+V5wXRee515k5u+Z4VNV5X5N01a5rgfXdd5JJvdvr/aVpUA0tBjVjvKhodHVitLyHBG2MssgMxRFUX9llsc9jz9Jpw/MNLOlNbKx0i3lWxd0o4t5U1t85UcKAFllbBiGWhlq8j9SYcVWbMVusr8ARUlJKifbfGcAAAAASUVORK5CYII=",
    "info1": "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",
    "save0": "iVBORw0KGgoAAAANSUhEUgAAACIAAAAiCAYAAAA6RwvCAAADGklEQVR42u1WTWgTWxT+zp00SduMTavWvwrqe6CgbnXlzq3weJCtK42UOJOgpnHzuHPfyloEbQpK/FsK5q3eWgRx68pFNoLubGnRKLFNM5O5x0UmJWKrZhJBMB/MZubeM98937nfOcAAA/xGoOAZgAAglUoZUspIX4KF2cfMsG07SjTylJn9iYnh047jeEQEANxtQBH6BERoNBoa4B1EOLGyshIlIg4bLywRllJSqVTyALxmZq/Z3Kl7kUb0qi0zRwHq+dZ0TURKKb6sra/koGBNV+i22kkppQGgUqls9TOtlGpfBP5ZRDibLRxIJuNvlVJuZ2ZM8xNJKcXi4mI8GjV3LSzceNN3adqptu3Lx4aGht5Uq/X/UikZBcBErRiJRIKUUjoeT96Ox0de53IzRzv39oWI4zgMgISIvXNd7//R0cSZqanG40AtF4BQSn2y7cJV09x21vOaT1xXv2NmCvb2bmhSSuE4Dnd6xMWLVy4kkxN3arUP95jxBzMfJ6IF09zmrK7W7t68OZvuND7HcTZqq1/OSlJKQynVtKwrmZGR0YV6vd7Umn3TTMTW1tbu37o1e24z8j3bv2XNTGUy+b2d79q9JZPJZ/P5f7hQcDibLTxoZ5CZNzpyLpfbMz19af/3Dr7FByaAkE7L4Xi8/ooZSy9fDp989kz57QWpVMool8u+Zc3cJhKR+flr5wMCCPoNpJRGtbr2AqCJ9fXhI6WSqrdu9NeZElv3NAaw6DGjBmDf4cN7v/CFcrnsSylFsXh9en7+2vk2gUAOllISAK01vQewPxZD5Fu+Qt8qUqWUtqz8cyL6k7l+YGlpqbm8vEyTk5MbAcfHxwUAVKunNVDuDGEA8HfvPviICH/HYjw+NzdXC7LNIQyNDGb2i8ViY4sFgVylTd9b1owO0tubsxIhKkRkj23ny8xErRP9cLE3haBTzDBct2GEIlKpVFoTDuuHhjF0yPfxF8DdNjNtGJGG57n/rq/XV1tykw7tI+l0emxsbCzUvCHEdjE7e/Vjz2YSpqVvbgf9mVkpxBgaDE5Avxx2gAF+CXwGrzNVGseGaGcAAAAASUVORK5CYII=",
    "save1": "iVBORw0KGgoAAAANSUhEUgAAACIAAAAiCAYAAAA6RwvCAAAFJklEQVR42rVYTWhUVxT+zrn3vclMMhlHVExfTMRkUwPtqigIHbS1QWg31YgbaTfFhWKkaldFDYiLrqRSENpapQtjpCAUCqZUK/5k0VU3pRQXjnGEps5MMy/NzJs3c08X82acaDLOS/TCW717z/nOd37uOZewYKU0cKsyODgYKRarHxBhhEi2ieC1YAMh3BIAIMJjEborgqvRqPrx/v37Xl0XFhFMAGTDho3vidAXRHgTAEQa8lawCBRoEsHvRPLZ9PSDybpOAFDBTgVAHKf/FBF/Q0TrRcQ0IaAVIpH6R8Q9APbH4wly3dlbdd0qlUrpdDpddZz+U1rrk8aYaqCfAwArBYEmOQSIAWC01tu7urrhurM3U6mUJgBwnL4dzPoXEeMD0C9J+YsYqhCxZUzlnUzm4Q3q6emJMdu/KaU2G2NMwET7pgbOFwkdR4aZuVqt/mFM+S2tlD3MzMsGUTsGMHNYMGyMMUrxZiJ7mEWwDyAJmxpEBN/3obWGZVmoVCoNdsK5iEQE+8hx+v8monUBEArDBBHh2rUfUKlUsHv3XhARiCgMM4IakhkdgAidonXrk8kkensddHV1oVAoQGsdNptAROt4OdVKRMDMKBRcpNNp+L7fiJXlZhGvJFWZGbZtLyc2nmOGl6O8WfGz8UBEYObwRoWNi2Kx1AjUxf5Xq1UUi6XQLHHYdB0Y2IRIJALf9xdYXgcRi8UwOLgJvu+HAsPtumN+voihoSFMTd3G+fNfgZlRqTwFQ0RwXRdnzpzGvXu3MTS0GfPzxbbdxO1miWVpPHnyBJOTP2Pnzndx4cLXMMY0mMnn8zhx4nPs2fMh7ty5i5mZGViWbrumqO7uVafaqRdKKbiui4sXv4frujhw4BMMDGxCMplEIpFAZ2cnjh8/isuXx7F//8fwvDIsy1ogo6We3t6N0gpEuVwGANi23XBTNpvF6OhhnD49hkqlAmMMbNvG+PgEDh48jFgs2rh7ms+3YmdJRuog+vr6EI93IZ+fhVIKxhh0dnbi5s1bKJc97NixHUopTExcxaFDo4hGO8CsGiAcx8Hq1UnkcrmWVXdRRuoZEIlEMDV1GzMz/2DXrvcbd0l9T6FQwLlzZ6GUwujop7AsC1rX4sKYmtjr139CMrkK27a9jXK5DKXUoszoViW8VCphbu4/9PSsh23b8DxvgaB4PI4jR45CBAET3NQWEDzPw+zsvxgaeh2xWBSlUglKqXBZU0vZeeTzuYZipRSYuVFdmRnxeByJRDe01iAiKFX7r7WG7/vI5XIwxrzwLtKtrv+6UmMMCoUCfN9fktrFzhYKBYhIO/ulZX9KRLAsG2vXrsOlS9+BCG1XSyKC55WxdetWMPOSLqlv1yIy06oxunJlAseOHcXw8M4XCXsmzmp9T6lUwtmzXyKbzcKynkvhRmNEjtN/RSk1EvSsz2nyPA9r1qwJBIRpXWqdmlKMbDYHpdRibq0GDfRVTYRxQPYu5aJotAP5fH5FzUa9GC4SKwQIEWG8rXFipY3PEsG6YJxQc3Nzfnd34k8i/giQStOE96oHrCpASsTse/w48xenUimdyTy8YUx1TCllATDB96qWAWCUUpYx1bFM5uGNxsgZBKlxnP6TzHyyFmiNCvQy5l95+kTBDAiMMWOZTHos8EBVNaeR687+mkismhLBG0TUQ1SrHC9hBm+s4Fnio0eP0t8GBppnS7wAKT09/WCyo0NtMQYjIpggkkyzRcthgkgyIpgwBiMdHWpL7W0kpZtl/g/UmWYJM3fDNwAAAABJRU5ErkJggg==",
    "folder0": "iVBORw0KGgoAAAANSUhEUgAAACIAAAAiCAYAAAA6RwvCAAACvUlEQVR42u1WTWgTURCeeW9304Q0jYoEehDxGE9SvBo896KH5CB4aaVgS/qDlvagvH0gCAXxEHKyKCpe3Kvordi7N2nEi1DwUIqEtE2y3Z/3xoNb1GqTbSzSQj6Yy87b4ZtvZt48gD766OOEAuMcIiK0bZvv/y6lVABA/4kr4TFQhBAAaXx8/PTQUO52EKgEEZFpmqh1+CWbHXgRKUP/qgzvVA4AG0dGRs5Y1tC7ZDJ1U6mgwDkvEOlCOj14rdHY4UtLD1cKBWGsr69SlNgvRlgs1nitVutKkh3kKJVKTEqpw5AvM8YubW01rnIe5BB3z+3uBrlmc+d+JpO9NzW1cGN1VYaRIvsMyXEcJYRg3YgYBzny+Tz9UAYu+L73sVp99H7fkQezs4vnU6nEq3J5fgEATMTfykOMca118FhK+UwIwaSU+tCK/CwR+IyhIYRgRMSICIvFIicibLcT057nPTEMwwPAbSJsRdYmwiYR8WQy/XR6en5CSqk7KWN07WZEBCCQUmrbthERCQAUIgIAtAFgotP/MzOLb4igOjc391JK6e4NwKGJdONZLL5m+fzaH4Hr9bpZqVQ8IvUZEUc3N0MTANyeFelWOccpqb85hBAqUnSACCiRGKCepubIrkMiinODMzgmODZE4vSIQkRrb/SEELF2z/DwMAohWKPhotakeyZi2zbVahc5wIesUnpbSqmllIdJUgMAlMt3Xc5N5nlN7GXpYZR9sl5vf7Is66zv+6NBoNc4Z4ZpBl12Rwp83ydEI2NZ+DYMVWtjI3k5n4fwoAVpdGh2RER3cvLOFaW0k05nVly3BYgMAMyucliWCaZpQBCE3wwDrzuO9KPyUi8PIwQAGhsbG8xkcreI4JTWYbwpYAwAyGu13OfLy5Wve7F67uY4m/MoYsR8fREKYfMeeehOW7ePPvo48fgOGGpDINDFW1EAAAAASUVORK5CYII=",
    "folder1": "iVBORw0KGgoAAAANSUhEUgAAACIAAAAiCAYAAAA6RwvCAAAEuElEQVR42tVYTUxUVxT+zrn3zcAw8wZx0gCDjAvLQhJdNSyMfdomkpp0J4ppTDd16aYxXRgbZGvisomJQG3iwr8mJl1pooUF6aKr2oRAg1bAKWkXVBxgGGbuPV3Mm3Go82amgCQ9yVu99+797ved30vYZJ4GJgoHDhwIZ7PmUyIMEMkREXT6HxD+mwkAEOEPEZoUwb3mZvXD7OxsrrQXqixMAGTfvv0nROgqEQ4DgEh5vW0YgfydRPALkXy1sPDiUWlPAFD+lwqAJJOpK0Q8QkTtImIrENA2kUjpIeIOAOdisThlMssTpb2V53l6bm7OJJOpK1rrIWut8fdnH8B2QaBiHQLEArBa6+PRqItMZvlHz/M0AUAy2f0Rs34sYvMA9A5tXo+hAhE71hY+Tqfnn1BHR0eEOfSzUuqgtdb6TOyGWWZmY8yUtRsfaKVC/cy82yAAgK21Vik+SBTq1yIYBEhK8VFVYCIopTZzKwJjzA5IRCKCQQ3gmLWWgthgZuTzeSwtLVVAFSilEY+7ICKIyHZYIQDHqKtrf+AqzIy1tTW0t7fj3LnPEA6HISIgIszPz+POnbsg4u2CAfwIkWpRQkTI5/NIJBK4des7HD586K2fu7u7cfnyEPbubUPRxarLGvSuUqLAUGUmZLPruHlzFL29B3Hq1BnMzPyGSCSCV6/+xvnzX+DixS8xO/sMY2PfwnVdGGMrABT9qFAoIBaL1QNDgdIwM1ZWVjA5OYFCoYC+viNwXbcsQS6Xw/Xr3+DMmdOYmpqC44TKibikkjEGIyNjGB0d2/RvkDQ1LZ/Pw3EcRKNRhEIhiAiYGcyMS5e+hjEGvb292NjYANEbfzemANd1ce3aVTiOxo0bo4hGo8ES1mNkYuIxtNY4evQ4mpuby6ciIhhjsLKyCmZ6yy9Eiow8eHAPnvchenp6kc1mobWuysyWE5iIQCmFPXta4brupicWi6GtbQ9ELJ49ew6ldJnNLUtTD0xQUjPGgJnLIV8vvN9pSi8BIKpfQ3eztvw/gOhGfMBxHDBzQxRXRk7pn0bSfyAQay3C4TDi8Thev874YcqNpOviwlpjdXUN6+vrZVC18Oig0xhjEIk0w3FC6Ol5HydPfoLp6elyFNRmoxg1qVQK/f0nMD09g+XlZThOsADU1bXf1ip6nZ2dGBu7UbXoNWJLS0sYGBjE06e/IhKJBDEqdduA1dVVJBIJnD07iNbWeIPhWCzouVwO9+9/j+fPf0dLS0tNWSmZTP1JRO8FtQOlxiiTycBaaXDGKY4rRIRoNIpwOBzIBIot2l8awDgzD/g9q6rmtFprJBKJLUljjKnFRKmBHtdEuA3I6VojRKmveAdGgBARbrMxGw+NsVPMzADsLuYwnw07ZczGQ15cXFwD5IIfkWYHBt1GByzjz9UXFhcX19jzPJ1Ozz+x1gwrpRyflXfJjAVglVKOtWY4nZ5/Uh45fSe1yWRqiJmHAIJI2cN2Yv6VN1cUzIDAWjucTs8N+/XOqMowymSWx+Px1p9EcIiIOoiIANqBOZjK5l9LfP7y5dyof0D77+orgKcXFl48ampSfdZiQAR3iSRdeaKtMEEkaRHctRYDTU2qr3g34unKNf8BNw1E+osUC/IAAAAASUVORK5CYII=",
    "min": "iVBORw0KGgoAAAANSUhEUgAAAB4AAAAeCAYAAAA7MK6iAAACUElEQVR42u2XwWpTURCG/3/OuU0CsbuAbgppKqkLpSsfQaEEfASh2ILQJ+qi4MZN3QilYF+g4qrooqkmvbQItrRKqas098y4yL0aJZjb1MSFzvJy+b8zc/4zZw7xIxyAAACzs3cWReyxGe4BVgdAXC0M4D6Jt6p8dnCwt/UrIxMUADozM38rimyNZIMkzAxmhlGCJPo0NrtdrhwdNT9lLGarqFZv33dOXoq4myEE660aHCHbvqx7Gs45qobjEPRRHH94A8ARgFSr1YpI4Z0IKyGEhKTHHwwzS5xzXtVOVTt34zg+FQAqMrU+Lmhadh9CSERYEZlaB6Ccm5t/AOCVmWla/3GGkhQAD8VMV0hmezLusJ7hdEXMuJA6VyYAlp7LuSAkaimYEwDTzECiNoksB6f+z4Fzn1nvXS4bhBBytVmfs/Pg7OwzVA0kMEg3+z49fQNRFA2F+2GNPoSAUqmE1dWnKBSK6LmSAxdHEhsbL9BuH6BYLEJVR89YVVEoFLC8/ATlcnlodXZ2XmNvr4lSqfT7c1Wr1YduCMmhQll0Oh0kSTKwKiPt8cXF11xd1Tk3FHolV0dRvl/zDg65waNOIv87V981hfbk72O0hbTdFKwTAGtv+rRdIWVt8vexrEmr1dw2sy0RETNLxlZjsyRlbLVazW0BIKqXS6p26pzz44D/PN5eLgEQAcA4jk9UQ8NMj733PjWaXtNw3zW8995Mj1VDI47jEwB06Q9yfv7lY7lceU5qnWRdRK7zigBJZhqqutntsnF4+H6//wnzVx5t3wBQnT6J13SBEQAAAABJRU5ErkJggg==",
    "close": "iVBORw0KGgoAAAANSUhEUgAAAB4AAAAeCAYAAAA7MK6iAAAFGklEQVR42sWXQWicxxXHf29mdrWLVrJQJVQd7EheS3IPbU2wSwnENLUSp67BFSGX2sWQg3OoMSq+hJ4aiuxCixNT8EG4TmKc4EByCLgmgR5yUqGQEmIlqR3L6wRjS1iWV9bau99+37zJQbtbKYnWq+SQOX3wzcx/3v/935v/CP8fFvAAmzf/aI8x4WAI/ATCCCCsbwSQyyJ8pCqvXbv26cWvYtQ3NIBu2rS1P5UKkyKyV0QIIRBC4NsMEWHFHhfiWA598cX/btWxpH6KwcGhn1lr3jHG/tB7H5ZPjXyLaFdEvbyHtVZU/az3uq9Q+Ow/gBXADA4O9hrTdskY6fXeJyLiWokIaImREEJirXWq4bZq9ONCoXDbAGpM+sx6QAGSJCGO45aARcR57xNjpNeY9BlAZcuWrU8B74UQtMZ/KxHQ3t6Oc4779++TJEmDgYcMFRED7DYh6KHaopZUZIyhUqlw4sRfef/9f7Ft20958OAB1tqWzrwsOD1kQpBtNbpMy6oJgY6ODjo7O3HOrUf5Zlnlss2JkK8tlIdF+tUcryy3+n/vfdN0hxAQIW9apXdpaYlyudwAqNdp/btSqVAsFluuNdMK6L179xgb+w07dz7O4uLiqnwaYyiVSmzf/iiHD/+eKIpaAm5aOtZaFhcXGR3dxalTf2d+fp5du3YzNzfXyIyqkslkOHZsgqGhLeRy7UxM/IWenh+QJMn6IxYRoiiiv7+fl176GwCvv36eSqVSo3uloISXXz5JuVxmfPwIo6O/pFgsNlW6aRZtqXSfgwd/R29vL1NTUxw7dhzvPSKCqqKqAKTTKc6de4PTp88gIhw5chhrm6vdNOtMuVw7Tz45iqoyOfmPGkgaVSWbzWKMwRiDqtLT08PZs+colUrs2LGdfH5wBTstAosISZLQ3d3N4OAAURRx6dI02WyWOI7JZDK8+OKfOXDgIJ988imZTAbnHDdv3mR6+mNSqRQbN26kWq2u2dFcK6r23q9qi845Pvjgv3jvyWazjSYSQiCO41WXyLqoDiHUclxidnaOTCbDwMAjRFGEMabRqzds2IBzrtY4Erq6uhgeHkJVmZ+fx1q7Zp7XzHEqlWJh4S5TU//GWsv+/b+lUqlgrW2Iq96l0uk0d+8W2bPnV/T19TEzM8OVK5+RzWYbAmwZeLk+23jllddIkoSxsX2Mje3jxo0bxHG8Sli3bt1i69YRjh4dB2By8jRLS0sNNr6xarq7e/60Ft1tbW1cv36dOI554olf8PTTu+no6GBm5hoLCwtEUZVcLsezzz7DyZMn6O/v591332Ni4jidnZ1N+7bk8yMPvVqiKOLo0T8wPn4EgHK5zIcffkSSxAwPD9HX1wfAhQsXeeGFP1IqlRpltybw5s0jV42RfFhWgaxlcYrFIqOju3j++UM89tjPSafTjTnT0x/z6qtnOX/+TZxzzUCDiIhqmJF8fvgtY+wzquprxu+b6845isVFnLMMDAywadNGQgjcuXOHq1evUSot0dW1oaaPNUn0xhir6t9el/Wx1qKqRFFEtVptHCiTyWCtfdhdvMr6CEA+P/JPY8ye9TjMeisMITTN5dedpl6cmbn8awMY1epzquG2tdaFEJJWrI/3Hu/9OkHDbdXqc4AxgBQKhTlVvzcEnXXLxRcAbdUANjH0CgTnnAtBZ1X93kKhMAeIrU0wxeLCjVyu9w0RHRGREWPMd3lFICJS30NVL8Sx7P388yuXVz5hvpdH25dYF5cnFJ+4gQAAAABJRU5ErkJggg==",
    "logo": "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",
}

def frameless(root, w, h):
    """Painel sem borda e arredondado, com ícone na barra de tarefas. Devolve a função de minimizar."""
    W, H, I = wintypes, wintypes.HWND, ctypes.c_int
    root.overrideredirect(True)  # o Tk sabe que não há borda: o tamanho fica exato
    x, y = (root.winfo_screenwidth() - w) // 2, (root.winfo_screenheight() - h) // 2
    root.geometry(f"{w}x{h}+{x}+{y}")
    root.update_idletasks()
    hwnd = win("user32", "GetParent", H, H)(root.winfo_id())
    get = win("user32", "GetWindowLongW", ctypes.c_long, H, I)
    put = win("user32", "SetWindowLongW", ctypes.c_long, H, I, ctypes.c_long)
    show = win("user32", "ShowWindow", W.BOOL, H, I)
    put(hwnd, -20, (get(hwnd, -20) | 0x40000) & ~0x80)
    show(hwnd, 0)
    show(hwnd, 5)
    region = win("gdi32", "CreateRoundRectRgn", W.HRGN, I, I, I, I, I, I)(0, 0, w + 1, h + 1, 28, 28)
    win("user32", "SetWindowRgn", I, H, W.HRGN, W.BOOL)(hwnd, region, True)
    return lambda: show(hwnd, 6)

def mix(a, b, t):
    return "#" + "".join(f"{round(int(a[i:i+2], 16) * (1 - t) + int(b[i:i+2], 16) * t):02x}" for i in (1, 3, 5))

def crash(kind, value, tb):
    log("erro: " + "".join(traceback.format_exception(kind, value, tb))[-800:])

def cpu_name():
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as k:
            return winreg.QueryValueEx(k, "ProcessorNameString")[0].strip()
    except (ImportError, OSError):
        return "--"

def gpu_name():
    class Device(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("name", ctypes.c_wchar * 32), ("string", ctypes.c_wchar * 128),
                    ("flags", wintypes.DWORD), ("id", ctypes.c_wchar * 128), ("key", ctypes.c_wchar * 128)]
    device = Device()
    device.cb = ctypes.sizeof(device)
    enum = win("user32", "EnumDisplayDevicesW", wintypes.BOOL, wintypes.LPCWSTR, wintypes.DWORD,
               ctypes.POINTER(Device), wintypes.DWORD)
    for i in range(16):
        if not enum(None, i, ctypes.byref(device), 0):
            break
        if device.flags & 4:  # monitor principal
            return device.string
    return "--"

def main():
    if "--autoteste" in sys.argv:  # usado pelo instalador na nuvem
        tk.Tk().destroy()
        sys.exit(any(not (APP / n).exists() for n in ("ffmpeg.exe", "hyb_audio.exe")))
    win("kernel32", "CreateMutexW", wintypes.HANDLE, ctypes.c_void_p, wintypes.BOOL,
        wintypes.LPCWSTR)(None, False, "HYBClipper")
    if ctypes.get_last_error() == 183:  # já aberto
        return
    kill_children_on_exit()
    DATA.mkdir(parents=True, exist_ok=True)
    sys.excepthook = crash
    threading.excepthook = lambda a: crash(a.exc_type, a.exc_value, a.exc_traceback)
    cfg, events = load(), queue.Queue()
    try:
        (DATA / "ffmpeg.log").write_text("")
        for pattern in ("part", "pcm", "ts", "lst"):
            for old in Path(cfg["pasta"]).glob(f"HYB_*.{pattern}"):
                old.unlink()
    except OSError as e:
        log(e)
    rec = Recorder(cfg)
    rec.notify = events.put
    root = tk.Tk()
    root.title("HYB Clipper 1.6 beta")
    root.report_callback_exception = crash
    art = {name: tk.PhotoImage(data=data) for name, data in IMG.items()}
    root.iconphoto(True, art["logo"])
    c = tk.Canvas(root, width=750, height=510, highlightthickness=0, bg="#000000")
    c.pack()
    c.create_image(0, 0, image=art["bg"], anchor="nw")
    white, gray, green = "#EDEDF0", "#7C7C84", "#37D399"

    def text(x, y, value="", size=14, color=gray, anchor="w", bold=False, tags=(), width=0):
        return c.create_text(x, y, text=value, anchor=anchor, fill=color, tags=tags, width=width,
                             font=("Segoe UI", -size, "bold" if bold else "normal"))

    def image(x, y, name, tags=(), anchor="nw"):
        return c.create_image(x, y, image=art[name], anchor=anchor, tags=tags)

    hits, live_items = [], []  # (aba ou None, área, ação); (item, opção, valor)
    tab = [0]

    def hit(where, x1, y1, x2, y2, action):
        hits.append((where, x1, y1, x2, y2, action))

    def bind_item(item, key, value):
        live_items.append((item, key, value))

    def persist():
        try:
            CFG.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), "utf-8")
        except OSError as e:
            log(e)

    dirty, popup, message = False, [0, 580], [None]

    def choose(key, value):
        nonlocal dirty
        cfg[key] = value
        persist()
        if key == "duracao":
            for ring in (rec.ring, *rec.history):
                ring.limit = value
        else:
            dirty = True
        paint()

    def open_folder():
        try:
            os.startfile(cfg["pasta"])
        except (OSError, AttributeError) as e:
            log(e)

    def choose_folder():
        path = filedialog.askdirectory(initialdir=cfg["pasta"])
        if path:
            cfg["pasta"] = path
            persist()
            paint()

    def save():
        toast("Salvando…")

        def work():
            msg = rec.save()
            log(msg)
            if msg.startswith("Salvo"):
                if cfg.get("som", True):
                    beep()
            events.put(msg)
        threading.Thread(target=work, daemon=True).start()

    def learn():
        hotkey.learn()
        toast("Aperte a nova tecla (Esc cancela)")

    minimize = frameless(root, 750, 510)
    vk = [cfg.get("tecla_vk", 0x70)]
    vk[0] = vk[0] if isinstance(vk[0], int) and 8 <= vk[0] <= 254 else 0x70
    since = [0]

    def record():
        since[0] = time.time()
        rec.toggle_record()

    def cycle(key, values):
        choose(key, values[(values.index(current(key)) + 1) % len(values)])

    def toggle_sound():
        cfg["som"] = not cfg.get("som", True)
        persist()

    def show(number):
        tab[0] = number
        for i in range(4):
            c.itemconfig(f"tab{i}", state="normal" if i == number else "hidden")

    cpu, gpu_card = cpu_name(), gpu_name()

    def header(where, side, title, icon_name):
        x, t = 46 + side * 354, f"tab{where}"
        image(x - 6, 144, icon_name + "0", t, "w")
        text(x + 34, 144, title, 14, white, tags=t)
        c.create_line(x, 166, x + 304, 166, fill="#1A1A1E", tags=t)

    def row(where, side, y, label, kind, value=None, action=None):
        x, t = 46 + side * 354, f"tab{where}"
        if kind == "button":
            item = image(x - 2, y - 18, "btn0", t)
            label_item = text(x + 152, y, label, 14, white, "center", tags=t)
            hit(where, x - 2, y - 18, x + 306, y + 18, action)
            if value:
                bind_item(label_item, "text", value)
        elif kind == "check":
            item = image(x, y - 12, "check0", t)
            bind_item(item, "check", value)
            text(x + 36, y, label, 14, white, tags=t)
            hit(where, x, y - 14, x + 300, y + 14, action)
        else:
            text(x, y, label, 14, tags=t)
            if action:
                image(x + 174, y - 16, "field0", t)
                hit(where, x + 174, y - 16, x + 304, y + 16, action)
                bind_item(text(x + 239, y, "", 14, white, "center", tags=t), "text", value)
            else:
                bind_item(text(x + 304, y, "", 13, white, "e", tags=t), "text", value)

    header(0, 0, "Replay", "replay"), header(0, 1, "Diversos", "video")
    row(0, 0, 200, "Tecla do replay", "field", lambda: key_name(vk[0]), learn)
    row(0, 0, 246, "Duração", "field", lambda: f"{rec.length()} s   •", lambda: cycle("duracao", [15, 30, 45, 60]))
    row(0, 0, 292, "Pronto", "info", lambda: f"{rec.available():.0f} de {rec.length()} s")
    row(0, 0, 340, "Salvar replay", "button", action=save)
    row(0, 1, 200, "Som ao salvar", "check", lambda: cfg.get("som", True), toggle_sound)
    row(0, 1, 246, "Áudio do emulador", "info", lambda: {"CAPTURANDO": "Capturando", "SEM ATIVIDADE": "Sem som"}.get(rec.sound, "Indisponível"))
    row(0, 1, 292, "Quadros por segundo", "info", lambda: f"{rec.ring.stats()[0]:.0f}")

    header(1, 0, "Gravação", "rec"), header(1, 1, "Arquivos", "folder")
    row(1, 0, 200, "Estado", "info", lambda: "Gravando" if rec.recording else "Parado")
    row(1, 0, 246, "Tempo", "info", lambda: "%d:%02d" % divmod(int(time.time() - since[0]) if rec.recording else 0, 60))
    row(1, 0, 300, "Começar a gravar", "button", lambda: "Parar gravação" if rec.recording else "Começar a gravar", record)
    row(1, 1, 200, "Abrir pasta dos clipes", "button", action=open_folder)
    row(1, 1, 246, "Trocar pasta", "button", action=choose_folder)

    header(2, 0, "Qualidade", "video"), header(2, 1, "Saída", "save")
    row(2, 0, 200, "Resolução", "field", lambda: f"{rec.quality()[1]}p   •", lambda: cycle("altura", [720, 1080, 1440, 2160]))
    row(2, 0, 246, "FPS", "field", lambda: f"{rec.quality()[2]}   •", lambda: cycle("fps", [30, 60, 120]))
    row(2, 1, 200, "Tamanho por replay", "info", lambda: f"até {rec.bitrate() * rec.length() // 8} MB")
    row(2, 1, 246, "Formato", "info", lambda: "MP4 · H.264")
    text(400, 296, "Na resolução da tela o app pesa menos. 4K vai até 60 fps.", 12, tags="tab2", width=300)

    header(3, 0, "Sobre", "info"), header(3, 1, "Detectado", "video")
    text(46, 218, "Versão 1.6 beta. Replay e gravação para o MSI App Player. Grava o monitor principal, "
         "com o áudio do emulador.", 13, tags="tab3", width=300)
    c.create_line(46, 268, 350, 268, fill="#1A1A1E", tags="tab3")
    row(3, 0, 302, "Desenvolvedor", "info", lambda: "Oliveira 22cão")
    image(46, 346, "note", "tab3", "w")
    text(74, 346, "TikTok", 14, tags="tab3")
    text(350, 346, "@oliveira22cao", 13, white, "e", tags="tab3")
    row(3, 1, 200, "Placa", "info", lambda: gpu_card[:30])
    row(3, 1, 240, "Processador", "info", lambda: cpu.replace("Processor", "")[:28])
    row(3, 1, 280, "Codificador", "info", lambda: VENDOR.get(rec.pipeline[0], "--") if rec.pipeline else "--")
    row(3, 1, 320, "MSI App Player", "info", lambda: "Detectado" if rec.alive() else "Não encontrado")
    row(3, 1, 360, "Tela", "info", lambda: "%dx%d" % screen_size())

    tabs = []
    for i, name in enumerate(("replay", "rec", "video", "info")):
        tabs.append((image(292 + i * 44, 39, name + "0"), name))
        hit(None, 292 + i * 44, 39, 326 + i * 44, 73, lambda i=i: show(i))
    for i, (name, action) in enumerate((("save", save), ("folder", open_folder), ("info", lambda: show(3)))):
        image(314 + i * 44, 459, name + "0")
        hit(None, 314 + i * 44, 459, 348 + i * 44, 493, action)
    image(645, 41, "min"), image(683, 41, "close")
    hit(None, 645, 41, 675, 71, minimize), hit(None, 683, 41, 713, 71, lambda: close())
    dot = c.create_oval(22, 472, 30, 480, fill=gray, outline="")
    status = text(42, 476, "Iniciando…", 13)
    card = c.create_line(300, 560, 450, 560, width=34, capstyle="round", fill="#17171B")
    note = text(375, 560, "", 12, white, "center")

    def paint():
        pass  # os valores são atualizados no tick

    def toast(msg):
        if msg.startswith("Salvo"):
            msg = f"✓ Clipe salvo · {msg.split(' · ')[1]}"
        c.itemconfig(note, text=msg[:44])
        popup[0] = time.time() + 4

    pointer, drag = [None, None], [None, None]

    def under(x, y):
        return next((h[5] for h in hits if x is not None and h[0] in (None, tab[0])
                     and h[1] <= x <= h[3] and h[2] <= y <= h[4]), None)

    def press(e):
        action = under(e.x, e.y)
        drag[:] = [e.x, e.y] if not action and e.y < 100 else [None, None]
        if action:
            action()

    def move(e):
        if drag[0] is not None:
            root.geometry(f"+{e.x_root - drag[0]}+{e.y_root - drag[1]}")

    def over(e):
        c.config(cursor="hand2" if under(e.x, e.y) else "")

    c.bind("<ButtonPress-1>", press)
    c.bind("<B1-Motion>", move)
    c.bind("<Motion>", over)
    hotkey = Hotkey(vk[0], events)
    last_start, last_log = 0, 0
    show(0)

    def anim():  # só o aviso desliza
        goal = 418 if time.time() < popup[0] else 560
        popup[1] += (goal - popup[1]) * 0.25
        c.coords(card, 250, popup[1], 500, popup[1])
        c.coords(note, 375, popup[1])
        root.after(30 if abs(goal - popup[1]) > 1 else 200, anim)

    def tick():
        nonlocal last_start, last_log, dirty
        try:
            while not events.empty():
                e = events.get()
                if e == "save":
                    save()
                elif isinstance(e, tuple):
                    cfg["tecla_vk"] = vk[0] = e[1]
                    persist()
                    paint()
                    toast(f"Tecla de salvar: {key_name(e[1])}")
                else:
                    toast(e)
            if dirty and not rec.starting:  # nova qualidade: recomeça o buffer
                dirty = False
                rec.stop(keep_audio=True)
                rec.pipeline, rec.history, rec.ring, last_start = None, [], Ring(rec.length()), 0
            if not rec.starting and time.time() - last_start > 1 and (not rec.alive() or rec.lost()):
                if rec.proc and rec.proc.poll():
                    if time.time() - rec.started < 5:
                        rec.pipeline = None
                    log(f"captura falhou ({rec.proc.poll()}): {ffmpeg_tail()}")
                rec.stop(keep_audio=True)
                last_start, rec.starting = time.time(), True
                threading.Thread(target=rec.start, daemon=True).start()
            live = rec.alive() and time.time() - rec.ring.last < 3
            state = ("Gravando" if rec.recording else "Capturando") if live else "Aguardando" if rec.alive() else "Procurando MSI"
            c.itemconfig(status, text="Atenção: veja hyb.log" if rec.error else state)
            c.itemconfig(dot, fill="#FF453A" if rec.recording else green if live else gray)
            for item, name in tabs:
                c.itemconfig(item, image=art[name + ("1" if name == ("replay", "rec", "video", "info")[tab[0]] else "0")])
            for item, kind, value in live_items:
                if kind == "check":
                    c.itemconfig(item, image=art["check1" if value() else "check0"])
                else:
                    c.itemconfig(item, text=value())
            if time.time() - last_log > 60 and rec.alive():
                last_log = time.time()
                log("fps=%.1f buffer=%.0fMB" % rec.ring.stats())
        finally:
            root.after(150, tick)

    def fade(alpha=0.0):
        root.attributes("-alpha", min(alpha, 1.0))
        if alpha < 1:
            root.after(16, fade, alpha + 0.1)

    def close():
        rec.closed = True
        hotkey.stop()
        if rec.recording:
            rec.notify = log
            rec.toggle_record(wait=True)
        rec.busy.acquire(timeout=15)
        rec.stop()
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", close)
    paint()
    fade()
    anim()
    try:
        error = check_ffmpeg() if FFMPEG else "Falta o ffmpeg.exe nesta pasta"
    except (OSError, subprocess.TimeoutExpired) as e:
        error = f"FFmpeg falhou: {e}"
    if error:
        c.itemconfig(status, text="Erro no FFmpeg")
        toast(error)
    else:
        tick()
    root.mainloop()

if __name__ == "__main__":
    main()
