# Ночная копия личных баз на Storage Box

С 23.12.2026. Личные боты Артёма на VPS (`/opt/bots/*`, том `tgbot_tgbot_data`) копируются каждую ночь
в 04:15 по Берлину на Storage Box в `avtoceh-vps/personal/`. Ночная копия Автоцеха (`avtoceh-apps-backup.sh`,
03:30 по Берлину) личное не берёт, ПК Артёма этот каталог не забирает.

| Файл | На сервере |
|---|---|
| `personal_backup.py` | `/usr/local/sbin/personal_backup.py` |
| `personal-backup.conf` | `/etc/personal-backup.conf` (600; `BOX=` вписывает `install.sh`, в git адреса ящика нет: репозиторий открытый) |
| `systemd/personal-backup.{service,timer}` | ночная копия, 04:15 Europe/Berlin |
| `systemd/personal-backup-check.{service,timer}` | проверка восстановления, вс 05:15 Europe/Berlin |

Что и как: см. начало `personal_backup.py`. Коротко: SQLite онлайн-копией + `integrity_check`, каталоги tar,
zstd, gpg симметрично (AES256, файл-пароль `/opt/authentik/backup-passphrase.txt`, как у копий Автоцеха), заливка
rsync, сверка sha256 на Box. Хранение: 7 дневных + 4 недельных + 3 месячных, минимум 3, удаление только после
проверенной свежей копии. Ошибки строкой в вечернюю сводку Потсдамбота 21:00 (`admin_alerts.jsonl`), мгновенно ничего;
больше трёх ошибок за запуск — одна общая строка. На диске VPS после временных файлов остаётся не меньше `MIN_FREE_MB`
(2 ГБ), иначе база пропускается. Часы под подозрением (копия «из будущего» на Box или свежая старше 3 дней) — копии льются,
старое в эту ночь не удаляется. Временные файлы убитого запуска убирает следующий.

Добавить базу: одна строка в `/etc/personal-backup.conf` (и в этот файл в git), проверка `personal_backup.py --dry --only <имя>`.

## Установка (дирижёр)

```sh
sh install.sh                                 # сценарий, юниты, настройки; печатает --dry
systemctl start personal-backup.service       # первый ночной прогон руками (~2–4 мин)
journalctl -u personal-backup -n 40 --no-pager   # «итог …: успешно 24 из 24»
systemctl start personal-backup-check.service    # проверка восстановления kb, рекламы, finance
systemctl enable --now personal-backup.timer personal-backup-check.timer
```

## Восстановить базу

```sh
B=$(sed -n 's/^BOX=//p' /etc/personal-backup.conf)
SSH="ssh -p 23 -i /root/.ssh/id_storagebox_backup -o IdentitiesOnly=yes -o UserKnownHostsFile=/root/.ssh/known_hosts_storagebox"
$SSH $B ls -l avtoceh-vps/personal | grep potsdambot-kb       # выбрать копию
rsync -e "$SSH" $B:avtoceh-vps/personal/<файл> /var/tmp/
gpg --batch --pinentry-mode loopback --passphrase-file /opt/authentik/backup-passphrase.txt -d /var/tmp/<файл> | zstd -dc > /var/tmp/kb.db
sqlite3 -readonly /var/tmp/kb.db "pragma integrity_check; select count(*) from cards"
# каталоги: … | zstd -dc | tar -x -C /var/tmp/restore   (внутри <имя>/.SOURCE.txt — откуда взято)
```
Остановить бота, положить файл на место (старый отложить), запустить бота.

## Выключить

`systemctl disable --now personal-backup.timer personal-backup-check.timer`. Копии на Box остаются.
