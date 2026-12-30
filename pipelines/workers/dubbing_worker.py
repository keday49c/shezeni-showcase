"""Dubbing / voice-translation pipeline (local material only, rights gate).

Flow: local video/audio + captions (SRT) -> translated captions -> local TTS
per segment -> time-fit (atempo) -> mix (optional ducked original) -> mux
9:16 video with soft subtitles (+ optional burn) -> manifest/probe/sha256.

Honesty rules:
- No fake translation: target text must come from `translated_srt_path`,
  `segments`, same-language captions, or a locally installed Argos Translate
  package. Otherwise NeedsInputError (dead-letter, human supplies text).
- No fake voice: TTS engines are local only (Piper / espeak-ng / Windows
  SAPI / flite). None found -> status=engine_unavailable + captions/audio
  deliverables, never a fabricated 'done'. Synthetic TTS voice only;
  voice cloning is NOT implemented and never claimed.
"""
import json, os, shutil, subprocess, sys, tempfile
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from common.policy import require_rights, PolicyError
from workers.video_worker import parse_srt, cues_to_srt, cues_to_vtt, probe, _sha256, _ts_to_s, _s_to_ts

MAX_SEGMENTS, MAX_TEXT, MAX_INPUT_BYTES = 200, 500, 2_000_000_000
LANG_CULTURE = {"pt": "pt-BR", "en": "en-US", "es": "es-ES", "fr": "fr-FR", "de": "de-DE", "it": "it-IT"}
ESPEAK_VOICE = {"pt": "pt", "en": "en", "es": "es", "fr": "fr", "de": "de", "it": "it"}


class NeedsInputError(ValueError):
    """Job cannot proceed until a human supplies missing input (no retry)."""


def _lang(v, field):
    s = str(v or "").strip().lower().replace("_", "-")
    base = s.split("-")[0]
    if base not in LANG_CULTURE:
        raise PolicyError(f"{field}={v!r} not supported; use one of {sorted(LANG_CULTURE)}")
    return base


def discover_tts():
    found = []
    if shutil.which("piper") and (os.environ.get("PIPER_MODEL") and os.path.isfile(os.environ["PIPER_MODEL"])):
        found.append("piper")
    for name in ("espeak-ng", "espeak"):
        if shutil.which(name):
            found.append(name); break
    if sys.platform.startswith("win") and shutil.which("powershell"):
        found.append("sapi")
    if shutil.which("flite"):
        found.append("flite")
    return found


def _run(cmd, timeout=300, input_text=None):
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, input=input_text)
    if r.returncode != 0:
        raise RuntimeError(f"{cmd[0]}: {(r.stderr or r.stdout)[-600:]}")
    return r


def synthesize(engine, text, lang, out_wav, voice=None, rate=2):
    """Render one segment to wav with a local engine. Returns engine detail."""
    if engine == "piper":
        model = os.environ.get("PIPER_MODEL", "")
        _run(["piper", "--model", model, "--output_file", out_wav], input_text=text)
        return {"engine": "piper", "model": os.path.basename(model)}
    if engine in ("espeak-ng", "espeak"):
        _run([engine, "-v", voice or ESPEAK_VOICE[lang], "-s", str(165 + int(rate) * 15), "--stdin", "-w", out_wav],
             input_text=text)
        return {"engine": engine, "voice": voice or ESPEAK_VOICE[lang]}
    if engine == "flite":
        _run(["flite", "-t", text, "-o", out_wav])
        return {"engine": "flite"}
    if engine == "sapi":
        culture = LANG_CULTURE[lang]
        with tempfile.TemporaryDirectory() as td:
            txt, ps1, info = (os.path.join(td, n) for n in ("t.txt", "s.ps1", "info.txt"))
            open(txt, "w", encoding="utf-8").write(text)
            # Text/paths travel via files, never interpolated into the script.
            open(ps1, "w", encoding="utf-8").write(
                "param([string]$Txt,[string]$Out,[string]$Culture,[string]$Info,[int]$Rate=2)\n"
                "Add-Type -AssemblyName System.Speech\n"
                "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer\n"
                "$v = $s.GetInstalledVoices() | Where-Object { $_.Enabled -and "
                "$_.VoiceInfo.Culture.Name -eq $Culture } | Select-Object -First 1\n"
                "if (-not $v) { $v = $s.GetInstalledVoices() | Where-Object { $_.Enabled -and "
                "$_.VoiceInfo.Culture.TwoLetterISOLanguageName -eq $Culture.Substring(0,2) } | Select-Object -First 1 }\n"
                "if ($v) { $s.SelectVoice($v.VoiceInfo.Name) }\n"
                "$s.Rate = [Math]::Max(-10,[Math]::Min(10,$Rate))\n"
                "$s.SetOutputToWaveFile($Out)\n"
                "$s.Speak([IO.File]::ReadAllText($Txt, [Text.Encoding]::UTF8))\n"
                "$s.Dispose()\n"
                "if ($v) { [IO.File]::WriteAllText($Info, $v.VoiceInfo.Name + '|' + $v.VoiceInfo.Culture.Name) } "
                "else { [IO.File]::WriteAllText($Info, 'default-voice|unknown') }\n")
            _run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", ps1,
                  "-Txt", txt, "-Out", out_wav, "-Culture", culture, "-Info", info,
                   "-Rate", str(int(rate))], timeout=180)
            detail = open(info, encoding="utf-8").read().strip() if os.path.isfile(info) else "unknown"
        name, _, cult = detail.partition("|")
        return {"engine": "sapi", "voice": name, "voice_culture": cult,
                "culture_match": cult.lower() == culture.lower()}
    raise PolicyError(f"unknown tts_engine {engine!r}")


def _argos_translate(texts, src, dst):
    """Local Argos Translate if installed with the language pair; else None."""
    try:
        import argostranslate.translate as at
        langs = {l.code: l for l in at.get_installed_languages()}
        if src not in langs or dst not in langs:
            return None
        tr = langs[src].get_translation(langs[dst])
        if tr is None:
            return None
        return [tr.translate(t) for t in texts]
    except Exception:
        return None


def _segments(payload, src_lang, dst_lang):
    """Resolve target-language segments honestly. Returns (segments, how)."""
    if payload.get("segments"):
        segs = payload["segments"]
        if not isinstance(segs, list) or not (1 <= len(segs) <= MAX_SEGMENTS):
            raise PolicyError(f"segments must be list 1..{MAX_SEGMENTS}")
        out = []
        for s in segs:
            a, b, t = float(s["start"]), float(s["end"]), str(s["text"]).strip()
            if a < 0 or b <= a or not t or len(t) > MAX_TEXT:
                raise PolicyError(f"invalid segment {s!r}")
            out.append({"start_s": a, "end_s": b, "text": t})
        return out, "segments_supplied"
    for field, how in (("translated_srt_path", "translated_srt_supplied"), ("srt_path", None)):
        path = payload.get(field)
        if not path:
            continue
        if "://" in str(path):
            raise PolicyError("remote input forbidden: local file only")
        if not os.path.isfile(path):
            raise FileNotFoundError(path)
        cues = parse_srt(open(path, encoding="utf-8").read())
        if not cues or len(cues) > MAX_SEGMENTS:
            raise PolicyError(f"{field}: cues must be 1..{MAX_SEGMENTS}")
        segs = [{"start_s": _ts_to_s(c["start"]), "end_s": _ts_to_s(c["end"]),
                 "text": c["text"].strip()} for c in cues]
        if any(len(s["text"]) > MAX_TEXT or s["end_s"] <= s["start_s"] for s in segs):
            raise PolicyError(f"{field}: invalid cue timing/text")
        if how:
            return segs, how
        if src_lang == dst_lang:
            return segs, "same_language_captions_revoiced"
        translated = _argos_translate([s["text"] for s in segs], src_lang, dst_lang)
        if translated:
            for s, t in zip(segs, translated):
                s["source_text"], s["text"] = s["text"], t
            return segs, "argos_translate_local"
        raise NeedsInputError(
            f"needs translated text: source {src_lang} -> target {dst_lang}, no local "
            "translator installed; supply translated_srt_path or segments (no fake translation)")
    raise NeedsInputError("needs captions: supply srt_path, translated_srt_path or segments")


def run(payload, out_dir):
    require_rights(payload)
    src = payload.get("input_path") or ""
    if "://" in str(src):
        raise PolicyError("remote input forbidden: local file only")
    if not os.path.isfile(src):
        raise FileNotFoundError(src)
    if os.path.getsize(src) > MAX_INPUT_BYTES:
        raise PolicyError("input too large (>2GB)")
    src_lang = _lang(payload.get("source_lang", "pt"), "source_lang")
    dst_lang = _lang(payload.get("target_lang", src_lang), "target_lang")
    segments, how = _segments(payload, src_lang, dst_lang)
    os.makedirs(out_dir, exist_ok=True)
    in_probe = probe(src)
    duration = float(in_probe.get("duration_s") or max(s["end_s"] for s in segments))
    cues = [{"start": _s_to_ts(s["start_s"]), "end": _s_to_ts(s["end_s"]), "text": s["text"]}
            for s in segments]
    srt_out = os.path.join(out_dir, f"legendas_{dst_lang}.srt")
    vtt_out = os.path.join(out_dir, f"legendas_{dst_lang}.vtt")
    open(srt_out, "w", encoding="utf-8").write(cues_to_srt(cues))
    open(vtt_out, "w", encoding="utf-8").write(cues_to_vtt(cues))

    original_wav = None
    if in_probe.get("has_audio"):
        original_wav = os.path.join(out_dir, "audio_original.wav")
        _run(["ffmpeg", "-y", "-i", src, "-vn", "-ac", "1", "-ar", "22050", original_wav])

    base = {"source_lang": src_lang, "target_lang": dst_lang, "translation": how,
            "segments": len(segments), "input_probe": in_probe,
            "captions_srt": srt_out, "captions_vtt": vtt_out,
            "original_audio": original_wav, "voice_cloning": "not_implemented_not_claimed",
            "rights_attestation": payload["rights_attestation"]}

    engines = discover_tts()
    pref = str(payload.get("tts_engine") or "auto").lower()
    if payload.get("captions_only") or pref == "none":
        result = {**base, "status": "captions_only", "tts_engines_found": engines,
                  "note": "legenda traduzida entregue; voz nao gerada por opcao captions_only"}
        return _finish(result, out_dir)
    engine = engines[0] if pref == "auto" and engines else (pref if pref in engines else None)
    if not engine:
        result = {**base, "status": "engine_unavailable", "tts_engines_found": engines,
                  "reason": f"nenhum TTS local disponivel (pedido={pref}); legenda e audio "
                            "original entregues, voz NAO fabricada",
                  "fallback": "rodar no Windows (SAPI pt-BR/en-US) ou instalar piper/espeak-ng"}
        return _finish(result, out_dir)

    # Per-segment TTS + time-fit, then mix on a silent bed of full duration.
    seg_reports, mix_inputs, filters = [], [], []
    with tempfile.TemporaryDirectory(dir=out_dir) as td:
        for i, s in enumerate(segments):
            raw = os.path.join(td, f"seg{i}.wav")
            detail = synthesize(engine, s["text"], dst_lang, raw, payload.get("voice"),
                                rate=payload.get("tts_rate", 2))
            tts_dur = float(probe(raw).get("duration_s") or 0)
            target = s["end_s"] - s["start_s"]
            speed = min(2.0, max(0.5, tts_dur / target)) if tts_dur and target else 1.0
            fitted = os.path.join(td, f"fit{i}.wav")
            _run(["ffmpeg", "-y", "-i", raw, "-filter:a",
                  f"atempo={speed:.4f},apad,atrim=0:{target:.3f},aresample=22050,pan=mono|c0=c0",
                  "-ac", "1", "-ar", "22050", fitted])
            mix_inputs.append(fitted)
            filters.append(f"[{i+1}:a]adelay={int(s['start_s']*1000)}:all=1[s{i}]")
            seg_reports.append({**s, "tts_duration_s": round(tts_dur, 3),
                                "target_duration_s": round(target, 3),
                                "speed_factor": round(speed, 3), **detail})
        keep_bg = bool(payload.get("keep_background", True)) and original_wav
        cmd = ["ffmpeg", "-y", "-f", "lavfi", "-t", f"{duration:.3f}",
               "-i", "anullsrc=r=22050:cl=mono"]
        for f in mix_inputs:
            cmd += ["-i", f]
        if keep_bg:
            cmd += ["-i", original_wav]
            bg_idx = len(mix_inputs) + 1
            filters.append(f"[{bg_idx}:a]volume=0.08,apad,atrim=0:{duration:.3f}[bg]")
        labels = "[0:a]" + "".join(f"[s{i}]" for i in range(len(segments))) + ("[bg]" if keep_bg else "")
        n = 1 + len(segments) + (1 if keep_bg else 0)
        filters.append(f"{labels}amix=inputs={n}:normalize=0,alimiter=limit=0.95[out]")
        dubbed_wav = os.path.join(out_dir, f"dublado_{dst_lang}.wav")
        _run(cmd + ["-filter_complex", ";".join(filters), "-map", "[out]",
                    "-t", f"{duration:.3f}", "-ac", "1", "-ar", "22050", dubbed_wav], timeout=900)
    dubbed_mp3 = os.path.join(out_dir, f"dublado_{dst_lang}.mp3")
    _run(["ffmpeg", "-y", "-i", dubbed_wav, "-codec:a", "libmp3lame", "-q:a", "3", dubbed_mp3])

    result = {**base, "status": "done", "tts": seg_reports[0] if seg_reports else {},
              "segment_reports": seg_reports, "dubbed_wav": dubbed_wav,
              "dubbed_mp3": dubbed_mp3, "background_original_kept": bool(keep_bg)}
    if in_probe.get("codec"):  # input has video -> mux dubbed video
        out_mp4 = os.path.join(out_dir, f"video_dublado_{dst_lang}.mp4")
        vf = ("scale=720:1280:force_original_aspect_ratio=decrease,"
              "pad=720:1280:(ow-iw)/2:(oh-ih)/2,setsar=1") if payload.get("vertical", True) else "setsar=1"
        if payload.get("burn_captions"):
            esc = os.path.abspath(srt_out).replace("\\", "/").replace(":", "\\:").replace("'", "\\'")
            vf += f",subtitles='{esc}'"
        _run(["ffmpeg", "-y", "-i", src, "-i", dubbed_wav, "-i", srt_out,
              "-map", "0:v:0", "-map", "1:a:0", "-map", "2:0", "-vf", vf,
              "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
              "-c:a", "aac", "-b:a", "128k", "-c:s", "mov_text",
              "-metadata:s:s:0", f"language={dst_lang}", "-shortest",
              "-movflags", "+faststart", out_mp4], timeout=900)
        poster = os.path.join(out_dir, "poster.jpg")
        subprocess.run(["ffmpeg", "-y", "-ss", "0.5", "-i", out_mp4, "-frames:v", "1", poster],
                       capture_output=True, timeout=120)
        result.update(dubbed_video=out_mp4, dubbed_video_probe=probe(out_mp4),
                      poster=poster if os.path.isfile(poster) else None)
    return _finish(result, out_dir)


def _finish(result, out_dir):
    for key in ("dubbed_video", "dubbed_wav", "dubbed_mp3", "captions_srt"):
        p = result.get(key)
        if p and os.path.isfile(p):
            result[key + "_bytes"] = os.path.getsize(p)
            result[key + "_sha256"] = _sha256(p)
    manifest = os.path.join(out_dir, "manifest.json")
    json.dump(result, open(manifest, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    result["manifest"] = manifest
    return result
