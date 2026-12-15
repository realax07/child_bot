#!/usr/bin/env python3
"""flow_check.py — детерминированная проверка порядка артефактов конвейера.

State machine по файлам репозитория: каждый артефакт этапа имеет предков,
без которых он запрещен. Проверка не зависит от дисциплины агента:
нарушение флоу = ненулевой exit code.

Usage: python3 scripts/flow_check.py <path-to-repo>
"""
import json
import re
import os
import subprocess
import sys
from pathlib import Path
try:
    import factory_paths as fp  # noqa: E402  (J64.5: пути машины — только оттуда)
except ImportError:  # автономная копия в проекте без factory_paths.py (AGENTS.md:
    # в проект копируются flow_check/pr_validate + flow.yml) — те же env и
    # дефолты, что factory_paths; CI проекта не падает на импорте.
    from types import SimpleNamespace as _NS

    def _fp_env(name: str, default: str) -> Path:
        return Path(os.environ.get(name, "").strip() or default).expanduser()

    fp = _NS(
        factory_home=lambda: _fp_env("AI_FACTORY_HOME", "~/ai-factory"),
        state_dir=lambda: _fp_env("AF_STATE_DIR", "~/.hermes/state"),
        flowctl_state_path=lambda: _fp_env(
            "AF_STATE_DIR", "~/.hermes/state") / "flowctl_state.json",
    )

CHANGE_ID = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)+$")  # kebab-case, >= 2 слов
TC_REF = re.compile(r"TC-[a-zA-Z0-9]+(?:-[a-zA-Z0-9]+)*-\d{3}")

# --- Единая грамматика BUG-id (MIN-3 ревью BUG-AF-RECHECK) ---
# Имя репорта test-model/bugs/<id>.md И scope Флоу 2 в enforcer — ОДНА
# регекс-строка. BUG- с опциональными сегментами-словами (A-Z0-9,
# дефис-разделитель) и финальным NNN; опциональный суффикс-slug после NNN —
# lowercase-слова/цифры/точка/дефис (исторические репорты проектов:
# BUG-001-search-card-click.md, BUG-002-fast-explicit-null-priority-201.md).
# enforcer (plugins/flow-enforcer/enforcer.py) импортирует эту строку
# (fallback-копия там же синхронизируется тестом test_recheck2_fixes.py).
BUG_ID_PATTERN = r"^BUG-(?:[A-Z0-9]+-)*\d{3}(?:-[a-z0-9][a-z0-9.-]*)?$"
BUG_NAME_RE = re.compile(BUG_ID_PATTERN)


def bug_report_paths(repo, bug_id: str) -> list:
    """Единый контракт БАГ-артефакта Флоу 2 (аудит Н5).

    Легальные имена репорта: test-model/bugs/BUG-<id>.md ИЛИ
    BUG-<id>-<slug>.md. Прежде ворота расходились: flow_transition требовал
    ТОЛЬКО точное имя, pr_validate — ТОЛЬКО glob с суффиксом, поэтому файл,
    прошедший переход Флоу 2, гарантированно валил pr_validate (и наоборот).
    Оба вызывают этот хелпер: возвращает существующие файлы-кандидаты,
    точное имя приоритетно; bug_id принимается в формах «BUG-NNN» и «NNN».
    """
    digits = re.sub(r"^BUG-", "", str(bug_id or "").strip(), flags=re.I)
    bugs_dir = Path(repo) / "test-model" / "bugs" if repo is not None else None
    if not digits or bugs_dir is None or not bugs_dir.is_dir():
        return []
    candidates = [bugs_dir / f"BUG-{digits}.md"]
    candidates.extend(sorted(bugs_dir.glob(f"BUG-{digits}-*.md")))
    return [p for p in candidates if p.is_file()]

# --- J10: обязательный code-review закрытых dev-задач ---
# Формат review-файла: agents/code_reviewer_agent.md —
#   код-reviews/<change-id>/review-<задача>-<NNN>.md, строка «## Вердикт: approve|return».
# Два формата имени: review-<NNN>-<task>.md (code_reviewer Р3) и review-<task>-<NNN>.md
REVIEW_FILE_RE = re.compile(r"^review-(\d{3})-(.+?)-(\d{3})\.md$", re.I)  # rev-first: NNN-task без цифр на конце — неоднозначно; ниже общий
REVIEW_FILE_REV_FIRST = re.compile(r"^review-(\d{3})-(.+)\.md$", re.I)
REVIEW_FILE_TASK_FIRST = re.compile(r"^review-(.+?)-(\d{3})\.md$", re.I)
# Н11 (аудит 2026-10-23): заголовок вердикта может быть нумерованным
# («## 7. Вердикт: approve», «### 3.2 Вердикт return») — необязательный
# номер раздела перед словом «Вердикт» не должен рвать парсер (ложный
# None → ложный FAIL J10 на валидном review-файле).
VERDICT_LINE_RE = re.compile(
    r"^#{1,4}\s*(?:\d+(?:\.\d+)*[.)]?\s+)?Вердикт\s*:?\s*(.+)$", re.I | re.M)
# \s после «Вердикт» сознательно переходит строку: в проектах вердикт часто
# пишут «## Вердикт» и значение следующей строкой (J65.4: сужение до [ \t]
# ломало 19 реальных review-файлов).
VERDICT_APPROVE_RE = re.compile(r"\b(approve|approved|одобрен\w*|одобрить)\b", re.I)
# SELF_REVIEW-защита (решение Заказчика 2026-10-03): review-файл обязан нести
# Reviewer-Delegation: deleg_<id> — платформенный id делегации ревьюера
# (реестр async_delegations устойчив к пересозданию main-сессий: id
# уникален и не зависит от имени сессии).
REVIEWER_META_RE = re.compile(r"Reviewer-Delegation[^A-Za-z0-9]{0,6}(deleg[-_][A-Za-z0-9]+)", re.I)
VERDICT_RETURN_RE = re.compile(r"\b(return|returned|доработк\w*|вернуть)\b", re.I)
# J65.4: «Не одобрить» — отказ, а не approve по слову «одобрить».
VERDICT_NEGATED_RE = re.compile(r"\bне\s+одобр\w*", re.I)
# J65.4: строка «Commit: <sha>» (или «Reviewed-Commit:») — на каком коммите
# выдан вердикт; раннер сверяет ее с проверявшимся HEAD (STALE).
REVIEW_COMMIT_RE = re.compile(
    r"^[ \t]*(?:[-*][ \t]+)?(?:\*\*)?(?:Reviewed-)?Commit(?:\*\*)?:(?:\*\*)?[ \t]*"
    r"`?([0-9a-f]{7,40})`?[ \t]*$", re.I | re.M)
QA_SECTION = "6"  # раздел 6.x — QA-цикл, не dev (J10)

# --- J46: карта архитектуры — обязательный артефакт (решение Заказчика
# 2026-10-12: «ты еще забыл про map. Она же основной была») ---
# Строка-вердикт по карте в architecture-ревью: «Карта: обновлена» (когда
# architecture/** менялся в пакете) ИЛИ «Карта: без изменений» (с
# обоснованием). Регистр точный — машиночитаемый контракт, не проза.
MAP_VERDICT_RE = re.compile(
    r"^\s*\*{0,2}\s*Карта:\s*(обновлена|без изменений)\s*\*{0,2}\s*$", re.M)
# Продуктовые дельты архивного пакета: эвристика по текстам пакета (те же
# зоны, что в воротах dev_task — flow_transition.PRODUCT_DELTA_PREFIXES).
ARCHIVED_PRODUCT_PATH_RE = re.compile(r"\b(backend|services|frontend|design)/")


def archived_delta_problems(repo: Path) -> dict[str, list[str]]:
    """Контракт 7: Requirements дельт archived-пакетов против master-spec.

    Для каждого каталога openspec/changes/archive/<id>/ со дельтами specs/
    проверяет: каждый Requirement дельты присутствует в openspec/specs/,
    а Requirements из блока «## REMOVED Requirements» — отсутствуют.
    Возвращает {change_id: [проблемы]} (пустой список = дельты слиты).

    Выделено из run_check для переиспользования фактом change.archived
    в flow_state (усиление P0.1): логика одна, парсеры не дублируются.
    """
    problems: dict[str, list[str]] = {}
    arch_dir = repo / "openspec" / "changes" / "archive"
    if not arch_dir.is_dir():
        return problems
    specs_root = repo / "openspec" / "specs"
    master_text = "\n".join(
        sf.read_text(encoding="utf-8") for sf in specs_root.rglob("spec.md")
    ) if specs_root.is_dir() else ""
    # Требования, снятые REMOVED-декларацией любого archived-пакета: старая
    # дельта с ADDED/MODIFIED такого требования не должна фейлить контракт 7 —
    # оно легитимно исчезло из master-spec (redesign-console снял требование
    # r3 «поверх токенов V3», заменив на «Пульт»).
    removed_anywhere: set[str] = set()
    for d in sorted(p for p in arch_dir.iterdir() if p.is_dir()):
        ds_root = d / "specs"
        if not ds_root.is_dir():
            continue
        for ds in sorted(ds_root.rglob("spec.md")):
            m_all = re.search(
                r"##\s*REMOVED Requirements.*?(?=^##\s|\Z)",
                ds.read_text(encoding="utf-8"), re.M | re.S,
            )
            if m_all:
                removed_anywhere.update(
                    t.strip()
                    for t in re.findall(
                        r"^(?:-\s*)?###\s*Requirement:\s*(.+)$",
                        m_all.group(0), re.M,
                    )
                )
    for d in sorted(p for p in arch_dir.iterdir() if p.is_dir()):
        missing: list[str] = []
        delta_specs = d / "specs"
        if delta_specs.is_dir():
            for ds in sorted(delta_specs.rglob("spec.md")):
                delta_text = ds.read_text(encoding="utf-8")
                for m in re.finditer(r"^### Requirement:\s*(.+)$", delta_text, re.M):
                    title = m.group(1).strip()
                    removed = re.search(
                        r"##\s*REMOVED Requirements.*?(?=^##\s|\Z)",
                        delta_text,
                        re.M | re.S,
                    )
                    if removed and f"### Requirement: {title}" in removed.group(0):
                        if f"### Requirement: {title}" in master_text:
                            missing.append(f"REMOVED '{title}' все еще в master-spec")
                    elif (
                        title not in removed_anywhere
                        and f"### Requirement: {title}" not in master_text
                    ):
                        missing.append(f"'{title}' не слит в master-spec")
        problems[d.name] = missing
    return problems


def closed_dev_tasks(tasks_text: str) -> list[str]:
    """Закрытые dev-задачи ([x]) tasks.md; QA-раздел 6.x исключен (J10).

    Исключены также ops/docs-задачи (маркер `[ops]`/`[docs]` после чекбокса):
    боевая приемка Заказчика / верификация фактов вместо code-review
    (контракт flow_control: ops_task/docs_task, J10 не применяется).
    `[design]`-задачи (design_task/ui_designer, решение
    2026-10-05-design-task-flow1) тоже исключены: артефакт — мокап в design/,
    приемка — утверждение Заказчиком (не review-файл); дизайн-фаза опциональна
    — в пакетах без UI-дельты задачи [design] может не быть вовсе.

    Н11 (аудит 2026-10-23): между номером и маркером роли допустимы
    промежуточные метки («[x] 5.3 [M] [ops]» — класс размера [S]/[M]/[P]
    и т.п.). Прежний regex с единственной опциональной скобкой не видел
    маркер роли за меткой размера: ops-задача «[x] 5.3 [M] [ops]» считалась
    dev — ложное требование code-review. Теперь роль ищется среди ВСЕХ
    скобочных меток строки после номера, порядок и количество не важны.
    """
    out = []
    for m in re.finditer(r"^[-*]\s*\[x\]\s*(\d+(?:\.\d+)*)[^\n]*$", tasks_text, re.M):
        num = m.group(1)
        if num.split(".")[0] == QA_SECTION:
            continue
        tags = set(re.findall(r"\[([A-Za-z]+)\]", m.group(0)))
        if tags & {"ops", "docs", "design"}:
            continue
        out.append(num)
    return out


def parse_verdict(text: str) -> str | None:
    """Вердикт из review-файла по формату code_reviewer_agent.md: 'approve' | 'return' | None.

    Вердикт — заголовок `## Вердикт: approve|return` (или Одобрить/Вернуть).
    Решает ПОСЛЕДНИЙ решающий заголовок файла (J65.4): повторная проверка,
    дописанная в конец append-only файла, отменяет прежний вердикт.
    «return»/«Вернуть»/«доработка» и «Не одобрить» — return; заголовок с
    обоими словами (шаблон «Одобрить / Вернуть») — return (fail-closed).
    Строка без заголовка (`Вердикт: …` прозой) вердиктом не считается."""
    found = None
    for m in VERDICT_LINE_RE.finditer(text):
        v = m.group(1).strip().strip("*").strip().lower()
        if VERDICT_RETURN_RE.search(v) or VERDICT_NEGATED_RE.search(v):
            found = "return"
        elif VERDICT_APPROVE_RE.search(v):
            found = "approve"
    return found


def review_commit(text: str) -> str | None:
    """SHA из последней строки `Commit: <sha>` review-файла или None (J65.4)."""
    found = REVIEW_COMMIT_RE.findall(text)
    return found[-1].lower() if found else None


def approved_review_tasks(repo: Path, change_id: str,
                          warns: list[str] | None = None) -> dict[str, str]:
    """task-id → имя review-файла АКТУАЛЬНОЙ итерации с вердиктом approve
    (code-reviews/<change-id>/; BUG-AF-RECHECK-003).

    Действует вердикт ПОСЛЕДНЕЙ итерации задачи (max rev среди ВСЕХ
    review-файлов задачи — имена и review-mapping.json): approve→return —
    не покрыто; return→approve — покрыто; approve→return→approve — покрыто
    последней. Файлы одной итерации (одинаковый rev, напр. копии-привязки
    review-<task>-NNN.md к review-NNN.md) согласованы: вердикты должны
    совпадать, мета Reviewer-Delegation достаточна хотя бы у одного файла
    итерации. Нечитаемый или противоречивый вердикт последней итерации —
    задача НЕ покрыта + сообщение в warns (если передан), не молчаливая
    подмена старым approve.
    """

    def _warn(msg: str) -> None:
        if warns is not None:
            warns.append(msg)

    cr_dir = repo / "code-reviews" / change_id
    if not cr_dir.is_dir():
        return {}
    # Все файлы-кандидаты: (rev, имя файла, задачи) — из имен (два формата)
    # и исторической карты review-mapping.json.
    entries: list[tuple[int, str, list[str]]] = []
    for rf in cr_dir.glob("review-*.md"):
        m = REVIEW_FILE_REV_FIRST.match(rf.name)
        if m:
            rev, task = int(m.group(1)), m.group(2)
        else:
            m = REVIEW_FILE_TASK_FIRST.match(rf.name)
            if not m:
                continue
            task, rev = m.group(1), int(m.group(2))
        # Нормализация: имя может объединять несколько задач (review-001-2.1-2.2-dnd.md)
        # или нести суффикс (review-001-1.1-auth-me.md) — задачи = все числовые
        # идентификаторы вида N[.N...] в task-части имени
        nums = re.findall(r"\d+(?:\.\d+)*", task)
        entries.append((rev, rf.name, nums if nums else [task]))
    mapping_file = cr_dir / "review-mapping.json"
    if mapping_file.is_file():
        try:
            mapping = json.loads(mapping_file.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            mapping = {}
        for fname, task_ids in mapping.items():
            if fname.startswith("_") or not isinstance(task_ids, list):
                continue
            if not (cr_dir / fname).is_file():
                continue
            parts = fname.split("-")
            # «review-002.md» → rev 002 (суффикс .md отсекается); без номера — 0
            num = parts[1].split(".")[0] if len(parts) > 1 else ""
            rev = int(num) if num.isdigit() else 0
            entries.append((rev, fname, [str(t) for t in task_ids]))

    # Актуальная итерация каждой задачи: max rev; файлы одной итерации
    # (одинаковый rev) собираются вместе — вердикт решает итерация целиком.
    # Мета Reviewer-Delegation — свойство СОБЫТИЯ ревью (rev): копии-привязки
    # review-<task>-NNN.md ссылаются на источник review-NNN.md, где мета.
    latest: dict[str, tuple[int, dict[str, tuple[str | None, bool]]]] = {}
    meta_by_rev: dict[int, bool] = {}
    for rev, fname, tasks in entries:
        text = (cr_dir / fname).read_text(encoding="utf-8", errors="replace")
        verdict = parse_verdict(text)
        meta = bool(REVIEWER_META_RE.search(text))
        meta_by_rev[rev] = meta_by_rev.get(rev, False) or meta
        for task_id in tasks:
            cur = latest.get(task_id)
            if cur is None or rev > cur[0]:
                latest[task_id] = (rev, {fname: (verdict, meta)})
            elif rev == cur[0]:
                cur[1].setdefault(fname, (verdict, meta))

    covered: dict[str, str] = {}
    for task_id, (rev, files) in sorted(latest.items()):
        names = ", ".join(sorted(files))
        verdicts = {v for v, _ in files.values() if v is not None}
        if not verdicts:
            _warn(
                f"{change_id}: задача {task_id}: вердикт последней итерации "
                f"(rev {rev:03d}: {names}) не читается — задача НЕ покрыта "
                f"(BUG-AF-RECHECK-003: не подменяем старым approve)")
            continue
        if len(verdicts) > 1:
            _warn(
                f"{change_id}: задача {task_id}: противоречивые вердикты "
                f"последней итерации (rev {rev:03d}: {names}) — задача НЕ "
                f"покрыта, нужно решение ревьюера")
            continue
        if "return" in verdicts:
            continue  # легитимный возврат: покрытия нет до нового approve
        # Все вердикты итерации — approve: у СОБЫТИЯ ревью (rev) есть
        # Reviewer-Delegation хотя бы в одном файле (копии-привязки ссылаются
        # на источник, мета живет в первичном review-файле события).
        if not meta_by_rev.get(rev, False):
            _warn(
                f"{change_id}: задача {task_id}: approve последней итерации "
                f"(rev {rev:03d}: {names}) без Reviewer-Delegation — задача "
                f"НЕ покрыта (защита SELF_REVIEW, J10)")
            continue
        covered[task_id] = next(
            (fname for fname, (_, meta) in sorted(files.items()) if meta),
            sorted(files)[0])
    return covered


def archived_package_has_product_deltas(d: Path) -> bool:
    """Архивный пакет касается продуктового кода (J46): его тексты
    (proposal/design/tasks/sdd) упоминают пути backend/|services/|frontend/|design/.
    Детерминированная эвристика: у архива нет diff'а — зоны берутся из
    описания пакета; тот же набор зон, что в воротах dev_task."""
    for name in ("proposal.md", "design.md", "tasks.md", "sdd.md"):
        f = d / name
        if f.is_file() and ARCHIVED_PRODUCT_PATH_RE.search(
                f.read_text(encoding="utf-8", errors="replace")):
            return True
    return False


def map_verdict_ok(repo: Path, change_id: str) -> tuple[bool, str]:
    """(ok, что_не_так) — вердикт по карте в architecture-ревью архива (J46).

    Файл ищется в test-model/reviews/<change>/review-NNN-architecture.md;
    если architecture-ревью нет вовсе — проверка неприменима (ретро-пакеты
    до J46, миграцию строк делает ПМ) → (True, ""). Если файлы есть, хотя
    бы один обязан нести «Карта: обновлена» или «Карта: без изменений».
    """
    rev_dir = repo / "test-model" / "reviews" / change_id
    files = sorted(rev_dir.glob("review-*-architecture.md")) \
        if rev_dir.is_dir() else []
    if not files:
        return True, ""
    for rf in files:
        if MAP_VERDICT_RE.search(rf.read_text(encoding="utf-8",
                                              errors="replace")):
            return True, ""
    return False, ", ".join(rf.name for rf in files)


# --- SLA-гейты (change sla-budgets-1: FR-6..FR-9, design D6/D7) -------------
# ops/sla/budgets.json валидируется по схеме sla-budgets/1 (одна трактовка —
# scripts/sla_budgets.py, design D4); у пакетов, упоминающих сервисы из
# budgets.json, design обязан нести блок ## SLA с трассировкой бюджетов (FR-7),
# актуальная итерация architecture-ревью — строку SLA: (FR-8). Fallback I3
# (FR-9): файла нет или services пуст — все SLA-правила молчат; неразбираемый
# JSON fallback не активирует (FLOW-ERROR, design D7, NFR-5).
SLA_BUDGETS_REL = "ops/sla/budgets.json"
SLA_BLOCK_RE = re.compile(r"^##\s+SLA\b", re.M)
SLA_TRACE_RE_TMPL = (r"^[-*]\s*{bid}\s*[—–:-]\s*"
                     r"(соблюдается|конфликт|не применим)\b")
SLA_REVIEW_LINE_RE = re.compile(
    # регистронезависимый ТОЛЬКО ключ (design D6); значение — case-sensitive:
    # `SLA: ПРОВЕРЕНО` не вердикт (review-impl-001 #2)
    r"^[Ss][Ll][Aa]:\s*(проверено|n/a|конфликт\s*[—–-]\s*\S+)", re.M)


def sla_parse_budgets(repo: Path) -> tuple[object | None, str | None]:
    """(data, причина-парсинга) для ops/sla/budgets.json; файла нет → (None, None)."""
    path = repo / SLA_BUDGETS_REL
    if not path.is_file():
        return None, None
    try:
        return json.loads(path.read_text(encoding="utf-8")), None
    except (OSError, ValueError) as exc:
        return None, str(exc)


def _load_sla_validator(base: Path | None = None) -> object | None:
    """Загрузить валидатор схемы sla-budgets/1 — соседний файл sla_budgets.py
    рядом с flow_check.py (design D4: одна трактовка схемы).

    Не statement-import и не import-механизм по имени: sla_budgets.py
    ставится в проект только с factory_init --with-sla (спека artifacts,
    сценарий «Без --with-sla SLA-файлы не ставятся»), поэтому статический
    импорт в копируемом flow_check нарушил бы инвариант BUG-026
    (TC-BUG-026-001: копируемый скрипт приносит свои импорты). Файла нет —
    не падение, а None: вызывающий решает fail-closed (NFR-5).
    """
    path = (base or Path(__file__).resolve().parent) / "sla_budgets.py"
    if not path.is_file():
        return None
    import importlib.util
    spec = importlib.util.spec_from_file_location("sla_budgets", path)
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def sla_fallback_silent(data: object) -> bool:
    """Fallback I3 (FR-9): services отсутствует/пуст/не список — молчание.

    Приоритет fallback над валидацией (design D7): чужая schema и прочие
    несоответствия файла при пустых services не проверяются.
    """
    services = data.get("services") if isinstance(data, dict) else None
    return not isinstance(services, list) or not services


def sla_service_ids(data: object) -> list[str]:
    """ID сервисов в порядке файла (строковые id; мусор пропускается)."""
    if not isinstance(data, dict):
        return []
    return [s["id"] for s in data.get("services", [])
            if isinstance(s, dict) and isinstance(s.get("id"), str)]


def sla_loadtest_problems(repo: Path, data: object) -> list[str]:
    """Бюджеты tier=loadtest без файла-сценария НТ (M-2).

    Проверка с контекстом репо (tests/**), поэтому у гейта, не у валидатора.
    Сценарий ищется по подстроке loadtest в ИМЕНИ ФАЙЛА (basename) внутри
    tests/ — спека deterministic-flow: «файл с loadtest в имени»
    (review-impl-001 #3: совпадение по имени каталога не засчитывается).
    """
    problems: list[str] = []
    tests_dir = repo / "tests"
    has_scenario = tests_dir.is_dir() and any(
        p.is_file() and "loadtest" in p.name.lower()
        for p in tests_dir.rglob("*"))
    if has_scenario:
        return problems
    services = data.get("services", []) if isinstance(data, dict) else []
    for svc in services:
        if not isinstance(svc, dict):
            continue
        for budget in svc.get("budgets") or []:
            if isinstance(budget, dict) and budget.get("tier") == "loadtest":
                problems.append(
                    f"{svc.get('id')}/{budget.get('metric')}: tier loadtest без "
                    "файла-сценария НТ — нет файла tests/** с loadtest в имени "
                    "файла (матрица design D2, M-2)")
    return problems


def sla_affected_services(impact_text: str, service_ids: list[str]) -> list[str]:
    """Затронутые сервисы: id из budgets.json, встреченные в impact.md.

    Word-boundary-матч, регистр как в файле (research §7: глаголы/склонения
    не матчатся; ложные срабатывания на подстроках ловятся калибровкой).
    """
    return [sid for sid in service_ids
            if re.search(rf"\b{re.escape(sid)}\b", impact_text)]


def sla_budget_ids(data: object, service_ids: list[str]) -> list[str]:
    """ID бюджетов затронутых сервисов в порядке файла."""
    ids: list[str] = []
    services = data.get("services", []) if isinstance(data, dict) else []
    for svc in services:
        if not isinstance(svc, dict) or svc.get("id") not in service_ids:
            continue
        for budget in svc.get("budgets") or []:
            if isinstance(budget, dict) and isinstance(budget.get("metric"), str):
                ids.append(f"{svc.get('id')}/{budget['metric']}")
    return ids


def sla_section_problems(design_text: str,
                         budget_ids: list[str]) -> tuple[list[str], list[str]]:
    """(проблемы трассировки, ID со статусом «конфликт») по design.md (FR-7).

    Блок ## SLA — от заголовка до следующего заголовка ##; каждый бюджет
    обязан нести строку `- <id> — соблюдается|конфликт|не применим`.
    """
    head = SLA_BLOCK_RE.search(design_text)
    if head is None:
        return ([f"нет блока ## SLA в design.md — не трассированы: "
                 f"{', '.join(budget_ids[:5])}"], [])
    nxt = design_text.find("\n## ", head.end())
    block = design_text[head.end(): nxt if nxt != -1 else len(design_text)]
    missing: list[str] = []
    conflicts: list[str] = []
    for bid in budget_ids:
        line = re.search(SLA_TRACE_RE_TMPL.format(bid=re.escape(bid)),
                         block, re.M)
        if line is None:
            missing.append(bid)
        elif line.group(1) == "конфликт":
            conflicts.append(bid)
    problems = [f"нет трассировки бюджета {bid} в блоке ## SLA (формат: "
                f"- {bid} — соблюдается | конфликт | не применим)"
                for bid in missing]
    return problems, conflicts


def sla_conflict_diff_status(repo: Path) -> tuple[bool, str]:
    """(дифф пакета правит budgets.json?, причина если неопределимо).

    База сравнения — merge-base HEAD с origin/main; дифф только по
    ops/sla/budgets.json. Fail-closed (NFR-5): git или база недоступны →
    (False, причина) — вызывающий превращает это в FLOW-ERROR.
    """
    try:
        base = subprocess.run(
            ["git", "-C", str(repo), "merge-base", "HEAD", "origin/main"],
            capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"git недоступен ({exc})"
    if base.returncode != 0:
        detail = (base.stderr or base.stdout).strip()[:120]
        return False, (f"git merge-base HEAD origin/main не определил базу "
                       f"({detail or 'нет origin/main?'})")
    diff = subprocess.run(
        ["git", "-C", str(repo), "diff", "--name-only", base.stdout.strip(),
         "HEAD", "--", SLA_BUDGETS_REL],
        capture_output=True, text=True, timeout=30)
    if diff.returncode != 0:
        return False, f"git diff не выполнился ({diff.stderr.strip()[:120]})"
    return bool(diff.stdout.strip()), ""


def sla_review_line_ok(repo: Path, change_id: str) -> tuple[bool, str]:
    """(ок, имя файла без строки SLA) по architecture-ревью change (FR-8).

    Смотрится только актуальная итерация (max NNN, как map_verdict_ok,
    BUG-AF-RECHECK-003): поздний return отменяет старую строку SLA.
    Ревью нет вовсе — no-op (порядок стадии держат ворота архитектора).
    """
    rev_dir = repo / "test-model" / "reviews" / change_id
    files = sorted(rev_dir.glob("review-*-architecture.md")) \
        if rev_dir.is_dir() else []
    if not files:
        return True, ""
    latest = files[-1]
    if SLA_REVIEW_LINE_RE.search(latest.read_text(encoding="utf-8",
                                                  errors="replace")):
        return True, ""
    return False, latest.name


# --- J66: раскладка автотестов (спека qa-pipeline, «Раскладка автотестов») ---
# tests/unit — dev; tests/api|web|integration (+ smoke_cross, archive) —
# qa_automation. Строгость — test-model/test-layout.json {"mode": ...}:
# warn (дефолт, файла нет) → FLOW-WARNING, strict → FLOW-ERROR; битый файл —
# FLOW-ERROR (не молчаливый дефолт). Смягчение strict → warn — решение
# Заказчика (файл — PROTECTED_PATHS).
TEST_LAYOUT_REL = "test-model/test-layout.json"
TEST_LAYOUT_MODES = ("warn", "strict")
TEST_LAYOUT_DIRS = ("unit", "api", "web", "integration", "smoke_cross", "archive")
# Каталоги без требования TC-ID (тесты dev пишутся без кейсов).
TEST_LAYOUT_NO_TC = ("unit",)
# Стек уровня: запрещенные импорты (unit/integration — без сети и браузера).
TEST_LAYOUT_FORBIDDEN = {
    "unit": ("requests", "playwright"),
    "integration": ("requests", "playwright"),
    "api": ("playwright",),
}


def imported_top_modules(text: str) -> set[str] | None:
    """Верхние имена импортируемых модулей (ast: import a, b / from a.b import
    c; вложенные в функции — тоже). Динамика `importlib.import_module("x")` и
    `pytest.importorskip("x")` со строковым литералом учитывается. Строки и
    docstring не считаются. SyntaxError → None (вызывающий решает)."""
    import ast
    import warnings
    try:
        # SyntaxWarning (например, "\\d" в строке теста) — не дело ворот:
        # без подавления она шумит в stderr, а под -W error ломает разбор.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(text, filename="<test>")
    except SyntaxError:
        return None
    mods: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            mods.add(node.module.split(".")[0])
        elif (isinstance(node, ast.Call) and node.args
              and isinstance(node.args[0], ast.Constant)
              and isinstance(node.args[0].value, str)):
            fn = node.func
            name = fn.attr if isinstance(fn, ast.Attribute) else (
                fn.id if isinstance(fn, ast.Name) else "")
            if name in ("import_module", "importorskip", "__import__"):
                mods.add(node.args[0].value.split(".")[0])
    return mods


def layout_mode_of(repo: Path) -> tuple[str, str | None]:
    """Режим раскладки проекта: (mode, problem). Файла нет → ("warn", None);
    нечитаемый/неизвестный режим → ("strict", описание) — вызывающий
    обязан выдать FLOW-ERROR."""
    path = repo / TEST_LAYOUT_REL
    if not path.is_file():
        return "warn", None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return "strict", f"{TEST_LAYOUT_REL} не читается ({exc})"
    mode = data.get("mode") if isinstance(data, dict) else None
    if mode not in TEST_LAYOUT_MODES:
        return "strict", (f"{TEST_LAYOUT_REL}: mode={mode!r}, ожидается "
                          f"{'|'.join(TEST_LAYOUT_MODES)}")
    return mode, None


def layout_level_of(repo: Path, tf: Path) -> str | None:
    """Каталог уровня тестового файла (unit/api/…) или None — вне раскладки."""
    parts = tf.relative_to(repo / "tests").parts
    if len(parts) >= 2 and parts[0] in TEST_LAYOUT_DIRS:
        return parts[0]
    return None


def layout_findings(repo: Path, test_files: list[Path]) -> list[str]:
    """Нарушения раскладки и стека уровня (без учета режима)."""
    out: list[str] = []
    for tf in sorted(test_files):
        rel = tf.relative_to(repo)
        level = layout_level_of(repo, tf)
        if level is None:
            out.append(f"{rel}: тест вне раскладки tests/"
                       f"{{{','.join(TEST_LAYOUT_DIRS)}}}/ (J66)")
            continue
        forbidden = TEST_LAYOUT_FORBIDDEN.get(level, ())
        if not forbidden:
            continue
        mods = imported_top_modules(
            tf.read_text(encoding="utf-8", errors="replace"))
        if mods is None:
            out.append(f"{rel}: не разбирается (SyntaxError) — стек уровня "
                       f"tests/{level}/ не проверен (J66)")
            continue
        for mod in forbidden:
            if mod in mods:
                out.append(f"{rel}: импорт {mod} в tests/{level}/ — "
                           f"нарушение стека уровня (J66)")
    return out


def is_legacy_impact_template(d: Path) -> bool:
    """openspec/changes/_template/ с одним impact.md (и без specs/) —
    шаблон, который factory_init клал туда до 2026-11-07."""
    if d.name != "_template" or not d.is_dir():
        return False
    files = [p.relative_to(d).as_posix() for p in d.rglob("*") if p.is_file()]
    return files == ["impact.md"]


def errs(*msg):
    for m in msg:
        print(f"FLOW-ERROR: {m}")
    return len(msg)


def warns(*msg):
    for m in msg:
        print(f"FLOW-WARNING: {m}")
    return len(msg)


def check(repo: Path) -> int:
    errors = 0
    openspec = repo / "openspec"
    tm = repo / "test-model"

    # --- J46 (а): карта архитектуры — обязательный артефакт проекта ---
    # Проект с продуктовым кодом (backend/ или services/) обязан нести
    # architecture/map.md — основной артефакт роли архитектора; отсутствие
    # = FLOW-ERROR (решение Заказчика 2026-10-12).
    if (repo / "backend").is_dir() or (repo / "services").is_dir():
        if not (repo / "architecture" / "map.md").is_file():
            errors += errs(
                "карта архитектуры отсутствует (J46): нет architecture/map.md — "
                "основной артефакт роли architect обязателен для проекта с "
                "backend/ или services/")

    # --- factory-init: рассинхрон промптов с эталоном фабрики (если фабрика на машине) ---
    project_agents = repo / "agents"
    if project_agents.is_dir():
        factory_agents = fp.factory_home() / "agents"
        if factory_agents.is_dir():
            import hashlib
            stale = []
            for dst in sorted(project_agents.glob("*.md")):
                src = factory_agents / dst.name
                if not src.is_file():
                    continue
                m = re.search(r"factory-version: ([0-9a-f]{12})", dst.read_text(encoding="utf-8", errors="replace")[:300])
                cur = hashlib.sha256(src.read_bytes()).hexdigest()[:12]
                if m and m.group(1) != cur:
                    stale.append(dst.name)
            if stale:
                warns(
                    f"промпты устарели относительно ~/ai-factory: {', '.join(stale[:5])} "
                    f"— обнови: factory_init.py --target {repo.name} --name <name> --force"
                )

    # --- Этап 2: change-пакет требует requirements.md (контракт 1) ---
    req = repo / "requirements.md"
    # --- Контракт 1 (C1): преамбула ответственности в requirements.md ---
    if req.is_file():
        req_text = req.read_text(encoding="utf-8")
        req_head = req_text[:600]
        # Преамбула может идти после заголовка H1 — ищем первую цитату-строку
        preamble = re.search(r"^>\s*Статус:", req_head, re.M)
        if not preamble:
            errors += errs(
                "requirements.md: нет преамбулы ответственности (контракт 1, C1): "
                "> Статус: ... | Автор: ba_agent | История: r1 → ... → rN"
            )
        elif "Автор:" not in req_head:
            errors += errs(
                "requirements.md: в преамбуле нет поля «Автор:» (контракт 1, C1)"
            )
        change_req_preamble = (preamble is not None and "Автор:" in req_head)

        # --- Контракт 1 (E3): структурная валидация ТЗ скриптом ---
        # 1) Все 7 разделов (допускаются вариации заголовков с «##»).
        required_sections = (
            "описание", "аудитория", "функциональн", "нефункциональн",
            "приорит", "ограничен", "открытые вопросы",
        )
        low = req_text.lower()
        for sec in required_sections:
            if not re.search(rf"^#+\s.*{sec}", low, re.M):
                errors += errs(
                    f"requirements.md: нет раздела «{sec}» (контракт 1, E3)"
                )
        # 2) Уникальность FR-N / NFR-N: определение (раздел FR/NFR или MoSCoW)
        #    — каждое ровно один раз; упоминания в связках (дельты, сценарии)
        #    не считаются. Эвристика: считаем только в строках-определениях
        #    (маркированный список с идентификатором в начале описания).
        def_lines = re.findall(r"^[-*]\s*(?:\*\*)?(FR|NFR)-(\d+)\b", req_text, re.M)
        ids_def = [f"{kind}-{num}" for kind, num in def_lines]
        dupes = sorted({i for i in ids_def if ids_def.count(i) > 1})
        if dupes:
            errors += errs(
                "requirements.md: дубликаты идентификаторов в определениях "
                "(контракт 1, E3): " + ", ".join(dupes[:6])
            )
        # 3) Нет TBD/TODO.
        for marker in ("TBD", "TODO"):
            if re.search(rf"\b{marker}\b", req_text):
                errors += errs(
                    f"requirements.md: найден {marker} (контракт 1, E3) — реши и запиши"
                )
        # 4) Оценочные формулировки в строках FR (эвристика, контракт 1).
        for ln in req_text.splitlines():
            if re.match(r"^[-\d].*\bFR-\d+", ln) and re.search(
                r"\b(быстро|удобно|просто|понятно)\b", ln, re.I
            ):
                errors += errs(
                    f"requirements.md: оценочная формулировка без критерия в FR-строке "
                    f"(контракт 1, E3): {ln.strip()[:80]}"
                )
    else:
        change_req_preamble = False
    change_req_ok = change_req_preamble and req.is_file()
    active_changes = []
    archived_changes = []
    ch_dir = openspec / "changes"
    arch_dir = ch_dir / "archive" if ch_dir.is_dir() else None
    if arch_dir is not None and arch_dir.is_dir():
        for d in sorted(p for p in arch_dir.iterdir() if p.is_dir()):
            archived_changes.append(d)

    # --- Контракт 7: archived change должен быть слит в master-spec ---
    if specs_dir_check := (openspec / "specs"):
        for d in archived_changes:
            delta_problems = archived_delta_problems(repo).get(d.name, [])
            if delta_problems:
                errors += errs(
                    f"openspec/changes/archive/{d.name}: master-spec не соответствует дельтам (контракт 7): "
                    + "; ".join(delta_problems[:5])
                )

    # --- J46 (б): архивный пакет с продуктовыми дельтами обязан нести
    # вердикт по карте в architecture-ревью («Карта: обновлена» /
    # «Карта: без изменений»; строку пишет архитектор при ревью пакета).
    # Ревью нет вовсе — проверка неприменима (ретро-пакеты до J46; миграцию
    # строк «Карта:» в существующие ревью делает ПМ отдельно).
    for d in archived_changes:
        if not archived_package_has_product_deltas(d):
            continue
        ok, files = map_verdict_ok(repo, d.name)
        if not ok:
            errors += errs(
                f"openspec/changes/archive/{d.name}: в architecture-ревью нет "
                f"вердикта по карте (J46): {files} — нужна строка "
                f"«Карта: обновлена» или «Карта: без изменений» "
                f"(контракт 7-дополнение, J46)")

    if ch_dir.is_dir():
        for d in sorted(p for p in ch_dir.iterdir() if p.is_dir()):
            if d.name == "archive":
                continue
            if is_legacy_impact_template(d):
                # прежнее место шаблона impact-карты (factory_init до
                # 2026-11-07): только _template/impact.md, без дельт — не
                # change-пакет. Любой другой _* проверяется как пакет.
                warns(f"openspec/changes/{d.name}/: легаси-шаблон impact-карты "
                      "— удали каталог (шаблон теперь templates/impact.template.md; "
                      "openspec validate --strict на нем падает)")
                continue
            active_changes.append(d)
            change_req = d / "requirements.md"
            if not change_req.is_file() and not change_req_ok:
                errors += errs(
                    f"openspec/changes/{d.name}/: change-пакет без requirements.md (контракт 1)"
                )
            # --- Решение Заказчика 2026-10-02 (3.3/S7): архивация — функция sa ---
            # (контракт 7: автор спек сливает дельты; граф машинных правил приведен
            #  в соответствие, см. docs/shadow-r6-scenario.md)
            if CHANGE_ID.match(d.name) is None:
                errors += errs(
                    f"openspec/changes/{d.name}: change-id не в kebab-case из >=2 слов"
                )
            for must in ("proposal.md", "design.md", "tasks.md"):
                if not (d / must).is_file():
                    errors += errs(
                        f"openspec/changes/{d.name}/: отсутствует {must} (контракт 2)"
                    )
            specs = d / "specs"
            if specs.is_dir() and not any(specs.rglob("spec.md")):
                errors += errs(
                    f"openspec/changes/{d.name}/: нет дельт specs/*/spec.md (контракт 2)"
                )
            # --- J10: обязательный code-review закрытых dev-задач ---
            tasks_file = d / "tasks.md"
            if tasks_file.is_file():
                closed = closed_dev_tasks(tasks_file.read_text(encoding="utf-8", errors="replace"))
                if closed:
                    review_warns: list[str] = []
                    covered = approved_review_tasks(repo, d.name, review_warns)
                    # BUG-AF-RECHECK-003: нечитаемая/противоречивая последняя
                    # итерация — не молчаливая подмена старым approve, а WARNING.
                    for w in review_warns:
                        warns(f"code-reviews/: {w}")
                    if not covered:
                        errors += errs(
                            f"openspec/changes/{d.name}: {len(closed)} закрытых dev-задач без "
                            f"code-review — каталог code-reviews/{d.name}/ пуст или без approve-вердиктов (J10): "
                            + ", ".join(closed)
                        )
                    else:
                        uncovered = [t for t in closed if t not in covered]
                        if uncovered:
                            errors += errs(
                                f"openspec/changes/{d.name}: закрытые dev-задачи без review-файла "
                                f"с вердиктом approve в code-reviews/{d.name}/ (J10): "
                                + ", ".join(uncovered)
                            )

    # --- sdd.md: активный change требует SDD (контракт 2) ---
    sdd = repo / "sdd.md"
    change_sdd = None
    for d in active_changes:
        cand = d / "sdd.md"
        if cand.is_file():
            change_sdd = cand
            break
    if active_changes and not sdd.is_file() and change_sdd is None:
        errors += errs("активный change-пакет без sdd.md (контракт 2)")

    # --- SLA-гейты (change sla-budgets-1, FR-6..FR-9; design D6/D7) ----------
    # Fallback I3 (FR-9): нет budgets.json или services пуст — молчание.
    sla_data, sla_parse_err = sla_parse_budgets(repo)
    if sla_parse_err is not None:
        errors += errs(
            f"SLA_BUDGETS_INVALID: {SLA_BUDGETS_REL} не разбирается "
            f"({sla_parse_err[:120]}) — неразбираемый JSON fallback I3 не "
            "активирует (design D7, NFR-5)")
    elif not sla_fallback_silent(sla_data):
        # Валидатор — единая трактовка схемы (design D4); без него
        # fail-closed (NFR-5): файл без проверки красным не проходит.
        sla_validator = _load_sla_validator()
        if sla_validator is None:
            errors += errs(
                f"SLA_BUDGETS_INVALID: {SLA_BUDGETS_REL} есть, но валидатор "
                "sla_budgets.py не найден рядом с flow_check — проверка "
                "невозможна; установи: python3 scripts/factory_init.py "
                "--target . --with-sla (fail-closed, NFR-5)")
        else:
            sla_problems = sla_validator.validate(sla_data)
            sla_problems += sla_loadtest_problems(repo, sla_data)
            if sla_problems:
                shown = "; ".join(sla_problems[:5])
                extra = len(sla_problems) - 5
                errors += errs(
                    f"SLA_BUDGETS_INVALID: {SLA_BUDGETS_REL} — {shown}"
                    + (f" (и еще {extra})" if extra > 0 else ""))
        service_ids = sla_service_ids(sla_data)
        for d in active_changes:
            impact_f = d / "impact.md"
            if not impact_f.is_file() or not service_ids:
                continue
            affected = sla_affected_services(
                impact_f.read_text(encoding="utf-8", errors="replace"),
                service_ids)
            if not affected:
                continue  # нет пересечения сервисов → no-op (FR-7)
            design_f = d / "design.md"
            design_text = (design_f.read_text(encoding="utf-8", errors="replace")
                           if design_f.is_file() else "")
            sec_problems, conflicts = sla_section_problems(
                design_text, sla_budget_ids(sla_data, affected))
            if sec_problems:
                errors += errs(
                    f"SLA_SECTION_MISSING: openspec/changes/{d.name}: "
                    + "; ".join(sec_problems[:5]))
            if conflicts:
                touched, cause = sla_conflict_diff_status(repo)
                if not touched:
                    if cause:
                        conflict_msg = (f"статус «конфликт» у "
                                        f"{', '.join(conflicts[:5])}, дифф не "
                                        f"проверяем: {cause} (fail-closed, NFR-5)")
                    else:
                        conflict_msg = (f"статус «конфликт» у "
                                        f"{', '.join(conflicts[:5])}, но дифф "
                                        f"пакета не правит {SLA_BUDGETS_REL} — "
                                        "пересмотр SLA обязан изменить машинный "
                                        "артефакт (FR-7)")
                    errors += errs(
                        f"SLA_SECTION_MISSING: openspec/changes/{d.name}: "
                        + conflict_msg)
            # FR-8: в SLA-условии (пересечение непусто) актуальная итерация
            # architecture-ревью обязана нести строку SLA:; ревью нет — no-op.
            review_ok, review_file = sla_review_line_ok(repo, d.name)
            if not review_ok:
                errors += errs(
                    f"SLA_REVIEW_MISSING: openspec/changes/{d.name}: в "
                    f"test-model/reviews/{d.name}/{review_file} (актуальная "
                    "итерация) нет строки SLA: проверено | n/a | конфликт — <решение>"
                )

    # --- Спеки: каждый Requirement должен иметь сценарий ---
    specs_dir = openspec / "specs"
    if specs_dir.is_dir():
        for sf in sorted(specs_dir.rglob("spec.md")):
            text = sf.read_text(encoding="utf-8")
            n_req = len(re.findall(r"^### Requirement:", text, re.M))
            n_scn = len(re.findall(r"^#### Scenario:", text, re.M))
            if n_req and n_scn == 0:
                errors += errs(f"{sf.relative_to(repo)}: {n_req} Requirement без Scenario")

    # --- remove-qa-checklist: контракт 3 (валидация чеклистов) удален ---
    # Этап qa_checklist упразднен: новые чеклисты не требуются и не
    # проверяются; существующие в test-model/checklists/ — append-only
    # история (не удаляются, но и не валидируются).

    # --- Кейсы new/: формат H1 + трассировка к спеке (контракт 4) ---
    # H1: 1 кейс = 1 файл, имя файла = ID кейса (допускается суффикс -update).
    # Заголовки кейсов: # TC-... или ## TC-... (оба уровня приняты практикой).
    # remove-qa-checklist: чеклист больше не предшественник кейсов — кейс
    # обязан трассироваться к спеке (### Requirement:/#### Scenario:),
    # «кейсы без чеклиста» больше не нарушение.
    TC_HEAD = re.compile(r"^#{1,3}\s+(TC-[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*-\d{3})", re.M)
    TRACE_RE = re.compile(r"(?:Requirement|Scenario):\s*([^\n|]+)", re.I)
    new_dir = tm / "new"
    case_files = list(new_dir.rglob("*.md")) if new_dir.is_dir() else []
    # Корпус заголовков спеки: master-spec + дельты активных пакетов.
    trace_titles: set[str] = set()
    if specs_dir.is_dir():
        for sf in specs_dir.rglob("spec.md"):
            text = sf.read_text(encoding="utf-8", errors="replace")
            trace_titles.update(
                t.strip() for t in re.findall(r"^### Requirement:\s*(.+)$", text, re.M))
            trace_titles.update(
                t.strip() for t in re.findall(r"^#### Scenario:\s*(.+)$", text, re.M))
    for d in active_changes:
        for sf in d.rglob("spec.md"):
            text = sf.read_text(encoding="utf-8", errors="replace")
            trace_titles.update(
                t.strip() for t in re.findall(r"^### Requirement:\s*(.+)$", text, re.M))
            trace_titles.update(
                t.strip() for t in re.findall(r"^#### Scenario:\s*(.+)$", text, re.M))
    for cf in case_files:
        text = cf.read_text(encoding="utf-8")
        tcs = TC_HEAD.findall(text)
        if not tcs:
            errors += errs(f"{cf.relative_to(repo)}: нет кейсов TC-***-NNN")
            continue
        if len(tcs) > 1:
            errors += errs(
                f"{cf.relative_to(repo)}: {len(tcs)} кейсов в одном файле — нарушение «1 кейс = 1 файл» (H1)"
            )
        elif cf.stem != tcs[0] and not cf.stem.startswith(tcs[0] + "-update"):
            errors += errs(
                f"{cf.relative_to(repo)}: имя файла не совпадает с ID кейса {tcs[0]} (H1)"
            )
        # Трассировка TC → Requirement/Scenario спеки (контракт 4): кейс без
        # ссылки на заголовок спеки — дефект трассировки (rule 6).
        refs = [t.strip() for t in TRACE_RE.findall(text)]
        if not refs or not any(r in trace_titles for r in refs):
            errors += errs(
                f"{cf.relative_to(repo)}: кейс без трассировки к спеке "
                f"(### Requirement:/#### Scenario:) — дефект (контракт 4)"
            )

    # --- approved/: требуют review с вердиктом «одобрить» (контракт 5/6) ---
    rev_dir = tm / "reviews"
    appr_dir = tm / "approved"
    reviews = list(rev_dir.rglob("review-*.md")) if rev_dir.is_dir() else []
    approved_by_change = {}
    if appr_dir.is_dir():
        for d in sorted(p for p in appr_dir.iterdir() if p.is_dir()):
            approved_by_change[d.name] = list(d.rglob("*.md"))
    for change, files in approved_by_change.items():
        if not files:
            errors += errs(f"test-model/approved/{change}/: пустая директория")
            continue
        it_reviews = sorted(rev_dir.rglob(f"review-*.md")) if rev_dir.is_dir() else []
        it_ok = any(
            change in r.read_text(encoding="utf-8")
            and re.search(r"одобрить", r.read_text(encoding="utf-8"), re.I)
            for r in it_reviews
        )
        if not it_ok:
            errors += errs(
                f"test-model/approved/{change}/: нет review с вердиктом «одобрить» (контракт 5)"
            )

    # --- Автотесты: только по approved + трассировка TC (контракт 6) ---
    tests_dir = repo / "tests"
    if tests_dir.is_dir():
        test_files = [p for p in tests_dir.rglob("test_*.py")]
        # Источник кейсов (с 2026-10-03, as-is структура regression/<domain>/,
        # J33): approved/<change>/ (классика Флоу 1) ИЛИ regression/<domain>/
        # (as-is база).
        reg_dir = tm / "regression"
        has_regression_cases = reg_dir.is_dir() and any(
            d.is_dir() and not d.name.startswith(".") for d in reg_dir.iterdir()
        ) and any(f.suffix == ".md" for f in reg_dir.rglob("*.md"))
        # J66: unit-тесты dev пишутся без кейсов — правило контракта 6 о
        # кейс-базе касается только приемочных тестов.
        acceptance_files = [tf for tf in test_files
                            if layout_level_of(repo, tf) not in TEST_LAYOUT_NO_TC]
        if acceptance_files and not any(approved_by_change.values()) and not has_regression_cases:
            errors += errs(
                "tests/: автотесты без approved-кейсов и без as-is базы "
                "test-model/regression/<domain>/ (контракт 6)"
            )
        # J66: раскладка по уровням; режим warn|strict из test-layout.json.
        layout_mode, layout_problem = layout_mode_of(repo)
        if layout_problem:
            errors += errs(layout_problem)
        layout_report = errs if layout_mode == "strict" else warns
        findings = layout_findings(repo, test_files)
        if findings:
            n = layout_report(*findings)
            if layout_mode == "strict":
                errors += n
        for tf in test_files:
            text = tf.read_text(encoding="utf-8", errors="replace")
            if re.search(r"\btime\.sleep\(", text):
                errors += errs(f"{tf.relative_to(repo)}: time.sleep запрещен (спека qa-pipeline)")
            if layout_level_of(repo, tf) in TEST_LAYOUT_NO_TC:
                continue  # unit-тесты dev — без TC-ID (спека, «Трассировка»)
            doc_tests = re.findall(r'def (test_\w+)', text)
            if doc_tests and not TC_REF.search(text):
                errors += errs(f"{tf.relative_to(repo)}: тесты без TC-трассировки в docstring (rule 6)")

    # --- I3: API-эндпоинты без спек-покрытия (эвристика) ---
    # В активных change-пакетах: каждый маршрут, добавленный кодом (diff-хpat в design/tasks/sdd
    # недостаточно — сверяем с дельтами спек и impact), должен иметь дельту specs/*/spec.md,
    # упоминание пути в sdd.md/дизайне и строку в impact-записи. Упрощенно-детерминированно:
    # собираем маршруты из backend-кода, затем требуем упоминание каждого пути хотя бы в
    # одном из: дельты спек активных пакетов, sdd.md, test-model/checklists (impact).
    backend_dir = repo / "backend/app"
    if backend_dir.is_dir():
        route_rx = re.compile(r'@(?:\w+)\.(get|post|patch|delete|put)\(\s*[\'"]([^\'"]*)[\'"]')
        prefixes: dict[str, str] = {}
        routes: list[tuple[str, str, Path]] = []  # (method, full_path, file)
        for py in sorted(backend_dir.glob("*.py")):
            text = py.read_text(encoding="utf-8", errors="replace")
            for m in re.finditer(r'APIRouter\(\s*prefix\s*=\s*[\'"]([^\'"]+)[\'"]', text):
                prefixes[py.stem] = m.group(1)
            for m in route_rx.finditer(text):
                method, path = m.group(1).upper(), m.group(2)
                full = prefixes.get(py.stem, "") + path
                routes.append((method, full, py))
        # источники покрытия: корневые артефакты (sdd, master-specs) — ВСЕГДА:
        # маршруты ядра существуют вне пакетов, а архивация предыдущего пакета
        # не должна осиротать покрытие (урок 2026-10-04: архивация
        # add-containerization обнулила покрытие всех немодифицированных
        # маршрутов). Дельты активных пакетов добавляются сверху.
        cover_texts: list[str] = []
        if (repo / "sdd.md").is_file():
            cover_texts.append((repo / "sdd.md").read_text(encoding="utf-8", errors="replace"))
        if specs_dir.is_dir():
            for sf in specs_dir.rglob("spec.md"):
                cover_texts.append(sf.read_text(encoding="utf-8", errors="replace"))
        for pkg in active_changes:
            for sf in pkg.rglob("spec.md"):
                cover_texts.append(sf.read_text(encoding="utf-8", errors="replace"))
            for name in ("sdd.md", "design.md", "tasks.md", "proposal.md"):
                f = pkg / name
                if f.is_file():
                    cover_texts.append(f.read_text(encoding="utf-8", errors="replace"))
        # remove-qa-checklist: чеклисты — append-only история (в т.ч. archive/),
        # corpus читает их рекурсивно, покрытие маршрутов не осиротает.
        if (tm / "checklists").is_dir():
            for cf in sorted((tm / "checklists").rglob("*.md")):
                cover_texts.append(cf.read_text(encoding="utf-8", errors="replace"))
        corpus = "\n".join(cover_texts)
        allowlist = {"/health", "/api/health", "/login", "/logout"}
        for method, full, py in routes:
            if full in allowlist or "{" in full:
                continue  # параметризованные маршруты сверяем по префиксу ниже
            if full and full not in corpus:
                errors += errs(
                    f"{py.relative_to(repo)}: маршрут {method} {full} не упомянут ни в дельтах спек, "
                    f"ни в sdd/design активного change, ни в чеклистах (I3)"
                )

    # --- bugs/: append-only структура ---
    # Имя репорта: BUG-NNN, BUG-<КОМПЛЕКС>-NNN (BUG-AF-RECHECK-001 — комплект
    # внешнего ревью) или с суффиксом-slug после NNN (исторические репорты
    # проектов: BUG-001-search-card-click.md). Грамматика ЕДИНАЯ с scope Флоу 2
    # в enforcer (MIN-3 ревью BUG-AF-RECHECK): константа BUG_ID_PATTERN ниже.
    bugs = tm / "bugs"
    if bugs.is_dir():
        BUG_NAME_RE = re.compile(BUG_ID_PATTERN)
        # Правило имен — только для репортов BUG-*.md; PLAN.md (план Флоу 2)
        # и служебные файлы каталога не репорты.
        for bf in sorted(bugs.glob("BUG-*.md")):
            if not BUG_NAME_RE.match(bf.stem):
                errors += errs(f"{bf.relative_to(repo)}: баг-репорт не BUG-NNN")

    if errors == 0:
        print("flow_check: OK — порядок артефактов соответствует флоу")
    else:
        print(f"flow_check: {errors} ошибок(и)")
    return 1 if errors else 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(__doc__)
        sys.exit(2)
    repo = Path(sys.argv[1]).resolve()
    if not repo.is_dir():
        print(f"FLOW-ERROR: репозиторий не найден: {repo}")
        sys.exit(2)
    sys.exit(check(repo))
