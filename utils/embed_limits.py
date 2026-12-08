"""Keep embeds inside Discord's limits.

Discord rejects the whole message (400 Bad Request) when any one part of an
embed is too long, so a pilot with a very long route or remarks, or an ATIS
with a wall of text, used to make the lookup fail outright. clamp_embed()
trims an embed in place, with "…", until Discord will accept it.

Limits (https://discord.com/developers/docs/resources/message#embed-object-embed-limits):
title 256, description 4096, 25 fields, field name 256, field value 1024,
footer 2048, author name 256, and 6000 characters across all of those.
"""

TITLE = 256
DESCRIPTION = 4096
FIELDS = 25
FIELD_NAME = 256
FIELD_VALUE = 1024
FOOTER = 2048
AUTHOR = 256
TOTAL = 6000

ELLIPSIS = "…"


def truncate(text, limit):
    """`text` as a string of at most `limit` characters, ending in "…" if cut."""
    text = "" if text is None else str(text)
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    return text[: max(0, limit - len(ELLIPSIS))].rstrip() + ELLIPSIS


def embed_length(embed):
    """Characters Discord counts toward the 6000 total."""
    n = len(embed.title or "") + len(embed.description or "")
    n += len(getattr(embed.footer, "text", None) or "")
    n += len(getattr(embed.author, "name", None) or "")
    for f in embed.fields:
        n += len(f.name or "") + len(f.value or "")
    return n


def clamp_embed(embed, total=TOTAL):
    """Trim `embed` in place so Discord accepts it; returns it.

    Every part is first cut to its own limit. If the whole is still over
    `total` (pass less than 6000 to leave room for fields a caller adds
    later), the longest field values are shortened, then the description.
    """
    total = min(total, TOTAL)
    if embed.title:
        embed.title = truncate(embed.title, TITLE)
    if embed.description:
        embed.description = truncate(embed.description, DESCRIPTION)
    footer = getattr(embed.footer, "text", None)
    if footer:
        embed.set_footer(text=truncate(footer, FOOTER),
                         icon_url=getattr(embed.footer, "icon_url", None))
    author = getattr(embed.author, "name", None)
    if author and len(author) > AUTHOR:
        embed.set_author(name=truncate(author, AUTHOR),
                         url=getattr(embed.author, "url", None),
                         icon_url=getattr(embed.author, "icon_url", None))

    fields = [(f.name, f.value, f.inline) for f in embed.fields][:FIELDS]
    fields = [(truncate(n, FIELD_NAME) or "\u200b", truncate(v, FIELD_VALUE) or "\u200b", i)
              for n, v, i in fields]

    def size():
        return (len(embed.title or "") + len(embed.description or "")
                + len(getattr(embed.footer, "text", None) or "")
                + len(getattr(embed.author, "name", None) or "")
                + sum(len(n) + len(v) for n, v, _ in fields))

    # Shrink the longest field value until it fits (never below 64 chars).
    while size() > total and fields:
        idx = max(range(len(fields)), key=lambda k: len(fields[k][1]))
        n, v, i = fields[idx]
        if len(v) <= 64:
            break
        over = size() - total
        fields[idx] = (n, truncate(v, max(64, len(v) - over)), i)

    over = size() - total
    if over > 0 and embed.description:
        embed.description = truncate(embed.description, max(64, len(embed.description) - over))
    # Last resort: drop trailing fields.
    while size() > total and fields:
        fields.pop()

    embed.clear_fields()
    for n, v, i in fields:
        embed.add_field(name=n, value=v, inline=i)
    return embed


def fits(embed, total=TOTAL):
    """True if `embed` is within every Discord limit."""
    if len(embed.title or "") > TITLE or len(embed.description or "") > DESCRIPTION:
        return False
    if len(embed.fields) > FIELDS:
        return False
    if any(len(f.name or "") > FIELD_NAME or len(f.value or "") > FIELD_VALUE for f in embed.fields):
        return False
    if len(getattr(embed.footer, "text", None) or "") > FOOTER:
        return False
    return embed_length(embed) <= total


__all__ = ["truncate", "clamp_embed", "embed_length", "fits"]
