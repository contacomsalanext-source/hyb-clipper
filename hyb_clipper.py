"""HYB Clipper: replay de 15 s da janela do MSI App Player (FFmpeg gfxcapture + NVENC)."""
import collections, ctypes, json, os, queue, shutil, subprocess, sys, threading, time
import tkinter as tk
from ctypes import wintypes
from pathlib import Path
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
        cfg.update(json.loads(CFG.read_text("utf-8")))
    except (OSError, ValueError):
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

    def snapshot(self):
        """(pedaços, segundos, quadros). Só copia o bloco em aberto."""
        with self.lock:
            if self.start is None:
                return None
            blocks = [*self.gops, (bytes(self.cur), self.start, self.frames)]
            end, psi = self.end, list(self.psi.values())
        while len(blocks) > 1 and span(blocks[1][1], end) >= 15:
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

def gpu_usage():
    try:
        return subprocess.run(["nvidia-smi", "--query-gpu=utilization.gpu,utilization.encoder,memory.used",
                               "--format=csv,noheader"], capture_output=True, text=True, timeout=5,
                              stdin=subprocess.DEVNULL, creationflags=NOWIN).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return "indisponível"

def check_ffmpeg():
    """Testa de fato o filtro de captura e o NVENC; devolve o erro ou None."""
    def run(*a):
        return subprocess.run([FFMPEG, "-hide_banner", *a], capture_output=True,
                              text=True, timeout=20, stdin=subprocess.DEVNULL, creationflags=NOWIN)
    if "max_framerate" not in run("-h", "filter=gfxcapture").stdout:
        return "Este FFmpeg não tem gfxcapture (use 8.1+)"
    r = run("-v", "error", "-f", "lavfi", "-i", "color=s=640x360:d=0.2",
            "-c:v", "h264_nvenc", "-f", "null", "-")
    return None if r.returncode == 0 else "GPU NVIDIA/NVENC indisponível: atualize o driver"

class Recorder:
    def __init__(self, cfg):
        self.cfg, self.proc, self.audio, self.log = cfg, None, None, None
        self.ring, self.hwnd, self.busy = Ring(), None, threading.Lock()
        self.sound, self.error, self.starting, self.closed = "", "", False, False
        self.t0, self.pid = 0, 0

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
            self.audio = self.start_audio(pid)
            if not self.audio:
                self.t0 = time.time_ns() // 1000
            src = (f"gfxcapture=hwnd={self.hwnd}:max_framerate=60:capture_cursor=0:"
                   f"width=1920:height=1080:resize_mode=scale_aspect,{align(self.t0)}[v]")
            self.log = open(DATA / "ffmpeg.log", "a")
            cmd = [FFMPEG, "-hide_banner", "-loglevel", "warning", "-nostats"]
            if self.audio:
                cmd += ["-itsoffset", str(self.cfg.get("ajuste_audio_ms", 0) / 1000),
                        "-thread_queue_size", "512", "-f", "s16le", "-ar", "48000",
                        "-ac", "2", "-i", "pipe:0"]
            cmd += ["-filter_complex", src, "-map", "[v]"]
            if self.audio:
                cmd += ["-map", "0:a", "-c:a", "aac", "-b:a", "160k"]
            cmd += ["-c:v", "h264_nvenc", "-preset", "p3", "-rc", "vbr", "-cq", "21",
                    "-b:v", "20M", "-maxrate", "30M", "-bufsize", "30M", "-bf", "0",
                    "-g", "600", "-forced-idr", "1", "-force_key_frames", "expr:gte(t,n_forced*0.5)",
                    "-fps_mode", "passthrough", "-enc_time_base:v", "1/90000", "-muxdelay", "0",
                    "-flush_packets", "1", "-f", "mpegts", "pipe:1"]
            self.proc = subprocess.Popen(
                cmd, stdin=self.audio.stdout if self.audio else subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=self.log, creationflags=NOWIN)
            if self.audio:
                self.audio.stdout.close()
            threading.Thread(target=self.read, args=(self.proc,), daemon=True).start()
            self.error = ""
        except OSError as e:
            self.error = f"Falha ao iniciar: {e}"
        finally:
            self.starting = False
            if self.closed:
                self.stop()

    def read(self, proc):
        ring = None
        while data := proc.stdout.read1(65536):
            if ring is None:  # o buffer antigo só é trocado quando há imagem nova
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
        try:
            clip = self.ring.snapshot()
            if not clip:
                return "Replay ainda não disponível"
            chunks, seconds, frames = clip
            out = Path(self.cfg["pasta"])
            out.mkdir(parents=True, exist_ok=True)
            dest = out / f"HYB_{time.strftime('%Y%m%d_%H%M%S')}_{time.time_ns() % 1000000:06d}.mp4"
            part = dest.with_suffix(".part")
            p = subprocess.Popen([FFMPEG, "-v", "error", "-f", "mpegts", "-i", "pipe:0", "-c", "copy",
                                  "-movflags", "+faststart", "-f", "mp4", str(part)],
                                 stdin=subprocess.PIPE, creationflags=NOWIN)
            for chunk in chunks:
                p.stdin.write(chunk)
            p.stdin.close()
            if p.wait(60):
                return "Falha ao salvar"
            part.replace(dest)
            fps = (frames - 1) / seconds if seconds else 0
            return f"Salvo: {dest.name} · {seconds:.1f} s · {fps:.1f} fps capturados"
        except (OSError, subprocess.TimeoutExpired) as e:
            return f"Falha ao salvar: {e}"
        finally:
            if p and p.poll() is None:
                p.kill()
            if part:
                part.unlink(missing_ok=True)
            self.busy.release()

    def stop(self):
        if self.alive():
            try:
                if not self.audio:
                    self.proc.stdin.write(b"q")
                    self.proc.stdin.close()
                    self.proc.wait(3)
            except (OSError, subprocess.TimeoutExpired):
                pass
            if self.alive():
                self.proc.kill()
        if self.audio:
            self.audio.kill()
        self.proc = self.audio = None
        if self.log:
            self.log.close()

class Hotkey:
    def __init__(self, vk, events):
        self.ready, self.tid = threading.Event(), 0
        self.thread = threading.Thread(target=self.run, args=(vk, events), daemon=True)
        self.thread.start()
        self.ready.wait(2)

    def run(self, vk, events):
        W = wintypes
        M = ctypes.POINTER(W.MSG)
        register = win("user32", "RegisterHotKey", W.BOOL, W.HWND, ctypes.c_int, W.UINT, W.UINT)
        get = win("user32", "GetMessageW", W.BOOL, M, W.HWND, W.UINT, W.UINT)
        msg = W.MSG()
        # cria a fila de mensagens antes de stop() poder postar nela
        win("user32", "PeekMessageW", W.BOOL, M, W.HWND, W.UINT, W.UINT, W.UINT)(ctypes.byref(msg), None, 0, 0, 0)
        self.tid = win("kernel32", "GetCurrentThreadId", W.DWORD)()
        ok = register(None, 1, 0x4000, vk)
        self.ready.set()
        if not ok:
            events.put("Atalho em uso por outro programa")
            return
        while get(ctypes.byref(msg), None, 0, 0) > 0:
            if msg.message == 0x0312:
                events.put("save")
        win("user32", "UnregisterHotKey", W.BOOL, W.HWND, ctypes.c_int)(None, 1)

    def stop(self):
        if self.thread.is_alive():
            win("user32", "PostThreadMessageW", wintypes.BOOL, wintypes.DWORD, wintypes.UINT,
                wintypes.WPARAM, wintypes.LPARAM)(self.tid, 0x0012, 0, 0)
            self.thread.join(2)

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
        for part in Path(cfg["pasta"]).glob("HYB_*.part"):
            part.unlink()
    except OSError as e:
        log(e)
    rec = Recorder(cfg)
    bg, fg, gray = "#0d0d0d", "#f2f2f2", "#8a8a8a"
    root = tk.Tk()
    root.title("HYB Clipper 1.0-rc2")
    root.configure(bg=bg, padx=28, pady=22)
    root.resizable(False, False)

    def label(text, size, color):
        w = tk.Label(root, text=text, bg=bg, fg=color, font=("Segoe UI", size))
        w.pack(anchor="w", pady=2)
        return w

    def button(text, cmd):
        tk.Button(root, text=text, command=cmd, bg="#222", fg=fg, relief="flat",
                  activebackground="#444", activeforeground=fg).pack(fill="x", pady=3, ipady=4)

    label("HYB CLIPPER", 17, fg)
    status = label("Iniciando…", 11, fg)
    sound = label("Áudio: aguardando", 9, gray)
    info = label("1080p · até 60 fps · 15 s", 9, gray)
    folder = label(cfg["pasta"], 9, gray)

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
        def work():
            msg = rec.save()
            log(msg)
            events.put(msg)
        threading.Thread(target=work, daemon=True).start()

    button("Salvar replay · F9", save)
    button("Pasta dos clipes", choose)
    hotkey = Hotkey(KEYS["F9"], events)

    def tick():
        nonlocal last_start, last_log
        try:
            while not events.empty():
                e = events.get()
                if e == "save":
                    save()
                else:
                    info.config(text=e)
            if not rec.starting and time.time() - last_start > 3 and (not rec.alive() or rec.lost()):
                if rec.proc and rec.proc.poll():
                    msg = f"Captura falhou (código {rec.proc.poll()}): veja ffmpeg.log"
                    log(msg)
                    info.config(text=msg)
                rec.stop()
                last_start, rec.starting = time.time(), True
                threading.Thread(target=rec.start, daemon=True).start()
            if rec.error:
                text = rec.error
            elif not rec.alive():
                text = "○ MSI não encontrado, minimizado ou captura parada"
            elif time.time() - rec.ring.last < 3:
                text = f"● MSI (PID {rec.pid}) · {rec.ring.stats()[0]:.0f} fps · replay {rec.ring.seconds():.0f}/15 s"
            else:
                text = "○ MSI aberto · sem quadros novos"
            status.config(text=text)
            sound.config(text="Áudio: " + (rec.sound or "INDISPONÍVEL"))
            if time.time() - last_log > 60 and rec.alive():
                last_log = time.time()
                threading.Thread(target=lambda: log("fps=%.1f buffer=%.0fMB" % rec.ring.stats()
                                 + f" gpu,encoder,vram={gpu_usage()}"), daemon=True).start()
        finally:
            root.after(500, tick)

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
