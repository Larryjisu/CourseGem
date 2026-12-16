"""Build the Windows x64 installer from the checkout and a dependency bundle."""
import argparse
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
BASE_SHA256 = "1c3a8909810fa885b6a3bcadce8ad0642271c909db8e81000cf80cab2dfa3f1a"
APP = ("local_app.py", "mcp_server.py", "siwc.py", "plan_codex.py",
       "course_majors.py", "HARNESS.md", "LICENSE")
DIRS = ("runtime", "model", "data/index", "codex", "notices")
REQUIRED = ("runtime/python.exe", "runtime/pythonw.exe", "runtime/python313.dll",
            "runtime/python313._pth", "model/tokenizer.json", "model/onnx/model.onnx",
            "codex/bin/codex.exe", "data/index/courses_clean.json",
            "data/index/embeddings.npy", "data/index/bm25_tokens.pkl")


def app_source(name):
    text = (ROOT / name).read_text(encoding="utf-8")
    if name in ("local_app.py", "mcp_server.py"):
        old = 'EXPORT_DIR = BASE_DIR / "exports"'
        if text.count(old) != 1:
            raise ValueError(f"Review exports path in {name}")
        text = text.replace(old, 'EXPORT_DIR = BASE_DIR.parent / "exports"')
    if name == "mcp_server.py":
        start = text.index("        def model_file(")
        end = text.index("        self.tokenizer =", start)
        text = (text[:start] + '        def model_file(filename):\n'
                '            return str(BASE_DIR / "model" / filename)\n\n' + text[end:])
    if name == "local_app.py":
        line = "    threading.Thread(target=_open_app, daemon=True).start()"
        if text.count(line) != 1:
            raise ValueError("Review browser startup in local_app.py")
        text = text.replace(line, '    if os.getenv("COURSEGEM_TEST") != "1":\n    ' + line)
    if name.endswith(".py"):
        compile(text, name, "exec")
    return text


def add_directory(out, folder, prefix):
    for path in sorted(folder.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        rel = path.relative_to(folder)
        if "__pycache__" in rel.parts or path.suffix == ".pyc":
            continue
        if not path.resolve().is_relative_to(folder.resolve()):
            raise ValueError(path)
        out.write(path, prefix + "/" + rel.as_posix())


def dependencies(out, args):
    if args.bundle:
        for name in DIRS:
            add_directory(out, args.bundle / name, name)
    else:
        with args.base.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != BASE_SHA256:
                raise ValueError("Expected the original v0.1.0-beta.1 installer")
            with zipfile.ZipFile(stream) as base:
                for name in base.namelist():
                    if name.startswith(tuple(d + "/" for d in DIRS)):
                        with base.open(name) as src, out.open(name, "w") as dest:
                            shutil.copyfileobj(src, dest, 1024 * 1024)
    for name in REQUIRED:
        if not out.getinfo(name).file_size:
            raise ValueError(name)


def main():
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--base", type=Path)
    group.add_argument("--bundle", type=Path)
    parser.add_argument("--test", action="store_true")
    args = parser.parse_args()
    dist = ROOT / "dist"
    dist.mkdir(exist_ok=True)
    target = dist / "CourseGem_Setup.exe"
    if args.base and args.base.resolve() == target.resolve():
        parser.error("Keep the input installer outside dist")
    compiler = Path(os.environ["WINDIR"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    with tempfile.TemporaryDirectory(dir=dist) as tmp:
        work = Path(tmp)
        installer = work / target.name
        launcher = work / "CourseGem.exe"
        for program, symbol in [(launcher, "APP"), (installer, "SETUP")]:
            subprocess.run([compiler, "/nologo", "/target:winexe", "/optimize+",
                            "/codepage:65001", "/define:" + symbol,
                            "/r:System.Drawing.dll", "/r:System.IO.Compression.dll",
                            "/r:System.IO.Compression.FileSystem.dll",
                            "/win32icon:" + str(ROOT / "assets/coursegem.ico"),
                            "/out:" + str(program), ROOT / "installer/Setup.cs"], check=True)
        with zipfile.ZipFile(installer, "a", zipfile.ZIP_DEFLATED, compresslevel=1) as out:
            dependencies(out, args)
            for name in APP:
                out.writestr(name, app_source(name))
            add_directory(out, ROOT / "assets", "assets")
            out.write(launcher, launcher.name)
        with zipfile.ZipFile(installer) as archive:
            bad = archive.testzip()
            if bad:
                raise ValueError(bad)
        if args.test:
            subprocess.run([installer, "--test"], cwd=work, check=True)
            app = next((work / "test install").glob("app-*"))
            home = work / "codex-test"
            home.mkdir()
            env = dict(os.environ, CODEX_HOME=str(home), PATH=str(app / "runtime") + os.pathsep +
                       str(Path(os.environ["WINDIR"]) / "System32"),
                       HF_HUB_OFFLINE="1", HUFS_SEARCH_MODE="hybrid")
            subprocess.run([app / "codex/bin/codex.exe", "--version"], cwd=app, env=env, check=True)
            subprocess.run([app / "runtime/python.exe", "-c",
                            "import local_app, mcp_server; i=mcp_server.get_index(); "
                            "assert i.search_mode=='hybrid' and i.embed_model.encode('test').size==384"],
                           cwd=app, env=env, check=True)
        installer.replace(target)
    print(target)


if __name__ == "__main__":
    main()
