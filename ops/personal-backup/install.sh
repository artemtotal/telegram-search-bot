#!/bin/sh
# Установка ночной копии личных баз на VPS. Запуск НА VPS из каталога с этими файлами: sh install.sh
# Ставит сценарий и юниты, настройки кладёт только если их ещё нет (адрес ящика берёт из avtoceh-apps-backup.sh,
# на экран не печатает). Таймеры НЕ включает: сначала ручной запуск и проверка (см. README.md).
set -eu
here=$(cd "$(dirname "$0")" && pwd)
install -m 755 "$here/personal_backup.py" /usr/local/sbin/personal_backup.py
if [ ! -e /etc/personal-backup.conf ]; then
  box=$(sed -n 's/^box=//p' /usr/local/sbin/avtoceh-apps-backup.sh | head -1)
  case "$box" in *@*) ;; *) echo "не нашёл box= в /usr/local/sbin/avtoceh-apps-backup.sh" >&2; exit 1;; esac
  sed "s#^BOX=CHANGE_ME.*#BOX=$box#" "$here/personal-backup.conf" > /etc/personal-backup.conf.new
  chmod 600 /etc/personal-backup.conf.new
  mv /etc/personal-backup.conf.new /etc/personal-backup.conf
  echo "настройки: /etc/personal-backup.conf (адрес ящика вписан)"
else
  echo "/etc/personal-backup.conf уже есть, не трогаю; новые строки из репозитория: diff $here/personal-backup.conf /etc/personal-backup.conf"
fi
install -m 644 "$here"/systemd/personal-backup.service "$here"/systemd/personal-backup.timer \
  "$here"/systemd/personal-backup-check.service "$here"/systemd/personal-backup-check.timer /etc/systemd/system/
systemctl daemon-reload
python3 /usr/local/sbin/personal_backup.py --dry
echo "Таймеры не включены. Дальше: systemctl start personal-backup.service, проверить журнал, потом"
echo "  systemctl enable --now personal-backup.timer personal-backup-check.timer"
