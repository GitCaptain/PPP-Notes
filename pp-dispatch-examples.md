# Оптимизации ППП на примерах: C → LLVM IR

В этой ветке меняется диспетчеризация вызовов ППП. Полный пример — [`examples/pp-dispatch.c`](examples/pp-dispatch.c). Это C с расширением ППП, не стандартный C. Все современные фрагменты ниже сняты на x86-64 ELF с одного исходника. Для сравнения меняются флаги **одного** прохода `pp-dispatch`, а не `-O0` против `-O2`. Исторический переход на LLD вынесен отдельно.

Хеши в примерах относятся к серии до ребейза; [соответствующие коммиты и результаты проверки новой серии](pp-dispatch-optimizations.md#после-ребейза) приведены в технической заметке. Команды для IR явно отключают PIC/PIE, чтобы показать доказанный прямой вызов.

## Как воспроизвести

Из корня `llvm-project`. Нужны `clang`, `opt` и `ld.lld` из ветки `pp-extension-v21.1.8-table-optimization`; если они ещё не собраны, `./ppc-build.sh build`. Переопредели `B` на абсолютный путь к `bin/`, если сборка лежит не в `build/`.

```bash
B=${B:-"$PWD/build/bin"}
src=$PWD/NOTES/examples/pp-dispatch.c
out=$(mktemp -d)

"$B/clang" -O1 -fno-pic -fno-pie -fno-discard-value-names \
    -Xclang -disable-llvm-passes -S -emit-llvm "$src" -o "$out/raw.ll"

pp() {
    local name=$1 guard=$2 tags=$3 direct=$4
    shift 4
    "$B/opt" -passes=pp-dispatch -verify-each \
        -pp-guarded-dispatch="$guard" -pp-forward-tags="$tags" \
        -pp-direct-dispatch="$direct" -pass-remarks=pp-dispatch \
        -pass-remarks-missed=pp-dispatch "$@" \
        -S "$out/raw.ll" -o "$out/$name.ll" 2>"$out/$name.remarks"
}

#      имя        guard  tags   direct
pp base      false false false
pp exposed   false true  false
pp guard     true  false false
pp forwarded true  true  false
pp direct    false true  true
pp budget    false true  false -inline-threshold=0

ir() {
    awk -v sym="@$2(" '$0 ~ /^define / && index($0, sym) {show=1} show; /^}/ {show=0}' \
        "$out/$1.ll"
}
printf 'IR и remarks лежат в %s\n' "$out"
```

`-O1` включает разметку Clang; `-disable-llvm-passes` не даёт ему запустить pipeline. Затем `opt` выполняет ровно `pp-dispatch`. `base.ll` отличается от `raw.ll` тем, что проход потребляет `!pp.call.candidate`, даже если преобразования выключены. `ir <режим> <имя>` показывает функцию целиком. В выдержках ниже опущены нерелевантные инструкции, часть атрибутов и метаданных; SSA-имена и два длинных символа обработчиков сокращены:

| В выдержках | Имя в полном IR |
|---|---|
| `@pick_12` | `@__pp_mm_2_Pick__pp_struct_Family__first__pp_struct_Family__second__pp_spec` |
| `@pick_21` | `@__pp_mm_2_Pick__pp_struct_Family__second__pp_struct_Family__first__pp_spec` |

Общий C-контекст для всех примеров:

```c
typedef struct Payload { int value; } Payload;
typedef struct Family { int common; } case {
  first: Payload;
  second: Payload;
} Family;

int Pick<Family *a, Family *b>() { return -1; }
int Pick<Family.first *a, Family.second *b>() { return 12; }
__attribute__((noinline))
int Pick<Family.second *a, Family.first *b>() { return 21; }
```

`Family` — семейство с общей головой и разными хвостами. В голове каждого объекта хранится текущий тег. У `Pick` первый тег задаёт строку, второй — столбец: `(first, second)` и `(second, first)` — разные ячейки, а остальные в этом примере ведут к default `-1`. `%count` в выдержках — число специализаций `Family`, вычисленное по разности `__stop_pp_specs_Family - __start_pp_specs_Family` и размеру записи. Номера ненулевых тегов назначает LLD.

## Встраивание диспетчера

**Коммит:** `4985863a538c` — первый inline диспетчера при guarded promotion; `266bb487dd95` — перенос в LLVM `pp-dispatch`; `945f50563086` — ограничение стоимостью inline.

```c
int via_pointers(Family.first *a, Family.second *b) {
  return Pick<a, b>();
}
```

**До**, `ir base via_pointers`: вызов отдельной обёртки.

```llvm
%result = call i32 @__pp_mm_2_Pick(ptr %a, ptr %b)
ret i32 %result
```

**После**, `ir exposed via_pointers`: внутри вызывающей функции появился lookup, прежде живший в `@__pp_mm_2_Pick`.

```llvm
%tag.a.ptr = getelementptr inbounds %struct.Family, ptr %a, i32 0, i32 1
%tag.a = load i32, ptr %tag.a.ptr
%tag.b.ptr = getelementptr inbounds %struct.Family, ptr %b, i32 0, i32 1
%tag.b = load i32, ptr %tag.b.ptr
; … расширение тегов до i64 и вычисление строки …
%index = add i64 %row, %wide.b
%slot = getelementptr inbounds ptr, ptr @__start_pp_table_Pick, i64 %index
%target = load ptr, ptr %slot
%result = call i32 %target(ptr %a, ptr %b)
ret i32 %result
```

Исчез один вызов диспетчера; вызов обработчика всё ещё косвенный. Оба тега всё ещё читаются: статические типы указателей не доказывают, что лежит в объектах. Сам общий диспетчер не переписывается. В этой паре `pp-forward-tags` включает раскрытие, но подставлять нечего: в `via_pointers` нет доступной записи поля тега. Guard и доказанный direct выключены в обеих версиях.

## Прямой вызов с проверкой и запасной веткой (guarded promotion)

**Коммит:** `4985863a538c`; текущая политика, кому добавлять guard, — `945f50563086`.

C тот же: `via_pointers()` выше. Из типов `Family.first *` и `Family.second *` Clang получает кандидата `@pick_12`, но это лишь подсказка. Объявленный тип указателя не меняется вместе с тегом объекта. Например, в `main` проверяется такой сценарий:

```c
Family.first a;
Family.second b;
int before = via_pointers(&a, &b);  // 12
init_spec(Family.second, &a);
int after  = via_pointers(&a, &b);  // -1: теперь (second, second)
```

**До**, `ir exposed via_pointers`: без guard.

```llvm
%target = load ptr, ptr %slot
%result = call i32 %target(ptr %a, ptr %b)
ret i32 %result
```

**После**, `ir forwarded via_pointers`: отличается только `pp-guarded-dispatch`.

```llvm
%target = load ptr, ptr %slot
%matches = icmp eq ptr %target, @pick_12
br i1 %matches, label %hit, label %miss

hit:
  %known = call i32 @pick_12(ptr %a, ptr %b)
  br label %done

miss:
  %dynamic = call i32 %target(ptr %a, ptr %b)
  br label %done

done:
  %result = phi i32 [ %known, %hit ], [ %dynamic, %miss ]
  ret i32 %result
```

Lookup остаётся и проверяет **адрес**, не теги и не C-типы. Если адрес совпал, обычный LLVM-inliner позже сможет встроить `@pick_12`; `pp-dispatch` сам тело обработчика здесь не встраивает. Два запуска вызова до и после смены тега проверяют обе ветки, а не только попадание в guard.

## Подстановка записанного тега вместо повторного чтения

**Коммит:** `1f58eea354e9`; `1691bf5b91e3` — использование alias analysis, настроенного в LLVM pipeline.

Минимальная схема подстановки: тег локального `a` только что записан, а тег входного `b` неизвестен.

```c
int forward_one(Family.second *b) {
    Family.first a;
    return Pick<&a, b>();
}
```

Clang записывает тег после `llvm.lifetime.start`, если такой маркер есть. Ниже — проверяемый вариант из `pp-dispatch.c`: запись и чтение находятся в разных блоках, между ними есть запись в другой объект.

```c
static volatile int observed;
int forward_chain(Family.second *b, int take) {
  Family.first a;
  if (!take)
    return 0;
  observed = take;
  return Pick<&a, b>();
}
```

**До**, `ir guard forward_chain`: скрытый тег в `a` записан в `entry`, но в блоке вызова его читают из памяти. Для краткости адрес поля тега `a` в обеих точках обозначен одним `%tag.a.ptr`.

```llvm
entry:
  ; … alloca и lifetime.start …
  store i32 ptrtoint (ptr @__pp_tagval___pp_struct_Family__first to i32), ptr %tag.a.ptr
  ; … ветвление …
if.end:
  store volatile i32 %take, ptr @observed
  %tag.a = load i32, ptr %tag.a.ptr
  %wide.a = zext i32 %tag.a to i64
  %tag.b = load i32, ptr %tag.b.ptr
  %row = mul i64 %wide.a, %count
```

**После**, `ir forwarded forward_chain`: отличается только `pp-forward-tags`. Guard включён в обоих запусках, поэтому обёртка раскрыта в обоих. Direct выключен.

```llvm
if.end:
  store volatile i32 %take, ptr @observed
  %wide.a = zext i32 ptrtoint (ptr @__pp_tagval___pp_struct_Family__first to i32) to i64
  %tag.b = load i32, ptr %tag.b.ptr
  %row = mul i64 %wide.a, %count
```

`if.end` имеет единственного предшественника `entry`. Проход может дойти до записи: `@observed` не перекрывает поле тега в стековом `%a`. Первая загрузка пропала, вторая осталась: значение `b` здесь не известно. Индекс, lookup и guard остались тоже. Если на пути есть потенциальная запись в тег, несколько предшественников или исчерпан бюджет поиска, подстановки нет. Это store-to-load forwarding, не устранение повторных `load` друг через друга.

## Безусловный прямой вызов по доказанному кортежу

**Коммит:** `3c52f6e9d126`.

```c
int proven(void) {
  Family.second a;
  Family.first b;
  return Pick<&a, &b>();
}
```

**До**, `ir exposed proven`: оба `load` тегов уже заменены значениями записей, но адрес обработчика ещё берётся из таблицы.

```llvm
%wide.a = zext i32 ptrtoint (ptr @__pp_tagval___pp_struct_Family__second to i32) to i64
%wide.b = zext i32 ptrtoint (ptr @__pp_tagval___pp_struct_Family__first to i32) to i64
%row = mul i64 %wide.a, %count
%index = add i64 %row, %wide.b
%slot = getelementptr inbounds ptr, ptr @__start_pp_table_Pick, i64 %index
%target = load ptr, ptr %slot
%result = call i32 %target(ptr %a, ptr %b)
```

**После**, `ir direct proven`: отличается только `pp-direct-dispatch`. Цепочки вычисления индекса и чтения ячейки нет; инициализация объектов и `lifetime.*` остаются.

```llvm
%result = call i32 @pick_21(ptr %a, ptr %b)
```

Проход узнаёт символические теги из индекса и сопоставляет упорядоченный кортеж `(second, first)` с точной регистрацией `pp_impl_Pick`. Контракт с LLD гарантирует, что неизменяемая ячейка указывала бы на тот же `@pick_21`. Числовые теги и адрес обработчика вычислять на этапе компиляции не нужно. Guard не нужен; `noinline` на `@pick_21` не запрещает **прямой вызов**, только встраивание его тела. При показе результата одного прохода в IR могут ещё быть отдельные неиспользуемые вычисления адресов из раскрытого диспетчера — смотри полный вывод `ir direct proven`.

Контрпример из того же файла:

```c
__attribute__((noinline)) void retag(Family *p) {
    init_spec(Family.first, p);
}
int clobbered(void) {
    Family.second a;
    Family.first b;
    retag(&a);
    return Pick<&a, &b>();  // -1, а не 21 по устаревшему тегу
}
```

В `ir direct clobbered` остаются чтение тега `a`, lookup и косвенный вызов. `main` проверяет результат.

## Когда LLVM оставляет более дешёвый путь

**Коммит:** `945f50563086`. Это политика для встраивания диспетчера и guarded promotion, а не ещё один способ выбрать обработчик. Раньше проход пытался встроить допустимый диспетчер без оценки размера и мог поставить guard даже перед `noinline`-обработчиком. Теперь стоимость кандидата повторно проверяется после раскрытия диспетчера, когда видны аргументы и атрибуты нового вызова.

Для `via_pointers()` меняем только порог inlining. **До**, `ir exposed via_pointers`, обычный порог позволяет раскрыть диспетчер. **После**, `ir budget via_pointers`, с `-inline-threshold=0` в IR остаётся:

```llvm
%result = call i32 @__pp_mm_2_Pick(ptr %a, ptr %b)
ret i32 %result
```

`grep 'inline cost' "$out/budget.remarks"` показывает `inline cost 10 exceeds threshold 0` на этой сборке. Числа — результат оценки LLVM, не измерение ускорения.

Отдельно guard не добавляется при запросе минимального размера:

```c
__attribute__((minsize))
int prefer_size(Family.first *a, Family.second *b) {
  return Pick<a, b>();
}
```

`ir forwarded via_pointers` содержит guard; `ir forwarded prefer_size` с тем же телом и теми же флагами оставляет вызов диспетчера. `grep 'size-optimized' "$out/forwarded.remarks"` показывает причину отказа именно для guard: `unprofiled guard in a size-optimized caller`. Раскрытие обёртки оценивается отдельно.

## Историческая база: таблицу строит LLD, а не конструкторы

**Коммиты:** `bf1942825170` — построение таблицы в LLD; `17c7d95d53ca` — Clang берёт теги и обработчики из LLD; `45b3d0c2a568` — удаление оставшихся конструкторов и счётчиков. Это смена ABI, не флаг `pp-dispatch`.

C для ориентира: локальное объявление `Family.second a;` и вызов `Pick<&a, &b>()` из `proven()`. **До** — реконструкция по родительскому ревижену `17c7d95d53ca` и старым IR-проверкам в `clang/test/CodeGen/pp-base.c`, не вывод свежего компилятора. Имена старых глобалов сокращены:

```llvm
; Инициализация локального объекта: тег читается из глобала.
%tag = load i32, ptr @runtime_tag_second
store i32 %tag, ptr %tag.a.ptr

; В диспетчере: глобал хранит указатель на массив,
; выделенный и заполненный при старте программы.
%base = load ptr, ptr @runtime_table_ptr
%slot = getelementptr inbounds ptr, ptr %base, i64 %index
%target = load ptr, ptr %slot
```

**После** — `ir raw proven` и `ir raw __pp_mm_2_Pick`:

```llvm
; Тег — значение абсолютного символа LLD, не чтение по адресу.
store i32 ptrtoint (ptr @__pp_tagval___pp_struct_Family__second to i32), ptr %tag.a.ptr

; Слот вычисляется сразу относительно начала таблицы в ELF.
%slot = getelementptr inbounds ptr, ptr @__start_pp_table_Pick, i64 %index
%target = load ptr, ptr %slot
```

Перенесли работу со старта процесса на линковку. Ушли глобальные счётчики тегов, загрузка прежнего указателя на массив и его runtime-инициализация. Запись тега конкретного локального объекта и чтение обработчика из готовой таблицы сами по себе не ушли. Для проверки исторического перехода: `git show 17c7d95d53ca -- clang/lib/CodeGen/CodeGenModule.cpp` и `git show 45b3d0c2a568 -- clang/lib/CodeGen/CodeGenModule.cpp`.

## Запуск примера, не только IR

Быстрый запуск из корня `llvm-project` с замечаниями Clang:

```bash
B="$PWD/build/bin"
"$B/clang" -O2 -fno-pic -fno-pie -no-pie --ld-path="$B/ld.lld" \
  -Rpass=pp-dispatch -Rpass-missed=pp-dispatch \
  NOTES/examples/pp-dispatch.c -o /tmp/pp-dispatch-demo
/tmp/pp-dispatch-demo
```

Эти флаги включают только вывод решений (`DispatcherInlined`, `GuardedPromotion`, `TagForwarded`, `DirectDispatch` или причину отказа), а не сами преобразования. Для попарных запусков продолжи после блока «Как воспроизвести» в том же Bash: `main` проверяет одинаковые результаты, включая guard miss и изменение тега между записью и чтением.

```bash
run() {
    local name=$1 guard=$2 tags=$3 direct=$4
    "$B/clang" -O1 -fno-pic -fno-pie -no-pie --ld-path="$B/ld.lld" \
        -mllvm -pp-guarded-dispatch="$guard" -mllvm -pp-forward-tags="$tags" \
        -mllvm -pp-direct-dispatch="$direct" "$src" -o "$out/$name"
    "$out/$name"
}
run baseline false false false
run guarded  true  false false
run forward  false true  false
run exact    false true  true
```

Остальные изменения ветки — перенос преобразований в `opt`/LTO (`266bb487dd95`), общие имена метаданных (`2511af8910eb`) и управление анализами (`1691bf5b91e3`) — не отдельные оптимизации с самостоятельным «до/после». Forwarding через слияния CFG в этой версии не реализован.
