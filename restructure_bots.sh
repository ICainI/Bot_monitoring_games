#!/usr/bin/env bash
# Перенос ботов по папкам: bot/steam, bot/epic_games, bot/cs2, bot/discord
# Запуск: bash restructure_bots.sh   (из корня репозитория, рядом с bots_restructure.zip)
set -e

echo "== Шаг 0. Проверка репозитория =="
if [ -n "$(git status --porcelain)" ]; then
  echo "!!! В репозитории есть незакоммиченные изменения."
  echo "    Сначала закоммить их (git add -A && git commit -m 'перед переездом') или спрячь (git stash)."
  exit 1
fi
if [ ! -f bots_restructure.zip ]; then
  echo "!!! Нет файла bots_restructure.zip в текущей папке — положи его в корень репозитория."
  exit 1
fi

echo "== Шаг 1. Создаю папки =="
mkdir -p bot/steam/data bot/epic_games/data bot/cs2/data bot/discord/data

# Перенос с сохранением истории; если файла нет — пропускаем без ошибки
move() {
  if git ls-files --error-unmatch "$1" >/dev/null 2>&1; then
    git mv "$1" "$2" && echo "  перенесён: $1 -> $2"
  else
    echo "  пропущен (нет в git): $1"
  fi
}

echo "== Шаг 2. Перенос Steam =="
move Bot/bot_steam_discounts.py bot/steam/bot_steam_discounts.py
move Bot/bot_steam_program.py   bot/steam/bot_steam_program.py
move data/steam_state.json      bot/steam/data/steam_state.json
move data/program_state.json    bot/steam/data/program_state.json

echo "== Шаг 3. Перенос Epic =="
move Bot/bot_epic_games_free.py  bot/epic_games/bot_epic_games_free.py
move Bot/data/seen_epic_free.json bot/epic_games/data/seen_epic_free.json

echo "== Шаг 4. Перенос CS2 =="
move Bot/bot_discord_cs2_raspisanie.py bot/cs2/bot_discord_cs2_raspisanie.py
move Bot/bot_results_discord.py        bot/cs2/bot_results_discord.py
move data/seen_tournaments_discord.json bot/cs2/data/seen_tournaments_discord.json
move data/seen_results_discord.json     bot/cs2/data/seen_results_discord.json

echo "== Шаг 5. Перенос Discord =="
move Bot/bot_channel_cleanup.py bot/discord/bot_channel_cleanup.py
move Bot/bot_roles.py           bot/discord/bot_roles.py
move Bot/bot_daily_content.py   bot/discord/bot_daily_content.py
move data/guild_points.json      bot/discord/data/guild_points.json
move data/daily_content_state.json bot/discord/data/daily_content_state.json
move data/word_library.json      bot/discord/data/word_library.json

echo "== Шаг 6. Распаковка обновлённых файлов =="
if command -v unzip >/dev/null 2>&1; then
  unzip -o bots_restructure.zip
else
  python -m zipfile -e bots_restructure.zip .
fi
echo "  обновлены скрипты и workflows"

echo "== Шаг 7. Проверка компиляции =="
python -m py_compile bot/steam/*.py bot/epic_games/*.py bot/cs2/*.py bot/discord/*.py
echo "  все скрипты компилируются"

if grep -rn "python Bot/" .github/workflows >/dev/null 2>&1; then
  echo "!!! Внимание: в workflows остались пути python Bot/ — напиши мне об этом."
fi
if grep -rn "git add data/" .github/workflows >/dev/null 2>&1; then
  echo "!!! Внимание: в workflows остались пути git add data/ — напиши мне об этом."
fi

echo "== Шаг 8. Коммит =="
git add -A
git diff --cached --quiet || git commit -m "Разложил боты по папкам: bot/steam, bot/cs2, bot/epic_games, bot/discord"

echo ""
echo "Готово! Осталось сделать: git push"
echo "Затем на странице Actions нажми Run workflow у каждого воркфлоу и посмотри лог."
