from pyrogram import Client, filters, raw, utils
from pyrogram.types import Message

from Backend.fork_ext.stage import handle_stage_post, is_stage_chat
from Backend.logger import LOGGER


#----- Re-evaluated per update, so a stage channel changed at runtime applies at once
async def _stage_chat(_, __, message: Message) -> bool:
    return bool(message.chat) and is_stage_chat(message.chat.id)


stage_chat = filters.create(_stage_chat)


#----- Group -1: runs before the receiver (group 0) and never stops propagation
@Client.on_message(filters.channel & stage_chat, group=-1)
async def stage_post_handler(client: Client, message: Message):
    await handle_stage_post(client, message)


#----- Own group: a raw handler takes every unparsed update and would end its group's turn
@Client.on_raw_update(group=-2)
async def stage_too_long_handler(client: Client, update, users, chats):
    if isinstance(update, raw.types.UpdateChannelTooLong) and is_stage_chat(utils.get_channel_id(update.channel_id)):
        LOGGER.warning("[Stage] Telegram sent 'too many new posts' for the stage channel instead of the posts; "
                       "the skipped ones are fetched when the next post arrives")
