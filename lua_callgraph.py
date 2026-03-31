"""
lua_callgraph.py  —  Lua call graph builder → PlantUML

Положи рядом с .lua файлами. Запусти через PyCharm (Run / F5).
Результат: map.puml рядом со скриптом.

═══════════════════════════════════════════════════════════════════
ОБЪЯВЛЕНИЯ — всё что парсится
═══════════════════════════════════════════════════════════════════
Модульные (попадают в граф как узлы):
  function UMS.foo.bar(...)   end        ← именованная через function
  UMS.foo.bar = function(...) end        ← присвоение
  UMS.foo.bar = function(...) end        ← через двоеточие (self)
  UMS.foo:bar  = function(...)           ← : как разделитель (→ точка)

Локальные (парсятся, тела анализируются, но НЕ узлы графа):
  local function _name(...) end
  local _name = function(...) end

Анонимные (тела пропускаются, не протекают в родителя):
  function(...) end — как аргумент или выражение

═══════════════════════════════════════════════════════════════════
ВЫЗОВЫ — всё что ищется в телах
═══════════════════════════════════════════════════════════════════
  UMS.foo.bar()         — полное составное имя
  bar()                 — короткое (ищется среди известных)
  UMS.foo:bar()         — через двоеточие (→ UMS.foo.bar)
  obj.method()          — цепочка с точкой
  pcall(fn, ...)        — НЕ ловится (через переменную)
  local f = Foo; f()   — НЕ ловится (делегат через переменную)
"""

import re
import sys
from pathlib import Path
from collections import defaultdict
from dataclasses import dataclass, field


# ══════════════════════════════════════════════════════════════════════════════
# Модель
# ══════════════════════════════════════════════════════════════════════════════

@dataclass
class LuaFunc:
    kind:  str    # module | local | anon
    name:  str    # короткое имя (последняя часть)
    full:  str    # полное имя  (UMS.foo.bar)
    owner: str    # префикс     (UMS.foo)
    file:  str
    body:  str    # очищенный текст тела
    calls: list = field(default_factory=list)


# ══════════════════════════════════════════════════════════════════════════════
# Очистка: убираем комментарии и строковые литералы
# ══════════════════════════════════════════════════════════════════════════════

def clean(src: str) -> str:
    """Заменяет строки и комментарии пробелами, сохраняя переносы строк."""
    out = list(src)
    i, n = 0, len(src)

    def blank(a, b):
        for k in range(a, min(b, n)):
            if out[k] != '\n':
                out[k] = ' '

    while i < n:
        c = src[i]

        # -- однострочный или --[[ длинный ]] комментарий
        if c == '-' and i + 1 < n and src[i+1] == '-':
            j = i + 2
            if j < n and src[j] == '[':
                eq = 0; j += 1
                while j < n and src[j] == '=':
                    eq += 1; j += 1
                if j < n and src[j] == '[':
                    close = ']' + '='*eq + ']'
                    end = src.find(close, j + 1)
                    end = (end + len(close)) if end != -1 else n
                    blank(i, end); i = end; continue
            end = src.find('\n', i)
            blank(i, end if end != -1 else n)
            i = end if end != -1 else n
            continue

        # Длинная строка [==[ ... ]==]
        if c == '[':
            eq = 0; j = i + 1
            while j < n and src[j] == '=':
                eq += 1; j += 1
            if j < n and src[j] == '[':
                close = ']' + '='*eq + ']'
                end = src.find(close, j + 1)
                end = (end + len(close)) if end != -1 else n
                blank(i, end); i = end; continue

        # "обычная строка" и 'char'
        if c in ('"', "'"):
            j = i + 1
            while j < n:
                if src[j] == '\\': j += 2; continue
                if src[j] == c:    j += 1; break
                j += 1
            blank(i, j); i = j; continue

        i += 1

    return ''.join(out)


# ══════════════════════════════════════════════════════════════════════════════
# Работа с блоками (подсчёт end/until)
# ══════════════════════════════════════════════════════════════════════════════

_BLOCK_TOK = re.compile(r'\b(function|if|while|for|do|repeat|end|until)\b')


def block_end(src: str, after: int) -> int:
    """
    Находит конец Lua-блока начатого в after (depth уже = 1).

    function, if, for, while, repeat → depth +1
    do (НЕ после for/while)          → depth +1
    end, until                       → depth −1
    """
    depth = 1
    prev  = ''
    for m in _BLOCK_TOK.finditer(src, after):
        t = m.group(1)
        if t == 'do':
            if prev not in ('for', 'while'):
                depth += 1
        elif t in ('function', 'if', 'for', 'while', 'repeat'):
            depth += 1
        elif t in ('end', 'until'):
            depth -= 1
            if depth == 0:
                return m.end()
        prev = t
    return len(src)


# ══════════════════════════════════════════════════════════════════════════════
# Ключевые слова Lua
# ══════════════════════════════════════════════════════════════════════════════

_LUA_KW = frozenset((
    'and','break','do','else','elseif','end','false','for',
    'function','if','in','local','nil','not','or','repeat',
    'return','then','true','until','while',
    # стандартная библиотека — не вызовы «наших» функций
    'print','pairs','ipairs','next','type','tostring','tonumber',
    'pcall','xpcall','error','assert','select','unpack','rawget',
    'rawset','setmetatable','getmetatable','require','load',
    'loadstring','loadfile','dofile','collectgarbage',
    'math','string','table','io','os','coroutine','package',
))

# ══════════════════════════════════════════════════════════════════════════════
# Паттерны объявлений
# ══════════════════════════════════════════════════════════════════════════════

_LID    = r'[A-Za-z_]\w*'
_LQNAME = rf'{_LID}(?:[.:]{_LID})+'   # хотя бы одна точка/двоеточие

_DECL_PATS = [
    # A: function UMS.foo.bar(
    ('module', re.compile(rf'\bfunction\s+(?P<n>{_LQNAME})\s*\(', re.M)),
    # B: UMS.foo.bar = function(
    ('module', re.compile(rf'(?P<n>{_LQNAME})\s*=\s*function\s*\(', re.M)),
    # C: local function _name(
    ('local',  re.compile(rf'\blocal\s+function\s+(?P<n>{_LID})\s*\(', re.M)),
    # D: local _name = function(
    ('local',  re.compile(rf'\blocal\s+(?P<n>{_LID})\s*=\s*function\s*\(', re.M)),
    # E: анонимная function(  — без имени
    ('anon',   re.compile(r'\bfunction\s*\(', re.M)),
]


def _next_decl(src: str, pos: int, limit: int):
    """Находит ближайшее объявление функции в [pos, limit)."""
    best_pos  = limit
    best_kind = None
    best_m    = None
    for kind, pat in _DECL_PATS:
        m = pat.search(src, pos, limit)
        if m and m.start() < best_pos:
            best_pos  = m.start()
            best_kind = kind
            best_m    = m
    return best_kind, best_m


# ══════════════════════════════════════════════════════════════════════════════
# Рекурсивный парсинг области видимости
# ══════════════════════════════════════════════════════════════════════════════

def _parse_scope(src: str, filename: str,
                 scope_start: int, scope_end: int,
                 out: list):
    """
    Рекурсивно обходит [scope_start, scope_end).
    Добавляет в out найденные функции.
    Анонимные (E) обходятся но не добавляются в out.
    """
    cursor = scope_start

    while cursor < scope_end:
        kind, m = _next_decl(src, cursor, scope_end)
        if m is None:
            break

        header_end = m.end()               # позиция после '('
        body_end   = block_end(src, header_end)
        body       = src[header_end:body_end]

        raw_name = ''
        if 'n' in (m.groupdict() or {}):
            raw_name = m.group('n') or ''

        if kind == 'module' and raw_name:
            # : → . для унификации
            full  = raw_name.replace(':', '.')
            parts = full.split('.')
            name  = parts[-1]
            owner = '.'.join(parts[:-1])
            out.append(LuaFunc(
                kind  = 'module',
                name  = name,
                full  = full,
                owner = owner,
                file  = filename,
                body  = body,
            ))
        elif kind == 'local' and raw_name and raw_name not in _LUA_KW:
            out.append(LuaFunc(
                kind  = 'local',
                name  = raw_name,
                full  = raw_name,
                owner = '',
                file  = filename,
                body  = body,
            ))
        # anon — не добавляем, но рекурсируем внутрь

        # Рекурсия: вложенные функции в теле
        _parse_scope(src, filename, header_end, body_end, out)

        cursor = body_end


def parse_file(path: Path) -> list:
    src_raw = path.read_text(encoding='utf-8', errors='replace')
    src     = clean(src_raw)
    funcs   = []
    _parse_scope(src, path.name, 0, len(src), funcs)
    return funcs


# ══════════════════════════════════════════════════════════════════════════════
# Поиск вызовов в теле
# ══════════════════════════════════════════════════════════════════════════════

_CALL_FULL  = re.compile(rf'\b({_LQNAME})\s*[\(:]')   # составное имя
_CALL_SHORT = re.compile(rf'\b({_LID})\s*\(')          # простое имя


def find_calls(body: str) -> set:
    cands = set()

    # Составные имена: UMS.foo.bar(  или  UMS.foo:bar(
    for m in _CALL_FULL.finditer(body):
        name = m.group(1).replace(':', '.')
        cands.add(name)
        # Добавляем и последнюю часть (короткое имя) для резолвинга
        short = name.split('.')[-1]
        if short and short not in _LUA_KW:
            cands.add(short)

    # Простые вызовы name(
    for m in _CALL_SHORT.finditer(body):
        name = m.group(1)
        if name and name not in _LUA_KW:
            cands.add(name)

    return cands


# ══════════════════════════════════════════════════════════════════════════════
# Граф вызовов
# ══════════════════════════════════════════════════════════════════════════════

def build_graph(all_funcs: list):
    """
    Строит edges: для каждой функции ищем вызовы известных функций в теле.
    В граф попадают только модульные функции (с точкой в full).
    """
    by_full  = {}
    by_short = defaultdict(list)

    for fn in all_funcs:
        if '.' in fn.full:
            by_full[fn.full] = fn
            by_short[fn.name].append(fn)

    for fn in all_funcs:
        raw      = find_calls(fn.body)
        resolved = set()

        for call in raw:
            # 1. Точное совпадение
            if call in by_full:
                t = by_full[call]
                if t.full != fn.full:
                    resolved.add(t.full)
                continue

            # 2. По короткому имени
            if call in by_short:
                candidates = by_short[call]
                for t in candidates:
                    if t.full == fn.full:
                        continue
                    # Тот же «namespace» (owner) — приоритет
                    if t.owner == fn.owner:
                        resolved.add(t.full)
                    elif len(candidates) == 1:
                        resolved.add(t.full)

        fn.calls = sorted(resolved)


# ══════════════════════════════════════════════════════════════════════════════
# PlantUML
# ══════════════════════════════════════════════════════════════════════════════

_FILE_COLORS = [
    'D6EAF8','D5F5E3','FDEBD0','F5EEF8','EBF5FB',
    'FEF9E7','E8F8F5','FDEDEC','EAF2FF','D1F2EB',
]


def _pid(s: str) -> str:
    return re.sub(r'[^A-Za-z0-9]', '_', s).strip('_') or 'x'


def generate_puml(files_funcs: dict) -> str:
    lines = []
    w = lines.append

    w('@startuml')
    w('left to right direction')
    w('skinparam linetype ortho')
    w('skinparam nodesep 30')
    w('skinparam ranksep 60')
    w('skinparam packageStyle frame')
    w('skinparam shadowing false')
    w('skinparam padding 6')
    w('skinparam ArrowColor #4A90D9')
    w('skinparam ArrowThickness 1.5')
    w('skinparam package {')
    w('  BorderColor #7F8C8D')
    w('  FontSize 11')
    w('  FontStyle bold')
    w('  BackgroundColor #FAFAFA')
    w('}')
    w('skinparam rectangle {')
    w('  FontName Consolas,monospace')
    w('  FontSize 10')
    w('  BorderColor #95A5A6')
    w('}')
    w('')

    id_map = {}
    fi = 0

    for filename, funcs in files_funcs.items():
        # Только модульные функции (с точкой в full)
        visible = [fn for fn in funcs if '.' in fn.full]
        if not visible:
            continue
        color = _FILE_COLORS[fi % len(_FILE_COLORS)]; fi += 1
        fid   = _pid(filename)
        w(f'package "{Path(filename).stem}  [Lua]" {{')

        by_owner = defaultdict(list)
        for fn in visible:
            by_owner[fn.owner].append(fn)

        # Функции без owner (верхний уровень)
        for fn in by_owner.get('', []):
            nid = _pid(f'{fid}__{fn.full}')
            id_map[fn.full] = nid
            w(f'  rectangle "  {fn.name}()  " as {nid} #{color}')

        # Функции по namespace-группам
        for owner in sorted(o for o in by_owner if o):
            ns_label = owner.split('.')[-1]
            w(f'  package "{owner}" {{')
            w('')
            for fn in by_owner[owner]:
                nid = _pid(f'{fid}__{fn.full}')
                id_map[fn.full] = nid
                w(f'    rectangle "  {fn.name}()  " as {nid} #{color}')
            w('')
            w('  }')

        w('}')
        w('')

    w("' ── вызовы ──────────────────────────────────────────────────────────")
    drawn = set()
    for funcs in files_funcs.values():
        for fn in funcs:
            src_id = id_map.get(fn.full)
            if not src_id:
                continue
            for callee in fn.calls:
                dst_id = id_map.get(callee)
                if not dst_id or dst_id == src_id:
                    continue
                e = (src_id, dst_id)
                if e not in drawn:
                    drawn.add(e)
                    w(f'{src_id} --> {dst_id}')

    w('')
    w('legend right')
    w('  module function()  -->  calls')
    w('  Локальные функции в граф не включаются')
    w('endlegend')
    w('@enduml')

    return '\n'.join(lines)


# ══════════════════════════════════════════════════════════════════════════════
# Статистика
# ══════════════════════════════════════════════════════════════════════════════

def print_stats(all_funcs: list, files_funcs: dict):
    by_kind = defaultdict(int)
    for fn in all_funcs:
        by_kind[fn.kind] += 1
    total_calls = sum(len(fn.calls) for fn in all_funcs)

    print(f'\nФайлов   : {len(files_funcs)}')
    print(f'Функций  : {len(all_funcs)}')
    for k, v in sorted(by_kind.items()):
        print(f'  {k:<12}: {v}')
    print(f'Связей   : {total_calls}')

    callers = sorted(all_funcs, key=lambda fn: -len(fn.calls))
    if callers and callers[0].calls:
        print('\nТоп вызывающих:')
        for fn in callers[:10]:
            if not fn.calls:
                break
            print(f'  {len(fn.calls):>3}  {fn.full:<55} [{fn.file}]')

    callee_cnt = defaultdict(int)
    for fn in all_funcs:
        for c in fn.calls:
            callee_cnt[c] += 1
    if callee_cnt:
        print('\nСамые вызываемые:')
        for name, cnt in sorted(callee_cnt.items(), key=lambda x: -x[1])[:10]:
            print(f'  {cnt:>3}  {name}')
    print()


# ══════════════════════════════════════════════════════════════════════════════
# Интерактивный выбор файлов (как в build_graph.py)
# ══════════════════════════════════════════════════════════════════════════════

def interactive_pick(all_files: list) -> list:
    print('\nНайденные файлы:')
    for i, p in enumerate(all_files, 1):
        print(f'  [{i:>3}] {p.name}')

    print()
    print('Выбор:')
    print('  Enter / "a"    — все файлы')
    print('  1 3 5          — по номерам (через пробел)')
    print('  1-5            — диапазон')
    print('  1,3,7-10       — комбинация')
    print()

    raw = input('> ').strip()
    if not raw or raw.lower() == 'a':
        return all_files

    selected = []
    seen     = set()

    for tok in re.split(r'[,\s]+', raw):
        tok = tok.strip()
        if not tok:
            continue
        m = re.fullmatch(r'(\d+)-(\d+)', tok)
        if m:
            for idx in range(int(m.group(1)), int(m.group(2)) + 1):
                if 1 <= idx <= len(all_files) and idx not in seen:
                    selected.append(all_files[idx - 1])
                    seen.add(idx)
        elif tok.isdigit():
            idx = int(tok)
            if 1 <= idx <= len(all_files) and idx not in seen:
                selected.append(all_files[idx - 1])
                seen.add(idx)
        else:
            print(f'  ! Непонятный токен: {tok!r} — пропущен')

    if not selected:
        print('Ничего не выбрано, берём все файлы.')
        return all_files
    return selected


# ══════════════════════════════════════════════════════════════════════════════
# Main
# ══════════════════════════════════════════════════════════════════════════════

EXCLUDE = {'.git', 'obj', 'bin', 'node_modules', '__pycache__',
           'x64', 'x86', 'Debug', 'Release'}


def main():
    HERE = Path(__file__).resolve().parent

    all_files = sorted(
        p for p in HERE.rglob('*.lua')
        if not any(ex in p.parts for ex in EXCLUDE)
    )

    if not all_files:
        print(f'Нет .lua файлов в {HERE}')
        input('Enter...'); return

    print(f'Корень : {HERE}')
    print(f'Файлов : {len(all_files)}')

    # ── Выбор файлов (аргументы командной строки или интерактивно) ────────
    if len(sys.argv) > 1:
        chosen = []
        for arg in sys.argv[1:]:
            ap = Path(arg)
            if not ap.is_absolute():
                ap = HERE / ap
            if ap.is_dir():
                found = sorted(
                    p for p in ap.rglob('*.lua')
                    if not any(ex in p.parts for ex in EXCLUDE)
                )
                chosen.extend(found)
                print(f'  Папка {arg}: {len(found)} файлов')
            elif ap.is_file() and ap.suffix.lower() == '.lua':
                chosen.append(ap)
                print(f'  Файл: {ap.name}')
            else:
                print(f'  ! Не найдено / не поддерживается: {arg}')
        if not chosen:
            print('Ни одного файла по аргументам.')
            input('Enter...'); return
    else:
        chosen = interactive_pick(all_files)

    # Дедупликация
    seen_r = set(); unique = []
    for p in chosen:
        rp = p.resolve()
        if rp not in seen_r:
            seen_r.add(rp); unique.append(p)
    chosen = unique

    print(f'\nОбрабатываю {len(chosen)} файл(ов):\n')

    files_funcs = {}
    all_funcs   = []

    for p in chosen:
        try:
            funcs = parse_file(p)
            files_funcs[p.name] = funcs
            all_funcs.extend(funcs)
            print(f'  OK  {p.name:<45} {len(funcs)} функций')
        except Exception as e:
            import traceback
            print(f'  ERR {p.name}: {e}')
            traceback.print_exc()

    print('\nСтрою граф...')
    build_graph(all_funcs)
    print_stats(all_funcs, files_funcs)

    out = HERE / 'map.puml'
    out.write_text(generate_puml(files_funcs), encoding='utf-8')
    print(f'Записано : {out}')
    print('Открыть  : https://www.plantuml.com/plantuml/uml/')
    input('\nEnter для выхода...')


if __name__ == '__main__':
    main()
