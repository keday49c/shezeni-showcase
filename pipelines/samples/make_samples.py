"""Generate SYNTHETIC samples only (no real client/person/revenue)."""
import os, subprocess
HERE = os.path.dirname(os.path.abspath(__file__))

def main():
    # synthetic video: ffmpeg test pattern + tone, 8s
    vid = os.path.join(HERE, "synthetic_video.mp4")
    subprocess.run(["ffmpeg", "-y", "-f", "lavfi", "-i", "testsrc=size=720x1280:rate=30:duration=8",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=8",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", vid],
                   check=True, capture_output=True)
    open(os.path.join(HERE, "synthetic_captions.srt"), "w", encoding="utf-8").write(
        "1\n00:00:00,000 --> 00:00:03,000\nLegenda sintetica de teste\n\n"
        "2\n00:00:03,000 --> 00:00:06,000\nMaterial gerado, sem cliente real\n")
    from PIL import Image, ImageDraw
    img = Image.new("RGB", (900, 300), "white"); d = ImageDraw.Draw(img)
    d.text((30, 60), "DOCUMENTO SINTETICO OCR", fill="black")
    d.text((30, 120), "Amostra gerada para teste - sem dados reais", fill="black")
    img.save(os.path.join(HERE, "synthetic_ocr.png"))
    print("samples:", sorted(os.listdir(HERE)))

if __name__ == "__main__": main()
