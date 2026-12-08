# utils/loops.py
"""Keep discord.ext.tasks loops running after an unhandled exception.

A tasks.Loop whose body raises something other than a reconnect-type error
stops for good, silently, and nothing restarts it until the bot does. Call
keep_alive() on every loop, before or right after starting it:

    def __init__(self, bot):
        self.bot = bot
        keep_alive(self.my_loop, "my loop")
        self.my_loop.start()

The loop's error is logged with its traceback and the loop is started again
after `delay` seconds. A loop whose cog has been unloaded in the meantime
(cog_unload cancels it) is left stopped.
"""

import asyncio
import logging

log = logging.getLogger(__name__)

DEFAULT_RESTART_DELAY = 30

# Strong references to pending restart tasks so they are not garbage
# collected before they run.
_pending = set()


def _cog_still_loaded(cog):
    bot = getattr(cog, "bot", None)
    if bot is None:
        return True
    try:
        return bot.get_cog(cog.qualified_name) is cog
    except Exception:
        return True


async def _restart_later(loop, name, delay, failed_task=None):
    await asyncio.sleep(delay)
    # The failed task is still unwinding (after_loop) when the error handler
    # runs; wait for it to finish before starting a new one.
    for _ in range(60):
        if not loop.is_running():
            break
        await asyncio.sleep(1)
    else:
        log.warning("loop %s is still running %ss after failing; not restarting", name, delay)
        return
    if failed_task is not None and failed_task.done() and not failed_task.cancelled():
        # Mark the exception retrieved (it was logged above) so asyncio does
        # not print "Task exception was never retrieved" for it later.
        failed_task.exception()
    cog = getattr(loop, "_injected", None)
    if cog is not None and not _cog_still_loaded(cog):
        log.info("loop %s not restarted: its cog was unloaded", name)
        return
    try:
        loop.start()
        log.info("loop %s restarted", name)
    except RuntimeError:
        # Something else started it first.
        pass
    except Exception:
        log.exception("loop %s could not be restarted", name)


def keep_alive(loop, name=None, delay=DEFAULT_RESTART_DELAY):
    """Register an error handler on `loop` that logs and restarts it.

    `loop` must be the instance-bound loop (self.my_loop), not the class
    attribute, so the handler lands on the copy that actually runs.
    Returns the loop for chaining.
    """
    name = name or getattr(getattr(loop, "coro", None), "__qualname__", "task loop")

    async def _on_error(*args):
        # Called as (exception,) or (cog, exception).
        exc = args[-1]
        log.error("loop %s crashed; restarting in %ss", name, delay,
                  exc_info=(type(exc), exc, exc.__traceback__))
        task = asyncio.create_task(_restart_later(loop, name, delay, loop.get_task()))
        _pending.add(task)
        task.add_done_callback(_pending.discard)

    loop.error(_on_error)
    loop._keep_alive_name = name
    return loop
