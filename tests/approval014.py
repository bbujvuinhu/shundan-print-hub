"""Explicit substitute for a reviewed selection in guarded, non-UI unit tests."""
from src import isolated_guard, print_plan
from src.print_settings import PrinterPrintSettings


def reviewed(db, records, *, original="", settings=None, printer="隔离输出"):
    assert isolated_guard.active()
    route = "batch" if original else "queue"
    pages, _ = print_plan.capture(db, records, route, parents={r.page_id:original for r in records})
    return print_plan.approve(route,pages,records,printer,settings or PrinterPrintSettings(),authorized=True)


def approved_output(records, printer, *, settings=None, store=None):
    """Independent print session with a real local plan and intercepted device."""
    import tempfile
    from copy import deepcopy
    records = deepcopy(records)
    from pathlib import Path
    from src import batch_printer
    from src.history_db import HistoryDB
    from src.dispatch import ShippingDesk

    assert isolated_guard.active()
    with tempfile.TemporaryDirectory() as folder:
        with HistoryDB(Path(folder)/"history.sqlite") as db:
            ShippingDesk(db)
            db.record_received_batch(records)
            plan = reviewed(db, records, settings=settings or store.get(printer), printer=printer)
            return batch_printer.execute_batch_print(
                records, printer, print_settings=settings, print_settings_store=store,
                history_db=db, approval=plan
            )
