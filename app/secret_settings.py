"""Which settings are a secret — one list for every place that shows them.

Three places hand settings to someone: the backup export (a file that
leaves the machine), the audit log (a page in the Web UI), and the forms
that show the saved values back. Each used to decide on its own what
was a secret, and the three answers did not match. This is the one
answer they all go by now.

Two kinds:

  * `SECRET_KEYS` — the value is a credential, all of it: a password, a
    token, a webhook address (the address *is* the key).
  * `SECRET_URL_KEYS` — an address that carries a credential only
    sometimes: `https://user:pass@ntfy.example/topic`, or a `?token=`
    in the query. Such a value is a secret when it carries one, and a
    plain address when it does not. These are the fields a form shows
    with the credential masked.

An address carrying a credential is a secret under any other name too
(a registry mirror, say): the audit log has always hidden it whatever
the field is called, and the export goes by the same rule. So do the
start log and the Settings page's table of environment values that the
saved settings overrule: they show a loggable setting (REGISTRY_MIRRORS
is one) with the credential masked (`config._masked`). Which settings
are loggable at all is a second list, `config.LOGGABLE_PERSISTENT_KEYS`.

A new persistent key whose name looks like a credential has to be sorted
in here; test_backup_secrets.py fails until it is.
"""

#: Persistent settings whose whole value is a credential.
SECRET_KEYS = (
    "web_password",
    "api_tokens",
    "discord_bot_token",
    "discord_webhook",
    "webhook_url",
    "smtp_password",
    "ntfy_token",
    "ntfy_password",
    "matrix_token",
    "apprise_urls",
    "gotify_token",
    "heartbeat_url",
)

#: Persistent settings holding an address that may carry a credential.
SECRET_URL_KEYS = (
    "ntfy_url",
    "ntfy_server",
    "gotify_url",
    "apprise_url",
    "matrix_homeserver",
)

#: What a form shows in place of a credential inside an address.
MASK = "••••"


def _split(value):
    """(scheme, userinfo, hostpath, query) of an address, or None.

    By hand rather than through urllib: the parts come back exactly as
    they were written, so an address put together again from them is the
    same string, escapes and all."""
    if not isinstance(value, str) or "://" not in value:
        return None
    scheme, _sep, rest = value.partition("://")
    if not scheme or not rest:
        return None
    rest, _h, _frag = rest.partition("#")
    rest, _q, query = rest.partition("?")
    netloc, slash, path = rest.partition("/")
    userinfo, at, host = netloc.rpartition("@")
    if not at:
        userinfo, host = "", netloc
    if not host:
        return None
    return scheme, userinfo, host + slash + path, query


def url_has_secret(value):
    """Does this address carry a credential? `user:pass@`, `token@`, any
    query, or a Discord webhook path (its token is the last part)."""
    parts = _split(value)
    if parts is None:
        return False
    _scheme, userinfo, hostpath, query = parts
    return bool(userinfo or query or "/api/webhooks/" in hostpath)


def is_secret(key, value):
    """Is this setting's value a secret? A key on `SECRET_KEYS`, or any
    value that is (or, for a list, holds) an address with a credential."""
    if key in SECRET_KEYS:
        return True
    if isinstance(value, (list, tuple)):
        return any(url_has_secret(v) for v in value)
    return url_has_secret(value)


def split_secrets(settings):
    """`(kept, omitted)` — a settings dict without its secrets, and the
    names of the ones it left out, sorted."""
    kept, omitted = {}, []
    for key, value in (settings or {}).items():
        if is_secret(key, value):
            omitted.append(key)
        else:
            kept[key] = value
    return kept, sorted(omitted)


def mask_url(value):
    """The address with its credential replaced by `MASK`, for a form.

    The user name stays (it says which account), the password goes; a
    lone `token@` goes; every query value goes, the names stay, and a
    query part without a name (`?abc123`) goes whole. An address
    without a credential comes back unchanged. (A webhook is a secret
    as a whole and never shown, so it has no mask here.)"""
    parts = _split(value)
    if parts is None or not url_has_secret(value):
        return value
    scheme, userinfo, hostpath, query = parts
    if userinfo:
        user, colon, _pw = userinfo.partition(":")
        userinfo = f"{user}:{MASK}" if colon else MASK
    if query:
        query = "&".join(
            f"{name}={MASK}" if eq else (MASK if name else name)
            for name, eq, _v in (p.partition("=") for p in query.split("&")))
    out = f"{scheme}://"
    if userinfo:
        out += userinfo + "@"
    out += hostpath
    if query:
        out += "?" + query
    return out


_DEFAULT_PORTS = {"http": "80", "https": "443"}


def _origin(parts):
    """(scheme, host, port) of a split address, compared the way a
    browser would: scheme and host without case, and the port the
    scheme implies for http and https when none is written."""
    scheme, _user, hostpath, _query = parts
    hostport = hostpath.partition("/")[0]
    if hostport.startswith("["):
        host, _b, rest = hostport[1:].partition("]")
        port = rest[1:] if rest.startswith(":") else ""
    else:
        host, _c, port = hostport.partition(":")
    scheme = scheme.lower()
    return scheme, host.lower(), port or _DEFAULT_PORTS.get(scheme, "")


def credential_lost(sent, current):
    """True when `sent` is the masked form of `current`, sent back for a
    different scheme, host or port.

    A credential belongs to the address it was saved for; it does not
    move to another host. `unmask_url` leaves such an address as it is
    (mask included) and the caller turns it down, so the credential has
    to be typed again together with the new address."""
    if not isinstance(sent, str) or MASK not in sent:
        return False
    if sent == mask_url(current) or not url_has_secret(current):
        return False
    new, old = _split(sent), _split(current)
    if new is None or old is None:
        return False
    return _origin(new) != _origin(old)


def unmask_url(sent, current):
    """What to store when a form sends back `sent` for an address that
    is `current` now.

    The page showed `mask_url(current)`. Sending exactly that back keeps
    the address as it is. Sending it back with something else changed —
    the topic, the path — keeps the masked credential and takes the
    change. A different scheme, host or port keeps nothing: the mask
    stays in the result (see `credential_lost`). Anything without the
    mask in it is a new address and is taken as typed."""
    if not isinstance(sent, str) or MASK not in sent:
        return sent
    if sent == mask_url(current):
        return current
    if credential_lost(sent, current):
        return sent
    new, old = _split(sent), _split(current)
    if new is None or old is None:
        return sent
    scheme, userinfo, hostpath, query = new
    _os, old_user, _oh, old_query = old
    if MASK in userinfo:
        o_user, o_colon, o_pw = old_user.partition(":")
        user, colon, pw = userinfo.partition(":")
        if colon and pw == MASK and o_colon:
            userinfo = f"{user}:{o_pw}"
        elif userinfo == MASK and old_user and not o_colon:
            userinfo = old_user
    if MASK in query:
        # By position among the parts of the same name: the second `a=`
        # gets the second old value back. A part without a name is
        # matched among the parts without one.
        olds = {}
        for name, eq, v in (p.partition("=") for p in old_query.split("&")):
            if eq:
                olds.setdefault(("=", name), []).append(v)
            elif name:
                olds.setdefault(("", None), []).append(name)
        seen = {}
        out_parts = []
        for name, eq, v in (p.partition("=") for p in query.split("&")):
            slot = ("=", name) if eq else ("", None)
            if not eq and not name:
                out_parts.append("")
                continue
            n = seen.get(slot, 0)
            seen[slot] = n + 1
            old_vals = olds.get(slot, [])
            if eq and v == MASK and n < len(old_vals):
                out_parts.append(f"{name}={old_vals[n]}")
            elif not eq and name == MASK and n < len(old_vals):
                out_parts.append(old_vals[n])
            else:
                out_parts.append(name + eq + v)
        query = "&".join(out_parts)
    out = f"{scheme}://"
    if userinfo:
        out += userinfo + "@"
    out += hostpath
    if query:
        out += "?" + query
    return out
