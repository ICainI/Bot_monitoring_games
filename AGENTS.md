# AGENTS.md

Правила работы в этом репозитории.

## Начало сессии

Перед любыми изменениями подтяни актуальное состояние ветки:

```bash
git pull --rebase --autostash origin main
```

## Завершение задачи

После выполнения задачи:

```bash
git add -A
git commit -m "<осмысленное сообщение>"
git pull --rebase --autostash origin main
git push
```

Сообщение коммита должно описывать суть изменения (что и зачем сделано), а не быть заглушкой вроде `update`.

## Конфликт при pull

Если `git pull --rebase --autostash origin main` завершился конфликтом:

```bash
git pull --rebase -X theirs
```

При разрешении конфликтов приоритет у локальной (перебазируемой) версии.

## State-файлы

Файлы состояния в каталогах `data/` **не редактировать вручную** — их записывают GitHub Actions во время работы ботов:

- `bot/cs2/data/`
- `bot/discord/data/`
- `bot/epic_games/data/`
- `bot/steam/data/`

В том числе не трогать счётчики, `seen`-списки и пометки `sent`.

## Проверка Python-скриптов

Перед коммитом проверь синтаксис изменённых скриптов:

```bash
python -m py_compile bot/cs2/*.py bot/discord/*.py bot/epic_games/*.py bot/steam/*.py
```

Исправляй ошибки до коммита.
