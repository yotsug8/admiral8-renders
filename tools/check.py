# Проверка всего репозитория одной командой — после любой правки, до коммита:
#   python tools/check.py            все выпуски (быстрая проверка без голоса: ключевые кадры, раскладка, метки) + логика сценок
#   python tools/check.py study_eclipse        только выбранные выпуски
# Выпуски без нужных ресурсов пропускаются. Код 1 — ошибки, 2 — неполная проверка/блокировка.
import argparse
import glob, json, os, re, subprocess, sys
from pathlib import Path
if __package__:
    from .render_storage import file_lock
    from .workspace_hygiene import LOCAL_ASSET_DIRS
else:
    from render_storage import file_lock
    from workspace_hygiene import LOCAL_ASSET_DIRS

REPO = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
BAD = re.compile(r"⚠|НЕ НАЙДЕНО|Traceback|Error|ПРОВЕРКА|ВНИМАНИЕ|JS-ошибка")


def exclusive_check(path=None):
    """Protect shared QA/cache outputs; OS releases the lock on process exit."""
    path = path or os.path.join(REPO, 'qa', 'check.lock')
    return file_lock(path)


def run(cmd, env):
    r = subprocess.run(cmd, cwd=REPO, env=dict(os.environ, PYTHONUTF8="1", **env), capture_output=True, text=True, encoding="utf-8", errors="replace")
    out = r.stdout + r.stderr
    lines, after = [], False
    for l in out.splitlines():
        if BAD.search(l) or (after and l.startswith("   ")):          # после «ПРОВЕРКА РАСКЛАДКИ» — список нарушений
            lines.append(l.strip())
        after = after or "ПРОВЕРКА РАСКЛАДКИ" in l
    if r.returncode and not lines:
        lines.append(next((line.strip() for line in reversed(out.splitlines()) if line.strip()),
                          f"Процесс завершился с кодом {r.returncode}"))
    return r.returncode, lines


def missing_local_inputs(path):
    """Identify optional private inputs before an episode starts rendering."""
    repo = Path(REPO)
    game = Path(os.environ.get('FV_GAME_DIR', repo / '_game'))

    def visit(value, *, stage_actor=False):
        if isinstance(value, dict):
            kind = value.get('type')
            if kind in ('model', 'stage') and not game.is_dir():
                yield str(game)
            animation = value.get('anim')
            if isinstance(animation, str) and kind != 'model' and not stage_actor:
                sprites = repo / 'assets/anim' / animation
                if not any(sprites.glob('*.webp')):
                    yield str(sprites)
            for key, item in value.items():
                yield from visit(item, stage_actor=kind == 'stage' and key == 'actors')
        elif isinstance(value, list):
            for entry in value:
                yield from visit(entry, stage_actor=stage_actor)
        elif isinstance(value, str):
            prefix, _, name = value.replace('\\', '/').partition(':')
            parts = Path(name).parts
            if prefix == 'game':
                file = game / 'img' / name
            elif prefix == 'ability':
                file = repo / 'assets/abilities' / f'{name}.png'
            elif prefix == 'file' and (parts[:1] == ('_game',) or
                    len(parts) > 1 and parts[0] == 'assets' and parts[1] in LOCAL_ASSET_DIRS):
                file = repo / name
            else:
                return
            if not file.is_file():
                yield str(file)

    with open(path, encoding='utf-8-sig') as source:
        return sorted(set(visit(json.load(source))))


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Проверка выпусков и сценариев")
    parser.add_argument("prefix", nargs="*", help="Проверить только выпуски с указанными префиксами")
    parser.add_argument("--troupe", type=os.path.abspath,
                        help="Справочник героев для тестовой сборки сценок")
    parser.add_argument("--frames-dir", type=os.path.abspath,
                        help="Дополнительно сохранить отдельные контрольные кадры в указанную папку")
    parser.add_argument("--quality", action="store_true",
                        help="Повторить переносимые положительные и отрицательные проверки производства")
    args = parser.parse_args()
    pick = args.prefix
    if args.quality:
        if pick or args.troupe or args.frames_dir:
            parser.error("--quality запускается отдельно от проверки выпусков")
        catalog = os.path.join(REPO, "examples", "quality_regressions.json")
        with open(catalog, encoding="utf-8") as source:
            modules = json.load(source)["regression_modules"]
        if not modules or not all(re.fullmatch(r"tools\.test_[a-z0-9_]+", name) for name in modules):
            parser.error("Неверно задан набор регрессий качества")
        result = subprocess.run([sys.executable, "-B", "-m", "unittest", *modules], cwd=REPO)
        raise SystemExit(result.returncode)
    if args.troupe and (pick or not os.path.isfile(args.troupe)):
        parser.error("--troupe требует существующий файл и запуск без выбора выпусков")
    troupe = args.troupe or os.path.join(REPO, "_game", "data", "troupe.json")
    eps = sorted(glob.glob(os.path.join(REPO, "episodes", "*.json")))
    if pick:
        eps = [e for e in eps if any(os.path.basename(e).startswith(p) for p in pick)]
        missing = [p for p in pick if not any(os.path.basename(e).startswith(p) for e in eps)]
        if missing:
            print("итог: не найдены выпуски:", ', '.join(missing))
            sys.exit(2)
    os.makedirs(os.path.join(REPO, "qa"), exist_ok=True)
    fails = tested = skipped = 0
    for e in eps:
        name = os.path.splitext(os.path.basename(e))[0]
        missing = missing_local_inputs(e)
        if missing:
            skipped += 1
            print(f"{name}: пропуск — нужны локальные ресурсы: {', '.join(missing)}"); continue
        code, lines = run([sys.executable, "video.py", e, f"qa/check_{name}.mp4"],
                          {"FV_SILENT": "1", "FV_QA_ONLY": "1", "FV_QA_DIR": args.frames_dir or "", "FV_WORKERS": "2"})
        ok = code == 0 and not lines
        tested += 1
        fails += not ok
        print(f"{name}: {'ок' if ok else 'ПРОБЛЕМЫ'}")
        for l in lines:
            print("   ", l)
    for sk in [] if pick else sorted(glob.glob(os.path.join(REPO, "skits", "*.txt"))):
        name = os.path.basename(sk)
        if not os.path.isfile(troupe):
            skipped += 1
            print(f"сценка {name}: пропуск — нет _game/data/troupe.json (tools/dota_engine/troupe.py)"); continue
        code, lines = run([sys.executable, "tools/skit/skit.py", sk, "--plan"],
                          {"SKIT_FAKE": "1", "SKIT_CHECK_TROUPE": args.troupe or ""})
        lines = [l for l in lines if "ground.npz" not in l]          # без карты земли — плоско, это не ошибка
        ok = code == 0 and not lines
        tested += 1
        fails += not ok
        print(f"сценка {name}: {'ок' if ok else 'ПРОБЛЕМЫ'}")
        for l in lines:
            print("   ", l)
    print(f"покрытие: выполнено {tested}, пропущено {skipped}")
    if fails:
        print(f"итог: проблем: {fails}")
        sys.exit(1)
    if not tested or skipped:
        print("итог: неполная проверка")
        sys.exit(2)
    print("итог: всё в порядке")
    sys.exit(0)


if __name__ == "__main__":
    try:
        with exclusive_check():
            main()
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(2)
