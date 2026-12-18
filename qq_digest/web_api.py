"""AstrBot 插件 Web API：只读浏览与导出，不提供任何写入接口。"""

from __future__ import annotations

from datetime import date, datetime, time
from typing import Any

from . import PLUGIN_NAME
from .admin import AdminError, DigestAdmin

PAGE_PREFIX = f"/{PLUGIN_NAME}/page"


def _error_response(exc: AdminError) -> Any:
    from astrbot.api.web import error_response

    return error_response(exc.message, status_code=exc.status_code)


def _ok_response(data: Any) -> Any:
    from astrbot.api.web import json_response

    return json_response({"status": "ok", "data": data})


def _day_bounds(admin: DigestAdmin, date_from: str, date_to: str) -> tuple[int | None, int | None]:
    def parse(value: str, *, end: bool) -> int | None:
        text = (value or "").strip()
        if not text:
            return None
        try:
            day = date.fromisoformat(text)
        except ValueError as exc:
            raise AdminError("日期格式应为 YYYY-MM-DD") from exc
        clock = time(23, 59, 59) if end else time(0, 0, 0)
        return int(datetime.combine(day, clock, tzinfo=admin.config.timezone).timestamp())

    return parse(date_from, end=False), parse(date_to, end=True)


def _read_export_scope(scope: str) -> str:
    value = (scope or "").strip().lower()
    if value not in ("digests", "full"):
        raise AdminError("导出范围只能是 digests 或 full")
    return value


class DigestWebAPI:
    def __init__(self, admin: DigestAdmin, logger: Any) -> None:
        self.admin = admin
        self.logger = logger

    async def overview(self) -> Any:
        try:
            data = self.admin.overview()
        except AdminError as exc:
            return _error_response(exc)
        except Exception:
            self.logger.exception("读取数据管理概览失败")
            return _error_response(AdminError("读取数据管理概览失败", 500))
        return _ok_response(data)

    async def digests(self) -> Any:
        from astrbot.api.web import request

        try:
            query = request.query
            date_from = str(query.get("date_from", "") or "")
            date_to = str(query.get("date_to", "") or "")
            start_ts, end_ts = _day_bounds(self.admin, date_from, date_to)
            data = self.admin.list_digests(
                page=query.get("page", "1"),
                page_size=query.get("page_size", "20"),
                date_from=date_from,
                date_to=date_to,
                status=str(query.get("status", "") or ""),
                keyword=str(query.get("keyword", "") or ""),
                start_ts=start_ts,
                end_ts=end_ts,
            )
        except AdminError as exc:
            return _error_response(exc)
        except Exception:
            self.logger.exception("读取摘要列表失败")
            return _error_response(AdminError("读取摘要列表失败", 500))
        return _ok_response(data)

    async def digest_detail(self, digest_id: str = "") -> Any:
        try:
            raw_id = str(digest_id or "")
            if not raw_id.isdigit():
                raise AdminError("摘要编号无效", 404)
            data = self.admin.get_digest(int(raw_id))
        except AdminError as exc:
            return _error_response(exc)
        except Exception:
            self.logger.exception("读取摘要详情失败")
            return _error_response(AdminError("读取摘要详情失败", 500))
        return _ok_response(data)

    async def item_originals(self, digest_id: str = "", item_index: str = "") -> Any:
        try:
            raw_id = str(digest_id or "")
            raw_index = str(item_index or "")
            if not raw_id.isdigit():
                raise AdminError("摘要编号无效", 404)
            if not raw_index.isdigit():
                raise AdminError("条目编号无效", 404)
            data = self.admin.get_item_originals(int(raw_id), int(raw_index))
        except AdminError as exc:
            return _error_response(exc)
        except Exception:
            self.logger.exception("读取条目原文失败")
            return _error_response(AdminError("读取条目原文失败", 500))
        return _ok_response(data)

    async def export(self) -> Any:
        from astrbot.api.web import request, stream_response

        try:
            scope = _read_export_scope(str(request.query.get("scope", "digests") or "digests"))
            result = self.admin.export_archive(scope)
        except AdminError as exc:
            return _error_response(exc)
        except Exception:
            self.logger.exception("生成数据备份失败")
            return _error_response(AdminError("生成数据备份失败", 500))
        filename = result["filename"]
        headers = {
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        }
        return stream_response(
            iter([result["data"]]),
            content_type="application/zip",
            headers=headers,
        )


def register_web_api(context: Any, admin: DigestAdmin, logger: Any) -> bool:
    register = getattr(context, "register_web_api", None)
    if not callable(register):
        logger.warning("当前 AstrBot 不支持插件 Web API，数据管理页面将不可用")
        return False
    api = DigestWebAPI(admin, logger)
    routes = [
        ("overview", api.overview, "读取 QQ 摘要数据概览"),
        ("digests", api.digests, "分页浏览和筛选 QQ 摘要"),
        ("digests/<digest_id>", api.digest_detail, "读取一条 QQ 摘要及其条目"),
        (
            "digests/<digest_id>/items/<item_index>/originals",
            api.item_originals,
            "读取某一条目关联的原文",
        ),
        ("export", api.export, "下载 QQ 摘要数据备份 ZIP"),
    ]
    for suffix, handler, description in routes:
        register(f"{PAGE_PREFIX}/{suffix}", handler, ["GET"], description)
    logger.info("QQ 摘要只读数据管理页面已注册：%d 个只读接口", len(routes))
    return True
