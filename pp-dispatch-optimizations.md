# Как оптимизируются вызовы ППП

Речь о ветке [`pp-extension-v21.1.8-table-optimization`](https://github.com/GitCaptain/llvm-project/tree/pp-extension-v21.1.8-table-optimization). ППП-вызов сначала выбирает обработчик по тегам объектов. Оптимизации убирают часть этой работы, когда LLVM знает достаточно. Они не меняют правила выбора обработчика; ускорение не измерялось.

## Как работает вызов

В одном примере есть семейство `Family` и операция `Pick`. Такая операция называется **мультиметодом**: её реализацию выбирают по нескольким аргументам.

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

Обычный вызов проходит через **диспетчер**: он читает теги объектов, вычисляет `index = tag(a) * число тегов b + tag(b)`, читает адрес из таблицы и вызывает функцию по этому адресу. В примере три тега (`.void`, `first`, `second`) на каждую ось, поэтому у `Pick` девять ячеек, хотя точных реализаций только две. Таблицу наполняет LLD, а не диспетчер. [Устройство таблиц и линковка](pp-linking.md#как-clang-и-lld-строят-таблицу).

## Что изменяет LLVM

Полный [пример на C с ППП](examples/pp-dispatch.c) один для всех сравнений. Ниже — сокращённые выдержки из снятого IR; псевдонимы `@pick_12` и `@pick_21` расшифрованы в разделе воспроизведения. Названия режимов (`base`, `exposed` и т. д.) относятся к командам `opt` из того же раздела.

### Встраивание диспетчера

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

### Прямой вызов с проверкой и запасной веткой (guarded promotion)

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

Lookup остаётся и проверяет **адрес**, не теги и не C-типы. Если адрес совпал, обычный LLVM-inliner позже сможет встроить `@pick_12`; `pp-dispatch` сам тело обработчика здесь не встраивает. Два вызова до и после смены тега проверяют обе ветки, а не только попадание в guard.

### Подстановка записанного тега вместо повторного чтения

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

### Безусловный прямой вызов по доказанному кортежу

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

### Когда LLVM оставляет более дешёвый путь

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

## Где проходит оптимизация

Clang помечает подходящие вызовы `!pp.call.candidate` (имя возможного обработчика или пустая строка для частично конкретной комбинации) и загрузки тегов в диспетчере `!pp.dispatch.tag`. Имя кандидата — **подсказка**, не доказательство тега. Преобразования выполняет модульный проход [`pp-dispatch`](https://github.com/GitCaptain/llvm-project/blob/pp-extension-v21.1.8-table-optimization/llvm/lib/Transforms/IPO/PPDispatch.cpp) в раннем LLVM pipeline. Штатный pipeline `-O0` его не запускает; есть подключения к оптимизирующим ThinLTO/FullLTO pipelines. Ранний проход потребляет метку, даже если тело диспетчера ещё не видно. Поэтому `-flto` не гарантирует повторную попытку после объединения TU и не даёт LLVM таблицу финальной линковки.

## Зачем изменён LLD

[Как менялась линковка ППП](pp-linking.md) — старая runtime-инициализация, текущий синтез в LLD и результаты для архивов и DSO.

Для обычного lookup важно, что лежит в ячейке **в момент вызова**. Чтобы убрать lookup, нужно гарантировать, что чтение той же ячейки всегда дало бы адрес зарегистрированного обработчика. Одной регистрации в IR недостаточно, если таблица доступна на запись или linker script меняет старт/шаг адресации.

Изменения в [`lld/ELF/PPTable.cpp`](https://github.com/GitCaptain/llvm-project/blob/pp-extension-v21.1.8-table-optimization/lld/ELF/PPTable.cpp):

- Для non-PIC синтетическая `pp_table_*` не имеет `SHF_WRITE`; LLD отвергает размещение в записываемой выходной секции. `__start_pp_table_*`, если есть ссылка на этот символ, обязан указывать на начало самой таблицы. Clang в режиме `Reloc::Static` для ELF объявляет таблицу `external hidden constant` и помечает её загрузку `!pp.dispatch.table` с именем секции регистраций и числом осей.
- Проверяются размер интервала `__start_pp_specs_*`/`__stop_pp_specs_*` для вычисляемого шага, нулевой индекс `.void` и абсолютность `__pp_tagval_*` (`SHN_ABS`). Прежняя сверка числовых тегов с финальным расположением маркеров сохранена.
- Дублирующий дескриптор `pp_desc_*` диагностируется, вместо создания нескольких синтетических таблиц с одним именем. Уже существовавшая диагностика дублирующих обработчиков одной ячейки сохраняется.

Доказанный прямой вызов пока ограничен `Reloc::Static` (это не линковка с `-static`): для PIC ещё нет доказательства, что прямой вызов и ячейка после динамических релокаций разрешатся в одну цель. Если будущий ABI позволит плагинам менять выбор для уже существующей комбинации, для неё нужен lookup либо guard с fallback, а не безусловный прямой вызов. См. [как устроены PIC-таблицы и почему это не объединяет DSO](pp-linking.md#почему-поддержка-picpie-не-объединяет-dso).

Плотная матрица LLD остаётся для остальных вызовов; удаление lookup в конкретном месте не означает удаление всей таблицы из ELF.

## Пункты 1–5

Хеши указаны для актуальной ветки. Пункты, которые ещё не реализованы, отмечены отдельно.

1. **Стоимость раскрытия диспетчера — реализовано в `512603451079`.** Стандартный `getInlineCost` учитывает аргументы, атрибуты, целевую платформу и доступный профиль. Проход не раскрывает диспетчер принудительно, если оценка против. При раскрытии используется штатный `InlineFunction`; анализы обновляются или инвалидируются после изменений.
2. **Стоимость guarded promotion — реализовано в `512603451079`.** Спекулятивная ветка строится только если оценка LLVM считает обработчик пригодным для выгодного inline. Нет guard для `noinline`, дорогого, подменяемого или саморекурсивного кандидата и для size-optimized вызывающих функций (`-Os`/`-Oz`). Это эвристика, а не измеренное ускорение.
3. **Optimization remarks — реализовано в `512603451079`; `DirectDispatch` добавлен в `2b4ae6f74b08`.** `-Rpass=pp-dispatch -Rpass-missed=pp-dispatch` у Clang (у `opt` — `-pass-remarks=pp-dispatch -pass-remarks-missed=pp-dispatch`). Видны раскрытие, guarded promotion, forwarding, причины отказа и успешный доказанный прямой вызов.
4. **Forwarding через слияния CFG — не реализовано.** Если оба предшественника записали одинаковый тег, текущий проход всё равно останавливается на слиянии. MemorySSA может дать достигающие определения памяти; для слияния разных доступных значений понадобятся правила построения SSA/PHI (например, SSAUpdater). Clobber, неизвестный путь и циклы нужно обработать отдельно.
5. **Прямой вызов по доказанным тегам — реализовано в `2b4ae6f74b08` для ELF с `Reloc::Static`.** Проход берёт весь **упорядоченный** кортеж из индекса уже раскрытого диспетчера после forwarding. Ненулевой тег узнаётся символически по `__pp_tagval_*`; буквальный ноль обозначает `.void`. Ищется единственная точная регистрация `pp_impl_*`, удерживаемая `llvm.used`: маркеры всех осей должны совпасть. Затем проверяются локальное связывание, отсутствие подмены и совместимость вызова. `promoteCall()` заменяет косвенный вызов прямым, а мёртвые вычисления lookup удаляются. Кандидат из `!pp.call.candidate` в этом доказательстве не используется. Прямой вызов допустим и к `noinline`-обработчику; встраивание тела — отдельное решение LLVM.

У пункта 5 нет вывода по default или предкам, когда точной видимой регистрации нет. Неизвестный тег, непрозрачный clobber, регистрация только в другом TU, PIC/PIE или несовместимая сигнатура оставляют обычный путь. В частности, `init_spec` может оставаться непрозрачным вызовом helper в момент раннего прохода; это не мешает корректной диспетчеризации, но может помешать доказательству. Оптимизация применяется в пределах прежней разметки подходящих вызовов, а не ко всем вызовам мультиметодов подряд.

Флаги `-pp-guarded-dispatch=false`, `-pp-forward-tags=false`, `-pp-direct-dispatch=false` передаются `opt` напрямую, Clang — через `-mllvm`. Guarded promotion можно отключить отдельно от доказанного прямого вызова. Отключение forwarding отключает и текущий proof-based путь, который на него опирается.

## План: уменьшение таблиц ППП

Пункты на исследование, не реализованы: уменьшить **число ячеек диспетчеризации**, **размер одной ячейки** и отдельно **размер записи специализации**.

### 6. Обрезать хвост таблицы — не реализовано

Оставлять ячейки от `0` до максимального индекса, который способен прочитать любой оставшийся вызов через эту таблицу. Например, если для `Pick` с девятью ячейками доказано, что lookup никогда не доходит до индекса `8`, можно оставить восемь ячеек. Номера тегов и исходные размеры осей, по которым диспетчер вычисляет индекс, при такой обрезке не меняются.

- **Без изменения диспетчера граница — по читаемым ячейкам.** Если последний специальный обработчик стоит в `7`, а `(second, second)` может обратиться к ячейке `8` с default, просто удалить её нельзя.
- **Вариант: вынести default из массива.** Хранить адрес default один раз и отдельно — длину сохранённой части. Для допустимого индекса за её концом диспетчер вызывает default, не читая ячейку. Тогда можно обрезать не только недостижимый хвост, но и достижимый хвост, целиком заполненный default. Например, если последние точные регистрации заканчиваются на индексе `5` из `0…8`, три конечные ячейки можно убрать, даже когда в них попадают вызовы. Точные ячейки внутри сохранённого диапазона остаются на прежних местах. LLD должен проверять, что все удаляемые достижимые ячейки действительно ведут в тот же default, сохраняя правила связывания и диагностику отсутствующих обработчиков. Сравнить экономию места со стоимостью проверки границы.
- **Сначала — закрытый диспетчер с доказуемыми потребителями.** LLD видит регистрации, но не выводит из них множество фактических тегов на вызовах. Нужен анализ потребителей и значений тегов, например в LLVM/LTO, и способ передать доказанную границу в LLD. Места, уже превращённые в прямой вызов, lookup не выполняют.
- **Для `.so` определить границу анализа.** Даже если ячейка не нужна вызовам внутри библиотеки, внешний код может вызвать экспортируемый диспетчер или обёртку и передать другую допустимую пару тегов. Без доказательства об их значениях нельзя обрезать по наблюдаемым вызовам. Вынос default возможен и в этом случае, если корректен для всех допустимых тегов в домене библиотеки. Текущий ABI не объединяет регистрации независимо слинкованных DSO; будущий открытый ABI и `dlopen` нужно анализировать отдельно.

### 7. Хранить цель компактнее, чем 64-битный указатель — не реализовано

В non-PIE дампе старшие байты адресов нулевые, потому что конкретный ELF размещён по низким виртуальным адресам. Это не padding и не гарантия ABI: LLD выбирает виртуальные адреса при финальной раскладке секций, linker script может их изменить, а для PIE/DSO загрузчик добавляет базу загрузки и может разрешить подменяемый символ в другом образе. Сначала снять по результатам линковки диапазон полных адресов и диапазон расстояний от базы таблицы до локальных обработчиков.

- **Первый кандидат — знаковое 32-битное смещение от базы таблицы.** Вместо восьми байт хранить четыре, а в диспетчере вычислять `target = base + sign_extend(delta)`. Для локальной цели в том же PIC-образе база и цель сдвигаются одинаково, поэтому расстояние между ними не меняется. LLD должен проверять диапазон по финальной раскладке; при выходе за диапазон нужен широкий формат, а не усечение.
- **Отдельно разобрать подменяемые и IFUNC-цели.** Расстояние до адреса, который выберет загрузчик, не обязано быть известно или помещаться в 32 бита. Начать с локально связанных обычных функций; для остальных сохранить широкий формат, пока не определена корректная схема. Формат должны согласовать Clang, LLVM и LLD: он меняет размер ячейки и способ получения адреса обработчика.
- **Критерии проверки:** выбор тех же обработчиков с оптимизацией и без неё, в том числе default, внешний вызов из другого ELF-образа и выход смещения за диапазон. Мерить отдельно размер секции в файле, занимаемую память, число динамических релокаций и стоимость lookup. Для PIC-таблицы `NOBITS` уменьшение ячейки само по себе не экономит байты содержимого секции в файле.

### 8. Уменьшить 16-байтную запись специализации `pp_specs_*` — не реализовано

Это не ячейка `pp_table_*` и не объект пользователя. На x86-64 это два поля по 8 байт: `{ указатель на имя, указатель на create_spec }`. Тег не хранится третьим полем: он выводится из порядкового номера записи.

- **Проверить, что нужно после линковки.** LLD читает имя при обработке записей и для диагностики; `get_spec_ptr(Family, i)` в runtime читает `create_spec`. Если у имён нет послелинковочных потребителей, исследовать раздельные представления: полные входные записи для LLD, а в готовом ELF — счётчик специализаций и, где нужна фабрика по индексу, массив фабрик. Одно поле можно будет убрать из runtime-представления, не теряя диагностику при сборке.
- **Если нужны оба поля, проверить более узкий формат.** Имя можно представить индексом или смещением в пуле строк, локальную фабрику — относительным смещением, как в пункте 7. Два 32-битных поля дали бы 8 байт вместо 16, если доказаны диапазоны и корректное разрешение адресов в PIC/DSO. Для фабрики, которая может подменяться, не предполагать локальное связывание.
- **При смене формата сохранить нумерацию и обновить всех потребителей.** Сейчас число специализаций, индекс фабрики и соответствие `маркер → тег` опираются на фиксированный размер записи. Нельзя просто удалить поле или сузить его, не согласовав входные записи Clang, обработку в LLD и обращения из сгенерированного кода. Проверить `get_spec_size`, `get_spec_ptr`, тег `.void`, объединение нескольких `.o` и PIC/DSO; отдельно посчитать размер записей, строк, массива фабрик и релокаций.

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

### Запуск программы и замечания компилятора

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

## Тесты

| Уровень | Тесты | Покрытие |
|---|---|---|
| LLVM | [`direct-dispatch.ll`](https://github.com/GitCaptain/llvm-project/blob/pp-extension-v21.1.8-table-optimization/llvm/test/Transforms/PPDispatch/direct-dispatch.ll) | Прямой вызов без guard, неверная подсказка, порядок осей, перезапись тегов, `.void`, неизвестное значение, clobber, отсутствие подходящей регистрации и флаги. |
| Clang | [`pp-direct-dispatch.c`](https://github.com/GitCaptain/llvm-project/blob/pp-extension-v21.1.8-table-optimization/clang/test/CodeGen/pp-direct-dispatch.c), [`Inputs/pp-direct-dispatch-handler.c`](https://github.com/GitCaptain/llvm-project/blob/pp-extension-v21.1.8-table-optimization/clang/test/CodeGen/Inputs/pp-direct-dispatch-handler.c) | Эмиссия IR и выполнение с LLD; `noinline`, `sret`, другой TU, каст с неверной подсказкой, `init_spec`, clobber, выключенный проход и отсутствие доказанного пути в PIC IR. |
| LLD | [`pp-dispatch-table.s`](https://github.com/GitCaptain/llvm-project/blob/pp-extension-v21.1.8-table-optimization/lld/test/ELF/pp-dispatch-table.s) | Read-only флаг, ошибки при переопределении старта, неверном размере секции, смещённом `.void`, дубле дескриптора, writable секции и не-абсолютном теге. |
| Предыдущие оптимизации | [`llvm/test/Transforms/PPDispatch/`](https://github.com/GitCaptain/llvm-project/tree/pp-extension-v21.1.8-table-optimization/llvm/test/Transforms/PPDispatch/), [`pp-guarded-dispatch.c`](https://github.com/GitCaptain/llvm-project/blob/pp-extension-v21.1.8-table-optimization/clang/test/CodeGen/pp-guarded-dispatch.c), [`pp-forward-tags.c`](https://github.com/GitCaptain/llvm-project/blob/pp-extension-v21.1.8-table-optimization/clang/test/CodeGen/pp-forward-tags.c) | Guard и fallback, профиль, `AnalysisManager`, стоимость и remarks, forwarding и интеграция в pipelines. |

IR проверяется попарно: при включённом пункте 5 — прямой вызов, при
выключенном — загрузка цели из таблицы и косвенный вызов. В обоих запусках
forwarding включён, guard выключен. Runtime-тест проверяет одни и те же
результаты с direct dispatch, без него и со всеми тремя ППП-оптимизациями
выключенными. Флаги проходят через LLVM и не отменяют контракт LLD:
таблица остаётся read-only и в baseline.

Первоначальный узкий набор для пункта 5 дал **12/12 PASS**. Проверялись форма IR, fallback и выполнение примеров, не ускорение.

### Прогон на базе с PIC/PIE

База `kpdev/pp-extension-v21.1.8` на `4287d3913d43`. Инициализация тегов сохранилась после `lifetime.start`, теперь с новым helper для агрегатов; проверки start/span/тегов объединены с upstream-валидацией дескрипторов. Дублирующий дескриптор уже диагностирует базовый LLD. Пять прежних XFAIL заменены обычными запусками исправленных базой тестов.

В Docker после инкрементальной пересборки: **32 PASS без XFAIL** в `check_all.py`, ещё **8 PASS** в целевых тестах Sema и LLD. IR verifier и запуск C-примера прошли в четырёх режимах: всё выключено, только guard, только forwarding и forwarding с доказанным прямым вызовом. Результаты PIC/PIE — в [разделе воспроизведения DSO](pp-linking.md#проверка-picpie).

```bash
export BUILD_DIR="$PWD/build"
B="$BUILD_DIR/bin"
export PATH="$B:$PATH"
python3 clang/test/CodeGen/check_all.py
"$B/llvm-lit" -sv clang/test/Sema/pp-ext-pointer-compat.c \
  lld/test/ELF/pp-table-{invalid-desc,invalid-impl,invalid-specs,marker-end,ifunc,symbol-interposition,runtime-interposition}.s
```

## Коммиты текущей ветки

| Изменение | Коммит |
|---|---|
| Встраивание диспетчера и прямой вызов с guard | [`44bb368db9f8`](https://github.com/GitCaptain/llvm-project/commit/44bb368db9f8) |
| Подстановка записанных тегов | [`9268fc71db13`](https://github.com/GitCaptain/llvm-project/commit/9268fc71db13) |
| Ограничение объёма правок оптимизациями; debug-исправления вынесены | [`32160e5a50c7`](https://github.com/GitCaptain/llvm-project/commit/32160e5a50c7) |
| Перенос преобразований в LLVM `pp-dispatch` | [`2c491291ea65`](https://github.com/GitCaptain/llvm-project/commit/2c491291ea65) |
| Общие имена метаданных Clang и LLVM | [`2a02cf9cd346`](https://github.com/GitCaptain/llvm-project/commit/2a02cf9cd346) |
| Переход на управляемые анализы LLVM | [`3841580eeab8`](https://github.com/GitCaptain/llvm-project/commit/3841580eeab8) |
| Оценка стоимости и optimization remarks | [`512603451079`](https://github.com/GitCaptain/llvm-project/commit/512603451079) |
| Доказанный прямой вызов и контракт read-only таблицы non-PIC | [`2b4ae6f74b08`](https://github.com/GitCaptain/llvm-project/commit/2b4ae6f74b08) |
| Контрольные тесты с выключенными оптимизациями | [`f2b080bd3ff8`](https://github.com/GitCaptain/llvm-project/commit/f2b080bd3ff8) |
| Сборка и CI | [`d8072e9b7726`](https://github.com/GitCaptain/llvm-project/commit/d8072e9b7726) |
| Комментарий о границе доказанного вызова, обновлённый при появлении PIC | [`f783110252a5`](https://github.com/GitCaptain/llvm-project/commit/f783110252a5) |
