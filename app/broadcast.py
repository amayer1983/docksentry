"""One unattended message, to every channel that is switched on (#63).

Three times a notification was written against Telegram's `send_message`
and quietly reached Telegram alone: the release link the bot channel
never got (#57), the "restarted on vX" line that no Discord, e-mail or
ntfy user ever saw, and the auto-update batch notices @NotRetarded
photographed side by side (#61) — Discord had the per-container results
and neither the "starting" nor the "complete" line around them. Each was
fixed where it was found, which is precisely why there was a third.

So there is one seam, and this is it. It lived on the Telegram bot, and
the Discord bot reached across into that instance to borrow it
(`bot.announce`) — which made the seam look like Telegram's, when what it
actually does is hand one text to every channel. It lives here now, both
front ends hold the same instance, and neither depends on the other.

Third step of the core extraction agreed on 2026-08-20. The seam holds
*senders*, not logic: `telegram` is whatever can put a message in the
Telegram chat, `notifier` is the multi-channel dispatcher. main.py builds
it once and hands it to both front ends.
"""


class Broadcast:
    """Every switched-on channel, behind one call."""

    def __init__(self, telegram=None, notifier=None, log=print):
        #: The Telegram bot, when one is running. Held as a sender — the
        #: only thing asked of it is `send_message`, and whether it is
        #: switched on.
        self.telegram = telegram
        #: The multi-channel dispatcher (Discord, webhook, e-mail, ntfy).
        self.notifier = notifier
        self.log = log

    def announce(self, text, reply_markup=None, detail="", others=None,
                 telegram=True):
        """Send `text` to every channel that is switched on.

        `reply_markup` is Telegram's alone; the other channels get the
        text. A button is not something an e-mail can carry, and leaving
        it out is better than inventing a second-class version of it.

        `detail` is Telegram's alone too, and for a sharper reason. The
        other channels are notifier plugins, so a batch has already told
        them the outcome of every container one by one — with the image
        name and the release link, in whatever rich form that channel
        has. Telegram is not a plugin and never gets those, which is why
        the summary grew a full result list (#56, @LeeNX: "how did it go"
        was spread over several messages). Sending that list everywhere
        made every non-Telegram channel say the same thing twice — two
        `Update OK` cards and then a summary repeating both (#63,
        @NotRetarded). Each channel keeps its own richest form, and
        nothing is said twice.

        The fan-out is guarded, the Telegram send is not — exactly as it
        was on the bot. Worth revisiting (a throwing Telegram currently
        takes the other channels down with it, which is the bug class
        this seam exists to prevent), but that is a change, and this step
        only moves the seam.

        Returns what the Telegram send answered (None without Telegram):
        the scheduled batch edits the message it opened with (UX1).

        `others` is the text for every channel but Telegram when it
        differs (as `tell` has it), False for none of them; `telegram`
        False leaves Telegram out. A scheduled pass over several hosts
        is one status message in Telegram, and the other channels keep
        their lines per host (UX6).
        """
        tg = self.telegram
        sent = None
        if telegram and tg is not None and getattr(tg, "enabled", False):
            sent = tg.send_message(text + detail, reply_markup=reply_markup,
                                   auto=True)
        notifier = self.notifier
        try:
            if (others is not False and notifier is not None
                    and notifier.has_channels()):
                notifier.send_message(text if others is None else others)
        except Exception as e:
            self.log(f"Could not fan out an announcement: {e}")
        return sent

    def update_result(self, name, image, success, detail="", source_url=""):
        """One container finished updating.

        Deliberately NOT sent to Telegram, and that is the point of it
        being here: the plugins render a feed, one card per container as
        it lands, while Telegram gets the whole batch in a single message
        with every line in its `detail` (`telegram_bot.py`, the summary
        after a run). Nine containers are nine cards through here and
        one message on the Telegram side.

        Until now the engine held `notifier` and nothing else, so that
        difference was not a decision anybody made — it was whichever
        object happened to be reachable. Changing the cadence is now an
        edit in one place rather than an argument about which door to
        knock on.
        """
        notifier = self.notifier
        try:
            if notifier is not None and notifier.has_channels():
                notifier.send_update_result(name, image, success, detail,
                                            source_url=source_url)
        except Exception as e:
            self.log(f"Could not report an update result: {e}")

    def update_line(self, text):
        """`update_result`'s other half: the line Telegram gets for one
        container, as it runs and when it is done.

        Telegram's alone, for the reason `update_result` is not
        Telegram's: the plugins get the container's card, and "Updating
        `web`…" and "✅ `web`: updated" sent to them as well is the
        double report of #63. Sent as an answer, not an announcement —
        somebody asked for this update, and quiet hours do not swallow
        the result of it. The engine's queue drain reports through here
        (Q13), so a queued update is said in the chat as a tap's is.

        Returns what the Telegram send answered (None without Telegram):
        the drain opens its status message through here and edits it
        afterwards (UX1).
        """
        tg = self.telegram
        if tg is not None and getattr(tg, "enabled", False):
            return tg.send_message(text)
        return None

    def tell(self, text, skip=(), others=None):
        """Every channel, and not silenced by quiet hours.

        `skip` names channels this one message must not reach. It exists
        for a single case: a self-update somebody asked for privately
        announces its own restart, and posting that in the Discord
        channel publishes exactly what the private reply was hiding
        (#63, @NotRetarded). Every other channel is the operator's own
        and keeps it.

        `announce` marks its Telegram message as unattended, which is
        what quiet hours suppress — right for a notification nobody
        asked for. Wrong for the report on something a person just
        started: a self-update at 23:00 must still say how it went, and
        it always has. So this is the same fan-out with the Telegram
        message sent as an answer rather than an announcement.

        The difference is one flag, and it is deliberately not a
        parameter on `announce`: which of the two a message is, is a
        property of the message, and a caller that has to pass a boolean
        gets it wrong eventually.

        `others`, when given, is what the channels other than Telegram
        get instead of `text`. For one case so far: a host the scheduled
        check could not reach is one short sentence in Telegram, which
        points at `/hosts check` for the reason (UX5). E-mail, ntfy or a
        webhook have no `/hosts check`, so they keep the reason in the
        message itself, or they would be back to a reason sitting in a
        log nobody opens (#2).
        """
        tg = self.telegram
        if tg is not None and getattr(tg, "enabled", False):
            tg.send_message(text)
        notifier = self.notifier
        try:
            if notifier is not None and notifier.has_channels():
                notifier.send_message(text if others is None else others,
                                      skip=skip, urgent=True)
        except Exception as e:
            self.log(f"Could not fan out a report: {e}")
