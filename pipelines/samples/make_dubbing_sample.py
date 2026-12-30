"""Synthetic dubbing sample: 9:16 testsrc video + sine tone + PT captions +
EN translated captions (supplied text; no fake MT). No client material."""
import os, subprocess, sys
HERE = os.path.dirname(os.path.abspath(__file__))

def main(out_dir=HERE):
    os.makedirs(out_dir, exist_ok=True)
    video = os.path.join(out_dir, "dubbing_sample.mp4")
    subprocess.run(["ffmpeg", "-y", "-f", "lavfi", "-i",
                    "testsrc2=size=720x1280:rate=25:duration=9",
                    "-f", "lavfi", "-i", "sine=frequency=220:duration=9",
                    "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-shortest", video],
                   check=True, capture_output=True, timeout=300)
    pt = ("1\n00:00:00,000 --> 00:00:04,500\n"
          "Ola! Este e um teste sintetico de dublagem da Operacao vinte e quatro por sete.\n\n"
          "2\n00:00:04,500 --> 00:00:09,000\n"
          "A voz e gerada localmente, sem cliente real e sem receita inventada.\n")
    en = ("1\n00:00:00,000 --> 00:00:04,500\n"
          "Hello! This is a synthetic dubbing test from Operation twenty four seven.\n\n"
          "2\n00:00:04,500 --> 00:00:09,000\n"
          "The voice is generated locally, with no real client and no invented revenue.\n")
    open(os.path.join(out_dir, "dubbing_sample_pt.srt"), "w", encoding="utf-8").write(pt)
    open(os.path.join(out_dir, "dubbing_sample_en.srt"), "w", encoding="utf-8").write(en)
    print(video)
    return video

if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else HERE)
