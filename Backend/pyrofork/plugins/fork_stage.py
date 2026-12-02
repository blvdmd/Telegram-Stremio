from pyrogram import Client, filters
from pyrogram.types import Message

from Backend.fork_ext.stage import handle_stage_post, is_stage_chat


#----- Re-evaluated per update, so a stage channel changed at runtime applies at once
async def _stage_chat(_, __, message: Message) -> bool:
    return bool(message.chat) and is_stage_chat(message.chat.id)


stage_chat = filters.create(_stage_chat)


#----- Group -1: runs before the receiver (group 0) and never stops propagation
@Client.on_message(filters.channel & stage_chat, group=-1)
async def stage_post_handler(client: Client, message: Message):
    await handle_stage_post(client, message)
