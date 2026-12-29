"""Run the real music callback with synthetic responses and no Telegram/API."""
import ast
import asyncio
import html
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock
from uuid import UUID


class MusicDeliveryStatusTests(unittest.IsolatedAsyncioTestCase):
    def callback(self, *, download_error=None, delivery_error=None):
        class BackendError(Exception):
            pass
        status = SimpleNamespace()
        message = SimpleNamespace(answer=AsyncMock(return_value=status))
        wait = AsyncMock(side_effect=download_error, return_value={"status":"completed"})
        send = AsyncMock(side_effect=delivery_error)
        update = AsyncMock()
        show = AsyncMock()
        api = AsyncMock(side_effect=[{"id": 13}, {"claimed": True}])
        file = Path(__file__).resolve().parents[1] / "app/handlers/media_tools.py"
        fn = next(node for node in ast.parse(file.read_text()).body
                  if isinstance(node, ast.AsyncFunctionDef) and node.name == "run_track_download")
        ns = {"UUID":UUID, "asyncio":asyncio, "html":html, "_song_downloads_in_progress":set(),
              "access":AsyncMock(return_value=True), "_payment_request":api,
              "_download_runtime_function":lambda name: {"wait_for_download":wait,"send_downloaded_file":send}[name],
              "text":lambda key, **kwargs:key, "friendly_error":str, "build_active_download_keyboard":lambda job:None,
              "verification_required":lambda error:"human_check" in str(error),
              "BackendAPIError":BackendError, "_show_music_notice":show, "update_music_card":update,
              "keyboard":lambda rows:rows, "logger":Mock()}
        exec(compile(ast.Module(body=[fn],type_ignores=[]),str(file),"exec"), ns)
        row = {"kind":"music","status":"completed","result":{"title":"Synthetic","artist":"Example","candidates":[{"duration":10}]}}
        return ns["run_track_download"], message, status, row, update, show, send, BackendError

    async def test_human_check_never_sends_full_file(self):
        fn,message,status,row,update,show,send,_ = self.callback(download_error=RuntimeError("youtube_human_check"))
        await fn(message,1,"00000000-0000-0000-0000-000000000001",0,"mp3",row=row)
        show.assert_awaited_once()
        self.assertIs(show.await_args.args[1],status)
        send.assert_not_awaited()

    async def test_delivery_timeout_replaces_status_without_resending(self):
        fn,message,status,row,update,show,send,_ = self.callback(delivery_error=asyncio.TimeoutError())
        await fn(message,1,"00000000-0000-0000-0000-000000000001",0,"mp3",row=row)
        update.assert_awaited_once_with(status,"telegram_delivery_could_not_be")
        send.assert_awaited_once()
        message.answer.assert_awaited_once()

    async def test_download_timeout_edits_status_with_check_button(self):
        fn,message,status,row,update,show,send,_ = self.callback(download_error=asyncio.TimeoutError())
        await fn(message,1,"00000000-0000-0000-0000-000000000001",0,"mp3",row=row)
        self.assertIs(update.await_args.args[0],status)
        self.assertIn("check_download",str(update.await_args.kwargs["reply_markup"]))
        send.assert_not_awaited()
        message.answer.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
