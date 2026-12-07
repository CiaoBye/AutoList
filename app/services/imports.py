"""Playlist import parsing and normalization."""
from __future__ import annotations
import base64
import json
import zipfile
from io import BytesIO
from typing import Any
from fastapi import HTTPException
from openpyxl import load_workbook
from ..domain.titles import normalized_title_key
from ..list_sources import PlaylistSourceFetcher, parse_csv_items
from ..schemas import MAX_IMPORT_ROWS, ImportPayload
from ..security import safe_error
from ..util import first_value
MAX_XLSX_UNCOMPRESSED, MAX_XLSX_ENTRIES, MAX_JSON_PAYLOAD_BYTES = 200 * 1024 * 1024, 5000, 10 * 1024 * 1024
def _check_xlsx_bomb(content: bytes) -> None:
    try:
        with zipfile.ZipFile(BytesIO(content)) as archive:
            entries = archive.infolist()
            if len(entries) > MAX_XLSX_ENTRIES:
                raise HTTPException(413, "xlsx 内部条目过多")
            if sum(info.file_size for info in entries) > MAX_XLSX_UNCOMPRESSED:
                raise HTTPException(413, "xlsx 解压后数据过大")
    except HTTPException:
        raise
    except zipfile.BadZipFile as exc:
        raise HTTPException(422, "无法读取 xlsx：不是有效的压缩包") from exc
def parse_xlsx(encoded: str) -> tuple[str | None, list[dict[str, Any]]]:
    try:
        content = base64.b64decode(encoded, validate=True)
        _check_xlsx_bomb(content)
        workbook = load_workbook(BytesIO(content), read_only=True, data_only=True)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(422, f"无法读取 xlsx：{safe_error(exc)}") from exc
    try:
        sheet = workbook.active
        if not (first_row := next(sheet.iter_rows(min_row=1, max_row=1), None)):
            raise HTTPException(422, "xlsx 为空，请确认文件包含表头和影片数据")
        headers = [str(c.value or "").strip() for c in first_row]
        if not {"总排名", "IMDb ID", "英文/原片名", "年份", "中文译名"}.issubset(headers):
            raise HTTPException(422, "xlsx 缺少必需列：总排名、IMDb ID、英文/原片名、年份、中文译名")
        pos = {h: i for i, h in enumerate(headers)}
        items: list[dict[str, Any]] = []
        for idx, row in enumerate(sheet.iter_rows(min_row=2, values_only=True), start=2):
            if idx > MAX_IMPORT_ROWS:
                raise HTTPException(413, f"xlsx 行数超过上限（{MAX_IMPORT_ROWS} 行）")
            if not (title := row[pos["英文/原片名"]]):
                continue
            year = row[pos["年份"]]
            items.append({"rank_no": row[pos["总排名"]], "imdb_id": row[pos["IMDb ID"]], "original_title": str(title).strip(), "year": int(year) if str(year or "").isdigit() else None, "chinese_title": row[pos["中文译名"]]})
        return sheet.title, items
    finally:
        workbook.close()
def parse_json(data: dict[str, Any] | list[dict[str, Any]]) -> tuple[str | None, list[dict[str, Any]]]:
    if len(json.dumps(data, ensure_ascii=False).encode("utf-8")) > MAX_JSON_PAYLOAD_BYTES:
        raise HTTPException(413, "JSON 片单数据过大")
    source = data if isinstance(data, dict) else {"films": data}
    films = source.get("films") or source.get("items") or []
    if not isinstance(films, list):
        raise HTTPException(422, "JSON 必须包含 films 或 items 数组")
    if len(films) > MAX_IMPORT_ROWS:
        raise HTTPException(413, f"JSON 条目数超过上限（{MAX_IMPORT_ROWS} 条）")
    items: list[dict[str, Any]] = []
    for idx, film in enumerate(films, start=1):
        if not isinstance(film, dict) or not (title := first_value(film, ("original_title", "title", "english_title", "英文/原片名"))):
            continue
        year = first_value(film, ("year", "年份"))
        items.append({
            "rank_no": first_value(film, ("rank_no", "rank", "总排名"), idx),
            "imdb_id": first_value(film, ("imdb_id", "imdbId", "imdb", "IMDb ID")),
            "original_title": str(title).strip(), "year": int(year) if str(year or "").isdigit() else None,
            "chinese_title": first_value(film, ("chinese_title", "cn_title", "中文译名")),
            "tmdb_id": first_value(film, ("tmdb_id", "tmdbId", "tmdb")),
        })
    return source.get("listName") or source.get("name"), items
def normalize_import_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result, seen = [], set()
    for item in items:
        if not (title := str(item.get("original_title") or "").strip()):
            continue
        imdb_id = str(item.get("imdb_id") or "").strip() or None
        tmdb_id = int(r) if str(r := item.get("tmdb_id") or "").isdigit() else None
        year = int(y) if str(y := item.get("year") or "").isdigit() else None
        key = f"tmdb:{tmdb_id}" if tmdb_id else (f"imdb:{imdb_id.lower()}" if imdb_id else f"title:{normalized_title_key(title)}:{year or ''}")
        if key in seen:
            continue
        seen.add(key)
        result.append({"rank_no": len(result) + 1, "imdb_id": imdb_id, "original_title": title, "year": year, "chinese_title": item.get("chinese_title"), "tmdb_id": tmdb_id, "source_ref": str(item.get("source_ref") or "").strip() or None})
    return result
async def resolve_import(payload: ImportPayload) -> tuple[str | None, list[dict[str, Any]], dict[str, Any]]:
    if payload.source_url:
        src = await PlaylistSourceFetcher().fetch(payload.source_url, payload.limit)
        return src.get("source_name"), normalize_import_items(src.get("items", [])), src
    kind, (name, items) = ("xlsx", parse_xlsx(payload.xlsx_base64)) if payload.xlsx_base64 else (("csv", parse_csv_items(payload.csv_text)) if payload.csv_text else ("json", parse_json(payload.json_data or {})))
    return name, normalize_import_items(items), {"source_type": kind, "source_url": None, "source_name": name}
