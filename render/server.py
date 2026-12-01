"""RepoAI Step 0 part B2 probe. Throwaway. Standard library only.
One core, two entry points (Render web service, Vercel function).
Needs the env var PROBE_KEY (your own secret). Optional: GITHUB_TOKEN.
"""
import hmac
import io
import json
import os
import platform
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ZIP_BASE = os.environ.get("PROBE_ZIP_BASE", "https://github.com")
API_BASE = os.environ.get("PROBE_API_BASE", "https://api.github.com")
RAW_BASE = os.environ.get("PROBE_RAW_BASE", "https://raw.githubusercontent.com")
PROCESS_START = time.time()
REQUESTS = [0]
HINTS = ["VERCEL", "VERCEL_REGION", "RENDER", "RENDER_SERVICE_NAME"]

MAX_FILE = 256 * 1024
BINARY_EXT = {
    ".png", ".jpg", ".jpeg", ".gif", ".ico", ".svg", ".pdf", ".zip", ".gz", ".tar",
    ".jar", ".class", ".exe", ".dll", ".so", ".dylib", ".bin", ".woff", ".woff2",
    ".ttf", ".eot", ".mp3", ".mp4", ".mov", ".webm", ".whl", ".pyc", ".lock",
}
SRC_EXT = {
    ".py", ".js", ".ts", ".jsx", ".tsx", ".java", ".go", ".rb", ".rs", ".c", ".cc",
    ".cpp", ".h", ".cs", ".php", ".kt", ".swift",
}
TEXT_EXT = SRC_EXT | {
    ".md", ".json", ".yml", ".yaml", ".toml", ".txt", ".cfg", ".ini", ".html",
    ".css", ".sql", ".sh", ".rst",
}
MANIFESTS = {
    "readme.md", "package.json", "pyproject.toml", "setup.py", "requirements.txt",
    "dockerfile", "go.mod", "pom.xml", "cargo.toml", "makefile",
}
IMPORT_RE = re.compile(
    rb"^\s*(?:import\s+\S+|from\s+\S+\s+import\s+|#include\s+[<\"]|using\s+[\w.]+;|"
    rb"(?:const|let|var)\s+\w+\s*=\s*require\()",
    re.M,
)
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
REF_RE = re.compile(r"^[A-Za-z0-9_./-]{1,100}$")


def valid_target(repo, ref):
    """Reject anything that is not a plain OWNER/REPO and a plain ref (no dot-only parts, no '..')."""
    if not REPO_RE.match(repo) or not REF_RE.match(ref):
        return False
    if any(p in (".", "..") for p in repo.split("/")):
        return False
    return ".." not in ref


def read_file(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except Exception:
        return None


def mem_status():
    """Current and peak resident memory in MB (Linux only)."""
    out = {}
    s = read_file("/proc/self/status")
    if s:
        for line in s.splitlines():
            if line.startswith(("VmRSS", "VmHWM")):
                k, v = line.split(":", 1)
                out[k] = round(int(v.split()[0]) / 1024, 1)
    return out


def env_info():
    return {
        "python": platform.python_version(),
        "os": platform.platform(),
        "cpu_count": os.cpu_count(),
        "cgroup_cpu_max": read_file("/sys/fs/cgroup/cpu.max"),
        "cgroup_memory_max": read_file("/sys/fs/cgroup/memory.max"),
        "memory_mb": mem_status(),
        "instance_age_s": round(time.time() - PROCESS_START, 1),
        "requests_before_this": REQUESTS[0],
        "hints": {k: os.environ[k] for k in HINTS if k in os.environ},
    }


def http_get(url, timeout=250):
    req = urllib.request.Request(url, headers={"User-Agent": "repoai-probe"})
    token = os.environ.get("GITHUB_TOKEN")
    if token and url.startswith(API_BASE):
        req.add_header("Authorization", "Bearer " + token)
    return urllib.request.urlopen(req, timeout=timeout)


def rate_limit():
    try:
        with http_get(f"{API_BASE}/rate_limit") as r:
            c = json.loads(r.read())["resources"]["core"]
            return {"limit": c.get("limit"), "remaining": c.get("remaining"), "used": c.get("used")}
    except Exception as e:
        return {"error": str(e)[:120]}


def download_zip(repo, ref):
    t, c = time.perf_counter(), time.process_time()
    buf = io.BytesIO()
    with http_get(f"{ZIP_BASE}/{repo}/archive/{ref}.zip") as r:
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            buf.write(chunk)
    return buf, {
        "download_s": round(time.perf_counter() - t, 2),
        "download_cpu_s": round(time.process_time() - c, 2),
        "zip_mb": round(buf.tell() / 1048576, 1),
    }


def walk_zip(buf, collect_names=False):
    t, c = time.perf_counter(), time.process_time()
    s = dict(entries=0, files_read=0, bytes_read=0, lines=0, import_lines=0,
             skipped_binary=0, skipped_large=0, skipped_other=0)
    names = set()
    sha = None
    with zipfile.ZipFile(buf) as z:
        first = z.namelist()[0].split("/")[0]
        cand = first.rsplit("-", 1)[-1]
        sha = cand if re.fullmatch(r"[0-9a-f]{40}", cand) else None
        for info in z.infolist():
            if info.is_dir():
                continue
            s["entries"] += 1
            name = info.filename.split("/", 1)[-1]
            if collect_names:
                names.add(name)
            ext = os.path.splitext(name)[1].lower()
            if ext in BINARY_EXT:
                s["skipped_binary"] += 1
            elif info.file_size > MAX_FILE:
                s["skipped_large"] += 1
            elif ext not in TEXT_EXT and os.path.basename(name).lower() not in MANIFESTS:
                s["skipped_other"] += 1
            else:
                data = z.read(info)
                s["files_read"] += 1
                s["bytes_read"] += len(data)
                s["lines"] += data.count(b"\n")
                if ext in SRC_EXT:
                    s["import_lines"] += len(IMPORT_RE.findall(data))
    out = dict(s)
    out["bytes_read_mb"] = round(out.pop("bytes_read") / 1048576, 1)
    out["walk_parse_s"] = round(time.perf_counter() - t, 2)
    out["walk_parse_cpu_s"] = round(time.process_time() - c, 2)
    out["commit_sha_from_zip"] = sha
    return out, names, sha


def run_zip(repo, ref):
    t = time.perf_counter()
    buf, d = download_zip(repo, ref)
    w, _, _ = walk_zip(buf)
    d.update(w)
    d["total_s"] = round(time.perf_counter() - t, 2)
    return d


def fetch_tree(repo, ref):
    with http_get(f"{API_BASE}/repos/{repo}/git/trees/{ref}?recursive=1") as r:
        body = r.read()
        data = json.loads(body)
    return data, len(body)


def rank(blobs):
    def key(b):
        base = os.path.basename(b["path"]).lower()
        return (0 if base in MANIFESTS else 1, b["path"].count("/"), b.get("size", 0))
    ok = []
    for b in blobs:
        ext = os.path.splitext(b["path"])[1].lower()
        base = os.path.basename(b["path"]).lower()
        if ext in BINARY_EXT or b.get("size", 0) > MAX_FILE:
            continue
        if ext in TEXT_EXT or base in MANIFESTS:
            ok.append(b)
    return sorted(ok, key=key)


def run_list(repo, ref, n, workers=8):
    out = {"rate_before": rate_limit()}
    t = time.perf_counter()
    data, size = fetch_tree(repo, ref)
    out["list_s"] = round(time.perf_counter() - t, 2)
    out["list_response_mb"] = round(size / 1048576, 2)
    blobs = [e for e in data.get("tree", []) if e.get("type") == "blob"]
    out["files_in_list"] = len(blobs)
    out["list_truncated"] = data.get("truncated")
    chosen = rank(blobs)[:n]

    def fetch(b):
        url = f"{RAW_BASE}/{repo}/{ref}/{urllib.parse.quote(b['path'])}"
        try:
            with http_get(url) as r:
                return r.status, len(r.read())
        except urllib.error.HTTPError as e:
            return e.code, 0
        except Exception:
            return 0, 0

    t1 = time.perf_counter()
    with ThreadPoolExecutor(max_workers=workers) as ex:
        res = list(ex.map(fetch, chosen))
    out["fetch_s"] = round(time.perf_counter() - t1, 2)
    out["total_s"] = round(time.perf_counter() - t, 2)
    st = {}
    for code, _ in res:
        st[str(code)] = st.get(str(code), 0) + 1
    out["fetch_status_counts"] = st
    out["files_fetched"] = sum(1 for c, _ in res if c == 200)
    out["bytes_fetched_kb"] = round(sum(b for _, b in res) / 1024, 1)
    out["rate_after"] = rate_limit()
    return out


def run_compare(repo, ref):
    buf, d = download_zip(repo, ref)
    w, names, sha = walk_zip(buf, collect_names=True)
    d.update(w)
    pin = sha or ref
    data, _ = fetch_tree(repo, pin)
    tree = {e["path"]: e for e in data.get("tree", []) if e.get("type") == "blob"}
    only_tree = sorted(set(tree) - names)
    only_zip = sorted(names - set(tree))
    modes, folders = {}, {}
    for p in only_tree:
        m = tree[p].get("mode", "?")
        modes[m] = modes.get(m, 0) + 1
        top = p.split("/", 1)[0]
        folders[top] = folders.get(top, 0) + 1
    d.update({
        "tree_pinned_to": pin,
        "files_in_tree": len(tree),
        "tree_truncated": data.get("truncated"),
        "in_tree_not_in_zip": len(only_tree),
        "in_zip_not_in_tree": len(only_zip),
        "in_tree_only_by_mode": modes,
        "in_tree_only_top_folders": dict(sorted(folders.items(), key=lambda kv: -kv[1])[:10]),
        "sample_in_tree_only": only_tree[:15],
        "sample_in_zip_only": only_zip[:15],
    })
    return d


def handle(q, headers):
    mode = q.get("mode", "")
    if mode == "ping":
        return 200, {"ok": True, "instance_age_s": round(time.time() - PROCESS_START, 1)}
    key = os.environ.get("PROBE_KEY")
    if not key:
        return 503, {"error": "PROBE_KEY is not set on the server"}
    if not hmac.compare_digest(headers.get("x-probe-key", "").encode(), key.encode()):
        return 403, {"error": "bad key"}
    pre = env_info()
    REQUESTS[0] += 1
    t = time.perf_counter()
    cpu = time.process_time()
    if mode == "info":
        res = {}
    else:
        repo, ref = q.get("repo", ""), q.get("ref", "HEAD")
        if mode not in ("zip", "list", "compare") or not valid_target(repo, ref):
            return 400, {"error": "use mode=ping|info|zip|list|compare, repo=OWNER/REPO, optional ref"}
        try:
            if mode == "zip":
                res = run_zip(repo, ref)
            elif mode == "list":
                res = run_list(repo, ref, max(1, min(int(q.get("n", "50")), 200)))
            else:
                res = run_compare(repo, ref)
        except urllib.error.HTTPError as e:
            return 502, {"error": f"upstream HTTP {e.code} {e.reason}", "mode": mode, "before": pre}
        except Exception as e:
            return 500, {"error": f"{type(e).__name__}: {str(e)[:200]}", "mode": mode, "before": pre}
    res.update({
        "mode": mode,
        "repo": q.get("repo"),
        "ref_requested": q.get("ref", "HEAD"),
        "request_wall_s": round(time.perf_counter() - t, 2),
        "request_cpu_s": round(time.process_time() - cpu, 2),
        "before": pre,
        "memory_after_mb": mem_status(),
        "when_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    })
    return 200, res


def dispatch(h):
    u = urllib.parse.urlparse(h.path)
    q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
    if u.path in ("/", "/health"):
        status, body = 200, {"ok": True, "service": "repoai-probe"}
    else:
        status, body = handle(q, h.headers)
    data = json.dumps(body, indent=2).encode()
    h.send_response(status)
    h.send_header("Content-Type", "application/json")
    h.send_header("Content-Length", str(len(data)))
    h.end_headers()
    h.wfile.write(data)


# ---- entry point: Render web service (long-running process) ----
class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        dispatch(self)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "10000"))
    print(f"repoai-probe listening on 0.0.0.0:{port}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
