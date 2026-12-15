# Тесты регрессий ППП в shared libraries после переноса таблиц в LLD

Два разных сравнения: **тот же `.o`, меняется только линкер** и **тот же C-исходник, меняется связка Clang + линкер**. Второе проверяет регрессию при переходе между ABI, а не утверждает, что достаточно заменить один `ld.lld`. Оба сравнения рассчитаны на Linux x86-64 ELF.

## После фикса PIC/PIE

На базе `kpdev/pp-extension-v21.1.8` с `7bbcb3de97c0` на x86-64 ELF прежние четыре отказа больше не являются ожидаемым результатом. Запустите те же исходники как **позитивную проверку**; старый Clang и обычный LLD для неё не нужны:

```bash
NEW_BIN="$PWD/build/bin" bash NOTES/examples/pp-dso-regressions/run.sh pic
```

Проверяются значения `7`, `7`, `53`, `42` из `.so`, отсутствие `TEXTREL`, `NOBITS` у синтетической PIC-таблицы и самостоятельный ППП PIE (`42`). Обычный LLD всё ещё не синтезирует таблицу по `pp_desc_*`: успешная линковка одного ассемблерного объекта обычным LLD не означает, что он поддерживает ППП ABI. `clang/test/CodeGen/pp-linked.c` дополнительно проверяет релокации и GNU RELRO, `lld/test/ELF/pp-table-runtime-interposition.s` — подмену уже выбранного обработчика с `-Bsymbolic` и без него. Наш `pp-dispatch-table.s` остаётся проверкой non-PIC ABI: read-only таблица и диагностика нарушений её контракта, а не отказ в `-shared`.

Этот режим проверен в Docker после ребейза на `4287d3913d43`: четыре `.so` и самостоятельный PIE успешно отработали, принудительно non-PIE контроль сохранил обычную `PROGBITS`-таблицу без флага `W`.

## Историческая точка: сразу после переноса, до фикса PIC/PIE

Ниже слово «текущая» относится к **сборке `f413c0e5b447` до ребейза**, а не к новой базе. Режимы `current` и `compare` сохраняют старые ожидания для воспроизведения истории. Для новой базы используйте `pic` выше.

## Что проверяется

| Тест | Без ППП-правок в LLD | Текущая ветка |
|---|---|---|
| [`table-metadata.s`](examples/pp-dso-regressions/table-metadata.s): **один и тот же `.o`** с `pp_specs_Probe` и `pp_desc_Probe`, без ненулевых тегов | Обычный LLD не интерпретирует записи; `.so` линкуется, C-клиент получает `7` | Обнаруживает дескриптор, пытается синтезировать таблицу и отвергает `.so`: `pp_table_Probe: position-independent output is not supported`. Контроль: из того же `.o` non-PIE линкуется, содержит `pp_table_Probe` и возвращает `7` |
| [`default-only.c`](examples/pp-dso-regressions/default-only.c): ППП-диспетчер в `.so`, только `.void` и default | Старый Clang + обычный LLD: клиент получает `7` | Новый Clang + ППП-LLD: `pp_table_EmptyEval: position-independent output is not supported` |
| [`concrete-only.c`](examples/pp-dso-regressions/concrete-only.c): конкретная специализация в `.so`, **мультиметода нет** | Клиент получает `53` | `R_X86_64_PC32 cannot refer to absolute symbol: __pp_tagval___pp_struct_Head__int` |
| [`concrete-dispatch.c`](examples/pp-dso-regressions/concrete-dispatch.c): ППП-объект и его точный обработчик внутри одной `.so`; наружу только C-функция `int probe(void)` | Клиент получает `42`, не default `10` | Сборка не доходит до запуска: `R_X86_64_PC32 cannot refer to absolute symbol: __pp_tagval___pp_struct_Shape__int` |

Первый тест изолирует новую реакцию линкера на секции: его C-клиент **не использует** таблицу, а обычный LLD её не строит. Последние три проверяют исходники, которые реально работали со старым runtime-ABI. Дополнительный контроль в `compare`: старый `concrete-dispatch.o` линкуется и **новым** LLD, клиент по-прежнему получает `42`. То есть новый линкер не ломает уже скомпилированный старый ABI в этом случае. [Объяснение ограничений DSO и межбиблиотечных регистраций](pp-linking.md#матрица-executable--shared-library).

## Запуск

Нужны Bash, системный `cc` с обычным ELF-линкером, `readelf`, обычный LLD и две сборки ППП Clang. Для `current` старый Clang и обычный LLD не нужны. `NEW_BIN` — каталог с `clang` и `ld.lld` из ветки ППП. Не подставляйте этот же `ld.lld` в `STOCK_LLD`.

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

```bash
D="$PWD/NOTES/examples/pp-dso-regressions"
export OLD_CLANG="$PWD/../build-ppp-old/bin/clang"
export NEW_BIN="$PWD/../build-ppp-pre-pic/bin"
export STOCK_LLD=/usr/bin/ld.lld-18  # либо путь к другому обычному ld.lld

bash "$D/run.sh" baseline  # 4 теста проходят, код 0
bash "$D/run.sh" current   # 4 регрессии, код 1 на текущем ABI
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
