"""一个假的 Codebeamer，用来在没有真实实例时验证同步链路。

实现了本管线用到的端点，并且能故意制造三种真实故障：
  * 限流        429 + Retry-After
  * 版本冲突    有人先改过这条记录（version 前进）
  * 校验失败    缺必填字段返回 400

控制面（仅测试用）：
  POST /__control  {"fail_next": 2, "status": 429, "retry_after": 1}
  POST /__control  {"touch": "C001-03"}          # 模拟人在工具里编辑
  POST /__control  {"reset": true}
"""
from __future__ import annotations

import argparse
import base64
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

FIELDS = [
    {"id": 1001, "name": "TestCaseID", "type": "TextField", "mandatory": True},
    {"id": 1002, "name": "Preconditions", "type": "WikiTextField"},
    # 真身：Test Steps 是 TableField，不是富文本。列定义来自真实 tracker。
    {"id": 1000000, "name": "Test Steps", "type": "TableField", "hidden": False,
     "valueModel": "TableFieldValue", "mandatoryInStatuses": [],
     "legacyRestName": "testSteps",
     "columns": [
         {"id": 1000001, "name": "Action", "type": "WikiTextField", "hidden": False,
          "valueModel": "WikiTextFieldValue",
          "mandatoryInStatuses": [{"id": 1, "name": "New", "type": "ChoiceOptionReference"}],
          "legacyRestName": "action"},
         {"id": 1000002, "name": "Expected result", "type": "WikiTextField", "hidden": False,
          "valueModel": "WikiTextFieldValue", "mandatoryInStatuses": [],
          "legacyRestName": "expectedResult"},
         {"id": 1000003, "name": "Critical", "type": "BoolField", "hidden": False,
          "valueModel": "BoolFieldValue", "mandatoryInStatuses": [],
          "legacyRestName": "critical"},
         {"id": 1000004, "name": "Id", "type": "WikiTextField", "hidden": True,
          "valueModel": "WikiTextFieldValue", "mandatoryInStatuses": [],
          "legacyRestName": "id"},
     ]},
    {"id": 1013, "name": "Expected Results", "type": "WikiTextField"},
    {"id": 1005, "name": "Source", "type": "TextField"},
    {"id": 1006, "name": "Automation", "type": "TextField"},
    {"id": 1012, "name": "Content Hash", "type": "TextField"},
    {"id": 1014, "name": "Cleanup", "type": "TextField"},
    {"id": 1004, "name": "Verified Requirements", "type": "ChoiceField", "multipleValues": True},
    {"id": 1007, "name": "Priority", "type": "ChoiceField"},
    {"id": 1010, "name": "Test Type", "type": "ChoiceField"},
    {"id": 1011, "name": "Test Level", "type": "ChoiceField"},
]
STRICT_EXTRA = {"id": 1015, "name": "Test Method", "type": "ChoiceField", "mandatory": True}

STEP_FIELD_ID = 1000000
STEP_ACTION_COL = 1000001


class Store:
    def __init__(self, strict: bool = False):
        self.lock = threading.Lock()
        self.items: dict[int, dict] = {}
        self.next_id = 5000
        self.fail_next = 0
        self.fail_status = 429
        self.retry_after = 1
        self.strict = strict
        self.calls = 0
        self.conflict_next = False
        # 表字段的接收口径，用来验证客户端的形状梯度：
        #   values / value  -> 只认这个属性名，另一个必须 400
        #   either          -> 两个都认
        self.table_prop = "values"
        self.table_endpoint_only = False

    # ------------------------------------------------------------ 表字段校验
    def check_rows(self, rows, prop: str = "") -> list:
        """按 CB 的真实规则校验：行数组、列 FieldValue、Action 非空。"""
        if self.table_prop in ("values", "value") and prop and prop != self.table_prop:
            raise ValueError(f"Validation failed: TableFieldValue does not accept "
                             f"property '{prop}' on this version")
        if not isinstance(rows, list) or not rows:
            raise ValueError("Validation failed: table field requires a non-empty row array")
        for i, row in enumerate(rows):
            if not isinstance(row, list):
                raise ValueError(f"Validation failed: row {i} must be an array of FieldValue")
            cells = {}
            for c in row:
                if not isinstance(c, dict) or "fieldId" not in c or "type" not in c:
                    raise ValueError(f"Validation failed: row {i} cell needs fieldId and type")
                if not str(c["type"]).endswith("Value"):
                    raise ValueError(
                        f"Validation failed: row {i} cell type {c['type']!r} is a field type, "
                        f"not a value model (expected like 'WikiTextFieldValue')")
                cells[int(c["fieldId"])] = c
            if STEP_ACTION_COL not in cells:
                raise ValueError(f"Validation failed: row {i} misses mandatory column 'Action'")
            if not str(cells[STEP_ACTION_COL].get("value") or "").strip():
                raise ValueError(f"Validation failed: row {i} Action is empty")
        return rows

    def table_rows(self, raw: dict) -> list:
        t = str(raw.get("type") or "")
        if t and t != "TableFieldValue":
            raise ValueError(f"Validation failed: table field type must be "
                             f"'TableFieldValue', got {t!r}")
        prop = "values" if "values" in raw else ("value" if "value" in raw else "")
        if not prop:
            raise ValueError("Validation failed: TableFieldValue requires a rows array")
        return self.check_rows(raw[prop], prop)

    def fields(self):
        return FIELDS + ([STRICT_EXTRA] if self.strict else [])

    def create(self, tracker_id: int, body: dict) -> dict:
        cf: dict[int, dict] = {}
        for f in body.get("customFields", []):
            fid = int(f["fieldId"])
            if fid == STEP_FIELD_ID:
                if self.table_endpoint_only:
                    raise ValueError("Validation failed: table field can only be written "
                                     "via PUT /items/{id}/fields/tables/{tableFieldId}")
                cf[fid] = {"fieldId": fid, "values": self.table_rows(f)}
            else:
                if not f.get("type"):
                    raise ValueError(f"Validation failed: custom field {fid} "
                                     f"needs a 'type' value model")
                cf[fid] = {"fieldId": fid, "value": f.get("value")}
        for f in self.fields():
            if f.get("mandatory") and f["id"] not in cf:
                raise ValueError(f"Validation failed: mandatory field '{f['name']}' is empty")
        item = {
            "id": self.next_id, "version": 1,
            "name": body.get("name", ""),
            "description": body.get("description", ""),
            "status": {"name": (body.get("status") or {}).get("name", "New")},
            "tracker": {"id": tracker_id},
            "customFields": list(cf.values()),
        }
        self.next_id += 1
        self.items[item["id"]] = item
        return item


STORE = Store()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    # ------------------------------------------------------------ helpers
    def _json(self, code: int, obj, extra_headers=None):
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        for k, v in (extra_headers or {}).items():
            self.send_header(k, str(v))
        self.end_headers()
        self.wfile.write(raw)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        return json.loads(self.rfile.read(n).decode("utf-8"))

    def _authorized(self) -> bool:
        if self.path.startswith("/__control"):
            return True
        got = self.headers.get("Authorization", "")
        if got.startswith("Bearer "):
            return got[7:] == "mock-token"
        if got.startswith("Basic "):
            try:
                raw = base64.b64decode(got[6:]).decode()
            except Exception:
                return False
            return raw in ("mock:mock", "robot:robot")
        return False

    def _maybe_fail(self) -> bool:
        with STORE.lock:
            if STORE.fail_next > 0:
                STORE.fail_next -= 1
                self._json(STORE.fail_status, {"message": "simulated throttle"},
                           {"Retry-After": STORE.retry_after})
                return True
        return False

    # ------------------------------------------------------------ routing
    def do_GET(self):
        if not self._authorized():
            return self._json(401, {"message": "Unauthorized"})
        u = urlparse(self.path)
        parts = [p for p in u.path.split("/") if p]
        q = parse_qs(u.query)
        with STORE.lock:
            STORE.calls += 1
        if self._maybe_fail():
            return
        # /cb/api/v3/...
        if parts[:3] != ["cb", "api", "v3"]:
            return self._json(404, {"message": "not found"})
        rest = parts[3:]
        if rest == ["projects"]:
            return self._json(200, {"projects": [{"id": 1, "name": "FW"}], "total": 1})
        if len(rest) == 3 and rest[0] == "trackers" and rest[2] == "fields":
            # 真实 CB 的行为：只返回引用（type 恒为 "FieldReference"），
            # 没有 valueModel / columns / mandatoryInStatuses。
            refs = [{"id": f["id"], "name": f["name"], "type": "FieldReference",
                     "trackerId": int(rest[1])} for f in STORE.fields()]
            return self._json(200, {"fields": refs})
        if len(rest) == 4 and rest[0] == "trackers" and rest[2] == "fields":
            fid = int(rest[3])
            fld = next((x for x in STORE.fields() if int(x["id"]) == fid), None)
            return self._json(200, fld) if fld else self._json(404, {"message": "no field"})
        if len(rest) == 3 and rest[0] == "trackers" and rest[2] == "items":
            page = int(q.get("page", ["1"])[0])
            size = int(q.get("pageSize", ["100"])[0])
            with STORE.lock:
                all_items = sorted(STORE.items.values(), key=lambda x: x["id"])
            start = (page - 1) * size
            return self._json(200, {"items": all_items[start:start + size],
                                    "page": page, "pageSize": size,
                                    "total": len(all_items)})
        if len(rest) == 2 and rest[0] == "trackers":
            return self._json(200, {"id": int(rest[1]), "name": "System Test"})
        if len(rest) == 2 and rest[0] == "items":
            item = STORE.items.get(int(rest[1]))
            return self._json(200, item) if item else self._json(404, {"message": "no item"})
        return self._json(404, {"message": f"no route GET {rest}"})

    def do_POST(self):
        u = urlparse(self.path)
        if u.path == "/__control":
            body = self._body()
            with STORE.lock:
                if body.get("reset"):
                    STORE.items.clear()
                    STORE.next_id = 5000
                    STORE.fail_next = 0
                if body.get("conflict_next"):
                    STORE.conflict_next = True
                if body.get("table_prop"):
                    STORE.table_prop = body["table_prop"]
                if "table_endpoint_only" in body:
                    STORE.table_endpoint_only = bool(body["table_endpoint_only"])
                if body.get("fail_next"):
                    STORE.fail_next = int(body["fail_next"])
                    STORE.fail_status = int(body.get("status", 429))
                    STORE.retry_after = int(body.get("retry_after", 1))
                touched = None
                if body.get("touch"):
                    for it in STORE.items.values():
                        for f in it["customFields"]:
                            if f["fieldId"] == 1001 and f["value"] == body["touch"]:
                                it["version"] += 1
                                it["name"] = it["name"] + " (edited in tool)"
                                it["description"] = it["description"].replace("<!--", "<!-- ", 1)
                                touched = it["id"]
            return self._json(200, {"ok": True, "touched": touched})
        if not self._authorized():
            return self._json(401, {"message": "Unauthorized"})
        if self._maybe_fail():
            return
        parts = [p for p in u.path.split("/") if p]
        if parts[:3] != ["cb", "api", "v3"]:
            return self._json(404, {"message": "not found"})
        rest = parts[3:]
        body = self._body()
        if len(rest) == 3 and rest[0] == "trackers" and rest[2] == "items":
            try:
                item = STORE.create(int(rest[1]), body)
            except ValueError as e:
                return self._json(400, {"message": str(e)})
            return self._json(201, item)
        if rest == ["associations"]:
            return self._json(201, {"id": 1})
        if rest and rest[0] == "trackers" and rest[-1] == "query":
            size = int(body.get("pageSize", 100))
            page = int(body.get("page", 1))
            all_items = sorted(STORE.items.values(), key=lambda x: x["id"])
            start = (page - 1) * size
            return self._json(200, {"items": all_items[start:start + size],
                                    "total": len(all_items)})
        return self._json(404, {"message": f"no route POST {rest}"})

    def do_PUT(self):
        if not self._authorized():
            return self._json(401, {"message": "Unauthorized"})
        if self._maybe_fail():
            return
        parts = [p for p in urlparse(self.path).path.split("/") if p]
        if parts[:3] != ["cb", "api", "v3"]:
            return self._json(404, {"message": "not found"})
        rest = parts[3:]
        body = self._body()
        if len(rest) >= 2 and rest[0] == "items":
            item = STORE.items.get(int(rest[1]))
            if not item:
                return self._json(404, {"message": "no item"})
            if STORE.conflict_next and not rest[2:]:
                with STORE.lock:
                    STORE.conflict_next = False
                    item["version"] += 1
                return self._json(409, {"message": "version conflict: item was modified"})
            # 表字段专用端点直接收行数组，body 是 list，没有 version 语义
            sent = body.get("version") if isinstance(body, dict) else None
            if sent is not None and int(sent) != item["version"]:
                return self._json(409, {"message":
                                        f"version conflict: current {item['version']}, sent {sent}"})
            try:
                if len(rest) == 5 and rest[2] == "fields" and rest[3] == "tables":
                    rows = STORE.check_rows(body, "")
                    _set_table(item, int(rest[4]), rows)
                elif len(rest) == 3 and rest[2] == "fields":
                    for f in body.get("fieldValues", []):
                        if int(f["fieldId"]) == STEP_FIELD_ID:
                            _set_table(item, STEP_FIELD_ID, STORE.table_rows(f))
                        else:
                            _set_cf(item, int(f["fieldId"]), f.get("value"))
                else:
                    for f in body.get("customFields", []):
                        if int(f["fieldId"]) == STEP_FIELD_ID:
                            if STORE.table_endpoint_only:
                                raise ValueError("Validation failed: table field can only be "
                                                 "written via /fields/tables/{id}")
                            _set_table(item, STEP_FIELD_ID, STORE.table_rows(f))
                        else:
                            if not f.get("type"):
                                raise ValueError("Validation failed: custom field "
                                                 f"{f['fieldId']} needs a 'type' value model")
                            _set_cf(item, int(f["fieldId"]), f.get("value"))
                    if "name" in body:
                        item["name"] = body["name"]
                    if "description" in body:
                        item["description"] = body["description"]
            except ValueError as e:
                return self._json(400, {"message": str(e)})
            with STORE.lock:
                item["version"] += 1
            return self._json(200, item)
        return self._json(404, {"message": f"no route PUT {rest}"})


def _set_table(item: dict, field_id: int, rows: list) -> None:
    for f in item["customFields"]:
        if f["fieldId"] == field_id:
            f.pop("value", None)
            f["values"] = rows
            return
    item["customFields"].append({"fieldId": field_id, "values": rows})


def _set_cf(item: dict, field_id: int, value) -> None:
    for f in item["customFields"]:
        if f["fieldId"] == field_id:
            f["value"] = value
            return
    item["customFields"].append({"fieldId": field_id, "value": value})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--strict", action="store_true", help="额外暴露一个未覆盖的必填字段")
    a = ap.parse_args()
    STORE.strict = a.strict
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), Handler)
    print(f"MOCK Codebeamer on http://127.0.0.1:{a.port}/cb/api  (user mock / mock)", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
