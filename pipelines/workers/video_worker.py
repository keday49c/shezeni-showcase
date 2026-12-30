"""Video cuts + captions. Local authorized/own material only (policy gate). ffmpeg.
Captions are shifted/clipped per cut (burn + VTT), outputs probed with ffprobe,
poster frame + sha256 manifest per job. No remote download."""
import subprocess, os, json, sys, hashlib, re
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from common.policy import require_rights, PolicyError

MAX_CUTS, MAX_CUT_S, MAX_INPUT_BYTES = 20, 600, 2_000_000_000

def _ts_to_s(ts):
    h, m, rest = ts.strip().split(":"); s, ms = rest.replace(".", ",").split(",")
    return int(h)*3600 + int(m)*60 + int(s) + int(ms)/1000
def _s_to_ts(sec, sep=","):
    sec = max(0.0, sec); h = int(sec//3600); m = int(sec % 3600//60)
    s = int(sec % 60); ms = int(round((sec - int(sec))*1000))
    if ms == 1000: s, ms = s+1, 0
    return f"{h:02d}:{m:02d}:{s:02d}{sep}{ms:03d}"

def parse_srt(text):
    cues = []
    for block in re.split(r"\n\s*\n", text.strip()):
        lines = [l for l in block.splitlines() if l.strip()]
        if not lines: continue
        i = 1 if lines[0].strip().isdigit() and len(lines) > 1 else 0
        if i < len(lines) and "-->" in lines[i]:
            a, b = [t.strip() for t in lines[i].split("-->")]
            cues.append({"start": a, "end": b, "text": " ".join(lines[i+1:])})
    return cues

def shift_cues(cues, offset, duration):
    """Cues overlapping [offset, offset+duration), rebased to cut start, clipped."""
    out = []
    for c in cues:
        a, b = _ts_to_s(c["start"]) - offset, _ts_to_s(c["end"]) - offset
        if b <= 0 or a >= duration: continue
        out.append({"start": _s_to_ts(max(a, 0)), "end": _s_to_ts(min(b, duration)), "text": c["text"]})
    return out

def cues_to_vtt(cues):
    return "WEBVTT\n\n" + "\n\n".join(
        f"{c['start'].replace(',','.')} --> {c['end'].replace(',','.')}\n{c['text']}" for c in cues) + "\n"
def srt_to_vtt(srt_text): return cues_to_vtt(parse_srt(srt_text))
def cues_to_srt(cues):
    return "\n\n".join(f"{i+1}\n{c['start']} --> {c['end']}\n{c['text']}" for i, c in enumerate(cues)) + "\n"

def probe(path):
    r = subprocess.run(["ffprobe", "-v", "quiet", "-print_format", "json",
                        "-show_format", "-show_streams", path],
                       capture_output=True, text=True, timeout=60)
    if r.returncode != 0: return {"probe_error": r.stderr[-300:]}
    d = json.loads(r.stdout); v = next((s for s in d.get("streams", []) if s.get("codec_type") == "video"), {})
    return {"codec": v.get("codec_name"), "width": v.get("width"), "height": v.get("height"),
            "duration_s": round(float(d.get("format", {}).get("duration", 0)), 3),
            "has_audio": any(s.get("codec_type") == "audio" for s in d.get("streams", []))}

def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""): h.update(chunk)
    return h.hexdigest()

def run(payload, out_dir):
    require_rights(payload)
    src = payload.get("input_path") or ""
    if "://" in str(src): raise PolicyError("remote input forbidden: local file only")
    if not os.path.isfile(src): raise FileNotFoundError(src)
    if os.path.getsize(src) > MAX_INPUT_BYTES: raise PolicyError("input too large (>2GB)")
    cuts = payload.get("cuts") or [{"start": 0, "duration": 5, "name": "cut1"}]
    if not isinstance(cuts, list) or not (1 <= len(cuts) <= MAX_CUTS):
        raise PolicyError(f"cuts must be 1..{MAX_CUTS}")
    names = set()
    for c in cuts:
        if not isinstance(c.get("start"), (int, float)) or not isinstance(c.get("duration"), (int, float)) \
           or c["start"] < 0 or not (0 < c["duration"] <= MAX_CUT_S):
            raise PolicyError(f"invalid cut start/duration (duration 0..{MAX_CUT_S}s): {c}")
        n = "".join(ch for ch in str(c.get("name", "cut")) if ch.isalnum() or ch in "-_") or "cut"
        if n in names: raise PolicyError(f"duplicate cut name {n!r} would overwrite output")
        names.add(n); c["_name"] = n
    cues = []
    if payload.get("srt_path"):
        if not os.path.isfile(payload["srt_path"]): raise FileNotFoundError(payload["srt_path"])
        cues = parse_srt(open(payload["srt_path"], encoding="utf-8").read())
    os.makedirs(out_dir, exist_ok=True)
    outputs = []
    for c in cuts:
        name, out = c["_name"], os.path.join(out_dir, c["_name"] + ".mp4")
        cut_cues = shift_cues(cues, float(c["start"]), float(c["duration"]))
        vf = "scale=720:1280:force_original_aspect_ratio=decrease,pad=720:1280:(ow-iw)/2:(oh-ih)/2,setsar=1"
        if cut_cues and payload.get("burn_captions"):
            shifted = os.path.join(out_dir, name + ".srt")
            open(shifted, "w", encoding="utf-8").write(cues_to_srt(cut_cues))
            esc = os.path.abspath(shifted).replace("\\", "/").replace(":", "\\:").replace("'", "\\'")
            vf += f",subtitles='{esc}'"
        cmd = ["ffmpeg", "-y", "-ss", str(c["start"]), "-i", src, "-t", str(c["duration"]),
               "-vf", vf, "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
               "-c:a", "aac", "-movflags", "+faststart", out]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
        if r.returncode != 0: raise RuntimeError("ffmpeg: " + r.stderr[-800:])
        poster = os.path.join(out_dir, name + "_poster.jpg")
        subprocess.run(["ffmpeg", "-y", "-ss", "0.5", "-i", out, "-frames:v", "1", poster],
                       capture_output=True, timeout=120)
        vtt = None
        if cut_cues:
            vtt = os.path.join(out_dir, name + ".vtt")
            open(vtt, "w", encoding="utf-8").write(cues_to_vtt(cut_cues))
        outputs.append({"file": out, "bytes": os.path.getsize(out), "sha256": _sha256(out),
                        "start": c["start"], "duration": c["duration"], "probe": probe(out),
                        "poster": poster if os.path.isfile(poster) else None,
                        "captions_vtt": vtt, "cues_in_cut": len(cut_cues)})
    result = {"outputs": outputs, "rights_attestation": payload["rights_attestation"],
              "input_probe": probe(src)}
    if cues:  # back-compat: full captions.vtt + total cue count
        vtt = os.path.join(out_dir, "captions.vtt")
        open(vtt, "w", encoding="utf-8").write(cues_to_vtt(cues))
        result.update(captions_vtt=vtt, cues=len(cues))
    manifest = os.path.join(out_dir, "manifest.json")
    json.dump(result, open(manifest, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    result["manifest"] = manifest
    return result
