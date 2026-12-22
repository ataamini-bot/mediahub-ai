#!/usr/bin/env python3
"""MediaHub AI | customer download notices for candidate c80c2b34a643.

Ubuntu VPS with the original managed Compose deployment.
  python3 -I MediaHub-Notice.py check     # inspect and check the patch
  python3 -I MediaHub-Notice.py install   # replace the bot only
  python3 -I MediaHub-Notice.py undo      # restore the original bot
  python3 -I MediaHub-Notice.py patch     # print the source diff and tests

The patch is included as readable text at the end. No GitHub push, database
migration, file upload or separate Telegram API request is performed.
The managed release updater will select its own image on the next release.
To retain this feature in later releases, merge the exported patch upstream.
"""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess as sp
import sys
import tempfile
import time

ROOT = Path('/opt/mediahub-ai')
STATE = ROOT / '.mediahub'
CONFIG = ROOT / 'docker-compose.override.yml'
BACKUP = STATE / 'notice-c80c2b34a643.before.json'
REV = 'c80c2b34a643'
ORIGINAL = 'mediahub-ai-bot:candidate-' + REV
NOTICE = 'mediahub-ai-bot:notice-' + REV + '-480b5d6db9'
BEFORE = {
    "bot/app/main.py": "bc76456d388cbf6180efd2082af6516287a03ada7a46abe66112e287f44d3cfc",
    "bot/app/handlers/conversion.py": "67410ef0abb8b7ea68de8bcc4c1a0df7afe5244973a903b245994c498361585a"
}
AFTER = {
    "bot/app/main.py": "3fd644b1232fd674ed189f8f1269014fba30ee443881a7395be5345b4a250b05",
    "bot/app/handlers/conversion.py": "71abd0fbef098c10812ea02ac6ae059d9bb9d57be03e769628939a8a0a07d7f8"
}
CHECK_UI = """from app import main
from app.middleware.interface import ui_language
for lang, phrase in [('fa', 'سرور دانلود در حال به‌روزرسانی است'), ('en', 'The download server is being updated')]:
    ui_language.set(lang)
    msg = main.download_error_text(RuntimeError("[youtube] Sign in to confirm you're not a bot. --cookies"), formatted=True)
    if phrase not in msg or any(s in msg for s in ('cookies','youtube','❌','⚠')):
        raise RuntimeError('Unexpected public message')
print('NOTICE_TEST=OK')"""
IDLE = """SELECT (SELECT count(*) FROM download_jobs
  WHERE status::text IN ('PENDING','PROCESSING','PAUSED')
  OR (status::text='COMPLETED' AND delivered_at IS NULL AND files_removed_at IS NULL))
  + (SELECT count(*) FROM media_tool_requests WHERE status IN ('pending','processing'))"""
HEARTBEAT = """import os, redis, sys, time
r = redis.Redis.from_url(os.getenv('REDIS_URL','redis://redis:6379/0'),socket_connect_timeout=3,socket_timeout=3)
start = time.time()
for attempt in range(35):
    if float(r.get('mediahub:bot:poll_heartbeat') or 0) > start:
        sys.exit(0)
    time.sleep(1)
sys.exit(1)"""


def check(value, problem):
    if not value:
        raise RuntimeError(problem)


def run(*args, cwd=ROOT, data=None, timeout=90):
    # A failed command must not print the environment, tokens or configuration.
    result = sp.run(args, cwd=cwd, input=data, stdout=sp.PIPE, stderr=sp.PIPE, timeout=timeout)
    if result.returncode:
        raise RuntimeError('Command failed: ' + ' '.join(args[:3]))
    return result.stdout.decode().strip()


def compose(*args):
    return run('docker', 'compose', '--project-name', 'mediahub-ai', *args)


def idle():
    result = compose('exec','-T','postgres','sh','-c',
        'exec psql -X -qAt -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "$1"',
        'sh', IDLE)
    check(result == '0', 'BUSY - retry after the current downloads and media jobs finish.')


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def prepare(stage):
    for name, digest in BEFORE.items():
        check(sha(ROOT / name) == digest, 'Different source version: ' + name)
        target = stage / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((ROOT / name).read_bytes())
    for flags in [('--check',), ()]:
        run('git','apply','--no-index',*flags,'-',cwd=stage,data=PATCH.encode('utf-8'))
    for name, digest in AFTER.items():
        check(sha(stage / name) == digest, 'Invalid patch output: ' + name)


def verify_live(image, hashes):
    expected = run('docker','image','inspect','--format','{{.Id}}',image)
    active = run('docker','inspect','--format','{{.Image}}','mediahub-bot')
    check(expected and active == expected, 'Unexpected bot image. No automatic changes.')
    for name, digest in hashes.items():
        filename = '/app/' + name.removeprefix('bot/')
        actual = run('docker','exec','mediahub-bot','sha256sum',filename)
        check(actual.split()[0] == digest, 'Unexpected bot file: ' + name)


def build(stage):
    # Keep tests outside the Docker build context. No .env or user media.
    (stage / 'bot/tests/test_download_notice.py').unlink()
    dockerfile = 'FROM ' + ORIGINAL + '\n'
    for name in BEFORE:
        relative = name.removeprefix('bot/')
        dockerfile += 'COPY ' + relative + ' /app/' + relative + '\n'
    run('docker','build','--network=none','--pull=false','-t',NOTICE,
        '-f','-',str(stage / 'bot'),data=dockerfile.encode(),timeout=180)
    smoke = run('docker','run','--rm','--pull=never','--network=none',
                '--entrypoint','python',NOTICE,'-B','-c',CHECK_UI)
    check('NOTICE_TEST=OK' in smoke, 'Bot notice check failed.')


def write_atomic(path, content):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        tmp.write(content)
        tmp.flush()
        os.fsync(tmp.fileno())
    try:
        os.replace(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def launch(image, hashes):
    compose('up','--no-deps','--no-build','--pull','never','-d','bot')
    verify_live(image, hashes)
    # Require a fresh successful Telegram long poll, not merely a running process.
    run('docker','exec','mediahub-bot','python','-B','-c',HEARTBEAT,timeout=50)


def change(action):
    check(not (STATE / 'update-pending.json').exists(), 'An update is pending.')
    check(run('git','rev-parse','HEAD').startswith(REV), 'Unsupported MediaHub version.')
    check(CONFIG.is_file() and not CONFIG.is_symlink(), 'Managed Compose file missing.')
    before = CONFIG.read_bytes()
    settings = json.loads(before)
    check(settings.get('x-mediahub-managed') is True, 'Custom Compose file. No changes.')
    current = settings['services']['bot']['image']
    check(current in (ORIGINAL, NOTICE), 'Unknown bot image. No changes.')
    hashes = BEFORE if current == ORIGINAL else AFTER
    verify_live(current, hashes)
    if action == 'check':
        with tempfile.TemporaryDirectory() as work:
            prepare(Path(work))
        print('CHECK=OK NOTICE=' + ('ACTIVE' if current == NOTICE else 'ORIGINAL'))
        return
    target = ORIGINAL if action == 'undo' else NOTICE
    if current == target:
        print('NOTICE=' + ('ALREADY_ACTIVE' if target == NOTICE else 'ALREADY_ORIGINAL'))
        return
    idle()
    settings['services']['bot']['image'] = target
    if action == 'install':
        with tempfile.TemporaryDirectory() as work:
            stage = Path(work)
            prepare(stage)
            build(stage)
        after = (json.dumps(settings, indent=2, ensure_ascii=False) + '\n').encode()
    else:
        after = BACKUP.read_bytes()
        check(json.loads(after) == settings, 'Configuration changed. Refusing to overwrite it.')
        run('docker','image','inspect','--format','{{.Id}}',ORIGINAL)
    idle()
    check(CONFIG.read_bytes() == before and not (STATE / 'update-pending.json').exists(),
          'Compose settings changed. Retry later.')
    verify_live(current, hashes)
    if action == 'install':
        write_atomic(BACKUP,before)
    try:
        write_atomic(CONFIG,after)
        launch(target, BEFORE if action == 'undo' else AFTER)
    except (Exception, KeyboardInterrupt):
        if CONFIG.read_bytes() == after:
            write_atomic(CONFIG,before)
            print('RESTORING_PREVIOUS_BOT',flush=True)
            launch(current,hashes)
            print('PREVIOUS_BOT=RESTORED',flush=True)
        raise
    print('NOTICE=' + ('ACTIVE' if target == NOTICE else 'RESTORED') + ' POLLING=OK')


def main():
    action = sys.argv[1] if len(sys.argv) == 2 else 'help'
    if action == 'patch':
        sys.stdout.buffer.write(PATCH.encode())
        return
    if action not in ('check','install','undo'):
        print(__doc__)
        return
    check(os.geteuid() == 0, 'Run on the VPS as root.')
    os.umask(0o077)
    with (STATE / 'operations.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        change(action)


PATCH = r'''diff --git a/bot/app/handlers/conversion.py b/bot/app/handlers/conversion.py
index 3f2750906deb4f38286f6948679c9eff30b504cf..3f97e47e340739e4139297ecf5900eaff8bbdcb7 100644
--- a/bot/app/handlers/conversion.py
+++ b/bot/app/handlers/conversion.py
@@ -716,9 +716,7 @@ async def choose_conversion_format(callback: CallbackQuery, state: FSMContext) -
         download_error_text = _download_runtime_function("download_error_text")
 
         await status_message.edit_text(
-            "❌ Conversion failed.\n\n" + html.escape(download_error_text(exc))
-            if language == "en"
-            else "❌ تبدیل انجام نشد.\n\n" + html.escape(download_error_text(exc)),
+            html.escape(download_error_text(exc)),
             parse_mode="HTML",
             reply_markup=download_error_markup(exc),
         )
@@ -731,11 +729,10 @@ async def choose_conversion_format(callback: CallbackQuery, state: FSMContext) -
             except OSError:
                 pass
     except Exception as exc:
+        download_error_text = _download_runtime_function("download_error_text")
         await status_message.edit_text(
-            (
-                "❌ Conversion failed.\n\n" if language == "en" else "❌ تبدیل انجام نشد.\n\n"
-            ) + html.escape(str(exc)[:1000]),
-            parse_mode="HTML",
+            html.escape(download_error_text(exc)),
+            parse_mode="HTML", reply_markup=None,
         )
         # If the job was never accepted by Backend, remove the staged file.
         # Once queued, the Worker owns cleanup so a transient Bot polling
diff --git a/bot/app/main.py b/bot/app/main.py
index b0c9acb356b4646d82dbfb011de3c255414821ca..caab4caa524fd883c41ffdb63f3704d481cf3a88 100644
--- a/bot/app/main.py
+++ b/bot/app/main.py
@@ -296,20 +296,62 @@ class DownloadMessageFilter(
         return True
 
 
-def download_error_text(exc: Exception) -> str:
+def _verification_required(error) -> bool:
+    """An access challenge is not a missing video format. Never retry it at 360p."""
+    detail = getattr(error, "detail", error)
+    if isinstance(detail, dict):
+        if detail.get("code") == "youtube_human_check":
+            return True
+        detail = detail.get("message", "")
+    text = " ".join(str(detail).casefold().replace("’", "'").split())
+    return (text == "youtube_human_check" or "sign in to confirm you're not a bot" in text
+            or "sign in to confirm you are not a bot" in text)
+
+
+def download_error_text(exc: Exception, *, formatted=False, stage="action") -> str:
+    """Only show authored customer guidance. Extractor output may contain private URLs."""
+    reason = _public_download_reason(exc)
+    if reason is not None:
+        return html.escape(reason) if formatted else reason
+
+    kind = "HUMAN_CHECK" if _verification_required(exc) else type(exc).__name__
+    print(f"MediaHub download issue: {kind} stage={stage}", flush=True)
+    if ui_language.get() == "en":
+        title = "The download server is being updated"
+        body = "Please try again later.\nThank you for your patience. 💙"
+    else:
+        title = "سرور دانلود در حال به‌روزرسانی است"
+        body = "لطفاً کمی بعد دوباره تلاش کنید.\nاز شکیبایی شما سپاسگزاریم. 💙"
+    if formatted:
+        title = f"<b>{title}</b>"
+    return f"🔄 {title}\n\n{body}"
+
+
+def _public_download_reason(exc: Exception) -> str | None:
+    detail = exc.detail if isinstance(exc, BackendAPIError) else None
     code = instagram_code(exc)
     if code is None:
-        code = exc.detail.get("code") if isinstance(exc, BackendAPIError) and isinstance(exc.detail, dict) else str(exc)
+        code = str(detail.get("code") or "") if isinstance(detail, dict) else str(exc)
     if code in {"instagram_rate_limited", "download_queue_full", "telegram_cached_file_expired",
                 "instagram_backup_pending", "instagram_backup_limit", "instagram_backup_unavailable"}:
         from app.tool_texts import tool_text
         return tool_text("error_" + code)
-    if not isinstance(exc, BackendAPIError) or not isinstance(exc.detail, dict):
-        return str(exc)[:1000]
+    if not isinstance(detail, dict):
+        if _verification_required(exc):
+            return None
+        if re.search(r"\b(?:source removed|video (?:has been )?removed|media no longer available)\b", code, re.I):
+            return ("This media could not be loaded. Please check the link or send another one."
+                    if ui_language.get() == "en" else "این رسانه در دسترس نیست. لطفاً لینک را بررسی کنید یا لینک دیگری بفرستید.")
+        if code == "download_file_size_limit_exceeded" or "exceeds the plan file-size limit" in code:
+            return ("This file exceeds your plan’s size limit." if ui_language.get() == "en"
+                    else "حجم این فایل از سقف مجاز پلن شما بیشتر است.")
+        if re.search(r"\b(?:unsupported url|invalid url|private video)\b", code, re.I):
+            return ("Please send a direct link to public media." if ui_language.get() == "en"
+                    else "لطفاً لینک مستقیم یک فایل عمومی را بفرستید.")
+        return None
 
-    code = str(exc.detail.get("code") or "")
     plan_name = str(exc.detail.get("plan_name") or _tr("پلن فعلی"))
-    from app.middleware.interface import ui_language
+
     if ui_language.get() == "en" and any("\u0600" <= ch <= "\u06ff" for ch in plan_name):
         plan_name = "your current plan"
     if plan_name.strip().lower() == "free":
@@ -361,7 +403,18 @@ def download_error_text(exc: Exception) -> str:
             return _tr("🛠 ربات موقتاً در حالت تعمیرات است؛ کمی بعد تلاش کنید.")
         return _tr("⏸ دریافت دانلود جدید موقتاً غیرفعال است.")
 
-    return str(exc.detail.get("message") or exc)[:1000]
+    return None
+
+
+async def _show_download_problem(message, exc, stage, *, source_url=None, offer_to=None, edit=True):
+    if await _instagram_notice(message, exc, stage, source_url=source_url, offer_to=offer_to, edit=edit):
+        return
+    text = download_error_text(exc, formatted=True, stage=stage)
+    markup = download_error_markup(exc)
+    if edit:
+        await safe_edit_message(message, text, reply_markup=markup)
+    else:
+        await message.answer(text, parse_mode="HTML", reply_markup=markup)
 
 
 async def _instagram_notice(message, exc, stage, *, source_url=None, job_id=None,
@@ -3023,9 +3076,13 @@ async def wait_for_download(
             if await _instagram_notice(message, error, "worker", source_url=job.get("source_url"),
                                        job_id=job_id):
                 return job
-            raise RuntimeError(
-                error
-            )
+            failure = RuntimeError(error)
+            if _verification_required(error):
+                await safe_edit_message(
+                    message, download_error_text(failure, formatted=True, stage="worker"), reply_markup=None,
+                )
+                return job
+            raise failure
 
         await asyncio.sleep(
             POLL_INTERVAL
@@ -3330,7 +3387,7 @@ async def download_pause_callback(
     except Exception as exc:
 
         await callback.answer(
-            f"❌ {download_error_text(exc)[:150]}",
+            download_error_text(exc)[:180],
             show_alert=True,
         )
 
@@ -3416,7 +3473,7 @@ async def download_resume_callback(
     except Exception as exc:
 
         await callback.answer(
-            f"❌ {download_error_text(exc)[:150]}",
+            download_error_text(exc)[:180],
             show_alert=True,
         )
 
@@ -3515,7 +3572,7 @@ async def download_cancel_callback(
     except Exception as exc:
 
         await callback.answer(
-            f"❌ {download_error_text(exc)[:150]}",
+            download_error_text(exc)[:180],
             show_alert=True,
         )
 
@@ -3545,12 +3602,7 @@ async def _download_actions_allowed(callback: CallbackQuery) -> bool:
             )
         return True
     except Exception as exc:
-        await callback.message.answer(
-            html.escape(download_error_text(exc)) if isinstance(exc, BackendAPIError) else (
-                "❌ Access could not be checked. Please try again."
-                if ui_language.get() == "en" else "❌ بررسی دسترسی انجام نشد؛ دوباره تلاش کنید."
-            ), parse_mode="HTML", reply_markup=download_error_markup(exc),
-        )
+        await _show_download_problem(callback.message, exc, "access", edit=False)
         return False
 
 
@@ -3639,13 +3691,7 @@ async def download_more_callback(callback: CallbackQuery) -> None:
         else:
             await _open_source_picker(callback.message, selection, token, output)
     except Exception as exc:
-        if await _instagram_notice(callback.message, exc, "metadata", source_url=source_url, edit=False):
-            return
-        print(f"Completed-media action failed: {type(exc).__name__}: {exc}")
-        await callback.message.answer(
-            "❌ This media could not be loaded. Try again or send its link again."
-            if ui_language.get() == "en" else "❌ دریافت این رسانه انجام نشد؛ دوباره تلاش کنید یا لینک را دوباره بفرستید."
-        )
+        await _show_download_problem(callback.message, exc, "metadata", source_url=source_url, edit=False)
 
 
 @dp.callback_query(F.data.startswith("download_details:"))
@@ -3684,7 +3730,7 @@ async def download_details_callback(
     except Exception as exc:
 
         await callback.answer(
-            f"❌ {download_error_text(exc)[:150]}",
+            download_error_text(exc)[:180],
             show_alert=True,
         )
         return
@@ -3755,6 +3801,9 @@ async def download_again_callback(callback: CallbackQuery) -> None:
             if isinstance(refreshed, dict):
                 media_info = refreshed
         except Exception as exc:
+            if _verification_required(exc):
+                await _show_download_problem(callback.message, exc, "metadata", source_url=source_url, edit=False)
+                return
             print(f"Could not refresh redownload metadata: {type(exc).__name__}")
         quality = str(original.get("quality") or (
             f"audio/{str(original.get('output_format') or '').upper()}" if media_type == "audio"
@@ -3784,14 +3833,8 @@ async def download_again_callback(callback: CallbackQuery) -> None:
             except Exception as exc:
                 print(f"Redownload status cleanup failed: {type(exc).__name__}")
     except Exception as exc:
-        if await _instagram_notice(status_message or callback.message, exc, "admission",
-                                   source_url=source_url, edit=status_message is not None):
-            return
-        print(f"Redownload failed: {type(exc).__name__}")
-        await callback.message.answer(
-            ("❌ The download could not be started again.\n\n" if english else "❌ دانلود مجدد شروع نشد.\n\n")
-            + html.escape(download_error_text(exc)[:800]), parse_mode="HTML",
-        )
+        await _show_download_problem(status_message or callback.message, exc, "admission",
+                                     source_url=source_url, edit=status_message is not None)
     finally:
         REPEAT_DOWNLOADS.discard(key)
 
@@ -4222,22 +4265,7 @@ async def media_entry_callback(
             )
 
         except Exception as exc:
-
-            if await _instagram_notice(message, exc, "admission", source_url=source_url):
-                return
-            print(
-                "Image download callback error: "
-                f"{type(exc).__name__}: "
-                f"{exc}"
-            )
-
-            await safe_edit_message(
-                message,
-                (
-                    f"{_tr('❌ <b>دانلود عکس با خطا مواجه شد</b>\n\n⚠️ خطا:\n<code>')}{html.escape(download_error_text(exc))}</code>"
-                ),
-                reply_markup=download_error_markup(exc),
-            )
+            await _show_download_problem(message, exc, "admission", source_url=source_url)
 
         return
 
@@ -4332,22 +4360,7 @@ async def media_entry_callback(
         )
 
     except Exception as exc:
-
-        if await _instagram_notice(message, exc, "metadata", source_url=source_url):
-            return
-        print(
-            "Media entry error: "
-            f"{type(exc).__name__}: "
-            f"{exc}"
-        )
-
-        await safe_edit_message(
-            message,
-            (
-                f"{_tr('❌ <b>دریافت اطلاعات رسانه ناموفق بود</b>\n\n⚠️ خطا:\n<code>')}{html.escape(str(exc)[:1000])}</code>"
-            ),
-            reply_markup=None,
-        )
+        await _show_download_problem(message, exc, "metadata", source_url=source_url)
 
 
 # ============================================================
@@ -4686,13 +4699,11 @@ async def _selection_media_info(
         )
 
     except Exception as exc:
-
-        if not result and instagram_code(exc, source_url):
+        if not result:
             raise
-        print(
-            "Could not refresh media metadata: "
-            f"{type(exc).__name__}: {exc}"
-        )
+        # A failed optional refresh must not discard an existing preview.
+        kind = "HUMAN_CHECK" if _verification_required(exc) else type(exc).__name__
+        print(f"MediaHub download issue: {kind} stage=refresh", flush=True)
         return result
 
     if isinstance(
@@ -4845,14 +4856,8 @@ async def _media_selection_action(callback: CallbackQuery, output: str) -> None:
             text += "\n" + html.escape(str(selection.get("source_url") or "")[:2048])
             await callback.message.answer(text, parse_mode="HTML")
     except Exception as exc:
-        if await _instagram_notice(callback.message, exc, "metadata",
-                                   source_url=selection.get("source_url"), edit=False):
-            return
-        print(f"Media action failed: {type(exc).__name__}: {exc}")
-        await callback.message.answer(
-            "❌ This media could not be loaded. Please try again."
-            if ui_language.get() == "en" else "❌ دریافت این رسانه انجام نشد؛ دوباره تلاش کنید."
-        )
+        await _show_download_problem(callback.message, exc, "metadata",
+                                     source_url=selection.get("source_url"), edit=False)
 
 
 @dp.callback_query(F.data.startswith("media:cover:"))
@@ -4993,17 +4998,7 @@ async def audio_format_callback(callback: CallbackQuery) -> None:
             reply_markup=None,
         )
     except Exception as exc:
-        if await _instagram_notice(status_message, exc, "admission", source_url=source_url):
-            return
-        await safe_edit_message(
-            status_message,
-            (
-                "❌ <b>Audio extraction failed</b>\n\n"
-                if language == "en"
-                else "❌ <b>استخراج صدا انجام نشد</b>\n\n"
-            ) + html.escape(download_error_text(exc)[:1000]),
-            reply_markup=download_error_markup(exc),
-        )
+        await _show_download_problem(status_message, exc, "admission", source_url=source_url)
 
 async def _switch_video_picker(
     callback: CallbackQuery, token: str, selection: dict, *, height: int | None,
@@ -5293,31 +5288,8 @@ async def _deliver_selected_video(callback, selection, output_format, *, cache_o
         )
 
     except Exception as exc:
-
-        if await _instagram_notice(status_message, exc, "admission", source_url=source_url):
-            return
-        print(
-            "Download error: "
-            f"{type(exc).__name__}: "
-            f"{exc}"
-        )
-
-        raw_error_text = (
-            str(
-                exc
-            )[:1000]
-        )
-
-        error_text = download_error_text(exc)
-
-        if (
-            is_youtube_url(
-                source_url
-            )
-            and height > 360
-            and "403"
-            in raw_error_text
-        ):
+        if (is_youtube_url(source_url) and height > 360 and not _verification_required(exc)
+                and re.search(r"\b403\b", str(exc)[:1000])):
 
             fallback_options = [
                 (
@@ -5349,30 +5321,12 @@ async def _deliver_selected_video(callback, selection, output_format, *, cache_o
             )
 
             await safe_edit_message(
-                status_message,
-                (
-                    f"{_tr('❌ <b>کیفیت ')}{quality}{_tr(' فعلاً از YouTube قابل دریافت نیست</b>\n\n✅ کیفیت <code>360p</code> در دسترس است.')}"
-                ),
-                reply_markup=(
-                    fallback_keyboard
-                ),
+                status_message, download_error_text(exc, formatted=True, stage="quality"),
+                reply_markup=fallback_keyboard,
             )
-
             return
 
-        safe_error = (
-            html.escape(
-                error_text
-            )
-        )
-
-        await safe_edit_message(
-            status_message,
-            (
-                f"{_tr('❌ <b>دانلود انجام نشد</b>\n\n⚠️ خطا:\n<code>')}{safe_error}</code>"
-            ),
-            reply_markup=None,
-        )
+        await _show_download_problem(status_message, exc, "admission", source_url=source_url)
 
 
 # ============================================================
@@ -5425,8 +5379,8 @@ async def download_handler(
                 configuration=configuration,
             ):
                 return
-    except BackendAPIError as exc:
-        await message.answer(download_error_text(exc), reply_markup=download_error_markup(exc))
+    except Exception as exc:
+        await _show_download_problem(message, exc, "access", edit=False)
         return
 
     status_message = (
@@ -5766,24 +5720,9 @@ async def download_handler(
         )
 
     except Exception as exc:
-
-        if await _instagram_notice(status_message, exc, stage, source_url=source_url,
-                                   offer_to=message.from_user.id if stage == "metadata" else None):
-            return
-        print(
-            "Media info error: "
-            f"{type(exc).__name__}: "
-            f"{exc}"
-        )
-
-        safe_error = html.escape(download_error_text(exc))
-
-        await safe_edit_message(
-            status_message,
-            (
-                f"{_tr('❌ <b>نتوانستم اطلاعات ویدئو را دریافت کنم</b>\n\n⚠️ خطا:\n<code>')}{safe_error}</code>"
-            ),
-            reply_markup=download_error_markup(exc),
+        await _show_download_problem(
+            status_message, exc, stage, source_url=source_url,
+            offer_to=message.from_user.id if stage == "metadata" else None,
         )
 
 
diff --git a/bot/tests/test_download_notice.py b/bot/tests/test_download_notice.py
new file mode 100644
index 0000000000000000000000000000000000000000..968773be6e4557c2a1f4f5259d24a38a4c86e5a3
--- /dev/null
+++ b/bot/tests/test_download_notice.py
@@ -0,0 +1,187 @@
+"""Public error copy must not include the underlying media extractor response."""
+from types import SimpleNamespace
+from unittest.mock import AsyncMock, MagicMock
+
+import pytest
+from aiogram.types import Message
+
+from app import main
+from app.handlers import conversion
+from app.middleware.interface import ui_language
+from app.services.backend import BackendAPIError
+from app.state.pending import PENDING_SELECTIONS
+
+URL = "https://youtu.be/403test0000?si=opaque"
+RAW = ("Failed to extract media information: ERROR: [youtube] 403test0000: "
+       "Sign in to confirm you’re not a bot. Use --cookies-from-browser "
+       "https://example.org/secret?token=hidden")
+FA = ("🔄 <b>سرور دانلود در حال به‌روزرسانی است</b>\n\n"
+      "لطفاً کمی بعد دوباره تلاش کنید.\nاز شکیبایی شما سپاسگزاریم. 💙")
+EN = ("🔄 <b>The download server is being updated</b>\n\n"
+      "Please try again later.\nThank you for your patience. 💙")
+
+
+def cb(data):
+    message = MagicMock(spec=Message)
+    message.chat = SimpleNamespace(type="private", id=42)
+    message.answer = AsyncMock()
+    message.edit_text = AsyncMock()
+    return SimpleNamespace(id="cb", data=data, message=message, from_user=SimpleNamespace(id=42),
+                           answer=AsyncMock())
+
+
+@pytest.fixture(params=["fa", "en"])
+def notice(monkeypatch, request):
+    token = ui_language.set(request.param)
+    for action in ("register_telegram_user", "get_download_entitlement", "create_download_job",
+                   "send_downloaded_file", "get_download_job"):
+        monkeypatch.setattr(main, action, AsyncMock(return_value={}))
+    try:
+        yield FA if request.param == "fa" else EN
+    finally:
+        ui_language.reset(token)
+
+
+@pytest.mark.asyncio
+@pytest.mark.parametrize("url,detail", [
+    (URL, RAW),
+    ("https://www.youtube.com/watch?v=403test0000", RAW.replace("’", "'")),
+    (URL, {"code":"youtube_human_check"}),
+    (URL, {"message": RAW}),
+    ("https://www.facebook.com/reel/123/", "ERROR: [facebook] Please log in: token=private"),
+    ("https://x.com/u/status/123", {"message":"<html>private upstream error</html>"}),
+    ("https://www.instagram.com/reel/123/", "Failed to extract media information: HTTP Error 500"),
+])
+async def test_link_lookup(monkeypatch, notice, url, detail, capsys):
+    status = SimpleNamespace(edit_text=AsyncMock())
+    message = SimpleNamespace(text=url, from_user=SimpleNamespace(id=42), answer=AsyncMock(return_value=status))
+    monkeypatch.setattr(main, "get_media_info", AsyncMock(side_effect=BackendAPIError(status_code=400, detail=detail)))
+    await main.download_handler(message)
+    main.get_media_info.assert_awaited_once()
+    main.create_download_job.assert_not_awaited()
+    status.edit_text.assert_awaited_once_with(notice, parse_mode="HTML", reply_markup=None)
+    log = capsys.readouterr().out
+    assert "stage=metadata" in log
+    assert all(s not in log for s in ("403test0000", "opaque", "cookies", "example.org", "token=", "private"))
+
+
+@pytest.mark.asyncio
+@pytest.mark.parametrize("raw", [RAW, "youtube_human_check", RAW.replace("you’re", "you are")])
+async def test_login_is_terminal_even_with_403_in_id(notice, raw, capsys):
+    bot = cb("download")
+    job = {"id": 12, "status": "failed", "source_url": URL, "error_message": raw}
+    main.get_download_job.return_value = job
+    main.create_download_job.return_value = {"id": 12}
+    selection = {"source_url":URL, "sizes": {720: 2000, 360: 800}, "device_height":720}
+    before = set(PENDING_SELECTIONS)
+    await main._deliver_selected_video(bot, selection, "mp4")
+    main.get_download_job.assert_awaited_once()
+    main.send_downloaded_file.assert_not_awaited()
+    assert set(PENDING_SELECTIONS) == before
+    assert bot.message.edit_text.await_args.args[0] == notice
+    assert bot.message.edit_text.await_args.kwargs["reply_markup"] is None
+    assert "HUMAN_CHECK stage=worker" in capsys.readouterr().out
+
+
+@pytest.mark.asyncio
+@pytest.mark.parametrize("action", ["download_again:12", "download_compatible:12", "download_more:audio:12",
+                                    "download_more:cover:12", "download_more:description:12"])
+async def test_followups_sent_as_new_message(monkeypatch, notice, action):
+    bot = cb(action)
+    monkeypatch.setattr(main, "_download_actions_allowed", AsyncMock(return_value=True))
+    main.get_download_job.return_value = {"status":"completed","source_url":URL}
+    monkeypatch.setattr(main, "get_media_info", AsyncMock(side_effect=RuntimeError(RAW)))
+    handler = main.download_more_callback if "more" in action else main.download_again_callback
+    await handler(bot)
+    main.create_download_job.assert_not_awaited()
+    bot.message.answer.assert_awaited_once_with(notice, parse_mode="HTML", reply_markup=None)
+    bot.message.edit_text.assert_not_awaited()
+    assert (42,12) not in main.REPEAT_DOWNLOADS
+
+
+@pytest.mark.asyncio
+async def test_audio_selector(monkeypatch, notice):
+    bot = cb("audio:format:test:mp3")
+    selection = {"source_url":URL}
+    monkeypatch.setitem(PENDING_SELECTIONS, "test", selection)
+    monkeypatch.setattr(main, "_selection_for_callback", AsyncMock(return_value=selection))
+    main.create_download_job.side_effect = BackendAPIError(status_code=400, detail=RAW)
+    await main.audio_format_callback(bot)
+    assert bot.message.edit_text.await_args.args[0] == notice
+    main.send_downloaded_file.assert_not_awaited()
+
+
+@pytest.mark.asyncio
+async def test_cached_preview_still_works(monkeypatch, notice, capsys):
+    monkeypatch.setattr(main, "get_media_info", AsyncMock(side_effect=RuntimeError(RAW)))
+    selection = {"source_url": URL, "media_info": {"title": "Original"}}
+    assert await main._selection_media_info(selection) == {"title": "Original"}
+    log = capsys.readouterr().out
+    assert "HUMAN_CHECK stage=refresh" in log and "cookies" not in log
+    selection.pop("media_info")
+    with pytest.raises(RuntimeError):
+        await main._selection_media_info(selection)
+
+
+@pytest.mark.asyncio
+@pytest.mark.parametrize("error", [RuntimeError(RAW), BackendAPIError(status_code=502,detail=RAW)])
+async def test_conversion_keeps_backend_details_private(monkeypatch, notice, error):
+    bot = cb("convert:format:test:mp3")
+    state = SimpleNamespace(clear=AsyncMock(),get_data=AsyncMock(return_value={
+        "conversion_token":"test","has_audio":True,"has_video":True,"source_ref":"upload:test"}))
+    monkeypatch.setattr(conversion,"create_download_job", AsyncMock(side_effect=error))
+    monkeypatch.setattr(conversion,"_download_runtime", {"download_error_text":main.download_error_text,
+                                                        "download_error_markup":main.download_error_markup})
+    await conversion.choose_conversion_format(bot,state)
+    assert bot.message.edit_text.await_args.args[0] == notice.replace("<b>","").replace("</b>","")
+
+
+@pytest.mark.asyncio
+@pytest.mark.parametrize("url", [URL, "https://www.facebook.com/reel/12345/", "https://www.instagram.com/reel/123/",
+                                 "https://www.tiktok.com/@demo/video/12","https://x.com/demo/status/123",
+                                 "https://www.threads.com/@user/post/abcd","https://soundcloud.com/test/demo"])
+async def test_regular_picker_unchanged(monkeypatch, notice, url):
+    status = SimpleNamespace(edit_text=AsyncMock())
+    message = SimpleNamespace(text=url,from_user=SimpleNamespace(id=42),answer=AsyncMock(return_value=status))
+    info = {"title":"Demo","media_type":"video","duration":12,"formats":[
+        {"format_id":"720","resolution":"1280x720","has_video":True,"has_audio":True,"extension":"mp4","filesize":1000}]}
+    monkeypatch.setattr(main,"get_media_info",AsyncMock(return_value=info))
+    before = set(PENDING_SELECTIONS)
+    try:
+        await main.download_handler(message)
+        main.get_media_info.assert_awaited_once_with(url)
+        token, = set(PENDING_SELECTIONS) - before
+        assert PENDING_SELECTIONS[token]["source_url"] == url
+        assert PENDING_SELECTIONS[token]["sizes"] == {720:1000}
+        assert status.edit_text.await_args.kwargs["reply_markup"] is not None
+    finally:
+        for key in set(PENDING_SELECTIONS) - before:
+            PENDING_SELECTIONS.pop(key)
+
+
+def test_user_guidance(notice):
+    for detail in ["Unsupported URL", "Private video", "download_file_size_limit_exceeded",
+                   {"code":"download_queue_full"}, {"code":"daily_download_limit_reached","limit":5,"used":5}]:
+        msg = main.download_error_text(BackendAPIError(status_code=400,detail=detail),formatted=True)
+        assert msg and msg != notice
+
+
+@pytest.mark.asyncio
+async def test_redownload_preserves_ig_notification_and_does_not_duplicate_status(notice, monkeypatch):
+    from unittest.mock import Mock
+    bot = cb("download_again:12")
+    status = SimpleNamespace(edit_text=AsyncMock())
+    bot.message.answer.return_value = status
+    url = "https://www.instagram.com/reel/123/"
+    main.get_download_job.return_value = {"status": "completed", "source_url": url}
+    monkeypatch.setattr(main, "get_media_info", AsyncMock(return_value={}))
+    monkeypatch.setattr(main, "_download_actions_allowed", AsyncMock(return_value=True))
+    main.create_download_job.side_effect = BackendAPIError(
+        status_code=503, detail={"code": "instagram_rate_limited", "retry_after": 15})
+    monkeypatch.setattr(main.instagram_alerts, "report", Mock())
+    await main.download_again_callback(bot)
+    main.instagram_alerts.report.assert_called_once_with("instagram_rate_limited", "admission",
+                                                         retry_after=15, job_id=None)
+    bot.message.answer.assert_awaited_once()
+    status.edit_text.assert_awaited_once()
+    assert "instagram_rate_limited" not in status.edit_text.await_args.args[0]
'''

if __name__ == '__main__':
    try:
        main()
    except BlockingIOError:
        sys.exit('STOP: Another maintenance operation is running.')
    except RuntimeError as err:
        sys.exit('STOP: ' + str(err))
    except (OSError, ValueError, KeyError, TypeError, sp.SubprocessError) as err:
        sys.exit('STOP: ' + type(err).__name__ + ' - check the release and the bot status.')
