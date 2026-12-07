import json
import math
import struct

import velr.driver as driver
from velr.driver import Path, Velr


def test_paths_keep_their_type_in_materialized_python_results():
    with Velr.open() as db:
        db.run("CREATE (:Start {name:'a'})-[:LINK]->(:End {name:'b'})")
        query = """
            MATCH p=(a:Start)-[r:LINK]->(b:End)
            RETURN p AS path, [a,r,b] AS ordinary,
                   {nested:[p, [a,r,b]], elements:[1]} AS bundle
        """
        [row] = db.to_records(query)
        path = row["path"]
        assert isinstance(path, Path)
        assert isinstance(row["ordinary"], list)
        assert path.elements == tuple(row["ordinary"])
        assert row["bundle"] == {"nested": [path, row["ordinary"]], "elements": [1]}

        with db.exec_one(query) as table:
            [plain] = json.loads(table._to_json_rows_bytes())
            ordinary = row["ordinary"]
            assert plain == [ordinary, ordinary, {"nested": [ordinary, ordinary], "elements": [1]}]

        [[zero, shortest]] = db.to_rows("""
            MATCH (a:Start), (b:End)
            MATCH p=(a)-[:LINK*0..0]->(a)
            RETURN p, shortestPath((a)-[:LINK*]->(b))
        """)
        assert isinstance(zero, Path)
        assert zero.elements == (path.elements[0],)
        assert shortest == path

    assert path.elements[2]["properties"]["name"] == "b"


def test_sparse_path_rows_and_legacy_fallback(monkeypatch):
    symbol = "velr_table_python_rows_with_sparse_paths_malloc"
    runtime = driver.lib
    export = getattr(runtime, symbol, None)

    class LegacyRuntime:
        def __getattr__(self, name):
            if name in {symbol, "velr_table_python_rows_with_numeric_prefix_malloc"}:
                raise AttributeError(name)
            return getattr(runtime, name)

    query = """
        UNWIND [0,1,2] AS i
        MATCH p=(a:Start)-[r:LINK]->(b:End)
        RETURN i, CASE WHEN i=1 THEN {nested:[p], ordinary:[a,r,b]} ELSE null END AS value,
               9223372036854775807 AS exact, '{"ok":true}' AS jsonText ORDER BY i
    """
    with Velr.open() as db:
        db.run("CREATE (:Start)-[:LINK]->(:End)")
        with db.exec_one(query) as table:
            rows = table.to_rows(columns=["jsonText"])
        assert rows[0] == [0, None, 9223372036854775807, {"ok": True}]
        assert rows[2] == [2, None, 9223372036854775807, {"ok": True}]
        bundle = rows[1][1]
        [path] = bundle["nested"]
        assert isinstance(path, Path)
        assert isinstance(bundle["ordinary"], list)
        assert path.elements == tuple(bundle["ordinary"])

        if export is not None:
            with db.exec_one(query) as table:
                plain, locations = json.loads(table._copy_json_rows(path_export=export))
            assert plain[0] == [0, None, 9223372036854775807, '{"ok":true}']
            assert locations == [[1, [[1, "nested", 0]]]]
            with db.exec_one("UNWIND [] AS i RETURN i") as table:
                assert json.loads(table._copy_json_rows(path_export=export)) == [[], []]

        with monkeypatch.context() as patch:
            patch.setattr(driver, "lib", LegacyRuntime())
            with db.exec_one(query) as table:
                assert table.to_rows(columns=["jsonText"]) == rows


def test_numeric_prefix_export_preserves_exact_values():
    symbol = "velr_table_python_rows_with_numeric_prefix_malloc"
    export = getattr(driver.lib, symbol, None)
    low, high = -(2**63), 2**63 - 1
    weight = math.nextafter(1.0, 2.0)
    params = {"low": low, "high": high, "weight": weight}
    query = """
        UNWIND [0,1] AS i
        RETURN CASE WHEN i=0 THEN $low ELSE $high END AS id,
               CASE WHEN i=0 THEN $weight ELSE 1.0 END AS cost
        ORDER BY i
    """
    expected = [[low, weight], [high, 1.0]]
    with Velr.open() as db:
        with db.exec_one(query, params=params) as table:
            assert table.to_rows() == expected
        if export is not None:
            with db.exec_one(query, params=params) as table:
                packed = table._copy_json_rows(path_export=export)
            assert packed == struct.pack("<BQQ2sqdqd", 0, 2, 2, b"qd", low, weight, high, 1.0)

    signed_zero = struct.pack("<BQQ2sqd", 0, 1, 2, b"qd", low, -0.0)
    [[number, zero]] = driver._decode_numeric_result_rows(signed_zero)
    assert number == low
    assert math.copysign(1.0, zero) == -1.0


def test_numeric_prefix_retains_order_and_paths_after_null(monkeypatch):
    symbol = "velr_table_python_rows_with_numeric_prefix_malloc"
    runtime = driver.lib
    export = getattr(runtime, symbol, None)

    class SparseRuntime:
        def __getattr__(self, name):
            if name == symbol:
                raise AttributeError(name)
            return getattr(runtime, name)

    query = """
        UNWIND [0,1,2,3] AS i
        MATCH p=(:Start)-[:LINK]->(:End)
        RETURN i, CASE WHEN i=1 THEN null WHEN i=2 THEN {nested:[p]} ELSE 0.25 END AS value,
               CASE WHEN i=2 THEN '{"ok":true}' ELSE 1 END AS jsonText
        ORDER BY i
    """
    with Velr.open() as db:
        db.run("CREATE (:Start)-[:LINK]->(:End)")
        with db.exec_one(query) as table:
            rows = table.to_rows(columns=["jsonText"])
        assert rows[0] == [0, 0.25, 1]
        assert rows[1] == [1, None, 1]
        assert rows[2][0] == 2 and rows[2][2] == {"ok": True}
        assert isinstance(rows[2][1]["nested"][0], Path)
        assert rows[3] == [3, 0.25, 1]

        if export is not None:
            with db.exec_one(query) as table:
                packed = table._copy_json_rows(path_export=export)
            prefix = struct.pack("<BQQ3sqdq", 0, 1, 3, b"qdq", 0, 0.25, 1)
            assert packed.startswith(prefix)
            suffix, locations = json.loads(packed[len(prefix):])
            assert [row[0] for row in suffix] == [1, 2, 3]
            assert locations == [[1, [[1, "nested", 0]]]]

        with monkeypatch.context() as patch:
            patch.setattr(driver, "lib", SparseRuntime())
            with db.exec_one(query) as table:
                assert table.to_rows(columns=["jsonText"]) == rows
