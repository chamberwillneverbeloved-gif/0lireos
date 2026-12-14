"""Runs the unchanged app.py on Android: no python/yt-dlp executables exist, so run them in-process."""
import io, os, queue, runpy, subprocess, sys, threading, traceback, webbrowser

PY = "python-inproc"
local = threading.local()
lock = threading.Lock()  # sys.argv and cwd are process-wide, so one job at a time
RealPopen, real_run = subprocess.Popen, subprocess.run


class Router(io.TextIOBase):
    def __init__(self, real): self.real = real
    def write(self, s): return (getattr(local, "out", None) or self.real).write(s)
    def flush(self): pass


class Lines(io.TextIOBase):
    def __init__(self): self.q, self.buf = queue.Queue(), ""
    def write(self, s):
        *done, self.buf = (self.buf + s).replace("\r", "\n").split("\n")
        for line in done: self.q.put(line + "\n")
        return len(s)


def ours(cmd):
    return isinstance(cmd, (list, tuple)) and cmd and cmd[0] in (PY, "yt-dlp")


def execute(cmd, out, cwd=None):
    args = [str(c) for c in cmd[1:]]
    if cmd[0] == PY and args[0] == "-u": args = args[1:]
    old_out, old_argv, old_cwd = getattr(local, "out", None), sys.argv, os.getcwd()
    local.out = out
    try:
        if cwd: os.chdir(cwd)
        if cmd[0] == "yt-dlp" or args[:2] == ["-m", "yt_dlp"]:
            import yt_dlp
            yt_dlp.main(args if cmd[0] == "yt-dlp" else args[2:])
        else:
            sys.argv = args
            runpy.run_path(args[0], run_name="__main__")
        return 0
    except SystemExit as e:
        if isinstance(e.code, str): out.write(e.code + "\n")
        return e.code if isinstance(e.code, int) else int(bool(e.code))
    except BaseException:
        out.write(traceback.format_exc())
        return 1
    finally:
        local.out, sys.argv = old_out, old_argv
        os.chdir(old_cwd)


class Job:
    """Stands in for Popen when app.py starts a clipper script."""
    pid = 0
    def __init__(self, cmd, cwd):
        self.code, self.lines = None, Lines()
        self.stdout = iter(self.lines.q.get, None)
        threading.Thread(target=self._go, args=(cmd, cwd), daemon=True).start()
    def _go(self, cmd, cwd):
        with lock:
            self.code = execute(cmd, self.lines, cwd)
        self.lines.write("\n")
        self.lines.q.put(None)
    def poll(self): return self.code
    def wait(self, timeout=None): return self.code
    def kill(self): self.lines.write("Stop is not supported on Android; close the app to stop.\n")


class Popen(RealPopen):
    def __new__(cls, cmd, *a, **k):
        if ours(cmd): return Job(cmd, k.get("cwd"))
        return super().__new__(cls)


def run(cmd, *a, **k):
    if not ours(cmd): return real_run(cmd, *a, **k)
    out = io.StringIO()
    code = execute(cmd, out, k.get("cwd"))
    if code and k.get("check"): raise subprocess.CalledProcessError(code, cmd, out.getvalue())
    return subprocess.CompletedProcess(cmd, code, out.getvalue(), out.getvalue() if code else "")


def start(app_dir, native_dir, lib_path):
    bin_dir = os.path.join(app_dir, "bin")
    os.makedirs(bin_dir, exist_ok=True)
    for name in ("ffmpeg", "ffprobe"):
        link = os.path.join(bin_dir, name)
        if os.path.lexists(link): os.remove(link)
        os.symlink(os.path.join(native_dir, f"lib{name}.so"), link)
    stub = os.path.join(bin_dir, "yt-dlp")  # only so shutil.which() finds it
    with open(stub, "w") as f: f.write("")
    os.chmod(stub, 0o755)
    import certifi
    os.environ.update(PATH=bin_dir + os.pathsep + os.environ.get("PATH", ""),
                      LD_LIBRARY_PATH=lib_path, SSL_CERT_FILE=certifi.where(), TMPDIR=app_dir)
    sys.executable = PY
    sys.stdout, sys.stderr = Router(sys.stdout), Router(sys.stderr)
    subprocess.Popen, subprocess.run = Popen, run
    webbrowser.open = lambda *a, **k: False
    sys.path.insert(0, app_dir)
    os.chdir(app_dir)
    import app
    with open(os.path.join(app_dir, "mobile.html"), encoding="utf-8") as f:
        app.PAGE = f.read()  # phone screen instead of the desktop one
    app.main()
