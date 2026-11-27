"""Codebeamer REST v3 客户端：只依赖标准库，带重试、限流、审计。

设计上的几条硬约束：
  1. 写操作默认关闭（dry_run=True）。dry-run 仍会读，方便你先看 diff。
  2. 429 按 Retry-After 退避，不硬撞；Codebeamer 有 apiThrottling 配置，
     批量同步一定会遇到，这是常态而非异常。
  3. 409（版本冲突）不重试、不吞掉，直接抛出来交给上层标记「工具侧已改」。
     盲目重试会把评审人的编辑覆盖掉，这是整条链路最不能犯的错。
  4. 每次调用写一行审计日志（方法、路径、状态、耗时、请求体摘要），
     用于事后回答「这条记录是哪次同步改的」。
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import random
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from dotenv import load_dotenv
load_dotenv()

RETRY_STATUS = {429, 500, 502, 503, 504}
WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


class CBError(Exception):
    def __init__(self, status: int, message: str, url: str = "", body: Any = None):
        super().__init__(f"HTTP {status} {message} ({url})")
        self.status = status
        self.message = message
        self.url = url
        self.body = body

    def is_conflict(self) -> bool:
        return self.status in (409, 412)

    def is_auth(self) -> bool:
        return self.status in (401, 403)

    def is_validation(self) -> bool:
        """400/422 是「载荷形状或取值不被接受」，换形状重试有意义；其余不要乱试。"""
        return self.status in (400, 422)


@dataclass
class CBConfig:
    base_url: str
    username: str = ""
    password: str = ""
    token: str = ""
    verify_ssl: bool = True
    ca_bundle: str = ""            # 自签名场景：指向 PEM，用校验模式信任它
    timeout: float = 60.0
    max_retries: int = 5
    min_interval: float = 0.2      # 两次请求之间的最小间隔（秒）
    page_size: int = 100
    user_agent: str = "robot2cb/0.2 (+codebeamer sync)"

    @classmethod
    def from_env(cls, **overrides) -> "CBConfig":
        env = os.environ
        cfg = cls(
            base_url=env.get("CB_URL", "").rstrip("/"),
            username=env.get("CB_USER", ""),
            password=env.get("CB_PASSWORD", ""),
            token=env.get("CB_TOKEN", ""),
            verify_ssl=env.get("CB_INSECURE", "").lower() not in ("1", "true", "yes"),
            ca_bundle=env.get("CB_CA_BUNDLE", ""),
            timeout=float(env.get("CB_TIMEOUT", "60")),
            max_retries=int(env.get("CB_MAX_RETRIES", "5")),
            min_interval=float(env.get("CB_MIN_INTERVAL", "0.2")),
        )
        for k, v in overrides.items():
            if v is not None and hasattr(cfg, k):
                setattr(cfg, k, v)
        return cfg


@dataclass
class Stats:
    requests: int = 0
    retries: int = 0
    throttled: int = 0
    written: int = 0
    failed: int = 0
    seconds: float = 0.0

    def as_dict(self) -> dict:
        return {"requests": self.requests, "retries": self.retries,
                "throttled": self.throttled, "writes": self.written,
                "failed": self.failed, "seconds": round(self.seconds, 1)}


class CodebeamerClient:
    """最小可用的 CB v3 客户端。只实现本管线需要的六七个端点。"""

    def __init__(self, config: CBConfig, dry_run: bool = True,
                 audit_path: Optional[Path] = None):
        if not config.base_url:
            raise ValueError("缺少 Codebeamer 地址（CB_URL 或 --url）")
        self.cfg = config
        self.dry_run = dry_run
        self.audit_path = Path(audit_path) if audit_path else None
        self.stats = Stats()
        self._last_call = 0.0
        self._opener = self._build_opener()
        self._t0 = time.time()

    # ---------------------------------------------------------------- 基础
    def _build_opener(self):
        if self.cfg.ca_bundle:
            # 自签名：仍然完整校验，只是把服务端证书当作信任锚
            ctx = ssl.create_default_context(cafile=self.cfg.ca_bundle)
        elif self.cfg.verify_ssl:
            ctx = ssl.create_default_context()
        else:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        return urllib.request.build_opener(urllib.request.HTTPSHandler(context=ctx))

    def _auth_header(self) -> str:
        if self.cfg.token:
            return f"Bearer {self.cfg.token}"
        if self.cfg.username:
            raw = f"{self.cfg.username}:{self.cfg.password}".encode("utf-8")
            return "Basic " + base64.b64encode(raw).decode("ascii")
        return ""

    def _throttle(self):
        gap = self.cfg.min_interval - (time.time() - self._last_call)
        if gap > 0:
            time.sleep(gap)
        self._last_call = time.time()

    def _audit(self, method: str, path: str, status: int, ms: int,
               attempt: int, note: Dict[str, Any] = None):
        if not self.audit_path:
            return
        self.audit_path.parent.mkdir(parents=True, exist_ok=True)
        rec = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
               "method": method, "path": path, "status": status,
               "ms": ms, "attempt": attempt, "dry_run": self.dry_run}
        if note:
            rec.update(note)
        with self.audit_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def _request(self, method: str, path: str, body: Any = None,
                 params: Dict[str, Any] = None, ok=(200, 201, 204)) -> Any:
        url = self.cfg.base_url + path
        if params:
            url += "?" + urllib.parse.urlencode({k: v for k, v in params.items()
                                                 if v is not None})
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers = {"Accept": "application/json", "User-Agent": self.cfg.user_agent}
        if data is not None:
            headers["Content-Type"] = "application/json"
        auth = self._auth_header()
        if auth:
            headers["Authorization"] = auth

        if self.dry_run and method in WRITE_METHODS:
            digest = hashlib.sha256(data or b"").hexdigest()[:12]
            self._audit(method, path, 0, 0, 0, {"note": "dry-run, not sent", "body": digest})
            return {"_dry_run": True, "method": method, "path": path, "body": body}

        last_err = None
        for attempt in range(self.cfg.max_retries + 1):
            self._throttle()
            started = time.time()
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                with self._opener.open(req, timeout=self.cfg.timeout) as resp:
                    raw = resp.read()
                    self.stats.requests += 1
                    if method in WRITE_METHODS:
                        self.stats.written += 1
                    self._audit(method, path, resp.status,
                                int((time.time() - started) * 1000), attempt)
                    return json.loads(raw.decode("utf-8")) if raw.strip() else {}
            except urllib.error.HTTPError as e:
                self.stats.requests += 1
                raw = e.read()
                status = e.code
                self._audit(method, path, status,
                            int((time.time() - started) * 1000), attempt,
                            {"error": raw[:300].decode("utf-8", "replace")})
                if status in RETRY_STATUS and attempt < self.cfg.max_retries:
                    self.stats.retries += 1
                    if status == 429:
                        self.stats.throttled += 1
                    wait = self._retry_after(e.headers, attempt)
                    time.sleep(wait)
                    last_err = CBError(status, "retryable", url, raw[:500])
                    continue
                self.stats.failed += 1
                raise CBError(status, _short(raw), url, _maybe_json(raw))
            except urllib.error.URLError as e:
                self.stats.requests += 1
                reason = e.reason
                tls_fault = isinstance(reason, ssl.SSLError) or isinstance(reason, ssl.CertificateError)
                self._audit(method, path, -1, int((time.time() - started) * 1000),
                            attempt, {"error": str(reason)})
                if tls_fault:
                    # 证书问题重试多少次都一样，立刻失败并说清楚怎么办
                    self.stats.failed += 1
                    raise CBError(0, _tls_hint(reason, self.cfg), url)
                if attempt < self.cfg.max_retries:
                    self.stats.retries += 1
                    time.sleep(min(2 ** attempt, 20) + random.uniform(0, 0.5))
                    last_err = e
                    continue
                self.stats.failed += 1
                raise CBError(0, f"连接失败: {e.reason}", url)
        raise last_err or CBError(0, "重试耗尽", url)

    @staticmethod
    def _retry_after(headers, attempt: int) -> float:
        raw = (headers or {}).get("Retry-After")
        if raw:
            try:
                return min(float(raw), 120.0)
            except ValueError:
                pass
        return min(2 ** attempt, 30) + random.uniform(0, 0.5)

    # ---------------------------------------------------------------- 读
    def get_tracker(self, tracker_id: int) -> dict:
        return self._request("GET", f"/v3/trackers/{tracker_id}")

    def get_tracker_fields(self, tracker_id: int) -> List[dict]:
        data = self._request("GET", f"/v3/trackers/{tracker_id}/fields")
        if isinstance(data, list):
            return data
        for key in ("fields", "trackerFields", "items"):
            if isinstance(data.get(key), list):
                return data[key]
        return []

    def get_tracker_field(self, tracker_id: int, field_id: int) -> dict:
        """单个字段的完整定义。

        /fields 只返回 FieldReference（id / name / type="FieldReference"），
        拿不到 valueModel、columns、mandatoryInStatuses —— 必须逐个再查一次。
        """
        data = self._request("GET", f"/v3/trackers/{tracker_id}/fields/{field_id}")
        return data if isinstance(data, dict) else {}

    def get_item(self, item_id: int) -> dict:
        return self._request("GET", f"/v3/items/{item_id}")

    def list_items(self, tracker_id: int, limit: int = 20000) -> List[dict]:
        """整表拉取。比 cbQL 稳妥：不用拼接查询串，也不会漏掉特殊字符。"""
        out: List[dict] = []
        page = 1
        while len(out) < limit:
            params = {"page": page, "pageSize": self.cfg.page_size, "queryString": f"tracker.id={tracker_id}"}
            try:
                data = self._request("GET", f"/v3/items/query", params=params)
            except CBError as e:
                print(f"CBError encountered: {e}")
                if e.status not in (404, 405):
                    raise
                data = self._request("POST", f"/v3/trackers/{tracker_id}/items/query",
                                     body=params)
            items = data if isinstance(data, list) else (
                data.get("items") or data.get("itemRefs") or [])
            if not items:
                break
            out.extend(items)
            total = data.get("total") if isinstance(data, dict) else None
            if total is not None and len(out) >= total:
                break
            if len(items) < self.cfg.page_size:
                break
            page += 1
        return out[:limit]

    # ---------------------------------------------------------------- 写
    def create_item(self, tracker_id: int, payload: dict) -> dict:
        return self._request("POST", f"/v3/trackers/{tracker_id}/items", body=payload)

    def update_item(self, item_id: int, payload: dict, version: Optional[int] = None) -> dict:
        """整条更新。带上 version 才会触发 409，这是「不覆盖别人编辑」的机制本身。"""
        body = dict(payload)
        body["id"] = item_id
        if version is not None:
            body["version"] = version
        return self._request("PUT", f"/v3/items/{item_id}", body=body)

    def update_fields(self, item_id: int, field_values: List[dict],
                      version: Optional[int] = None) -> dict:
        """只改指定字段。部分 CB 版本不支持，故保留整条更新作为主路径。"""
        body: Dict[str, Any] = {"fieldValues": field_values}
        if version is not None:
            body["version"] = version
        return self._request("PUT", f"/v3/items/{item_id}/fields", body=body)

    def update_table_field(self, item_id: int, table_field_id: int,
                           rows: List[List[dict]], version: Optional[int] = None) -> dict:
        """写表字段的专用端点。body 就是行数组本身（CB 文档：table 直接用
        FieldValue 数组，不需要 TrackerItemTableRowFieldValue 外壳）。

        不带 version：该端点没有 409 语义，防覆盖靠前面的整条更新。
        """
        return self._request("PUT",
                             f"/v3/items/{item_id}/fields/tables/{table_field_id}",
                             body=rows)

    def create_association(self, payload: dict) -> dict:
        return self._request("POST", f"/v3/associations", body=payload)

    # ---------------------------------------------------------------- 工具
    def probe(self) -> dict:
        """连通性与权限自检：能读 tracker 就说明地址、凭据、项目权限都对。"""
        data = self._request("GET", "/v3/projects", params={"page": 1, "pageSize": 1})
        return {"projects_visible": bool(data)}


def _tls_hint(err, cfg) -> str:
    """把 OpenSSL 的原文翻译成下一步动作。"""
    msg = str(getattr(err, "verify_message", "") or err).rstrip(". ")
    base = f"TLS 握手/校验失败：{msg}。 "
    if "self-signed" in msg or "unable to get local issuer" in msg:
        return base + (
            "服务端用的是自签名证书，不在 Python 信任库里。"
            "推荐：python3 tools/cb_ssl_probe.py --export out_cb/cb-ca.pem "
            "导出证书，再 export CB_CA_BUNDLE=out_cb/cb-ca.pem。"
            "临时绕过：export CB_INSECURE=1（会关闭校验，仅限内网调试）。")
    if "mismatch" in msg or "not valid for" in msg:
        return base + (
            f"证书的名字与连接地址 {cfg.base_url} 对不上（SAN 不含该主机/IP）。"
            "换成证书里 SAN 列出的主机名访问，或让运维重签包含该 IP 的证书；"
            "两者都难做到时，只能用 CB_INSECURE=1。")
    if "expired" in msg:
        return base + "证书已过期，需要服务端续期后再同步。"
    return base + "可用 python3 tools/cb_ssl_probe.py 诊断证书链。"


def _short(raw: bytes) -> str:
    text = raw.decode("utf-8", "replace").strip()
    try:
        obj = json.loads(text)
        for key in ("message", "error", "userMessage"):
            if isinstance(obj, dict) and obj.get(key):
                return str(obj[key])[:300]
    except Exception:
        pass
    return text[:300] or "(empty body)"


def _maybe_json(raw: bytes):
    try:
        return json.loads(raw.decode("utf-8"))
    except Exception:
        return raw.decode("utf-8", "replace")[:1000]
