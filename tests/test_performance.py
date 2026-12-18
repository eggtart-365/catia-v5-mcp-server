"""COM call budgets and failure recovery for interactive CAD operations."""

import asyncio
from types import SimpleNamespace

import pytest

from catia_mcp.connection import CATIAConnection
from catia_mcp.server import CATIAMCPServer
from catia_mcp.tools.export import ExportTools
from catia_mcp.tools.gsd import GSDTools


class Collection:
    def __init__(self, items=()):
        self.items = list(items)

    @property
    def Count(self):
        return len(self.items)

    def Item(self, key):
        if isinstance(key, int):
            return self.items[key - 1]
        return next(item for item in self.items if item.Name == key)


class Geoset:
    def __init__(self):
        self.Name = "GSD_Set"
        self.HybridShapes = Collection()
        self.HybridSketches = Collection()
        self.HybridBodies = Collection()

    def AppendHybridShape(self, shape):
        self.HybridShapes.items.append(shape)


class Feature:
    def __init__(self, kind, refs=()):
        self.Name = kind + ".1"
        self.refs = list(refs)
        self.closed = False

    def AddPoint(self, ref):
        self.refs.append(ref)

    def SetClosing(self, closed):
        self.closed = bool(closed)

    def SetLimitation(self, limitation):
        self.limitation = limitation


class Factory:
    def __init__(self):
        self.points = []

    def AddNewPointCoord(self, *xyz):
        point = SimpleNamespace(Name=f"Point.{len(self.points) + 1}", xyz=xyz)
        self.points.append(point)
        return point

    def AddNewSpline(self):
        return Feature("Spline")

    def AddNewLinePtPt(self, *refs):
        return Feature("Line", refs)

    def AddNewPlane3Points(self, *refs):
        return Feature("Plane", refs)

    def AddNewCircleCtrRad(self, center, plane, geodesic, radius):
        return Feature("Circle", [center, plane])


class Selection:
    def __init__(self, shapes):
        self.shapes = shapes
        self.selected = []

    def Clear(self):
        self.selected.clear()

    def Add(self, obj):
        self.selected.append(obj)

    def Delete(self):
        self.shapes.items[:] = [
            shape for shape in self.shapes.items
            if all(shape is not obj for obj in self.selected)
        ]


class Part:
    def __init__(self, geoset):
        self.HybridBodies = Collection([geoset])
        self.Bodies = Collection()
        self.HybridShapeFactory = Factory()
        self.OriginElements = SimpleNamespace(PlaneXY=object())
        self.Parent = SimpleNamespace(Selection=Selection(geoset.HybridShapes))
        self.updated = []
        self.fail_update = False

    def CreateReferenceFromObject(self, obj):
        return obj

    def UpdateObject(self, obj):
        self.updated.append(obj)
        if self.fail_update:
            raise RuntimeError("rebuild failed")

    def Update(self):
        pytest.fail("Unrelated geometry must not be rebuilt")


class Application:
    def __init__(self, part):
        self.ActiveDocument = part.Parent
        self.ActiveDocument.Part = part
        self.caption_reads = 0
        self.reframes = 0
        self.ActiveWindow = SimpleNamespace(ActiveViewer=SimpleNamespace(Reframe=self.reframe))

    @property
    def Caption(self):
        self.caption_reads += 1
        return "CATIA test double"

    def reframe(self):
        self.reframes += 1


def make_gsd(monkeypatch):
    monkeypatch.delenv("CATIA_MCP_AUTO_FIT", raising=False)
    geoset = Geoset()
    part = Part(geoset)
    conn = CATIAConnection()
    conn.app = Application(part)
    return GSDTools(conn), part, geoset


def test_hundred_point_spline_has_one_update_and_no_automatic_reframe(monkeypatch):
    gsd, part, geoset = make_gsd(monkeypatch)
    points = [[i, i % 7, 0] for i in range(100)]
    with gsd.conn.operation():
        text = gsd.execute("catia_gsd_spline", {"points": points, "name": "LongSpline"})
    spline = geoset.HybridShapes.Item("LongSpline")
    assert "100 points" in text
    assert [point.xyz for point in spline.refs] == [tuple(point) for point in points]
    assert part.updated == [spline]
    assert gsd.conn.app.reframes == 0
    assert gsd.conn.app.caption_reads == 1


@pytest.mark.parametrize("tool,args,count", [
    ("catia_gsd_line", {"point1": [0, 0, 0], "point2": [10, 0, 0]}, 2),
    ("catia_gsd_plane_3points", {
        "point1": [0, 0, 0], "point2": [10, 0, 0], "point3": [0, 10, 0],
    }, 3),
    ("catia_gsd_circle", {"center": [0, 0, 0], "support_plane": "xy", "radius": 5}, 1),
])
def test_coordinate_consumers_only_update_the_result(monkeypatch, tool, args, count):
    gsd, part, geoset = make_gsd(monkeypatch)
    gsd.execute(tool, args)
    assert len(part.HybridShapeFactory.points) == count
    assert part.updated == [geoset.HybridShapes.items[-1]]


def test_named_and_coordinate_points_and_closed_spline_keep_their_order(monkeypatch):
    gsd, part, geoset = make_gsd(monkeypatch)
    existing = SimpleNamespace(Name="Existing")
    geoset.AppendHybridShape(existing)
    gsd.execute("catia_gsd_spline", {
        "points": [[1, 0, 0], "Existing", [0, 1, 0]], "closed": True,
    })
    spline = part.updated[0]
    assert spline.refs[1] is existing
    assert spline.closed
    assert len(part.HybridShapeFactory.points) == 2


def test_standalone_point_still_updates_immediately(monkeypatch):
    gsd, part, geoset = make_gsd(monkeypatch)
    gsd.execute("catia_gsd_point", {"x": 1, "y": 2, "z": 3})
    assert part.updated == [geoset.HybridShapes.items[0]]


@pytest.mark.parametrize("points", [
    [[0, 0, 0], [10, 0, 0]],
    [[0, 0, 0], "Missing"],
    [[0, 0, 0], [1, 2]],
])
def test_failed_spline_removes_only_points_created_by_that_call(monkeypatch, points):
    gsd, part, geoset = make_gsd(monkeypatch)
    existing = SimpleNamespace(Name="Existing")
    geoset.AppendHybridShape(existing)
    part.fail_update = True
    with pytest.raises((RuntimeError, ValueError)):
        gsd.execute("catia_gsd_spline", {"points": points})
    assert geoset.HybridShapes.items == [existing]
    assert part.Parent.Selection.selected == []


def test_new_geoset_updates_only_its_container(monkeypatch):
    gsd, part, geoset = make_gsd(monkeypatch)
    part.HybridBodies.Add = lambda: geoset
    gsd.execute("catia_gsd_create_geoset", {"name": "New"})
    assert part.updated == [geoset]


def test_failed_creation_can_be_retried_without_leftover_helpers(monkeypatch):
    gsd, part, geoset = make_gsd(monkeypatch)
    args = {"points": [[0, 0, 0], [10, 0, 0]], "name": "Retry"}
    part.fail_update = True
    with pytest.raises(RuntimeError, match="rebuild failed"):
        gsd.execute("catia_gsd_spline", args)
    part.fail_update = False
    gsd.execute("catia_gsd_spline", args)
    assert geoset.HybridShapes.Count == 3
    assert geoset.HybridShapes.items[-1].Name == "Retry"


def test_connection_checks_reset_between_calls_and_after_failure(monkeypatch):
    gsd, _part, _geoset = make_gsd(monkeypatch)
    conn = gsd.conn
    with pytest.raises(ValueError), conn.operation():
        conn.ensure_connected()
        with conn.operation():
            conn.ensure_connected()
        assert conn.app.caption_reads == 1
        raise ValueError("tool failure")
    with conn.operation():
        conn.ensure_connected()
    assert conn.app.caption_reads == 2
    assert conn._operation_depth == 0
    assert not conn._connection_checked


def test_disconnect_invalidates_liveness_cache_within_an_operation(monkeypatch):
    gsd, _part, _geoset = make_gsd(monkeypatch)
    conn = gsd.conn
    app = conn.app
    reconnects = []

    def reconnect():
        reconnects.append(True)
        conn.app = app

    monkeypatch.setattr(conn, "connect", reconnect)
    with conn.operation():
        conn.ensure_connected()
        conn.disconnect()
        conn.ensure_connected()
    assert reconnects == [True]


def test_document_activation_is_visible_within_an_operation(monkeypatch):
    gsd, part, _geoset = make_gsd(monkeypatch)
    conn = gsd.conn
    with conn.operation():
        assert conn.get_active_part() is part
        other = object()
        conn.app.ActiveDocument = SimpleNamespace(Part=other)
        assert conn.get_active_part() is other
    assert conn.app.caption_reads == 1


def test_explicit_fit_and_opt_in_auto_fit(monkeypatch):
    gsd, _part, _geoset = make_gsd(monkeypatch)
    conn = gsd.conn
    conn.refresh_display()
    assert conn.app.reframes == 0
    ExportTools(conn).execute("catia_fit_all", {})
    assert conn.app.reframes == 1
    monkeypatch.setenv("CATIA_MCP_AUTO_FIT", "1")
    legacy = CATIAConnection()
    legacy.app = conn.app
    legacy.refresh_display()
    assert conn.app.reframes == 2


def test_server_scopes_liveness_check_to_each_tool(monkeypatch):
    async def run():
        gsd, part, _geoset = make_gsd(monkeypatch)
        server = CATIAMCPServer()
        server.connection.app = gsd.conn.app

        def execute(name, args):
            for _ in range(10):
                server.connection.ensure_connected()
                assert server.connection.get_active_part() is part
            return "OK"

        monkeypatch.setattr(server.document_tools, "execute", execute)
        try:
            for _ in range(2):
                assert not (await server.call_tool("catia_list_documents", {})).isError
            assert gsd.conn.app.caption_reads == 2
        finally:
            await server.close()

    asyncio.run(run())
