"""Curated Google Fonts (OFL) cloud catalog with safe, cached server-side fetching."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import threading
import time
from typing import Dict, Iterable, List, Optional, Tuple
from urllib.parse import quote, urlparse
import urllib.request

from fastapi import HTTPException
from fontTools.ttLib import TTFont

from ..vf_family import WEIGHT_PRESETS, instantiate_variable_font


ALLOWED_HOSTS = frozenset({'raw.githubusercontent.com'})
METADATA_URL = 'https://fonts.google.com/metadata/fonts'
METADATA_ALLOWED_HOSTS = frozenset({'fonts.google.com'})
FULL_CATALOG_CACHE_FILE = 'google_fonts_full.json'
FULL_CATALOG_TTL_SECONDS = 7 * 24 * 3600  # 7 days: hit Google at most once per week across all users
FULL_ID_PREFIX = 'gf:'
MAX_CLOUD_FONT_BYTES = 40 * 1024 * 1024  # 40 MiB hard cap per curated font
MAX_METADATA_BYTES = 8 * 1024 * 1024
DOWNLOAD_TIMEOUT_SECONDS = 60
CHUNK_SIZE = 256 * 1024
SFNT_MAGICS = (b'\x00\x01\x00\x00', b'OTTO', b'true', b'ttcf')
CACHE_DIR_NAME = '_cloud_cache'
_CJK_SUBSETS = frozenset({'chinese-traditional', 'chinese-simplified', 'chinese-hongkong', 'japanese', 'korean'})
_SAFE_SLUG_RE = re.compile(r'^[a-z0-9]+$')


@dataclass(frozen=True)
class CloudFontEntry:
    """One verified Google Fonts (OFL) entry served from GitHub raw."""

    id: str
    family: str
    category: str  # 'mono' | 'cjk-sc' | 'cjk-tc' | 'latin'
    filename: str
    url: str
    variable: bool
    size_mb: float
    roles: Tuple[str, ...]  # subset of ('source', 'fallback', 'vf-fallback')
    license: str = 'OFL-1.1'
    note: str = ''


CLOUD_FONTS: Tuple[CloudFontEntry, ...] = (
    # Programming / Monospace (prioritized)
    CloudFontEntry(
        id='jetbrains-mono-vf',
        family='JetBrains Mono',
        category='mono',
        filename='JetBrainsMono[wght].ttf',
        url='https://raw.githubusercontent.com/google/fonts/main/ofl/jetbrainsmono/JetBrainsMono%5Bwght%5D.ttf',
        variable=True,
        size_mb=0.18,
        roles=('source',),
        note='100–800',
    ),
    CloudFontEntry(
        id='fira-code-vf',
        family='Fira Code',
        category='mono',
        filename='FiraCode[wght].ttf',
        url='https://raw.githubusercontent.com/google/fonts/main/ofl/firacode/FiraCode%5Bwght%5D.ttf',
        variable=True,
        size_mb=0.25,
        roles=('source',),
        note='300–700',
    ),
    CloudFontEntry(
        id='source-code-pro-vf',
        family='Source Code Pro',
        category='mono',
        filename='SourceCodePro[wght].ttf',
        url='https://raw.githubusercontent.com/google/fonts/main/ofl/sourcecodepro/SourceCodePro%5Bwght%5D.ttf',
        variable=True,
        size_mb=0.20,
        roles=('source',),
        note='200–900',
    ),
    CloudFontEntry(
        id='ibm-plex-mono-reg',
        family='IBM Plex Mono',
        category='mono',
        filename='IBMPlexMono-Regular.ttf',
        url='https://raw.githubusercontent.com/google/fonts/main/ofl/ibmplexmono/IBMPlexMono-Regular.ttf',
        variable=False,
        size_mb=0.13,
        roles=('source',),
        note='Regular',
    ),
    # CJK Simplified (primary conversion sources)
    CloudFontEntry(
        id='noto-sans-sc-vf',
        family='Noto Sans SC',
        category='cjk-sc',
        filename='NotoSansSC[wght].ttf',
        url='https://raw.githubusercontent.com/google/fonts/main/ofl/notosanssc/NotoSansSC%5Bwght%5D.ttf',
        variable=True,
        size_mb=16.95,
        roles=('source', 'fallback'),
        note='黑體 · 100–900',
    ),
    CloudFontEntry(
        id='noto-serif-sc-vf',
        family='Noto Serif SC',
        category='cjk-sc',
        filename='NotoSerifSC[wght].ttf',
        url='https://raw.githubusercontent.com/google/fonts/main/ofl/notoserifsc/NotoSerifSC%5Bwght%5D.ttf',
        variable=True,
        size_mb=23.96,
        roles=('source', 'fallback'),
        note='明體 · 200–900',
    ),
    CloudFontEntry(
        id='zcool-xiaowei',
        family='ZCOOL XiaoWei',
        category='cjk-sc',
        filename='ZCOOLXiaoWei-Regular.ttf',
        url='https://raw.githubusercontent.com/google/fonts/main/ofl/zcoolxiaowei/ZCOOLXiaoWei-Regular.ttf',
        variable=False,
        size_mb=6.02,
        roles=('source',),
        note='站酷小薇',
    ),
    CloudFontEntry(
        id='zcool-qingke-huangyou',
        family='ZCOOL QingKe HuangYou',
        category='cjk-sc',
        filename='ZCOOLQingKeHuangYou-Regular.ttf',
        url='https://raw.githubusercontent.com/google/fonts/main/ofl/zcoolqingkehuangyou/ZCOOLQingKeHuangYou-Regular.ttf',
        variable=False,
        size_mb=7.94,
        roles=('source',),
        note='站酷慶科黃油體',
    ),
    CloudFontEntry(
        id='ma-shan-zheng',
        family='Ma Shan Zheng',
        category='cjk-sc',
        filename='MaShanZheng-Regular.ttf',
        url='https://raw.githubusercontent.com/google/fonts/main/ofl/mashanzheng/MaShanZheng-Regular.ttf',
        variable=False,
        size_mb=5.59,
        roles=('source',),
        note='毛筆楷書',
    ),
    CloudFontEntry(
        id='long-cang',
        family='Long Cang',
        category='cjk-sc',
        filename='LongCang-Regular.ttf',
        url='https://raw.githubusercontent.com/google/fonts/main/ofl/longcang/LongCang-Regular.ttf',
        variable=False,
        size_mb=4.92,
        roles=('source',),
        note='手寫行草',
    ),
    CloudFontEntry(
        id='zhi-mang-xing',
        family='Zhi Mang Xing',
        category='cjk-sc',
        filename='ZhiMangXing-Regular.ttf',
        url='https://raw.githubusercontent.com/google/fonts/main/ofl/zhimangxing/ZhiMangXing-Regular.ttf',
        variable=False,
        size_mb=3.88,
        roles=('source',),
        note='行書',
    ),
    # CJK Traditional (fallbacks, VF multi-weight fallbacks, rotate90, webfont)
    CloudFontEntry(
        id='noto-sans-tc-vf',
        family='Noto Sans TC',
        category='cjk-tc',
        filename='NotoSansTC[wght].ttf',
        url='https://raw.githubusercontent.com/google/fonts/main/ofl/notosanstc/NotoSansTC%5Bwght%5D.ttf',
        variable=True,
        size_mb=11.39,
        roles=('source', 'fallback', 'vf-fallback'),
        note='思源黑體 TC · 100–900',
    ),
    CloudFontEntry(
        id='noto-serif-tc-vf',
        family='Noto Serif TC',
        category='cjk-tc',
        filename='NotoSerifTC[wght].ttf',
        url='https://raw.githubusercontent.com/google/fonts/main/ofl/notoseriftc/NotoSerifTC%5Bwght%5D.ttf',
        variable=True,
        size_mb=16.07,
        roles=('source', 'fallback', 'vf-fallback'),
        note='思源宋體 TC · 200–900',
    ),
    CloudFontEntry(
        id='noto-sans-hk-vf',
        family='Noto Sans HK',
        category='cjk-tc',
        filename='NotoSansHK[wght].ttf',
        url='https://raw.githubusercontent.com/google/fonts/main/ofl/notosanshk/NotoSansHK%5Bwght%5D.ttf',
        variable=True,
        size_mb=11.35,
        roles=('source', 'fallback', 'vf-fallback'),
        note='思源黑體 HK · 100–900',
    ),
    CloudFontEntry(
        id='lxgw-wenkai-tc',
        family='LXGW WenKai TC',
        category='cjk-tc',
        filename='LXGWWenKaiTC-Regular.ttf',
        url='https://raw.githubusercontent.com/google/fonts/main/ofl/lxgwwenkaitc/LXGWWenKaiTC-Regular.ttf',
        variable=False,
        size_mb=12.50,
        roles=('source', 'fallback'),
        note='霞鶩文楷 TC',
    ),
    CloudFontEntry(
        id='lxgw-wenkai-mono-tc',
        family='LXGW WenKai Mono TC',
        category='cjk-tc',
        filename='LXGWWenKaiMonoTC-Regular.ttf',
        url='https://raw.githubusercontent.com/google/fonts/main/ofl/lxgwwenkaimonotc/LXGWWenKaiMonoTC-Regular.ttf',
        variable=False,
        size_mb=12.52,
        roles=('source', 'fallback'),
        note='霞鶩文楷等寬 TC',
    ),
    CloudFontEntry(
        id='iansui',
        family='Iansui',
        category='cjk-tc',
        filename='Iansui-Regular.ttf',
        url='https://raw.githubusercontent.com/google/fonts/main/ofl/iansui/Iansui-Regular.ttf',
        variable=False,
        size_mb=8.98,
        roles=('source', 'fallback'),
        note='芫荽硬筆楷書',
    ),
    CloudFontEntry(
        id='klee-one',
        family='Klee One',
        category='cjk-tc',
        filename='KleeOne-Regular.ttf',
        url='https://raw.githubusercontent.com/google/fonts/main/ofl/kleeone/KleeOne-Regular.ttf',
        variable=False,
        size_mb=8.32,
        roles=('source', 'fallback'),
        note='教科書體',
    ),
    CloudFontEntry(
        id='chocolate-classical-sans',
        family='Chocolate Classical Sans',
        category='cjk-tc',
        filename='ChocolateClassicalSans-Regular.ttf',
        url='https://raw.githubusercontent.com/google/fonts/main/ofl/chocolateclassicalsans/ChocolateClassicalSans-Regular.ttf',
        variable=False,
        size_mb=11.62,
        roles=('source', 'fallback'),
        note='巧克力黑體',
    ),
    # Latin UI / Sans
    CloudFontEntry(
        id='inter-vf',
        family='Inter',
        category='latin',
        filename='Inter[opsz,wght].ttf',
        url='https://raw.githubusercontent.com/google/fonts/main/ofl/inter/Inter%5Bopsz%2Cwght%5D.ttf',
        variable=True,
        size_mb=0.84,
        roles=('source',),
        note='100–900',
    ),
)

CLOUD_FONT_MAP: Dict[str, CloudFontEntry] = {entry.id: entry for entry in CLOUD_FONTS}


class _AllowlistedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Reject redirects pointing outside ALLOWED_HOSTS or non-HTTPS schemes."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = urlparse(newurl)
        if parsed.scheme != 'https' or parsed.hostname not in ALLOWED_HOSTS:
            raise ValueError(f'拒絕重新導向至未授權網域：{parsed.hostname}')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _validate_url(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme != 'https' or parsed.hostname not in ALLOWED_HOSTS:
        raise ValueError(f'未授權的雲端字型來源：{url}')


def _is_valid_font_file(path: Path) -> bool:
    try:
        if not path.is_file() or path.stat().st_size < 16:
            return False
        with path.open('rb') as fp:
            magic = fp.read(4)
        return magic in SFNT_MAGICS
    except OSError:
        return False


def _detect_wght_axes(font_path: Path) -> Tuple[Dict[str, float], Optional[Tuple[float, float]]]:
    with TTFont(str(font_path)) as font:
        if 'fvar' not in font:
            return {}, None
        axes = {axis.axisTag: float(axis.defaultValue) for axis in font['fvar'].axes}
        wght_bounds = None
        for axis in font['fvar'].axes:
            if axis.axisTag == 'wght':
                wght_bounds = (float(axis.minValue), float(axis.maxValue))
                break
        return axes, wght_bounds


def _weight_label(weight_value: int) -> str:
    for name, val, _ in WEIGHT_PRESETS:
        if val == weight_value:
            return name
    return f'W{weight_value}'


class _MetadataRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Reject metadata redirects outside METADATA_ALLOWED_HOSTS or non-HTTPS schemes."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = urlparse(newurl)
        if parsed.scheme != 'https' or parsed.hostname not in METADATA_ALLOWED_HOSTS:
            raise ValueError(f'拒絕重新導向至未授權網域：{parsed.hostname}')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _family_slug(family: str) -> str:
    return re.sub(r'[^a-z0-9]+', '', family.lower())


def _family_pascal(family: str) -> str:
    return re.sub(r'[^A-Za-z0-9]+', '', family)


def _map_google_category(raw_category: str, subsets: Iterable[str]) -> str:
    subset_set = set(subsets or ())
    if 'chinese-traditional' in subset_set or 'chinese-hongkong' in subset_set:
        return 'cjk-tc'
    if 'chinese-simplified' in subset_set:
        return 'cjk-sc'
    if (raw_category or '').lower() == 'monospace':
        return 'mono'
    return 'latin'


def _candidate_github_urls(family: str, axes: List[str], variable: bool) -> List[str]:
    slug = _family_slug(family)
    pascal = _family_pascal(family)
    if not slug or not _SAFE_SLUG_RE.fullmatch(slug) or not pascal:
        return []
    filenames: List[str] = []
    if variable and axes:
        # Google Fonts GitHub filenames list non-italic variation axes sorted alphabetically
        axis_tags = sorted(set(tag for tag in axes if tag and tag.isalpha()))
        if axis_tags:
            joined = ','.join(axis_tags)
            filenames.append(f'{pascal}[{joined}].ttf')
        if 'wght' in axis_tags:
            filenames.append(f'{pascal}[wght].ttf')
    filenames.append(f'{pascal}-Regular.ttf')
    urls: List[str] = []
    for lic in ('ofl', 'apache', 'ufl'):
        for fname in filenames:
            urls.append(f'https://raw.githubusercontent.com/google/fonts/main/{lic}/{slug}/{quote(fname, safe="")}')
    return urls


class CloudFontManager:
    """Thread-safe cache and materializer for the curated + optional full Google Fonts catalog."""

    def __init__(self, storage_dir: Path, enable_full_catalog: bool = True) -> None:
        self.cache_dir = (storage_dir / CACHE_DIR_NAME).resolve()
        self.enable_full_catalog = enable_full_catalog
        self._guard_lock = threading.Lock()
        self._full_lock = threading.Lock()
        self._font_locks: Dict[str, threading.Lock] = {}
        self._full_entries_mem: Optional[Dict[str, dict]] = None
        self._full_loaded_at: float = 0.0

    def _full_cache_path(self) -> Path:
        return self.cache_dir / FULL_CATALOG_CACHE_FILE

    def is_full_catalog_cached(self) -> bool:
        path = self._full_cache_path()
        try:
            return path.is_file() and path.stat().st_size > 100
        except OSError:
            return False

    def _load_full_catalog_from_disk(self) -> Optional[Tuple[List[dict], float]]:
        path = self._full_cache_path()
        if not self.is_full_catalog_cached():
            return None
        try:
            payload = json.loads(path.read_text(encoding='utf-8'))
            items = payload.get('fonts')
            fetched_at = float(payload.get('fetched_at', 0.0))
            if isinstance(items, list) and items:
                return items, fetched_at
        except Exception:
            return None
        return None

    def _fetch_full_catalog_from_google(self) -> List[dict]:
        opener = urllib.request.build_opener(_MetadataRedirectHandler)
        req = urllib.request.Request(METADATA_URL, headers={'User-Agent': 'OpenCCFontGenerator/1.0'})
        chunks: List[bytes] = []
        total = 0
        with opener.open(req, timeout=20) as resp:
            if resp.status != 200:
                raise RuntimeError(f'HTTP {resp.status}')
            while True:
                chunk = resp.read(CHUNK_SIZE)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_METADATA_BYTES:
                    raise RuntimeError('完整字庫中繼資料超過容量上限')
                chunks.append(chunk)
        raw = b''.join(chunks).decode('utf-8')
        if raw.startswith(")]}'"):
            raw = raw.split('\n', 1)[1]
        data = json.loads(raw)
        raw_list = data.get('familyMetadataList') or []

        normalized: List[dict] = []
        seen_slugs = set()
        for item in raw_list:
            family = str(item.get('family') or '').strip()
            slug = _family_slug(family)
            if not family or not slug or slug in seen_slugs or not item.get('isOpenSource', True):
                continue
            seen_slugs.add(slug)
            subsets = list(item.get('subsets') or ())
            raw_axes = item.get('axes') or ()
            axis_tags = [str(a.get('tag')) for a in raw_axes if isinstance(a, dict) and a.get('tag')]
            has_wght = 'wght' in axis_tags
            size_bytes = int(item.get('size') or 0)
            is_cjk = bool(set(subsets) & _CJK_SUBSETS)
            category = _map_google_category(str(item.get('category') or ''), subsets)
            roles = ['source']
            if is_cjk:
                roles.append('fallback')
                if has_wght:
                    roles.append('vf-fallback')
            note_parts = []
            if item.get('category'):
                note_parts.append(str(item['category']))
            if is_cjk:
                if 'chinese-traditional' in subsets:
                    note_parts.append('繁中')
                elif 'chinese-simplified' in subsets:
                    note_parts.append('簡中')
                elif 'japanese' in subsets:
                    note_parts.append('日文')
                elif 'korean' in subsets:
                    note_parts.append('韓文')
            normalized.append({
                'id': f'{FULL_ID_PREFIX}{slug}',
                'family': family,
                'category': category,
                'filename': f'{_family_pascal(family)}.ttf',
                'variable': has_wght,
                'axes': axis_tags,
                'size_mb': round(max(0.05, size_bytes / (1024 * 1024)), 2),
                'roles': roles,
                'license': 'OFL / Open Source',
                'note': ' · '.join(note_parts),
                'popularity': int(item.get('popularity') or 9999),
            })
        normalized.sort(key=lambda x: (x['popularity'], x['family'].lower()))
        return normalized

    def get_full_catalog(self) -> List[dict]:
        """Return the full Google Fonts catalog (cached on disk for 7 days; fetched only on demand)."""
        if not self.enable_full_catalog:
            raise HTTPException(status_code=403, detail='伺服器管理者已停用完整 Google Fonts 雲端目錄查詢。')

        now = time.time()
        with self._full_lock:
            disk_data = self._load_full_catalog_from_disk()
            if disk_data is not None:
                items, fetched_at = disk_data
                if (now - fetched_at) < FULL_CATALOG_TTL_SECONDS:
                    self._full_entries_mem = {item['id']: item for item in items}
                    self._full_loaded_at = fetched_at
                    return self._annotate_cached(items)

            try:
                fresh = self._fetch_full_catalog_from_google()
            except Exception as exc:
                # Gracefully fall back to stale cache if Google is unreachable / rate-limiting
                if disk_data is not None:
                    items, _ = disk_data
                    self._full_entries_mem = {item['id']: item for item in items}
                    return self._annotate_cached(items)
                raise HTTPException(
                    status_code=502,
                    detail=f'暫時無法讀取完整 Google Fonts 目錄（{exc}），請改用精選 20 款字體或稍後再試。',
                ) from exc

            self.cache_dir.mkdir(parents=True, exist_ok=True)
            tmp_path = self.cache_dir / f'{FULL_CATALOG_CACHE_FILE}.tmp'
            tmp_path.write_text(
                json.dumps({'fetched_at': now, 'fonts': fresh}, ensure_ascii=False),
                encoding='utf-8',
            )
            tmp_path.replace(self._full_cache_path())
            self._full_entries_mem = {item['id']: item for item in fresh}
            self._full_loaded_at = now
            return self._annotate_cached(fresh)

    def _annotate_cached(self, items: List[dict]) -> List[dict]:
        annotated: List[dict] = []
        for item in items:
            safe_id = item['id'].replace(':', '_')
            cached = _is_valid_font_file(self.cache_dir / f'{safe_id}.ttf')
            annotated.append({
                'id': item['id'],
                'family': item['family'],
                'category': item['category'],
                'filename': item['filename'],
                'variable': bool(item.get('variable', False)),
                'size_mb': float(item.get('size_mb', 0.1)),
                'roles': list(item.get('roles', ['source'])),
                'license': str(item.get('license', 'OFL / Open Source')),
                'note': str(item.get('note', '')),
                'cached': cached,
            })
        return annotated

    def _lookup_full_meta(self, font_id: str) -> Optional[dict]:
        if not self.enable_full_catalog or not font_id.startswith(FULL_ID_PREFIX):
            return None
        if self._full_entries_mem is None:
            disk_data = self._load_full_catalog_from_disk()
            if disk_data is not None:
                self._full_entries_mem = {item['id']: item for item in disk_data[0]}
        if self._full_entries_mem and font_id in self._full_entries_mem:
            return self._full_entries_mem[font_id]
        return None

    def _lock_for(self, font_id: str) -> threading.Lock:
        with self._guard_lock:
            lock = self._font_locks.get(font_id)
            if lock is None:
                lock = threading.Lock()
                self._font_locks[font_id] = lock
            return lock

    def _cache_path(self, entry: CloudFontEntry) -> Path:
        return self.cache_dir / f"{entry.id.replace(':', '_')}.ttf"

    def list_catalog(self) -> List[dict]:
        """Return serialized catalog entries with current server cache state."""
        items: List[dict] = []
        for entry in CLOUD_FONTS:
            cached = _is_valid_font_file(self._cache_path(entry))
            items.append({
                'id': entry.id,
                'family': entry.family,
                'category': entry.category,
                'filename': entry.filename,
                'variable': entry.variable,
                'size_mb': entry.size_mb,
                'roles': list(entry.roles),
                'license': entry.license,
                'note': entry.note,
                'cached': cached,
            })
        return items

    def get_entry(self, font_id: str, required_role: Optional[str] = None) -> CloudFontEntry:
        clean_id = font_id.strip()
        entry = CLOUD_FONT_MAP.get(clean_id)
        if entry is None and clean_id.startswith(FULL_ID_PREFIX):
            meta = self._lookup_full_meta(clean_id)
            if meta is not None:
                candidates = _candidate_github_urls(meta['family'], list(meta.get('axes') or ()), bool(meta.get('variable')))
                if candidates:
                    entry = CloudFontEntry(
                        id=clean_id,
                        family=meta['family'],
                        category=meta['category'],
                        filename=meta['filename'],
                        url=candidates[0],
                        variable=bool(meta.get('variable', False)),
                        size_mb=float(meta.get('size_mb', 0.1)),
                        roles=tuple(meta.get('roles', ('source',))),
                        license=str(meta.get('license', 'OFL / Open Source')),
                        note=str(meta.get('note', '')),
                    )
        if not entry:
            raise HTTPException(status_code=400, detail=f'不支援的雲端字型 ID：{font_id}')
        if required_role and required_role not in entry.roles:
            raise HTTPException(
                status_code=400,
                detail=f'雲端字型「{entry.family}」不適用於此欄位（需支援 {required_role}）。',
            )
        return entry

    def ensure_cached(self, entry: CloudFontEntry) -> Path:
        """Download font from the allowlisted Google Fonts URL if not already cached."""
        target = self._cache_path(entry)
        if _is_valid_font_file(target):
            return target

        if entry.id.startswith(FULL_ID_PREFIX):
            meta = self._lookup_full_meta(entry.id)
            urls = _candidate_github_urls(
                entry.family,
                list(meta.get('axes') or ()) if meta else [],
                entry.variable,
            ) or [entry.url]
        else:
            urls = [entry.url]

        for u in urls:
            _validate_url(u)

        with self._lock_for(entry.id):
            if _is_valid_font_file(target):
                return target
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            tmp_path = self.cache_dir / f"{entry.id.replace(':', '_')}.{os.getpid()}.{threading.get_ident()}.tmp"
            opener = urllib.request.build_opener(_AllowlistedRedirectHandler)
            last_exc: Optional[Exception] = None
            for candidate_url in urls:
                req = urllib.request.Request(candidate_url, headers={'User-Agent': 'OpenCCFontGenerator/1.0'})
                downloaded = 0
                try:
                    with opener.open(req, timeout=DOWNLOAD_TIMEOUT_SECONDS) as resp, tmp_path.open('wb') as out:
                        if resp.status != 200:
                            raise RuntimeError(f'HTTP {resp.status}')
                        while True:
                            chunk = resp.read(CHUNK_SIZE)
                            if not chunk:
                                break
                            downloaded += len(chunk)
                            if downloaded > MAX_CLOUD_FONT_BYTES:
                                raise RuntimeError('檔案超過雲端字型下載上限')
                            out.write(chunk)
                    if not _is_valid_font_file(tmp_path):
                        raise RuntimeError('下載內容不是有效的 TTF/OTF 字型檔')
                    tmp_path.replace(target)
                    return target
                except Exception as exc:
                    tmp_path.unlink(missing_ok=True)
                    last_exc = exc
                    continue
            raise HTTPException(
                status_code=502,
                detail=f'無法下載雲端字型「{entry.family}」，請稍後重試或改為自行上傳。（{last_exc}）',
            )

    def materialize_font(
        self,
        font_id: str,
        dest_dir: Path,
        required_role: str = 'source',
        weight: Optional[int] = None,
        keep_variable: bool = False,
    ) -> Tuple[Path, CloudFontEntry]:
        """Copy (or instantiate a single static weight) from cache into an isolated job directory."""
        entry = self.get_entry(font_id, required_role=required_role)
        cached_path = self.ensure_cached(entry)
        dest_dir.mkdir(parents=True, exist_ok=True)

        if entry.variable and not keep_variable:
            axes, wght_bounds = _detect_wght_axes(cached_path)
            if wght_bounds is not None:
                min_w, max_w = wght_bounds
                desired = float(weight if weight is not None else 400)
                clamped = min(max(desired, min_w), max_w)
                axis_values = dict(axes)
                axis_values['wght'] = clamped
                stem = entry.family.replace(' ', '')
                w_label = _weight_label(int(round(clamped)))
                out_path = dest_dir / f'{stem}-{w_label}.ttf'
                instantiate_variable_font(str(cached_path), str(out_path), axis_values)
                return out_path, entry

        out_path = dest_dir / entry.filename
        shutil.copy2(cached_path, out_path)
        return out_path, entry

    def materialize_vf_fallbacks(
        self,
        font_id: str,
        dest_dir: Path,
        prefix: str,
        weights: Optional[Iterable[str]] = None,
    ) -> Tuple[List[Path], CloudFontEntry]:
        """Instantiate a cached variable CJK fallback font into {prefix}-{Weight}.ttf files."""
        entry = self.get_entry(font_id, required_role='vf-fallback')
        cached_path = self.ensure_cached(entry)
        dest_dir.mkdir(parents=True, exist_ok=True)

        axes, wght_bounds = _detect_wght_axes(cached_path)
        if wght_bounds is None:
            raise HTTPException(status_code=400, detail=f'雲端字型「{entry.family}」缺乏 wght 軸，無法產生多字重備用字型。')
        min_w, max_w = wght_bounds

        wanted = set(weights) if weights else {p[0] for p in WEIGHT_PRESETS}
        created: List[Path] = []
        for display_name, weight_value, fallback_name in WEIGHT_PRESETS:
            if display_name not in wanted:
                continue
            axis_values = dict(axes)
            axis_values['wght'] = min(max(float(weight_value), min_w), max_w)
            out_path = dest_dir / f'{prefix}-{fallback_name}.ttf'
            instantiate_variable_font(str(cached_path), str(out_path), axis_values)
            created.append(out_path)
        if not created:
            raise HTTPException(status_code=400, detail='沒有可產生的備用字重。')
        return created, entry
