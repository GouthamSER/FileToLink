import sys, glob, importlib, logging, logging.config, pytz, asyncio, os, signal

# uvloop = much faster event loop (big win for high-throughput streaming).
# MUST be installed before pyrogram Client is created (it grabs the loop).
try:
    import uvloop
    asyncio.set_event_loop_policy(uvloop.EventLoopPolicy())
except ImportError:
    pass
# uvloop policy does NOT auto-create a loop -> create + set it explicitly,
# before anything (pyrogram Client, get_event_loop below) asks for one.
asyncio.set_event_loop(asyncio.new_event_loop())
from pathlib import Path
from datetime import date, datetime
from plugins.selfping import self_ping_task # selfping from plugin

# ================= LOGGING =================
logging.config.fileConfig('logging.conf')
logging.getLogger().setLevel(logging.INFO)
logging.getLogger("pyrogram").setLevel(logging.ERROR)
logging.getLogger("imdbpy").setLevel(logging.ERROR)
logging.getLogger("aiohttp").setLevel(logging.ERROR)
logging.getLogger("aiohttp.web").setLevel(logging.ERROR)

# ================= IMPORTS =================
from pyrogram import idle
from aiohttp import web

from database.users_chats_db import db
from info import *
from utils import temp
from Script import script
from plugins import web_server

from lib.bot import File2Link, work_loads
from lib.bot.clients import initialize_clients, stop_clients
from lib.util.custom_dl import cancel_all_producers
from lib.util.set_commands import set_bot_commands

# ================= CONFIG =================
ppath = "plugins/*.py"
files = glob.glob(ppath)

try:
    RESTART_INTERVAL = max(1, int(os.environ.get("RESTART_HOURS", "3"))) * 60 * 60
except ValueError:
    RESTART_INTERVAL = 3 * 60 * 60  # default 3 hours (env: RESTART_HOURS)
IDLE_POLL = 15  # sec; restart waits until no stream is active
_RESTART_REQUESTED = False  # set by auto_restart -> relaunch process after clean shutdown

loop = asyncio.get_event_loop()

# ================= BANNER =================
def print_banner():
    banner = """
████ █ ████ File 2 Link ™ ████ █ ████ 
    """
    print(banner)

# ================= AUTO RESTART =================
async def auto_restart():
    await asyncio.sleep(RESTART_INTERVAL)

    # Never kill live downloads: wait until every stream is finished.
    while sum(work_loads.values()) > 0:
        logging.info("Auto restart delayed: %s active stream(s)", sum(work_loads.values()))
        await asyncio.sleep(IDLE_POLL)

    try:
        tz = pytz.timezone("Asia/Kolkata")
        now = datetime.now(tz).strftime("%d-%m-%Y | %I:%M:%S %p")
        hours = RESTART_INTERVAL // 3600

        await File2Link.send_message(
            chat_id=LOG_CHANNEL,
            text=(
                "♻️ <b>Auto Restart Triggered</b>\n\n"
                f"⏰ Time: <code>{now}</code>\n"
                f"🕕 Interval: <code>{hours} Hours</code>"
            )
        )
    except Exception as e:
        logging.error(f"Restart message failed: {e}")
    logging.info(f"Restarting bot after {RESTART_INTERVAL // 3600} hours")

    # Graceful path: SIGTERM runs the normal shutdown (stop_clients, cancel
    # streams, close aiohttp). The process then RE-LAUNCHES ITSELF at the very
    # end (see __main__). Before, we only exited with code 0 and trusted the
    # platform to restart us: Railway's default policy ("On Failure") does NOT
    # restart a clean exit -> bot stayed DOWN for 20-30 min after every
    # auto restart. Self re-exec works on every platform.
    global _RESTART_REQUESTED
    _RESTART_REQUESTED = True
    os.kill(os.getpid(), signal.SIGTERM)

# ================= MAIN =================
async def start():
    print("\n")
    print_banner()
    print("\nInitializing Your Bot...\n")

    # FIX: Started the client properly inside the async function
    await File2Link.start()

    bot_info = await File2Link.get_me()
    await initialize_clients()

    # Load Plugins
    for name in sorted(files):
        plugin_name = Path(name).stem
        if plugin_name.startswith("__"):
            continue
        import_path = f"plugins.{plugin_name}"
        importlib.import_module(import_path)
        print(f"File2Link Imported => {plugin_name}")

    total_handlers = sum(len(h) for h in File2Link.dispatcher.groups.values())
    logging.info(f"Loaded {total_handlers} handler(s) across {len(File2Link.dispatcher.groups)} group(s)")

    # Save bot details
    me = await File2Link.get_me()
    temp.BOT = File2Link
    temp.ME = me.id
    temp.U_NAME = me.username
    temp.B_NAME = me.first_name

    # Auto-register command menu on every startup
    await set_bot_commands(File2Link)

    # Restart Message
    tz = pytz.timezone("Asia/Kolkata")
    today = date.today()
    now = datetime.now(tz).strftime("%I:%M:%S %p")

    await File2Link.send_message(
        chat_id=LOG_CHANNEL,
        text=script.RESTART_TXT.format(today, now)
    )

    app_runner = web.AppRunner(await web_server())
    await app_runner.setup()
    await web.TCPSite(app_runner, "0.0.0.0", PORT).start()

    # ================= AUTO RESTART CHECK =================
    if AUTO_RESTART:
        hours = RESTART_INTERVAL // 3600
        msg = f"Auto Restart: ON | Interval: {hours} Hours"
        print(f"🔄 {msg}")
        logging.info(msg)
        asyncio.create_task(auto_restart())
    else:
        msg = "Auto Restart: OFF"
        print(f"⏸️ {msg}")
        logging.info(msg)
    # ======================================================

    # selfping
    asyncio.create_task(self_ping_task())

    await idle()

    # ================= GRACEFUL SHUTDOWN =================
    # idle() returns once SIGINT/SIGTERM is received. Platforms like
    # Heroku (R12), Koyeb, and Render only give ~30s (some less) between
    # SIGTERM and a hard SIGKILL. Without explicit cleanup, open MTProto
    # sockets (multi-client), in-flight stream tasks, and the aiohttp
    # server can keep the process alive past that window -> force-killed
    # instead of exiting clean. Bound the whole thing so we never eat the
    # full grace period ourselves.
    logging.info("Shutdown signal received, cleaning up...")
    try:
        await asyncio.wait_for(_shutdown(app_runner), timeout=20)
    except asyncio.TimeoutError:
        logging.warning("Graceful shutdown exceeded 20s, exiting anyway.")
    logging.info("Shutdown complete. Bye 👋")


async def _shutdown(app_runner: web.AppRunner):
    # Stop accepting/serving first so no new stream requests start mid-cleanup.
    try:
        await app_runner.cleanup()
    except Exception:
        logging.error("Error during aiohttp cleanup", exc_info=True)

    try:
        await cancel_all_producers()
    except Exception:
        logging.error("Error cancelling stream producers", exc_info=True)

    try:
        await stop_clients()
    except Exception:
        logging.error("Error stopping Pyrogram clients", exc_info=True)

# ================= RUN =================
if __name__ == "__main__":
    try:
        loop.run_until_complete(start())
    except KeyboardInterrupt:
        logging.info("Service Stopped Bye 👋")
    finally:
        # Let any cancelled tasks unwind before the loop itself closes,
        # otherwise their cleanup can be cut off mid-way (same class of
        # issue as the shutdown handling above).
        try:
            pending = asyncio.all_tasks(loop=loop)
            for t in pending:
                t.cancel()
            if pending:
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
        except Exception:
            pass
        loop.close()

        # Auto-restart: shutdown is fully done, now start a fresh process
        # in place (same PID, same env). Real platform SIGTERM never sets
        # the flag, so deploys/stops still exit normally.
        if _RESTART_REQUESTED:
            logging.info("Relaunching bot process...")
            try:
                logging.shutdown()
                sys.stdout.flush()
                sys.stderr.flush()
                os.execv(sys.executable, [sys.executable] + sys.argv)
            except OSError:
                # exec failed -> non-zero exit so any restart policy revives us
                os._exit(1)
