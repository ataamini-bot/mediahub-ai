"""Broaden discovery only when the recording can be verified independently."""
import re


def discovery_title(title):
    value = str(title)
    # Only a known version suffix, not arbitrary parentheses in a song name.
    return re.sub(r"\s*[\[(](?:acoustic|unplugged|live|instrumental|radio edit|"
                  r"acoustic version|live version|آکوستیک|اکوستیک|اجرای زنده)[\])]\s*$",
                  "", value, flags=re.I).strip()


def subtitle_discovery_title(title):
    value = discovery_title(title)
    # A prose subtitle may be a translation, but that is not an identity claim.
    # Only broaden discovery; accepting the shorter file needs the same audio key.
    match = re.fullmatch(r"(.+?)\s*[\[(]([^()\[\]]{1,120})[\])]\s*", value)
    if not match:
        return value
    base, note = match.groups()
    words = re.findall(r"[^\W_]+", note.casefold())
    reserved = {"part", "volume", "vol", "chapter", "movement", "pt"}
    if (len(re.findall(r"[^\W_]+", base)) < 2 or len(words) < 3
            or any(word in reserved or any(char.isdigit() for char in word) for word in words)):
        return value
    return base.strip()


def spaced_numbers(value):
    value = str(value).translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
    return re.sub(r"(?<=[0-9])(?=[a-zA-Z])|(?<=[a-zA-Z])(?=[0-9])", " ", value)


def numeric_band_artist(artist):
    # Spelling variants are search candidates, never global artist aliases.
    names = ("zero one two three four five six seven eight nine ten eleven twelve thirteen "
             "fourteen fifteen sixteen seventeen eighteen nineteen twenty").split()
    match = re.fullmatch(r"(" + "|".join(names) + r")\s+band", str(artist).strip(), re.I)
    return str(names.index(match[1].lower())) + " Band" if match else artist


def can_verify_audio(track):
    return (track.get("recognition_provider") == "shazamio"
            and isinstance(track.get("recognition_key"), str)
            and re.fullmatch(r"[0-9]{1,20}", track["recognition_key"]) is not None)


def discovery_track(track, *, numeric_artist=False):
    if can_verify_audio(track):
        return {**track, "title": subtitle_discovery_title(track.get("title", "")),
                "artist": numeric_band_artist(track.get("artist", "")) if numeric_artist else track.get("artist", "")}
    return track
