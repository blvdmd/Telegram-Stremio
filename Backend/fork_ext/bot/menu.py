from pyrogram.types import BotCommand

from Backend.helper import pyro


def add_command(name: str, description: str) -> None:
    """Put a command into upstream's menu right after `start`; plugins load before `setup_bot_commands` runs (BOT-05)."""
    commands = pyro.commands
    if any(c.command == name for c in commands):
        return
    at = next((i + 1 for i, c in enumerate(commands) if c.command == "start"), 0)
    commands.insert(at, BotCommand(name, description))
