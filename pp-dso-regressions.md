# Как проверить ППП в shared libraries и PIE

Один раздел воспроизведения для двух стендов на Linux x86-64 ELF. [Объяснение ABI и результаты матрицы DSO](pp-linking.md) вынесены отдельно.

- [`run.sh`](examples/pp-dso-regressions/run.sh) изолирует ошибки PIC: на одном `.o` меняет только LLD, а на трёх C-исходниках сравнивает связки Clang + LLD. На новой базе проверяет успешные `.so` и PIE.
- [`pp-shared-abi.sh`](examples/pp-shared-abi.sh) воспроизводит более широкую историческую матрицу executable × `.so`, включая перенос объекта между ABI и неверный обработчик. Это не тест актуальной поддержки PIC.

## После фикса PIC/PIE

На базе `kpdev/pp-extension-v21.1.8` с `7bbcb3de97c0` на x86-64 ELF прежние четыре отказа больше не являются ожидаемым результатом. Запустите те же исходники как **позитивную проверку**; старый Clang и обычный LLD для неё не нужны:

```bash
NEW_BIN="$PWD/build/bin" bash NOTES/examples/pp-dso-regressions/run.sh pic
```

Проверяются значения `7`, `7`, `53`, `42` из `.so`, отсутствие `TEXTREL`, `NOBITS` у синтетической PIC-таблицы и самостоятельный ППП PIE (`42`). Обычный LLD всё ещё не синтезирует таблицу по `pp_desc_*`: успешная линковка одного ассемблерного объекта обычным LLD не означает, что он поддерживает ППП ABI. `clang/test/CodeGen/pp-linked.c` дополнительно проверяет релокации и GNU RELRO, `lld/test/ELF/pp-table-runtime-interposition.s` — подмену уже выбранного обработчика с `-Bsymbolic` и без него. Наш `pp-dispatch-table.s` остаётся проверкой non-PIC ABI: read-only таблица и диагностика нарушений её контракта, а не отказ в `-shared`.

Этот режим проверен в Docker после ребейза на `4287d3913d43`: четыре `.so` и самостоятельный PIE успешно отработали, принудительно non-PIE контроль сохранил обычную `PROGBITS`-таблицу без флага `W`.

## Историческая точка: сразу после переноса, до фикса PIC/PIE

Режимы `current` и `compare` сохраняют исторические ожидания; для этих команд `NEW_BIN` должен указывать на **сборку `f413c0e5b447` до фикса PIC**. Для новой базы используйте `pic` выше.

### Минимальные случаи

| Тест | Без ППП-правок в LLD | ППП-ABI LLD до фикса PIC (`f413c0e5b447`) |
|---|---|---|
| [`table-metadata.s`](examples/pp-dso-regressions/table-metadata.s): **один и тот же `.o`** с `pp_specs_Probe` и `pp_desc_Probe`, без ненулевых тегов | Обычный LLD не интерпретирует записи; `.so` линкуется, C-клиент получает `7` | Обнаруживает дескриптор, пытается синтезировать таблицу и отвергает `.so`: `pp_table_Probe: position-independent output is not supported`. Контроль: из того же `.o` non-PIE линкуется, содержит `pp_table_Probe` и возвращает `7` |
| [`default-only.c`](examples/pp-dso-regressions/default-only.c): ППП-диспетчер в `.so`, только `.void` и default | Старый Clang + обычный LLD: клиент получает `7` | Новый Clang + ППП-LLD: `pp_table_EmptyEval: position-independent output is not supported` |
| [`concrete-only.c`](examples/pp-dso-regressions/concrete-only.c): конкретная специализация в `.so`, **мультиметода нет** | Клиент получает `53` | `R_X86_64_PC32 cannot refer to absolute symbol: __pp_tagval___pp_struct_Head__int` |
| [`concrete-dispatch.c`](examples/pp-dso-regressions/concrete-dispatch.c): ППП-объект и его точный обработчик внутри одной `.so`; наружу только C-функция `int probe(void)` | Клиент получает `42`, не default `10` | Сборка не доходит до запуска: `R_X86_64_PC32 cannot refer to absolute symbol: __pp_tagval___pp_struct_Shape__int` |

Первый тест изолирует новую реакцию линкера на секции: его C-клиент **не использует** таблицу, а обычный LLD её не строит. Последние три проверяют исходники, которые реально работали со старым runtime-ABI. Дополнительный контроль в `compare`: старый `concrete-dispatch.o` линкуется и **новым** LLD, клиент по-прежнему получает `42`. То есть новый линкер не ломает уже скомпилированный старый ABI в этом случае. [Объяснение ограничений DSO и межбиблиотечных регистраций](pp-linking.md#матрица-executable--shared-library).

### Общие сборки для исторических стендов

Нужны Bash, системный `cc` с обычным ELF-линкером, `readelf` и сборки ППП Clang: `ffc3adadb652` с runtime-конструкторами и `f413c0e5b447` с LLD до фикса PIC. Для сравнения `baseline`/`compare` в `run.sh` нужен ещё обычный LLD без ППП-правок (`STOCK_LLD`); в `current` достаточно сборки `f413c0e5b447`. В `pp-shared-abi.sh` LLD из pre-PIC сборки используется с обоими Clang.

Из корня `llvm-project` (если сборки уже есть, пропустите этот блок):

```bash
git worktree add --detach ../llvm-ppp-pre-pic f413c0e5b447
../llvm-ppp-pre-pic/ppc-build.sh ../build-ppp-pre-pic
# Состояние до перехода Clang с runtime-таблиц на таблицы линкера.
git worktree add --detach ../llvm-ppp-old ffc3adadb652
cmake -G Ninja -S ../llvm-ppp-old/llvm -B ../build-ppp-old \
  -DCMAKE_BUILD_TYPE=Release -DLLVM_ENABLE_PROJECTS=clang \
  -DLLVM_TARGETS_TO_BUILD=X86
cmake --build ../build-ppp-old --target clang --parallel 2
```

### Запуск минимальных тестов до фикса PIC

```bash
D="$PWD/NOTES/examples/pp-dso-regressions"
export OLD_CLANG="$PWD/../build-ppp-old/bin/clang"
export NEW_BIN="$PWD/../build-ppp-pre-pic/bin"
export STOCK_LLD=/usr/bin/ld.lld-18  # либо путь к другому обычному ld.lld

bash "$D/run.sh" baseline  # 4 теста проходят, код 0
bash "$D/run.sh" current   # 4 ожидаемых отказа на сборке до фикса PIC, код 1
bash "$D/run.sh" compare   # воспроизводит оба результата, код 0
```

`current` проверяет ожидаемое поведение (линковка и правильный результат клиента); известные отказы дают `1`. `compare` возвращает `0` только при совпадении с описанным сравнением: точные диагностики четырёх отказов и успешные контрольные запуски. Неожиданная диагностика или неверный результат клиента — ошибка теста. Все промежуточные файлы создаются во временном каталоге.

### Только проверка LLD, без ППП Clang

```bash
D="$PWD/NOTES/examples/pp-dso-regressions"
STOCK_LLD=/usr/bin/ld.lld-18
PPC_LLD="$PWD/../build-ppp-pre-pic/bin/ld.lld"
T=$(mktemp -d)
cc -c "$D/table-metadata.s" -o "$T/metadata.o"
"$STOCK_LLD" -shared -z defs "$T/metadata.o" -o "$T/libprobe.so"
cc "$D/client.c" -L"$T" -lprobe '-Wl,-rpath,$ORIGIN' -o "$T/client"
"$T/client"  # 7
"$PPC_LLD" -shared -z defs "$T/metadata.o" -o "$T/libprobe-new.so"
# ld.lld: error: pp_table_Probe: position-independent output is not supported
rm -r -- "$T"
```

## Историческая матрица совместимости executable и DSO

Те же две исторические сборки, что выше. Скрипт проверяет обычный C API, независимые и одноимённые семейства, передачу объекта, `--export-dynamic` и два отказа PIC. Ожидаемые результаты и границы проверки см. в [матрице ABI](pp-linking.md#матрица-executable--shared-library).

```bash
B="$PWD/../build-ppp-pre-pic/bin" bash NOTES/examples/pp-shared-abi.sh \
  "$PWD/../build-ppp-old/bin/clang"
```

В опубликованном опыте старый frontend был собран из `ffc3adadb652` с переиспользованием общих LLVM-библиотек. Дополнительные исторические проверки прямого и транзитивного `DT_NEEDED`, общего счётчика, обоих направлений регистрации и контроля `record.o` против `librecord.so` не входят в этот скрипт. Их исходники и логи сохранены в `/home/alexander/work/PROJECT_BUILD/llvm-project/pp-dso-experiment-20261203/` (`run.py`, `extra.py`, `sections.py`, `old/bin/clang` и логи).
