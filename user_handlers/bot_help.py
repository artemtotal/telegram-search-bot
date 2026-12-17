# coding: utf-8
from telegram.ext import CommandHandler
from utils import auto_delete


def _off_lines():
    from user_handlers import econsul_monitor, equeue_monitor
    out = ""
    if equeue_monitor.ENABLED:
        out += "/dps_document — перевірка черги ДП Документ\n"
    if econsul_monitor.ENABLED:
        out += "/embassy — вільні терміни посольства України в Берліні\n"
    return out


@auto_delete
def get_help(update, context):
    help_text = (
        "🤖 *Команди бота:*\n\n"
        "/start — головне меню\n"
        "/anonymous — анонімне запитання в чат\n"
        "/housing — моніторинг житла (пошук квартир)\n"
        "/masters — контакти майстрів і послуг Потсдама\n"
        + _off_lines() +
        "/chat_id — дізнатися ID поточного чату\n\n"
        "Для адміністраторів груп:\n"
        "/stop — зупинити бота в групі\n"
        "/delete — видалити збережені повідомлення (після /stop)\n"
    )
    sent_message = context.bot.send_message(update.effective_chat.id, text=help_text, disable_notification=True,
                                    parse_mode='markdown')
    return sent_message


handler = CommandHandler('help', get_help)


