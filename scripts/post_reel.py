#!/usr/bin/env python3
"""Post a finished reel: Cloudflare R2 upload + Instagram reel DRAFT in Buffer.

  post_reel.py <reel folder>            upload final.mp4, create Buffer draft
  post_reel.py --cleanup <reels root>   delete R2 objects of reels Buffer already sent

Reel folder = <vault>/content/reels/<id>/ with final.mp4 and caption.txt
(fallback: skript.md frontmatter "caption"). Writes buffer.json.

Secrets come from <vault>/.env and are never printed:
  BUFFER_API_KEY, R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY,
  R2_BUCKET, R2_PUBLIC_URL (public r2.dev or custom domain base URL)
R2 upload uses AWS SigV4 with the standard library only (no boto3).
The video is uploaded unchanged: no re-encode, no quality loss.
"""
import platform_compat  # noqa: F401  (Windows: UTF-8 I/O + ffmpeg PATH)
import reel_music
import datetime
import hashlib
import hmac
import http.client
import json
import os
import re
import subprocess
import sys
import urllib.parse
import urllib.request
from pathlib import Path

VAULT = Path(__file__).resolve().parent.parent


def env():
    out = {}
    for line in (VAULT / ".env").read_text(encoding="utf-8").splitlines():
        m = re.match(r"\s*([A-Z0-9_]+)\s*=\s*(.*)\s*$", line)
        if m:
            out[m.group(1)] = m.group(2).strip().strip('"').strip("'")
    return out


E = env()


def need(*keys):
    miss = [k for k in keys if not E.get(k)]
    if miss:
        raise SystemExit(f"[post] fehlt in {VAULT / '.env'}: {', '.join(miss)}")


# --- R2 (S3 API, SigV4) ------------------------------------------------------
def _sign(key, msg):
    return hmac.new(key, msg.encode(), hashlib.sha256).digest()


def r2_request(method, key, body_path=None, content_type="application/octet-stream"):
    need("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET")
    host = f"{E['R2_ACCOUNT_ID']}.r2.cloudflarestorage.com"
    path = "/" + E["R2_BUCKET"] + "/" + urllib.parse.quote(key)
    now = datetime.datetime.now(datetime.timezone.utc)
    amz_date, day = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y%m%d")
    size = os.path.getsize(body_path) if body_path else 0
    headers = {"host": host, "x-amz-content-sha256": "UNSIGNED-PAYLOAD", "x-amz-date": amz_date}
    if body_path:
        headers["content-type"] = content_type
        headers["content-length"] = str(size)
    signed = ";".join(sorted(headers))
    canonical = "\n".join([method, path, "", "".join(f"{k}:{headers[k]}\n" for k in sorted(headers)),
                           signed, "UNSIGNED-PAYLOAD"])
    scope = f"{day}/auto/s3/aws4_request"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canonical.encode()).hexdigest()])
    k = _sign(("AWS4" + E["R2_SECRET_ACCESS_KEY"]).encode(), day)
    for part in ("auto", "s3", "aws4_request"):
        k = _sign(k, part)
    sig = hmac.new(k, to_sign.encode(), hashlib.sha256).hexdigest()
    headers["authorization"] = (f"AWS4-HMAC-SHA256 Credential={E['R2_ACCESS_KEY_ID']}/{scope}, "
                                f"SignedHeaders={signed}, Signature={sig}")
    conn = http.client.HTTPSConnection(host, timeout=600)
    conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
    for h, v in headers.items():
        conn.putheader(h, v)
    conn.endheaders()
    if body_path:
        sent = 0
        with open(body_path, "rb") as f:
            while chunk := f.read(4 << 20):
                conn.send(chunk)
                sent += len(chunk)
                print(f"[post] R2 upload {sent / 1e6:.0f}/{size / 1e6:.0f} MB", flush=True)
    r = conn.getresponse()
    data = r.read()
    if r.status >= 300:
        raise SystemExit(f"[post] R2 {method} {key}: HTTP {r.status} {data[:300]!r}")
    return r.status


def public_url(key):
    need("R2_PUBLIC_URL")
    return E["R2_PUBLIC_URL"].rstrip("/") + "/" + urllib.parse.quote(key)


# --- Buffer ------------------------------------------------------------------
def buffer(query, variables=None):
    need("BUFFER_API_KEY", "BUFFER_ORG_ID")
    req = urllib.request.Request("https://api.buffer.com",
                                 data=json.dumps({"query": query, "variables": variables or {}}).encode(),
                                 headers={"Authorization": "Bearer " + E["BUFFER_API_KEY"],
                                          "Content-Type": "application/json"})
    out = json.load(urllib.request.urlopen(req, timeout=60))
    if out.get("errors"):
        raise SystemExit(f"[post] Buffer: {out['errors'][0].get('message')}")
    return out["data"]


def caption_for(folder):
    p = folder / "caption.txt"
    if p.exists():
        return p.read_text(encoding="utf-8").strip()
    s = folder / "skript.md"
    if s.exists():
        m = re.search(r"^caption:\s*(.+)$", s.read_text(encoding="utf-8"), re.M)
        if m:
            return m.group(1).strip().strip('"')
    raise SystemExit("[post] keine caption.txt im Reel-Ordner (der reel-skripter legt sie an)")


def post(folder):
    folder = Path(folder).resolve()
    video = folder / "final.mp4"
    if not video.exists():
        raise SystemExit("[post] final.mp4 fehlt: erst exportieren")
    # Prefer the sound-designed version, but only if it was mixed from the current export.
    sound = folder / "final_sound.mp4"
    if sound.exists() and sound.stat().st_mtime >= video.stat().st_mtime:
        video = sound
        print("[post] nutze final_sound.mp4 (mit Sound-Effekten)")
    elif sound.exists():
        print("[post] final_sound.mp4 ist älter als final.mp4: poste final.mp4 ohne Sound, bitte neu vertonen")
    music = reel_music.current(folder)
    if music:
        video = music
        print("[post] nutze final_musik.mp4 (mit lizenzfreier Musik)")
    elif (folder / reel_music.CHOICE).exists():
        raise SystemExit("[post] Musik gewählt, aber älter als der Export: im Studio nochmal „Musik“ drücken")
    text = caption_for(folder)
    stamp = datetime.datetime.now().strftime("%H%M%S")
    vkey = f"reels/{folder.name}/{stamp}-final.mp4"
    r2_request("PUT", vkey, video, "video/mp4")
    vurl = public_url(vkey)
    # Buffer must be able to fetch the file before we create the post
    head = urllib.request.Request(vurl, method="HEAD", headers={"User-Agent": "Mozilla/5.0 ReelStudio"})
    if urllib.request.urlopen(head, timeout=30).status != 200:
        raise SystemExit("[post] R2-URL nicht öffentlich erreichbar (Public Access am Bucket aktiv?)")
    ch = buffer("query($org: OrganizationId!) { channels(input:{organizationId:$org}) { id service name isDisconnected } }",
                {"org": E["BUFFER_ORG_ID"]})["channels"]
    ig = next((c for c in ch if c["service"] == "instagram" and not c["isDisconnected"]), None)
    if not ig:
        raise SystemExit("[post] kein verbundener Instagram-Kanal in Buffer")
    inp = {"channelId": ig["id"], "text": text, "schedulingType": "notification" if ((folder / "collage.json").exists() or (folder / "notification.flag").exists()) else "automatic",
           "mode": "addToQueue", "saveToDraft": True,
           # Buffer rejects custom thumbnails; the cover is a frame offset (ms)
           "assets": [{"video": {"url": vurl, "metadata": {"thumbnailOffset": 1000}}}],
           "metadata": {"instagram": {"type": "reel", "shouldShareToFeed": True}}}
    res = buffer("mutation($input: CreatePostInput!) { createPost(input: $input) { "
                 "... on PostActionSuccess { post { id status } } ... on MutationError { message } } }",
                 {"input": inp})["createPost"]
    if not res.get("post"):
        r2_request("DELETE", vkey)          # no orphaned uploads on rejection
        raise SystemExit(f"[post] Buffer lehnt ab: {res.get('message')}")
    info = {"id": res["post"]["id"], "status": res["post"]["status"], "channel": ig["name"],
            "r2": [vkey], "video_url": vurl, "created": datetime.datetime.now().isoformat()}
    (folder / "buffer.json").write_text(json.dumps(info, indent=2), encoding="utf-8")
    print(f"[post] Buffer-Entwurf {info['id']} ({info['status']}) für {ig['name']}", flush=True)


def cleanup(root):
    """R2 copies are only needed until Buffer has published the post."""
    for f in Path(root).glob("*/buffer.json"):
        info = json.loads(f.read_text(encoding="utf-8"))
        if not info.get("r2") or info.get("r2_deleted"):
            continue
        st = buffer("query($id: PostId!) { post(input:{id:$id}) { id status } }", {"id": info["id"]})["post"]
        if st and st.get("status") == "sent":
            for key in info["r2"]:
                r2_request("DELETE", key)
            info["r2_deleted"] = datetime.datetime.now().isoformat()
            info["status"] = "sent"
            f.write_text(json.dumps(info, indent=2), encoding="utf-8")
            print(f"[post] R2 gelöscht: {f.parent.name}")


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--cleanup":
        cleanup(sys.argv[2])
    elif len(sys.argv) == 2:
        post(sys.argv[1])
    else:
        raise SystemExit(__doc__)
