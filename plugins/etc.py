import psutil
import sys
import os
import signal
import shutil
import time
import asyncio
from pyrogram import Client, filters
from pyrogram.types import Message, InlineKeyboardMarkup, InlineKeyboardButton
from pyrogram.enums import ParseMode
from info import ADMINS, is_admin
from database.users_chats_db import db

# Assuming you have a start time variable somewhere in your bot
# If not, add this at the top of your main bot file or here
from lib import StartTime

def get_readable_time(seconds: int) -> str:
    """Convert seconds to readable time format"""
    periods = [('d', 86400), ('h', 3600), ('m', 60), ('s', 1)]
    result = []
    for period_name, period_seconds in periods:
        if seconds >= period_seconds:
            period_value, seconds = divmod(seconds, period_seconds)
            result.append(f'{int(period_value)}{period_name}')
    return ' '.join(result) if result else '0s'

def humanbytes(size):
    """Convert bytes to human readable format"""
    if not size:
        return "0 B"
    power = 1024
    n = 0
    units = ['B', 'KB', 'MB', 'GB', 'TB']
    while size > power and n < len(units) - 1:
        size /= power
        n += 1
    return f"{size:.2f} {units[n]}"


def _read_int(path):
    try:
        with open(path) as f:
            v = f.read().strip()
        return None if v == "max" else int(v)
    except Exception:
        return None


def get_mem_info():
    """Dyno-aware memory. psutil.virtual_memory()/swap_memory() report the
    HOST (Heroku shows ~tens of GB), never the dyno quota -> misleading and
    swap never looks used. Read the container cgroup (v2, then v1) instead."""
    limit = _read_int("/sys/fs/cgroup/memory.max") or _read_int("/sys/fs/cgroup/memory/memory.limit_in_bytes")
    used = _read_int("/sys/fs/cgroup/memory.current") or _read_int("/sys/fs/cgroup/memory/memory.usage_in_bytes")
    swap = _read_int("/sys/fs/cgroup/memory.swap.current")
    if swap is None:
        swap = _read_int("/sys/fs/cgroup/memory/memory.memsw.usage_in_bytes")
        if swap is not None and used is not None:
            swap = max(0, swap - used)
    # sane limit only (v1 reports ~2^63 when unlimited)
    host = psutil.virtual_memory()
    if not limit or limit > host.total:
        limit = host.total
    if used is None:
        used = host.used
    rss = psutil.Process().memory_info().rss
    return {"limit": limit, "used": used, "rss": rss, "swap": swap}


def mem_lines():
    m = get_mem_info()
    pct = m["used"] * 100 / m["limit"] if m["limit"] else 0
    swap = humanbytes(m["swap"]) if m["swap"] is not None else "N/A"
    return (
        f"🧠 <b>RAM (dyno):</b> <code>{humanbytes(m['used'])} / {humanbytes(m['limit'])}</code> (<code>{pct:.1f}%</code>)\n"
        f"🤖 <b>Bot RSS:</b> <code>{humanbytes(m['rss'])}</code>\n"
        f"💱 <b>Swap used:</b> <code>{swap}</code>\n\n"
    )

@Client.on_message(filters.command("stats") & filters.private)
async def stats(client: Client, message: Message):
    # Allow only admins
    if not is_admin(message.from_user.id, message.from_user.username):
        return await message.reply_text("❌ You are not authorized to use this command.")
    
    try:
        # Send "Processing..." message
        status_msg = await message.reply_text("📊 Fetching statistics...")
        
        # Get system uptime
        sys_uptime = await asyncio.to_thread(psutil.boot_time)
        sys_uptime_str = get_readable_time(int(time.time() - sys_uptime))
        
        # Get bot uptime
        bot_uptime_str = get_readable_time(int(time.time() - StartTime))
        
        # Get network I/O counters
        net_io_counters = await asyncio.to_thread(psutil.net_io_counters)
        
        # Get CPU information
        cpu_percent = await asyncio.to_thread(psutil.cpu_percent, interval=0.5)
        cpu_cores = await asyncio.to_thread(psutil.cpu_count, logical=False)
        cpu_freq = await asyncio.to_thread(psutil.cpu_freq)
        cpu_freq_ghz = f"{cpu_freq.current / 1000:.2f} GHz" if cpu_freq else "N/A"
        
        # Get RAM information
        ram_info = await asyncio.to_thread(psutil.virtual_memory)
        ram_total = humanbytes(ram_info.total)
        ram_used = humanbytes(ram_info.used)
        ram_free = humanbytes(ram_info.available)
        ram_percent = ram_info.percent
        
        # Get disk usage
        disk_usage = await asyncio.to_thread(psutil.disk_usage, os.path.abspath(os.sep))
        total_disk = humanbytes(disk_usage.total)
        used_disk = humanbytes(disk_usage.used)
        free_disk = humanbytes(disk_usage.free)
        disk_percent = disk_usage.percent
        
        # Get total users from database
        total_users = await db.total_users_count()
        
        # Format the stats message
        stats_text = (
            "<blockquote>📊 <b>Bot System Statistics</b>\n\n"
            f"👥 <b>Total Users:</b> <code>{total_users}</code>\n\n"
            f"⏰ <b>System Uptime:</b> <code>{sys_uptime_str}</code>\n"
            f"🤖 <b>Bot Uptime:</b> <code>{bot_uptime_str}</code>\n\n"
            f"⚙️ <b>CPU Usage:</b> <code>{cpu_percent}%</code>\n"
            f"🔢 <b>CPU Cores:</b> <code>{cpu_cores if cpu_cores else 'N/A'}</code>\n"
            f"⚡ <b>CPU Frequency:</b> <code>{cpu_freq_ghz}</code>\n\n"
            + mem_lines() +
                        f"💾 <b>Disk Usage:</b> <code>{used_disk} / {total_disk}</code> (<code>{disk_percent}%</code>)\n"
            f"📁 <b>Disk Free:</b> <code>{free_disk}</code>\n\n"
            f"📤 <b>Upload:</b> <code>{humanbytes(net_io_counters.bytes_sent)}</code>\n"
            f"📥 <b>Download:</b> <code>{humanbytes(net_io_counters.bytes_recv)}</code>\n\n"
            "🚀 <b>Status:</b> Bot running smoothly!</blockquote>"
        )
        
        # Update the message with stats
        await status_msg.edit_text(
            stats_text,
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🔄 Refresh", callback_data="refresh_stats")],
                [InlineKeyboardButton("❌ Close", callback_data="close_stats")]
            ])
        )
        
    except Exception as e:
        await message.reply_text(f"❌ <b>Error:</b> <code>{str(e)}</code>")

# Callback query handler for refresh and close buttons
@Client.on_callback_query(filters.regex("^(refresh_stats|close_stats)$"))
async def stats_callback(client: Client, callback_query):
    if not is_admin(callback_query.from_user.id, callback_query.from_user.username):
        return await callback_query.answer("❌ You are not authorized!", show_alert=True)
    
    if callback_query.data == "close_stats":
        await callback_query.message.delete()
        return
    
    if callback_query.data == "refresh_stats":
        await callback_query.answer("🔄 Refreshing stats...")
        
        try:
            # Get all stats again (same as above)
            sys_uptime = await asyncio.to_thread(psutil.boot_time)
            sys_uptime_str = get_readable_time(int(time.time() - sys_uptime))
            bot_uptime_str = get_readable_time(int(time.time() - StartTime))
            net_io_counters = await asyncio.to_thread(psutil.net_io_counters)
            cpu_percent = await asyncio.to_thread(psutil.cpu_percent, interval=0.5)
            cpu_cores = await asyncio.to_thread(psutil.cpu_count, logical=False)
            cpu_freq = await asyncio.to_thread(psutil.cpu_freq)
            cpu_freq_ghz = f"{cpu_freq.current / 1000:.2f} GHz" if cpu_freq else "N/A"
            ram_info = await asyncio.to_thread(psutil.virtual_memory)
            ram_total = humanbytes(ram_info.total)
            ram_used = humanbytes(ram_info.used)
            ram_free = humanbytes(ram_info.available)
            ram_percent = ram_info.percent
            disk_usage = await asyncio.to_thread(psutil.disk_usage, os.path.abspath(os.sep))
            total_disk = humanbytes(disk_usage.total)
            used_disk = humanbytes(disk_usage.used)
            free_disk = humanbytes(disk_usage.free)
            disk_percent = disk_usage.percent
            total_users = await db.total_users_count()
            
            stats_text = (
                "<blockquote>📊 <b>Bot System Statistics</b>\n\n"
                f"👥 <b>Total Users:</b> <code>{total_users}</code>\n\n"
                f"⏰ <b>System Uptime:</b> <code>{sys_uptime_str}</code>\n"
                f"🤖 <b>Bot Uptime:</b> <code>{bot_uptime_str}</code>\n\n"
                f"⚙️ <b>CPU Usage:</b> <code>{cpu_percent}%</code>\n"
                f"🔢 <b>CPU Cores:</b> <code>{cpu_cores if cpu_cores else 'N/A'}</code>\n"
                f"⚡ <b>CPU Frequency:</b> <code>{cpu_freq_ghz}</code>\n\n"
                + mem_lines() +
                                f"💾 <b>Disk Usage:</b> <code>{used_disk} / {total_disk}</code> (<code>{disk_percent}%</code>)\n"
                f"📁 <b>Disk Free:</b> <code>{free_disk}</code>\n\n"
                f"📤 <b>Upload:</b> <code>{humanbytes(net_io_counters.bytes_sent)}</code>\n"
                f"📥 <b>Download:</b> <code>{humanbytes(net_io_counters.bytes_recv)}</code>\n\n"
                "🚀 <b>Status:</b> Bot running smoothly!</blockquote>"
            )
            
            await callback_query.message.edit_text(
                stats_text,
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("🔄 Refresh", callback_data="refresh_stats")],
                    [InlineKeyboardButton("❌ Close", callback_data="close_stats")]
                ])
            )
            
        except Exception as e:
            await callback_query.answer(f"❌ Error: {str(e)}", show_alert=True)

# HOW-TO GUIDE
@Client.on_message(filters.private & filters.command("how"))
async def send_how_to(client, message):
    await message.reply_text(
        "<b>🛸 How to use:</b>\n\n"
        "➊ Send me any file 📂\n"
        "➋ Get your Stream + Download links instantly 🔗\n"
        "➌ Stream in-browser or download, share freely 🚀\n\n"
        "🗑 Want to take a link down? Tap <b>Revoke Link</b> on the message "
        "I sent you for that file — confirm once, and it's gone for good.",
        disable_web_page_preview=True,
    )

# RESTART BOT COMMAND
@Client.on_message(filters.command("restart") & filters.private)
async def restart_bot(client, message):
    if not is_admin(message.from_user.id, message.from_user.username):
        return await message.reply_text("❌ You are not authorized.")

    await message.reply_text("♻️ <b>Bot is restarting...</b>")
    # os.execv() replaces the process image directly — it completely
    # skips bot.py's SIGTERM shutdown handling (stop_clients, cancel
    # in-flight streams, close the aiohttp server), same bug as the old
    # 12h auto-restart had. Sending ourselves SIGTERM routes through that
    # exact same graceful path instead, then the platform respawns the
    # process on clean exit — same as any other restart.
    os.kill(os.getpid(), signal.SIGTERM)
