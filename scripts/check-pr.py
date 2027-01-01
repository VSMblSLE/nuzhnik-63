from __future__ import annotations

import argparse
import ast
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from html.parser import HTMLParser
from urllib.parse import urlsplit


ROOT = Path.cwd().resolve()
PROJECTS = ("shtab", "garage-ru", "kremen-i-cheshuya", "nuzhnik-63", "aaa-aerodrome", "duolingo")
SECRET = re.compile(
    rb"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----"
    rb"|(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{40,})"
    rb"|AKIA[A-Z0-9]{16}"
)
PRIVATE_SETTINGS = re.compile(rb"appgprj_[0-9a-f]{24,}|https?://(?:[a-z0-9-]+\.)+chatgpt\.site\b", re.I)


def run(*args, **kwargs):
    return subprocess.run(args, cwd=ROOT, check=True, **kwargs)


def git(*args):
    return run("git", *args, stdout=subprocess.PIPE).stdout


def load_json(path):
    return json.loads((ROOT / path).read_text(encoding="utf-8-sig"))


def added_lines(diff):
    for line in diff.splitlines():
        if line.startswith(b"+"):
            yield line[1:]


def changed_paths(base, head, *, include_deletions=False):
    mode = "--diff-filter=ACDMT" if include_deletions else "--diff-filter=ACMT"
    paths = git("diff", "--no-renames", "--name-only", mode, "-z", base, head)
    return [Path(os.fsdecode(path)) for path in paths.split(b"\0") if path]


def check_history(base):
    for revision in git("rev-list", base + "..HEAD").decode().splitlines():
        message = git("show", "-s", "--format=%B", revision)
        if SECRET.search(message) or PRIVATE_SETTINGS.search(message):
            raise ValueError(f"Проверь возможный секрет или рабочую настройку в сообщении {revision[:8]}.")
        parent = revision + "^1"
        for path in changed_paths(parent, revision):
            if path.name.startswith(".env") and path.name not in {".env.example", ".env.sample"}:
                raise ValueError(f"Файл настроек в коммите {revision[:8]}: {path.name!r}")
        patch = git("diff", "--no-ext-diff", "--no-textconv", "--no-color", "--unified=0", parent, revision)
        if any(SECRET.search(line) or PRIVATE_SETTINGS.search(line) for line in added_lines(patch)):
            raise ValueError(f"Проверь возможный секрет или рабочую настройку в коммите {revision[:8]}.")


def check_diff(base):
    check_history(base)
    spacing = subprocess.run(["git", "diff", "--check", base, "HEAD"], cwd=ROOT, capture_output=True)
    if spacing.returncode:
        raise ValueError("Проверь форматирование изменений командой git diff --check в локальной копии.")
    changed = changed_paths(base, "HEAD")
    for path in changed:
        if (ROOT / path).is_symlink():
            raise ValueError(f"Проверь символическую ссылку отдельно: {str(path)!r}")
        if path.suffix in {".json", ".webmanifest"}:
            load_json(path)
        if path.suffix == ".py":
            try:
                ast.parse((ROOT / path).read_bytes(), filename=str(path))
            except SyntaxError as error:
                raise ValueError(f"Синтаксис Python в {str(path)!r}, строка {error.lineno}.") from None
    return changed


class InlineScripts(HTMLParser):
    def __init__(self):
        super().__init__()
        self.current = None
        self.scripts = []

    def handle_starttag(self, tag, attrs):
        if tag != "script":
            return
        attrs = dict(attrs)
        kind = attrs.get("type") or ""
        if "src" not in attrs and kind in {"", "module", "text/javascript", "application/javascript"}:
            self.current = (kind, [])
        else:
            self.current = None

    def handle_data(self, data):
        if self.current is not None:
            self.current[1].append(data)

    def handle_endtag(self, tag):
        if tag == "script" and self.current is not None:
            kind, chunks = self.current
            self.scripts.append((kind, "".join(chunks)))
            self.current = None


def check_html(path):
    parser = InlineScripts()
    parser.feed((ROOT / path).read_text(encoding="utf-8-sig"))
    parser.close()
    if not parser.scripts:
        raise ValueError(f"В сборке отсутствуют встроенные скрипты: {str(path)!r}")
    for kind, body in parser.scripts:
        options = ["--input-type=module"] if kind == "module" else []
        run("node", *options, "--check", "-", input=body.encode("utf-8"))
    print(f"Синтаксис HTML-сборки проверен: {path} ({len(parser.scripts)} скриптов)", flush=True)


def check_shtab(base):
    historical = git("diff", "--name-only", "--diff-filter=MDRT", base, "HEAD", "--", "source/shared/drizzle")
    if historical:
        raise ValueError("Добавляй новую миграцию. Сохраняй существующие миграции.")
    events_path = "source/shared/official-events.json"
    old = subprocess.run(["git", "show", f"{base}:{events_path}"], cwd=ROOT, capture_output=True)
    if old.returncode == 0:
        before = json.loads(old.stdout)
        if load_json(events_path)[:len(before)] != before:
            raise ValueError("Сохраняй прежние события истории.")
    for script in ("source/build.py", "source/shared/build-worker.py"):
        args = ["."] if script.endswith("build-worker.py") else []
        run(sys.executable, "-X", "utf8", script, *args)
    for script in ("scripts/validate-artifact.mjs", "source/shared/test-api.mjs",
                   "source/shared/test-feedback.mjs", "source/tests/data-test.mjs",
                   "scripts/check-worker.mjs", "scripts/check-interest.mjs"):
        if (ROOT / script).is_file():
            run("node", script)


def check_garage(base, full):
    npm = shutil.which("npm.cmd" if os.name == "nt" else "npm")
    if not npm:
        raise ValueError("Установи Node.js 22.13.1 или новее в линейке 22 с npm.")
    run(npm, "run", "build")
    paths = changed_paths(base, "HEAD", include_deletions=True)
    docs_only = all(path.suffix == ".md" or path == Path("scripts/check-pr.py") for path in paths)
    if full or not docs_only:
        run(npm, "test")
    else:
        run("node", "scripts/references.mjs")
        print("Проверены сборка и ссылки для PR без изменений продукта.", flush=True)


def check_map():
    check_html("index.html")
    for item in load_json("site.webmanifest")["icons"]:
        source = urlsplit(item["src"])
        path = (ROOT / source.path).resolve()
        if source.scheme or source.netloc or not path.is_relative_to(ROOT) or not path.is_file():
            raise ValueError("Проверь локальный путь иконки в манифесте.")


def check_aaa(changed, base):
    archive = Path("archive/index.html")
    prior = git("ls-tree", "-z", base, "--", archive.as_posix())
    if prior and (not (ROOT / archive).is_file() or archive in changed):
        raise ValueError("Сохраняй исходный архив. Добавь отдельную сборку.")
    check_html(archive)
    version = load_json("project.json")["version"]
    if not re.fullmatch(r"\d+\.\d+", version or ""):
        raise ValueError("Укажи номер сборки в project.json.")
    folder = ROOT / "source" / ("aaa-v" + version.replace(".", "") + "-work")
    candidates = sorted(folder.rglob(f"AAA-Aerodrom-v{version.replace('.', '')}.html"))
    previous_record = json.loads(git("show", f"{base}:project.json"))
    previous_sources = git("ls-tree", "-r", "--name-only", base, "--", "source")
    expect_build = version != previous_record.get("version") or bool(re.search(
        rb"^source/aaa-v[0-9]+-work/.+/AAA-Aerodrom-v[0-9]+\.html$", previous_sources, re.M
    ))
    if len(candidates) > 1 or (expect_build and not candidates):
        raise ValueError("Укажи единственный HTML текущего выпуска и сверь его с project.json.")
    if candidates:
        candidate = candidates[0].relative_to(ROOT)
        check_html(candidate)
        run(sys.executable, "-X", "utf8", "verify_build.py", str(candidate))
    else:
        print("Проверен архив. Файл текущего выпуска отсутствует в этой ветке.", flush=True)


def check_duolingo():
    project = load_json("project.json")
    requirements = load_json("requirements.json")
    if project["id"] != "duolingo" or requirements["project"] != project["id"]:
        raise ValueError("Сверь идентификатор проекта в двух JSON.")
    ids = [row["id"] for row in requirements["items"]]
    if len(set(ids)) != len(ids) or any(not isinstance(i, str) or not i.strip() for i in ids):
        raise ValueError("Укажи уникальные идентификаторы требований.")


def main():
    parser = argparse.ArgumentParser(description="Сверка коммита и профильные проверки проекта Штаба.")
    parser.add_argument("--project", choices=PROJECTS, required=True)
    parser.add_argument("--base", required=True, help="Доверенная ветка или SHA, которые проверили для PR")
    parser.add_argument("--full", action="store_true", help="Полный набор Гаража для правок документации")
    args = parser.parse_args()
    root = Path(os.fsdecode(git("rev-parse", "--show-toplevel").strip())).resolve()
    expected_remotes = {
        f"https://github.com/VSMblSLE/{args.project}",
        f"git@github.com:VSMblSLE/{args.project}",
    }
    origin = git("remote", "get-url", "origin").decode().strip().removesuffix(".git")
    if origin not in expected_remotes:
        raise ValueError("Сверь origin с репозиторием проекта Штаба.")
    if root != ROOT or git("status", "--porcelain", "--untracked-files=normal").strip():
        raise ValueError("Запусти проверку на коммите в чистой рабочей копии.")
    selected = git("rev-parse", "--verify", "--end-of-options", args.base + "^{commit}").decode().strip()
    base = git("merge-base", selected, "HEAD").decode().strip()
    if base != selected:
        raise ValueError("База PR изменилась. Сначала сверь изменения и обнови ветку.")
    head = git("rev-parse", "HEAD").decode().strip()
    print(f"{args.project}: HEAD {head} · база {base}", flush=True)
    changed = check_diff(base)

    if args.project == "shtab":
        check_shtab(base)
    elif args.project == "garage-ru":
        check_garage(base, args.full)
    elif args.project == "kremen-i-cheshuya":
        check_html("play.html")
    elif args.project == "nuzhnik-63":
        check_map()
    elif args.project == "aaa-aerodrome":
        check_aaa(changed, base)
    elif args.project == "duolingo":
        check_duolingo()
    if git("rev-parse", "HEAD").decode().strip() != head:
        raise ValueError("HEAD изменился во время проверки.")
    if git("status", "--porcelain", "--untracked-files=normal").strip():
        raise ValueError("Рабочее дерево изменилось во время проверки.")
    print("Проверка PR пройдена. Просмотри diff и проверь основной сценарий перед приёмкой.", flush=True)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, OSError, subprocess.CalledProcessError) as error:
        print(f"Проверка PR завершилась ошибкой: {error}", file=sys.stderr)
        sys.exit(1)
