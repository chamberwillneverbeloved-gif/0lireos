#!/usr/bin/env python3
"""
Clipper Studio: a local web page that runs the clippers, so no typing commands.

Double-click start.bat (or run: py -3.12 app.py). Your browser opens the page.
Needs clipper.py and best_clipper.py in the same folder. Standard library only.
"""
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import sysconfig
import threading
import time
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse, urlencode

HERE = Path(__file__).resolve().parent
JOBS_DIR = HERE / "jobs"
JOBS_DIR.mkdir(exist_ok=True)
INPUT_DIR = HERE / "input"
EXPORTS_DIR = HERE / "exports"
PROJECTS_DIR = HERE / "projects"
ASSETS_DIR = HERE / "assets"
for _d in (INPUT_DIR, EXPORTS_DIR, PROJECTS_DIR, ASSETS_DIR): _d.mkdir(exist_ok=True)
PORT = int(os.environ.get("CLIPPER_PORT", "8765"))
JOBS = {}  # id -> Job


def extra_path():
    """pip puts yt-dlp.exe in a Scripts folder that is often not on PATH; add it for the clippers."""
    dirs = []
    for scheme in (None, "nt_user" if os.name == "nt" else "posix_user"):
        try:
            d = sysconfig.get_path("scripts", scheme) if scheme else sysconfig.get_path("scripts")
            if d:
                dirs.append(d)
        except Exception:
            pass
    return os.pathsep.join(dirs)


def full_path():
    return extra_path() + os.pathsep + os.environ.get("PATH", "")


# ----------------------------------------------------------------------------- jobs
class Job:
    def __init__(self, kind, label, cmd):
        self.id = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
        self.kind, self.label = kind, label
        self.dir = JOBS_DIR / self.id
        (self.dir / "clips").mkdir(parents=True)
        self.log, self.status, self.stopping = [], "running", False
        env = os.environ.copy()
        env["PATH"] = full_path()
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        self.proc = subprocess.Popen(
            cmd, cwd=self.dir, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self):
        for line in self.proc.stdout:
            line = line.rstrip()
            if not line:
                continue
            if self.log and "%" in line and line.startswith("[download]") and self.log[-1].startswith("[download]"):
                self.log[-1] = line  # keep one live progress line instead of hundreds
            else:
                self.log.append(line)
        code = self.proc.wait()
        self.status = "stopped" if self.stopping else ("done" if code == 0 else "error")
        if self.status == "error":
            self.log.append(f"(stopped with an error, code {code})")

    def stop(self):
        if self.status != "running":
            return
        self.stopping = True
        if self.kind == "live":
            (self.dir / "STOP").write_text("stop")  # clipper.py sees this, finishes pending clips, exits
            threading.Timer(240, self.kill).start()
        else:
            self.kill()

    def kill(self):
        if self.proc.poll() is not None:
            return
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(self.proc.pid), "/T", "/F"], capture_output=True)
        else:
            self.proc.kill()

    def info(self):
        status = "stopping" if (self.stopping and self.status == "running") else self.status
        return {"id": self.id, "kind": self.kind, "label": self.label, "status": status, "tail": self.log[-60:]}


def num(v, default, lo, hi):
    try:
        x = float(v)
    except (TypeError, ValueError):
        x = default
    return min(max(x, lo), hi)


def is_file(s):
    try:
        return Path(s).is_file()
    except OSError:
        return False


def build_cmd(d):
    kind = d.get("kind")
    url = str(d.get("url", "")).strip().strip('"')
    if not url:
        raise ValueError("Paste a link first.")
    whisper = d.get("whisper") if d.get("whisper") in ("tiny", "base", "small") else "base"
    length = num(d.get("length"), 30, 10, 90)
    pre = num(d.get("pre"), 20, 0, 60)
    py = [sys.executable, "-u"]
    if kind == "live":
        script = HERE / "clipper.py"
        if not script.exists():
            raise ValueError("clipper.py is missing from this folder.")
        if not url.startswith("http"):
            raise ValueError("Live mode needs a Twitch or YouTube link that starts with http.")
        layout = d.get("layout") if d.get("layout") in ("crop", "blur") else "crop"
        cmd = py + [str(script), url, "--out", "clips", "--whisper", whisper, "--layout", layout,
                    "--length", f"{length:g}", "--pre", f"{pre:g}"]
        cmd += {"fewer": ["--z", "3.0", "--min-db", "8", "--min-chat", "8"],
                "more": ["--z", "2.0", "--min-db", "4", "--min-chat", "3"]}.get(d.get("sens"), [])
        return "live", f"Live: {url}", cmd
    if kind == "video":
        script = HERE / "best_clipper.py"
        if not script.exists():
            raise ValueError("best_clipper.py is missing from this folder.")
        if is_file(url):
            url = str(Path(url).resolve())
        elif not url.startswith("http"):
            raise ValueError("That is not a link, and no file exists at that path.")
        layout = d.get("layout") if d.get("layout") in ("blur", "crop", "horizontal") else "blur"
        count = int(num(d.get("count"), 8, 1, 30))
        min_score = {"fewer": "0.4", "more": "0.15"}.get(d.get("sens"), "0.25")
        cmd = py + [str(script), url, "--out", "clips", "--count", str(count), "--layout", layout,
                    "--length", f"{length:g}", "--pre", f"{pre:g}", "--min-score", min_score]
        if d.get("captions"):
            cmd += ["--captions", "--whisper", whisper]
        return "video", f"Video: {url}", cmd
    raise ValueError("Unknown mode.")


# ---------------------------------------------------------------------------- clips
def list_clips():
    items = []
    now = time.time()
    for f in JOBS_DIR.glob("*/clips/*.mp4"):
        st = f.stat()
        if now - st.st_mtime < 4:  # still being written
            continue
        title = f.stem
        side = f.with_suffix(".json")
        if side.exists():
            try:
                title = json.loads(side.read_text(encoding="utf-8")).get("title") or title
            except Exception:
                pass
        items.append({"path": f"{f.parent.parent.name}/{f.name}", "title": title,
                      "size": st.st_size, "mtime": st.st_mtime})
    items.sort(key=lambda x: -x["mtime"])
    return items


def safe_clip(rel):
    parts = unquote(rel).split("/")
    if len(parts) != 2:
        return None
    f = (JOBS_DIR / parts[0] / "clips" / parts[1]).resolve()
    root = JOBS_DIR.resolve()
    if root not in f.parents or not f.is_file():
        return None
    return f


def check():
    path = full_path()
    res = {n: bool(shutil.which(n, path=path)) for n in ("ffmpeg", "ffprobe", "yt-dlp")}
    res["faster-whisper"] = importlib.util.find_spec("faster_whisper") is not None
    res["numpy"] = importlib.util.find_spec("numpy") is not None
    return res


# --------------------------------------------------------------- studio features

def safe_name(name):
    name = Path(str(name)).name
    name = re.sub(r"[^A-Za-z0-9._ -]", "_", name).strip(" .")
    return name[:120] or "video.mp4"

def local_media_path(value):
    p = Path(str(value))
    candidates = [p]
    if len(p.parts) == 1:
        candidates += [INPUT_DIR / p.name, EXPORTS_DIR / p.name]
    for c in candidates:
        try:
            r = c.resolve()
            if r.is_file() and (r == INPUT_DIR.resolve() or INPUT_DIR.resolve() in r.parents or EXPORTS_DIR.resolve() in r.parents or any(JOBS_DIR.resolve() in r.parents for _ in [0])):
                return r
        except OSError: pass
    return None

def project_list():
    out=[]
    for f in PROJECTS_DIR.glob('*.json'):
        try:
            d=json.loads(f.read_text(encoding='utf-8')); out.append({'id':f.stem,'name':d.get('name',f.stem),'updated':d.get('updated','')})
        except Exception: pass
    return sorted(out,key=lambda x:x['updated'],reverse=True)

def search_youtube(query, limit=12):
    if not shutil.which('yt-dlp', path=full_path()): raise ValueError('yt-dlp is not installed yet.')
    q=str(query).strip()
    if not q: raise ValueError('Enter a topic, creator, or video title.')
    cmd=[sys.executable,'-m','yt_dlp','--dump-single-json','--flat-playlist','--no-warnings',f'ytsearch{int(num(limit,12,1,25))}:{q}']
    proc=subprocess.run(cmd,capture_output=True,text=True,encoding='utf-8',errors='replace',timeout=90,env={**os.environ,'PATH':full_path()})
    if proc.returncode: raise ValueError((proc.stderr or 'YouTube search failed.')[-700:])
    try: data=json.loads(proc.stdout)
    except Exception: raise ValueError('Could not read YouTube search results.')
    results=[]
    for e in data.get('entries',[]):
        if not e: continue
        vid=e.get('id'); url=e.get('url') or (f'https://www.youtube.com/watch?v={vid}' if vid else '')
        if url and not url.startswith('http'): url=f'https://www.youtube.com/watch?v={vid or url}'
        results.append({'id':vid,'title':e.get('title') or 'Untitled','channel':e.get('channel') or e.get('uploader') or 'Unknown creator','duration':e.get('duration'),'views':e.get('view_count'),'url':url,'thumbnail':e.get('thumbnail')})
    return results

def run_editor(data):
    src=local_media_path(data.get('source',''))
    if not src: raise ValueError('Choose a video from the Input folder or Clips library first.')
    if not shutil.which('ffmpeg',path=full_path()): raise ValueError('FFmpeg is required for editing.')
    start=num(data.get('start'),0,0,86400); end=num(data.get('end'),0,0,86400)
    if end <= start: raise ValueError('End time must be greater than start time.')
    outname=safe_name(data.get('name') or (src.stem+'_edit.mp4'))
    if not outname.lower().endswith('.mp4'): outname += '.mp4'
    dest=(EXPORTS_DIR/outname).resolve()
    if dest.parent != EXPORTS_DIR.resolve(): raise ValueError('Invalid output filename.')
    ratio=data.get('ratio','9:16')
    vf={'9:16':"scale=1080:1920:force_original_aspect_ratio=decrease,pad=1080:1920:(ow-iw)/2:(oh-ih)/2",
        '16:9':"scale=1920:1080:force_original_aspect_ratio=decrease,pad=1920:1080:(ow-iw)/2:(oh-ih)/2",
        '1:1':"scale=1080:1080:force_original_aspect_ratio=decrease,pad=1080:1080:(ow-iw)/2:(oh-ih)/2",
        'original':None}.get(ratio)
    cmd=['ffmpeg','-y','-ss',str(start),'-i',str(src),'-t',str(end-start)]
    if vf: cmd += ['-vf',vf]
    cmd += ['-c:v','libx264','-preset','veryfast','-crf','20','-c:a','aac','-movflags','+faststart',str(dest)]
    p=subprocess.run(cmd,capture_output=True,text=True,encoding='utf-8',errors='replace',timeout=1800,env={**os.environ,'PATH':full_path()})
    if p.returncode or not dest.exists(): raise ValueError((p.stderr or 'Export failed.')[-1000:])
    return {'ok':True,'file':dest.name,'url':'/media/exports/'+dest.name}

def make_cover(data):
    src=local_media_path(data.get('source',''))
    if not src: raise ValueError('Choose a video from the Input folder or Clips library first.')
    if not shutil.which('ffmpeg',path=full_path()): raise ValueError('FFmpeg is required to create covers.')
    sec=num(data.get('time'),1,0,86400); out=ASSETS_DIR/(safe_name(src.stem)+'_cover.jpg')
    p=subprocess.run(['ffmpeg','-y','-ss',str(sec),'-i',str(src),'-frames:v','1','-q:v','2',str(out)],capture_output=True,text=True,timeout=120,env={**os.environ,'PATH':full_path()})
    if p.returncode or not out.exists(): raise ValueError((p.stderr or 'Could not extract frame.')[-500:])
    return {'ok':True,'file':out.name,'url':'/media/assets/'+out.name}


# ---------------------------------------------------------- Instagram publishing
# Uses Meta's official Facebook Login flow and resumable Reel upload. Credentials
# are protected with Windows DPAPI and never written as plaintext JSON.
GRAPH_VERSION = os.environ.get('CLIPPER_META_GRAPH_VERSION', 'v27.0')
IG_CREDENTIALS_FILE = HERE / 'instagram_credentials.dpapi'
IG_REDIRECT_URI = f'http://localhost:{PORT}/oauth/instagram/callback'
IG_SCOPES = 'pages_show_list,instagram_basic,instagram_content_publish,pages_read_engagement'
IG_OAUTH_STATE = None
IG_JOBS = {}
IG_LOCK = threading.Lock()


def _dpapi(data: bytes, protect=True) -> bytes:
    if os.name != 'nt':
        raise RuntimeError('Secure Instagram credential storage currently requires Windows.')
    import ctypes
    from ctypes import wintypes
    class DATA_BLOB(ctypes.Structure):
        _fields_ = [('cbData', wintypes.DWORD), ('pbData', ctypes.POINTER(ctypes.c_byte))]
    raw = ctypes.create_string_buffer(data)
    in_blob = DATA_BLOB(len(data), ctypes.cast(raw, ctypes.POINTER(ctypes.c_byte)))
    out_blob = DATA_BLOB()
    crypt = ctypes.windll.crypt32
    kernel = ctypes.windll.kernel32
    if protect:
        ok = crypt.CryptProtectData(ctypes.byref(in_blob), 'Clipper Studio Instagram credentials', None, None, None, 0, ctypes.byref(out_blob))
    else:
        ok = crypt.CryptUnprotectData(ctypes.byref(in_blob), None, None, None, None, 0, ctypes.byref(out_blob))
    if not ok:
        raise ctypes.WinError()
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel.LocalFree(out_blob.pbData)


def instagram_data():
    if not IG_CREDENTIALS_FILE.exists():
        return {}
    try:
        raw = _dpapi(IG_CREDENTIALS_FILE.read_bytes(), protect=False)
        return json.loads(raw.decode('utf-8'))
    except Exception as e:
        raise ValueError('Could not unlock saved Instagram settings with this Windows account: ' + str(e))


def save_instagram_data(data):
    encrypted = _dpapi(json.dumps(data).encode('utf-8'), protect=True)
    tmp = IG_CREDENTIALS_FILE.with_suffix('.tmp')
    tmp.write_bytes(encrypted)
    os.replace(tmp, IG_CREDENTIALS_FILE)


def meta_request(url, params=None, method='GET', data=None, headers=None, timeout=60):
    import urllib.request
    if params:
        url += ('&' if '?' in url else '?') + urlencode(params)
    payload = None
    req_headers = dict(headers or {})
    if data is not None:
        payload = urlencode(data).encode('utf-8')
        req_headers.setdefault('Content-Type', 'application/x-www-form-urlencoded')
    req = urllib.request.Request(url, data=payload, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            result = json.loads(response.read().decode('utf-8'))
    except Exception as e:
        detail = ''
        if hasattr(e, 'read'):
            try:
                detail = e.read().decode('utf-8', 'replace')
            except Exception:
                pass
        raise ValueError('Meta API request failed: ' + (detail or str(e)))
    if isinstance(result, dict) and result.get('error'):
        raise ValueError('Meta API: ' + str(result['error'].get('message', result['error'])))
    return result


def instagram_status():
    d = instagram_data()
    return {'configured': bool(d.get('app_id') and d.get('app_secret')),
            'connected': bool(d.get('access_token') and d.get('ig_user_id')),
            'account': d.get('ig_username') or d.get('page_name') or '',
            'redirect_uri': IG_REDIRECT_URI,
            'graph_version': GRAPH_VERSION}


def begin_instagram_oauth(handler):
    global IG_OAUTH_STATE
    d = instagram_data()
    if not d.get('app_id') or not d.get('app_secret'):
        raise ValueError('Save your Meta App ID and App Secret first.')
    import secrets
    state = secrets.token_urlsafe(32)
    IG_OAUTH_STATE = state
    params = {'client_id': d['app_id'], 'redirect_uri': IG_REDIRECT_URI,
              'state': state, 'scope': IG_SCOPES, 'response_type': 'code'}
    location = 'https://www.facebook.com/' + GRAPH_VERSION + '/dialog/oauth?' + urlencode(params)
    handler.send_response(302)
    handler.send_header('Location', location)
    handler.send_header('Cache-Control', 'no-store')
    handler.end_headers()


def finish_instagram_oauth(query):
    global IG_OAUTH_STATE
    state = (query.get('state') or [''])[0]
    code = (query.get('code') or [''])[0]
    error = (query.get('error_description') or query.get('error_reason') or query.get('error') or [''])[0]
    if error:
        raise ValueError('Instagram authorization was not completed: ' + error)
    if not code or not IG_OAUTH_STATE or state != IG_OAUTH_STATE:
        raise ValueError('Instagram sign-in state did not match. Please try Connect again.')
    IG_OAUTH_STATE = None
    d = instagram_data()
    base = f'https://graph.facebook.com/{GRAPH_VERSION}/oauth/access_token'
    short = meta_request(base, {'client_id': d['app_id'], 'client_secret': d['app_secret'],
                                'redirect_uri': IG_REDIRECT_URI, 'code': code})
    token = short['access_token']
    long = meta_request(base, {'grant_type': 'fb_exchange_token', 'client_id': d['app_id'],
                               'client_secret': d['app_secret'], 'fb_exchange_token': token})
    user_token = long.get('access_token', token)
    pages = meta_request(f'https://graph.facebook.com/{GRAPH_VERSION}/me/accounts',
                         {'fields': 'id,name,access_token,instagram_business_account',
                          'limit': 100, 'access_token': user_token})
    chosen = next((x for x in pages.get('data', []) if x.get('instagram_business_account', {}).get('id') and x.get('access_token')), None)
    if not chosen:
        raise ValueError('No Instagram Professional account was found on your Facebook Pages. Switch Instagram to a Business or Creator account and link it to a Facebook Page, then connect again.')
    ig_id = chosen['instagram_business_account']['id']
    page_token = chosen['access_token']
    profile = meta_request(f'https://graph.facebook.com/{GRAPH_VERSION}/{ig_id}',
                           {'fields': 'id,username,name', 'access_token': page_token})
    d.update({'access_token': page_token, 'ig_user_id': ig_id,
              'ig_username': profile.get('username', ''), 'page_name': chosen.get('name', ''),
              'connected_at': time.strftime('%Y-%m-%d %H:%M:%S')})
    save_instagram_data(d)


def publish_instagram_reel(filename, caption):
    d = instagram_data()
    if not d.get('access_token') or not d.get('ig_user_id'):
        raise ValueError('Connect an Instagram Professional account first.')
    name = safe_name(filename)
    src = (EXPORTS_DIR / name).resolve()
    if src.parent != EXPORTS_DIR.resolve() or not src.is_file() or src.suffix.lower() != '.mp4':
        raise ValueError('Choose an MP4 from the Exports list.')
    size = src.stat().st_size
    if size > 1024 * 1024 * 1024:
        raise ValueError('Instagram Reel uploads must be 1 GB or smaller.')
    if not shutil.which('ffprobe', path=full_path()):
        raise ValueError('FFprobe is required to validate the video.')
    probe = subprocess.run(['ffprobe','-v','error','-show_entries','format=duration','-of','default=noprint_wrappers=1:nokey=1',str(src)],capture_output=True,text=True,timeout=30,env={**os.environ,'PATH':full_path()})
    try: duration = float(probe.stdout.strip())
    except Exception: raise ValueError('Could not read the video duration.')
    if duration < 3 or duration > 900:
        raise ValueError('Instagram Reels must be between 3 seconds and 15 minutes.')
    token = d['access_token']; ig_id = d['ig_user_id']
    # Create a resumable Reel container; this uploads the local file directly to Meta.
    container = meta_request(f'https://graph.facebook.com/{GRAPH_VERSION}/{ig_id}/media',
        {'media_type':'REELS','upload_type':'resumable','caption':str(caption)[:2200],
         'share_to_feed':'true','access_token':token}, method='POST')
    container_id = container.get('id')
    upload_uri = container.get('uri') or f'https://rupload.facebook.com/ig-api-upload/{GRAPH_VERSION}/{container_id}'
    if not container_id:
        raise ValueError('Meta did not return a Reel upload container.')
    with open(src, 'rb') as fh:
        raw = fh.read()
    import urllib.request
    req = urllib.request.Request(upload_uri, data=raw, method='POST', headers={
        'Authorization': 'OAuth ' + token, 'offset': '0', 'file_size': str(len(raw)),
        'Content-Type': 'application/octet-stream'})
    try:
        with urllib.request.urlopen(req, timeout=900) as response:
            upload_result = json.loads(response.read().decode('utf-8'))
    except Exception as e:
        detail = ''
        if hasattr(e, 'read'):
            try: detail = e.read().decode('utf-8','replace')
            except Exception: pass
        raise ValueError('Reel upload failed: ' + (detail or str(e)))
    if upload_result.get('success') is False:
        raise ValueError('Meta did not accept the video upload.')
    # Wait for Meta to finish processing before publishing.
    deadline = time.time() + 300
    while time.time() < deadline:
        state = meta_request(f'https://graph.facebook.com/{GRAPH_VERSION}/{container_id}',
                             {'fields':'status_code,status','access_token':token})
        status = state.get('status_code')
        if status == 'FINISHED': break
        if status in ('ERROR','EXPIRED'):
            raise ValueError('Instagram video processing failed: ' + str(state.get('status') or status))
        time.sleep(60)
    else:
        raise ValueError('Instagram is still processing the video after five minutes. It has not been published by this app; check the Meta container status and try again if it expires.')
    result = meta_request(f'https://graph.facebook.com/{GRAPH_VERSION}/{ig_id}/media_publish',
                          {'creation_id':container_id,'access_token':token}, method='POST')
    media_id = result.get('id')
    permalink = ''
    if media_id:
        try:
            media = meta_request(f'https://graph.facebook.com/{GRAPH_VERSION}/{media_id}',
                                 {'fields':'permalink','access_token':token})
            permalink = media.get('permalink','')
        except Exception:
            pass
    return {'media_id':media_id,'permalink':permalink}


class InstagramPublishJob:
    def __init__(self, filename, caption):
        self.id = uuid.uuid4().hex[:12]
        self.filename = filename
        self.status = 'uploading'
        self.message = 'Preparing secure upload to Meta…'
        self.permalink = ''
        self.error = ''
        threading.Thread(target=self._run, args=(caption,), daemon=True).start()
    def _run(self, caption):
        try:
            result = publish_instagram_reel(self.filename, caption)
            self.status = 'published'
            self.message = 'Your Reel was published.'
            self.permalink = result.get('permalink','')
        except Exception as e:
            self.status = 'error'
            self.error = str(e)
            self.message = self.error
    def info(self):
        return {'id':self.id,'filename':self.filename,'status':self.status,'message':self.message,'permalink':self.permalink}



# ------------------------------------------------------------- YouTube publishing
# Uses Google's official YouTube Data API v3 OAuth flow. Client secrets and tokens
# are stored locally; token data is encrypted with Windows DPAPI.
YT_CLIENT_FILE = HERE / "client_secret.json"
YT_TOKEN_FILE = HERE / "youtube_token.dpapi"
YT_SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]
YT_CONNECT_STATE = {"status": "disconnected", "message": "Not connected"}
YT_JOBS = {}
YT_LOCK = threading.Lock()


def youtube_credentials():
    if not YT_TOKEN_FILE.exists():
        return None
    try:
        from google.oauth2.credentials import Credentials
        raw = _dpapi(YT_TOKEN_FILE.read_bytes(), protect=False)
        data = json.loads(raw.decode("utf-8"))
        creds = Credentials.from_authorized_user_info(data, YT_SCOPES)
        if creds.expired and creds.refresh_token:
            from google.auth.transport.requests import Request
            creds.refresh(Request())
            save_youtube_credentials(creds)
        return creds if creds.valid else None
    except Exception as e:
        raise ValueError("Could not unlock YouTube sign-in on this Windows account: " + str(e))


def save_youtube_credentials(creds):
    raw = creds.to_json().encode("utf-8")
    encrypted = _dpapi(raw, protect=True)
    tmp = YT_TOKEN_FILE.with_suffix(".tmp")
    tmp.write_bytes(encrypted)
    os.replace(tmp, YT_TOKEN_FILE)


def youtube_status():
    connected = bool(youtube_credentials())
    return {
        "configured": YT_CLIENT_FILE.is_file(),
        "connected": connected,
        "client_file": YT_CLIENT_FILE.name,
        "message": "Connected to YouTube" if connected else (
            "Add your Google OAuth Desktop client_secret.json" if not YT_CLIENT_FILE.is_file()
            else "Not connected — click Connect YouTube."
        ),
    }


def start_youtube_connect():
    if not YT_CLIENT_FILE.is_file():
        raise ValueError("client_secret.json is missing. Add your Google OAuth Desktop app JSON to the Clipper Studio folder.")
    if os.name != "nt":
        raise ValueError("This secure credential-storage setup currently requires Windows.")
    with YT_LOCK:
        if YT_CONNECT_STATE.get("status") == "connecting":
            raise ValueError("YouTube connection is already in progress.")
        YT_CONNECT_STATE.update(status="connecting", message="Opening Google sign-in in your browser…", error="")
    def run():
        try:
            from google_auth_oauthlib.flow import InstalledAppFlow
            flow = InstalledAppFlow.from_client_secrets_file(str(YT_CLIENT_FILE), YT_SCOPES)
            creds = flow.run_local_server(host="localhost", port=0, open_browser=True,
                                          authorization_prompt_message="Authorize Clipper Studio in your browser.",
                                          success_message="YouTube connected. You can close this browser tab.")
            save_youtube_credentials(creds)
            YT_CONNECT_STATE.update(status="connected", message="YouTube account connected.", error="")
        except Exception as e:
            YT_CONNECT_STATE.update(status="error", message=str(e), error=str(e))
    threading.Thread(target=run, daemon=True).start()
    return {"ok": True, "status": "connecting"}


class YouTubeUploadJob:
    def __init__(self, filename, title, description, tags, privacy):
        self.id = uuid.uuid4().hex[:12]
        self.filename = filename
        self.status = "queued"
        self.message = "Waiting to upload…"
        self.progress = 0
        self.video_id = ""
        self.url = ""
        self.error = ""
        threading.Thread(target=self._run, args=(title, description, tags, privacy), daemon=True).start()

    def _run(self, title, description, tags, privacy):
        try:
            from googleapiclient.discovery import build
            from googleapiclient.http import MediaFileUpload
            creds = youtube_credentials()
            if not creds:
                raise ValueError("Connect your YouTube account first.")
            path = (EXPORTS_DIR / safe_name(self.filename)).resolve()
            if path.parent != EXPORTS_DIR.resolve() or not path.is_file():
                raise ValueError("Choose an exported MP4 from the exports folder.")
            self.status = "uploading"
            self.message = "Uploading video to YouTube…"
            youtube = build("youtube", "v3", credentials=creds, cache_discovery=False)
            body = {
                "snippet": {
                    "title": title[:100],
                    "description": description[:5000],
                    "tags": tags[:500],
                    "categoryId": "22",
                },
                "status": {
                    "privacyStatus": privacy if privacy in ("public", "unlisted", "private") else "private",
                },
            }
            media = MediaFileUpload(str(path), chunksize=8 * 1024 * 1024, resumable=True,
                                    mimetype="video/mp4")
            request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)
            response = None
            while response is None:
                status, response = request.next_chunk()
                if status:
                    self.progress = int(status.progress() * 100)
                    self.message = f"Uploading to YouTube… {self.progress}%"
            self.video_id = response.get("id", "")
            self.url = "https://www.youtube.com/watch?v=" + self.video_id if self.video_id else ""
            self.progress = 100
            self.status = "uploaded"
            self.message = "Upload completed. YouTube may still be processing the video."
        except Exception as e:
            self.status = "error"
            self.error = str(e)
            self.message = self.error

    def info(self):
        return {"id": self.id, "filename": self.filename, "status": self.status,
                "message": self.message, "progress": self.progress, "url": self.url,
                "error": self.error}


# --------------------------------------------------------------------------- server
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, body, ctype="application/json", code=200):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _file(self, f, download):
        size = f.stat().st_size
        start, end, code = 0, size - 1, 200
        m = re.match(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                if m.group(2):
                    end = min(int(m.group(2)), size - 1)
            else:
                start = max(0, size - int(m.group(2)))
            code = 206
        if start > end:
            return self._send({"error": "bad range"}, code=416)
        self.send_response(code)
        self.send_header("Content-Type", "image/jpeg" if f.suffix.lower() in (".jpg", ".jpeg") else "video/mp4")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        if download:
            self.send_header("Content-Disposition", f'attachment; filename="{f.name}"')
        self.end_headers()
        try:
            with open(f, "rb") as fh:
                fh.seek(start)
                left = end - start + 1
                while left > 0:
                    chunk = fh.read(min(65536, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def do_GET(self):
        u = urlparse(self.path)
        p, q = u.path, parse_qs(u.query)
        if p == '/oauth/instagram/start':
            try: return begin_instagram_oauth(self)
            except Exception as e:
                self.send_response(302); self.send_header('Location', '/?instagram_error=' + __import__('urllib.parse').parse.quote(str(e))); self.end_headers(); return
        if p == '/oauth/instagram/callback':
            try:
                finish_instagram_oauth(q)
                target = '/?instagram_connected=1'
            except Exception as e:
                from urllib.parse import quote
                target = '/?instagram_error=' + quote(str(e))
            self.send_response(302); self.send_header('Location', target); self.send_header('Cache-Control','no-store'); self.end_headers(); return
        if p == '/api/instagram/status':
            try: return self._send(instagram_status())
            except Exception as e: return self._send({'error':str(e)}, code=400)
        if p == '/api/instagram/jobs':
            return self._send([j.info() for j in IG_JOBS.values()])
        if p == '/api/youtube/status':
            try: return self._send(youtube_status())
            except Exception as e: return self._send({'error':str(e)}, code=400)
        if p == '/api/youtube/connect/status':
            return self._send(YT_CONNECT_STATE)
        if p == '/api/youtube/jobs':
            return self._send([j.info() for j in YT_JOBS.values()])
        if p == "/":
            return self._send(PAGE.encode("utf-8"), "text/html; charset=utf-8")
        if p == "/api/check":
            return self._send(check())
        if p == "/api/jobs":
            return self._send([j.info() for j in JOBS.values()])
        if p == "/api/clips":
            return self._send(list_clips())
        if p == "/api/projects":
            return self._send(project_list())
        if p == "/api/input":
            files=[{'name':f.name,'size':f.stat().st_size} for f in INPUT_DIR.iterdir() if f.is_file() and f.suffix.lower() in ('.mp4','.mov','.mkv','.webm','.m4v')]
            return self._send(files)
        if p == "/api/exports":
            files=[{'name':f.name,'size':f.stat().st_size,'mtime':f.stat().st_mtime} for f in EXPORTS_DIR.iterdir() if f.is_file() and f.suffix.lower()=='.mp4']
            return self._send(sorted(files,key=lambda x:-x['mtime']))
        if p.startswith('/media/exports/') or p.startswith('/media/assets/'):
            folder=EXPORTS_DIR if p.startswith('/media/exports/') else ASSETS_DIR
            name=safe_name(unquote(p.split('/')[-1])); f=(folder/name).resolve()
            if f.exists() and f.parent==folder.resolve(): return self._file(f, 'dl' in q)
        if p.startswith("/clips/"):
            f = safe_clip(p[len("/clips/"):])
            if f:
                return self._file(f, "dl" in q)
        self._send({"error": "not found"}, code=404)

    def do_POST(self):
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        except ValueError:
            return self._send({"error": "bad request"}, code=400)
        p = urlparse(self.path).path
        if p == "/api/start":
            try:
                kind, label, cmd = build_cmd(body)
            except ValueError as e:
                return self._send({"error": str(e)}, code=400)
            job = Job(kind, label, cmd)
            JOBS[job.id] = job
            return self._send({"ok": True, "id": job.id})
        if p == "/api/stop":
            job = JOBS.get(body.get("id"))
            if job:
                job.stop()
            return self._send({"ok": True})
        if p == "/api/delete":
            f = safe_clip(str(body.get("path", "")))
            if f:
                f.unlink(missing_ok=True)
                f.with_suffix(".json").unlink(missing_ok=True)
            return self._send({"ok": True})
        if p == "/api/open_folder":
            try:
                folder = EXPORTS_DIR if body.get('folder') == 'exports' else JOBS_DIR
                if os.name == "nt":
                    os.startfile(str(folder))
                else:
                    subprocess.Popen(["xdg-open", str(folder)])
            except Exception:
                pass
            return self._send({"ok": True})
        if p == '/api/search':
            try: return self._send({'results':search_youtube(body.get('query'),body.get('limit',12))})
            except Exception as e: return self._send({'error':str(e)},code=400)
        if p == '/api/upload_file':
            try:
                import base64
                name=safe_name(body.get('name','video.mp4')); raw=base64.b64decode(body.get('data',''),validate=True)
                if len(raw)>500*1024*1024: raise ValueError('File exceeds the 500 MB upload limit in this build.')
                if Path(name).suffix.lower() not in ('.mp4','.mov','.mkv','.webm','.m4v'): raise ValueError('Choose a video file.')
                dest=INPUT_DIR/name
                if dest.exists(): dest=INPUT_DIR/(dest.stem+'_'+uuid.uuid4().hex[:5]+dest.suffix)
                dest.write_bytes(raw)
                return self._send({'ok':True,'name':dest.name})
            except Exception as e: return self._send({'error':str(e)},code=400)
        if p == '/api/project_save':
            name=str(body.get('name') or 'Untitled project')[:100]
            pid=re.sub(r'[^a-zA-Z0-9_-]','_',str(body.get('id') or uuid.uuid4().hex[:12]))[:60]
            data={'id':pid,'name':name,'source':str(body.get('source','')),'notes':str(body.get('notes',''))[:5000], 'updated':time.strftime('%Y-%m-%d %H:%M:%S')}
            (PROJECTS_DIR/(pid+'.json')).write_text(json.dumps(data,indent=2),encoding='utf-8')
            return self._send({'ok':True,'project':data})
        if p == '/api/project_get':
            pid=re.sub(r'[^a-zA-Z0-9_-]','_',str(body.get('id','')))[:60]; f=PROJECTS_DIR/(pid+'.json')
            if not f.exists(): return self._send({'error':'Project not found.'},code=404)
            return self._send(json.loads(f.read_text(encoding='utf-8')))
        if p == '/api/edit':
            try: return self._send(run_editor(body))
            except Exception as e: return self._send({'error':str(e)},code=400)
        if p == '/api/cover':
            try: return self._send(make_cover(body))
            except Exception as e: return self._send({'error':str(e)},code=400)
        if p == '/api/ai_write':
            try:
                import urllib.request
                prompt=str(body.get('prompt','')).strip()[:3000]
                if not prompt: raise ValueError('Enter what the clip is about.')
                payload={'model':'local-model','messages':[{'role':'system','content':'Write concise social video metadata. Do not invent facts. Return title, caption, description and hashtags.'},{'role':'user','content':prompt}],'temperature':0.7}
                req=urllib.request.Request('http://127.0.0.1:1234/v1/chat/completions',data=json.dumps(payload).encode(),headers={'Content-Type':'application/json'})
                with urllib.request.urlopen(req,timeout=90) as r: result=json.loads(r.read())
                return self._send({'text':result['choices'][0]['message']['content']})
            except Exception as e: return self._send({'error':'Local AI unavailable. Start the LM Studio local server at 127.0.0.1:1234. Details: '+str(e)},code=400)
        if p == '/api/youtube/connect':
            try: return self._send(start_youtube_connect())
            except Exception as e: return self._send({'error':str(e)}, code=400)
        if p == '/api/youtube/disconnect':
            try:
                YT_TOKEN_FILE.unlink(missing_ok=True)
                YT_CONNECT_STATE.update(status='disconnected', message='Disconnected from YouTube.', error='')
                return self._send({'ok':True})
            except Exception as e: return self._send({'error':str(e)}, code=400)
        if p == '/api/youtube/upload':
            try:
                filename = safe_name(body.get('filename',''))
                title = str(body.get('title') or '').strip()
                if not title: raise ValueError('Enter a YouTube title.')
                if not filename.lower().endswith('.mp4'): raise ValueError('Choose an exported MP4.')
                privacy = str(body.get('privacy') or 'private').lower()
                if privacy not in ('public','unlisted','private'): privacy = 'private'
                tags = [x.strip()[:100] for x in str(body.get('tags','')).split(',') if x.strip()][:30]
                job = YouTubeUploadJob(filename, title, str(body.get('description',''))[:5000], tags, privacy)
                YT_JOBS[job.id] = job
                return self._send({'ok':True,'id':job.id})
            except Exception as e: return self._send({'error':str(e)}, code=400)
        if p == '/api/instagram/config':
            try:
                app_id=str(body.get('app_id','')).strip()
                app_secret=str(body.get('app_secret','')).strip()
                if not app_id or not app_secret: raise ValueError('Enter both your Meta App ID and App Secret.')
                d=instagram_data(); d.update({'app_id':app_id,'app_secret':app_secret})
                save_instagram_data(d)
                return self._send({'ok':True,'redirect_uri':IG_REDIRECT_URI})
            except Exception as e: return self._send({'error':str(e)},code=400)
        if p == '/api/instagram/disconnect':
            try:
                d=instagram_data(); d.pop('access_token',None); d.pop('ig_user_id',None); d.pop('ig_username',None); d.pop('page_name',None)
                save_instagram_data(d); return self._send({'ok':True})
            except Exception as e: return self._send({'error':str(e)},code=400)
        if p == '/api/instagram/publish':
            try:
                filename=safe_name(body.get('filename',''))
                if not filename.lower().endswith('.mp4'): raise ValueError('Choose an MP4 export.')
                job=InstagramPublishJob(filename, str(body.get('caption',''))[:2200])
                IG_JOBS[job.id]=job
                return self._send({'ok':True,'id':job.id})
            except Exception as e: return self._send({'error':str(e)},code=400)
        self._send({"error": "not found"}, code=404)


PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Clipper Studio</title>
<style>
:root{--bg:#0e1116;--card:#171b22;--line:#262c36;--tx:#e8ebf0;--mut:#8b95a5;--acc:#7c5cff;--ok:#2ecc71;--bad:#ff5c5c;--warn:#f5b942}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--tx);font:15px/1.5 system-ui,"Segoe UI",Roboto,sans-serif}
.wrap{max-width:1100px;margin:0 auto;padding:24px 16px 80px}
h1{margin:0 0 4px;font-size:26px}
h2{margin:32px 0 12px;font-size:18px}
.sub{color:var(--mut);margin:0 0 18px}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:18px}
.chips{display:flex;flex-wrap:wrap;gap:8px;margin-bottom:16px}
.chip{padding:3px 10px;border-radius:999px;font-size:13px;border:1px solid var(--line);background:var(--card)}
.chip.ok{color:var(--ok);border-color:#1f5c3a}.chip.bad{color:var(--bad);border-color:#6b2a2a}
.warnbox{display:none;margin-bottom:16px;padding:12px 14px;border-radius:12px;background:#2a1f12;border:1px solid #6b4a1a;color:var(--warn)}
.tabs{display:flex;gap:8px;margin-bottom:14px}
.tab{padding:8px 16px;border-radius:10px;border:1px solid var(--line);background:transparent;color:var(--mut);cursor:pointer;font:inherit}
.tab.on{background:var(--acc);border-color:var(--acc);color:#fff}
.help{color:var(--mut);font-size:14px;margin:0 0 14px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:12px;margin-bottom:14px}
label{display:block;font-size:13px;color:var(--mut);margin-bottom:4px}
input[type=text],input[type=number],select,textarea{width:100%;padding:10px 12px;border-radius:10px;border:1px solid var(--line);background:#0e1116;color:var(--tx);font:inherit}textarea{resize:vertical}
.full{grid-column:1/-1}
.btn{padding:10px 18px;border-radius:10px;border:0;background:var(--acc);color:#fff;font:inherit;font-weight:600;cursor:pointer;text-decoration:none;display:inline-block}
.btn.ghost{background:transparent;border:1px solid var(--line);color:var(--tx);font-weight:500}
.btn.sm{padding:5px 10px;font-size:13px}
.btn.red{background:#c0392b}
.row{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.grow{flex:1}
.job{margin-bottom:12px}
.jobhead{display:flex;gap:10px;align-items:center;margin-bottom:8px}
.jt{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;max-width:60%}
.badge{padding:2px 10px;border-radius:999px;font-size:12px;font-weight:600;background:#2a3140}
.badge.running{background:#1d3b2a;color:var(--ok)}.badge.error{background:#3d1f1f;color:var(--bad)}
.badge.stopping{background:#3b2f12;color:var(--warn)}
pre.log{margin:0;max-height:220px;overflow:auto;background:#0b0e13;border:1px solid var(--line);border-radius:10px;padding:10px;font:12.5px/1.45 Consolas,monospace;white-space:pre-wrap;word-break:break-word;color:#b8c0cc}
.clips{display:grid;grid-template-columns:repeat(auto-fill,minmax(220px,1fr));gap:14px}
.clip{background:var(--card);border:1px solid var(--line);border-radius:14px;overflow:hidden}
.clip video{width:100%;max-height:400px;background:#000;display:block}
.cb{padding:10px 12px}
.ct{font-weight:600;font-size:14px;margin-bottom:2px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.cm{color:var(--mut);font-size:12px;margin-bottom:8px}
.empty{color:var(--mut);padding:18px;border:1px dashed var(--line);border-radius:12px}
#msg{display:none;margin-top:12px;padding:10px 12px;border-radius:10px;background:#3d1f1f;color:var(--bad)}
.foot{color:var(--mut);font-size:13px;margin-top:28px}
</style></head><body><div class="wrap">
<h1>Clipper Studio</h1>
<p class="sub">Paste a link, press start, get clips. No commands needed.</p>

<div class="chips" id="chips"></div>
<div class="warnbox" id="warn"></div>

<div class="card">
  <div class="tabs">
    <button class="tab on" data-tab="live">Live stream</button>
    <button class="tab" data-tab="video">Normal video</button>
  </div>

  <div id="p_live">
    <p class="help">Use this while a Twitch or YouTube stream is live. It clips when loudness and chat both spike. The first 2 minutes it only learns what normal looks like, so nothing is clipped then.</p>
    <div class="grid">
      <div class="full"><label>Stream link</label><input type="text" id="l_url" placeholder="https://www.twitch.tv/name  or  https://www.youtube.com/watch?v=..."></div>
      <div><label>How many clips</label><select id="l_sens"><option value="fewer">Fewer, stronger</option><option value="normal" selected>Normal</option><option value="more">More</option></select></div>
      <div><label>Shape</label><select id="l_layout"><option value="crop">Vertical (cropped)</option><option value="blur">Vertical (blurred background)</option></select></div>
      <div><label>Caption quality</label><select id="l_whisper"><option value="tiny">Fast (tiny)</option><option value="base" selected>Balanced (base)</option><option value="small">Best (small, slower)</option></select></div>
      <div><label>Clip length (seconds)</label><input type="number" id="l_length" value="30" min="10" max="90"></div>
      <div><label>Start before the moment (seconds)</label><input type="number" id="l_pre" value="20" min="0" max="60"></div>
    </div>
    <button class="btn" id="go_live">Start watching the stream</button>
  </div>

  <div id="p_video" style="display:none">
    <p class="help">Paste a video link, or the path of a file on this PC (for example C:\Videos\stream.mp4). It finds the loudest moments and, on YouTube, also what viewers replayed most.</p>
    <div class="grid">
      <div class="full"><label>Video link or file path</label><input type="text" id="v_url" placeholder="https://www.youtube.com/watch?v=...  or  C:\Videos\stream.mp4"></div>
      <div><label>Max clips</label><input type="number" id="v_count" value="8" min="1" max="30"></div>
      <div><label>How many clips</label><select id="v_sens"><option value="fewer">Fewer, stronger</option><option value="normal" selected>Normal</option><option value="more">More</option></select></div>
      <div><label>Shape</label><select id="v_layout"><option value="blur">Vertical (blurred background)</option><option value="crop">Vertical (cropped)</option><option value="horizontal">Wide (normal)</option></select></div>
      <div><label>Clip length (seconds)</label><input type="number" id="v_length" value="30" min="10" max="90"></div>
      <div><label>Start before the moment (seconds)</label><input type="number" id="v_pre" value="20" min="0" max="60"></div>
      <div><label>Captions</label><select id="v_caps"><option value="">No captions</option><option value="1">Add captions</option></select></div>
      <div><label>Caption quality</label><select id="v_whisper"><option value="tiny">Fast (tiny)</option><option value="base" selected>Balanced (base)</option><option value="small">Best (small, slower)</option></select></div>
    </div>
    <button class="btn" id="go_video">Find the best clips</button>
  </div>
  <div id="msg"></div>
</div>


<h2>Studio workspace</h2>
<div class="tabs" id="studioTabs">
 <button class="tab on" data-pane="discover">YouTube search</button><button class="tab" data-pane="library">Import & library</button><button class="tab" data-pane="editor">Quick editor</button><button class="tab" data-pane="covers">Cover creator</button><button class="tab" data-pane="writer">AI writing</button><button class="tab" data-pane="projects">Projects</button><button class="tab" data-pane="publish">Publishing</button>
</div>
<section class="card studioPane" id="pane_discover">
 <p class="help">Search public YouTube results by topic, title, or creator. Import only videos you own or have permission to edit and redistribute.</p>
 <div class="row"><input id="searchQ" type="text" placeholder="Search a topic or creator" style="flex:1"><button class="btn" id="searchBtn">Search YouTube</button></div><div id="searchResults" class="clips" style="margin-top:14px"></div>
</section>
<section class="card studioPane" id="pane_library" style="display:none">
 <p class="help">Import a video file from your PC. Imported files are stored in this project's input folder.</p>
 <div class="row"><input type="file" id="videoFile" accept="video/*"><button class="btn" id="uploadBtn">Import video</button><button class="btn ghost" id="refreshInput">Refresh</button></div><div id="inputList" style="margin-top:14px"></div>
</section>
<section class="card studioPane" id="pane_editor" style="display:none">
 <p class="help">Quick trim/export editor. Select an imported video or completed clip, set the in/out points, and export a vertical, square, or landscape MP4.</p>
 <div class="grid"><div class="full"><label>Source video filename or clip path</label><input id="editSource" type="text" placeholder="e.g. my_video.mp4 (from Input) or job-id/clip.mp4"></div><div><label>Start (seconds)</label><input id="editStart" type="number" value="0" min="0" step="0.1"></div><div><label>End (seconds)</label><input id="editEnd" type="number" value="30" min="0" step="0.1"></div><div><label>Aspect ratio</label><select id="editRatio"><option value="9:16">Vertical 9:16</option><option value="16:9">Landscape 16:9</option><option value="1:1">Square 1:1</option><option value="original">Original</option></select></div><div><label>Export filename</label><input id="editName" type="text" value="edited_clip.mp4"></div></div><button class="btn" id="exportBtn">Export edited video</button><div id="editResult" class="help" style="margin-top:12px"></div>
</section>
<section class="card studioPane" id="pane_covers" style="display:none">
 <p class="help">Extract a frame from your video as a JPG cover. You can use it as a thumbnail artwork base in another design tool.</p><div class="grid"><div class="full"><label>Source filename</label><input id="coverSource" type="text" placeholder="video.mp4"></div><div><label>Frame time (seconds)</label><input id="coverTime" type="number" value="2" min="0" step="0.1"></div></div><button class="btn" id="coverBtn">Create cover frame</button><div id="coverResult" style="margin-top:12px"></div>
</section>
<section class="card studioPane" id="pane_writer" style="display:none">
 <p class="help">Uses your local LM Studio server; no cloud AI API. Start the local server on port 1234 first.</p><label>Describe the clip and its main moment</label><input id="writePrompt" type="text" placeholder="A creator explains three ways to improve focus..." style="margin-bottom:12px"><button class="btn" id="writeBtn">Generate title, caption and hashtags</button><pre class="log" id="writeResult" style="margin-top:12px;min-height:80px"></pre>
</section>
<section class="card studioPane" id="pane_projects" style="display:none">
 <p class="help">Save project notes and source selection locally, then reopen them later.</p><div class="grid"><div><label>Project name</label><input id="projectName" type="text" placeholder="My Shorts project"></div><div><label>Source video</label><input id="projectSource" type="text" placeholder="video.mp4"></div><div class="full"><label>Notes / edit plan</label><input id="projectNotes" type="text" placeholder="Clip ideas, timestamps, planned edits..."></div></div><button class="btn" id="saveProject">Save project</button><div id="projectList" style="margin-top:14px"></div>
</section>
<section class="card studioPane" id="pane_publish" style="display:none">
 <h3 style="margin-top:0">YouTube uploads</h3>
 <p class="help">Connect your Google account with the official YouTube Data API. OAuth credentials and sign-in tokens stay on this PC and are encrypted with Windows DPAPI.</p>
 <div class="row"><button class="btn" id="connectYt">Connect YouTube</button><button class="btn ghost" id="disconnectYt">Disconnect</button><span id="ytStatus" class="help">Checking YouTube connection…</span></div>
 <p class="help" style="margin-top:10px">Setup: create a Google Cloud project, enable YouTube Data API v3, create an OAuth Client ID of type Desktop app, and put the downloaded JSON file in this folder named <code>client_secret.json</code>. Then restart Clipper Studio and click Connect YouTube.</p>
 <div class="divider" style="height:1px;background:var(--line);margin:18px 0"></div>
 <h3>Upload a clip to YouTube</h3>
 <div class="grid">
  <div class="full"><label>Exported MP4</label><select id="ytVideo"><option value="">Loading exports…</option></select></div>
  <div class="full"><label>Title (required, max 100 characters)</label><input id="ytTitle" type="text" maxlength="100" placeholder="Your video title"></div>
  <div class="full"><label>Description</label><textarea id="ytDescription" rows="4" maxlength="5000" placeholder="Video description and links…"></textarea></div>
  <div class="full"><label>Tags (comma separated)</label><input id="ytTags" type="text" placeholder="shorts, highlights, topic"></div>
  <div><label>Visibility</label><select id="ytPrivacy"><option value="private">Private</option><option value="unlisted">Unlisted</option><option value="public">Public</option></select></div>
 </div>
 <button class="btn" id="publishYt">Upload to YouTube</button><div id="ytPublishStatus" class="help" style="margin-top:12px"></div>
 <div class="divider" style="height:1px;background:var(--line);margin:22px 0"></div>
 <h3 style="margin-top:0">Instagram Reels</h3>
 <p class="help">Connect your Instagram Professional account through Meta. Your App Secret and access token are encrypted with Windows DPAPI on this PC. They are never sent to this chat.</p>
 <div class="grid">
  <div><label>Meta App ID</label><input id="igAppId" type="text" autocomplete="off" placeholder="Your Meta App ID"></div>
  <div><label>Meta App Secret</label><input id="igAppSecret" type="password" autocomplete="new-password" placeholder="Your Meta App Secret"></div>
 </div>
 <div class="row"><button class="btn" id="saveIgConfig">Save Meta app details</button><button class="btn" id="connectIg">Connect Instagram</button><button class="btn ghost" id="disconnectIg">Disconnect</button><span id="igStatus" class="help">Checking connection…</span></div>
 <p class="help" style="margin-top:12px">Meta OAuth redirect URI (add this exactly in your Meta app): <code id="igRedirect">http://localhost:8765/oauth/instagram/callback</code></p>
 <div class="divider" style="height:1px;background:var(--line);margin:18px 0"></div>
 <h3>Publish an exported Reel</h3>
 <div class="grid"><div class="full"><label>Exported MP4</label><select id="igVideo"><option value="">Loading exports…</option></select></div><div class="full"><label>Caption</label><textarea id="igCaption" rows="4" maxlength="2200" placeholder="Write your Reel caption and hashtags…"></textarea></div></div>
 <button class="btn" id="publishIg">Upload and publish Reel</button><div id="igPublishStatus" class="help" style="margin-top:12px"></div>
 <p class="help" style="margin-top:16px">Requirements: Instagram Business or Creator account linked to a Facebook Page; Meta app with Facebook Login and the permissions pages_show_list, pages_read_engagement, instagram_basic, instagram_content_publish. Standard access is suitable for app-role/test accounts; publishing for other users may require Meta App Review and Advanced Access.</p>
 <div class="row"><button class="btn ghost" id="openExports">Open exports folder</button></div>
</section>

<h2>Running and recent</h2>
<div id="jobs"></div>
<div class="empty" id="nojobs">Nothing running yet.</div>

<div class="row" style="margin-top:32px"><h2 style="margin:0">Your clips</h2><span class="grow"></span><button class="btn ghost sm" id="openf">Open clips folder</button></div>
<div class="clips" id="clips" style="margin-top:12px"></div>
<div class="empty" id="noclips" style="margin-top:12px">No clips yet. New clips appear here by themselves.</div>

<p class="foot">First captioned clip: the caption model downloads once (about 150 MB to 500 MB), so that clip takes longer. Press Stop on a live job before closing this window so it can finish its last clip.</p>
</div>
<script>
const $ = s => document.querySelector(s);
async function api(path, body) {
  const r = await fetch(path, body ? {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)} : undefined);
  return r.json();
}
let tab = 'live';
document.querySelectorAll('.tab').forEach(b => b.onclick = () => {
  tab = b.dataset.tab;
  document.querySelectorAll('.tab').forEach(x => x.classList.toggle('on', x === b));
  $('#p_live').style.display = tab === 'live' ? '' : 'none';
  $('#p_video').style.display = tab === 'video' ? '' : 'none';
  $('#msg').style.display = 'none';
});
function showMsg(t) { const m = $('#msg'); m.textContent = t; m.style.display = t ? 'block' : 'none'; }
async function start(body) {
  showMsg('');
  const r = await api('/api/start', body);
  if (r.error) return showMsg(r.error);
  pollJobs();
}
$('#go_live').onclick = () => start({kind: 'live', url: $('#l_url').value, sens: $('#l_sens').value,
  layout: $('#l_layout').value, whisper: $('#l_whisper').value, length: $('#l_length').value, pre: $('#l_pre').value});
$('#go_video').onclick = () => start({kind: 'video', url: $('#v_url').value, count: $('#v_count').value,
  sens: $('#v_sens').value, layout: $('#v_layout').value, length: $('#v_length').value, pre: $('#v_pre').value,
  captions: !!$('#v_caps').value, whisper: $('#v_whisper').value});
$('#openf').onclick = () => api('/api/open_folder', {});


// Studio workspace navigation and actions
const studioButtons=[...document.querySelectorAll('#studioTabs .tab')];
studioButtons.forEach(b=>b.onclick=()=>{studioButtons.forEach(x=>x.classList.toggle('on',x===b));document.querySelectorAll('.studioPane').forEach(p=>p.style.display=p.id==='pane_'+b.dataset.pane?'':'none');});
async function post(path,body){const r=await fetch(path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});return r.json();}
function esc(s){return String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}
$('#searchBtn').onclick=async()=>{const box=$('#searchResults');box.textContent='Searching…';const r=await post('/api/search',{query:$('#searchQ').value});if(r.error){box.textContent=r.error;return;}box.innerHTML='';r.results.forEach(v=>{const c=document.createElement('div');c.className='clip';c.innerHTML=`<div class="cb"><div class="ct">${esc(v.title)}</div><div class="cm">${esc(v.channel)} · ${v.duration?Math.round(v.duration)+' sec':'duration unknown'} · ${v.views?Number(v.views).toLocaleString()+' views':''}</div><div class="row"><button class="btn sm importSearch">Use link in clipper</button></div></div>`;c.querySelector('button').onclick=()=>{document.querySelector('[data-tab="video"]').click();$('#v_url').value=v.url;window.scrollTo({top:0,behavior:'smooth'});};box.appendChild(c);});if(!r.results.length)box.textContent='No results found.';};
async function refreshInput(){const a=await api('/api/input');$('#inputList').innerHTML=a.length?a.map(x=>`<div class="row" style="padding:7px 0;border-bottom:1px solid var(--line)"><span>${esc(x.name)}</span><span class="grow"></span><span class="cm">${fmtSize(x.size)}</span><button class="btn ghost sm useEdit">Use in editor</button><button class="btn ghost sm useClip">Use in clipper</button></div>`).join(''):'No imported videos yet.';[...$('#inputList').querySelectorAll('.row')].forEach((el,i)=>{el.querySelector('.useEdit').onclick=()=>{$('#editSource').value=a[i].name;$('#coverSource').value=a[i].name;$('#projectSource').value=a[i].name;};el.querySelector('.useClip').onclick=()=>{document.querySelector('[data-tab="video"]').click();$('#v_url').value='input/'+a[i].name;window.scrollTo({top:0,behavior:'smooth'});};});}
$('#uploadBtn').onclick=async()=>{const f=$('#videoFile').files[0];if(!f)return alert('Choose a video first.');if(f.size>2*1024*1024*1024)return alert('Maximum file size is 2 GB.');$('#uploadBtn').disabled=true;try{const data=await new Promise((resolve,reject)=>{const r=new FileReader();r.onload=()=>resolve(r.result.split(',')[1]);r.onerror=reject;r.readAsDataURL(f);});const out=await post('/api/upload_file',{name:f.name,data});if(out.error)alert(out.error);else{alert('Imported: '+out.name);refreshInput();}}catch(e){alert(String(e));}finally{$('#uploadBtn').disabled=false;}};
$('#refreshInput').onclick=refreshInput;
$('#exportBtn').onclick=async()=>{const r=await post('/api/edit',{source:$('#editSource').value,start:$('#editStart').value,end:$('#editEnd').value,ratio:$('#editRatio').value,name:$('#editName').value});$('#editResult').textContent=r.error||'Export ready: '+r.file+' — '+location.origin+r.url;};
$('#coverBtn').onclick=async()=>{const r=await post('/api/cover',{source:$('#coverSource').value,time:$('#coverTime').value});$('#coverResult').innerHTML=r.error?esc(r.error):`<img src="${r.url}" style="max-width:100%;max-height:360px;border-radius:10px"><p><a class="btn sm" href="${r.url}?dl=1">Download cover JPG</a></p>`;};
$('#writeBtn').onclick=async()=>{const r=await post('/api/ai_write',{prompt:$('#writePrompt').value});$('#writeResult').textContent=r.error||r.text;};
async function refreshProjects(){const a=await api('/api/projects');$('#projectList').innerHTML=a.length?a.map(p=>`<div class="row" style="padding:7px 0;border-bottom:1px solid var(--line)"><b>${esc(p.name)}</b><span class="grow"></span><span class="cm">${esc(p.updated)}</span><button class="btn ghost sm" data-id="${esc(p.id)}">Open</button></div>`).join(''):'No saved projects yet.';$('#projectList').querySelectorAll('button').forEach(b=>b.onclick=async()=>{const p=await post('/api/project_get',{id:b.dataset.id});if(p.error)return alert(p.error);$('#projectName').value=p.name;$('#projectSource').value=p.source;$('#projectNotes').value=p.notes;$('#saveProject').dataset.id=p.id;});}
$('#saveProject').onclick=async()=>{const r=await post('/api/project_save',{id:$('#saveProject').dataset.id||'',name:$('#projectName').value,source:$('#projectSource').value,notes:$('#projectNotes').value});if(r.error)alert(r.error);else{ $('#saveProject').dataset.id=r.project.id;refreshProjects();alert('Project saved locally.');}};
$('#openExports').onclick=()=>post('/api/open_folder',{folder:'exports'});
async function refreshYouTube(){
  const s=await api('/api/youtube/status');
  if(s.error){$('#ytStatus').textContent=s.error;return;}
  $('#ytStatus').textContent=s.connected?'Connected to YouTube':'Not connected — add client_secret.json, then connect.';
  $('#disconnectYt').style.display=s.connected?'':'none';
  const ex=await api('/api/exports');
  const sel=$('#ytVideo'), keep=sel.value;
  sel.innerHTML='<option value="">Choose an exported MP4</option>'+ex.map(x=>`<option value="${esc(x.name)}">${esc(x.name)} · ${fmtSize(x.size)}</option>`).join('');
  if(ex.some(x=>x.name===keep))sel.value=keep;
}
$('#connectYt').onclick=async()=>{const r=await post('/api/youtube/connect',{});if(r.error){$('#ytStatus').textContent=r.error;return;}$('#ytStatus').textContent='Google sign-in is opening in your browser…';const check=async()=>{const s=await api('/api/youtube/connect/status');$('#ytStatus').textContent=s.message||s.status;if(s.status==='connected'){refreshYouTube();return;}if(s.status==='error')return;setTimeout(check,1500);};check();};
$('#disconnectYt').onclick=async()=>{const r=await post('/api/youtube/disconnect',{});if(r.error)alert(r.error);else refreshYouTube();};
$('#publishYt').onclick=async()=>{
  const filename=$('#ytVideo').value, title=$('#ytTitle').value.trim();
  if(!filename)return alert('Choose an exported MP4 first.');
  if(!title)return alert('Enter a YouTube title.');
  if(!confirm('Upload this video to YouTube with the selected visibility?'))return;
  $('#publishYt').disabled=true;$('#ytPublishStatus').textContent='Starting YouTube upload…';
  const r=await post('/api/youtube/upload',{filename,title,description:$('#ytDescription').value,tags:$('#ytTags').value,privacy:$('#ytPrivacy').value});
  if(r.error){$('#ytPublishStatus').textContent=r.error;$('#publishYt').disabled=false;return;}
  const id=r.id;
  const poll=async()=>{
    const jobs=await api('/api/youtube/jobs'), j=jobs.find(x=>x.id===id);
    if(!j){$('#ytPublishStatus').textContent='Upload status unavailable.';$('#publishYt').disabled=false;return;}
    $('#ytPublishStatus').textContent=j.message;
    if(j.status==='uploaded'){if(j.url)$('#ytPublishStatus').innerHTML='Upload complete: <a target="_blank" rel="noopener" href="'+esc(j.url)+'">Open YouTube video</a>. YouTube processing may continue.';$('#publishYt').disabled=false;return;}
    if(j.status==='error'){ $('#publishYt').disabled=false;return;}
    setTimeout(poll,1800);
  };poll();
};
async function refreshInstagram(){
  const s=await api('/api/instagram/status');
  if(s.error){$('#igStatus').textContent=s.error;return;}
  $('#igRedirect').textContent=s.redirect_uri;
  $('#igStatus').textContent=s.connected?'Connected: @'+(s.account||'Instagram account'):'Not connected — save Meta app details, then connect.';
  $('#disconnectIg').style.display=s.connected?'':'none';
  const ex=await api('/api/exports');
  const sel=$('#igVideo'), keep=sel.value;
  sel.innerHTML='<option value="">Choose an exported MP4</option>'+ex.map(x=>`<option value="${esc(x.name)}">${esc(x.name)} · ${fmtSize(x.size)}</option>`).join('');
  if(ex.some(x=>x.name===keep))sel.value=keep;
}
$('#saveIgConfig').onclick=async()=>{const r=await post('/api/instagram/config',{app_id:$('#igAppId').value,app_secret:$('#igAppSecret').value});if(r.error)alert(r.error);else{ $('#igAppSecret').value=''; alert('Meta app details saved securely on this PC.');refreshInstagram();}};
$('#connectIg').onclick=()=>{window.location.href='/oauth/instagram/start';};
$('#disconnectIg').onclick=async()=>{const r=await post('/api/instagram/disconnect',{});if(r.error)alert(r.error);else refreshInstagram();};
$('#publishIg').onclick=async()=>{const filename=$('#igVideo').value;if(!filename)return alert('Choose an exported MP4 first.');if(!confirm('Publish this video as an Instagram Reel now?'))return;$('#publishIg').disabled=true;$('#igPublishStatus').textContent='Starting upload…';const r=await post('/api/instagram/publish',{filename,caption:$('#igCaption').value});if(r.error){$('#igPublishStatus').textContent=r.error;$('#publishIg').disabled=false;return;}const id=r.id;const poll=async()=>{const jobs=await api('/api/instagram/jobs');const j=jobs.find(x=>x.id===id);if(!j){$('#igPublishStatus').textContent='Upload status unavailable.';$('#publishIg').disabled=false;return;}$('#igPublishStatus').textContent=j.message;if(j.status==='published'){if(j.permalink)$('#igPublishStatus').innerHTML='Published successfully: <a target="_blank" rel="noopener" href="'+esc(j.permalink)+'">Open Reel</a>';$('#publishIg').disabled=false;refreshInstagram();return;}if(j.status==='error'){ $('#publishIg').disabled=false;return;}setTimeout(poll,2500);};poll();};
const params=new URLSearchParams(location.search);if(params.has('instagram_connected')){history.replaceState({},'',location.pathname);alert('Instagram connected successfully.');}if(params.has('instagram_error')){alert('Instagram connection error: '+params.get('instagram_error'));history.replaceState({},'',location.pathname);}
refreshInstagram();refreshYouTube();
refreshInput();refreshProjects();

async function pollCheck() {
  const c = await api('/api/check');
  const names = {ffmpeg: 'ffmpeg', ffprobe: 'ffprobe', 'yt-dlp': 'yt-dlp', 'faster-whisper': 'captions (faster-whisper)', numpy: 'numpy'};
  $('#chips').innerHTML = '';
  const bad = [];
  for (const k in names) {
    const s = document.createElement('span');
    s.className = 'chip ' + (c[k] ? 'ok' : 'bad');
    s.textContent = (c[k] ? '✓ ' : '✗ ') + names[k];
    $('#chips').appendChild(s);
    if (!c[k]) bad.push(k);
  }
  const w = $('#warn');
  if (bad.length) {
    w.style.display = 'block';
    w.textContent = bad.some(k => k.startsWith('ffm'))
      ? 'ffmpeg is missing. Close this window, then double-click start.bat again. It will install it.'
      : 'Something is missing (' + bad.join(', ') + '). Close this window and double-click start.bat again to install it.';
  } else w.style.display = 'none';
}

const jobEls = {};
async function pollJobs() {
  const jobs = await api('/api/jobs');
  $('#nojobs').style.display = jobs.length ? 'none' : 'block';
  jobs.forEach(j => {
    let el = jobEls[j.id];
    if (!el) {
      el = document.createElement('div');
      el.className = 'card job';
      el.innerHTML = '<div class="jobhead"><span class="badge"></span><span class="jt"></span><span class="grow"></span><button class="btn red sm stop">Stop</button></div><pre class="log"></pre>';
      el.querySelector('.stop').onclick = () => api('/api/stop', {id: j.id}).then(pollJobs);
      $('#jobs').prepend(el);
      jobEls[j.id] = el;
    }
    el.querySelector('.jt').textContent = j.label;
    const b = el.querySelector('.badge');
    b.textContent = j.status;
    b.className = 'badge ' + j.status;
    el.querySelector('.stop').style.display = j.status === 'running' ? '' : 'none';
    const pre = el.querySelector('.log');
    const atBottom = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 20;
    pre.textContent = j.tail.join('\n');
    if (atBottom) pre.scrollTop = pre.scrollHeight;
  });
}

const clipEls = {};
function fmtSize(n) { return n > 1048576 ? (n / 1048576).toFixed(1) + ' MB' : Math.round(n / 1024) + ' KB'; }
function mkClip(c) {
  const url = '/clips/' + c.path.split('/').map(encodeURIComponent).join('/');
  const el = document.createElement('div');
  el.className = 'clip';
  el.innerHTML = '<video controls preload="metadata"></video><div class="cb"><div class="ct"></div><div class="cm"></div><div class="row"><a class="btn sm" download>Download</a><button class="btn ghost sm del">Delete</button></div></div>';
  el.querySelector('video').src = url;
  el.querySelector('.ct').textContent = c.title;
  el.querySelector('.cm').textContent = fmtSize(c.size) + ' · ' + new Date(c.mtime * 1000).toLocaleString();
  el.querySelector('a').href = url + '?dl=1';
  el.querySelector('.del').onclick = async () => {
    if (confirm('Delete this clip?')) { await api('/api/delete', {path: c.path}); pollClips(); }
  };
  return el;
}
async function pollClips() {
  const clips = await api('/api/clips');
  const keep = new Set(clips.map(c => c.path));
  for (const p of Object.keys(clipEls)) if (!keep.has(p)) { clipEls[p].remove(); delete clipEls[p]; }
  clips.slice().reverse().forEach(c => {
    if (clipEls[c.path]) return;
    clipEls[c.path] = mkClip(c);
    $('#clips').prepend(clipEls[c.path]);
  });
  $('#noclips').style.display = clips.length ? 'none' : 'block';
}

pollCheck(); pollJobs(); pollClips();
setInterval(pollJobs, 2000);
setInterval(pollClips, 5000);
setInterval(pollCheck, 30000);
</script></body></html>
"""


def main():
    try:
        srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError:
        sys.exit(f"Port {PORT} is busy. Close the other Clipper Studio window first.")
    print(f"Clipper Studio is running at http://localhost:{PORT}")
    print("Keep this window open while you use it. Close it to quit.")
    threading.Timer(1.0, lambda: webbrowser.open(f"http://localhost:{PORT}")).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        for j in JOBS.values():
            if j.status == "running":
                j.kill()


if __name__ == "__main__":
    main()
