"""Build a source ZIP from reviewed Git content only."""
import hashlib, re, subprocess, sys, zipfile
from pathlib import Path

version="0.2.0-beta"
files=sorted("""codex_bridge.py test_bridge.py devcheck.py ui.html README.md LICENSE CONTRIBUTING.md
test_devcheck.py flow.mjs browser_test.py release.py .gitignore
.github/ISSUE_TEMPLATE/report.md .github/pull_request_template.md""".split())

def git(*args):
    return subprocess.check_output(["git",*args])

def require(ok,message):
    if not ok: raise SystemExit(message)

def build(check):
    require(git("ls-files").decode().splitlines()==files,"Review file list")
    if not check: require(not git("status","--porcelain"),"Dirty tree")
    data={}
    for name in files:
        require(git("ls-files","-s",name).startswith(b"100644 "),name)
        body=git("show",(":" if check else "HEAD:")+name)
        content=body.decode()
        pattern=r'(?i)(?:sk-[a-z0-9_-]{15,}|gh[pousr]_[a-z0-9]{20,}|github_pat_[a-z0-9_]{20,}|AKIA[A-Z0-9]{16}|-----BEGIN [A-Z ]*PRIVATE KEY|(?:password|api[_-]?key|secret|token)\s*[:=]\s*["\x27][^"\x27]{8,}|/(?:Users|home|workspace)/[^/\s]+/|[\w.+-]+@[\w.-]+\.[a-z]{2,})'
        require(not re.search(pattern,content.replace("demo@example.invalid","")),name+" requires review")
        data["DevCheck/"+name]=body
    print("Reviewed patterns and manifest:",len(data))
    if check: return
    out=Path("HARU-LAB-DevCheck-"+version+".zip")
    with zipfile.ZipFile(out,"w") as z:
        for name,body in data.items():
            info=zipfile.ZipInfo(name)
            info.create_system=3
            info.external_attr=0o100644<<16
            z.writestr(info,body,compress_type=zipfile.ZIP_DEFLATED)
    with zipfile.ZipFile(out) as z:
        require(z.testzip() is None and z.namelist()==list(data),"ZIP integrity")
        for name,body in data.items(): require(z.read(name)==body,name)
    print(out,out.stat().st_size,hashlib.sha256(out.read_bytes()).hexdigest())

if __name__=="__main__": build("--check" in sys.argv)
