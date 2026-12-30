"""READ-ONLY: download ad videos by id, save contact-sheet frames and a Chinese transcript.

Used to check whether MY videos mention Malaysia-specific places / schools / food before they
are reused for US ads. Prints the transcript; frames are uploaded as a workflow artifact.
No writes to Meta.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import subprocess
import urllib.parse
import urllib.request
from pathlib import Path

from adbot.commands import graph_client
from adbot.settings import load_settings

OUT = Path("video_inspect")


def main() -> None:
    ids = [v.strip() for v in os.environ["VIDEO_IDS"].split(",") if v.strip()]
    st = load_settings()
    g = graph_client(st)
    secret = st.secrets.meta_app_secret
    OUT.mkdir(exist_ok=True)
    from faster_whisper import WhisperModel
    model = WhisperModel("small", device="cpu", compute_type="int8")
    for vid in ids:
        info = g._request("GET", vid, params={"fields": "source,length,title,from"})
        if not info.get("source"):
            page = (info.get("from") or {}).get("id")
            ptok = g._request("GET", page, params={"fields": "access_token"}).get("access_token") if page else None
            if ptok:
                proof = hmac.new(secret.encode(), ptok.encode(), hashlib.sha256).hexdigest() if secret else None
                q = {"fields": "source,length,title", "access_token": ptok}
                if proof:
                    q["appsecret_proof"] = proof
                url = f"https://graph.facebook.com/v21.0/{vid}?" + urllib.parse.urlencode(q)
                info.update(json.loads(urllib.request.urlopen(url).read()))
            print(f"  via page token from={page} source={'yes' if info.get('source') else 'no'}", flush=True)
        if not info.get("source"):
            print("  no source URL available — skipped", flush=True)
            continue
        print(f"\n===== video {vid} · {info.get('title')} · {info.get('length')}s", flush=True)
        mp4 = OUT / f"{vid}.mp4"
        urllib.request.urlretrieve(info["source"], mp4)
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i", str(mp4), "-vf",
                        "fps=1/4,scale=360:-1,tile=4x4", str(OUT / f"{vid}_sheet_%02d.jpg")], check=True)
        segs, _ = model.transcribe(str(mp4), language="zh", vad_filter=True)
        for s in segs:
            print(f"[{s.start:5.1f}-{s.end:5.1f}] {s.text.strip()}", flush=True)
        mp4.unlink()


if __name__ == "__main__":
    main()
