"""Teste do buffer e do salvamento com vídeo sintético (não usa tela nem GPU)."""
import subprocess, sys, tempfile, threading, time
from pathlib import Path
import hyb_clipper as h

h.FFMPEG = sys.argv[1]
probe = Path(h.FFMPEG).with_name("ffprobe" + Path(h.FFMPEG).suffix)
probe = str(probe) if probe.exists() else "ffprobe"

def run(*cmd, **kw):
    return subprocess.run(cmd, capture_output=True, check=True, **kw).stdout

# taxa irregular e PIDs fora do padrão (o buffer precisa ler a PAT/PMT)
ts = run(h.FFMPEG, "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=1920x1080:r=60:d=40",
    "-f", "lavfi", "-i", "sine=r=48000:d=40", "-vf", "select=mod(n\\,7)", "-fps_mode", "passthrough",
    "-c:v", "libx264", "-preset", "ultrafast", "-bf", "0", "-g", "600", "-sc_threshold", "0",
    "-force_key_frames", "expr:gte(t,n_forced*0.5)", "-enc_time_base:v", "1/90000", "-c:a", "aac",
    "-muxdelay", "0", "-mpegts_start_pid", "0x200", "-mpegts_pmt_start_pid", "0x900",
    "-f", "mpegts", "pipe:1")
out = Path(tempfile.mkdtemp())
rec = h.Recorder({"pasta": str(out)})

def feed(data):
    for i in range(0, len(data), 65536):
        rec.ring.feed(data[i:i + 65536])

cut = len(ts) * 3 // 4
feed(ts[:cut])
saving = threading.Thread(target=lambda: print(rec.save()))
saving.start()  # salva enquanto o buffer continua recebendo
feed(ts[cut:])
saving.join()
print(rec.save())
_, seconds, frames = rec.ring.snapshot()
assert rec.ring.vpid == 0x200 and 15 <= seconds <= 15.52, (rec.ring.vpid, seconds)
counts = []
for clip in out.glob("*.mp4"):
    md5 = [l.split(",")[-1] for l in run(h.FFMPEG, "-v", "error", "-i", str(clip), "-map", "0:v",
           "-fps_mode", "passthrough", "-f", "framemd5", "-").decode().splitlines() if l[0] != "#"]
    d = dict(l.split(",")[:2] for l in run(probe, "-v", "error", "-show_entries",
             "stream=codec_type,duration", "-of", "csv=p=0", str(clip)).decode().split())
    print("quadros", len(md5), "distintos", len(set(md5)), "durações", d)
    assert len(md5) == len(set(md5)) and abs(float(d["video"]) - float(d["audio"])) < 0.5
    size = run(probe, "-v", "error", "-select_streams", "v", "-show_entries", "stream=width,height",
               "-of", "csv=p=0", str(clip)).decode().strip().rstrip(",")
    assert size == "1920,1080", size
    counts.append(len(md5))
assert len(counts) == 2 and frames in counts

# áudio que termina no meio não pode parar o vídeo (1 s de som, 3 s de imagem)
ring = h.Ring()
ring.feed(run(h.FFMPEG, "-v", "error", "-f", "s16le", "-ar", "48000", "-ac", "2", "-i", "pipe:0",
    "-filter_complex", "testsrc2=s=320x180:r=60:d=3,realtime[v]", "-map", "[v]", "-map", "0:a",
    "-c:v", "libx264", "-bf", "0", "-c:a", "aac", "-f", "mpegts", "pipe:1", input=bytes(192000)))
print("vídeo após o fim do áudio:", ring.snapshot()[2], "de 180 quadros")
assert ring.snapshot()[2] == 180

# alinhamento com o áudio: 1º quadro deve cair ~2 s depois do "início do áudio", sem perder o ritmo
t0 = time.time_ns() // 1000 - 2_000_000
txt = run(h.FFMPEG, "-v", "error", "-filter_complex",
    f"testsrc2=s=320x180:r=60:d=1,realtime,{h.align(t0)}[v]", "-map", "[v]", "-fps_mode", "passthrough",
    "-enc_time_base:v", "1/90000", "-c:v", "rawvideo", "-f", "framecrc", "-").decode()
pts = [int(l.split(",")[2]) for l in txt.splitlines() if l[0] != "#"]
steps = [b - a for a, b in zip(pts, pts[1:])]
print(f"1º quadro em {pts[0] / 90000:.2f} s · passos {min(steps)}–{max(steps)} (90 kHz)")
assert len(pts) == 60 and 1.9 < pts[0] / 90000 < 8 and 1400 < min(steps) <= max(steps) < 1600
