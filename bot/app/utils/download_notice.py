"""Public download notices. Never interpolate an extractor response into Telegram copy."""
import re


def verification_required(error: object) -> bool:
    """Distinguish a verification challenge from a format-specific HTTP 403."""
    detail = getattr(error, "detail", error)
    if isinstance(detail, dict):
        if detail.get("code") == "youtube_human_check":
            return True
        detail = detail.get("message", "")
    text = " ".join(str(detail).casefold().replace("’", "'").split())
    return (
        text == "youtube_human_check"
        or "sign in to confirm you're not a bot" in text
        or "sign in to confirm you are not a bot" in text
    )


def log_download_issue(error: object, stage: str) -> None:
    # Exceptions may include cookies, signed URLs and other private data.
    kind = "HUMAN_CHECK" if verification_required(error) else type(error).__name__
    print(f"MediaHub download issue: {kind} stage={stage}", flush=True)


def source_notice(error: object, language: str, *, formatted: bool = False, stage: str = "action") -> str:
    """Keep actionable guidance for unavailable content and invalid public links."""
    english = language == "en"
    detail = getattr(error, "detail", error)
    code = detail.get("code") if isinstance(detail, dict) else detail
    from app.utils.disk_guard import is_pressure
    if code == "media_disk_busy" or is_pressure(error):
        return ("⏳ The server is temporarily busy. Please try again later." if english else
                "⏳ ظرفیت سرور موقتاً تکمیل شده است. لطفاً کمی بعد دوباره تلاش کنید.")
    if code == "media_rate_limited":
        try:
            wait = min(60, max(1, int(detail["retry_after"])))
        except (TypeError, KeyError, ValueError, OverflowError):
            wait = 60
        return (f"⏳ Too many requests. Please wait {wait} seconds and try again."
                if english else f"⏳ تعداد درخواست‌ها زیاد است. لطفاً {wait} ثانیه صبر کنید و دوباره تلاش کنید.")
    if not verification_required(error):
        if isinstance(detail, dict):
            detail = detail.get("message") or detail.get("code")
        reason = str(detail)
        if re.search(r"\b(?:source removed|video (?:has been )?removed|media no longer available)\b", reason, re.I):
            return ("This media could not be loaded. Please check the link or send another one."
                    if english else "این رسانه در دسترس نیست. لطفاً لینک را بررسی کنید یا لینک دیگری بفرستید.")
        if reason == "download_file_size_limit_exceeded" or "exceeds the plan file-size limit" in reason:
            return ("This file exceeds your plan’s size limit." if english
                    else "حجم این فایل از سقف مجاز پلن شما بیشتر است.")
        if re.search(r"\b(?:unsupported url|invalid url|private video)\b", reason, re.I):
            return ("Please send a direct link to public media." if english
                    else "لطفاً لینک مستقیم یک فایل عمومی را بفرستید.")

    log_download_issue(error, stage)
    if stage == "music_download" and verification_required(error):
        title = "Song identified; file unavailable" if english else "آهنگ شناسایی شد؛ فایل در دسترس نیست"
        body = ("The source requires verification. The song and artist information remain available."
                if english else "منبع فایل نیازمند احراز هویت است. اطلاعات آهنگ و خواننده همچنان در دسترس است.")
        if formatted:
            title = f"<b>{title}</b>"
        return f"🎵 {title}\n\n{body}"
    if english:
        title = "The download server is being updated"
        body = "Please try again later.\nThank you for your patience. 💙"
    else:
        title = "سرور دانلود در حال به‌روزرسانی است"
        body = "لطفاً کمی بعد دوباره تلاش کنید.\nاز شکیبایی شما سپاسگزاریم. 💙"
    if formatted:
        title = f"<b>{title}</b>"
    return f"🔄 {title}\n\n{body}"
