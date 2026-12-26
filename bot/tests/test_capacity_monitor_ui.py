from app.handlers import operations as ops
from app.middleware.interface import ui_language


def test_capacity_labels_and_snapshot_bilingual():
    row={"submitted":50,"completed":38,"failed":2,"active":10,"oldest_wait_seconds":45}
    capacity={"window_minutes":60,"music":row,"downloads":row,
              "shared_active":20,"shared_limit":200,"shazam_cooldown_seconds":0}
    for lang,expected,heading in (("en","Capacity report interval","Capacity —"),("fa","فاصله گزارش ظرفیت","ظرفیت")):
        token=ui_language.set(lang)
        try:
            assert expected in ops.operation_label("monitor.capacity_report_minutes")
            output="\n".join(ops.capacity_lines(capacity))
            assert heading in output and "20/200" in output and "45" in output
            assert ops.capacity_lines(None)[1]
        finally:
            ui_language.reset(token)
