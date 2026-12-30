"""HYB Clipper: replay de 15 s da janela do MSI App Player (FFmpeg gfxcapture + NVENC)."""
import collections, ctypes, json, os, queue, shutil, subprocess, sys, threading, time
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
    def __init__(self):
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
                        while len(self.gops) > 1 and span(self.gops[1][1], pts) >= 15:
                            self.gops.popleft()
                    self.cur, self.start, self.frames, a = bytearray(), pts, 0, i
                self.frames += 1
                self.end, self.last = pts, time.time()
            if self.start is not None:
                self.cur += data[a:size]

    def snapshot(self, limit=15):
        """(pedaços, segundos, quadros). Só copia o bloco em aberto."""
        with self.lock:
            if self.start is None:
                return None
            blocks = [*self.gops, (bytes(self.cur), self.start, self.frames)]
            end, psi = self.end, list(self.psi.values())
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
            return min(span(first, self.end), 15)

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
    r = run("-v", "error", "-f", "lavfi", "-i", "color=s=640x360:d=0.2",
            "-c:v", "h264_nvenc", "-f", "null", "-")
    return None if r.returncode == 0 else "GPU NVIDIA/NVENC indisponível: atualize o driver"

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

class Recorder:
    def __init__(self, cfg):
        self.cfg, self.proc, self.audio, self.log = cfg, None, None, None
        self.ring, self.hwnd, self.busy = Ring(), None, threading.Lock()
        self.sound, self.error, self.starting, self.closed = "", "", False, False
        self.t0, self.pid, self.audio_pid = 0, 0, 0
        self.pcm, self.pcm_lock, self.pcm_t = collections.deque(), threading.Lock(), 0
        self.prev = None  # buffer de antes do último reinício

    def read_audio(self, p, pcm):
        """Áudio fica na RAM, fora do FFmpeg: assim ele nunca segura o vídeo."""
        rest, size = b"", 0
        while data := p.stdout.read1(65536):
            data = rest + data
            n = len(data) & ~3
            data, rest = data[:n], data[n:]
            with self.pcm_lock:
                pcm.append(data)
                self.pcm_t = time.time()
                size += n
                while size - len(pcm[0]) >= 192000 * 40:
                    size -= len(pcm.popleft())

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
            if self.cfg.get("captura", "tela") == "janela":
                src = (f"gfxcapture=hwnd={self.hwnd}:max_framerate=60:capture_cursor=0:width=1920:height=1080:"
                       f"resize_mode=scale_aspect:scale_mode=bicubic,{CAP60}[v]")
            else:
                monitor = int(self.cfg.get("monitor", 0))
                src = f"ddagrab=output_idx={monitor}:draw_mouse=0:framerate=60:dup_frames=1"
                if monitor or screen_size() != (1920, 1080):
                    src += "," + SCALE
                src += "[v]"
            self.log = open(DATA / "ffmpeg.log", "a")
            cmd = [FFMPEG, "-hide_banner", "-loglevel", "warning", "-nostats",
                   "-filter_complex", src, "-map", "[v]",
                   "-c:v", "h264_nvenc", "-preset", "p4", "-tune", "hq", "-profile:v", "high", "-spatial_aq", "1",
                   "-rc", "vbr", "-cq", "19", "-delay", "0",
                   "-b:v", "30M", "-maxrate", "45M", "-bufsize", "60M", "-bf", "0",
                   "-g", "600", "-forced-idr", "1", "-force_key_frames", "expr:gte(t,n_forced*0.5)",
                   "-fps_mode", "cfr", "-r", "60", "-muxdelay", "0",
                   "-flush_packets", "1", "-f", "mpegts", "pipe:1"]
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
                    self.prev = self.ring
                ring = self.ring = Ring()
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
            clip = self.ring.snapshot()
            if not clip:
                return "Replay ainda não disponível"
            parts = [(self.ring, clip)]
            missing = 15 - clip[1]
            if missing > 0.5 and self.prev and time.time() - self.prev.last < 30:
                old = self.prev.snapshot(missing)
                if old:
                    parts.insert(0, (self.prev, old))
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
                        "-map", "0:v", "-map", "1:a", "-c:v", "copy", "-c:a", "aac", "-b:a", "160k"]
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

class Hotkey:
    """Lê a tecla direto: funciona com o jogo em foco e não bloqueia o MSI."""
    def __init__(self, vk, events):
        self.running = True
        threading.Thread(target=self.run, args=(vk, events), daemon=True).start()

    def run(self, vk, events):
        key = win("user32", "GetAsyncKeyState", ctypes.c_short, ctypes.c_int)
        was = False
        while self.running:
            down = bool(key(vk) & 0x8000)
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
    "bg": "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CPj4LhJRp+H1eiBJUru1VNslUHVdh9frYWkUEXU6gYD36mqhiqIIt9vNd46IOh2HwwGns31aqW0eqInWqRs2GyfiE1HnvfS/KlqoNpsNLpeT7xgRdVqS5IDd3vbzmto0UA3DgMNhZ98pEXV6LpfU5iP+7RCoDr5TRNTpORyONp+O2qaBKgiJdU2JiDp/oNo7d6AC4GAUEV0VBEHo3IFqs9napaOXiKg9AtXhsLdp+RRXdyYiYqASETFQiYgYqERExEAlImKgEhExUImIGKhERMRAJSJioBIRMVCJiIiBSkTEQCUiYqASETFQiYiIgUpExEAlImKgEhExUImIiIFKRMRAJSJioBIREQOViIiBSkTEQCUiYqASEREDlYiIgUpExEAlImKgEhERA5WIiIFKRMRAJSIiBioREQOViIiBSkTEQCUiIgYqEREDlYiIgUpERAxUIiIGKhERA5WIiIFKREQMVCIiBioREQOViIiBSkREDFQiIgYqEREDlYiIGKhERAxUIiIGKhERA5WIiBioREQMVCIiBioREQOViIgYqEREDFQiIgYqERExUImIGKhERAxUIiIGKhERMVCJiBioREQMVCIiBioRETFQiYgYqEREDFQiImKgEhExUImIGKhERAxUIiJioBIRMVCJiBioRETEQCUiYqASETFQiYgYqERExEAlImKgEhExUImIGKhERMRAJSJioBIRMVCJiIiBSkTEQCUiYqASETFQiYiIgUpExEAlImKgEhExUImIiIFKRMRAJSJioBIREQOViIiBSkTEQCUiYqASEREDlYiIgUpExEAlImKg8hAQETFQiYi+uYFqGAZUVeNRJaJOz8wrQRA6b6DqusF3ioiumlDt5C1Uhe8SEXV6iqJC1/XOG6iCICAeZ6AS0dUQqErnbqEKgtAuqU9E1NZisXib9p+2eaACgKZpiMXifLeIqNPSNA2Konb+QBUEAZFIlO8YEXVa4XCkzS/32y1Q43EFshzju0ZEnbJ1Go3G2rx12i6BaoZqKBRulzMAEdHXEQpF2i2b2i1QFUVFKBTmu0dEnUYsFkckEm2X1mm7BSoA2Gw2hMNRDlARUSe51NcRDNbDZmu/GfftOpdfEAQEg/VQVZXvJhFdMYZhoLa2rt1LOtt9cRRd11FdHYSiMFSJ6MqEaSKDlHa71O+wQBUEAbquo6YmiHicl/9E1JGX+Rqqq4OIx9s/TDskUM1QNc8SoVCE7zIRtTtZjqGqqhaKosBmEzrkMe0d+QIFQUB9fQjxeBw+nweSJPFdJ6I2paoawuEwotEYAKFDWqZWxp05U9HhxaJmDZjTKcHrdTNYiagNglRFOByFLMdgGEaHBukVaaE2bqkCiZqwWCwOh8MOSZLgcNjhcDhgswlX5GAQ0dXBMAxrgWhFURCLxRsWZjKuaH7Yr+RBMV+0oqiIx1UIQqJ+VRAAu93OTw0RtUjTNOi6AV3XYRiAICTypKP6SjtloDYOVvOEkjjzgBMCiOgicuOr7OgM7J35YBERXU246ykREQOViIiBSkTEQCUiIgYqEREDlYiIgUpExEAlIiIGKhERA5WIiIFKREQMVCIiBioREQOViIiBSkREDFQiIgYqEREDlYiIgUpERAxUIiIGKhERA5WIiBioREQMVCIiBioREQOViIgYqEREDFQiIgYqEREDlYiIGKhERAxUIiIGKhERMVCJiBioREQMVCIiBioRETFQiYgYqEREDFQiImKgEhExUImIGKhERAxUIiJioBIRMVCJiBioREQMVCIiYqASETFQiYgYqERExEAlImKgEhExUImIGKhERMRAJSJioBIRMVCJiBioRETEQCUiYqASETFQiYiIgUpExEAlImKgEhExUImIiIFKRMRAJSJioBIRMVCJiIiBSkTEQCUiYqASEREDlYiIgUpExEAlImKgEhERA5WIiIFKRMRAJSIiBioREQOViIiBSkTEQCUiIgYqEREDlYiIgUpExEAlIiIGKhERA5WIiIFKREQMVCIiBioREQOViIiBSkREDFQiIgYqEREDlYiIgUpERAxUIiIGKhERA5WIiBioREQMVCIiBioREQOViIgYqEREDFQiIgYqEREDlYeAiIiBSkTEQCUiYqASEREDlYiIgUpExEAlImKgEhERA5WIiIFKRMRAJSIiBioREQOViIiBSkTEQCUiIgYqEREDlYiIgUpExEAlIiIGKhERA5WIiIFKREQMVCIiBioREQOViIiBSkREDFQiIgYqEREDlYiIgUpERAxUIiIGKhERA5WIiBioREQMVCIiBioREQOViIgYqEREDFQiIgYqERExUImIGKhERAxUIiIGKhERMVCJiBioREQMVCIiBioRETFQiYgYqEREDFQiImKgEhExUImIGKhERAxUIiJioBIRMVCJiBioREQMVCIiYqASETFQiYgYqERExEAlImKgEhExUImIGKhERMRAJSJioBIRMVCJiBioRETEQCUiYqASETFQiYiIgUpExEAlImKgEhExUImIiIFKRMRAJSJioBIREQOViIiBSkTEQCUiYqASEREDlYiIgUpExEAlImKgEhERA5WIiIFKRMRAJSIiBioREQOViIiBSkTEQCUiIgYqEVEH+v8Cf3K8jvMemQAAAABJRU5ErkJggg==",
    "save": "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",
    "folder": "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Bg8+eD833/xTbDYbNTU13HXXdNasySEhIZ4uXboGEiSbmpro2LEjr7/+N+bPn8/vfvc0c+c+SkxMDA8//BB33vlLLMsMmqFrzscqKCjg9tunsG/fPpKSkujSpTMuVyiWdeIgUVtbS0NDA/HxHbAsi6amJpxOJ7GxMQGBOXLkCEoJ8fHxHD9+3Bf4dhAbG0td3VFM0+T+++/HMAxeemkFq1evpqmpiWHDhrF06e9JSUlpEReqqqrC5QolOrr5GqZpEhnpJjLSHRCoU2GazekWdrs9IGQJCfEoJdTV1dHU5CEkJITCwiIOHvw0EKi//vrr6dGjeWntsmXLmD9/Pq+99jeWLPk9hmEwadIkFi5cgMvl0qKlBevSw2az0dTURLduXVm9etUJlpBSilWrVrFixUssX76c2267DYBp035JcXExDocDj8dD586p/P3vr2OaJnv25HP77ZN59NHHmDDhJlwuVyAVwe9mL1r0FNu2bWPDhvX0798PgPT0jBMSfQFiYmJwu93s27cPm83mc8eguLgEp9OJ1+slOTkZpQwKCgoCll15eQUHDx7kyisHYxgGdXU13HHHNB588AEqKip55ZVXuPfee3j22ed4/PHHAukO/omXY8fqKCkpplevNOx2O7t27Wbbtm3ccMP12O0OTrW5iMMRQnl5OYcPHyYpKRGAPXv2oJSduLg47HY7x47VMWnSRKZNmxp4X0NDI6GhzcvGQkNdLFr0JNnZizlw4ACPPz6PJUsWM27ctYwZM+aingy6oPuMboLzL1r++I1lWZim2SKnyu8Z19cf49NPP+P5558nJycHt9uN0+mkqKiIlJTOTJx4C6WlpRiGQVNTE9HR0bhcTgzDwG53UFq6n02bNvtylOwopaitraG0tJRZsx7hwIGDATHyu5KWZRETE8Po0aPZuHEDc+bM5aOPPuLee++juLiYiIgI6urquOKKK8jKymLJkt/z8ssvk5eXx91330NFxSEmTpwIwH//990kJibzxhtv0NjYGLi/hIQE3/UIzPpdd90PiY9PYObMWaxb9x7vv7+eCRN+yrRpdwTqH5zD1TqL3z8QTJ8+nY0bN/LCCy/w3HPP069fX7p3706PHj0YNuxqHnlkDitXrmTnzl089NBM4uLiyMnJwTRNhgzJon//gXz88cdAc0qFwxFCTEystq4ullnC6upq6dUrXRISOn2jWcLY2PayadOmS2KWMCkpRQYPvrLNcyzLkqqqKrnxxh9LWFiExMV1kHHjfig//vFPJCIiUvbv3y+WZckTT8yX+PiOEhMTJ5GR0dK79xXy9tvvBMqZN+8JiYqKFVDy7rvrpKioSHr3zpCIiEhJSOgkt912u2Rm9pUBAwa1qINpmmJZlpSVlcm1146VsLBwCQlxyZQpU2X8+JskMjJaDh1qniUsLCyU0aOvkfBwt0RERErHjony5JOLAvexa9duycoaLm53lMTGtpfo6Fi58867pK6urs1ZwrVrc6VXr3QJD3dLu3YRkpbWW9auXSsiImvW5AggTz65SEREHnpopgCydWueiIiMGDFSMjL6yOzZcyQqKkaczlDJzOwrH374YeDeioqKZdSo0eJ2R0l0dKzExMTJjBn3ydGjR0VEZOXKldKjx/ckKipGYmLipFOnJMnOXtKijprvnnOa6V5bW8vgwVdRU1PztWcL7XY7NTU1rFmzmsGDB1/UprdpmmzdmofT6aRPn8yTtivA9u078Hg8DBw4gM8++4ySkhIGDRqE0+kEmhNQi4tLcLmcpKWl4XQ6W7x/795PqK6uonv37sTGxlJfX8/u3bsJD4+gV680duzYgWma9O3b96R12LFjBwAZGRkUFhZSXl7OoEGDcTi+iizk5xdw9OhRLrusayBgHlzG7t27qa2tJSkpiZSUlFN+nxobGykoKMCyhLS0ywkNDQ3sBLJ9+3a6d+9BUlIipaWlHDhwgL59++F2R3DNNf/J/v372bs3n5KSEiorvyQ9vTdhYWEnLNouKCigurqalJQUEhMTW1z/2LFj5OcXYJom3bt3IyYmRls45zvae64WP/sX7M6YcR+LF2eTnJx82uBoawzDoKKigj59+pCbmxNwUS5l8/tMkhTbylAPfq2txMxT/X+6OrR1/unqcLLjzUmg6qzv6VSMHDmakpISdu3aQbt27c6qPmd6XPNvHnT3f5Bz5symvLyCt95666wtLBEhMzOT7OzFgSUpF/sX5HQ7KQQvJfG3s399nN/yDI6D+QUguDz/Fiz+DPLgvCf/ucHlt1UH/1rBU9XBX8+2lrX46+h/nG73iODzW8epgnO2gu/Nf05cXBzHjtVjGEaLrWda1ye4vm3FwYLrq5fpXGQWVmu2bdtOfX0dNpvB6beLV/gXQQ8aNDDgTurApubrcOzYMUSkhXWl0YJ1Uivpm7px2vTWaDRtyYsSkUKaf7/+q31ezgHBW5ecrWupLSvN+R40NRcmdqD02xAsbSFpzpvboIXqYqXeBrzrH5h0e2g0mgsQ/zKIzTZgPV/9FLRGo9FccF6+z/t7T4mIE8gDevkOaOHSaDQXklgBNAF9bUqpJuDXfJVboNFoNBeSO6iAV5RSBcq3iZ8d2EXzz9ZrK0uj0Vwo1pUFmEA6UGgDbEopDzDfp2SWbieNRnMBYAIG8Bel1D7AUAAi4k9H/yvwI8CL3itLo9Gcf1ewFBgEHAHEL1j+xJUo4F9AlyB102g0mu9arPAJ1pVKqY9ExKaUsmwASilpflJVwHigyidWXt12Go3mO3YDFc1x9Kk+sTKUUhYEBdeVUpbvQB4wBvjC5xZ60bOHGo3m20V8WmP4RGuKUuqPImJXSgX27m4xG6iUMn2itRXoB+T6REtp4dJoNN+SUPmtKjtQCAwPEqsWXt4J6QtBovWFUuoaYA5QGSRcFl+lyms0Gs3XwQoSKgM4DjxPc8xqk0+DTghJnXSVqD8Qr5QSEekATAOmAIm6rTUazTmiHvgz8JRSao9Pe2z+mNUZC1aQcAXMMhHpCFwHXA38B9DpTMvRaDTa/fM9HwU+BN4DVgUJlQFYvknANvl/aQybVkp1RIAAAAAASUVORK5CYII=",
    "on": "iVBORw0KGgoAAAANSUhEUgAAAAwAAAAMCAYAAABWdVznAAABRElEQVR42pXRP0ubURzF8XN+916TZ6n4aBGx0DEUcRK6hHZzF6GLm5NOTr4Mh+LWyakZOnWum5IxIAQRX0GgmAiCPIn3z3FwyZLBz/zlLIcQCEI7v3ZC3v5ySvJAWVsAQMdbST03vDsbHA0iBBIAtq8PVpx3f33lv+dpgmIBADAYXNsjNekqp7w3/NZ75Kc/P6q1jdalX2l146RJBBz4NgRJAnKoK58eZ/2H0WzXr260TvyH0I2TJpIMmEeSgI+TJoblVncVODGqHOZpKiQcFiDh8jQVqhx6mHX0UgAQi9H0UgCzjuGdDKXcc8kKoLI4U+GSFZRyb6JduLY3CXlhLmTX9ibahY1Hs/P0FPuhroKkBElzpSSlUFchPcX+eDQ7f/dxDgL/fx42m1/D71zXDcF1CB9BguRtifmnG94d3+z/e4bAV+XXqXEypHYOAAAAAElFTkSuQmCC",
    "off": "iVBORw0KGgoAAAANSUhEUgAAAAwAAAAMCAYAAABWdVznAAABSklEQVR42pXRrW7bABiF4XM+/8RJlSyONI21pFLA7mDRwsYKpsGwogwV7TIGprKgohYEDZSNbcolFFQbygXEVqPajmN/ZyCkpJv64FeHHEoiSS0Wi+j4+PQLwJm7vwUAM7sDdLNe//k6n8/3kkgAuL39lQZB873b7U6rqkLT7AEAYRghSRKUZfmzbcOPZ2fvMy6Xy26vl/4YDoeTzWbTkAzIw5AO2tFoFOZ5viqK7EPY6w0v+v3BJMuyvZlFeIIHYZZl+8Hg1QTQhUk83+0qJxngGSSD3a5yieehGcd1XeM/rK5rmHFseCFz130cxw7A/9F5HMfurnsjddXpJCapfa6W1HY6iZG6sqLIL7fbh1WappG7N5L0JJS7N2maRtvtw6oo8ssXHxdI4nh8Uk6n766PjvolgDcAXpMEibumqb+t178/z2afHiXxL43ntVBozR9gAAAAAElFTkSuQmCC",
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

def main():
    if "--autoteste" in sys.argv:  # usado pelo compilador
        tk.Tk().destroy()
        missing = [n for n in ("ffmpeg.exe", "hyb_audio.exe") if not (APP / n).exists()]
        if missing:
            log(f"autoteste: faltam {missing}")
        sys.exit(1 if missing else 0)
    win("kernel32", "CreateMutexW", wintypes.HANDLE, ctypes.c_void_p, wintypes.BOOL,
        wintypes.LPCWSTR)(None, False, "HYBClipper")
    if ctypes.get_last_error() == 183:  # já aberto
        return
    kill_children_on_exit()
    DATA.mkdir(parents=True, exist_ok=True)
    cfg, events, last_start, last_log = load(), queue.Queue(), 0, 0
    try:  # logs novos a cada abertura; apaga salvamentos interrompidos
        (DATA / "ffmpeg.log").write_text("")
        for part in [*Path(cfg["pasta"]).glob("HYB_*.part"), *Path(cfg["pasta"]).glob("HYB_*.pcm"), *Path(cfg["pasta"]).glob("HYB_*.ts"), *Path(cfg["pasta"]).glob("HYB_*.lst")]:
            part.unlink()
    except OSError as e:
        log(e)
    rec = Recorder(cfg)
    root = tk.Tk()
    root.title("HYB Clipper 1.0-rc9")
    root.resizable(False, False)
    art = {name: tk.PhotoImage(data=data) for name, data in IMG.items()}
    root.iconphoto(True, art["logo"])
    c = tk.Canvas(root, width=340, height=432, highlightthickness=0, bg="#E8E8EB")
    c.pack()
    c.create_image(0, 0, image=art["bg"], anchor="nw")

    def text(x, y, value="", size=12, color="#76767E", bold=False, width=260):
        item = c.create_text(x, y, text=value, anchor="w", fill=color, width=width,
                             font=("Segoe UI", -size, "bold" if bold else "normal"))
        return SimpleNamespace(config=lambda text: c.itemconfig(item, text=text))

    dot = c.create_image(40, 108, image=art["off"])
    status = text(56, 108, "Iniciando…", 14, "#1C1C1E", True, 250)
    sound = text(38, 148, "Áudio: aguardando")
    buffered = text(38, 176, "Replay: 0 de 15 s")
    c.create_line(40, 200, 300, 200, width=8, capstyle="round", fill="#E8E8EB")
    bar = c.create_line(40, 200, 40, 200, width=8, capstyle="round", fill="#1C1C1E", state="hidden")
    info = text(24, 376, "Captura da tela · até 60 fps", 11, width=292)
    folder = text(24, 404, cfg["pasta"], 11, width=292)

    def persist():
        try:
            CFG.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), "utf-8")
        except OSError as e:
            info.config(text=f"Configuração não salva: {e}")

    def choose():
        path = filedialog.askdirectory(initialdir=cfg["pasta"])
        if path:
            cfg["pasta"] = path
            folder.config(text=path)
            persist()

    def save():
        info.config(text="Salvando…")

        def work():
            msg = rec.save()
            log(msg)
            if msg.startswith("Salvo"):
                beep()
            events.put(msg)
        threading.Thread(target=work, daemon=True).start()

    minimize = frameless(root, 340, 432)

    def press(event):
        if event.y < 68 and 268 <= event.x < 296:
            minimize()
        elif event.y < 68 and event.x >= 296:
            close()
        else:
            drag[:] = [event.x, event.y] if event.y < 68 else [None, None]

    def move(event):
        if drag[0] is not None:
            root.geometry(f"+{event.x_root - drag[0]}+{event.y_root - drag[1]}")

    drag = [None, None]
    c.bind("<ButtonPress-1>", press)
    c.bind("<B1-Motion>", move)
    for name, y, action in (("save", 240, save), ("folder", 304, choose)):
        c.create_image(20, y, image=art[name], anchor="nw", tags=name)
        c.tag_bind(name, "<Button-1>", lambda _, run=action: run())
        c.tag_bind(name, "<Enter>", lambda _: c.config(cursor="hand2"))
        c.tag_bind(name, "<Leave>", lambda _: c.config(cursor=""))
    hotkey = Hotkey(0x70, events)  # 0x70 = F1
    failed = [0]

    def tick():
        nonlocal last_start, last_log
        try:
            while not events.empty():
                e = events.get()
                if e == "save":
                    save()
                else:
                    info.config(text=e)
            if not rec.starting and time.time() - last_start > 1 and (not rec.alive() or rec.lost()):
                if rec.proc and rec.proc.poll():
                    msg = f"Captura falhou (código {rec.proc.poll()}): veja ffmpeg.log"
                    log(msg)
                    log("ffmpeg: " + ffmpeg_tail())
                    info.config(text="A captura reiniciou; o replay foi mantido.")
                    failed[0] = time.time()
                rec.stop(keep_audio=True)
                last_start, rec.starting = time.time(), True
                threading.Thread(target=rec.start, daemon=True).start()
            if rec.error:
                text = rec.error
            elif not rec.alive():
                text = "Procurando o MSI App Player…"
            elif time.time() - rec.ring.last < 3:
                text = f"Capturando · {rec.ring.stats()[0]:.0f} fps"
            else:
                text = "Aguardando imagem"
            status.config(text=text)
            if failed[0] and time.time() - failed[0] > 8 and text.startswith("Capturando"):
                failed[0] = 0
                info.config(text="Captura da tela · até 60 fps")
            secs = rec.ring.seconds()
            buffered.config(text=f"Replay: {secs:.0f} de 15 s")
            c.coords(bar, 40, 200, 40 + 260 * secs / 15, 200)
            c.itemconfig(bar, state="normal" if secs >= 0.5 else "hidden")
            c.itemconfig(dot, image=art["on" if text.startswith("Capturando") else "off"])
            sound.config(text="Áudio: " + (rec.sound or "INDISPONÍVEL"))
            if time.time() - last_log > 60 and rec.alive():
                last_log = time.time()
                threading.Thread(target=lambda: log("fps=%.1f buffer=%.0fMB" % rec.ring.stats()), daemon=True).start()
        finally:
            root.after(150, tick)

    def close():
        rec.closed = True
        hotkey.stop()
        rec.busy.acquire(timeout=15)  # deixa um salvamento terminar
        rec.stop()
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", close)
    try:
        error = check_ffmpeg() if FFMPEG else "Falta o ffmpeg.exe nesta pasta"
    except (OSError, subprocess.TimeoutExpired) as e:
        error = f"FFmpeg falhou: {e}"
    if error:
        status.config(text=error)
    else:
        tick()
    root.mainloop()

if __name__ == "__main__":
    main()
