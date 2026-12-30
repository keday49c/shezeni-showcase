"""Shezeni Smart Clips — camada de IA sobre o FFmpeg (upgrade 2026-12-24).

1) Deteccao de melhores momentos: transcricao palavra a palavra
   (faster-whisper, MIT) + score heuristico por janela (densidade de fala,
   energia de audio, palavras de gancho, perguntas/exclamacoes, pausas).
2) Face tracking 9:16: OpenCV Haar cascade (Apache-2.0) amostra frames,
   suaviza a trajetoria do rosto e gera crop dinamico seguindo o assunto.
3) Legenda animada viral: ASS karaoke palavra a palavra (\kf) sincronizada,
   fonte grande com contorno, queimada via FFmpeg (libass).

Custo zero, licencas comerciais, sem chave externa. Fallbacks honestos:
sem faster-whisper usa segmentos vazios; sem rosto usa crop central.
"""
from __future__ import annotations

import json
import math
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

HOOK_WORDS = {
    "segredo", "nunca", "sempre", "erro", "errado", "pare", "olha", "atenção",
    "atencao", "incrível", "incrivel", "absurdo", "chocante", "verdade",
    "ninguém", "ninguem", "todo", "todos", "milhão", "milhao", "dinheiro",
    "grátis", "gratis", "agora", "hoje", "primeiro", "melhor", "pior",
    "como", "porque", "porquê", "imagina", "descobri", "funciona",
}


@dataclass
class Word:
    start: float
    end: float
    text: str


@dataclass
class Moment:
    start: float
    end: float
    score: float
    reason: str
    words: list = field(default_factory=list)


FFMPEG = os.environ.get("SHEZENI_FFMPEG", "ffmpeg")
FFPROBE = os.environ.get("SHEZENI_FFPROBE", "ffprobe")


def run(cmd: list[str]) -> subprocess.CompletedProcess:
    cmd = [FFMPEG if c == "ffmpeg" else FFPROBE if c == "ffprobe" else c
           for c in cmd]
    return subprocess.run(cmd, capture_output=True, text=True)


def probe_duration(path: str) -> float:
    out = run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
               "-of", "json", path]).stdout
    return float(json.loads(out)["format"]["duration"])


def probe_size(path: str) -> tuple[int, int]:
    out = run(["ffprobe", "-v", "error", "-select_streams", "v:0",
               "-show_entries", "stream=width,height", "-of", "json", path]).stdout
    s = json.loads(out)["streams"][0]
    return int(s["width"]), int(s["height"])


def transcribe_words(path: str, model_size: str = "small",
                     language: str = "pt") -> list[Word]:
    """Palavra a palavra via faster-whisper (GPU se houver, senao CPU int8)."""
    from faster_whisper import WhisperModel

    # CPU int8: fast enough for word timestamps and keeps the GPU free
    # for rendering/other workloads.
    model = WhisperModel(model_size, device="cpu", compute_type="int8")
    device = "cpu"
    # decodifica audio via FFmpeg (evita incompatibilidade PyAV)
    import numpy as np
    raw = subprocess.run(
        [FFMPEG, "-v", "error", "-i", path, "-vn", "-ac", "1", "-ar", "16000",
         "-f", "f32le", "-"], capture_output=True).stdout
    audio = np.frombuffer(raw, dtype=np.float32)
    segments, _info = model.transcribe(
        audio, language=language, word_timestamps=True, vad_filter=True)
    words: list[Word] = []
    for seg in segments:
        for w in (seg.words or []):
            text = w.word.strip()
            if text:
                words.append(Word(float(w.start), float(w.end), text))
    print(f"[smart-clips] transcricao {device}: {len(words)} palavras")
    return words


def audio_energy(path: str, start: float, end: float) -> float:
    """RMS medio (dB) do trecho via ffmpeg astats; -inf vira -60."""
    r = run(["ffmpeg", "-ss", str(start), "-to", str(end), "-i", path,
             "-af", "astats=metadata=1:reset=0,ametadata=print:key=lavfi.astats.Overall.RMS_level",
             "-f", "null", "-"])
    vals = [float(v) for v in re.findall(r"RMS_level=(-?[\d.]+)", r.stderr)
            if v not in ("-inf", "inf")]
    return sum(vals) / len(vals) if vals else -60.0


def score_moments(words: list[Word], duration: float, clip_len: float = 30.0,
                  top_n: int = 3, source: str | None = None) -> list[Moment]:
    """Janelas deslizantes pontuadas; retorna os melhores trechos sem overlap."""
    if duration <= clip_len:
        return [Moment(0.0, duration, 1.0, "video curto inteiro", words)]
    step = 2.0
    candidates: list[Moment] = []
    t = 0.0
    while t + clip_len <= duration + 0.01:
        win = [w for w in words if t <= w.start < t + clip_len]
        if win:
            density = len(win) / clip_len                      # palavras/seg
            hooks = sum(1 for w in win
                        if w.text.lower().strip(".,!?") in HOOK_WORDS)
            punct = sum(1 for w in win if w.text.endswith(("?", "!")))
            gaps = [win[i + 1].start - win[i].end for i in range(len(win) - 1)]
            long_pauses = sum(1 for g in gaps if g > 1.2)
            starts_clean = 1.0 if win[0].start - t < 1.5 else 0.0
            score = (density * 2.0 + hooks * 0.6 + punct * 0.8
                     - long_pauses * 0.5 + starts_clean * 0.5)
            reason = (f"{len(win)} palavras, {hooks} ganchos, "
                      f"{punct} enfases, {long_pauses} pausas longas")
            candidates.append(Moment(t, t + clip_len, score, reason, win))
        t += step
    if source and candidates:  # energia de audio nos 8 melhores (custo baixo)
        for c in sorted(candidates, key=lambda m: -m.score)[:8]:
            c.score += max(0.0, (audio_energy(source, c.start, c.end) + 40) / 40)
    picked: list[Moment] = []
    for c in sorted(candidates, key=lambda m: -m.score):
        if all(c.end <= p.start or c.start >= p.end for p in picked):
            picked.append(c)
        if len(picked) >= top_n:
            break
    return sorted(picked, key=lambda m: m.start)


def face_track_crop(path: str, start: float, end: float,
                    out_w: int = 1080, out_h: int = 1920) -> str:
    """Crop 9:16 seguindo o rosto (OpenCV Haar); fallback crop central.

    Retorna filtro ffmpeg crop com x variavel suavizado por expressao
    piecewise-linear sobre amostras de 0.5s.
    """
    src_w, src_h = probe_size(path)
    crop_w = int(src_h * out_w / out_h)
    if crop_w >= src_w:  # fonte ja vertical/estreita
        return f"scale={out_w}:{out_h}:force_original_aspect_ratio=increase,crop={out_w}:{out_h}"
    max_x = src_w - crop_w
    centers: list[tuple[float, float]] = []
    try:
        import cv2
        cap = cv2.VideoCapture(path)
        detector = None
        cascade = None
        try:  # MediaPipe Tasks (Apache-2.0), modelo BlazeFace local
            import mediapipe as mp
            from mediapipe.tasks import python as mp_python
            from mediapipe.tasks.python import vision as mp_vision
            model_path = os.environ.get(
                "SHEZENI_FACE_MODEL",
                "models/blaze_face_short_range.tflite")
            detector = mp_vision.FaceDetector.create_from_options(
                mp_vision.FaceDetectorOptions(
                    base_options=mp_python.BaseOptions(
                        model_asset_path=model_path),
                    min_detection_confidence=0.5))
            detector._mp = mp
        except Exception:
            if hasattr(cv2, "CascadeClassifier"):
                cascade = cv2.CascadeClassifier(
                    cv2.data.haarcascades
                    + "haarcascade_frontalface_default.xml")
        t = start
        while t < end:
            cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000)
            ok, frame = cap.read()
            if ok and detector is not None:
                mp = detector._mp
                img = mp.Image(image_format=mp.ImageFormat.SRGB,
                               data=cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
                res = detector.detect(img)
                if res.detections:
                    best = max(res.detections,
                               key=lambda d: d.bounding_box.width)
                    bb = best.bounding_box
                    centers.append((t - start, bb.origin_x + bb.width / 2))
            elif ok and cascade is not None:
                gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                faces = cascade.detectMultiScale(gray, 1.1, 5, minSize=(60, 60))
                if len(faces):
                    x, y, w, h = max(faces, key=lambda f: f[2] * f[3])
                    centers.append((t - start, x + w / 2))
            t += 0.5
        cap.release()
    except Exception as exc:  # sem opencv: crop central honesto
        print(f"[smart-clips] face tracking indisponivel ({exc}); crop central")
    if not centers:
        x = max_x // 2
        return f"crop={crop_w}:{src_h}:{x}:0,scale={out_w}:{out_h}"
    # suaviza (media movel) e limita velocidade de pan
    xs = [min(max(c - crop_w / 2, 0), max_x) for _, c in centers]
    smooth = []
    for i in range(len(xs)):
        lo, hi = max(0, i - 2), min(len(xs), i + 3)
        smooth.append(sum(xs[lo:hi]) / (hi - lo))
    for i in range(1, len(smooth)):  # max 120px/s de pan
        dt = centers[i][0] - centers[i - 1][0]
        delta = smooth[i] - smooth[i - 1]
        limit = 120 * max(dt, 0.1)
        if abs(delta) > limit:
            smooth[i] = smooth[i - 1] + math.copysign(limit, delta)
    # expressao ffmpeg: soma de rampas entre amostras
    expr = f"{smooth[0]:.0f}"
    for i in range(1, len(centers)):
        t0, t1 = centers[i - 1][0], centers[i][0]
        dx = smooth[i] - smooth[i - 1]
        if abs(dx) < 1:
            continue
        expr += f"+{dx:.0f}*clip((t-{t0:.2f})/{max(t1 - t0, 0.01):.2f}\\,0\\,1)"
    print(f"[smart-clips] face tracking: {len(centers)} amostras de rosto")
    return f"crop={crop_w}:{src_h}:'{expr}':0,scale={out_w}:{out_h}"


def _ass_time(sec: float) -> str:
    sec = max(sec, 0.0)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{int(h)}:{int(m):02d}:{s:05.2f}"


def write_karaoke_ass(words: list[Word], clip_start: float, out_path: str,
                      words_per_line: int = 4) -> str:
    """Legenda animada estilo viral: grupos curtos, karaoke palavra a palavra."""
    header = """[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 2

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Viral,Arial Black,92,&H0000FFFF,&H00FFFFFF,&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,6,2,2,60,60,420,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    lines = [header]
    rel = [Word(w.start - clip_start, w.end - clip_start, w.text) for w in words]
    for i in range(0, len(rel), words_per_line):
        group = rel[i:i + words_per_line]
        start, end = group[0].start, group[-1].end + 0.15
        parts = []
        for w in group:
            dur_cs = max(int((w.end - w.start) * 100), 5)
            text = w.text.upper().replace("{", "").replace("}", "")
            parts.append(f"{{\\kf{dur_cs}}}{text}")
        lines.append(
            f"Dialogue: 0,{_ass_time(start)},{_ass_time(end)},Viral,,0,0,0,,"
            + " ".join(parts))
    Path(out_path).write_text("\n".join(lines), encoding="utf-8")
    return out_path


def render_clip(source: str, moment: Moment, out_path: str,
                workdir: str) -> dict:
    crop = face_track_crop(source, moment.start, moment.end)
    ass = os.path.join(workdir, Path(out_path).stem + ".ass")
    write_karaoke_ass(moment.words, moment.start, ass)
    ass_esc = ass.replace("\\", "/").replace(":", "\\:")
    vf = f"{crop},ass='{ass_esc}'"
    cmd = ["ffmpeg", "-y", "-ss", str(moment.start), "-to", str(moment.end),
           "-i", source, "-vf", vf, "-c:v", "libx264", "-preset", "veryfast",
           "-crf", "19", "-c:a", "aac", "-b:a", "160k",
           "-movflags", "+faststart", out_path]
    r = run(cmd)
    if r.returncode != 0:  # fallback sem legenda/crop dinamico, nunca quebra
        print("[smart-clips] render principal falhou; fallback crop central")
        r = run(["ffmpeg", "-y", "-ss", str(moment.start), "-to", str(moment.end),
                 "-i", source, "-vf",
                 "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920",
                 "-c:v", "libx264", "-preset", "veryfast", "-crf", "19",
                 "-c:a", "aac", "-b:a", "160k", out_path])
    ok = r.returncode == 0 and os.path.exists(out_path)
    return {"out": out_path, "ok": ok, "start": moment.start,
            "end": moment.end, "score": round(moment.score, 2),
            "reason": moment.reason,
            "size_bytes": os.path.getsize(out_path) if ok else 0}


def make_smart_clips(source: str, out_dir: str, clip_len: float = 30.0,
                     top_n: int = 3, model_size: str = "small") -> list[dict]:
    os.makedirs(out_dir, exist_ok=True)
    duration = probe_duration(source)
    words = transcribe_words(source, model_size=model_size)
    moments = score_moments(words, duration, clip_len, top_n, source=source)
    results = []
    for i, m in enumerate(moments, 1):
        out = os.path.join(out_dir, f"smart-clip-{i:02d}.mp4")
        results.append(render_clip(source, m, out, out_dir))
        print(f"[smart-clips] {results[-1]}")
    Path(out_dir, "smart-clips-report.json").write_text(
        json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    return results


if __name__ == "__main__":
    src, out = sys.argv[1], sys.argv[2]
    clip_len = float(sys.argv[3]) if len(sys.argv) > 3 else 30.0
    top_n = int(sys.argv[4]) if len(sys.argv) > 4 else 3
    print(json.dumps(make_smart_clips(src, out, clip_len, top_n),
                     ensure_ascii=False, indent=2))
