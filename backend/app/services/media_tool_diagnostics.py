"""Small fixed error taxonomy for sample diagnostics; no provider response is logged."""
import re

# Existing Instagram-specific exit codes 75..78 retain their meaning.
LINK_FAILURE_EXIT = {
    79: "link_source_verification",
    80: "link_source_denied",
    81: "link_source_rate_limited",
    82: "link_source_no_audio",
    83: "link_source_missing",
}


def link_failure_exit(error):
    # Inspect bounded text in memory only. Do not retain or print it.
    message = str(error)[:4096].casefold().replace("’", "'")
    if (message == "youtube_human_check" or "sign in to confirm you're not a bot" in message
            or "sign in to confirm you are not a bot" in message):
        return 79
    if re.search(r"\b(?:http(?: error| status(?: code)?)?[: ]+429|429 too many requests)\b", message):
        return 81
    if re.search(r"\b(?:http(?: error| status(?: code)?)?[: ]+40[13]|40[13] (?:forbidden|unauthorized)|private video|login required)\b", message):
        return 80
    if re.search(r"\b(?:no audio (?:stream|formats?)|does not contain any audio|no audio track)\b", message):
        return 82
    if re.search(r"\b(?:http(?: error| status(?: code)?)?[: ]+404|video (?:has been )?removed|media no longer available)\b", message):
        return 83
    return 1
