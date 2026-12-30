"""OCR for own/authorized documents. Engine: tesseract CLI if installed.
Validates image magic/size, lang allowlist, psm range; reports mean word
confidence from TSV when engine present. Missing engine -> engine_unavailable
(never fabricates text); queue layer retries it on a host with the engine."""
import subprocess, os, shutil, sys, csv, io
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from common.policy import require_rights, PolicyError

ALLOWED_LANGS = {"por", "eng", "spa"}
MAX_BYTES = 25_000_000
MAGIC = [(b"\x89PNG", "png"), (b"\xff\xd8\xff", "jpeg"), (b"II*\x00", "tiff"),
         (b"MM\x00*", "tiff"), (b"BM", "bmp"), (b"GIF8", "gif")]

def sniff(path):
    with open(path, "rb") as f: head = f.read(16)
    for magic, kind in MAGIC:
        if head.startswith(magic): return kind
    if head[4:12] == b"ftypheic" or head[4:12] == b"ftypheix": return "heic"
    return None

def _confidence(tsv):
    confs = []
    for row in csv.DictReader(io.StringIO(tsv), delimiter="\t", quoting=csv.QUOTE_NONE):
        try:
            c = float(row.get("conf", -1))
            if c >= 0 and (row.get("text") or "").strip(): confs.append(c)
        except (TypeError, ValueError): pass
    return (round(sum(confs)/len(confs), 1), len(confs)) if confs else (None, 0)

def run(payload, out_dir, engine=None):
    require_rights(payload)
    src = payload.get("input_path") or ""
    if "://" in str(src): raise PolicyError("remote input forbidden: local file only")
    if not os.path.isfile(src): raise FileNotFoundError(src)
    size = os.path.getsize(src)
    if size == 0 or size > MAX_BYTES: raise PolicyError(f"input size {size} outside 1..{MAX_BYTES}")
    kind = sniff(src)
    if not kind: raise PolicyError("unrecognized image format (magic bytes); expected png/jpeg/tiff/bmp/gif")
    lang = str(payload.get("lang", "por+eng")).lower()
    if not set(lang.split("+")) <= ALLOWED_LANGS or not lang:
        raise PolicyError(f"lang={lang!r} not in allowlist {sorted(ALLOWED_LANGS)} (combos with +)")
    psm = payload.get("psm", 3)
    if not isinstance(psm, int) or not (0 <= psm <= 13): raise PolicyError("psm must be int 0..13")
    os.makedirs(out_dir, exist_ok=True)
    exe = engine or shutil.which("tesseract")
    if not exe:
        return {"status": "engine_unavailable", "engine": None, "image_kind": kind, "bytes": size,
                "note": "tesseract not installed on this host; retry on host with OCR engine. No text fabricated.",
                "input": src}
    base = [exe, src, "stdout", "-l", lang, "--psm", str(psm)]
    r = subprocess.run(base, capture_output=True, text=True, timeout=300)
    if r.returncode != 0: raise RuntimeError("tesseract: " + r.stderr[-500:])
    t = subprocess.run(base + ["tsv"], capture_output=True, text=True, timeout=300)
    mean_conf, words = _confidence(t.stdout) if t.returncode == 0 else (None, 0)
    out = os.path.join(out_dir, "ocr.txt"); open(out, "w", encoding="utf-8").write(r.stdout)
    return {"status": "done", "engine": "tesseract", "lang": lang, "psm": psm,
            "image_kind": kind, "text_file": out, "chars": len(r.stdout),
            "words": words, "mean_confidence": mean_conf,
            "low_confidence": bool(mean_conf is not None and mean_conf < 60),
            "preview": r.stdout[:200]}
