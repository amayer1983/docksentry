"""Ask first, act on the press: the rules every confirmation button follows.

`/stop`, a dropped backup file and Discord's `/updateall` do nothing on the
first go. They park what was asked under a token, hand back a button that
carries the token (never the payload — a 30 kB bundle does not fit in a
Telegram callback), and only the press acts. Telegram and Discord each grew
their own copy of that: a table, a token, a deadline, a check that the
person pressing is the person who asked. The copies drifted — Telegram's
stop had no deadline and no owner for a while, its restore neither — so the
rules live here now and the channels only say the words.

The tables stay plain dicts, token → record, owned by the channel (Telegram
keeps one for stops and one for restores, Discord one for all three). What
this module adds is what a record means:

- `offer` parks a record with its asker and the time, under a fresh token;
- `expired` — older than the deadline (15 minutes unless the caller says);
- `owned_by` — fail closed: no asker on either side, or a different one,
  is not the owner;
- `gate` answers "may this press go on?" without changing anything;
- `claim` is the gate plus the deadline plus `dict.pop`, which makes the
  token single-use — atomic under the GIL, no lock of its own, and nothing
  to do with the one update mutex the engine owns.

No channel words in here, and no clock: the caller passes `now` (both
channels a monotonic one).
"""
import secrets

#: How long a question stays answerable. The same 15 minutes Discord gives
#: an interaction token, which is what editing the question afterwards
#: needs. Whether Discord still takes a press on an older button I have not
#: measured; this deadline is what refuses it either way. A stale "are you
#: sure?" that still works an hour later is its own hazard.
TTL = 15 * 60

#: The press may go on — the record is the caller's now, and gone from the table.
CLAIMED = "claimed"
#: Somebody else asked. The record stays, so the owner can still press.
NOT_YOURS = "not_yours"
#: No such token (never issued, already used, cancelled, superseded, past
#: its deadline, or issued for a different action).
GONE = "gone"


def expired(rec, now, ttl=TTL):
    """Older than `ttl` seconds at `now`. A record without a time counts
    as made at 0, so it is long gone."""
    return now - (rec or {}).get("created", 0) > ttl


def sweep(table, now, ttl=TTL):
    """Drop every record past its deadline."""
    for token in [k for k, v in table.items() if expired(v, now, ttl)]:
        table.pop(token, None)


def owned_by(rec, who):
    """Whether `who` asked the question `rec` holds. Fail closed: a press
    we cannot attribute, or a record that names nobody, is precisely the
    one that must not be allowed to stop a database. Both have to be
    there and equal."""
    owner = rec.get("user")
    return bool(who) and bool(owner) and who == owner


def offer(table, record, user, now, *, single=False, nbytes=8, ttl=TTL):
    """Park `record` (plus its asker and `now`) under a new token and
    return the token.

    `single` — the newest question replaces every earlier one in `table`
    (Telegram: one stop and one restore at a time). Otherwise earlier
    questions stay and the ones past their deadline are dropped first
    (Discord)."""
    if single:
        table.clear()
    else:
        sweep(table, now, ttl)
    token = secrets.token_hex(nbytes)
    table[token] = dict(record, user=user, created=now)
    return token


def gate(table, token, who, *, action=None):
    """`(verdict, record)` for a press, changing nothing: `GONE` for an
    unknown token or one issued for another action, `NOT_YOURS` when
    `who` did not ask, else `CLAIMED` — meaning only that the press may
    go on; the record is still in the table."""
    rec = table.get(token)
    if rec is None or (action is not None and rec.get("action") != action):
        return GONE, None
    if not owned_by(rec, who):
        return NOT_YOURS, rec
    return CLAIMED, rec


def claim(table, token, who, now, *, action=None, ttl=TTL):
    """`(verdict, record)` for a press, in this order: the gate (a refused
    press leaves the record for its owner), then the deadline (an expired
    record is dropped), then `dict.pop`. From `CLAIMED` on the button is
    spent whatever happens — a press that fails is not an invitation to
    press again."""
    verdict, rec = gate(table, token, who, action=action)
    if verdict != CLAIMED:
        return verdict, rec
    if expired(rec, now, ttl):
        table.pop(token, None)
        return GONE, None
    rec = table.pop(token, None)
    if rec is None:
        return GONE, None
    return CLAIMED, rec
