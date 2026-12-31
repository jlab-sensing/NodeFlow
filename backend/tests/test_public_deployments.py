import asyncio

from fastapi import HTTPException

from app.schemas.groups import GroupTable
from app.schemas.shared_cells import GroupCellLink, SharedCellTable
from app.services import dirtviz_adapter as dirtviz


def create_deployment(db_session, user_id, cells):
    group = GroupTable(
        name="Public Demo",
        user_id=user_id,
        kind="deployment",
    )
    db_session.add(group)
    db_session.flush()

    for cell in cells:
        db_session.add(cell)
    db_session.flush()

    for cell in cells:
        db_session.add(
            GroupCellLink(
                group_id=group.id,
                shared_cell_uuid=cell.uuid,
            )
        )

    db_session.commit()
    db_session.refresh(group)
    return group


def make_shared_cell(cell_id, name, enabled=True):
    return SharedCellTable(
        source_instance="test-dirtviz",
        cell_id=cell_id,
        cached_name=name,
        enabled=enabled,
    )


def test_public_deployment_catalog_runs_cells_concurrently(
    client,
    db_session,
    test_user,
    monkeypatch,
):
    monkeypatch.setenv("ENTS_SOURCE_INSTANCE", "test-dirtviz")
    cells = [
        make_shared_cell(1, "Cell A"),
        make_shared_cell(2, "Cell B"),
        make_shared_cell(3, "Cell C"),
    ]
    group = create_deployment(db_session, test_user.id, cells)

    active = 0
    peak = 0
    entered = None

    async def fake_safe_catalog(cell):
        nonlocal active, peak, entered
        if entered is None:
            entered = asyncio.Event()
        active += 1
        peak = max(peak, active)
        if active == len(cells):
            entered.set()
        try:
            await asyncio.wait_for(entered.wait(), timeout=2.0)
            return {
                **dirtviz.public_cell(cell),
                "status": "ready",
                "channels": [],
                "entries": [{"panel_id": "power-vi"}],
                "errors": [],
                "metadata": {"id": cell.cell_id, "name": cell.cached_name},
            }
        finally:
            active -= 1

    monkeypatch.setattr(dirtviz, "safe_catalog", fake_safe_catalog)

    response = client.get(f"/api/public/deployments/{group.uuid}/catalog")
    assert response.status_code == 200
    assert peak == 3
    payload = response.json()
    assert payload["group"]["uuid"] == str(group.uuid)
    assert [cell["cell_id"] for cell in payload["cells"]] == [1, 2, 3]
    assert all(cell["status"] == "ready" for cell in payload["cells"])


def test_public_deployment_catalog_isolates_single_cell_failure(
    client,
    db_session,
    test_user,
    monkeypatch,
):
    monkeypatch.setenv("ENTS_SOURCE_INSTANCE", "test-dirtviz")
    dirtviz.clear_caches()
    cells = [
        make_shared_cell(1, "Healthy Cell"),
        make_shared_cell(2, "Failing Cell"),
    ]
    group = create_deployment(db_session, test_user.id, cells)

    async def fake_catalog(cell):
        if cell.cell_id == 2:
            raise HTTPException(502, "secret internal dirtviz error")
        return {
            **dirtviz.public_cell(cell),
            "status": "ready",
            "channels": [],
            "entries": [{"panel_id": "teros"}],
            "errors": [],
            "metadata": {"id": cell.cell_id, "name": cell.cached_name},
        }

    monkeypatch.setattr(dirtviz, "catalog", fake_catalog)

    response = client.get(f"/api/public/deployments/{group.uuid}/catalog")
    assert response.status_code == 200

    by_id = {cell["cell_id"]: cell for cell in response.json()["cells"]}
    assert by_id[1]["status"] == "ready"
    assert by_id[1]["entries"] == [{"panel_id": "teros"}]
    assert by_id[2]["status"] == "error"
    assert by_id[2]["errors"] == [
        {
            "scope": "cell",
            "error": "This data source could not be loaded",
        }
    ]
    assert "secret internal dirtviz error" not in response.text
